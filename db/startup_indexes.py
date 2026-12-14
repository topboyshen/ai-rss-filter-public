"""Optional covering indexes for read-only production database validation.

Provision on a separately reviewed, offline database. This module never
creates indexes, opens another connection or caches a result. A fixed
validation phase can temporarily make its own transaction query-only.
"""
from __future__ import annotations

from contextlib import contextmanager
import re
import sqlite3

from db import event_core

# The table and column order are part of the reviewed schema fingerprint.
# Keep both sides of the largest joins in key order. No history columns or
# article text is needed. The last mapping and event columns also cover
# the frozen signal, dimension and merge validators in the maintenance step.
_INDEXES = {
    "idx_startup_ledger": "backtest_signals(event_id,event_version)",
    "idx_startup_news": "news_cache(event_id,event_version)",
    "idx_startup_signal": (
        "backtest_signal_securities(mapping_id,event_id,security_id,mapping_revision,"
        "signal_available_at,captured_at)"
    ),
    "idx_startup_capture": "backtest_signals(id,event_id,available_at,recorded_at,mapping_version)",
    "idx_startup_evidence": "event_evidence(mapping_id,event_id,security_id,mapping_revision)",
    "idx_startup_refs": "event_securities(mapping_id,event_id,security_id,revision)",
    "idx_startup_mappings": (
        "event_securities(mapping_id,event_id,security_id,revision,created_at,"
        "mapping_version,confidence,relevance,expected_gap)"
    ),
    "idx_startup_key": "event_evidence(evidence_id)",
    "idx_startup_replay": "event_mapping_replay_ledger(evidence_id,root_event_id)",
    "idx_startup_ident": "event_identities(event_id)",
    "idx_startup_link": "backtest_signals(id,event_mapping_id)",
    "idx_startup_events": "events(event_id,version,first_seen_at,last_seen_at,available_at,merge_state,merged_into)",
    # Cover the startup outbox-reference validation without reading the wide
    # outbox rows, and let the one-time direction backfill find no-op scans.
    "idx_startup_outbox": "integration_signal_outbox(domain_event_id,event_version,event_mapping_id)",
    "idx_startup_news_direction": "news_cache(event_id) WHERE direction IS NULL OR direction = ''",
    "idx_startup_backtest_refs": "backtest_signals(id,event_id,event_version,event_mapping_id)",
    "idx_startup_news_neutral": "news_cache(direction,title) WHERE direction = '中性'",
    "idx_startup_news_sources": "news_cache(link,feed_url,created_at)",
}
INDEX_SQL = tuple(f"CREATE INDEX {name} ON {keys}" for name, keys in _INDEXES.items())

# Validate only known contracts with the indexed plan. The ordinary SQLite
# checks remain responsible for all other tables, including extension tables.
_CHILD_INDEX = {
    "events": None,
    "event_identities": "idx_startup_ident",
    "event_similarities": None,
    "event_merge_history": None,
    "event_mapping_replay_ledger": "idx_startup_replay",
    # Keep all consumers of the mapping keys adjacent, including the
    # following outbox validation. The replay index can evict those keys.
    "event_securities": "idx_startup_refs",
    "event_evidence": "idx_startup_evidence",
    "backtest_signal_securities": "idx_startup_signal",
    "event_mapping_dimension_repairs": None,
    "event_outcomes": None,
}
_PARENT_INDEX = {
    "events": "idx_startup_events",
    "securities": None,
    "event_securities": "idx_startup_refs",
    "event_evidence": "idx_startup_key",
    "backtest_signals": "idx_startup_link",
}
_CONTRACTS = {
    **event_core._REQUIRED_FOREIGN_KEY_GROUPS,
    "backtest_signal_securities": {
        (("ledger_signal_id",), "backtest_signals", ("id",), "RESTRICT"),
        (("mapping_id", "event_id", "security_id", "mapping_revision"),
         "event_securities", ("mapping_id", "event_id", "security_id", "revision"), "RESTRICT"),
    },
    "event_mapping_dimension_repairs": {
        (("legacy_mapping_id",), "event_securities", ("mapping_id",), "RESTRICT"),
        (("replacement_mapping_id",), "event_securities", ("mapping_id",), "RESTRICT"),
    },
}


def available(conn: sqlite3.Connection) -> bool:
    """Opt in only for an exact index set in a single, read-only snapshot."""
    return bool(conn.execute("PRAGMA query_only").fetchone()[0]) and has_layout(conn)


