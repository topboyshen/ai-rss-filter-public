"""Optional additive indexes for bounded event-report history reads.

These are performance aids, not part of the event-core required-object set.
An older release may therefore continue validating and reading the database.
"""
from __future__ import annotations

import re
import sqlite3

from db.event_core import EventCoreSchemaError

HISTORY_INDEX_NAME = "idx_event_evidence_unbound_event_observed"
_HISTORY_INDEX_SQL = (
    f"CREATE INDEX {HISTORY_INDEX_NAME} "
    "ON event_evidence(event_id, observed_at, evidence_id) WHERE mapping_id IS NULL"
)


RADAR_INDEX_NAME = "idx_events_radar_early"
_RADAR_INDEX_SQL = (
    # A second, small keyset stream for announcements dated at a future
    # Shanghai midnight. Source verification is performed at read time.
    f"CREATE INDEX {RADAR_INDEX_NAME} ON events(available_at DESC, priority DESC, event_id DESC) "
    "WHERE merge_state = 'active' AND occurred_at > available_at AND available_at > 0 AND occurred_at % 86400 = 57600"
)
_INDEXES = (
    (HISTORY_INDEX_NAME, "event_evidence", _HISTORY_INDEX_SQL),
    (RADAR_INDEX_NAME, "events", _RADAR_INDEX_SQL),
)


def _normalized_sql(value: object) -> str:
    sql = str(value or "").strip().rstrip(";").lower()
    sql = re.sub(r"\bif\s+not\s+exists\b", "", sql)
    return re.sub(r"\s+", "", sql)


def _existing_index_is_valid(conn: sqlite3.Connection, name: str, table: str, ddl: str) -> bool:
    objects = conn.execute(
        "SELECT type, tbl_name, sql FROM sqlite_master WHERE name = ? COLLATE NOCASE",
        (name,),
    ).fetchall()
    if not objects:
        return False
    if len(objects) != 1 or (
        str(objects[0][0]) != "index"
        or str(objects[0][1]) != table
        or _normalized_sql(objects[0][2]) != _normalized_sql(ddl)
        or re.findall(r"'[^']*'", str(objects[0][2])) != re.findall(r"'[^']*'", ddl)
    ):
        raise EventCoreSchemaError(
            f"incompatible optional event-report index: {name}"
        )
    return True


def init_event_report_indexes(conn: sqlite3.Connection) -> None:
    """Add the history and early disclosure indexes, rejecting a conflicting existing object.

    Run only after the caller's strict event-core startup preflight and schema
    initialization. No rows, required schema objects or migration markers change.
    Verification precedes DDL and repeats afterwards, so a concurrent creator
    cannot make ``IF NOT EXISTS`` silently accept a wrong definition.
    """
    missing = [spec for spec in _INDEXES if not _existing_index_is_valid(conn, *spec)]
    for name, table, ddl in missing:
        conn.execute(ddl.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1))
        if not _existing_index_is_valid(conn, name, table, ddl):
            raise EventCoreSchemaError(f"event-report index was not installed: {name}")
