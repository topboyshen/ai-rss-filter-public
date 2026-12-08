"""Independent, reversible possible-same storage (design phase 1).

Call ``init_event_possible_same_schema`` explicitly after initializing event
core. Importing this module, querying it, or writing a relation does not install
schema, qualify titles, resolve merge chains, or change any event/score row.
Each pair/method stores its current assertion, not an append-only audit log.
"""

from __future__ import annotations

import itertools
import re
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import contextmanager

from db.event_core import (
    EventCoreConflictError,
    EventCoreSchemaError,
    _enable_foreign_keys,
    _now,
    _string_list_json,
    _text,
    verify_event_core_schema,
)

DEFAULT_METHOD_VERSION = "possible-same-v1"
_TABLE = "event_possible_same_relations"
_INDEX = "idx_event_possible_same_active"
_SAVEPOINTS = itertools.count()
_TABLE_SQL = f"""
CREATE TABLE IF NOT EXISTS {_TABLE} (
    event_id_lo TEXT NOT NULL REFERENCES events(event_id) ON DELETE RESTRICT,
    event_id_hi TEXT NOT NULL REFERENCES events(event_id) ON DELETE RESTRICT,
    method_version TEXT NOT NULL CHECK (length(trim(method_version)) BETWEEN 1 AND 255),
    status TEXT NOT NULL CHECK (status IN ('active', 'retracted')),
    reason_codes TEXT NOT NULL CHECK (
        length(reason_codes) <= 16000 AND json_valid(reason_codes)
        AND json_type(reason_codes) = 'array'
    ),
    evidence_fingerprint TEXT NOT NULL CHECK (
        evidence_fingerprint = '' OR (
            length(evidence_fingerprint) = 64
            AND evidence_fingerprint NOT GLOB '*[^0-9a-f]*'
        )
    ),
    actor TEXT NOT NULL CHECK (length(trim(actor)) BETWEEN 1 AND 255),
    created_at INTEGER NOT NULL CHECK (typeof(created_at) = 'integer' AND created_at >= 0),
    updated_at INTEGER NOT NULL CHECK (
        typeof(updated_at) = 'integer' AND updated_at >= created_at
    ),
    retracted_at INTEGER,
    PRIMARY KEY (event_id_lo, event_id_hi, method_version),
    CHECK (event_id_lo < event_id_hi),
    CHECK (
        (status = 'active' AND retracted_at IS NULL
            AND evidence_fingerprint <> '' AND json_array_length(reason_codes) > 0)
        OR (status = 'retracted' AND retracted_at IS NOT NULL
            AND typeof(retracted_at) = 'integer' AND retracted_at = updated_at)
    )
) WITHOUT ROWID
"""
_INDEX_SQL = (
    f"CREATE INDEX IF NOT EXISTS {_INDEX} "
    f"ON {_TABLE}(method_version, event_id_lo, event_id_hi) WHERE status = 'active'"
)


@contextmanager
def _atomic(conn: sqlite3.Connection):
    """Own a transaction or a savepoint; also roll back a failed commit."""
    if conn.in_transaction:
        name = f"event_possible_same_{next(_SAVEPOINTS)}"
        conn.execute(f"SAVEPOINT {name}")
        try:
            yield
        except BaseException:
            conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
            conn.execute(f"RELEASE SAVEPOINT {name}")
            raise
        else:
            conn.execute(f"RELEASE SAVEPOINT {name}")
        return

    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _schema_sql(value: object) -> str:
    # Keep literal case: 'ACTIVE' is not the same CHECK value as 'active'.
    sql = re.sub(r"\s+", " ", str(value or "")).strip().rstrip(";")
    for kind in ("TABLE", "INDEX"):
        sql = sql.replace(f"CREATE {kind} IF NOT EXISTS ", f"CREATE {kind} ", 1)
    return sql


