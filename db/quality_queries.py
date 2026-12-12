"""Operational statistics, model quality and frozen feedback reads."""

import json
import time
from typing import Any, Dict, List, Optional, Tuple

from db.feed_config import _strategy_where_clause
from db.llm_budget import status as llm_budget_status
from db.query_support import locked_read_connection
from scoring_provenance import (
    FORMAL_SIGNAL_SCORE_PATHS, INSUFFICIENT_INPUT_SCORE_PATHS,
    FIXED_SAFE_NEUTRAL_SCORE_PATHS, normalize_score_path,
)
from utils.beijing_time import utc_naive_fromtimestamp


def get_stats() -> Optional[Tuple]:
    with locked_read_connection() as conn:
        row = conn.execute(
            "SELECT total_requests, api_calls_made, cache_hits, similarity_hits, "
            "blacklist_hits, fast_pass_hits, filtered_count, passed_count, updated_at "
            "FROM api_stats WHERE id = 1"
        ).fetchone()
        return tuple(row) if row else None


def get_score_distribution(days: int = 7) -> List[Tuple]:
    with locked_read_connection() as conn:
        rows = conn.execute(
            "SELECT date, s10, s9, s8, s7, s6, s5, s4, s3, s2, s1, s0 "
            "FROM score_distribution ORDER BY date DESC LIMIT ?", (days,)
        ).fetchall()
        return [tuple(r) for r in rows]


def get_feed_health() -> List[Tuple]:
    with locked_read_connection() as conn:
        rows = conn.execute(
            "SELECT url, name, last_check, response_time_ms, success, fail, "
            "articles_total, articles_passed, avg_score, last_error, "
            "consecutive_empty_checks, last_nonempty_at "
            "FROM feed_health ORDER BY last_check DESC"
        ).fetchall()
        return [tuple(r) for r in rows]


def get_app_meta(key: str) -> Optional[str]:
    with locked_read_connection() as conn:
        row = conn.execute("SELECT v FROM app_meta WHERE k = ?", (key,)).fetchone()
        return row[0] if row else None


def get_last_full_refresh_ts() -> int:
    v = get_app_meta("last_full_refresh")
    try:
        return int(v) if v else 0
    except (TypeError, ValueError):
        return 0


def get_score_fallback_stats(hours: int = 24) -> Dict[str, Any]:
    """Return fallback health, fixed neutral and insufficient-input counts.

    ``eligible`` and ``fallback_ratio`` deliberately retain their established
    definition: direct model scores plus ``fallback_local`` only. The fixed
    neutral denominator adds fixed-neutral outcomes. The insufficient-input
    share uses all three categories plus insufficient-input outcomes. Cache
    reuse, similarity, local rejects and other paths remain excluded.
    """
    bounded_hours = max(1, min(168, int(hours or 24)))
    cutoff = int(time.time()) - bounded_hours * 3600
    insufficient_paths = tuple(INSUFFICIENT_INPUT_SCORE_PATHS.values())
    safe_neutral_paths = tuple(sorted(FIXED_SAFE_NEUTRAL_SCORE_PATHS))
    safe_neutral_placeholders = ",".join("?" for _ in safe_neutral_paths)
    insufficient_placeholders = ",".join("?" for _ in insufficient_paths)
    with locked_read_connection() as conn:
        row = conn.execute(
            "SELECT "
            "COALESCE(SUM(CASE WHEN LOWER(TRIM(COALESCE(score_path, ''))) "
            "= 'fallback_local' THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN LOWER(TRIM(COALESCE(score_path, ''))) "
            "IN ('llm', 'stage2') THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN LOWER(TRIM(COALESCE(score_path, ''))) "
            f"IN ({safe_neutral_placeholders}) THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN LOWER(TRIM(COALESCE(score_path, ''))) "
            f"IN ({insufficient_placeholders}) THEN 1 ELSE 0 END), 0) "
            "FROM news_cache WHERE created_at >= ?",
            (*safe_neutral_paths, *insufficient_paths, cutoff),
        ).fetchone()
    fallback = int(row[0] or 0) if row else 0
    model_scored = int(row[1] or 0) if row else 0
    safe_neutral = int(row[2] or 0) if row else 0
    insufficient_input = int(row[3] or 0) if row else 0
    eligible = fallback + model_scored
    safe_neutral_denominator = eligible + safe_neutral
    observed = safe_neutral_denominator + insufficient_input
    return {
        "window_hours": bounded_hours,
        "fallback_local": fallback,
        "model_scored": model_scored,
        "eligible": eligible,
        "fallback_ratio": fallback / eligible if eligible else 0.0,
        "safe_neutral": safe_neutral,
        "safe_neutral_denominator": safe_neutral_denominator,
        "safe_neutral_ratio": (
            safe_neutral / safe_neutral_denominator
            if safe_neutral_denominator
            else 0.0
        ),
        "insufficient_input": insufficient_input,
        "insufficient_input_ratio": insufficient_input / observed if observed else None,
    }


