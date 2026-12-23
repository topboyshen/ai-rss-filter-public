"""Historical association validation for AI score quality.

The long-retained ``backtest_signals`` ledger freezes each score, selection
decision, direction and asset mapping at scoring time.  ``future_prices`` then
supports descriptive direction and gross-return association statistics for the
mapped proxy and broad-market benchmark.  These are not execution-aware trading
backtests.  Installations without ledger history use an explicitly labelled,
short-retention legacy-cache fallback while the new cohort accumulates.
"""

from __future__ import annotations

import math
import sqlite3
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, time as datetime_time
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

from core.asset_mapping import get_mapping_version, map_article_to_assets
from core.digest_engine import dedupe_articles
from core.config import load_config
from core.user_feedback import resolve_scoring_contract
from scoring_provenance import scoring_contract_bucket
from db.backtest_queries import get_backtest_article_rows, get_signal_cohort_rows
from db.database import (
    get_feed_thresholds,
    get_future_price,
    _get_future_price_at_offset, _trading_day_after, _is_trading_day_local,
    get_backtest_signals, get_backtest_signal_stats,
)
from services.backtest_html import (
    _render_audited_compatibility_html as _render_audited_compatibility_html,
    _render_score_sample_explanation_html as _render_score_sample_explanation_html,
    render_backtest_compact_html as render_backtest_compact_html,
    render_backtest_html as render_backtest_html,
)
from services.backtest_policy import (
    _MIN_INDEPENDENT_RESULT_DAYS,
    _MIN_STATISTICAL_SAMPLES,
    _OPTIMIZATION_MIN_INDEPENDENT_EVENTS,
    _OPTIMIZATION_MIN_INDEPENDENT_RESULT_DAYS,
    _OPTIMIZATION_MIN_PROXY_COVERAGE,
    _score_optimization_state,
    result_day_interval,
)
from services.quality_bridge_preview import load_bridge_preview
from services.event_outcomes import is_completed_close_price
from scoring_explanation import EXPLANATION_FIELDS
from scoring_provenance import (
    NON_SUBSTANTIVE_SCORE_PATHS,
    RECOGNIZED_SCORE_PATHS,
    normalize_score_path,
)


# The benchmark remains the broad-market comparison series.  A mapped theme's
# own direction/return is measured on its explicit proxy instead of silently
# substituting this benchmark for every theme.
_BENCHMARK_SYMBOL = "sh000001"
_SUPPORTED_BACKTEST_SYMBOLS = {"sh000001", "sz399001", "sz399006"}
_MARKET_TZ = ZoneInfo("Asia/Shanghai")
_MARKET_CLOSE = datetime_time(15, 0)
_WIRE_DUPLICATE_WINDOW_SECONDS = 6 * 3600
_CLOCK_SKEW_SECONDS = 5
_THEME_OBSERVATION_SECONDS = 72 * 3600
_UNKNOWN_THEMES = {
    "", "主题", "未分类", "未映射", "未知", "其他", "其它",
    "无", "无关", "无相关", "无相关标签", "无相关性标签",
    "海外宏观政策", "海外宏观与市场联动",
}


def _observed_theme(mapping: dict[str, Any]) -> str:
    """Reject the mapper's fallback labels, including arbitrary domestic tags."""
    theme = str(mapping.get("mapped_theme") or "").strip()
    if theme in _UNKNOWN_THEMES:
        return ""
    confidence = mapping.get("mapping_confidence")
    if confidence is not None:
        try:
            value = float(confidence)
        except (TypeError, ValueError, OverflowError):
            return ""
        if not 0 <= value <= 1:
            return ""
        # The unmatched path has zero confidence and no proxy. Migrated
        # ledgers can also default confidence to zero for an explicit proxy.
        # Never use the legacy *implicit* benchmark as proof of a match.
        if value == 0 and not (mapping.get("backtest_symbol") and _mapped_backtest_symbol(mapping)):
            return ""
    # A named legacy theme may predate confidence. A matched rule may also
    # lack a price proxy, so a missing proxy alone cannot exclude a theme.
    return theme


def _stable_event_id(value: Any) -> str:
    """Reject legacy headline keys and accept only event-core UUIDs."""
    if not isinstance(value, (str, uuid.UUID)):
        return ""
    try:
        return str(uuid.UUID(str(value).strip()))
    except (AttributeError, TypeError, ValueError):
        return ""


def _mapping_for_article(article: dict[str, Any]) -> dict[str, Any]:
    """Use the point-in-time mapping snapshot when one is available."""
    if article.get("_signal_snapshot"):
        return {
            # Preserve an explicit missing mapping for honest coverage.
            "mapped_theme": article.get("mapped_theme") or "",
            "mapping_confidence": article.get("mapping_confidence"),
            "backtest_symbol": article.get("backtest_symbol"),
        }
    return map_article_to_assets(article)


def _mapped_backtest_symbol(mapping: dict[str, Any]) -> str | None:
    """Resolve a validated close-price proxy from an asset mapping.

    Mappings produced before ``backtest_symbol`` existed fall back to the
    benchmark for compatibility.  An explicit ``None`` means that the current
    collector has no defensible proxy and the asset metric must be skipped.
    """
    if "backtest_symbol" not in mapping:
        return _BENCHMARK_SYMBOL
    raw_symbol = mapping.get("backtest_symbol")
    if not raw_symbol:
        return None
    symbol = str(raw_symbol).strip().casefold()
    return symbol if symbol in _SUPPORTED_BACKTEST_SYMBOLS else None


def _snapshot_direction(row: dict[str, Any] | None) -> int | None:
    """Extract price direction (1/-1/None) from snapshot row."""
    if not row or row.get("change_amt") is None:
        return None
    try:
        value = float(row["change_amt"])
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    return 1 if value > 0 else -1 if value < 0 else 0


def _snapshot_return_pct(row: dict[str, Any] | None) -> float | None:
    """Extract percentage return from snapshot row."""
    if not row or row.get("change_pct") is None:
        return None
    try:
        value = float(row["change_pct"])
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _snapshot_trade_date(row: dict[str, Any] | None) -> str | None:
    """Extract trade date (YYYY-MM-DD) from snapshot row."""
    if not row:
        return None
    value = str(row.get("trade_date") or "").strip()
    return value or None


def _sample_sufficient(total: int, unique_result_days: int) -> bool:
    """Check if sample meets minimum threshold (30 samples, 30 days)."""
    return (
        total >= _MIN_STATISTICAL_SAMPLES
        and unique_result_days >= _MIN_INDEPENDENT_RESULT_DAYS
    )


def _signal_cluster_identity(article: dict[str, Any]) -> str:
    """Return the frozen event identity used for posterior clustering."""
    event_id = _stable_event_id(article.get("event_id"))
    if event_id:
        return f"event:{event_id}"
    # Legacy rows must never merge merely because two headlines normalize to
    # the same text.  A stable link is the narrowest defensible fallback.
    link = str(article.get("link") or "").strip()
    return f"legacy-link:{link}" if link else ""


@lru_cache(maxsize=8192)
def _same_day_snapshot(symbol: str, trade_date: str) -> dict[str, Any] | None:
    """Read the date-keyed ledger; live quotes are not posterior observations."""
    return get_future_price(symbol, trade_date)


@lru_cache(maxsize=16384)
def _future_snapshot(symbol: str, from_date: str, offset_days: int) -> dict[str, Any] | None:
    """Return only the exact calendar-defined future horizon snapshot."""
    return _get_future_price_at_offset(symbol, from_date, offset_days)


@lru_cache(maxsize=16384)
def _strict_revision_price_snapshot(
    symbol: str, from_date: str, offset_days: int
) -> dict[str, Any] | None:
    """Cache the immutable-ledger lookup without the legacy price fallback."""
    return _get_future_price_at_offset(symbol, from_date, offset_days)


def _is_t0_evaluable(ts: int) -> bool:
    """Whether a signal existed before its same-day A-share close.

    Daily closes cannot evaluate a signal published at or after 15:00 without
    look-ahead.  Such a signal keeps its T+1/T+2 observations but contributes no
    T0 sample.
    """
    published = datetime.fromtimestamp(ts, _MARKET_TZ)
    try:
        is_trading_day = _is_trading_day_local(published.date().isoformat())
    except ValueError:
        return False
    return is_trading_day and published.time().replace(tzinfo=None) < _MARKET_CLOSE


def _cluster_rank(article: dict[str, Any]) -> tuple[int, str, int]:
    """Return sort key for article clustering (newest first)."""
    return (
        int(article.get("available_at") or article.get("created_at") or 0),
        str(article.get("link") or ""),
        int(article.get("revision_seq") or 0),
    )