def _schema_complete(conn: sqlite3.Connection) -> bool:
    complete = True
    for name, kind, sql in (
        (_TABLE, "table", _TABLE_SQL),
        (_INDEX, "index", _INDEX_SQL),
    ):
        rows = conn.execute(
            "SELECT type, tbl_name, sql FROM sqlite_master WHERE name = ? COLLATE NOCASE",
            (name,),
        ).fetchall()
        if not rows:
            complete = False
        elif len(rows) != 1 or (
            rows[0][0] != kind
            or rows[0][1] != _TABLE
            or _schema_sql(rows[0][2]) != _schema_sql(sql)
        ):
            raise EventCoreSchemaError(f"incompatible possible-same {kind}: {name}")
    return complete


def _require_schema(conn: sqlite3.Connection) -> None:
    if not _schema_complete(conn):
        raise EventCoreSchemaError("initialize possible-same schema explicitly first")


def init_event_possible_same_schema(conn: sqlite3.Connection) -> None:
    """Install only the additive relation table/index, atomically and idempotently.

    The existing event core must already be valid. No core migration, marker
    update, startup hook, backfill, or event mutation is performed here.
    """
    _enable_foreign_keys(conn)
    with _atomic(conn):
        verify_event_core_schema(conn)
        if not _schema_complete(conn):
            conn.execute(_TABLE_SQL)
            conn.execute(_INDEX_SQL)
        _require_schema(conn)


def _label(value: str, name: str, *, max_length: int = 255) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return _text(value, name, required=True, max_length=max_length)


def _pair(left: str, right: str) -> tuple[str, str]:
    for value in (left, right):
        if _label(value, "event_id", max_length=36) != value:
            raise ValueError("event_id must be supplied exactly as stored")
    if left == right:
        raise EventCoreConflictError("a possible-same pair requires distinct event IDs")
    return tuple(sorted((left, right)))


def _reasons(reason_codes: Iterable[str]) -> str:
    if isinstance(reason_codes, (str, bytes, Mapping)):
        raise ValueError("reason_codes must be an iterable of strings")
    try:
        values = [_label(value, "reason_codes") for value in reason_codes]
    except TypeError as exc:
        raise ValueError("reason_codes must be an iterable of strings") from exc
    if not values:
        raise ValueError("reason_codes must not be empty")
    return _string_list_json(values, "reason_codes")


def _require_events(
    conn: sqlite3.Connection, lo: str, hi: str, *, active: bool
) -> None:
    rows = {
        row[0]: row[1:]
        for row in conn.execute(
            "SELECT event_id, merge_state, merged_into FROM events WHERE event_id IN (?, ?)",
            (lo, hi),
        )
    }
    for event_id in (lo, hi):
        if event_id not in rows:
            raise KeyError(f"unknown event_id: {event_id}")
        if active and (rows[event_id][0] != "active" or rows[event_id][1] is not None):
            raise EventCoreConflictError(
                f"possible-same endpoint is not active: {event_id}"
            )


def upsert_possible_same(
    conn: sqlite3.Connection,
    left: str,
    right: str,
    *,
    reason_codes: Iterable[str],
    evidence_fingerprint: str,
    actor: str,
    method_version: str = DEFAULT_METHOD_VERSION,
    now: int | None = None,
) -> tuple[str, str, str]:
    """Assert a pair of original active IDs; this is not a qualification engine.

    Reasons are a normalized set. The caller supplies the SHA-256 digest of its
    evidence. An identical active assertion is a true no-op, including actor
    and timestamps. Changed evidence or reactivation updates the current row
    but preserves its first creation time. Caller transactions are not committed.
    """
    lo, hi = _pair(left, right)
    method = _label(method_version, "method_version")
    actor_value = _label(actor, "actor")
    reasons = _reasons(reason_codes)
    if not isinstance(evidence_fingerprint, str) or not re.fullmatch(
        r"[0-9a-f]{64}", evidence_fingerprint
    ):
        raise ValueError("evidence_fingerprint must be a lowercase SHA-256 hex digest")
    current_time = _now(now)
    key = (lo, hi, method)
    _enable_foreign_keys(conn)
    with _atomic(conn):
        _require_schema(conn)
        _require_events(conn, lo, hi, active=True)
        row = conn.execute(
            f"SELECT status, reason_codes, evidence_fingerprint, updated_at FROM {_TABLE} "
            "WHERE event_id_lo = ? AND event_id_hi = ? AND method_version = ?",
            key,
        ).fetchone()
        if row is None:
            conn.execute(
                f"INSERT INTO {_TABLE} (event_id_lo, event_id_hi, method_version, status, "
                "reason_codes, evidence_fingerprint, actor, created_at, updated_at, retracted_at) "
                "VALUES (?, ?, ?, 'active', ?, ?, ?, ?, ?, NULL)",
                (
                    *key,
                    reasons,
                    evidence_fingerprint,
                    actor_value,
                    current_time,
                    current_time,
                ),
            )
        elif tuple(row[:3]) != ("active", reasons, evidence_fingerprint):
            conn.execute(
                f"UPDATE {_TABLE} SET status = 'active', reason_codes = ?, "
                "evidence_fingerprint = ?, actor = ?, updated_at = ?, retracted_at = NULL "
                "WHERE event_id_lo = ? AND event_id_hi = ? AND method_version = ?",
                (
                    reasons,
                    evidence_fingerprint,
                    actor_value,
                    max(current_time, row[3]),
                    *key,
                ),
            )
    return key


