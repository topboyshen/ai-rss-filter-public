"""Durable scheduler fence for the reviewed PostgreSQL 15 / Miniflux schema 131.

The caller separately seals every manual ingress and attests the legacy process,
including already accepted work. This transaction fences only feed selection and
feed writes. Reconcile a lost commit reply using verify() on a fresh connection.
"""
import argparse
from contextlib import contextmanager
import hashlib
import json
import re


class GuardError(ValueError):
    """The live state differs from the reviewed maintenance window."""


def _require(ok, reason):
    if not ok:
        raise GuardError(reason)


def _token(value):
    _require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value), "invalid SHA-256")
    return value


def _hash(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


_REJECT = "BEGIN RAISE EXCEPTION 'legacy feed maintenance hold'; END"
_TRIGGER = "rss_legacy_feed_hold"
_ROWS = """SELECT f.id, f.disabled,
    encode(sha256(convert_to((to_jsonb(f) - 'disabled')::text, 'UTF8')), 'hex')
    FROM ONLY public.feeds f ORDER BY f.id LIMIT 10001"""


@contextmanager
def _transaction(conn, *, exclusive):
    from psycopg.pq import TransactionStatus

    _require(conn.autocommit and conn.info.transaction_status == TransactionStatus.IDLE, "idle autocommit connection required")
    with conn.transaction():
        conn.execute("SET LOCAL search_path TO pg_catalog")
        conn.execute("SET LOCAL statement_timeout = '5s'")
        conn.execute("SET LOCAL lock_timeout = '1s'")
        conn.execute("SET LOCAL idle_in_transaction_session_timeout = '10s'")
        conn.execute("SET LOCAL synchronous_commit = on")
        conn.execute("SET LOCAL TIME ZONE 'UTC'")
        conn.execute("SET LOCAL DateStyle = 'ISO, YMD'")
        conn.execute("SET LOCAL IntervalStyle = 'postgres'")
        conn.execute("SET LOCAL bytea_output = 'hex'")
        conn.execute("SET LOCAL extra_float_digits = 3")
        mode = "ACCESS EXCLUSIVE" if exclusive else "SHARE"
        conn.execute(f"LOCK TABLE ONLY public.feeds IN {mode} MODE NOWAIT")
        conn.execute("LOCK TABLE ONLY public.schema_version IN SHARE MODE NOWAIT")
        yield


def _identity(conn):
    row = conn.execute("""SELECT system_identifier::text, current_database(), d.oid,
        current_user::text, session_user::text, f.oid, f.relfilenode,
        current_setting('server_version_num')::int / 10000
        FROM pg_control_system(), pg_database d, pg_class f
        WHERE d.datname=current_database() AND f.oid='public.feeds'::regclass
        AND f.relkind='r' AND f.relpersistence='p' AND NOT f.relrowsecurity
        AND NOT f.relispartition AND NOT f.relhasrules
        AND NOT EXISTS(SELECT FROM pg_inherits WHERE f.oid IN (inhrelid,inhparent))
        AND NOT EXISTS(SELECT FROM pg_event_trigger WHERE evtenabled <> 'D')
        AND NOT pg_is_in_recovery() AND current_setting('fsync')='on'
        AND current_setting('session_replication_role')='origin'
        AND current_user=session_user AND pg_has_role(current_user,'pg_read_all_stats','USAGE')
        AND EXISTS(SELECT FROM pg_index i WHERE i.indrelid=f.oid AND i.indisprimary
            AND i.indisvalid AND pg_get_indexdef(i.indexrelid,1,true)='id' AND i.indnkeyatts=1)
        AND EXISTS(SELECT FROM pg_attribute WHERE attrelid=f.oid AND attname='disabled'
            AND atttypid='boolean'::regtype AND NOT attisdropped)
        """).fetchone()
    _require(row and row[-1] == 15, "unexpected database, durability, permissions or feeds relation")
    _require(conn.execute("SELECT version::text FROM ONLY public.schema_version LIMIT 2").fetchall() == [("131",)],
             "expected one schema 131 row")
    return row


def _clients(conn):
    conn.execute("SELECT pg_stat_clear_snapshot()")
    _require(not conn.execute("SELECT 1 FROM pg_prepared_xacts WHERE database=current_database() LIMIT 1").fetchone(),
             "prepared database work exists")
    clients = []
    for row in conn.execute("""SELECT pid, (extract(epoch FROM backend_start)*1000000)::bigint,
            usename::text, client_addr::text, client_port, application_name, backend_type,
            state, xact_start IS NULL
            FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()
            ORDER BY pid LIMIT 513"""):
        _require(row[6:] == ("client backend", "idle", True), "unexpected or busy database client")
        clients.append(dict(sha256=_hash(row[:6]), backend_pid=row[0], client_addr=row[3], client_port=row[4]))
    _require(len(clients) <= 512, "too many database clients")
    return clients


def _check_clients(conn, allowed):
    clients = sorted(item["sha256"] for item in _clients(conn))
    _require(set(clients).issubset(allowed), "unreviewed database client")
    return clients


def _rows(conn):
    rows = conn.execute(_ROWS).fetchall()
    _require(0 < len(rows) <= 10000, "unexpected feed inventory size")
    _require(all(type(key) is int and (flag is None or type(flag) is bool) for key, flag, _ in rows), "unexpected feed identity")
    return rows


def _triggers(conn):
    return conn.execute("""SELECT t.tgname, t.tgenabled, t.tgtype::int, t.tgnargs::int, t.tgqual IS NULL,
        n.nspname, p.proname, p.prosrc, p.proowner=current_user::regrole, lang.lanname,
        NOT p.prosecdef, t.tgconstraint=0 AND t.tgparentid=0 AND t.tgoldtable IS NULL AND t.tgnewtable IS NULL
        FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid
        JOIN pg_namespace n ON n.oid=p.pronamespace JOIN pg_language lang ON lang.oid=p.prolang
        WHERE t.tgrelid='public.feeds'::regclass AND NOT t.tgisinternal ORDER BY t.tgname""").fetchall()


def _counts(state, binding, rows, clients):
    return dict(state=state, binding=binding, feed_count=len(rows), enabled_count=sum(r[1] is False for r in rows),
                clients=clients)


def inspect(conn):
    """Return review input. Independently map session hashes to the old process."""
    with _transaction(conn, exclusive=False):
        identity, rows = _identity(conn), _rows(conn)
        _require(not _triggers(conn), "unexpected existing feed trigger")
        inventory = _clients(conn)
        clients = sorted(item["sha256"] for item in inventory)
        return {**_counts("open", _hash([identity, rows]), rows, clients), "client_inventory": inventory}


def _install(conn, schema, operation, binding, rows):
    conn.execute(f"CREATE SCHEMA {schema}")
    conn.execute(f"REVOKE ALL ON SCHEMA {schema} FROM PUBLIC")
    conn.execute(f"CREATE TABLE {schema}.receipt (operation text PRIMARY KEY, binding text NOT NULL, state text NOT NULL)")
    conn.execute(f"INSERT INTO {schema}.receipt VALUES (%s,%s,'held')", (operation, binding))
    conn.execute(f"CREATE TABLE {schema}.saved (id bigint PRIMARY KEY, disabled boolean, digest text NOT NULL)")
    conn.execute(f"INSERT INTO {schema}.saved {_ROWS}")
    changed = conn.execute("UPDATE ONLY public.feeds SET disabled=true WHERE disabled IS false").rowcount
    _require(changed == sum(r[1] is False for r in rows), "unexpected number of feed changes")
    conn.execute(f"CREATE FUNCTION {schema}.reject_dml() RETURNS trigger LANGUAGE plpgsql AS $$" + _REJECT + "$$")
    conn.execute(f"REVOKE ALL ON FUNCTION {schema}.reject_dml() FROM PUBLIC")
    conn.execute(f"CREATE TRIGGER {_TRIGGER} BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.feeds "
                 f"FOR EACH STATEMENT EXECUTE FUNCTION {schema}.reject_dml()")
    conn.execute(f"ALTER TABLE public.feeds ENABLE ALWAYS TRIGGER {_TRIGGER}")


def _lock_archive(conn, schema):
    for table in ("receipt", "saved"):
        conn.execute(f"LOCK TABLE ONLY {schema}.{table} IN SHARE MODE NOWAIT")
    relations = conn.execute("""SELECT c.relname FROM pg_class c JOIN pg_namespace n ON c.relnamespace=n.oid
        WHERE n.nspname=%s AND c.relkind='r' AND c.relpersistence='p'
          AND c.relowner=current_user::regrole AND NOT c.relrowsecurity AND NOT c.relhasrules
          AND NOT c.relispartition AND NOT c.relhastriggers
          AND NOT EXISTS(SELECT FROM pg_inherits WHERE c.oid IN (inhrelid,inhparent))
          AND NOT EXISTS(SELECT FROM aclexplode(n.nspacl) a WHERE a.grantee<>n.nspowner)
          ORDER BY c.relname""", (schema,)).fetchall()
    _require(relations == [("receipt",), ("saved",)], "hold archive layout or owner changed")


def _guard(conn, action, operation, binding, allowed_clients):
    _token(operation)
    _token(binding)
    allowed = {_token(client) for client in allowed_clients}
    # The full operation in the receipt also guards against identifier collisions.
    schema = "rss_fg_" + operation[:48]
    with _transaction(conn, exclusive=action != "verify"):
        identity = _identity(conn)
        clients = _check_clients(conn, allowed)
        rows = _rows(conn)
        exists = conn.execute("SELECT nspowner=current_user::regrole FROM pg_namespace WHERE nspname=%s", (schema,)).fetchone()
        if not exists:
            _require(not _triggers(conn) and _hash([identity, rows]) == binding, "unexpected original identity or feed state")
            if action == "verify":
                return _counts("open", binding, rows, clients)
            _require(action == "arm", "hold has never been installed")
            _install(conn, schema, operation, binding, rows)
        else:
            _require(exists == (True,), "hold schema owner changed")
            _require(action != "arm", "operation already recorded; use verify")
        _lock_archive(conn, schema)
        receipt = conn.execute(f"SELECT operation,binding,state FROM ONLY {schema}.receipt LIMIT 2").fetchall()
        _require(len(receipt) == 1 and receipt[0][:2] == (operation, binding), "operation receipt mismatch")
        saved = conn.execute(f"SELECT id,disabled,digest FROM ONLY {schema}.saved ORDER BY id LIMIT 10001").fetchall()
        _require(_hash([identity, saved]) == binding, "saved feed identity mismatch")
        if receipt[0][2] == "restored":
            _require(action == "verify" and not _triggers(conn) and _rows(conn) == saved, "restore receipt or live state changed")
            return _counts("restored", binding, saved, _check_clients(conn, allowed))
        held = [(key, None if flag is None else True, digest) for key, flag, digest in saved]
        expected = [(_TRIGGER, "A", 62, 0, True, schema, "reject_dml", _REJECT, True, "plpgsql", True, True)]
        _require(receipt[0][2] == "held" and _triggers(conn) == expected and _rows(conn) == held, "feed hold diverged")
        if action != "restore":
            return _counts("held", binding, held, _check_clients(conn, allowed))
        conn.execute(f"DROP TRIGGER {_TRIGGER} ON public.feeds")
        changed = conn.execute(f"UPDATE ONLY public.feeds f SET disabled=false FROM ONLY {schema}.saved s "
                               "WHERE f.id=s.id AND s.disabled IS false").rowcount
        _require(changed == sum(r[1] is False for r in saved) and _rows(conn) == saved, "feed restoration diverged")
        recorded = conn.execute(f"UPDATE ONLY {schema}.receipt SET state='restored' WHERE state='held' RETURNING state").fetchall()
        _require(recorded == [("restored",)], "restore receipt diverged")
        return _counts("restored", binding, saved, _check_clients(conn, allowed))


def arm(conn, operation, binding, *, allowed_clients=()):
    return _guard(conn, "arm", operation, binding, allowed_clients)


def verify(conn, operation, binding, *, allowed_clients=()):
    """Read fresh live state. Open/held/restored describe this database fence only."""
    return _guard(conn, "verify", operation, binding, allowed_clients)


def restore(conn, operation, binding, *, allowed_clients=()):
    """Withdraw once, only after the supervisor verifies all other live barriers."""
    return _guard(conn, "restore", operation, binding, allowed_clients)


def main():
    import psycopg

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["inspect", "verify"])
    parser.add_argument("--operation")
    parser.add_argument("--binding")
    parser.add_argument("--allow-client-sha256", action="append", default=[])
    args = parser.parse_args()
    try:
        with psycopg.connect("", connect_timeout=3, autocommit=True) as conn:
            if args.action == "inspect":
                result = inspect(conn)
            else:
                result = verify(
                    conn, args.operation, args.binding, allowed_clients=args.allow_client_sha256)
    except (psycopg.Error, GuardError) as exc:
        # PostgreSQL messages can include row contents, connection strings and credentials.
        parser.exit(1, f"legacy feed guard check failed ({type(exc).__name__})\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
