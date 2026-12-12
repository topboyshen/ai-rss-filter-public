"""Persist the exact legacy loopback webhook route and restore it transactionally."""
from scripts import legacy_feed_guard as feeds
from services import admission_fence as gate


def _url(port):
    gate._require(type(port) is int and 0 < port < 65536, "invalid legacy webhook port")
    return f"http://127.0.0.1:{port}/webhook"


def _target(conn, key):
    rows = conn.execute("""SELECT i.user_id, i.webhook_url, i.webhook_secret=%s, i.webhook_enabled,
        (SELECT count(*) FROM ONLY public.feeds WHERE user_id=i.user_id),
        (SELECT count(*) FROM ONLY public.feeds),
        NOT EXISTS (SELECT FROM ONLY public.feeds WHERE coalesce(webhook_url,'') <> '')
        FROM ONLY public.integrations i LIMIT 2""", (key.decode("utf-8"),)).fetchall()
    gate._require(len(rows) == 1, "expected one global webhook configuration")
    user, url, signed, enabled, owned, total, no_override = rows[0]
    gate._require(signed is True and enabled is True and 0 < owned == total and no_override is True,
                  "legacy webhook sources or signing key differ")
    return user, url


_BODY = "BEGIN RAISE EXCEPTION 'legacy webhook configuration is held'; END"


def _triggers(conn):
    return conn.execute("""SELECT t.tgname,t.tgenabled,t.tgtype::int,n.nspname,p.proname,p.prosrc,p.prosecdef,
        p.proowner=current_user::regrole,t.tgqual IS NULL,t.tgparentid=0
        FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid JOIN pg_namespace n ON n.oid=p.pronamespace
        WHERE t.tgrelid='public.integrations'::regclass AND NOT t.tgisinternal""").fetchall()


def _install(conn, schema, binding, original, target):
    conn.execute(f"CREATE SCHEMA {schema}")
    conn.execute(f"REVOKE ALL ON SCHEMA {schema} FROM PUBLIC")
    conn.execute(f"CREATE TABLE {schema}.receipt(binding text PRIMARY KEY,state text NOT NULL)")
    conn.execute(f"INSERT INTO {schema}.receipt VALUES (%s,'held')", (binding,))
    _update(conn, original, target)
    conn.execute(f"CREATE FUNCTION {schema}.hold() RETURNS trigger LANGUAGE plpgsql AS $$" + _BODY + "$$")
    conn.execute(f"""CREATE TRIGGER rss_hold_route BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE
                 ON public.integrations FOR EACH STATEMENT EXECUTE FUNCTION {schema}.hold()""")
    conn.execute("ALTER TABLE public.integrations ENABLE ALWAYS TRIGGER rss_hold_route")


def route(conn, action, operation, feed_binding, key, receiver_port, capture_port):
    """Call only while the supervisor holds the original sender and both writer locks."""
    gate._require(action in ("inspect", "arm", "query", "restore") and gate.HEX64.fullmatch(operation)
                  and gate.HEX64.fullmatch(feed_binding) and capture_port != receiver_port,
                  "invalid legacy route operation")
    source, target = _url(receiver_port), _url(capture_port)
    schema = "rss_route_" + operation[:48]
    with feeds._transaction(conn, exclusive=False):
        mode = "ACCESS EXCLUSIVE" if action in ("arm", "restore") else "SHARE"
        conn.execute(f"LOCK TABLE ONLY public.integrations IN {mode} MODE NOWAIT")
        relation = conn.execute("""SELECT c.oid,c.relfilenode FROM pg_class c
            WHERE c.oid='public.integrations'::regclass AND c.relkind='r' AND c.relpersistence='p'
            AND NOT c.relrowsecurity AND NOT c.relhasrules AND NOT c.relispartition
            AND NOT EXISTS (SELECT FROM pg_inherits WHERE c.oid IN (inhrelid,inhparent))""").fetchall()
        gate._require(len(relation) == 1, "unsupported integrations table")
        user, current = _target(conn, key)
        identity = feeds._identity(conn)
        binding = gate._hash([operation, feed_binding, identity, relation, user, source, target])
        owner = conn.execute("SELECT nspowner=current_user::regrole FROM pg_namespace WHERE nspname=%s",
                             (schema,)).fetchone()
        if owner is None:
            gate._require(feeds._hash([identity, feeds._rows(conn)]) == feed_binding, "reviewed database or feeds changed")
            gate._require(current == source and not _triggers(conn) and action != "restore", "unreviewed original route")
            if action != "arm":
                return "open"
            _install(conn, schema, binding, source, target)
        else:
            gate._require(owner == (True,), "route evidence owner differs")
        saved = conn.execute(f"SELECT binding,state FROM ONLY {schema}.receipt LIMIT 2").fetchall()
        if saved == [(binding, "restored")]:
            gate._require(action == "query" and current == source and not _triggers(conn), "restored route changed")
            return "restored"
        gate._require(saved == [(binding, "held")] and _target(conn, key) == (user, target)
                      and _triggers(conn) == [("rss_hold_route", "A", 62, schema, "hold", _BODY,
                                               False, True, True, True)], "legacy capture route uncertain")
        if action != "restore":
            return "held"
        conn.execute("DROP TRIGGER rss_hold_route ON public.integrations")
        _update(conn, target, source)
        conn.execute(f"UPDATE ONLY {schema}.receipt SET state='restored'")
        gate._require(_target(conn, key) == (user, source), "original webhook route not restored")
        return "restored"


def _update(conn, before, after):
    gate._require(conn.execute("UPDATE ONLY public.integrations SET webhook_url=%s WHERE webhook_url=%s",
                              (after, before)).rowcount == 1, "legacy route changed")