def retract_possible_same(
    conn: sqlite3.Connection,
    left: str,
    right: str,
    *,
    actor: str,
    method_version: str = DEFAULT_METHOD_VERSION,
    now: int | None = None,
) -> tuple[str, str, str]:
    """Retract one method's original pair, preserving evidence and event rows.

    A missing relation between existing events creates a retracted tombstone
    with no prior evidence. Repeated retracts are no-ops. Merged endpoints may
    still be retracted by their original IDs; they are never redirected.
    """
    lo, hi = _pair(left, right)
    method = _label(method_version, "method_version")
    actor_value = _label(actor, "actor")
    current_time = _now(now)
    key = (lo, hi, method)
    _enable_foreign_keys(conn)
    with _atomic(conn):
        _require_schema(conn)
        _require_events(conn, lo, hi, active=False)
        row = conn.execute(
            f"SELECT status, updated_at FROM {_TABLE} "
            "WHERE event_id_lo = ? AND event_id_hi = ? AND method_version = ?",
            key,
        ).fetchone()
        if row is None:
            conn.execute(
                f"INSERT INTO {_TABLE} (event_id_lo, event_id_hi, method_version, status, "
                "reason_codes, evidence_fingerprint, actor, created_at, updated_at, retracted_at) "
                "VALUES (?, ?, ?, 'retracted', '[]', '', ?, ?, ?, ?)",
                (*key, actor_value, current_time, current_time, current_time),
            )
        elif row[0] != "retracted":
            changed_at = max(current_time, row[1])
            conn.execute(
                f"UPDATE {_TABLE} SET status = 'retracted', actor = ?, "
                "updated_at = ?, retracted_at = ? "
                "WHERE event_id_lo = ? AND event_id_hi = ? AND method_version = ?",
                (actor_value, changed_at, changed_at, *key),
            )
    return key


def active_possible_same_pairs(
    conn: sqlite3.Connection, *, method_version: str | None = None
) -> list[tuple[str, str]]:
    """Read distinct active original pairs; do not install schema or group reports.

    A later hard merge hides stale edges from this read API without rewriting
    or deleting their stored IDs. With no method filter, any active method can
    keep a pair visible; retracting another method does not remove that assertion.
    """
    parameters = (
        () if method_version is None else (_label(method_version, "method_version"),)
    )
    _require_schema(conn)
    method_filter = " AND r.method_version = ?" if parameters else ""
    rows = conn.execute(
        f"SELECT DISTINCT r.event_id_lo, r.event_id_hi FROM {_TABLE} AS r "
        "JOIN events AS lo ON lo.event_id = r.event_id_lo "
        "JOIN events AS hi ON hi.event_id = r.event_id_hi "
        "WHERE r.status = 'active' AND lo.merge_state = 'active' AND lo.merged_into IS NULL "
        "AND hi.merge_state = 'active' AND hi.merged_into IS NULL"
        + method_filter
        + " ORDER BY r.event_id_lo, r.event_id_hi",
        parameters,
    ).fetchall()
    return [(row[0], row[1]) for row in rows]
