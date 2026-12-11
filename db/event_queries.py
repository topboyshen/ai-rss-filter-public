"""Read canonical events and their public evidence, including merged descendants."""

import logging
import math
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

from db.event_core import EventCoreConflictError, canonical_event_group, canonical_event_id
from db.feed_config import _strategy_where_clause
from db.query_support import locked_read_connection
from scoring_provenance import PUBLIC_SCORE_PATHS

logger = logging.getLogger(__name__)


def get_event_identity_for_link(link: str) -> Dict[str, Any]:
    """Return the canonical persisted event identity for one cached article."""
    normalized = str(link or "").strip()
    if not normalized:
        return {}
    with locked_read_connection() as conn:
        try:
            row = conn.execute(
                "SELECT event_id FROM news_cache WHERE link = ?", (normalized,)
            ).fetchone()
            if row is None or not str(row[0] or "").strip():
                row = conn.execute(
                    "SELECT event_id FROM backtest_signals WHERE link = ? "
                    "AND COALESCE(event_id, '') <> '' "
                    "ORDER BY available_at DESC, id DESC LIMIT 1",
                    (normalized,),
                ).fetchone()
            if row is None or not str(row[0] or "").strip():
                return {}
            root = canonical_event_id(conn, str(row[0]))
            event = conn.execute(
                "SELECT event_id, version, event_type, direction, priority, "
                "occurred_at, merge_state FROM events WHERE event_id = ?",
                (root,),
            ).fetchone()
        except (sqlite3.OperationalError, KeyError, EventCoreConflictError):
            return {}
        return dict(event) if event else {}


def get_canonical_event(event_id: str) -> Dict[str, Any]:
    """Read one canonical event without inventing or mutating an identity."""
    value = str(event_id or "").strip()
    if not value:
        return {}
    with locked_read_connection() as conn:
        try:
            root = canonical_event_id(conn, value)
            row = conn.execute(
                "SELECT * FROM events WHERE event_id = ?", (root,)
            ).fetchone()
        except (sqlite3.OperationalError, KeyError, EventCoreConflictError):
            return {}
        return dict(row) if row else {}


def _public_evidence_filter(conn: sqlite3.Connection) -> tuple[str, tuple[str, ...]]:
    # A legacy cache may predate score provenance. Never invent a score path for it.
    if not any(row[1] == "score_path" for row in conn.execute("PRAGMA table_info(news_cache)")):
        return "", ()
    paths = tuple(sorted(PUBLIC_SCORE_PATHS))
    placeholders = ",".join("?" for _ in paths)
    return (
        " WHERE NOT EXISTS ("
        "SELECT 1 FROM news_cache AS cached_source "
        "WHERE cached_source.link = evidence.source_uri "
        "AND LOWER(TRIM(COALESCE(cached_source.score_path, ''))) "
        f"NOT IN ({placeholders}))",
        paths,
    )