# A call has a known cost only when a price was measured.  NULL is unknown, and
# a legacy 0 that consumed tokens is a placeholder price, not a zero cost.
_COST_KNOWN_SQL = (
    "(estimated_cost IS NOT NULL AND "
    "(estimated_cost > 0 OR {flag} = 1 "
    "OR ({flag} IS NULL AND COALESCE(total_tokens, 0) = 0)))"
)


def _selected_window_identities(conn, params, strategy_clause):
    """Count frozen identities once per strategy, after selecting each link's last revision."""
    required = {"id", "available_at", "link", "strategy_version", "selected",
                "is_similarity_copy", "independence_key"}
    if not required.issubset(row[1] for row in conn.execute("PRAGMA table_info(backtest_signals)")):
        return None
    # Match the call window, including its open lower and closed upper bounds.
    # No join to mutable news_cache or to later event merges.
    row = conn.execute(
        "WITH revisions AS (SELECT selected, is_similarity_copy, strategy_version, "
        "COALESCE(NULLIF(independence_key, ''), link) AS identity, "
        "ROW_NUMBER() OVER (PARTITION BY strategy_version, link "
        "ORDER BY available_at DESC, id DESC) AS position "
        "FROM backtest_signals WHERE available_at > ? AND available_at <= ?" + strategy_clause +
        ") SELECT COUNT(*) FROM (SELECT strategy_version, identity FROM revisions "
        "WHERE position=1 AND selected=1 AND is_similarity_copy=0 AND identity != '' "
        "GROUP BY strategy_version, identity)",
        tuple(params),
    ).fetchone()
    return int(row[0])


