"""Read-only shadow views over phase-1 possible-same storage.

Phase 1 stores the reversible pair and its evidence fingerprint, not a display
model.  These helpers add connected components and peer event views for a
future report/radar integration.  A missing relation schema is treated as an
empty shadow set so display code can roll out before the additive table exists.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from db.event_core import EventCoreSchemaError
from db.event_possible_same import (
    DEFAULT_METHOD_VERSION,
    active_possible_same_pairs as _storage_pairs,
)

POSSIBLE_SAME_LABEL = "事件层可能同一事件（未确认身份）"


def _pairs(
    conn: sqlite3.Connection,
    *,
    method_version: str | None,
) -> list[tuple[str, str]]:
    try:
        return _storage_pairs(conn, method_version=method_version)
    except EventCoreSchemaError:
        return []


def active_possible_same_pairs(
    conn: sqlite3.Connection,
    *,
    event_id: object = None,
    method_version: str | None = DEFAULT_METHOD_VERSION,
) -> list[dict[str, Any]]:
    """Return active pairs, optionally touching one event."""
    selected = None if event_id is None else str(event_id).strip()
    if selected == "":
        raise ValueError("event_id must be non-empty when supplied")
    pairs = _pairs(conn, method_version=method_version)
    if selected is not None:
        pairs = [
            (lo, hi) for lo, hi in pairs if lo == selected or hi == selected
        ]
    return [
        {
            "event_id_lo": lo,
            "event_id_hi": hi,
            "event_ids": (lo, hi),
            "method_version": method_version,
        }
        for lo, hi in pairs
    ]


def active_possible_same_components(
    conn: sqlite3.Connection,
    *,
    method_version: str | None = DEFAULT_METHOD_VERSION,
) -> list[dict[str, Any]]:
    """Return connected components of active shadow edges."""
    pairs = active_possible_same_pairs(conn, method_version=method_version)
    parent: dict[str, str] = {}

    def find(item: str) -> str:
        parent.setdefault(item, item)
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    def union(left: str, right: str) -> None:
        left_root = find(left)
        right_root = find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    for pair in pairs:
        union(pair["event_id_lo"], pair["event_id_hi"])

    grouped: dict[str, list[dict[str, Any]]] = {}
    for pair in pairs:
        grouped.setdefault(find(pair["event_id_lo"]), []).append(pair)

    components = [
        {
            "event_ids": sorted(
                {
                    event_id
                    for entry in entries
                    for event_id in (entry["event_id_lo"], entry["event_id_hi"])
                }
            ),
            "pair_count": len(entries),
            "method_version": method_version,
        }
        for entries in grouped.values()
    ]
    components.sort(key=lambda item: item["event_ids"])
    return components


def possible_same_neighbors(
    conn: sqlite3.Connection,
    *,
    event_id: object,
    method_version: str | None = DEFAULT_METHOD_VERSION,
) -> list[str]:
    """Return active peer event ids for one event, sorted and deduplicated."""
    selected = str(event_id or "").strip()
    if not selected:
        raise ValueError("event_id must be non-empty")
    neighbors: set[str] = set()
    for pair in active_possible_same_pairs(
        conn, event_id=selected, method_version=method_version
    ):
        if pair["event_id_lo"] == selected:
            neighbors.add(pair["event_id_hi"])
        elif pair["event_id_hi"] == selected:
            neighbors.add(pair["event_id_lo"])
    return sorted(neighbors)


def possible_same_peer_events(
    conn: sqlite3.Connection,
    *,
    event_id: object,
    method_version: str | None = DEFAULT_METHOD_VERSION,
) -> list[dict[str, Any]]:
    """Return peer event views for one event, without claiming one identity."""
    selected = str(event_id or "").strip()
    peers = possible_same_neighbors(
        conn, event_id=selected, method_version=method_version
    )
    if not peers:
        return []
    placeholders = ",".join("?" for _ in peers)
    rows = conn.execute(
        "SELECT event_id, title, event_type, direction, priority, occurred_at "
        f"FROM events WHERE event_id IN ({placeholders}) ORDER BY event_id",
        peers,
    ).fetchall()
    return [
        {
            "event_id": str(row[0]),
            "title": str(row[1]),
            "event_type": str(row[2]),
            "direction": str(row[3]),
            "priority": float(row[4]),
            "occurred_at": int(row[5]),
            "method_label": POSSIBLE_SAME_LABEL,
            "rationale": "事件层可能同一事件，不是已确认的事件身份。",
        }
        for row in rows
    ]


__all__ = [
    "POSSIBLE_SAME_LABEL",
    "active_possible_same_components",
    "active_possible_same_pairs",
    "possible_same_neighbors",
    "possible_same_peer_events",
]
