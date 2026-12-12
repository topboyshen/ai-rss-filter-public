"""Read-only quality snapshot for the stable event core replay lanes.

The snapshot is deliberately separate from event enrichment.  In particular,
this module must not be folded into ``services.event_enrichment`` or
``db.database``: both source files participate in the persisted mapping
contract hash, while observability must never create a new replay generation.

Queue depth describes durable work that is currently waiting to be
reconciled.  Ledger coverage describes audit coverage for the current mapping
generation and live forward-only article evidence/event versions. Neither measure is a model
accuracy, mapping correctness, market-performance, or trading-validity claim.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import time
from typing import Any

from db.database import get_read_only_connection
from services.event_enrichment import (
    _MAPPING_REPLAY_MAX_ATTEMPTS,
    _article_cohort_sql,
    _eligible_dirty_mapping_roots_sql,
    _mapping_contract_version,
    _same_generation_mapping_version_params,
    _same_generation_mapping_version_sql,
)


logger = logging.getLogger(__name__)

SNAPSHOT_VERSION = 1

_RESOLVED_ROOTS_CTE = (
    "WITH RECURSIVE event_roots(origin_event_id, root_event_id, depth) AS ("
    " SELECT event_id, event_id, 0 FROM events"
    " UNION ALL"
    " SELECT walk.origin_event_id, parent.merged_into, walk.depth + 1"
    " FROM event_roots AS walk JOIN events AS parent"
    " ON parent.event_id = walk.root_event_id"
    " WHERE parent.merged_into IS NOT NULL AND walk.depth < 64"
    "), resolved_roots AS ("
    " SELECT walk.origin_event_id, root.event_id AS root_event_id,"
    " root.version AS root_event_version"
    " FROM event_roots AS walk JOIN events AS root"
    " ON root.event_id = walk.root_event_id"
    " WHERE root.merge_state = 'active' AND root.merged_into IS NULL"
    "), eligible_markers AS ("
    " SELECT root_event_id, dirty_at FROM event_mapping_replay_dirty_roots"
    " WHERE root_event_id IN ("
    + _eligible_dirty_mapping_roots_sql(include_legacy=False)
    + "))"
)


def _integer(value: object, name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(f"{name} must be an integer")
    if parsed < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return parsed


def _age_label(seconds: int, depth: int) -> str:
    if depth <= 0:
        return "无排队"
    if seconds < 60:
        return "不足 1 分钟"
    if seconds < 3600:
        return f"{seconds // 60} 分钟"
    hours, remainder = divmod(seconds, 3600)
    if hours < 24:
        return f"{hours} 小时 {remainder // 60} 分钟"
    return f"{hours // 24} 天 {hours % 24} 小时"


def unavailable_event_replay_snapshot(*, sampled_at: int | None = None) -> dict[str, Any]:
    """Return a public-safe fail-closed snapshot without leaking DB details."""
    try:
        timestamp = (
            int(time.time())
            if sampled_at is None
            else _integer(sampled_at, "sampled_at")
        )
    except (TypeError, ValueError, OverflowError):
        timestamp = int(time.time())
    return {
        "version": SNAPSHOT_VERSION,
        "available": False,
        "state": "unknown",
        "state_label": "处理状态暂不可核验",
        "sampled_at": timestamp,
        "latest_event_available_at": None,
        "active_events": None,
        "mapping_contract_hash": "",
        "active_equities": None,
        "mapping_dirty_roots": None,
        "mapping_dirty_oldest_age_seconds": None,
        "mapping_dirty_oldest_age_label": "暂不可核验",
        "mapping_queue_membership_token": None,
        "graph_dirty_roots": None,
        "graph_dirty_oldest_age_seconds": None,
        "graph_dirty_oldest_age_label": "暂不可核验",
        "graph_queue_membership_token": None,
        "eligible_evidence": None,
        "terminal_evidence": None,
        "settled_evidence": None,
        "unsettled_evidence": None,
        "failed_evidence": None,
        "exhausted_groups": None,
        "coverage_ratio": None,
    }


def _queue_snapshot(conn: sqlite3.Connection, sampled_at: int) -> dict[str, int | None]:
    row = conn.execute(
        _RESOLVED_ROOTS_CTE
        + ", mapping_markers AS ("
        " SELECT dirty.root_event_id AS marker_id, roots.root_event_id, dirty.dirty_at"
        " FROM eligible_markers AS dirty"
        " JOIN resolved_roots AS roots ON roots.origin_event_id = dirty.root_event_id"
        "), mapping_groups AS ("
        " SELECT root_event_id, MIN(dirty_at) AS dirty_at"
        " FROM mapping_markers GROUP BY root_event_id"
        "), graph_markers AS ("
        " SELECT dirty.root_event_id AS marker_id, roots.root_event_id, dirty.dirty_at"
        " FROM event_similarity_replay_dirty_roots AS dirty"
        " JOIN resolved_roots AS roots ON roots.origin_event_id = dirty.root_event_id"
        "), graph_groups AS ("
        " SELECT root_event_id, MIN(dirty_at) AS dirty_at"
        " FROM graph_markers GROUP BY root_event_id"
        ")"
        " SELECT"
        " (SELECT COUNT(*) FROM events WHERE merge_state = 'active'"
        "  AND merged_into IS NULL) AS active_events,"
        " (SELECT MAX(available_at) FROM events WHERE merge_state = 'active'"
        "  AND merged_into IS NULL AND available_at <= ?) AS latest_available_at,"
        " (SELECT COUNT(*) FROM eligible_markers) AS mapping_raw,"
        " (SELECT COUNT(*) FROM mapping_markers) AS mapping_resolved,"
        " (SELECT COUNT(*) FROM mapping_groups) AS mapping_groups,"
        " (SELECT MIN(dirty_at) FROM mapping_groups) AS mapping_oldest,"
        " (SELECT COUNT(*) FROM event_similarity_replay_dirty_roots) AS graph_raw,"
        " (SELECT COUNT(*) FROM graph_markers) AS graph_resolved,"
        " (SELECT COUNT(*) FROM graph_groups) AS graph_groups,"
        " (SELECT MIN(dirty_at) FROM graph_groups) AS graph_oldest,"
        " (SELECT group_concat(root_event_id, '|') FROM"
        "  (SELECT root_event_id FROM mapping_groups ORDER BY root_event_id))"
        " AS mapping_members,"
        " (SELECT group_concat(root_event_id, '|') FROM"
        "  (SELECT root_event_id FROM graph_groups ORDER BY root_event_id))"
        " AS graph_members",
        (sampled_at,),
    ).fetchone()
    if row is None:
        raise RuntimeError("event replay queue snapshot is missing")
    mapping_raw = _integer(row[2], "mapping_raw")
    mapping_resolved = _integer(row[3], "mapping_resolved")
    graph_raw = _integer(row[6], "graph_raw")
    graph_resolved = _integer(row[7], "graph_resolved")
    if mapping_raw != mapping_resolved or graph_raw != graph_resolved:
        raise RuntimeError("event replay queue contains an unresolved root")

    def oldest_age(raw_value: object, depth: int, name: str) -> int:
        if depth == 0:
            if raw_value is not None:
                raise RuntimeError(f"{name} has an age without queued work")
            return 0
        timestamp = _integer(raw_value, name)
        if timestamp > sampled_at:
            raise RuntimeError(f"{name} is in the future")
        return sampled_at - timestamp

    mapping_groups = _integer(row[4], "mapping_groups")
    graph_groups = _integer(row[8], "graph_groups")

    def membership_token(raw_value: object, depth: int, name: str) -> int:
        if depth == 0:
            if raw_value not in (None, ""):
                raise RuntimeError(f"{name} has members without queued work")
            return 0
        members = str(raw_value or "")
        if not members or members.count("|") + 1 != depth:
            raise RuntimeError(f"{name} membership is inconsistent")
        # The 52-bit value remains an exact Prometheus/IEEE-754 integer. Zero
        # is reserved for an empty queue.
        return int(hashlib.sha256(members.encode("utf-8")).hexdigest()[:13], 16) + 1

    return {
        "active_events": _integer(row[0], "active_events"),
        "latest_event_available_at": (
            None
            if row[1] is None
            else _integer(row[1], "latest_event_available_at")
        ),
        "mapping_dirty_roots": mapping_groups,
        "mapping_dirty_oldest_age_seconds": oldest_age(
            row[5], mapping_groups, "mapping_oldest"
        ),
        "mapping_queue_membership_token": membership_token(
            row[10], mapping_groups, "mapping"
        ),
        "graph_dirty_roots": graph_groups,
        "graph_dirty_oldest_age_seconds": oldest_age(
            row[9], graph_groups, "graph_oldest"
        ),
        "graph_queue_membership_token": membership_token(
            row[11], graph_groups, "graph"
        ),
    }


def _ledger_snapshot(
    conn: sqlite3.Connection,
    mapping_contract: str,
) -> dict[str, int | float]:
    row = conn.execute(
        _RESOLVED_ROOTS_CTE
        + ", current_inputs AS ("
        " SELECT evidence.evidence_id, evidence.version AS evidence_version,"
        " roots.root_event_id, roots.root_event_version"
        " FROM event_evidence AS evidence JOIN resolved_roots AS roots"
        " ON roots.origin_event_id = evidence.event_id"
        " WHERE evidence.mapping_id IS NULL"
        f" AND {_article_cohort_sql('evidence', include_legacy=False)}"
        "), mapping_dirty AS ("
        " SELECT DISTINCT roots.root_event_id"
        " FROM eligible_markers AS dirty"
        " JOIN resolved_roots AS roots ON roots.origin_event_id = dirty.root_event_id"
        # The worker accepts any terminal in this generation. Exhausted inputs
        # independently block migration even when another fingerprint succeeded.
        "), per_input AS ("
        " SELECT inputs.evidence_id, inputs.root_event_id,"
        " MAX(CASE WHEN replay.status IN ('mapped', 'no_match') THEN 1 ELSE 0 END) AS done,"
        " MAX(CASE WHEN replay.status = 'failed' THEN replay.attempts ELSE 0 END) AS failures"
        " FROM current_inputs AS inputs"
        " LEFT JOIN event_mapping_replay_ledger AS replay"
        " ON replay.evidence_id = inputs.evidence_id"
        " AND replay.evidence_version = inputs.evidence_version"
        " AND replay.root_event_id = inputs.root_event_id"
        " AND replay.root_event_version = inputs.root_event_version"
        f" AND {_same_generation_mapping_version_sql('replay.mapping_version')}"
        " GROUP BY inputs.evidence_id, inputs.root_event_id"
        ")"
        " SELECT COUNT(*) AS eligible,"
        " COALESCE(SUM(done), 0) AS terminal,"
        " COUNT(CASE WHEN done AND dirty.root_event_id IS NULL AND failures < ?"
        " THEN 1 END) AS settled,"
        " COUNT(CASE WHEN NOT done AND failures > 0 THEN 1 END) AS failed,"
        " COUNT(DISTINCT CASE WHEN failures >= ? THEN item.root_event_id END) AS exhausted_groups"
        " FROM per_input AS item LEFT JOIN mapping_dirty AS dirty"
        " ON dirty.root_event_id = item.root_event_id",
        (
            *_same_generation_mapping_version_params(mapping_contract),
            _MAPPING_REPLAY_MAX_ATTEMPTS,
            _MAPPING_REPLAY_MAX_ATTEMPTS,
        ),
    ).fetchone()
    if row is None:
        raise RuntimeError("event mapping replay ledger snapshot is missing")
    eligible = _integer(row[0], "eligible_evidence")
    terminal = _integer(row[1], "terminal_evidence")
    settled = _integer(row[2], "settled_evidence")
    failed = _integer(row[3], "failed_evidence")
    exhausted = _integer(row[4], "exhausted_groups")
    if (
        terminal > eligible
        or settled > terminal
        or failed > eligible
        or terminal + failed > eligible
    ):
        raise RuntimeError("event replay ledger aggregate is inconsistent")
    unsettled = eligible - settled
    return {
        "eligible_evidence": eligible,
        "terminal_evidence": terminal,
        "settled_evidence": settled,
        "unsettled_evidence": unsettled,
        "failed_evidence": failed,
        "exhausted_groups": exhausted,
        "coverage_ratio": 1.0 if eligible == 0 else settled / eligible,
    }


def collect_event_replay_observability(
    conn: sqlite3.Connection,
    *,
    sampled_at: int | None = None,
) -> dict[str, Any]:
    """Collect one snapshot using the caller's existing SQLite transaction."""
    timestamp = int(time.time()) if sampled_at is None else _integer(
        sampled_at, "sampled_at"
    )
    mapping_contract, active_equities = _mapping_contract_version(conn)
    queues = _queue_snapshot(conn, timestamp)
    ledger = _ledger_snapshot(conn, mapping_contract)

    if int(ledger["exhausted_groups"]) > 0:
        state = "blocked"
        state_label = "回放存在已耗尽失败"
    elif int(ledger["failed_evidence"]) > 0:
        state = "attention"
        state_label = "回放存在失败重试"
    elif int(queues["mapping_dirty_roots"]) > 0 or int(
        queues["graph_dirty_roots"]
    ) > 0:
        state = "pending"
        state_label = "映射或相似关系正在等待重放"
    elif int(ledger["unsettled_evidence"]) > 0:
        state = "partial"
        state_label = "队列空闲 · 当前契约账本部分覆盖"
    else:
        state = "clear"
        state_label = "当前无排队中的映射或相似关系更新"

    result: dict[str, Any] = {
        "version": SNAPSHOT_VERSION,
        "available": True,
        "state": state,
        "state_label": state_label,
        "sampled_at": timestamp,
        "mapping_contract_hash": hashlib.sha256(
            str(mapping_contract).encode("utf-8")
        ).hexdigest()[:12],
        "active_equities": _integer(active_equities, "active_equities"),
        **queues,
        **ledger,
    }
    result["mapping_dirty_oldest_age_label"] = _age_label(
        int(result["mapping_dirty_oldest_age_seconds"]),
        int(result["mapping_dirty_roots"]),
    )
    result["graph_dirty_oldest_age_label"] = _age_label(
        int(result["graph_dirty_oldest_age_seconds"]),
        int(result["graph_dirty_roots"]),
    )
    return result