def get_llm_cost_stats(
    hours: int = 24, cfg: Optional[Dict] = None, *, all_strategies: bool = False,
) -> Dict[str, Any]:
    """Recorded application usage in a fixed rolling window, not provider billing."""
    window_end = int(time.time())
    budget_status = llm_budget_status(cfg)
    cutoff = window_end - hours * 3600
    with locked_read_connection() as conn:
        params: List[Any] = [cutoff, window_end]
        strategy_clause = "" if all_strategies else _strategy_where_clause(cfg, params)
        # Read-only replicas may predate attribution or rate verification.
        # Keep legacy estimates without assuming they had two valid rates.
        columns = {row[1] for row in conn.execute("PRAGMA table_info(llm_call_logs)")}
        usage = "usage_status" if "usage_status" in columns else "'legacy'"
        estimated = _COST_KNOWN_SQL.format(flag="cost_known" if "cost_known" in columns else "NULL")
        verified = (
            "cost_verified=1 AND usage_status='complete' AND estimated_cost IS NOT NULL"
            if {"cost_verified", "usage_status"}.issubset(columns) else "0"
        )
        selected = _selected_window_identities(conn, params, strategy_clause)
        summary = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(total_tokens), 0), "
            "COALESCE(SUM(CASE WHEN " + estimated + " THEN estimated_cost END), 0), "
            "COALESCE(AVG(latency_ms), 0), COALESCE(SUM(CASE WHEN success=0 THEN 1 ELSE 0 END), 0), "
            f"COALESCE(SUM(CASE WHEN COALESCE({usage}, 'legacy') "
            "NOT IN ('complete', 'partial') THEN 1 ELSE 0 END), 0), "
            f"COALESCE(SUM(CASE WHEN {usage}='partial' THEN 1 ELSE 0 END), 0), "
            f"COALESCE(SUM(CASE WHEN success=0 AND COALESCE({usage}, 'legacy') "
            "!='complete' THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(prompt_tokens), 0), COALESCE(SUM(completion_tokens), 0), "
            "COALESCE(SUM(CASE WHEN " + estimated + " THEN 1 ELSE 0 END), 0), "
            f"COUNT(CASE WHEN {verified} THEN 1 END), "
            f"COALESCE(SUM(CASE WHEN {verified} THEN estimated_cost END), 0) "
            "FROM llm_call_logs WHERE timestamp > ? AND timestamp <= ?" + strategy_clause,
            tuple(params),
        ).fetchone()
        by_model = conn.execute(
            "SELECT COALESCE(NULLIF(model_name, ''), backend_name) AS model, COUNT(*), "
            "COALESCE(SUM(total_tokens), 0), "
            "SUM(CASE WHEN " + estimated + " THEN estimated_cost END) "
            "FROM llm_call_logs WHERE timestamp > ? AND timestamp <= ?" + strategy_clause +
            " GROUP BY model ORDER BY COUNT(*) DESC LIMIT 10",
            tuple(params),
        ).fetchall()
        by_purpose = conn.execute(
            "SELECT COALESCE(NULLIF(purpose, ''), 'unknown'), COUNT(*), "
            "COALESCE(SUM(total_tokens), 0), "
            "SUM(CASE WHEN " + estimated + " THEN estimated_cost END) "
            "FROM llm_call_logs WHERE timestamp > ? AND timestamp <= ?" + strategy_clause +
            " GROUP BY purpose ORDER BY COUNT(*) DESC LIMIT 10",
            tuple(params),
        ).fetchall()
    total_calls = int(summary[0] or 0) if summary else 0
    priced_calls = int(summary[10] or 0) if summary else 0
    unpriced_calls = total_calls - priced_calls
    if total_calls == 0 or unpriced_calls == 0:
        cost_status = "known"
    elif priced_calls == 0:
        cost_status = "unknown"
    else:
        cost_status = "partial"
    return {
        "calls": summary[0] if summary else 0,
        "total_tokens": int(summary[1] or 0) if summary else 0,
        # Sum of calls with a measured price only; None when none were priced.
        "estimated_cost": (
            round(float(summary[2] or 0.0), 6) if summary and priced_calls else None
        ),
        "priced_calls": priced_calls,
        "unpriced_calls": unpriced_calls,
        "cost_status": cost_status,
        "avg_latency_ms": round(float(summary[3] or 0.0), 1) if summary else 0.0,
        "failures": int(summary[4] or 0) if summary else 0,
        "unknown_usage_calls": int(summary[5] or 0) if summary else 0,
        "partial_usage_calls": int(summary[6] or 0) if summary else 0,
        "failed_unknown_usage_calls": int(summary[7] or 0) if summary else 0,
        "prompt_tokens": int(summary[8] or 0) if summary else 0,
        "completion_tokens": int(summary[9] or 0) if summary else 0,
        "window_hours": hours,
        "window_start_utc": utc_naive_fromtimestamp(cutoff).isoformat() + "Z",
        "window_end_utc": utc_naive_fromtimestamp(window_end).isoformat() + "Z",
        "all_strategies": all_strategies,
        "selected_window_identities": selected,
        "calls_per_100_selected": round(100 * total_calls / selected, 2) if selected else None,
        "known_cost_calls": int(summary[11]),
        "unknown_cost_calls": total_calls - int(summary[11]),
        "known_estimated_cost": round(float(summary[12]), 6),
        "budget_enforced": budget_status == "enabled",
        "budget_status": budget_status,
        "by_model": [
            (r[0], r[1], int(r[2] or 0), None if r[3] is None else round(float(r[3]), 6))
            for r in by_model
        ],
        "by_purpose": [
            (r[0], r[1], int(r[2] or 0), None if r[3] is None else round(float(r[3]), 6))
            for r in by_purpose
        ],
    }


