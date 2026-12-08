"""Bounded automatic shadow scan for event-layer possible-same edges.

The scan is deliberately opt-in and bounded.  It reads recent active events,
qualifies each pair with the deterministic rules, and (when ``write`` is true)
persists accepted edges through the phase-1 storage API.  It never calls
``merge_events`` and never changes event or evidence rows.

The scan only adds qualified edges.  It does not automatically retract an edge
that later stops qualifying; retraction stays an explicit review action.

This is not a scheduler and it is not wired into startup.  Callers must choose
the window and the write mode explicitly.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any

from db.event_possible_same import (
    DEFAULT_METHOD_VERSION,
    init_event_possible_same_schema,
    upsert_possible_same,
)
from services.event_possible_same_qualify import (
    MAX_OCCURRED_AT_GAP_SECONDS,
    possible_same_evidence_fingerprint,
    qualify_possible_same_pair,
)

DEFAULT_LOOKBACK_SECONDS = 7 * 24 * 60 * 60
DEFAULT_MAX_EVENTS = 200
MAX_SOURCE_URIS = 20


@dataclass
class ShadowScanResult:
    scanned_events: int = 0
    candidate_pairs: int = 0
    qualified_pairs: int = 0
    written_pairs: int = 0
    rejected_pairs: int = 0
    errors: int = 0
    relation_keys: list[tuple[str, str, str]] = field(default_factory=list)
    rejection_reasons: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "scanned_events": self.scanned_events,
            "candidate_pairs": self.candidate_pairs,
            "qualified_pairs": self.qualified_pairs,
            "written_pairs": self.written_pairs,
            "rejected_pairs": self.rejected_pairs,
            "errors": self.errors,
            "relation_keys": [list(key) for key in self.relation_keys],
            "rejection_reasons": dict(sorted(self.rejection_reasons.items())),
        }


def _source_uris(conn, event_id: str) -> list[str]:
    try:
        rows = conn.execute(
            "SELECT DISTINCT source_uri FROM event_evidence "
            "WHERE event_id = ? AND source_uri <> '' "
            "ORDER BY observed_at DESC, source_uri LIMIT ?",
            (event_id, MAX_SOURCE_URIS),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [str(row[0]) for row in rows if str(row[0] or "").strip()]


def _recent_events(
    conn,
    *,
    cutoff: int,
    max_events: int,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT event_id, title, occurred_at, merge_state "
        "FROM events WHERE merge_state = 'active' AND merged_into IS NULL "
        "AND occurred_at >= ? ORDER BY occurred_at DESC, event_id LIMIT ?",
        (cutoff, max_events),
    ).fetchall()
    return [
        {
            "event_id": str(row[0]),
            "title": str(row[1]),
            "occurred_at": int(row[2]),
            "merge_state": str(row[3]),
            "source_uris": _source_uris(conn, str(row[0])),
        }
        for row in rows
    ]


def scan_possible_same_shadow(
    conn,
    *,
    now: int | None = None,
    lookback_seconds: int = DEFAULT_LOOKBACK_SECONDS,
    max_events: int = DEFAULT_MAX_EVENTS,
    actor: str = "possible-same-shadow",
    write: bool = False,
    method_version: str = DEFAULT_METHOD_VERSION,
) -> ShadowScanResult:
    """Qualify recent active-event pairs and optionally persist accepted edges.

    The scan is O(n²) over the bounded event set.  ``max_events`` is a hard
    display-independent cap; increase it only after measuring the run time.
    """
    current = int(time.time()) if now is None else int(now)
    if current < 0:
        raise ValueError("now must be non-negative")
    if isinstance(lookback_seconds, bool) or not isinstance(lookback_seconds, int):
        raise ValueError("lookback_seconds must be an integer")
    if lookback_seconds < 0:
        raise ValueError("lookback_seconds must be non-negative")
    if isinstance(max_events, bool) or not isinstance(max_events, int):
        raise ValueError("max_events must be an integer")
    if max_events < 0:
        raise ValueError("max_events must be non-negative")
    if write:
        init_event_possible_same_schema(conn)

    events = _recent_events(
        conn,
        cutoff=current - lookback_seconds,
        max_events=max_events,
    )
    result = ShadowScanResult(scanned_events=len(events))
    for left_index, left in enumerate(events):
        for right in events[left_index + 1 :]:
            if abs(left["occurred_at"] - right["occurred_at"]) > MAX_OCCURRED_AT_GAP_SECONDS:
                continue
            result.candidate_pairs += 1
            try:
                qualification = qualify_possible_same_pair(left, right)
                if not qualification.qualified:
                    result.rejected_pairs += 1
                    reason = qualification.rejection_reason or "unknown"
                    result.rejection_reasons[reason] = (
                        result.rejection_reasons.get(reason, 0) + 1
                    )
                    continue
                result.qualified_pairs += 1
                if not write:
                    continue
                key = upsert_possible_same(
                    conn,
                    left["event_id"],
                    right["event_id"],
                    reason_codes=qualification.reason_codes,
                    evidence_fingerprint=possible_same_evidence_fingerprint(
                        qualification
                    ),
                    actor=actor,
                    method_version=method_version,
                    now=current,
                )
                result.relation_keys.append(key)
                result.written_pairs += 1
            except Exception:
                result.errors += 1
    return result


__all__ = [
    "DEFAULT_LOOKBACK_SECONDS",
    "DEFAULT_MAX_EVENTS",
    "ShadowScanResult",
    "scan_possible_same_shadow",
]