def has_layout(conn: sqlite3.Connection) -> bool:
    """Allow SELECT hints on this snapshot, independent of the FK policy."""
    if not conn.in_transaction or [r[1] for r in conn.execute("PRAGMA database_list")] != ["main"]:
        return False
    rows = conn.execute(
        "SELECT sql FROM main.sqlite_master WHERE type='index' AND name GLOB 'idx_startup_*'"
    ).fetchmany(len(INDEX_SQL) + 1)
    return len(rows) == len(INDEX_SQL) and {r[0] for r in rows} == set(INDEX_SQL)


@contextmanager
def validation_only(conn: sqlite3.Connection, *, enabled: bool):
    """Keep the same write lock during a strictly read-only validation phase."""
    if not enabled or not has_layout(conn):
        yield
        return
    if not conn.execute("PRAGMA foreign_keys").fetchone()[0]:
        raise RuntimeError("foreign-key enforcement is required for validation")
    readonly = conn.execute("PRAGMA query_only").fetchone()[0]
    version = conn.execute("PRAGMA main.schema_version").fetchone()[0]
    before = conn.total_changes
    try:
        if not readonly:
            conn.execute("PRAGMA query_only=ON")
        if not available(conn):
            raise RuntimeError("cannot establish query-only validation")
        yield
        if (not available(conn) or conn.total_changes != before
                or not conn.execute("PRAGMA foreign_keys").fetchone()[0]
                or conn.execute("PRAGMA main.schema_version").fetchone()[0] != version):
            raise RuntimeError("validation escaped its read-only snapshot")
    finally:
        if not readonly or not conn.execute("PRAGMA query_only").fetchone()[0]:
            conn.execute("PRAGMA query_only=ON" if readonly else "PRAGMA query_only=OFF")
        if conn.execute("PRAGMA query_only").fetchone()[0] != readonly:
            raise RuntimeError("cannot restore validation connection mode")


def _hint(index: str | None) -> str:
    return f' INDEXED BY "{index}"' if index else ""


def _missing_key(child, parent, target):
    # SQLite ignores a child key with any NULL component. Put the parent on
    # the left for its collation. Unary + removes *only* the child's affinity,
    # allowing the parent affinity to govern equality (SQLite foreignkeys.html).
    present = " AND ".join(f'c."{field}" IS NOT NULL' for field in child)
    match = " AND ".join(
        f'p."{right}" = +c."{left}"' for left, right in zip(child, target, strict=True)
    )
    return (f'({present} AND NOT EXISTS (SELECT 1 FROM main."{parent}" AS p'
            f'{_hint(_PARENT_INDEX[parent])} WHERE {match}))')


def _has_orphan(conn, table):
    # All identifiers used in these expressions are from the source contract,
    # never from the caller or an untrusted foreign_key_list response.
    conditions = [
        _missing_key(child, parent, target)
        for child, parent, target, _action in sorted(_CONTRACTS[table])
    ]
    sql = (f'SELECT 1 FROM main."{table}" AS c{_hint(_CHILD_INDEX[table])} '
           f'WHERE {" OR ".join(conditions)} LIMIT 1')
    return conn.execute(sql).fetchone() is not None


def foreign_keys_ok(conn: sqlite3.Connection) -> bool:
    """Check all references on this transaction or stop at the first violation."""
    if not available(conn):
        return conn.execute("PRAGMA foreign_key_check").fetchone() is None
    names = conn.execute("SELECT name FROM main.sqlite_master WHERE type='table'").fetchmany(2049)
    if len(names) > 2048 or any(not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", r[0]) for r in names):
        return conn.execute("PRAGMA foreign_key_check").fetchone() is None
    # Ask SQLite to resolve all native parent keys (including uniqueness and
    # collation). A malformed parent must fail even for an empty child table.
    conn.execute("EXPLAIN PRAGMA main.foreign_key_check").close()
    remaining = {r[0] for r in names}
    for table in _CHILD_INDEX:
        if table in remaining and event_core._foreign_key_groups(conn, table) == _CONTRACTS[table]:
            if _has_orphan(conn, table):
                return False
            remaining.remove(table)
    for table in sorted(remaining):
        if conn.execute(f'PRAGMA main.foreign_key_check("{table}")').fetchone() is not None:
            return False
    return True
