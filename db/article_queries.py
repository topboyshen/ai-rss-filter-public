"""Article cache, source sightings, similarity inputs and feed reads."""

import logging
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

from core.source_contract import (
    ARTICLE_CLAIM_PREFIX,
    valid_article_snapshot,
)
from db.event_core import normalize_evidence_text, snapshot_digest
from db.feed_config import _exact_strategy_where_clause, equivalent_feed_urls
from db.query_support import article_source_clause, locked_read_connection, relevant_article_clause
from db.score_explanation import EXPLANATION_COLUMNS
from scoring_provenance import (
    NON_EXPORTABLE_SCORE_PATHS,
    RECOGNIZED_SCORE_PATHS,
    is_fixed_safe_neutral_fields,
    normalize_score_path,
)

logger = logging.getLogger(__name__)

# Single-link and batch callers unpack the same positional cache tuple.
_CACHE_COLUMNS = (
    "title, raw_title, score, tag, logic, created_at, summary, "
    "strategy_version, score_path, score_confidence, direction, "
    f"event_id, event_version, {EXPLANATION_COLUMNS}"
)


_PUBLICATION_PRECISION_RANK = {"datetime": 0, "day": 1, "unknown": 2, "": 3}


def _publication_precision(value: object) -> str:
    precision = str(value or "").strip().lower()
    if precision in {"exact", "time", "timestamp", "datetime"}:
        return "datetime"
    if precision in {"date", "day"}:
        return "day"
    if precision in {"unknown", "none"}:
        return "unknown"
    return precision or "unknown"


def _publication_row_dict(row) -> Dict[str, Any]:
    return {
        "link": str(row[0] or ""),
        "feed_url": str(row[1] or ""),
        "source_date": str(row[2] or ""),
        "first_seen_at": int(row[3] or 0),
        "published_at": int(row[4]) if row[4] is not None else None,
        "published_precision": _publication_precision(row[5]),
    }