def safe_collect_event_replay_observability(
    conn: sqlite3.Connection,
    *,
    sampled_at: int | None = None,
) -> dict[str, Any]:
    """Collect without allowing a diagnostics failure to break a read page."""
    try:
        return collect_event_replay_observability(conn, sampled_at=sampled_at)
    except Exception as exc:
        logger.warning(
            "Event replay observability unavailable: %s", type(exc).__name__
        )
        return unavailable_event_replay_snapshot(sampled_at=sampled_at)


def load_event_replay_observability(
    *,
    sampled_at: int | None = None,
) -> dict[str, Any]:
    """Open one read transaction and return a fail-soft quality snapshot."""
    timestamp = int(time.time()) if sampled_at is None else _integer(
        sampled_at, "sampled_at"
    )
    try:
        with get_read_only_connection() as conn:
            deadline = time.monotonic() + 2.0
            conn.execute("PRAGMA busy_timeout=250")
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10_000)
            conn.execute("BEGIN")
            try:
                return collect_event_replay_observability(conn, sampled_at=timestamp)
            finally:
                conn.set_progress_handler(None, 0)
                if conn.in_transaction:
                    conn.rollback()
    except Exception as exc:
        logger.warning(
            "Event replay observability read failed: %s", type(exc).__name__
        )
        return unavailable_event_replay_snapshot(sampled_at=timestamp)