def get_quality_metrics(hours: int = 24, cfg: Optional[Dict] = None) -> Dict[str, Any]:
    from db.database import get_feed_thresholds

    if cfg is None:
        try:
            from core.config import config
            cfg = config.cfg
        except Exception:
            cfg = {}
    cutoff = int(time.time()) - hours * 3600
    with locked_read_connection() as conn:
        path_rows = conn.execute(
            "SELECT COALESCE(NULLIF(score_path, ''), 'unknown') AS path, COUNT(*) "
            "FROM news_cache WHERE created_at > ? GROUP BY path ORDER BY COUNT(*) DESC",
            (cutoff,),
        ).fetchall()
        tag_source_rows = conn.execute(
            "SELECT COALESCE(NULLIF(tag, ''), '未分类') AS tag, score, "
            "feed_url, score_path "
            "FROM news_cache WHERE created_at > ?",
            (cutoff,),
        ).fetchall()
        err_rows = conn.execute(
            "SELECT COALESCE(NULLIF(error_type, ''), 'none') AS err, COUNT(*) "
            "FROM news_cache WHERE created_at > ? GROUP BY err ORDER BY COUNT(*) DESC",
            (cutoff,),
        ).fetchall()
        latency = conn.execute(
            "SELECT AVG(latency_ms), MAX(latency_ms) FROM news_cache "
            "WHERE created_at > ? AND latency_ms > 0",
            (cutoff,),
        ).fetchone()
        feedback_rows = conn.execute(
            "SELECT label, COUNT(*) FROM article_feedback "
            "WHERE created_at > ? GROUP BY label",
            (cutoff,),
        ).fetchall()
        precision_rows = conn.execute(
            "SELECT s.score, s.label FROM feedback_example_snapshots s "
            "WHERE s.feedback_created_at > ? AND s.feedback_id = ("
            "SELECT latest.id FROM article_feedback latest "
            "WHERE latest.link = s.link "
            "ORDER BY latest.created_at DESC, latest.id DESC LIMIT 1)",
            (cutoff,),
        ).fetchall()
    tag_stats: Dict[str, List[float]] = {}
    for row in tag_source_rows:
        score = row[1]
        if (
            score is None
            or normalize_score_path(row[3]) not in FORMAL_SIGNAL_SCORE_PATHS
        ):
            continue
        if float(score) >= get_feed_thresholds(cfg, row[2] or "")["aggregation"]:
            tag_stats.setdefault(row[0], []).append(float(score))
    tag_rows = sorted(
        ((tag, len(scores), sum(scores) / len(scores)) for tag, scores in tag_stats.items()),
        key=lambda item: item[1],
        reverse=True,
    )[:12]

    precision = {}
    for threshold in (7, 8, 9):
        rows = [r for r in precision_rows if (r[0] or 0) >= threshold]
        good = sum(1 for r in rows if r[1] == "good")
        precision[f"precision_at_{threshold}"] = round(good / len(rows) * 100, 1) if rows else None
        precision[f"precision_n_at_{threshold}"] = len(rows)
        precision[f"precision_good_at_{threshold}"] = good
    return {
        "score_paths": [(r[0], r[1]) for r in path_rows],
        "top_tags": [(r[0], r[1], round(r[2] or 0, 2)) for r in tag_rows],
        "errors": [(r[0], r[1]) for r in err_rows],
        "avg_latency_ms": round((latency[0] or 0), 1) if latency else 0,
        "max_latency_ms": latency[1] or 0 if latency else 0,
        "feedback": [(r[0], r[1]) for r in feedback_rows],
        **precision,
    }


_FEEDBACK_SAMPLES_SQL = (
    "SELECT feedback_id, link, label, target_score, note, "
    "feedback_created_at, raw_title, score, tag, logic, "
    "source_strategy_version, captured_at, snapshot_origin "
    "FROM feedback_example_snapshots s WHERE label = ? "
    "AND s.feedback_id = (SELECT latest.id FROM article_feedback latest "
    "WHERE latest.link = s.link "
    "ORDER BY latest.created_at DESC, latest.id DESC LIMIT 1) "
    "ORDER BY feedback_created_at DESC, feedback_id DESC LIMIT ?"
)


def get_feedback_contract_profile(
    positive_limit: int,
    negative_limit: int,
    cfg: Optional[Dict] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Read both feedback buckets from one SQLite snapshot."""
    limits = {
        "positive": max(0, min(50, int(positive_limit or 0))),
        "negative": max(0, min(50, int(negative_limit or 0))),
    }
    result: Dict[str, List[Dict[str, Any]]] = {
        "positive": [],
        "negative": [],
    }
    with locked_read_connection() as conn:
        conn.execute("BEGIN")
        for bucket, label in (("positive", "good"), ("negative", "bad")):
            if limits[bucket] <= 0:
                continue
            rows = conn.execute(_FEEDBACK_SAMPLES_SQL, (label, limits[bucket])).fetchall()
            result[bucket] = [dict(row) for row in rows]
        conn.rollback()
    return result


def get_scoring_contract_snapshot(strategy_version: str) -> Optional[Dict[str, Any]]:
    with locked_read_connection() as conn:
        row = conn.execute(
            "SELECT * FROM scoring_contract_snapshots WHERE strategy_version = ?",
            (str(strategy_version or ""),),
        ).fetchone()
    if row is None:
        return None
    result = dict(row)
    result["feedback_sample_ids"] = json.loads(
        result.pop("feedback_sample_ids_json")
    )
    result["feedback_snapshot"] = json.loads(
        result.pop("feedback_snapshot_json")
    )
    result["feedback_profile_payload"] = json.loads(
        result.pop("feedback_profile_json")
    )
    return result