def _best_publication_row(rows: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not rows:
        return None
    def key(row):
        precision = row.get("published_precision")
        rank = _PUBLICATION_PRECISION_RANK.get(precision, 4)
        exact_present = 0 if row.get("published_at") is not None else 1
        return (
            rank,
            0 if precision == "datetime" and exact_present == 0 else exact_present,
            int(row.get("first_seen_at") or 0),
            str(row.get("feed_url") or ""),
        )
    return dict(min(rows, key=key))


def get_publication_metadata_for_source(
    link: str, feed_url: str,
) -> Optional[Dict[str, Any]]:
    """Return one source-specific publication observation, or None."""
    normalized = str(link or "").strip()
    source = str(feed_url or "").strip()
    if not normalized or not source:
        return None
    with locked_read_connection() as conn:
        row = conn.execute(
            "SELECT link, feed_url, source_date, first_seen_at, published_at, "
            "published_precision FROM article_publication_metadata "
            "WHERE link = ? AND feed_url = ?",
            (normalized, source),
        ).fetchone()
    return _publication_row_dict(row) if row else None


def get_publication_metadata(link: str) -> Optional[Dict[str, Any]]:
    """Resolve one article's precision across all observed sources."""
    normalized = str(link or "").strip()
    if not normalized:
        return None
    with locked_read_connection() as conn:
        rows = conn.execute(
            "SELECT link, feed_url, source_date, first_seen_at, published_at, "
            "published_precision FROM article_publication_metadata WHERE link = ?",
            (normalized,),
        ).fetchall()
    return _best_publication_row([_publication_row_dict(row) for row in rows])


def get_publication_metadata_by_links(
    links: List[str], feed_urls: Optional[List[str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Resolve publication precision for a bounded batch of article links.

    When ``feed_urls`` is supplied, only observations from that exact source
    set are considered. ``None`` means aggregate across all observed sources.
    """
    uniq = [str(link or "").strip() for link in dict.fromkeys(links or [])]
    uniq = [link for link in uniq if link][:300]
    if not uniq:
        return {}
    sources = None
    if feed_urls is not None:
        sources = [str(url or "").strip() for url in dict.fromkeys(feed_urls or [])]
        sources = [url for url in sources if url][:64]
        if not sources:
            return {}
    placeholders = ",".join("?" for _ in uniq)
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    with locked_read_connection() as conn:
        sql = (
            "SELECT link, feed_url, source_date, first_seen_at, published_at, "
            "published_precision FROM article_publication_metadata "
            f"WHERE link IN ({placeholders})"
        )
        params: List[Any] = list(uniq)
        if sources is not None:
            source_marks = ",".join("?" for _ in sources)
            sql += f" AND feed_url IN ({source_marks})"
            params.extend(sources)
        rows = conn.execute(sql, params).fetchall()
    for row in rows:
        item = _publication_row_dict(row)
        grouped.setdefault(item["link"], []).append(item)
    result = {}
    for link, values in grouped.items():
        best = _best_publication_row(values)
        if best is not None:
            result[link] = best
    return result


def get_terminal_decision(
    link: str, strategy_version: str, feed_url: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Read one durable legal-filter terminal decision for a link."""
    normalized = str(link or "").strip()
    strategy = str(strategy_version or "").strip()
    if not normalized or not strategy:
        return None
    sql = (
        "SELECT link, feed_url, strategy_version, terminal_reason, raw_title, "
        "source_date, first_seen_at, published_at, published_precision, decided_at "
        "FROM article_terminal_decisions WHERE link = ? AND strategy_version = ?"
    )
    params: List[Any] = [normalized, strategy]
    if feed_url is not None:
        sql += " AND feed_url = ?"
        params.append(str(feed_url or "").strip())
    sql += " ORDER BY decided_at DESC, feed_url ASC LIMIT 1"
    with locked_read_connection() as conn:
        row = conn.execute(sql, params).fetchone()
    if not row:
        return None
    return {
        "link": str(row[0] or ""), "feed_url": str(row[1] or ""),
        "strategy_version": str(row[2] or ""),
        "terminal_reason": str(row[3] or ""), "raw_title": str(row[4] or ""),
        "source_date": str(row[5] or ""), "first_seen_at": int(row[6] or 0),
        "published_at": int(row[7]) if row[7] is not None else None,
        "published_precision": _publication_precision(row[8]),
        "decided_at": int(row[9] or 0),
    }


def get_cached_entry(link: str) -> Optional[Tuple]:
    with locked_read_connection() as conn:
        row = conn.execute(
            f"SELECT {_CACHE_COLUMNS} "
            "FROM news_cache WHERE link = ?", (link,)
        ).fetchone()
        return tuple(row) if row else None


def get_cached_entry_meta(link: str) -> Dict[str, Any]:
    with locked_read_connection() as conn:
        row = conn.execute(
            "SELECT score_path, prompt_key, model_name, latency_ms, error_type, "
            "source_tier, strategy_version, score_confidence, direction, "
            f"event_id, event_version, {EXPLANATION_COLUMNS} "
            "FROM news_cache WHERE link = ?",
            (link,),
        ).fetchone()
        return dict(row) if row else {}


def get_cached_entries_by_links(links: List[str]) -> Dict[str, Tuple]:
    """批量读取缓存行，供 process_feed 减少每条目的 SQLite 往返。"""
    if not links:
        return {}
    uniq: List[str] = list(dict.fromkeys(links))
    if len(uniq) > 300:
        uniq = uniq[:300]
    with locked_read_connection() as conn:
        ph = ",".join("?" * len(uniq))
        rows = conn.execute(
            f"SELECT link, {_CACHE_COLUMNS} "
            f"FROM news_cache WHERE link IN ({ph})",
            uniq,
        ).fetchall()
        return {str(r[0]): tuple(r[1:]) for r in rows}


def get_article_sources(link: str) -> List[Dict[str, Any]]:
    """Return every known source for a link without changing legacy rows."""
    normalized_link = str(link or "").strip()
    if not normalized_link:
        return []
    with locked_read_connection() as conn:
        rows = conn.execute(
            "SELECT feed_url, first_seen_at, last_seen_at "
            "FROM article_sources WHERE link = ? "
            "ORDER BY first_seen_at ASC, feed_url ASC",
            (normalized_link,),
        ).fetchall()
        return [dict(row) for row in rows]


def _bound_frozen_signal_title(conn, link: str, strategy: str, event_id: str):
    """Verify an explicit decision-time title binding, or return None if legacy."""
    try:
        rows = conn.execute(
            "SELECT b.claim_key, b.snapshot_hash, base.available_at "
            "FROM backtest_signals AS base JOIN backtest_signal_title_bindings AS b "
            "ON b.ledger_signal_id = base.id "
            "WHERE base.link = ? AND base.strategy_version = ? AND base.event_id = ? "
            "AND base.revision_key = 'base' "
            "ORDER BY base.available_at DESC, base.id DESC LIMIT 2",
            (link, strategy, event_id),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return None
        raise
    if not rows:
        return None
    if len(rows) > 1:
        return "", "ambiguous_title"
    claim_key, snapshot_hash, available_at = tuple(rows[0])
    try:
        available_at = int(available_at)
    except (TypeError, ValueError):
        return "", "invalid_title_snapshot"
    evidence = conn.execute(
        "SELECT claim_key, claim_text, snapshot_text, snapshot_hash, source_type, "
        "mapping_id, observed_at, created_at FROM event_evidence "
        "WHERE event_id = ? AND source_uri = ? AND claim_key = ? LIMIT 1",
        (event_id, link, claim_key),
    ).fetchone()
    if evidence is None:
        return "", "missing_title"
    key, claim, title, digest, source_type, mapping_id, observed, created = tuple(evidence)
    if source_type != "article" or mapping_id is not None:
        return "", "invalid_title_snapshot"
    if key != claim_key or digest != snapshot_hash:
        return "", "invalid_title_snapshot"
    if not valid_article_snapshot(key, claim, title, digest):
        return "", "invalid_title_snapshot"
    if type(observed) is not int or type(created) is not int:
        return "", "invalid_title_snapshot"
    if observed > available_at or created > available_at:
        return "", "future_title_only"
    return title, "bound"


def _frozen_signal_title(conn, link: str, strategy: str, event_id: str) -> tuple[str, str]:
    """Return one title frozen at decision time, or a bounded diagnostic code."""
    if not event_id:
        return "", "missing_event"
    bound = _bound_frozen_signal_title(conn, link, strategy, event_id)
    if bound is not None:
        return bound
    prefix = ARTICLE_CLAIM_PREFIX + "*"
    rows = conn.execute(
        "SELECT e.claim_key, e.claim_text, e.snapshot_text, e.snapshot_hash "
        "FROM backtest_signals AS base JOIN event_evidence AS e "
        "ON e.event_id = base.event_id AND e.source_uri = base.link "
        "WHERE base.link = ? AND base.strategy_version = ? AND base.event_id = ? "
        "AND base.revision_key = 'base' AND e.observed_at <= base.available_at "
        "AND e.created_at <= base.available_at AND e.source_type = 'article' "
        "AND e.mapping_id IS NULL AND e.claim_key GLOB ? LIMIT 2",
        (link, strategy, event_id, prefix),
    ).fetchall()
    # Identical articles may share a URL across strategies. Neither the latest
    # headline nor the text in a new delivery disambiguates earlier snapshots.
    if len(rows) > 1:
        return "", "ambiguous_title"
    if not rows:
        later = conn.execute(
            "SELECT 1 FROM event_evidence AS e JOIN backtest_signals AS base "
            "ON e.event_id = base.event_id AND e.source_uri = base.link "
            "WHERE base.link = ? AND base.strategy_version = ? AND base.event_id = ? "
            "AND base.revision_key = 'base' AND e.source_type = 'article' "
            "AND e.mapping_id IS NULL AND e.claim_key GLOB ? LIMIT 1",
            (link, strategy, event_id, prefix),
        ).fetchone()
        return "", "future_title_only" if later else "missing_title"
    key, claim, title, digest = rows[0]
    if not title or title != claim or title != normalize_evidence_text(title):
        return "", "invalid_title_snapshot"
    if digest != snapshot_digest(title) or key != ARTICLE_CLAIM_PREFIX + digest:
        return "", "invalid_title_snapshot"
    return title, "unique"


def get_latest_signal_verdict(
    link: str, strategy_version: str,
) -> Optional[Dict[str, Any]]:
    """Read the newest frozen verdict for one link and exact strategy.

    The ledger is the long-lived record; ``news_cache`` is a bounded read
    model.  Callers that reuse a decision after cache retention must classify
    it from this row instead of assuming cache absence means no verdict.
    """
    normalized = str(link or "").strip()
    strategy = str(strategy_version or "").strip()
    if not normalized or not strategy:
        return None
    with locked_read_connection() as conn:
        row = conn.execute(
            "SELECT score, score_path, score_confidence, direction, "
            "event_id, event_version, selected, is_similarity_copy, "
            "available_at, irrelevance_veto, veto_tag, veto_logic "
            "FROM backtest_signals "
            "WHERE link = ? AND strategy_version = ? "
            "ORDER BY available_at DESC, id DESC LIMIT 1",
            (normalized, strategy),
        ).fetchone()
        if row is None:
            return None
        verdict = dict(row)
        verdict["raw_title"], verdict["title_status"] = _frozen_signal_title(
            conn, normalized, strategy, row["event_id"],
        )
    verdict["score_path"] = normalize_score_path(verdict.get("score_path"))
    return verdict


def get_latest_signal_veto(
    link: str, strategy_version: str,
) -> Optional[Dict[str, Any]]:
    """Narrow frozen-veto lookup for cache reuse without full ledger replay."""
    normalized = str(link or "").strip()
    strategy = str(strategy_version or "").strip()
    if not normalized or not strategy:
        return None
    with locked_read_connection() as conn:
        row = conn.execute(
            "SELECT irrelevance_veto, veto_tag, veto_logic "
            "FROM backtest_signals "
            "WHERE link = ? AND strategy_version = ? "
            "ORDER BY available_at DESC, id DESC LIMIT 1",
            (normalized, strategy),
        ).fetchone()
    return dict(row) if row is not None else None


def get_latest_signal_score(link: str, strategy_version: str) -> Optional[Tuple[float, str]]:
    """Read the frozen score and path for one link and exact strategy."""
    verdict = get_latest_signal_verdict(link, strategy_version)
    if verdict is None:
        return None
    return (verdict["score"], verdict["score_path"])


def get_latest_signal_score_path(link: str, strategy_version: str = "") -> str:
    verdict = get_latest_signal_score(link, strategy_version)
    return verdict[1] if verdict else ""


def get_direct_equity_mentions_batch(
    raw_titles: list[str], *, limit: int = 5,
) -> list[dict[str, Any]]:
    """Read one master snapshot for final publisher titles, without writes.

    Results stay bound to their exact input title and preserve input order.
    An unavailable master is not an empty successful match. This card-only
    API does not expose event-mapping confidence or investment relevance.
    """
    from db.database import _equity_mention_index, get_read_only_connection
    from db.title_mentions import mention_result, resolve_title_mentions

    titles = [title if isinstance(title, str) else "" for title in raw_titles]
    if not any(title.strip() for title in titles):
        return [mention_result(title, "unavailable", "missing_title") for title in titles]
    try:
        with get_read_only_connection() as conn:
            index = _equity_mention_index(conn)
        return [resolve_title_mentions(title, index, limit=limit) for title in titles]
    except (sqlite3.Error, OSError, RuntimeError):
        logger.warning("Title mentions unavailable: security master could not be read")
        return [
            mention_result(
                title, "unavailable", "master_unavailable" if title.strip() else "missing_title",
            )
            for title in titles
        ]


def get_similarity_identity_rows() -> list[tuple] | None:
    """One read-only master snapshot; no display/mapping decisions or writes."""
    from db.database import get_read_only_connection

    try:
        with get_read_only_connection() as conn:
            return [tuple(row) for row in conn.execute(
                "SELECT security_id, name, ticker, exchange, aliases FROM securities "
                "WHERE is_active = 1 AND lower(asset_type) = 'equity'"
            )]
    except (sqlite3.Error, OSError, RuntimeError):
        logger.warning("Similarity identity unavailable; candidates will be rescored")
        return None


def get_recent_entries(
    hours: Optional[int] = None,
    cfg: Optional[Dict] = None,
    feed_url: Optional[str] = None,
) -> List[Tuple]:
    """Return similarity candidates from the exact effective score contract."""
    hours = hours or (cfg["similarity_window_hours"] if cfg else 72)
    cutoff = int(time.time()) - hours * 3600
    candidate_paths = tuple(sorted(
        RECOGNIZED_SCORE_PATHS - NON_EXPORTABLE_SCORE_PATHS
    ))
    candidate_placeholders = ",".join("?" for _ in candidate_paths)
    candidate_clause = (
        " AND LOWER(TRIM(COALESCE(score_path, ''))) IN "
        f"({candidate_placeholders})"
    )
    params: List[Any] = [cutoff]
    source_clause = ""
    if feed_url:
        source_clause = " AND " + article_source_clause(equivalent_feed_urls(cfg, feed_url), params)
    params.extend(candidate_paths)
    strategy_clause = _exact_strategy_where_clause(cfg, params)
    with locked_read_connection() as conn:
        rows = conn.execute(
            "SELECT link, title, raw_title, score, tag, logic, direction "
            "FROM news_cache WHERE created_at > ?"
            f"{source_clause}{candidate_clause}{strategy_clause} "
            f"AND {relevant_article_clause(conn)} ORDER BY created_at DESC LIMIT 200",
            tuple(params),
        ).fetchall()
        return [
            tuple(r)
            for r in rows
            if not is_fixed_safe_neutral_fields(*tuple(r)[3:7])
        ]


def get_entries_for_cached_rss(
    cfg: dict,
    hours: int = 24,
    limit: int = 20,
    feed_url: Optional[str] = None,
    min_score: Optional[float] = None,
    theme_terms: Optional[Tuple[str, ...]] = None,
    include_event_identity: bool = False,
) -> List[Tuple]:
    """重建 cached_feed：统一查询层高分视图。"""
    from services.intelligence_query import query_feed_tuples

    return query_feed_tuples(
        cfg,
        feed_url=feed_url,
        hours=hours,
        limit=limit,
        preview=False,
        order="recent",
        min_score=min_score,
        theme_terms=theme_terms,
        include_event_identity=include_event_identity,
    )


def get_recent_entries_for_feed_preview(
    cfg: dict,
    hours: int = 24 * 7,
    limit: int = 5,
    feed_url: Optional[str] = None,
    order_by: str = "score",
) -> List[Tuple]:
    """单源可读性兜底：统一查询层观察流视图。"""
    if not feed_url:
        return []
    from services.intelligence_query import query_feed_tuples

    order = "recent" if order_by == "recent" else "score"
    return query_feed_tuples(cfg, feed_url=feed_url, hours=hours, limit=limit, preview=True, order=order)


def get_high_score_articles_with_summary(
    min_score: Optional[float] = None, limit: int = 20, hours: int = 48, cfg: Optional[Dict] = None,
    feed_url: Optional[str] = None,
) -> List[Tuple]:
    from services.intelligence_query import query_summary_tuples

    return query_summary_tuples(
        cfg or {}, min_score=min_score, limit=limit, hours=hours, feed_url=feed_url
    )
