"""Display-only grouping for active event-layer possible-same edges.

The relation truth stays in ``event_possible_same_relations``.  This module
groups report entries after the existing Phase-1/Phase-2 display folds.  It
never rewrites entry identity, never folds radar mainstream rows and never
writes to the database.
"""

from __future__ import annotations

from typing import Any, Iterable

EVENT_POSSIBLE_SAME_NOTE = "事件层可能同一事件（不是已确认的事件身份）"
EVENT_POSSIBLE_SAME_LABEL = "事件层可能同一事件（未确认身份）"


def _entry_priority(entry: dict[str, Any]) -> float:
    try:
        return float(entry.get("priority") or 0)
    except (TypeError, ValueError):
        return 0.0


def _entry_latest(entry: dict[str, Any]) -> int:
    try:
        return int(entry.get("latest_at") or 0)
    except (TypeError, ValueError):
        return 0


def fold_event_possible_same_entries(
    entries: list[dict[str, Any]],
    pairs: Iterable[tuple[str, str]],
) -> tuple[list[dict[str, Any]], int]:
    """Group entries connected by active possible-same pairs.

    Returns ``(folded_entries, groups_folded)``.  The representative keeps its
    original event id; peer ids stay in ``event_possible_same_event_ids``.
    Entries that the Phase-2 title fold already grouped are left unchanged to
    avoid stacking two different "possible-same" labels on one card.
    """
    entry_by_id: dict[str, int] = {}
    for index, entry in enumerate(entries):
        event_id = str(entry.get("event_id") or "").strip()
        if event_id and event_id not in entry_by_id:
            entry_by_id[event_id] = index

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

    connected: set[str] = set()
    for left, right in pairs:
        left_id = str(left or "").strip()
        right_id = str(right or "").strip()
        if left_id in entry_by_id and right_id in entry_by_id:
            union(left_id, right_id)
            connected.update((left_id, right_id))

    if not connected:
        return entries, 0

    groups: dict[str, list[int]] = {}
    for event_id in connected:
        groups.setdefault(find(event_id), []).append(entry_by_id[event_id])

    grouped_indices: set[int] = set()
    replacements: dict[int, dict[str, Any]] = {}
    folded = 0
    for indices in groups.values():
        indices = sorted(set(indices))
        if len(indices) < 2:
            continue
        if any(entries[index].get("possible_same_note") for index in indices):
            continue
        representative_index = max(
            indices,
            key=lambda index: (
                _entry_priority(entries[index]),
                _entry_latest(entries[index]),
                -index,
            ),
        )
        representative = dict(entries[representative_index])
        peers = [entries[index] for index in indices if index != representative_index]
        peer_titles = [
            str(peer.get("title") or "").strip()
            for peer in peers
            if str(peer.get("title") or "").strip()
        ]
        peer_ids = [
            str(peer.get("event_id") or "").strip()
            for peer in peers
            if str(peer.get("event_id") or "").strip()
        ]
        representative["event_possible_same_titles"] = list(
            dict.fromkeys(peer_titles)
        )
        representative["event_possible_same_event_ids"] = list(
            dict.fromkeys(peer_ids)
        )
        representative["event_possible_same_note"] = EVENT_POSSIBLE_SAME_NOTE
        representative["event_possible_same_count"] = len(indices)

        combined_sources: list[Any] = list(representative.get("sources") or [])
        for peer in peers:
            combined_sources.extend(peer.get("sources") or [])
        if combined_sources:
            representative["sources"] = combined_sources[:10]
        try:
            representative["report_count"] = sum(
                max(int(entries[index].get("report_count") or 0), 0)
                for index in indices
            )
        except (TypeError, ValueError):
            pass

        first_index = min(indices)
        replacements[first_index] = representative
        grouped_indices.update(indices)
        folded += 1

    if not replacements:
        return entries, 0

    result: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        if index in replacements:
            result.append(replacements[index])
        elif index in grouped_indices:
            continue
        else:
            result.append(entry)
    return result, folded


__all__ = [
    "EVENT_POSSIBLE_SAME_LABEL",
    "EVENT_POSSIBLE_SAME_NOTE",
    "fold_event_possible_same_entries",
]