def get_events(
    cfg: Optional[Dict] = None,
    hours: int = 24,
    limit: int = 20,
    min_score: Optional[float] = None,
    direction: Optional[str] = None,
) -> List[Tuple]:
    try:
        bounded_hours = max(1, min(168, int(hours)))
    except (TypeError, ValueError):
        bounded_hours = 24
    try:
        bounded_limit = max(1, min(50, int(limit)))
    except (TypeError, ValueError):
        bounded_limit = 20
    bounded_min_score: Optional[float] = None
    if min_score is not None:
        bounded_min_score = float(min_score)
        if (
            not math.isfinite(bounded_min_score)
            or not 0 <= bounded_min_score <= 10
        ):
            raise ValueError("min_score must be a finite number in 0..10")
    direction_aliases = {
        "看多": ("看多", "多", "bullish", "📈"),
        "看空": ("看空", "空", "bearish", "📉"),
        "中性": ("中性", "neutral", "⚖️", "⚡"),
    }
    normalized_direction = str(direction or "").strip()
    if normalized_direction and normalized_direction not in direction_aliases:
        raise ValueError("direction must be 看多, 看空, or 中性")
    cutoff = int(time.time()) - bounded_hours * 3600
    with locked_read_connection() as conn:
        public_evidence_clause, public_evidence_params = _public_evidence_filter(conn)
        params: List[Any] = [cutoff]
        event_filter_clause = ""
        if bounded_min_score is not None:
            event_filter_clause += " AND priority >= ?"
            params.append(bounded_min_score)
        if normalized_direction:
            aliases = direction_aliases[normalized_direction]
            placeholders = ",".join("?" for _ in aliases)
            event_filter_clause += (
                f" AND LOWER(TRIM(direction)) IN ({placeholders})"
            )
            params.extend(alias.lower() for alias in aliases)
        strategy_clause = _strategy_where_clause(cfg, params)
        # Keep the public feed to one bounded result query.  The recursive
        # group retains evidence from audited merge descendants, while the
        # window and aggregate replace per-event evidence materialization.
        rows = conn.execute(
            "WITH RECURSIVE selected_events AS ("
            "  SELECT event_id, title, priority, event_type, direction, first_seen_at, last_seen_at "
            "  FROM events WHERE merge_state = 'active' AND last_seen_at > ?" +
            event_filter_clause +
            strategy_clause +
            "  ORDER BY priority DESC, last_seen_at DESC, event_id ASC LIMIT ?"
            "), event_group(root_event_id, member_event_id) AS ("
            "  SELECT event_id, event_id FROM selected_events "
            "  UNION "
            "  SELECT event_group.root_event_id, child.event_id FROM events AS child "
            "  JOIN event_group ON child.merged_into = event_group.member_event_id"
            "), ranked_evidence AS ("
            "  SELECT event_group.root_event_id, evidence.source_uri, "
            "         evidence.source_name, evidence.excerpt, evidence.snapshot_text, "
            "         ROW_NUMBER() OVER ("
            "           PARTITION BY event_group.root_event_id "
            "           ORDER BY evidence.reliability DESC, evidence.observed_at ASC, "
            "                    evidence.evidence_id ASC"
            "         ) AS evidence_rank "
            # Drive evidence lookups from the bounded event page. SQLite
            # otherwise may scan all evidence before applying this join.
            "  FROM event_group CROSS JOIN event_evidence AS evidence "
            "    ON evidence.event_id = event_group.member_event_id" +
            public_evidence_clause +
            "), canonical_evidence AS ("
            "  SELECT root_event_id, source_uri, "
            "         CASE WHEN excerpt <> '' THEN excerpt ELSE snapshot_text END AS summary "
            "  FROM ranked_evidence WHERE evidence_rank = 1"
            "), source_counts AS ("
            "  SELECT root_event_id, COUNT(DISTINCT CASE "
            "           WHEN source_name <> '' THEN NULLIF(TRIM(source_name), '') "
            "           ELSE NULLIF(TRIM(source_uri), '') END) AS source_count "
            "  FROM ranked_evidence GROUP BY root_event_id"
            ") "
            "SELECT selected.event_id, selected.title, "
            "       COALESCE(canonical.source_uri, ''), "
            "       SUBSTR(COALESCE(canonical.summary, ''), 1, 8000), "
            "       selected.priority, selected.event_type, "
            "       COALESCE(source_counts.source_count, 0), "
            "       selected.first_seen_at, selected.last_seen_at, selected.direction "
            "FROM selected_events AS selected "
            "JOIN canonical_evidence AS canonical "
            "  ON canonical.root_event_id = selected.event_id "
            "JOIN source_counts ON source_counts.root_event_id = selected.event_id "
            "ORDER BY selected.priority DESC, selected.last_seen_at DESC, "
            "         selected.event_id ASC",
            tuple(params + [bounded_limit, *public_evidence_params]),
        ).fetchall()
        return [
            (
                str(row[0]),
                str(row[1]),
                str(row[2] or ""),
                str(row[3] or ""),
                float(row[4] or 0.0),
                str(row[5] or ""),
                int(row[6] or 0),
                int(row[7] or 0),
                int(row[8] or 0),
                str(row[9] or "中性"),
            )
            for row in rows
        ]


def get_event_articles(event_id: str) -> List[Tuple]:
    with locked_read_connection() as conn:
        try:
            group = canonical_event_group(conn, event_id)
        except (KeyError, ValueError, EventCoreConflictError):
            return []
        placeholders = ",".join("?" for _ in group)
        rows = conn.execute(
            "SELECT ev.source_uri, ev.source_name, ev.claim_text, e.priority, "
            "COALESCE(ev.announcement_at, ev.observed_at) "
            "FROM event_evidence AS ev JOIN events AS e ON e.event_id = ev.event_id "
            "WHERE ev.event_id IN (" + placeholders + ") "
            "ORDER BY e.priority DESC, ev.observed_at DESC",
            group,
        ).fetchall()
        return [tuple(r) for r in rows]


def get_event_references(event_ids: set[str]) -> dict[str, tuple[str, int]]:
    """Resolve a digest batch on one connection, retaining partial legacy results."""
    references: Dict[str, tuple[str, int]] = {}
    try:
        from db.database import get_read_only_connection

        # Read-only resolution deliberately does not hold the process-wide DB
        # write lock.  This helper is also used after queries which already
        # released that non-reentrant lock.
        with get_read_only_connection() as conn:
            for event_id in event_ids:
                try:
                    canonical_id = canonical_event_id(conn, event_id)
                    row = conn.execute(
                        "SELECT version FROM events WHERE event_id = ?",
                        (canonical_id,),
                    ).fetchone()
                    if row:
                        references[event_id] = (canonical_id, max(1, int(row[0])))
                except (KeyError, TypeError, ValueError):
                    continue
    except Exception:
        # Legacy databases have no event core yet.  Their rows are handled by
        # the explicitly named title fallback below, never by an invented ID.
        logger.debug("Event-core dedupe resolution unavailable", exc_info=True)
    return references


def get_article_evidence_snapshots(event_ids: list[str]) -> list[sqlite3.Row]:
    """Return frozen article evidence in briefing order, never inferred claims."""
    from db.database import get_read_only_connection

    placeholders = ",".join("?" for _ in event_ids)
    with get_read_only_connection() as conn:
        table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='event_evidence'"
        ).fetchone()
        if not table:
            return []
        return conn.execute(
            "SELECT event_id, snapshot_text "
            f"FROM event_evidence WHERE event_id IN ({placeholders}) "
            "AND mapping_id IS NULL AND source_type = 'article' "
            "AND claim_key GLOB 'article_snapshot:*' "
            "AND stance = 'supports' "
            "ORDER BY reliability DESC, created_at ASC",
            tuple(event_ids),
        ).fetchall()
