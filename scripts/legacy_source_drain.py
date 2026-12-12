"""Read-only joint observation after the original four roles have stopped.

Run `python -m scripts.legacy_source_drain --operation-id <original SHA-256>`.
The fixed legacy window supplies all paths, credentials and the two host locks.
WAL-mode SQLite requires existing WAL and SHM sidecars for a read-only sample.
The evidence describes one held interval and cannot authorize a cutover.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys
import time

from scripts import independent_drain_inventory as inventory
from scripts import legacy_capture_route as routing
from scripts import legacy_delivery_custody as custody
from scripts import legacy_feed_guard as feeds
from scripts import legacy_source_observer as source
from scripts import legacy_window_supervisor as supervisor
from scripts import production_legacy_takeover as legacy
from scripts import production_receiver_bootstrap as receiver_bootstrap
from services import admission_fence as gate
from services import production_migration as migration
from services import receiver_drain_storage as disk

# The existing joint controller uses sibling imports when run as a script.
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from joint_drain_controller import _sqlite_boundary
finally:
    sys.path.pop(0)


def _no_other_clients(conn):
    waiting = conn.execute("""SELECT EXISTS (
        SELECT FROM pg_locks WHERE NOT granted AND database = (
            SELECT oid FROM pg_database WHERE datname=current_database()))""").fetchone()[0]
    gate._require(not waiting, "legacy PostgreSQL lock waiter remains")
    feeds._check_clients(conn, set())  # Also rejects prepared transactions.
    row = conn.execute("""SELECT sessions, stats_reset FROM pg_stat_database
        WHERE datname=current_database() AND current_setting('track_counts')='on'""").fetchone()
    gate._require(row is not None, "legacy PostgreSQL session counter unavailable")
    return row


def _without_outbox(conn):
    # Read the catalog under a fresh READ COMMITTED snapshot, including DDL
    # committed by short-lived connections during the observer challenges.
    return conn.execute("""SELECT NOT EXISTS (SELECT FROM pg_class c JOIN pg_namespace n
        ON c.relnamespace=n.oid WHERE n.nspname='public' AND c.relname='webhook_outbox')""").fetchone() == (True,)


def _bind_held_feeds(conn, operation, binding):
    # The freeze receipt records the original flags. Hashing the held flags
    # instead would fail to distinguish previously enabled feeds.
    schema = "rss_fg_" + feeds._token(operation)[:48]
    feeds._token(binding)
    identity = feeds._identity(conn)
    feeds._lock_archive(conn, schema)
    receipt = conn.execute(f"SELECT operation,binding,state FROM ONLY {schema}.receipt LIMIT 2").fetchall()
    saved = conn.execute(f"SELECT id,disabled,digest FROM ONLY {schema}.saved ORDER BY id LIMIT 10001").fetchall()
    held = [(key, None if flag is None else True, digest) for key, flag, digest in saved]
    gate._require(conn.execute("SELECT nspowner=current_user::regrole FROM pg_namespace WHERE nspname=%s",
                               (schema,)).fetchone() == (True,)
                  and feeds._triggers(conn) == [(feeds._TRIGGER, "A", 62, 0, True, schema, "reject_dml",
                                                feeds._REJECT, True, "plpgsql", True, True)]
                  and receipt == [(operation, binding, "held")] and feeds._hash([identity, saved]) == binding
                  and feeds._rows(conn) == held, "reviewed legacy database or held feed state changed")
    gate._require(_without_outbox(conn), "legacy source check requires the original schema without an outbox")
    return identity


def _bind_held_route(conn, operation, feed_binding, key, ports, identity):
    original, capture = map(routing._url, ports)
    schema = "rss_route_" + feeds._token(operation)[:48]
    conn.execute(f"LOCK TABLE ONLY {schema}.receipt IN SHARE MODE NOWAIT")
    owner = conn.execute("""SELECT n.nspowner=current_user::regrole AND c.relowner=n.nspowner
        AND c.relkind='r' AND c.relpersistence='p' AND NOT c.relrowsecurity AND NOT c.relhasrules
        AND NOT c.relispartition AND NOT EXISTS(SELECT FROM pg_inherits WHERE c.oid IN (inhrelid,inhparent))
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s AND c.relname='receipt'""",
                         (schema,)).fetchone()
    relation = conn.execute("""SELECT c.oid,c.relfilenode FROM pg_class c WHERE c.oid='public.integrations'::regclass
        AND c.relkind='r' AND c.relpersistence='p' AND NOT c.relrowsecurity AND NOT c.relhasrules
        AND NOT c.relispartition AND NOT EXISTS(SELECT FROM pg_inherits WHERE c.oid IN (inhrelid,inhparent))""").fetchall()
    user, url = routing._target(conn, key)
    bound = gate._hash([operation, feed_binding, identity, relation, user, original, capture])
    saved = conn.execute(f"SELECT binding,state FROM ONLY {schema}.receipt LIMIT 2").fetchall()
    gate._require(owner == (True,) and len(relation) == 1 and capture != original and url == capture
                  and saved == [(bound, "held")] and routing._triggers(conn) == [
                      ("rss_hold_route", "A", 62, schema, "hold", routing._BODY, False, True, True, True)],
                  "legacy capture route binding or guard changed")


def _observe(conn, legacy_plan, feed_binding, inventory_spec, key, ports, check_stopped):
    """Return evidence only after all lock and observer exit checks succeed."""
    handover = legacy_plan["handover"]
    operation = legacy_plan["operation_id"]
    archive, spool = (disk.directory(handover[name]) for name in ("archive", "spool"))
    identities = {"archive": disk.identity(archive), "spool": disk.identity(spool)}
    gate._require(identities == handover["identities"] and archive != spool
                  and str(spool) == inventory_spec["spool"] and isinstance(key, bytes) and key,
                  "reviewed legacy custody or spool differs")
    peer = handover["supervisor"]
    legacy._approved_observer(legacy_plan, peer)
    check_stopped()
    gate._require(feeds.verify(conn, operation, feed_binding)["state"] == "held",
                  "original legacy feed hold required")
    check_stopped()
    with feeds._transaction(conn, exclusive=True):
        gate._require(conn.execute("SHOW transaction_isolation").fetchone() == ("read committed",),
                      "fresh legacy PostgreSQL observations require read committed")
        conn.execute("LOCK TABLE ONLY public.entries, ONLY public.integrations IN ACCESS EXCLUSIVE MODE NOWAIT")
        _no_other_clients(conn)
        identity = _bind_held_feeds(conn, operation, feed_binding)
        _bind_held_route(conn, operation, feed_binding, key, ports, identity)
        with inventory.existing_lock(archive / ".lock"), inventory.locked_inventory(inventory_spec) as receiver:
            # Schema 131 cannot supply the patched sender's PG outbox sample.
            # Preserve that blocker in the result, even with a live source witness.
            gate._require(receiver["blockers"] == ["postgres_not_observed"]
                          and receiver["receiver"]["states"]["terminal"] == 0,
                          "legacy receiver or spool has unfinished work")
            entries, _ = custody._entries(archive)
            roster = {"deliveries": len(entries), "ids_sha256": gate._hash(sorted(entries))}
            sessions = _no_other_clients(conn)
            check_stopped()
            first = custody.challenge(legacy_plan, "closed", roster, legacy._process)
            matched = custody._matches(spool, entries, operation, key, time.monotonic() + 5)
            second = custody.challenge(legacy_plan, "closed", roster, legacy._process)
            legacy._approved_observer(legacy_plan, peer)
            check_stopped()
            gate._require(identities == {"archive": disk.identity(archive), "spool": disk.identity(spool)},
                          "legacy storage changed during observation")
            gate._require(_without_outbox(conn), "legacy sender schema changed during observation")
            gate._require(_no_other_clients(conn) == sessions, "legacy PostgreSQL session history changed")
            evidence = {"schema": 1, "operation_id": operation, "feed_binding": feed_binding, "custody": matched,
                        "source_challenges": [first, second], "receiver_sha256": gate._hash(receiver),
                        "outbox_blockers": receiver["blockers"], "switch_authorized": False}
    return evidence


def _receiver_inventory(cap):
    expected = cap.plan["containers"]["api"]
    row = cap.transport.inspect(cap.plan["docker"]["path"], expected["id"])
    gate._require(legacy.container_identity(row) == expected, "old API container identity changed")
    mounts = [mount for mount in row["Mounts"] if mount.get("Destination") == "/app/data"]
    gate._require(len(mounts) == 1 and mounts[0]["Type"] == "bind" and mounts[0]["RW"] is True,
                  "old API data bind required")
    base = legacy.private.safe_path(mounts[0]["Source"])
    env = legacy.private.runtime_environment(row["Config"]["Env"])
    relative = Path(env.get("AI_FILTER_DB_PATH", "/app/data/cache.db")).relative_to("/app/data")
    gate._require(relative.parts and ".." not in relative.parts, "invalid old database path")
    database = legacy.private.safe_path(base / relative)
    spool = disk.directory(cap.plan["handover"]["spool"])
    journal = database.parent / "natural_score_continuations"
    identity = migration.database_identity(database)
    spec = {"spool": str(spool), "journal": str(journal), "database": str(database), "identities": {
        "database": inventory._identity(database.lstat()), "spool": disk.identity(spool), "journal": disk.identity(journal)}}
    # Validate the resulting paths against both original roles, their full
    # mount/environment identities, and the original retained data boundary.
    receiver_bootstrap._layout({"inventory": spec, "database_identity": identity}, cap, cap.root)
    return spec, identity, _sqlite_boundary(database)


def _closed_wire(window):
    observed = source._locked_census(window.wire)
    ids = custody._roster(window.cap.plan["handover"])
    gate._require(gate._encoded(observed) == gate._encoded(source._acknowledged(ids)),
                  "first-hop deliveries have unresolved reads, originals or acknowledgements")
    return observed


def observe(operation):
    """Open only the fixed reviewed window. Never accept a DSN, path or command."""
    import psycopg

    feeds._token(operation)
    with supervisor.original_window(operation) as window:
        cap = window.cap
        stopped = cap.check_stopped()

        def check_stopped():
            window.release.check()
            cap.check(active=True)
            gate._require(cap._containers() == stopped["containers"], "original stopped containers changed")
            supervisor._capture_listener(window.p, cap, window.wire)

        def check_window():
            check_stopped()
            gate._require(supervisor._review()[0] == window.p and window.producers.query() == "held",
                          "original legacy window or producer hold changed")

        check_window()
        layout = _receiver_inventory(cap)
        spec = layout[0]
        dsn = legacy._bound(window.p["dsn"]).decode().strip()
        with inventory.existing_lock(window.wire.journal / ".lock"), inventory.existing_lock(window.wire.originals / ".lock"):
            check_stopped()
            first = _closed_wire(window)
            with psycopg.connect(dsn, connect_timeout=3, autocommit=True) as conn:
                ports = window.wire.receiver_port, window.p["capture"]["listen_port"]
                evidence = _observe(conn, cap.plan, window.p["feed_binding"], spec, window.wire.key, ports, check_stopped)
            gate._require(_closed_wire(window) == first, "first-hop custody changed during observation")
            check_stopped()
            evidence["wire_sha256"] = gate._hash(first)
        check_window()
        gate._require(_receiver_inventory(cap) == layout and cap.check_stopped() == stopped,
                      "legacy inventory or sealed stop changed")
        evidence["stopped_sha256"] = gate._hash(stopped)
    return evidence


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation-id", required=True)
    args = parser.parse_args(argv)
    try:
        print(gate._encoded(observe(args.operation_id)).decode())
    except Exception as error:
        print(gate._encoded({"error": type(error).__name__, "switch_authorized": False}).decode(), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