def _expected_result_trade_date(
    article: dict[str, Any], horizon: int
) -> str | None:
    try:
        timestamp = int(article.get("created_at") or article.get("available_at") or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    if timestamp <= 0:
        return None
    signal_date = _trade_date(timestamp)
    if horizon == 0:
        return signal_date if _is_t0_evaluable(timestamp) else None
    try:
        return _trading_day_after(signal_date, horizon)
    except (TypeError, ValueError, OverflowError):
        return None


def _event_result_representatives(
    articles: list[dict[str, Any]], horizons: tuple[int, ...]
) -> dict[int, dict[tuple[str, str], tuple[tuple[int, str, int], dict[str, Any]]]]:
    """Freeze one earliest signal before inspecting direction, mapping or prices."""
    representatives = {horizon: {} for horizon in horizons}
    for article in articles:
        identity = _signal_cluster_identity(article)
        if not identity:
            continue
        rank = _cluster_rank(article)
        for horizon in horizons:
            result_date = _expected_result_trade_date(article, horizon)
            if not result_date:
                continue
            key = (identity, result_date)
            existing = representatives[horizon].get(key)
            if existing is None or rank < existing[0]:
                representatives[horizon][key] = (rank, article)
    return representatives


def _exact_result_snapshot(
    row: dict[str, Any] | None, expected_date: str | None, *, evaluation_at: int,
) -> dict[str, Any] | None:
    """Share V5 close eligibility at the fixed evaluation boundary of this run."""
    return row if (
        row is not None
        and expected_date is not None
        and is_completed_close_price(row, expected_date, evaluation_at=evaluation_at)
    ) else None


def _verified_future_pair(
    asset_symbol: str, article_date: str, horizon: int, expected_date: str | None,
    *, evaluation_at: int,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Keep asset and benchmark admission identical without merging coverage."""
    asset = _exact_result_snapshot(
        _future_snapshot(asset_symbol, article_date, horizon),
        expected_date, evaluation_at=evaluation_at,
    )
    benchmark = asset if asset_symbol == _BENCHMARK_SYMBOL else _exact_result_snapshot(
        _future_snapshot(_BENCHMARK_SYMBOL, article_date, horizon),
        expected_date, evaluation_at=evaluation_at,
    )
    return asset, benchmark


def _signed_returns(
    signal_dir: int, asset_row: dict | None, benchmark_row: dict | None,
) -> tuple[float | None, float | None]:
    """An asset return does not require the benchmark. An excess return requires both."""
    asset = _snapshot_return_pct(asset_row)
    benchmark = _snapshot_return_pct(benchmark_row)
    if asset is None:
        return None, None
    return signal_dir * asset, signal_dir * (asset - benchmark) if benchmark is not None else None


def _theme_future_win_rate(
    articles: list[dict], *, evaluation_at: int,
) -> dict[str, dict]:
    """统计 mapped theme 代理资产的 T+1/T+2 方向和信号收益。"""
    by_theme: dict[str, dict] = defaultdict(lambda: {
        "count": 0, "t1_hits": 0, "t1_total": 0, "t2_hits": 0, "t2_total": 0,
        "avg_score": 0.0, "avg_confidence": 0.0,
        "asset_symbols": set(),
        "t1_day_counts": Counter(), "t2_day_counts": Counter(),
        "t1_return_sum": 0.0, "t1_return_total": 0,
        "t2_return_sum": 0.0, "t2_return_total": 0,
        "t1_excess_sum": 0.0, "t1_excess_total": 0,
        "t2_excess_sum": 0.0, "t2_excess_total": 0,
        "t1_return_day_counts": Counter(), "t2_return_day_counts": Counter(),
        "t1_excess_day_counts": Counter(), "t2_excess_day_counts": Counter(),
    })
    clustered: dict[int, dict[tuple[str, str], tuple]] = {1: {}, 2: {}}
    for article in articles:
        mapping = _mapping_for_article(article)
        theme = _observed_theme(mapping)
        if not theme:
            continue
        score = float(article.get("score") or 0)
        conf = float(article.get("score_confidence") or 0)
        ts = int(article.get("created_at") or 0)
        article_date = _trade_date(ts)
        signal_dir = _article_signal_direction(article)
        if signal_dir == 0:
            continue
        b = by_theme[theme]
        b["count"] += 1
        b["avg_score"] += score
        b["avg_confidence"] += conf
        asset_symbol = _mapped_backtest_symbol(mapping)
        if asset_symbol is None:
            continue
        b["asset_symbols"].add(asset_symbol)
        for horizon in (1, 2):
            expected_date = _expected_result_trade_date(article, horizon)
            asset_row, benchmark_row = _verified_future_pair(
                asset_symbol, article_date, horizon, expected_date,
                evaluation_at=evaluation_at,
            )
            result_date = _snapshot_trade_date(asset_row)
            market_dir = _snapshot_direction(asset_row)
            if market_dir is not None:
                b[f"t{horizon}_total"] += 1
                if result_date:
                    b[f"t{horizon}_day_counts"][result_date] += 1
                if signal_dir == market_dir:
                    b[f"t{horizon}_hits"] += 1
            signed_return, signed_excess = _signed_returns(signal_dir, asset_row, benchmark_row)
            return_date = result_date or _snapshot_trade_date(benchmark_row)
            if signed_return is not None:
                b[f"t{horizon}_return_sum"] += signed_return
                b[f"t{horizon}_return_total"] += 1
                if return_date:
                    b[f"t{horizon}_return_day_counts"][return_date] += 1
            if signed_excess is not None:
                b[f"t{horizon}_excess_sum"] += signed_excess
                b[f"t{horizon}_excess_total"] += 1
                if return_date:
                    b[f"t{horizon}_excess_day_counts"][return_date] += 1
    representatives = _event_result_representatives(articles, (1, 2))
    for horizon, event_rows in representatives.items():
        for key, (rank, article) in event_rows.items():
            expected_date = key[1]
            mapping = _mapping_for_article(article)
            theme = _observed_theme(mapping)
            if not theme:
                continue
            asset_symbol = _mapped_backtest_symbol(mapping)
            signal_dir = _article_signal_direction(article)
            direction_hit = None
            signed_return = None
            signed_excess = None
            if signal_dir != 0 and asset_symbol is not None:
                article_date = _trade_date(int(article.get("created_at") or 0))
                asset_row, benchmark_row = _verified_future_pair(
                    asset_symbol, article_date, horizon, expected_date,
                    evaluation_at=evaluation_at,
                )
                market_dir = _snapshot_direction(asset_row)
                if market_dir is not None:
                    direction_hit = signal_dir == market_dir
                signed_return, signed_excess = _signed_returns(signal_dir, asset_row, benchmark_row)
            clustered[horizon][key] = (
                rank,
                theme,
                asset_symbol,
                direction_hit,
                signed_return,
                signed_excess,
            )
    return _theme_outcome_rows(by_theme, clustered)


def _theme_return_fields(b: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for horizon in (1, 2):
        for metric, sum_key, total_key, days_key in (
            ("signal_return", "return_sum", "return_total", "return_day_counts"),
            ("excess_return", "excess_sum", "excess_total", "excess_day_counts"),
        ):
            samples = int(b[f"t{horizon}_{total_key}"])
            unique_days = len(b[f"t{horizon}_{days_key}"])
            fields[f"t{horizon}_avg_{metric}_pct"] = (
                round(b[f"t{horizon}_{sum_key}"] / samples, 3) if samples else None
            )
            fields[f"t{horizon}_{metric}_samples"] = samples
            fields[f"t{horizon}_{metric}_unique_days"] = unique_days
            fields[f"t{horizon}_{metric}_sample_sufficient"] = _sample_sufficient(
                samples, unique_days,
            )
    return fields


def _theme_outcome_rows(by_theme: dict[str, dict], clustered: dict[int, dict]) -> dict[str, dict]:
    """Combine per-article outcomes and independent event-day outcomes by theme."""
    result = {}
    for theme, b in by_theme.items():
        row = {
            "count": b["count"],
            "avg_score": round(b["avg_score"] / b["count"], 2),
            "avg_confidence": round(b["avg_confidence"] / b["count"], 3),
            **_direction_fields({
                period: (b[f"{period}_hits"], b[f"{period}_total"], b[f"{period}_day_counts"])
                for period in ("t1", "t2")
            }),
            "asset_symbols": sorted(b["asset_symbols"]),
            "benchmark_symbol": _BENCHMARK_SYMBOL,
            **_theme_return_fields(b),
        }
        for horizon in (1, 2):
            entries = [
                (key, stored)
                for key, stored in clustered[horizon].items()
                if stored[1] == theme
            ]
            direction_entries = [
                (key, bool(stored[3]))
                for key, stored in entries
                if stored[3] is not None
            ]
            return_entries = [
                (key, float(stored[4]))
                for key, stored in entries if stored[4] is not None
            ]
            excess_entries = [
                (key, float(stored[5]))
                for key, stored in entries if stored[5] is not None
            ]
            return_days = len({key[1] for key, _value in return_entries})
            excess_days = len({key[1] for key, _value in excess_entries})
            row.update(
                {
                    **_clustered_direction_fields(f"clustered_t{horizon}", direction_entries),
                    f"clustered_t{horizon}_avg_signal_return_pct": (
                        round(sum(value for _key, value in return_entries) / len(return_entries), 3)
                        if return_entries else None
                    ),
                    f"clustered_t{horizon}_avg_excess_return_pct": (
                        round(sum(value for _key, value in excess_entries) / len(excess_entries), 3)
                        if excess_entries else None
                    ),
                    f"clustered_t{horizon}_signal_return_samples": len(return_entries),
                    f"clustered_t{horizon}_signal_return_unique_days": return_days,
                    f"clustered_t{horizon}_signal_return_sample_sufficient": _sample_sufficient(
                        len(return_entries), return_days,
                    ),
                    f"clustered_t{horizon}_excess_return_samples": len(excess_entries),
                    f"clustered_t{horizon}_excess_return_unique_days": excess_days,
                    f"clustered_t{horizon}_excess_return_sample_sufficient": _sample_sufficient(
                        len(excess_entries), excess_days,
                    ),
                }
            )
        result[theme] = row
    return result


def _market_direction(trade_date: str, symbol: str = _BENCHMARK_SYMBOL) -> int | None:
    """Return T0 direction only for a completed exact-date ledger close."""
    return _snapshot_direction(_exact_result_snapshot(
        _same_day_snapshot(symbol, trade_date), trade_date,
        evaluation_at=int(time.time()),
    ))


def _article_signal_direction(article: dict) -> int:
    """Return an explicit signal direction without inventing one from score.

    New rows carry a structured ``direction`` field.  Tags are only a legacy
    fallback; a high score by itself expresses confidence, not direction.
    """
    direction = str(article.get("direction") or "").strip().lower()
    if direction:
        if direction in {"中性", "neutral", "持平", "无方向"}:
            return 0
        if any(token in direction for token in ("看空", "利空", "bear", "down", "下跌")):
            return -1
        if any(token in direction for token in ("看多", "利多", "bull", "up", "上涨")):
            return 1

    tag = str(article.get("tag") or "").lower()
    if "空" in tag or "跌" in tag or "down" in tag or "bear" in tag:
        return -1
    if "多" in tag or "涨" in tag or "up" in tag or "bull" in tag:
        return 1
    return 0


def _trade_date(ts: int) -> str:
    """Convert Unix timestamp to trade date (YYYY-MM-DD)."""
    return datetime.fromtimestamp(ts, _MARKET_TZ).date().isoformat()


@dataclass(frozen=True)
class ScoreBucket:
    label: str
    min_score: float
    max_score: float


BUCKETS = (
    ScoreBucket("9.0+", 9.0, 10.0),
    ScoreBucket("8.0-8.9", 8.0, 8.9999),
    ScoreBucket("7.0-7.9", 7.0, 7.9999),
    ScoreBucket("6.0-6.9", 6.0, 6.9999),
    ScoreBucket("0.0-5.9", 0.0, 5.9999),
)

INVALID_TAGS = {"", "未知", "无", "无关", "无相关", "无相关标签", "无相关性标签"}
INVALID_TEXT_PATTERNS = (
    "无相关标签", "无相关性标签", "无相关新闻", "无相关性", "无直接影响",
    "未发现明显", "暂未发现", "相关性低",
)


def _bucket_for(score: float) -> ScoreBucket | None:
    """Map score to appropriate score bucket."""
    for bucket in BUCKETS:
        if bucket.min_score <= score <= bucket.max_score:
            return bucket
    return None


def _load_articles(days: int, min_score: float | None, cfg: dict | None = None) -> list[dict[str, Any]]:
    cfg = cfg or load_config()
    cutoff = int(time.time()) - max(1, days) * 86400
    rows = get_backtest_article_rows(cutoff)
    articles = []
    for row in rows:
        article = dict(row)
        score = article.get("score")
        path = normalize_score_path(article.get("score_path"))
        threshold = float(min_score) if min_score is not None else get_feed_thresholds(cfg, article.get("feed_url") or "")["aggregation"]
        if (
            score is not None
            and float(score) >= threshold
            and path in RECOGNIZED_SCORE_PATHS
            and path != "similarity"
            and path not in NON_SUBSTANTIVE_SCORE_PATHS
        ):
            articles.append(article)
    return articles


def _strategy_family_label(strategy_version: str) -> str:
    """Return the operator-controlled family segment of a strategy identity."""
    value = str(strategy_version or "").strip()
    return value.split(":", 1)[0] if ":" in value else value


def _signal_cohort_history(
    strategy_version: str,
    mapping_version: str,
    cutoff: int,
    evaluation_at: int | None = None,
) -> dict[str, Any]:
    """Summarize exact and same-family ledgers without mixing their outcomes.

    A strategy fingerprint is the formal inference boundary.  The manual prefix
    remains useful as a transparent historical reference, so the UI can show
    that older samples were retained instead of making every fingerprint change
    look like data loss.  Family totals keep only the latest row per URL across
    fingerprints to avoid counting a re-scored article more than once.
    """
    exact_version = str(strategy_version or "").strip()
    family = _strategy_family_label(exact_version)
    empty = {
        "family": family,
        "current_version": exact_version,
        "current_mapping_version": str(mapping_version or "").strip(),
        "version_count": 0,
        "current_scored_signals": 0,
        "current_selected_signals": 0,
        "current_unselected_signals": 0,
        "current_selected_signal_days": 0,
        "family_scored_signals": 0,
        "family_selected_signals": 0,
        "family_unselected_signals": 0,
        "family_selected_signal_days": 0,
        "archived_selected_signals": 0,
        "archived_version_count": 0,
        "first_available_at": 0,
        "last_available_at": 0,
    }
    if not exact_version:
        return empty

    upper_bound = int(time.time() if evaluation_at is None else evaluation_at)
    try:
        rows = get_signal_cohort_rows(
            exact_version, family, mapping_version, int(cutoff), upper_bound + _CLOCK_SKEW_SECONDS,
        )
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return empty
        raise

    raw = [dict(row) for row in rows]
    versions = {
        str(row.get("strategy_version") or "")
        for row in raw
        if (
            normalize_score_path(row.get("score_path"))
            in RECOGNIZED_SCORE_PATHS
            and normalize_score_path(row.get("score_path"))
            not in NON_SUBSTANTIVE_SCORE_PATHS
        )
    }

    def latest_independent(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        latest: dict[str, dict[str, Any]] = {}
        for item in items:
            latest[str(item.get("link") or "")] = item
        return [
            item for item in latest.values()
            if (
                not bool(item.get("is_similarity_copy"))
                and normalize_score_path(item.get("score_path"))
                in RECOGNIZED_SCORE_PATHS
                and normalize_score_path(item.get("score_path"))
                not in NON_SUBSTANTIVE_SCORE_PATHS
            )
        ]

    current = latest_independent(
        [
            row
            for row in raw
            if str(row.get("strategy_version") or "") == exact_version
        ]
    )
    family_rows = latest_independent(raw)
    current_selected = [row for row in current if bool(row.get("selected"))]
    family_selected = [row for row in family_rows if bool(row.get("selected"))]
    archived_selected = [
        row
        for row in family_selected
        if str(row.get("strategy_version") or "") != exact_version
    ]

    def signal_days(items: list[dict[str, Any]]) -> int:
        return len({
            _trade_date(int(row.get("available_at") or 0))
            for row in items if int(row.get("available_at") or 0) > 0
        })

    return {
        **empty,
        "version_count": len(versions),
        "current_scored_signals": len(current),
        "current_selected_signals": len(current_selected),
        "current_unselected_signals": len(current) - len(current_selected),
        "current_selected_signal_days": signal_days(current_selected),
        "family_scored_signals": len(family_rows),
        "family_selected_signals": len(family_selected),
        "family_unselected_signals": len(family_rows) - len(family_selected),
        "family_selected_signal_days": signal_days(family_selected),
        "archived_selected_signals": len(archived_selected),
        "archived_version_count": max(0, len(versions) - (1 if exact_version in versions else 0)),
        "first_available_at": min(
            (int(row.get("available_at") or 0) for row in family_rows), default=0
        ),
        "last_available_at": max(
            (int(row.get("available_at") or 0) for row in family_rows), default=0
        ),
    }


def _snapshot_articles(
    days: int,
    min_score: float | None,
    cfg: dict,
    mapping_version: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    evaluation_at = int(time.time())
    cutoff = evaluation_at - max(1, days) * 86400
    strategy_version = str(cfg.get("scoring_strategy_version") or "")
    contract_version = scoring_contract_bucket(strategy_version)
    stats = get_backtest_signal_stats(
        strategy_contract=contract_version,
        mapping_version=mapping_version,
    )
    ledger_stats = get_backtest_signal_stats()
    stats["ledger_count"] = int(ledger_stats.get("count") or 0)
    stats["ledger_revision_count"] = int(ledger_stats.get("revision_count") or 0)
    stats["cohort_history"] = _signal_cohort_history(
        strategy_version, mapping_version, cutoff, evaluation_at
    )
    rows = get_backtest_signals(
        cutoff=cutoff,
        strategy_contract=contract_version,
        mapping_version=mapping_version,
        min_score=min_score,
        # The production view and its rejected-signal control must come from
        # the same final-revision population.  Selection is split only after
        # this single contract-bucket read; patch-only changes stay comparable.
        selected_only=False,
        include_similarity=False,
    )
    population: list[dict[str, Any]] = []
    for row in rows:
        path = normalize_score_path(row.get("score_path"))
        if (
            path not in RECOGNIZED_SCORE_PATHS
            or path in NON_SUBSTANTIVE_SCORE_PATHS
        ):
            continue
        available_at = int(row.get("available_at") or 0)
        # Corrupt/future-dated ledger rows are not knowledge available to this
        # evaluation.  A tiny tolerance covers second-boundary test/clock skew;
        # the durable DB write still raises available_at to commit-path time.
        if available_at <= 0 or available_at > evaluation_at + _CLOCK_SKEW_SECONDS:
            continue
        event_id = _stable_event_id(row.get("event_id"))
        try:
            event_version = int(row.get("event_version") or 0)
        except (TypeError, ValueError):
            event_version = 0
        population.append({
            "link": row.get("link") or row.get("signal_key") or "",
            "title": row.get("event_key") or row.get("mapped_theme") or "",
            "raw_title": "",
            "score": row.get("score"),
            "tag": row.get("mapped_theme") or "未分类",
            "logic": "",
            "summary": "",
            # Backtest time semantics are based on when the completed score was
            # actually available, never on the publisher's timestamp.
            "created_at": available_at,
            "available_at": available_at,
            "scored_at": int(row.get("scored_at") or 0),
            "published_at": row.get("published_at"),
            "score_confidence": float(row.get("score_confidence") or 0.0),
            **{field: row.get(field) for field in EXPLANATION_FIELDS},
            "feed_url": row.get("feed_url") or "",
            "direction": row.get("direction") or "中性",
            "score_path": row.get("score_path") or "",
            "revision_key": row.get("revision_key") or "base",
            "signal_stage": row.get("signal_stage") or "base",
            "revision_seq": int(row.get("revision_seq") or 0),
            "revision_state_key": row.get("revision_state_key") or "",
            "strategy_version": row.get("strategy_version") or "",
            "mapping_version": row.get("mapping_version") or "",
            "mapped_theme": row.get("mapped_theme") or "",
            "mapping_confidence": row.get("mapping_confidence"),
            "backtest_symbol": row.get("backtest_symbol"),
            "event_id": event_id or None,
            "event_version": event_version if event_version > 0 else 0,
            "event_key": row.get("event_key") or row.get("link") or "",
            "independence_key": event_id or row.get("independence_key") or row.get("event_key") or row.get("link") or "",
            "aggregation_threshold": row.get("aggregation_threshold"),
            "selected": bool(row.get("selected")),
            "_signal_snapshot": True,
        })
    if min_score is None:
        articles = [article for article in population if bool(article.get("selected"))]
        control_population = population
    else:
        articles = population
        # Explicit threshold views are exploratory and cannot furnish the
        # independently settled production control used by tuning admission.
        control_population = []
    return articles, control_population, stats


def _dedupe_snapshot_signals(articles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse near-simultaneous wire copies, never recurring daily events."""
    selected: list[dict[str, Any]] = []
    last_kept_at: dict[tuple[str, str, str], int] = {}
    for article in sorted(
        articles,
        key=lambda item: (int(item.get("available_at") or 0), str(item.get("link") or "")),
    ):
        key = (
            str(
                _stable_event_id(article.get("event_id"))
                or article.get("independence_key")
                or article.get("event_key")
                or article.get("link")
                or ""
            ),
            str(article.get("backtest_symbol") or ""),
            str(article.get("strategy_version") or ""),
        )
        available_at = int(article.get("available_at") or 0)
        previous_at = last_kept_at.get(key)
        if (
            previous_at is not None
            and 0 <= available_at - previous_at <= _WIRE_DUPLICATE_WINDOW_SECONDS
        ):
            continue
        selected.append(article)
        last_kept_at[key] = available_at
    return selected


def _empty_score_control_arm(recorded: int = 0) -> dict[str, Any]:
    return {
        "recorded_signals": int(recorded),
        "deduped_signals": 0,
        "valid_score_signals": 0,
        "proxy_mapped_signals": 0,
        "proxy_coverage": 0.0,
        "representative_events": 0,
        "t1_settled_event_results": 0,
        "independent_events": 0,
        "independent_result_days": 0,
        "direction_hits": 0,
        "direction_hit_rate": None,
        "direction_hit_rate_ci95": None,
        "avg_signed_return_pct": None,
        "avg_signed_excess_pct": None,
        "descriptive_ready": False,
        "candidate_ready": False,
        "exclusions": {
            "missing_event_identity": 0,
            "neutral_direction": 0,
            "missing_proxy": 0,
            "missing_exact_asset_t1": 0,
            "missing_exact_benchmark_t1": 0,
            "missing_price_revision": 0,
            "invalid_price_observation": 0,
        },
    }


def _settle_score_control_cohort(
    population: list[dict[str, Any]],
    *,
    strategy_version: str,
    mapping_version: str,
    evaluation_at: int | None = None,
) -> dict[str, Any]:
    """Settle disjoint selected/rejected T+1 cohorts from one frozen population.

    Representatives are chosen globally before reading the frozen ``selected``
    bit.  A canonical event/result day can therefore belong to exactly one arm,
    even when different source articles crossed the production threshold.
    Only revision-backed ``future_prices`` rows on the exact target day qualify;
    the compatibility ``market_prices`` fallback is intentionally excluded.
    """

    if evaluation_at is None:
        evaluation_at = int(time.time())

    # This cache is scoped to one control computation.  Many events share the
    # same proxy and result date, so price reads grow with unique proxy/dates
    # instead of with every event representative.
    _strict_revision_price_snapshot.cache_clear()
    recorded = {
        "selected": sum(bool(row.get("selected")) for row in population),
        "unselected": sum(not bool(row.get("selected")) for row in population),
    }
    arms = {name: _empty_score_control_arm(recorded[name]) for name in ("selected", "unselected")}
    deduped = _dedupe_snapshot_signals(population)
    valid = [article for article in deduped if not _is_invalid_score(article)]
    proxy_coverage_raw: dict[str, float] = {}
    for name in arms:
        arm_rows = [
            article
            for article in deduped
            if bool(article.get("selected")) == (name == "selected")
        ]
        valid_rows = [
            article
            for article in valid
            if bool(article.get("selected")) == (name == "selected")
        ]
        proxy_rows = [
            article
            for article in valid_rows
            if _mapped_backtest_symbol(_mapping_for_article(article)) is not None
        ]
        arms[name]["deduped_signals"] = len(arm_rows)
        arms[name]["valid_score_signals"] = len(valid_rows)
        arms[name]["proxy_mapped_signals"] = len(proxy_rows)
        proxy_coverage_raw[name] = (
            len(proxy_rows) / len(valid_rows) * 100.0 if valid_rows else 0.0
        )
        arms[name]["proxy_coverage"] = round(proxy_coverage_raw[name], 2)

    representatives = _event_result_representatives(valid, (1,))[1]
    outcome_keys: dict[str, set[tuple[str, str]]] = {
        "selected": set(),
        "unselected": set(),
    }
    event_ids: dict[str, set[str]] = {"selected": set(), "unselected": set()}
    result_days = {name: Counter() for name in arms}
    signed_returns: dict[str, list[float]] = {"selected": [], "unselected": []}
    signed_excess: dict[str, list[float]] = {"selected": [], "unselected": []}

    for key, (_rank, article) in representatives.items():
        name = "selected" if bool(article.get("selected")) else "unselected"
        arm = arms[name]
        identity, expected_date = key
        arm["representative_events"] += 1
        event_id = _stable_event_id(article.get("event_id"))
        if not event_id or identity != f"event:{event_id}":
            arm["exclusions"]["missing_event_identity"] += 1
            continue
        signal_direction = _article_signal_direction(article)
        if signal_direction == 0:
            arm["exclusions"]["neutral_direction"] += 1
            continue
        symbol = _mapped_backtest_symbol(_mapping_for_article(article))
        if not symbol:
            arm["exclusions"]["missing_proxy"] += 1
            continue
        article_date = _trade_date(int(article.get("available_at") or 0))
        asset_row = _strict_revision_price_snapshot(symbol, article_date, 1)
        benchmark_row = _strict_revision_price_snapshot(
            _BENCHMARK_SYMBOL, article_date, 1
        )
        if _snapshot_trade_date(asset_row) != expected_date:
            arm["exclusions"]["missing_exact_asset_t1"] += 1
            continue
        if _snapshot_trade_date(benchmark_row) != expected_date:
            arm["exclusions"]["missing_exact_benchmark_t1"] += 1
            continue
        if not str(asset_row.get("revision_id") or "").strip() or not str(
            benchmark_row.get("revision_id") or ""
        ).strip():
            arm["exclusions"]["missing_price_revision"] += 1
            continue
        if any(
            _exact_result_snapshot(row, expected_date, evaluation_at=evaluation_at) is None
            for row in (asset_row, benchmark_row)
        ):
            arm["exclusions"]["invalid_price_observation"] += 1
            continue
        asset_direction = _snapshot_direction(asset_row)
        asset_return = _snapshot_return_pct(asset_row)
        benchmark_return = _snapshot_return_pct(benchmark_row)
        if (
            asset_direction is None
            or asset_return is None
            or benchmark_return is None
        ):
            arm["exclusions"]["invalid_price_observation"] += 1
            continue
        outcome_keys[name].add((event_id, expected_date))
        event_ids[name].add(event_id)
        result_days[name][expected_date] += 1
        arm["direction_hits"] += int(signal_direction == asset_direction)
        signed_returns[name].append(signal_direction * asset_return)
        signed_excess[name].append(
            signal_direction * (asset_return - benchmark_return)
        )

    overlap = outcome_keys["selected"] & outcome_keys["unselected"]
    for name in arms:
        arm = arms[name]
        samples = len(outcome_keys[name])
        days = len(result_days[name])
        arm["t1_settled_event_results"] = samples
        arm["independent_events"] = len(event_ids[name])
        arm["independent_result_days"] = days
        arm["descriptive_ready"] = _sample_sufficient(samples, days)
        effective_days, interval = result_day_interval(arm["direction_hits"], samples, result_days[name])
        arm["direction_effective_days"] = effective_days
        arm["direction_ci_method"] = "event_weighted_wilson_kish_result_days"
        arm["candidate_ready"] = (
            len(event_ids[name]) >= _OPTIMIZATION_MIN_INDEPENDENT_EVENTS
            and days >= _OPTIMIZATION_MIN_INDEPENDENT_RESULT_DAYS
            and proxy_coverage_raw[name] >= _OPTIMIZATION_MIN_PROXY_COVERAGE
        )
        if arm["descriptive_ready"] and samples:
            hits = int(arm["direction_hits"])
            arm["direction_hit_rate"] = round(hits / samples * 100.0, 1)
            arm["direction_hit_rate_ci95"] = interval
            arm["avg_signed_return_pct"] = round(
                sum(signed_returns[name]) / len(signed_returns[name]), 3
            )
            arm["avg_signed_excess_pct"] = round(
                sum(signed_excess[name]) / len(signed_excess[name]), 3
            )

    ready = (
        not overlap
        and arms["selected"]["candidate_ready"]
        and arms["unselected"]["candidate_ready"]
    )
    return {
        "method_version": "score-control-t1-v1",
        "strategy_version": str(strategy_version),
        "mapping_version": str(mapping_version),
        "status": (
            "ready"
            if ready
            else "settling"
            if recorded["unselected"] > 0
            else "not_recorded"
        ),
        "status_label": (
            "独立对照已就绪"
            if ready
            else "独立对照结算中"
            if recorded["unselected"] > 0
            else "尚无未入选对照"
        ),
        "ready_for_tuning": ready,
        "cohort_overlap": len(overlap),
        "selected": arms["selected"],
        "unselected": arms["unselected"],
        "requirements": {
            "descriptive_event_results": _MIN_STATISTICAL_SAMPLES,
            "descriptive_result_days": _MIN_INDEPENDENT_RESULT_DAYS,
            "candidate_independent_events_per_arm": _OPTIMIZATION_MIN_INDEPENDENT_EVENTS,
            "candidate_result_days_per_arm": _OPTIMIZATION_MIN_INDEPENDENT_RESULT_DAYS,
            "candidate_proxy_coverage_per_arm": _OPTIMIZATION_MIN_PROXY_COVERAGE,
            "disjoint_event_result_keys": True,
        },
        "auto_apply": False,
    }


def _load_backtest_samples(
    days: int,
    min_score: float | None,
    cfg: dict,
    mapping_version: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Prefer durable snapshots; use the short cache only as labelled legacy data."""
    snapshots, control_population, stats = _snapshot_articles(
        days, min_score, cfg, mapping_version
    )
    if int(stats.get("ledger_revision_count") or 0) > 0:
        return (
            snapshots,
            control_population,
            {**stats, "data_source": "signal_snapshots"},
        )
    legacy = _load_articles(days=days, min_score=min_score, cfg=cfg)
    return legacy, [], {**stats, "data_source": "legacy_news_cache"}


def _is_invalid_sample(article: dict[str, Any]) -> bool:
    tag = str(article.get("tag") or "").strip()
    text = " ".join(str(article.get(key) or "") for key in ("title", "raw_title", "logic", "summary"))
    if tag in INVALID_TAGS:
        return True
    return any(pattern in text for pattern in INVALID_TEXT_PATTERNS)


def _is_invalid_score(article: dict[str, Any]) -> bool:
    try:
        score = float(article.get("score"))
    except (TypeError, ValueError):
        return True
    return not math.isfinite(score) or not 0.0 <= score <= 10.0




def _initialize_metric_accumulators() -> dict[str, Any]:
    """Initialize all metric accumulation data structures for backtest.
    
    Returns:
        dict containing all initialized accumulator structures:
        - by_bucket: Articles grouped by score bucket
        - future_theme_hits: Theme reappearance tracking
        - direction_hits/total: Asset direction accuracy by horizon
        - benchmark_hits/total: Benchmark direction accuracy by horizon
        - signal_return_sum/total: Signal return accumulation by horizon
        - excess_return_sum/total: Excess return accumulation by horizon
        - direction_unique_days: Independent result days for asset direction
        - benchmark_unique_days: Independent result days for benchmark
        - clustered_*: Deduplicated cluster-level metrics
        - unclusterable_metric_observations: Count of non-clusterable signals
    """
    return {
        "by_bucket": defaultdict(list),
        "future_theme_hits": defaultdict(int),
        "direction_hits": {horizon: defaultdict(int) for horizon in (0, 1, 2)},
        "direction_total": {horizon: defaultdict(int) for horizon in (0, 1, 2)},
        "benchmark_hits": {horizon: defaultdict(int) for horizon in (0, 1, 2)},
        "benchmark_total": {horizon: defaultdict(int) for horizon in (0, 1, 2)},
        "signal_return_sum": {horizon: defaultdict(float) for horizon in (0, 1, 2)},
        "signal_return_total": {horizon: defaultdict(int) for horizon in (0, 1, 2)},
        "excess_return_sum": {horizon: defaultdict(float) for horizon in (0, 1, 2)},
        "excess_return_total": {horizon: defaultdict(int) for horizon in (0, 1, 2)},
        "signal_return_unique_days": {horizon: defaultdict(Counter) for horizon in (0, 1, 2)},
        "excess_return_unique_days": {horizon: defaultdict(Counter) for horizon in (0, 1, 2)},
        "direction_unique_days": {horizon: defaultdict(Counter) for horizon in (0, 1, 2)},
        "benchmark_unique_days": {horizon: defaultdict(Counter) for horizon in (0, 1, 2)},
        "clustered_asset_direction": {horizon: {} for horizon in (0, 1, 2)},
        "clustered_benchmark_direction": {horizon: {} for horizon in (0, 1, 2)},
        "clustered_signal_return": {horizon: {} for horizon in (0, 1, 2)},
        "clustered_excess_return": {horizon: {} for horizon in (0, 1, 2)},
        "unclusterable_metric_observations": 0,
    }


def _partition_valid_invalid_articles(
    raw_articles: list[dict[str, Any]],
    data_source: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition articles into valid, invalid, and deduplicated sets.
    
    Signal snapshots skip text-based validation (ex-ante property).
    Live signals apply both score and sample validation rules.
    
    Args:
        raw_articles: Unfiltered article list.
        data_source: "signal_snapshots" or other source identifier.
    
    Returns:
        (valid_articles, invalid_articles, deduped_all) tuple.
    """
    frozen = data_source == "signal_snapshots"
    deduped = _dedupe_snapshot_signals(raw_articles) if frozen else dedupe_articles(raw_articles)
    valid, invalid = [], []
    for article in deduped:
        if _is_invalid_score(article) or (not frozen and _is_invalid_sample(article)):
            invalid.append(article)
        else:
            valid.append(article)
    return valid, invalid, deduped


def _build_score_eligibility_funnel(
    *,
    data_source: str,
    min_score: float | None,
    history: dict[str, Any],
    cohort_history: dict[str, Any],
    query_rows: int,
    wire_deduped: int,
    valid_score: int,
    proxy_mapped: int,
    optimization_state: dict[str, Any],
    control_cohort: dict[str, Any],
) -> dict[str, Any]:
    """Assemble the score eligibility funnel without mutating its inputs."""
    control_unselected = control_cohort.get("unselected", {})
    return {
        "scope": "current_exact_contract",
        "formal_eligible": (
            data_source == "signal_snapshots" and min_score is None
        ),
        "note": (
            "资格过滤不代表删除数据；账本信号与事件结果是不同计量单位，历史契约不合并。"
        ),
        "ledger": {
            "all_contract_revisions": int(
                history.get("ledger_revision_count") or 0
            ),
            "all_contract_latest_independent": int(
                history.get("ledger_count") or 0
            ),
            "current_contract_scored": int(
                cohort_history.get("current_scored_signals") or 0
            ),
            "current_contract_selected": int(
                cohort_history.get("current_selected_signals") or 0
            ),
            "current_contract_unselected": int(
                cohort_history.get("current_unselected_signals") or 0
            ),
        },
        "selected_analysis": {
            "query_rows": query_rows,
            "wire_deduped": wire_deduped,
            "valid_score": valid_score,
            "proxy_mapped": proxy_mapped,
            "t1_independent_events": int(
                optimization_state.get("independent_events") or 0
            ),
            "t1_independent_result_days": int(
                optimization_state.get("independent_result_days") or 0
            ),
        },
        "control_analysis": {
            "recorded": int(control_unselected.get("recorded_signals", 0)),
            "wire_deduped": int(control_unselected.get("deduped_signals", 0)),
            "valid_score": int(control_unselected.get("valid_score_signals", 0)),
            "proxy_mapped": int(
                control_unselected.get("proxy_mapped_signals", 0)
            ),
            "t1_settled_event_results": int(
                control_unselected.get("t1_settled_event_results", 0)
            ),
            "t1_independent_result_days": int(
                control_unselected.get("independent_result_days", 0)
            ),
        },
    }


@dataclass(frozen=True)
class _ScoreBacktestRun:
    """One query's frozen inputs; price accumulators remain separately scoped."""

    days: int
    min_score: float | None
    evaluation_at: int
    cfg: dict[str, Any]
    mapping_version: str
    raw_articles: list[dict[str, Any]]
    control_population: list[dict[str, Any]]
    history: dict[str, Any]
    articles: list[dict[str, Any]]
    invalid_articles: list[dict[str, Any]]
    deduped_all: list[dict[str, Any]]


def _load_score_backtest_run(days: int, min_score: float | None) -> _ScoreBacktestRun:
    """Resolve one exact contract and preserve the legacy loader shim."""
    # One cutoff for the entire 72-hour observation calculation.
    evaluation_at = int(time.time())
    # Cache exact price lookups only for this computation.  This collapses the
    # article-level N+1 pattern while still observing newly collected closes on
    # the next Dashboard refresh.
    cache_clear = getattr(_same_day_snapshot, "cache_clear", None)
    if callable(cache_clear):
        cache_clear()
    cache_clear = getattr(_future_snapshot, "cache_clear", None)
    if callable(cache_clear):
        cache_clear()
    cfg = resolve_scoring_contract(load_config(), register_snapshot=False)
    mapping_version = str(get_mapping_version() or "").strip()
    if not mapping_version:
        raise RuntimeError("mapping contract unavailable")
    loaded = _load_backtest_samples(days, min_score, cfg, mapping_version)
    # Keep small test/integration shims that still return the historical
    # two-tuple compatible; only the production loader supplies a control
    # population and therefore only it can unlock control readiness.
    if len(loaded) == 3:
        raw_articles, control_population, history = loaded
    else:
        raw_articles, history = loaded
        control_population = []
    # Partition articles into valid and invalid
    articles, invalid_articles, deduped_all = _partition_valid_invalid_articles(
        raw_articles, history.get("data_source", "")
    )
    return _ScoreBacktestRun(
        days, min_score, evaluation_at, cfg, mapping_version, raw_articles,
        control_population, history, articles, invalid_articles, deduped_all,
    )


def _accumulate_backtest_articles(
    articles: list[dict[str, Any]], evaluation_at: int, accum: dict[str, Any]
) -> None:
    """Track ordered theme recurrence, then descriptive article outcomes."""
    theme_mature_cutoff = evaluation_at - _THEME_OBSERVATION_SECONDS
    # Theme follow-through proxy: after a signal appears, does the same mapped
    # theme reappear within the next 72 hours? This is not price return, but it
    # tests whether the score captures persistent market narratives.
    # Walk newest -> oldest. The cache then contains only observations that are
    # in the current article's future, never its past.
    ordered = sorted(articles, key=lambda x: int(x.get("created_at") or 0), reverse=True)
    # Iterating newest -> oldest means the stored timestamp is the nearest
    # later observation for that theme.  A dict preserves the exact 72-hour
    # recurrence result while avoiding the former O(n²) scan that could exceed
    # the Dashboard proxy timeout on a cold 90-day cache.
    next_seen_by_theme: dict[str, int] = {}
    next_distinct_by_theme: dict[str, int] = {}
    for article in ordered:
        score = float(article.get("score") or 0)
        bucket = _bucket_for(score)
        if not bucket:
            continue
        mapping = _mapping_for_article(article)
        theme = _observed_theme(mapping)
        ts = int(article.get("created_at") or 0)
        later_ts = next_seen_by_theme.get(theme)
        # Same-second signals cannot validate each other, but must all retain
        # access to the nearest strictly later observation.
        if later_ts == ts:
            later_ts = next_distinct_by_theme.get(theme)
        has_follow_through = bool(
            later_ts is not None
            and 0 < later_ts - ts <= _THEME_OBSERVATION_SECONDS
        )
        if 0 < ts <= theme_mature_cutoff and has_follow_through:
            accum["future_theme_hits"][bucket.label] += 1
        # Pending articles remain evidence for older signals. Future-dated
        # articles are not evidence available at this evaluation cutoff.
        if theme and 0 < ts <= evaluation_at and next_seen_by_theme.get(theme) != ts:
            if theme in next_seen_by_theme:
                next_distinct_by_theme[theme] = next_seen_by_theme[theme]
            next_seen_by_theme[theme] = ts
        enriched = {**article, "mapped_theme": theme, "mapping": mapping}
        accum["by_bucket"][bucket.label].append(enriched)

        _accumulate_backtest_article_outcomes(
            article, mapping, bucket.label, accum, evaluation_at=evaluation_at,
        )


def _raw_result_pair(
    asset_symbol: str | None, article_date: str, horizon: int,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Read the benchmark first and reuse it when it is also the mapped asset."""
    def snapshot(symbol: str) -> dict[str, Any] | None:
        if horizon == 0:
            return _same_day_snapshot(symbol, article_date)
        return _future_snapshot(symbol, article_date, horizon)

    benchmark = snapshot(_BENCHMARK_SYMBOL)
    if asset_symbol == _BENCHMARK_SYMBOL:
        return benchmark, benchmark
    return benchmark, snapshot(asset_symbol) if asset_symbol else None


def _accumulate_backtest_article_outcomes(
    article: dict[str, Any], mapping: dict[str, Any],
    bucket_label: str, accum: dict[str, Any], *, evaluation_at: int,
) -> None:
    """Keep article-level asset and benchmark counters independent."""
    ts = int(article.get("created_at") or 0)
    # Direction accuracy and signed return on the mapped asset.  The broad
    # benchmark is tracked separately, so theme mapping changes the asset
    # result without losing the old market-comparison semantics.
    signal_dir = _article_signal_direction(article)
    if signal_dir == 0:
        return
    article_date = _trade_date(ts)
    asset_symbol = _mapped_backtest_symbol(mapping)
    for horizon in (0, 1, 2):
        # A close published before the signal is known must never be a
        # T0 outcome.  Future horizons remain available.
        if horizon == 0 and not _is_t0_evaluable(ts):
            continue
        benchmark_row, asset_row = _raw_result_pair(asset_symbol, article_date, horizon)
        expected_date = _expected_result_trade_date(article, horizon)
        benchmark_row = _exact_result_snapshot(
            benchmark_row, expected_date, evaluation_at=evaluation_at,
        )
        asset_row = _exact_result_snapshot(
            asset_row, expected_date, evaluation_at=evaluation_at,
        )
        for source, row in (("benchmark", benchmark_row), ("direction", asset_row)):
            direction = _snapshot_direction(row)
            if direction is None:
                continue
            accum[f"{source}_total"][horizon][bucket_label] += 1
            result_date = _snapshot_trade_date(row)
            if result_date:
                accum[f"{source}_unique_days"][horizon][bucket_label][result_date] += 1
            if signal_dir == direction:
                accum[f"{source}_hits"][horizon][bucket_label] += 1

        signed_return, signed_excess = _signed_returns(signal_dir, asset_row, benchmark_row)
        return_date = _snapshot_trade_date(asset_row) or _snapshot_trade_date(benchmark_row)
        if signed_return is not None:
            accum["signal_return_sum"][horizon][bucket_label] += signed_return
            accum["signal_return_total"][horizon][bucket_label] += 1
            if return_date:
                accum["signal_return_unique_days"][horizon][bucket_label][return_date] += 1
        if signed_excess is not None:
            accum["excess_return_sum"][horizon][bucket_label] += signed_excess
            accum["excess_return_total"][horizon][bucket_label] += 1
            if return_date:
                accum["excess_return_unique_days"][horizon][bucket_label][return_date] += 1


def _accumulate_backtest_clusters(
    articles: list[dict[str, Any]], accum: dict[str, Any], *, evaluation_at: int,
) -> tuple[int, int]:
    """Select earliest representatives before reading outcomes or missing prices."""
    unclusterable_metric_observations = 0
    # Select the representative before reading its direction, mapping or price
    # outcome.  This prevents a later, more convenient revision from replacing
    # an earlier neutral/unmapped/unevaluable signal in another score bucket.
    representatives = _event_result_representatives(articles, (0, 1, 2))
    cluster_result_date_unavailable_observations = sum(
        _expected_result_trade_date(article, horizon) is None
        for article in articles
        if _signal_cluster_identity(article)
        for horizon in (1, 2)
    )
    for horizon, event_rows in representatives.items():
        for key, (rank, article) in event_rows.items():
            expected_date = key[1]
            score_bucket = _bucket_for(float(article.get("score") or 0))
            if score_bucket is None:
                continue
            bucket_label = score_bucket.label
            mapping = _mapping_for_article(article)
            asset_symbol = _mapped_backtest_symbol(mapping)
            signal_dir = _article_signal_direction(article)
            article_date = _trade_date(int(article.get("created_at") or 0))
            raw_benchmark_row, raw_asset_row = _raw_result_pair(asset_symbol, article_date, horizon)
            benchmark_row = _exact_result_snapshot(
                raw_benchmark_row, expected_date, evaluation_at=evaluation_at,
            )
            asset_row = _exact_result_snapshot(
                raw_asset_row, expected_date, evaluation_at=evaluation_at,
            )
            for raw, admitted in ((raw_benchmark_row, benchmark_row), (raw_asset_row, asset_row)):
                if raw and admitted is None:
                    unclusterable_metric_observations += sum(
                        value is not None
                        for value in (_snapshot_direction(raw), _snapshot_return_pct(raw))
                    )

            benchmark_hit = None
            asset_hit = None
            signed_return = None
            signed_excess = None
            if signal_dir != 0:
                benchmark_dir = _snapshot_direction(benchmark_row)
                asset_dir = _snapshot_direction(asset_row)
                if benchmark_dir is not None:
                    benchmark_hit = signal_dir == benchmark_dir
                if asset_dir is not None:
                    asset_hit = signal_dir == asset_dir
                signed_return, signed_excess = _signed_returns(signal_dir, asset_row, benchmark_row)
            for metric, value in (
                ("clustered_benchmark_direction", benchmark_hit),
                ("clustered_asset_direction", asset_hit),
                ("clustered_signal_return", signed_return),
                ("clustered_excess_return", signed_excess),
            ):
                accum[metric][horizon][key] = (rank, bucket_label, value)

    return (
        unclusterable_metric_observations,
        cluster_result_date_unavailable_observations,
    )


def _clustered_direction_fields(
    prefix: str, entries: list[tuple[tuple[str, str], bool]],
) -> dict[str, Any]:
    samples = len(entries)
    hits = sum(hit for _key, hit in entries)
    day_counts = Counter(key[1] for key, _hit in entries)
    return {
        f"{prefix}_hits": hits,
        **_direction_fields({prefix: (hits, samples, day_counts)}),
    }


def _clustered_bucket_metrics(bucket_label: str, accum: dict[str, Any]) -> dict[str, Any]:
    metrics: dict[str, Any] = {
        "cluster_method": "earliest_signal_per_event_result_day",
    }
    for owner, store in (
        ("asset", accum["clustered_asset_direction"]),
        ("benchmark", accum["clustered_benchmark_direction"]),
    ):
        for horizon in (0, 1, 2):
            horizon_label = "" if horizon == 0 else f"t{horizon}_"
            prefix = f"clustered_{owner}_{horizon_label}direction"
            entries = [
                (key, bool(stored[2]))
                for key, stored in store[horizon].items()
                if stored[1] == bucket_label and stored[2] is not None
            ]
            metrics.update(_clustered_direction_fields(prefix, entries))
    for metric_name, store in (
        ("signal_return", accum["clustered_signal_return"]),
        ("excess_return", accum["clustered_excess_return"]),
    ):
        for horizon in (0, 1, 2):
            horizon_label = "" if horizon == 0 else f"t{horizon}_"
            entries = [
                (key, float(stored[2]))
                for key, stored in store[horizon].items()
                if stored[1] == bucket_label and stored[2] is not None
            ]
            values = [value for _key, value in entries]
            unique_days = len({key[1] for key, _value in entries})
            metrics.update(
                {
                    f"clustered_{horizon_label}avg_{metric_name}_pct": (
                        round(sum(values) / len(values), 3) if values else None
                    ),
                    f"clustered_{horizon_label}{metric_name}_samples": len(values),
                    f"clustered_{horizon_label}{metric_name}_unique_days": unique_days,
                    f"clustered_{horizon_label}{metric_name}_sample_sufficient": _sample_sufficient(
                        len(values), unique_days,
                    ),
                }
            )
    return metrics


_HORIZON_PREFIXES = ("", "t1_", "t2_")


def _direction_fields(observations: dict[str, tuple[int, int, Counter[str]]]) -> dict[str, Any]:
    """Publish each metric across all periods in the original JSON field order."""
    rates, totals, days, intervals, sufficient = {}, {}, {}, {}, {}
    for prefix, (hits, samples, day_counts) in observations.items():
        effective_days, interval = result_day_interval(hits, samples, day_counts)
        rates[f"{prefix}_win_rate"] = round(hits / samples * 100, 1) if samples else None
        totals[f"{prefix}_samples"] = samples
        days[f"{prefix}_unique_days"] = len(day_counts)
        days[f"{prefix}_effective_days"] = effective_days
        intervals[f"{prefix}_win_rate_ci95"] = interval
        sufficient[f"{prefix}_sample_sufficient"] = _sample_sufficient(samples, len(day_counts))
    return {**rates, **totals, **days, **intervals, **sufficient}


def _bucket_direction_fields(bucket: str, accum: dict[str, Any], source: str) -> dict[str, Any]:
    return _direction_fields({
        f"{period}direction": (
            accum[f"{source}_hits"][horizon].get(bucket, 0),
            accum[f"{source}_total"][horizon].get(bucket, 0),
            accum[f"{source}_unique_days"][horizon][bucket],
        )
        for horizon, period in enumerate(_HORIZON_PREFIXES)
    })


def _bucket_return_fields(bucket: str, accum: dict[str, Any]) -> dict[str, Any]:
    averages, counts, days, sufficient = {}, {}, {}, {}
    for metric in ("signal_return", "excess_return"):
        for horizon, period in enumerate(_HORIZON_PREFIXES):
            samples = accum[f"{metric}_total"][horizon].get(bucket, 0)
            total = accum[f"{metric}_sum"][horizon].get(bucket, 0.0)
            unique_days = len(accum[f"{metric}_unique_days"][horizon].get(bucket, Counter()))
            averages[f"{period}avg_{metric}_pct"] = round(total / samples, 3) if samples else None
            counts[f"{period}{metric}_samples"] = samples
            days[f"{period}{metric}_unique_days"] = unique_days
            sufficient[f"{period}{metric}_sample_sufficient"] = _sample_sufficient(
                samples, unique_days,
            )
    return {**averages, **counts, **days, **sufficient}


def _backtest_bucket(
    bucket_label: str, items: list[dict[str, Any]],
    theme_mature_cutoff: int, accum: dict[str, Any],
) -> dict[str, Any]:
    """Render one score bucket without dropping missing or negative outcomes."""
    sample_count = len(items)
    mapped_items = [item for item in items if item["mapped_theme"]]
    theme_mapped_count = len(mapped_items)
    proxy_mapped_count = sum(
        1 for x in items if _mapped_backtest_symbol(x.get("mapping", {})) is not None
    )
    confidence_values = [float(x.get("score_confidence") or 0) for x in items]
    unique_signal_days = {
        _trade_date(int(item.get("created_at") or 0)) for item in items
        if int(item.get("created_at") or 0) > 0
    }
    mature_theme_items = [
        item for item in mapped_items
        if 0 < int(item.get("created_at") or 0) <= theme_mature_cutoff
    ]
    mature_theme_count = len(mature_theme_items)
    mature_theme_days = {
        _trade_date(int(item["created_at"])) for item in mature_theme_items
    }
    top_themes = Counter(item["mapped_theme"] for item in mapped_items).most_common(4)
    benchmark = _bucket_direction_fields(bucket_label, accum, "benchmark")
    asset = _bucket_direction_fields(bucket_label, accum, "direction")
    proxy_coverage = round(proxy_mapped_count / sample_count * 100, 1) if sample_count else 0
    bucket_row = {
        "bucket": bucket_label,
        "samples": sample_count,
        "avg_score": (
            round(sum(float(x.get("score") or 0) for x in items) / sample_count, 2)
            if sample_count else 0
        ),
        "theme_mapping_coverage": round(theme_mapped_count / sample_count * 100, 1) if sample_count else 0,
        "theme_mapped_samples": theme_mapped_count,
        "theme_unknown_samples": sample_count - theme_mapped_count,
        # Compatibility field now has the honest, outcome-capable meaning.
        "mapping_coverage": proxy_coverage,
        "proxy_coverage": proxy_coverage,
        "theme_follow_rate": (
            round(accum["future_theme_hits"][bucket_label] / mature_theme_count * 100, 1)
            if mature_theme_count else None
        ),
        "theme_follow_samples": mature_theme_count,
        "theme_follow_pending_samples": theme_mapped_count - mature_theme_count,
        "theme_follow_unique_days": len(mature_theme_days),
        "theme_follow_sample_sufficient": _sample_sufficient(
            mature_theme_count, len(mature_theme_days)
        ),
        "avg_confidence": round(sum(confidence_values) / sample_count, 3) if sample_count else 0,
        "unique_signal_days": len(unique_signal_days),
        # Generic direction fields have always described the broad-market benchmark.
        **benchmark,
        **{f"asset_{key}": value for key, value in asset.items()},
        **{
            f"benchmark_{key}": value.copy() if isinstance(value, dict) else value
            for key, value in benchmark.items()
        },
        **_bucket_return_fields(bucket_label, accum),
        "top_themes": [{"theme": theme, "count": count} for theme, count in top_themes],
    }
    bucket_row.update(_clustered_bucket_metrics(bucket_label, accum))
    return bucket_row


def _build_backtest_bucket_rows(
    evaluation_at: int, accum: dict[str, Any]
) -> list[dict[str, Any]]:
    theme_mature_cutoff = evaluation_at - _THEME_OBSERVATION_SECONDS
    return [
        _backtest_bucket(bucket.label, accum["by_bucket"].get(bucket.label, []), theme_mature_cutoff, accum)
        for bucket in BUCKETS
    ]


def _backtest_sample_counts(inputs: _ScoreBacktestRun) -> dict[str, Any]:
    """Summarize coverage without admitting archived contracts into this query."""
    total = len(inputs.articles)
    invalid_count = len(inputs.invalid_articles)
    invalid_score_count = sum(1 for article in inputs.invalid_articles if _is_invalid_score(article))
    deduped_total = len(inputs.deduped_all)
    theme_mapped_total = proxy_mapped_total = 0
    for article in inputs.articles:
        mapping = _mapping_for_article(article)
        theme_mapped_total += bool(_observed_theme(mapping))
        proxy_mapped_total += _mapped_backtest_symbol(mapping) is not None
    proxy_coverage_raw = proxy_mapped_total / total * 100.0 if total else 0.0
    proxy_coverage = round(proxy_coverage_raw, 1)
    noise_rate = round(invalid_count / deduped_total * 100, 1) if deduped_total else 0
    cluster_identity_fallback_samples = sum(
        _signal_cluster_identity(article).startswith("legacy-link:")
        for article in inputs.articles
    )
    return {
        "total": total, "invalid_count": invalid_count,
        "invalid_score_count": invalid_score_count, "deduped_total": deduped_total,
        "theme_mapped_total": theme_mapped_total, "proxy_mapped_total": proxy_mapped_total,
        "proxy_coverage_raw": proxy_coverage_raw, "proxy_coverage": proxy_coverage,
        "noise_rate": noise_rate,
        "cluster_identity_fallback_samples": cluster_identity_fallback_samples,
    }


def _backtest_optimization(
    inputs: _ScoreBacktestRun, accum: dict[str, Any], counts: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Keep formal, exploratory and legacy control-cohort admission separate."""
    # Tuning admission is stricter than descriptive display: only the durable
    # point-in-time signal ledger may qualify.  Legacy-cache rows can still be
    # clustered for an honest preview, but can never unlock optimization.
    # Only the frozen production-selected query may advance the production
    # posterior gate.  An explicit min_score view can contain rejected rows and
    # is exploratory even when it happens to span many events/result days.
    optimization_keys = (
        {
            key
            for key, stored in accum["clustered_asset_direction"][1].items()
            if str(key[0]).startswith("event:") and stored[2] is not None
        }
        if inputs.history.get("data_source") == "signal_snapshots" and inputs.min_score is None
        else set()
    )
    cohort_history = inputs.history.get("cohort_history")
    if not isinstance(cohort_history, dict):
        cohort_history = {}
    recorded_unselected = (
        int(cohort_history.get("current_unselected_signals") or 0)
        if inputs.history.get("data_source") == "signal_snapshots"
        else 0
    )
    if inputs.history.get("data_source") == "signal_snapshots" and inputs.min_score is None:
        control_cohort = _settle_score_control_cohort(
            inputs.control_population,
            strategy_version=str(inputs.cfg.get("scoring_strategy_version") or ""),
            mapping_version=inputs.mapping_version,
            evaluation_at=inputs.evaluation_at,
        )
    else:
        control_cohort = _settle_score_control_cohort(
            [],
            strategy_version=str(inputs.cfg.get("scoring_strategy_version") or ""),
            mapping_version=inputs.mapping_version,
            evaluation_at=inputs.evaluation_at,
        )
        control_cohort.update(
            {
                "status": (
                    "exploratory_disabled"
                    if inputs.min_score is not None
                    else "legacy_unavailable"
                ),
                "status_label": (
                    "探索视图不参与独立对照"
                    if inputs.min_score is not None
                    else "旧缓存无冻结入选状态"
                ),
                "ready_for_tuning": False,
            }
        )
    optimization_state = _score_optimization_state(
        independent_events=len({key[0] for key in optimization_keys}),
        independent_result_days=len({key[1] for key in optimization_keys}),
        proxy_coverage=counts["proxy_coverage_raw"],
        # A broad min_score query is an exploratory view, not an independently
        # settled selected-vs-unselected control result.  It must never unlock
        # a tuning candidate by itself.
        control_cohort_available=bool(control_cohort.get("ready_for_tuning")),
        control_cohort_recorded=recorded_unselected > 0,
        control_cohort_unselected_signals=recorded_unselected,
        control_query_mode=(
            "exploratory_full_score"
            if inputs.min_score is not None and float(inputs.min_score) == 0.0
            else "exploratory_threshold"
            if inputs.min_score is not None
            else "production_selected"
        ),
    )
    return optimization_state, control_cohort, cohort_history


def _backtest_history_presentation(
    inputs: _ScoreBacktestRun, bucket_rows: list[dict[str, Any]],
    cohort_history: dict[str, Any],
) -> dict[str, Any]:
    """Describe observed history, with archived versions explicitly separate."""
    has_direction_data = any(
        row.get("direction_win_rate") is not None
        or row.get("t1_direction_win_rate") is not None
        or row.get("t2_direction_win_rate") is not None
        or row.get("asset_direction_win_rate") is not None
        or row.get("asset_t1_direction_win_rate") is not None
        or row.get("asset_t2_direction_win_rate") is not None
        or row.get("benchmark_direction_win_rate") is not None
        or row.get("benchmark_t1_direction_win_rate") is not None
        or row.get("benchmark_t2_direction_win_rate") is not None
        for row in bucket_rows
    )

    sample_timestamps = sorted(
        int(article.get("created_at") or 0)
        for article in inputs.articles
        if int(article.get("created_at") or 0) > 0
    )
    actual_start_date = (
        datetime.fromtimestamp(sample_timestamps[0], _MARKET_TZ).date().isoformat()
        if sample_timestamps else None
    )
    actual_end_date = (
        datetime.fromtimestamp(sample_timestamps[-1], _MARKET_TZ).date().isoformat()
        if sample_timestamps else None
    )
    actual_window_days = 0
    if actual_start_date and actual_end_date:
        actual_window_days = (
            datetime.strptime(actual_end_date, "%Y-%m-%d").date()
            - datetime.strptime(actual_start_date, "%Y-%m-%d").date()
        ).days + 1
    data_source = str(inputs.history.get("data_source") or "legacy_news_cache")
    collection_started_at = int(inputs.history.get("collection_started_at") or 0)
    strategy_history_started_at = int(inputs.history.get("first_available_at") or 0)
    requested_cutoff = int(time.time()) - max(1, inputs.days) * 86400
    if data_source == "signal_snapshots":
        history_status = (
            "ready"
            if strategy_history_started_at and strategy_history_started_at <= requested_cutoff
            else "accumulating"
        )
        validation_mode = "historical_association" if has_direction_data else "snapshot_accumulating"
    else:
        history_status = "legacy"
        validation_mode = "legacy_accumulating"
    # Preserve the existing JSON contract for callers that branch on ``mode``;
    # the precise, non-promotional semantics live in validation_mode/label/note.
    mode = "realized_market_direction" if has_direction_data else "proxy_news_corpus_cleaned"
    if data_source == "signal_snapshots":
        note = (
            "历史关联验证使用评分当时冻结的方向、阈值与资产代理；T0 仅描述当日收盘相对前收的方向，"
            "不是信号发布后的收益；T+1/T+2 是目标交易日的单日涨跌，"
            "不是从信号时点开始的累计收益。主题到资产代理是规则映射，存在主观假设；"
            "收益均为毛收益，价格变化包含隔夜跳空，但未计交易成本、滑点和成交约束，"
            "非交易策略回测。"
            "方向展示采用同一冻结事件/结果日只保留最早信号的聚类口径，"
            "调参仍须按结果日分块留出验证。样本充分须同时满足聚类事件数和独立结果交易日门槛。"
        )
        if history_status == "accumulating":
            note += " 当前精确策略的前瞻样本仍在积累，实际覆盖区间短于请求窗口。"
        archived_selected = int(cohort_history.get("archived_selected_signals") or 0)
        version_count = int(cohort_history.get("version_count") or 0)
        if archived_selected > 0:
            note += (
                f" 同模型家族的历史账本仍保留，共{version_count}个策略指纹；"
                f"其中{archived_selected}条旧指纹入选信号仅作分版本参考，"
                "不并入当前策略的正式胜率。"
            )
    else:
        note = (
            "长期信号快照尚无当前策略样本；当前仅展示七天短缓存的 legacy 关联结果，"
            "不代表请求的完整历史窗口，也不用于正式胜率结论。"
        )
    note += (
        " 主题未知的信号单列，排除在主题复现和排行之外。方向命中率按观察条数加权，"
        "近似 95% Wilson 区间假设同日结果完全相关、各结果日相互独立，"
        "按每日样本量计算 Kish 有效日数。"
    )
    return {
        "actual_start_date": actual_start_date, "actual_end_date": actual_end_date,
        "actual_window_days": actual_window_days,
        "collection_started_at": collection_started_at,
        "strategy_history_started_at": strategy_history_started_at,
        "data_source": data_source, "history_status": history_status,
        "validation_mode": validation_mode, "mode": mode, "note": note,
    }


def _backtest_audited_compatibility(
    inputs: _ScoreBacktestRun, data_source: str, cohort_history: dict[str, Any]
) -> dict[str, Any] | None:
    """Load the existing side-by-side preview without promoting its samples."""
    bridge_preview = load_bridge_preview(
        str(inputs.cfg.get("scoring_strategy_version") or ""),
        inputs.mapping_version,
    )
    audited_compatibility = None
    if bridge_preview is not None:
        exact_formal_eligible = (
            data_source == "signal_snapshots" and inputs.min_score is None
        )
        audited_compatibility = {
            "scope": "side_by_side_preview",
            "formal_gate_scope": "exact_current_only",
            "formal_gate_effect": False,
            "auto_apply": False,
            "exact_current": {
                "strategy_version": str(
                    inputs.cfg.get("scoring_strategy_version") or ""
                ),
                "mapping_version": inputs.mapping_version,
                "scored": int(
                    cohort_history.get("current_scored_signals") or 0
                ),
                "selected": int(
                    cohort_history.get("current_selected_signals") or 0
                ),
                "unselected": int(
                    cohort_history.get("current_unselected_signals") or 0
                ),
                "selected_signal_days": int(
                    cohort_history.get("current_selected_signal_days") or 0
                ),
                "formal_eligible": exact_formal_eligible,
                "included_in_current_gate": exact_formal_eligible,
            },
            "bridge_preview": bridge_preview,
        }
    return audited_compatibility


def _assemble_score_backtest_result(
    inputs: _ScoreBacktestRun, accum: dict[str, Any], counts: dict[str, Any],
    presentation: dict[str, Any], cohort_history: dict[str, Any],
    optimization_state: dict[str, Any], control_cohort: dict[str, Any],
    audited_compatibility: dict[str, Any] | None,
    bucket_rows: list[dict[str, Any]], theme_win_rates: dict[str, Any],
) -> dict[str, Any]:
    """Preserve the public descriptive-result contract and generation timing."""
    return {
        "mode": presentation["mode"],
        "validation_mode": presentation["validation_mode"],
        "label": "历史关联验证（毛收益，非交易策略）",
        "history_status": presentation["history_status"],
        "data_source": presentation["data_source"],
        "note": presentation["note"],
        "days": inputs.days,
        "requested_days": inputs.days,
        "actual_start_date": presentation["actual_start_date"],
        "actual_end_date": presentation["actual_end_date"],
        "actual_window_days": presentation["actual_window_days"],
        "collection_started_at": presentation["collection_started_at"],
        "strategy_history_started_at": presentation["strategy_history_started_at"],
        "strategy_version": str(inputs.cfg.get("scoring_strategy_version") or ""),
        "mapping_version": inputs.mapping_version,
        "cohort_history": cohort_history,
        "selection_policy": (
            "stored_aggregation_threshold" if inputs.min_score is None and presentation["data_source"] == "signal_snapshots"
            else "explicit_min_score" if inputs.min_score is not None
            else "legacy_current_threshold"
        ),
        "min_statistical_samples": _MIN_STATISTICAL_SAMPLES,
        "min_independent_result_days": _MIN_INDEPENDENT_RESULT_DAYS,
        "ci_method": "article_weighted_wilson_kish_result_days",
        "clustered_ci_method": "earliest_event_result_day_wilson_kish_result_days",
        "clustered_ci_dependence": "perfect_within_day_independent_between_days",
        "inference_unit": "canonical_event_result_day",
        "preferred_metric_prefix": "clustered_",
        "cluster_identity_fallback_samples": counts["cluster_identity_fallback_samples"],
        "unclusterable_metric_observations": accum["unclusterable_metric_observations"],
        "cluster_result_date_unavailable_observations": (
            accum["cluster_result_date_unavailable_observations"]
        ),
        "min_score": inputs.min_score,
        "theme_observation_as_of": inputs.evaluation_at,
        "scored_signal_samples": int(inputs.history.get("count") or 0),
        "raw_samples": len(inputs.raw_articles),
        "deduped_samples": counts["total"],
        "deduped_total_before_filter": counts["deduped_total"],
        "invalid_samples": counts["invalid_count"],
        "invalid_score_samples": counts["invalid_score_count"],
        "noise_rate": counts["noise_rate"],
        "dedupe_removed": max(0, len(inputs.raw_articles) - counts["deduped_total"]),
        "theme_mapping_coverage": round(counts["theme_mapped_total"] / counts["total"] * 100, 1) if counts["total"] else 0,
        "theme_mapped_samples": counts["theme_mapped_total"],
        "theme_unknown_samples": counts["total"] - counts["theme_mapped_total"],
        "mapping_coverage": counts["proxy_coverage"],
        "proxy_coverage": counts["proxy_coverage"],
        "proxy_mapped_samples": counts["proxy_mapped_total"],
        "unique_signal_days": len({
            _trade_date(int(article.get("created_at") or 0))
            for article in inputs.articles if int(article.get("created_at") or 0) > 0
        }),
        "benchmark_symbol": _BENCHMARK_SYMBOL,
        "optimization": optimization_state,
        "control_cohort": control_cohort,
        **(
            {"audited_compatibility": audited_compatibility}
            if audited_compatibility is not None
            else {}
        ),
        "eligibility_funnel": _build_score_eligibility_funnel(
            data_source=presentation["data_source"],
            min_score=inputs.min_score,
            history=inputs.history,
            cohort_history=cohort_history,
            query_rows=len(inputs.raw_articles),
            wire_deduped=counts["deduped_total"],
            valid_score=counts["total"],
            proxy_mapped=counts["proxy_mapped_total"],
            optimization_state=optimization_state,
            control_cohort=control_cohort,
        ),
        "buckets": bucket_rows,
        "theme_win_rates": theme_win_rates,
        "generated_at": int(time.time()),
    }


def run_score_backtest(days: int = 90, min_score: float | None = None) -> dict[str, Any]:
    """Run descriptive association analysis on AI score quality.

    Computes historical direction accuracy and gross return association between
    AI-scored signals and subsequent market price movements. This is NOT an
    execution-aware trading backtest - it measures association, not causality.

    The analysis uses frozen point-in-time signal snapshots from the
    backtest_signals ledger, bound to exact scoring strategy fingerprint x
    mapping version contracts. Results are never merged across contracts.

    Args:
        days: Lookback window in calendar days (default: 90). Actual coverage
            depends on signal availability and may be shorter.
        min_score: Optional score threshold filter. When None (default), uses
            the stored aggregation threshold. Explicit 0 creates an exploratory
            view that cannot advance optimization gates.

    Returns:
        dict with keys:
            - history_status: accumulating | mature | insufficient
            - selection_policy: How the score threshold was determined
            - buckets: List of score bucket results with direction/return stats
            - optimization: Gate readiness for score threshold tuning
            - control_cohort: Independent T+1 selected vs unselected comparison
            - deduped_samples: Number of analyzed signals
            - unique_signal_days: Independent signal calendar days
            - proxy_coverage: Percent of signals with valid market proxy
            - cohort_history: Contract family statistics

    Statistical thresholds:
        - Descriptive: >=30 samples, >=30 independent result days
        - Optimization gate: >=100 independent events, >=60 result days,
          >=80 percent proxy coverage, control cohort recorded

    Raises:
        RuntimeError: If mapping contract is unavailable.

    See Also:
        docs/model-quality.md for the complete governance framework.
    """

    inputs = _load_score_backtest_run(days, min_score)
    accum = _initialize_metric_accumulators()
    _accumulate_backtest_articles(inputs.articles, inputs.evaluation_at, accum)
    unclusterable, unavailable_dates = _accumulate_backtest_clusters(
        inputs.articles, accum, evaluation_at=inputs.evaluation_at,
    )
    accum["unclusterable_metric_observations"] = unclusterable
    accum["cluster_result_date_unavailable_observations"] = unavailable_dates
    bucket_rows = _build_backtest_bucket_rows(inputs.evaluation_at, accum)
    counts = _backtest_sample_counts(inputs)
    optimization, control, cohort_history = _backtest_optimization(inputs, accum, counts)
    theme_win_rates = _theme_future_win_rate(inputs.articles, evaluation_at=inputs.evaluation_at)
    presentation = _backtest_history_presentation(inputs, bucket_rows, cohort_history)
    audited_compatibility = _backtest_audited_compatibility(
        inputs, presentation["data_source"], cohort_history
    )
    return _assemble_score_backtest_result(
        inputs, accum, counts, presentation, cohort_history, optimization, control,
        audited_compatibility, bucket_rows, theme_win_rates,
    )
