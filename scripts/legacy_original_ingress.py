"""Committed pre-route database state for the freeze owner's withdrawal check only."""
from scripts import legacy_capture_route as routing
from scripts import legacy_feed_guard as feeds
from scripts import production_legacy_takeover as legacy
from services import admission_fence as gate


def _snapshot(conn, operation, key, receiver_port):
    # The stopped sender may own a RowExclusiveLock and an unfinished transaction.
    # Read a single committed snapshot without fencing writers or checking their activity.
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        conn.execute("SET LOCAL search_path TO pg_catalog")
        conn.execute("SET LOCAL statement_timeout = '5s'")
        conn.execute("SET LOCAL lock_timeout = '1s'")
        conn.execute("SET LOCAL idle_in_transaction_session_timeout = '10s'")
        conn.execute("SET LOCAL row_security = off")
        identity = feeds._identity(conn)
        relation = conn.execute("""SELECT c.oid,c.relfilenode FROM pg_class c
            WHERE c.oid='public.integrations'::regclass AND c.relkind='r' AND c.relpersistence='p'
            AND NOT c.relrowsecurity AND NOT c.relhasrules AND NOT c.relispartition
            AND NOT EXISTS (SELECT FROM pg_inherits WHERE c.oid IN (inhrelid,inhparent))""").fetchone()
        gate._require(relation, "unsupported original integrations relation")
        schemas = ("rss_fg_" + operation[:48], "rss_route_" + operation[:48])
        gate._require(not conn.execute("SELECT 1 FROM pg_namespace WHERE nspname IN (%s,%s) LIMIT 1", schemas).fetchone()
                      and not feeds._triggers(conn) and not routing._triggers(conn),
                      "original ingress has database fence evidence")
        user, url = routing._target(conn, key)
        gate._require(url == routing._url(receiver_port), "original receiver route changed")
        flags = conn.execute("SELECT id, user_id, disabled FROM ONLY public.feeds ORDER BY id LIMIT 10001").fetchall()
        gate._require(0 < len(flags) <= 10000 and all(type(i) is int and owner == user
                      and (disabled is None or type(disabled) is bool) for i, owner, disabled in flags),
                      "invalid original feed inventory")
        return gate._hash(["legacy-original-ingress-v1", operation, identity, relation, flags, user, url])


def verify(window):
    """Return 64 lowercase hex digits for the pre-route withdrawal comparison.

    Bind the operation, cluster, database, role, feeds and integrations relations,
    sorted feed IDs, owners and disabled flags, and original webhook user and URL.
    Require the reviewed signing key, enabled global route, no overrides, no user
    triggers and neither operation schema. Normal fetch metadata is excluded.
    The owner separately checks its approved digest, intents and manual fence.
    This committed view cannot prove quiescence or authorize staging or switching.
    """
    import psycopg

    plan = window.p
    operation = plan["operation_id"]
    gate._require(gate.HEX64.fullmatch(operation), "invalid original ingress operation")
    dsn = legacy._bound(plan["dsn"]).strip()
    key = legacy._bound(plan["key"]).strip()
    gate._require(dsn and key, "missing original ingress credentials")
    try:
        with psycopg.connect(dsn.decode(), connect_timeout=3, autocommit=True) as conn:
            return _snapshot(conn, operation, key, plan["capture"]["receiver_port"])
    except (psycopg.Error, UnicodeError, feeds.GuardError):
        raise gate.AdmissionError("unable to verify original ingress database") from None