def prometheus_event_replay_metrics(snapshot: dict[str, Any]) -> dict[str, float]:
    """Project a snapshot into fail-closed, unlabeled Prometheus scalars."""
    if not snapshot.get("available"):
        return {
            "observability_ok": 0.0,
            "snapshot_age_seconds": -1.0,
            "mapping_dirty_roots": -1.0,
            "mapping_dirty_oldest_marker_age_seconds": -1.0,
            "mapping_queue_membership_token": -1.0,
            "graph_dirty_roots": -1.0,
            "graph_dirty_oldest_marker_age_seconds": -1.0,
            "graph_queue_membership_token": -1.0,
            "eligible_evidence": -1.0,
            "terminal_evidence": -1.0,
            "settled_evidence": -1.0,
            "unsettled_evidence": -1.0,
            "failed_evidence": -1.0,
            "exhausted_groups": -1.0,
            "coverage_ratio": -1.0,
        }
    now = int(time.time())
    sampled_at = int(snapshot["sampled_at"])
    return {
        "observability_ok": 1.0,
        "snapshot_age_seconds": float(max(0, now - sampled_at)),
        "mapping_dirty_roots": float(snapshot["mapping_dirty_roots"]),
        "mapping_dirty_oldest_marker_age_seconds": float(
            snapshot["mapping_dirty_oldest_age_seconds"]
        ),
        "mapping_queue_membership_token": float(
            snapshot["mapping_queue_membership_token"]
        ),
        "graph_dirty_roots": float(snapshot["graph_dirty_roots"]),
        "graph_dirty_oldest_marker_age_seconds": float(
            snapshot["graph_dirty_oldest_age_seconds"]
        ),
        "graph_queue_membership_token": float(
            snapshot["graph_queue_membership_token"]
        ),
        "eligible_evidence": float(snapshot["eligible_evidence"]),
        "terminal_evidence": float(snapshot["terminal_evidence"]),
        "settled_evidence": float(snapshot["settled_evidence"]),
        "unsettled_evidence": float(snapshot["unsettled_evidence"]),
        "failed_evidence": float(snapshot["failed_evidence"]),
        "exhausted_groups": float(snapshot["exhausted_groups"]),
        "coverage_ratio": float(snapshot["coverage_ratio"]),
    }


__all__ = [
    "SNAPSHOT_VERSION",
    "collect_event_replay_observability",
    "load_event_replay_observability",
    "prometheus_event_replay_metrics",
    "safe_collect_event_replay_observability",
    "unavailable_event_replay_snapshot",
]
