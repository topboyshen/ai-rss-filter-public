"""
AI-Filter Dashboard 路由：首页、Dashboard、行情、小部件、Digest
"""
import time
import json
import hashlib
import math
import logging
import re
import os
import threading
from datetime import datetime
from utils.beijing_time import beijing_now, beijing_fromtimestamp
from html import escape as html_escape
from flask import Blueprint, Response, request, render_template_string, redirect

import sse_engine
from routes.security import rate_limit
from routes.ops_feed_layout import OPS_FEED_LAYOUT_STYLE
from routes.browser_auth import (
    apply_browser_security_headers,
    browser_error,
    dashboard_login_redirect,
    get_dashboard_auth,
    request_prefers_html,
    verify_session_csrf,
)
from routes.shared import (
    _cfg,
    check_api_key,
    feed_unavailable_response,
    DB,
    flush_stats,
    is_refresh_job_running,
    _staleness_info,
    DASHBOARD_TEMPLATE,
)
from db import database
from core.relevance import is_explicitly_irrelevant
from services.intelligence_query import IRRELEVANT_TAGS
from services.market_quotes import cached_quotes_html
from services.navigation_origins import briefing_public_base, news_home_origin, reading_url
from db.database import db_lock, get_connection
from scoring_provenance import (
    DEFAULT_FEED_SCORE_COUNTS,
    FEED_SCORE_CATEGORY_LABEL_BY_KEY,
    FEED_SCORE_CATEGORY_LABELS,
    FORMAL_SIGNAL_SCORE_PATHS,
    SCORE_PATH_SPECS,
    mask_public_quality_metrics,
    normalize_score_path,
    scoring_contract_bucket,
)
from utils.helpers import (
    escape_xml,
    feed_data_health,
    format_article_display_title,
    safe_http_url,
)
from core.briefing_assembly import normalize_briefing_policy
from core.digest_engine import (
    dedupe_articles,
    enrich_article_analysis,
    render_digest,
    render_themes_html,
)
from core.briefing_copies import display_copy_key
from services.display_title_fold import fold_briefing_rows, normalize_display_headline
from core.config import load_config
from core.user_feedback import resolve_scoring_contract
from services.digest import _push_digest_to_telegram
from services.quant_market_context import attach_quant_market_context
from services import model_quality_card
from services.release_info import release_version
from services.dashboard_ops import build_dashboard_ops
from services import briefing as briefing_service
from core.processor import _is_quiet_mode

logger = logging.getLogger(__name__)
dash_bp = Blueprint("dash", __name__)
_OPS_WIDGET_CACHE: dict = {}
_OPS_WIDGET_CACHE_LOCK = threading.Lock()
_OPS_SUMMARY_CACHE_TTL_SEC = 30.0
_OPS_FEEDS_CACHE_TTL_SEC = 60.0
_OPS_WIDGET_CACHE_MAX_ENTRIES = 8


def _snapshot_age_seconds(generated_at: str) -> float | None:
    """Seconds since generation; None when the timestamp cannot be trusted.

    An unparseable timestamp must never read as "fresh by default" through a
    silent arithmetic failure, so parse errors are distinguished from real
    ages by returning ``None`` and the caller keeps the legacy ready state.
    """
    from datetime import datetime, timezone

    raw = str(generated_at or "").strip()
    if not raw:
        return None
    try:
        generated = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if generated.tzinfo is None:
        return None
    try:
        return (datetime.now(timezone.utc) - generated).total_seconds()
    except (TypeError, ValueError, OSError):
        return None

_QUALITY_CARD_ENTRY_PATTERN = re.compile(
    r'<span class="quality-card-entry">.*?</span>', re.DOTALL
)


def _without_quality_card_entry(html: str) -> str:
    """The full page already exposes the inline 完整市场指标 entry."""
    return _QUALITY_CARD_ENTRY_PATTERN.sub("", str(html or ""), count=1)


def _prepend_stale_banner(
    html: str,
    generated_at: str,
    age_seconds: float,
    *,
    reason: str = "expired",
) -> str:
    """Keep stale content, without adding a positional homepage grid item."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    raw = str(generated_at or "").strip()
    try:
        local = (
            datetime.fromisoformat(raw.replace("Z", "+00:00"))
            .astimezone(ZoneInfo("Asia/Shanghai"))
            .strftime("%m-%d %H:%M")
        )
    except (ValueError, OSError):
        local = "时间未知"
    if reason == "future":
        claim = f'快照时间异常：生成于 {escape_xml(local)}（晚于当前时间）；'
    else:
        claim = (
            f'数据已过期：快照生成于 {escape_xml(local)}，'
            '已超过预期刷新间隔；'
        )
    banner = (
        '<div class="dashboard-snapshot-warning" role="status" '
        'style="padding:10px 12px;margin-bottom:10px;border:1px solid '
        'rgba(148,163,184,.4);border-radius:10px;font-size:12px;line-height:1.5;'
        'color:var(--color-text-subdue,inherit);overflow-wrap:anywhere;">'
        f'{claim}当前数据状态未知，以下为最近一次成功快照，仅供参考。</div>'
    )
    html = str(html or "")
    window = sse_engine.READING_WINDOW_START.match(html)
    if window is not None:
        # The reading shell is flattened with display:contents in Glance.
        # A new root sibling shifts the sidebar's row and separates feature
        # cards. Nest the notice in the existing full-width edition header.
        return html[:window.end()] + banner + html[window.end():]
    return banner + html


def _event_digest_calendar_state(html: str) -> tuple[str, bool]:
    """A yesterday digest is not today's news even inside the age allowance.

    Inspect only published HTML. Never query data or rewrite its date/week
    links to the current date while continuing to show the previous content.
    Legacy radar artifacts have no digest marker and retain their semantics.
    """
    from zoneinfo import ZoneInfo

    marker = re.search(r'\bdata-report-date="([^"]*)"', html)
    if marker is None:
        return html, False
    day = marker.group(1)
    today = datetime.fromtimestamp(time.time(), ZoneInfo("Asia/Shanghai")).date().isoformat()
    if day == today:
        return html, False
    warning = (
        '<div class="dashboard-snapshot-warning" role="status" '
        'style="padding:10px;overflow-wrap:anywhere;font-size:12px;">'
        '事件日期与今天不符：以下保留原日期快照，今日变化待刷新；'
        '当前数据状态未知。请核对卡片日期与截止时间。</div>'
    )
    return warning + html, True


def _prepend_realtime_snapshot_time(html: str, generated_at: str) -> str:
    """Annotate the existing reading header, never add a top-level sibling.

    Glance applies positional styles to the widget's root elements.  Unknown
    or legacy markup is therefore left byte-for-byte unchanged; its timestamp
    remains available in the response header.
    """
    from zoneinfo import ZoneInfo

    window = sse_engine.READING_WINDOW_START.match(html)
    if window is None:
        return html
    try:
        stamp = datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError("snapshot timestamp must have a timezone")
        local = stamp.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        local = "时间未知"
    annotation = (
        '<span class="dashboard-snapshot-time" style="display:block;font-size:11px;'
        'line-height:1.7;color:var(--color-text-subdue,inherit);">'
        f'页面数据快照：{escape_xml(local)}（北京时间；非新闻发布时间）</span>'
    )
    return html[:window.end()] + annotation + html[window.end():]


def _dashboard_snapshot_response(
    card: str,
    *,
    title: str,
    cache_seconds: int,
    expected_contract: tuple[str, str] | None = None,
    drop_card_entry_link: bool = False,
) -> Response | None:
    """Return a worker-published card snapshot in the Web role.

    Tests and the local all-in-one process retain the existing live behavior.
    Production Web requests never compute a snapshot: a missing, corrupt, or
    wrong-contract artifact becomes a fast 200 placeholder while the durable
    worker keeps the previous successful artifact untouched.
    """
    from services.shared_cache import process_role

    configured = str(
        os.environ.get("AI_FILTER_DASHBOARD_SNAPSHOTS") or ""
    ).strip().casefold() in {"1", "true", "yes", "on"}
    if not configured or process_role() != "web":
        return None

    try:
        from services.dashboard_snapshots import read_dashboard_snapshot, snapshot_max_age_seconds

        snapshot = read_dashboard_snapshot(
            card,
            expected_contract=expected_contract,
        )
    except Exception:
        logger.exception("Dashboard snapshot read failed for %s", card)
        snapshot = None

    if snapshot is None:
        html = (
            '<div style="padding:22px;text-align:center;border:1px dashed '
            'rgba(148,163,184,.35);border-radius:14px;color:'
            'var(--color-text-subdue,inherit);font-size:12px;line-height:1.6;">'
            '后台快照正在生成；最近成功版本暂不可用。'
            '</div>'
        )
        state = "unavailable"
        generated_at = ""
    else:
        html = str(snapshot["html"])
        if drop_card_entry_link:
            html = _without_quality_card_entry(html)
        generated_at = str(snapshot.get("generated_at") or "")
        if card == "realtime":
            html = _prepend_realtime_snapshot_time(html, generated_at)
            html, ingestion_state = sse_engine.published_realtime_ingestion_coverage(html)
        age_seconds = _snapshot_age_seconds(generated_at)
        if age_seconds is None:
            state = "ready"
        elif age_seconds < 0:
            # A future timestamp is not freshness evidence; the writer and
            # reader both reject normal future stamps, so reaching here means
            # an untrustworthy artifact and it must not read as ready.
            html = _prepend_stale_banner(
                html, generated_at, age_seconds, reason="future"
            )
            state = "stale"
        elif age_seconds > snapshot_max_age_seconds():
            html = _prepend_stale_banner(
                html, generated_at, age_seconds, reason="expired"
            )
            state = "stale"
        else:
            state = "ready"
        if card == "event_radar":
            html, date_stale = _event_digest_calendar_state(html)
            if date_stale:
                state = "stale"

    response = Response(html, mimetype="text/html")
    response.headers["Widget-Title"] = title
    response.headers["Widget-Content-Type"] = "html"
    response.headers["Cache-Control"] = (
        f"public, max-age={max(1, int(cache_seconds))}"
    )
    response.headers["X-Card-Snapshot-State"] = state
    if card == "realtime" and snapshot is not None:
        response.headers["X-Card-Ingestion-State"] = ingestion_state
    if generated_at:
        response.headers["X-Card-Snapshot-Generated-At"] = generated_at
    return response


def _parse_realtime_min_score(raw_value: str | None) -> float | None:
    """Parse the optional public score filter and reject non-finite values."""
    if raw_value is None or not str(raw_value).strip():
        return None
    try:
        value = float(raw_value)
    except (TypeError, ValueError) as exc:
        raise ValueError("min_score must be a number from 0 through 10") from exc
    if not math.isfinite(value) or not 0.0 <= value <= 10.0:
        raise ValueError("min_score must be a finite number from 0 through 10")
    return value


def glance_sse_widget() -> Response:
    """Glance extension widget: DB 回退渲染的实时重点情报卡片。

    Glance 通过 extension cache 定时刷新该 HTML。

    查询参数:
      feed_url — 仅展示指定 RSS 源的高分条目（与 config feeds.url 一致）
    """
    if not request.args:
        snapshot_response = _dashboard_snapshot_response(
            "realtime",
            title="Priority Intelligence",
            cache_seconds=30,
        )
        if snapshot_response is not None:
            return snapshot_response
    feed_url = (request.args.get("feed_url") or "").strip() or None
    explicit_min_score = request.args.get("min_score")
    try:
        min_score = _parse_realtime_min_score(explicit_min_score)
    except ValueError as exc:
        return Response(str(exc), status=400, mimetype="text/plain")

    try:
        from services.dashboard_snapshots import snapshots_enabled
        from services.shared_cache import process_role

        strict_snapshot_build = snapshots_enabled() and process_role() == "worker"
    except Exception:
        strict_snapshot_build = False
    html = sse_engine.render_realtime_card(
        feed_url=feed_url, min_score=min_score, strict=strict_snapshot_build,
    )
    if not strict_snapshot_build:
        html, _ = sse_engine.prepend_realtime_ingestion_coverage(html)
    return Response(html, mimetype="text/html")


def _auth_error():
    return browser_error("Unauthorized", 401)


def _ops_cached_value(key, ttl_seconds, loader):
    """Bound repeated public widget reads without caching request objects."""
    now = time.monotonic()
    with _OPS_WIDGET_CACHE_LOCK:
        expired = [
            cache_key
            for cache_key, (expires_at, _value) in _OPS_WIDGET_CACHE.items()
            if expires_at <= now
        ]
        for cache_key in expired:
            _OPS_WIDGET_CACHE.pop(cache_key, None)

        cached = _OPS_WIDGET_CACHE.get(key)
        if cached is not None:
            return cached[1]

        # Compute under the same lock: these widgets are small and this avoids
        # a thundering herd issuing identical SQLite scans after expiry.
        value = loader()
        if len(_OPS_WIDGET_CACHE) >= _OPS_WIDGET_CACHE_MAX_ENTRIES:
            oldest_key = min(
                _OPS_WIDGET_CACHE,
                key=lambda item: _OPS_WIDGET_CACHE[item][0],
            )
            _OPS_WIDGET_CACHE.pop(oldest_key, None)
        _OPS_WIDGET_CACHE[key] = (now + max(1.0, float(ttl_seconds)), value)
        return value


def _bool_arg(name: str) -> bool:
    return request.args.get(name, "false").strip().lower() == "true"


def _bounded_int_arg(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(request.args.get(name, default))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def _bounded_float_arg(name: str, default, minimum: float, maximum: float):
    raw = request.args.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value):
        return default
    return max(minimum, min(maximum, value))


def _is_clean_summary_article(row):
    link, title, raw_title, score, tag, logic, summary, created_at = row[:8]
    tag_text = str(tag or "").strip()
    summary_text = str(summary or "").strip()
    title_text = str(title or "")
    if not summary_text or len(summary_text) < 18:
        return False
    if tag_text in IRRELEVANT_TAGS or is_explicitly_irrelevant(tag_text, logic):
        return False
    if tag_text.isdigit() or tag_text == "|`":
        return False
    if summary_text.count("1") > max(8, len(summary_text) // 5):
        return False
    hard_noise = ["ETF", "LOF", "赎回业务", "申购", "中签", "股权登记", "除权除息"]
    if any(x in title_text for x in hard_noise):
        return False
    return True


def _get_dashboard_summary_articles(min_score=None, limit=12, hours=48):
    """Dashboard AI 智能总结：跨策略展示近 48 小时可读高分总结。"""
    rows = DB.get_high_score_articles_with_summary(
        min_score=min_score, limit=limit * 4, hours=hours, cfg=_cfg()
    )
    clean_rows = []
    seen = set()
    seen_headlines: set[str] = set()
    for row in rows:
        if not _is_clean_summary_article(row):
            continue
        key = display_copy_key({"title": row[1], "raw_title": row[2]}, row[7])
        if key is not None:
            identity = (key, row[4], row[6])
            if identity in seen:
                continue
            seen.add(identity)
        headline = normalize_display_headline(row[2] or row[1])
        if headline:
            if headline in seen_headlines:
                continue
            seen_headlines.add(headline)
        clean_rows.append(tuple(row))
        if len(clean_rows) >= limit:
            break
    return clean_rows[:limit]


def _safe_dashboard_summary_articles(rows):
    """Return display-only copies whose link field is safe for an href."""
    safe_rows = []
    for row in rows or []:
        values = tuple(row)
        if values:
            values = (safe_http_url(values[0]), *values[1:])
        safe_rows.append(values)
    return safe_rows


def _get_recent_high_score_count(min_score=None, hours=48):
    """Dashboard 顶部统计：近 48 小时真实高分情报数，不要求已有 summary。"""
    cutoff = int(time.time()) - hours * 3600
    score_paths = tuple(sorted(FORMAL_SIGNAL_SCORE_PATHS))
    path_placeholders = ",".join("?" for _ in score_paths)
    with db_lock:
        with get_connection() as conn:
            rows = conn.execute(
                "SELECT score, feed_url, tag, logic FROM news_cache WHERE created_at > ? "
                "AND LOWER(TRIM(COALESCE(score_path, ''))) IN "
                f"({path_placeholders})",
                (cutoff, *score_paths),
            ).fetchall()
    cfg = _cfg()
    count = 0
    for score, feed_url, tag, logic in rows:
        if score is None or tag in IRRELEVANT_TAGS or is_explicitly_irrelevant(tag, logic):
            continue
        threshold = float(min_score) if min_score is not None else DB.get_feed_thresholds(cfg, feed_url or "")["aggregation"]
        if float(score) >= threshold:
            count += 1
    return count


def _feed_score_category(score_path, score, threshold, error_type=""):
    """Explain one cache row; model-failure paths are not formal acceptance.

    ``fallback_local`` means every LLM backend failed before the local
    fallback scored the item, so it must not be reported as 正式达标.
    """
    path = normalize_score_path(score_path)
    error = str(error_type or "").strip().casefold()
    spec = SCORE_PATH_SPECS.get(path)
    if spec and spec.category in {
        "similarity",
        "safe_contract",
        "safe_grounding",
        "insufficient_input",
        "market_flash",
    }:
        return spec.category
    if path == "fallback_local" or error == "llm_backends_exhausted":
        return "model_failure"
    if path in {"parse_error", "quality_quarantine"} or error in {
        "parse_error",
        "score_error",
    }:
        return "processing_error"
    if path in FORMAL_SIGNAL_SCORE_PATHS:
        if score is None:
            return "other_excluded"
        return "passed" if float(score) >= threshold else "below_threshold"
    return "other_excluded"


def _summarize_feed_score_rows(rows, cfg):
    """Count only the current scoring contract; other contracts stay separate.

    Old-contract rejection counts must not be used to judge the running
    version, so rows whose contract bucket differs from the configured one go
    to ``other_contract_total`` and never enter the reason counts. A patch-only
    identity change shares the bucket and keeps the posterior series.
    """
    current_version = scoring_contract_bucket(
        cfg.get("scoring_contract_version")
        or cfg.get("scoring_strategy_version")
    )
    stats_map = {}
    for feed_url, score, created_at, score_path, error_type, strategy_version, tag, logic in rows:
        feed_url = feed_url or ""
        feed_cfg = DB.get_feed_config(cfg, feed_url)
        canonical_url = feed_cfg.get("url") or feed_url
        bucket = stats_map.setdefault(canonical_url, {
            "articles_total": 0, "articles_passed": 0,
            "other_contract_total": 0,
            "score_sum": 0.0, "score_count": 0, "latest_article_at": 0,
            "counts": DEFAULT_FEED_SCORE_COUNTS.copy(),
        })
        # ``news_cache.created_at`` is the article's publish/update time, not
        # the time this source was checked.  Keep it as a separate signal and
        # never promote it to ``last_check``.
        bucket["latest_article_at"] = max(
            bucket["latest_article_at"], int(created_at or 0)
        )
        version = str(strategy_version or "").strip()
        if current_version and scoring_contract_bucket(version) != current_version:
            bucket["other_contract_total"] += 1
            continue
        bucket["articles_total"] += 1
        category = _feed_score_category(
            score_path, score,
            DB.get_feed_thresholds(cfg, canonical_url)["aggregation"],
            error_type,
        )
        if category == "passed" and (tag in IRRELEVANT_TAGS or is_explicitly_irrelevant(tag, logic)):
            category = "other_excluded"
        bucket["counts"][category] += 1
        if score is not None and normalize_score_path(score_path) in FORMAL_SIGNAL_SCORE_PATHS:
            bucket["score_sum"] += float(score)
            bucket["score_count"] += 1
        bucket["articles_passed"] = bucket["counts"]["passed"]
    for bucket in stats_map.values():
        count = bucket.pop("score_count")
        score_sum = bucket.pop("score_sum")
        bucket["avg_score"] = score_sum / count if count else None
    return stats_map


def _feed_zero_output_reason(bucket, health):
    """Say why a source produced nothing; unknown stays explicit.

    Old-contract rows are not "no new articles": the current contract has
    simply not scored anything yet, and that must be named as such.
    """
    if bucket.get("articles_passed"):
        return ""
    counts = bucket.get("counts") or {}
    total = int(bucket.get("articles_total") or 0)
    other_contract = int(bucket.get("other_contract_total") or 0)
    health = health or {}
    empty_checks = int(health.get("consecutive_empty_checks") or 0)
    last_nonempty = int(health.get("last_nonempty_at") or 0)
    reasons = []
    if total == 0:
        if other_contract:
            reasons.append(
                f"近24h暂无当前契约样本（其他评分契约 {other_contract} 条未计入）"
            )
            if empty_checks > 0:
                reasons.append(f"空源连击 {empty_checks} 次")
        elif empty_checks > 0:
            reasons.append(f"近24h无新文章（连续空检查 {empty_checks} 次）")
        elif last_nonempty > 0:
            reasons.append("近24h无新文章")
        else:
            reasons.append("近24h无新文章；原因未完整记录")
    else:
        for key in (
            "below_threshold",
            "similarity",
            "safe_contract",
            "safe_grounding",
            "market_flash",
            "insufficient_input",
            "model_failure",
            "processing_error",
            "other_excluded",
        ):
            if counts.get(key):
                reasons.append(
                    f"{FEED_SCORE_CATEGORY_LABEL_BY_KEY[key]} {counts[key]}"
                )
        if not reasons:
            reasons.append("原因未完整记录")
        if other_contract:
            reasons.append(f"其他评分契约 {other_contract} 条未计入")
    return "；".join(reasons)


def _feed_metric_detail(row, bucket, threshold, health=None):
    total, passed = row[6:8]
    counts = bucket.get("counts") or DEFAULT_FEED_SCORE_COUNTS.copy()
    return {
        "threshold": threshold,
        "counts": counts,
        "rate_text": f"{round(passed / total * 100, 1)}%" if total else "暂无24h样本",
        "other_contract_total": int(bucket.get("other_contract_total") or 0),
        "latest_article_at": int(bucket.get("latest_article_at") or 0),
        "zero_output_reason": _feed_zero_output_reason(bucket, health),
        "breakdown_text": " · ".join(
            f"{label} {counts[key]}" for key, label in FEED_SCORE_CATEGORY_LABELS
        ) if total else "未计入近24h主来源样本，不代表抓取失败",
    }


def _get_feed_health_snapshot():
    """Return source health and score explanations from the same cache rows.
    
    第一项保持与 DB.get_feed_health() 兼容的元组列表，第二项为按源解释：
    (url, name, last_check, response_time_ms, success, fail, articles_total,
     articles_passed, avg_score, last_error, consecutive_empty_checks,
     last_nonempty_at)

    ``last_check`` 只取 feed_health 记录的拉源检查时间；文章发布时间只通过
    第二项的 ``latest_article_at`` 暴露，二者不得混用。
    """
    from db.database import db_lock, get_connection
    from core.config import config as _cfg
    
    cfg = _cfg.cfg
    feeds = cfg.get("feeds", [])
    
    # 获取各源24小时统计；通过数使用统一阈值网关在 Python 侧计算。
    # 同时读取 feed_health 作为“最近拉源是否成功”的兜底信号：官方/交易所源
    # 可能长期没有新文章或全部低分，不能因此被误报为源不可用。
    with db_lock:
        with get_connection() as conn:
            rows = conn.execute('''
                SELECT feed_url, score, created_at, score_path, error_type,
                       strategy_version, tag, logic
                FROM news_cache
                WHERE created_at > strftime("%s", "now", "-24 hours")
            ''').fetchall()
            health_rows = conn.execute('''
                SELECT url, last_check, response_time_ms, success, fail, last_error,
                       consecutive_empty_checks, last_nonempty_at
                FROM feed_health
                ORDER BY last_check DESC
            ''').fetchall()

    def _safe_int(value, default=0):
        try:
            return int(value or default)
        except (TypeError, ValueError):
            return default

    stats_map = _summarize_feed_score_rows(rows, cfg)
    health_map = {}
    for (
        health_url,
        last_check,
        response_ms,
        success,
        fail,
        last_error,
        consecutive_empty_checks,
        last_nonempty_at,
    ) in health_rows:
        health_url = health_url or ""
        feed_cfg = DB.get_feed_config(cfg, health_url)
        canonical_url = feed_cfg.get("url") or health_url
        if canonical_url in health_map:
            continue
        health_map[canonical_url] = {
            "last_check": _safe_int(last_check),
            "response_time_ms": _safe_int(response_ms),
            "success": _safe_int(success),
            "fail": _safe_int(fail),
            "last_error": last_error,
            "consecutive_empty_checks": _safe_int(consecutive_empty_checks),
            "last_nonempty_at": _safe_int(last_nonempty_at),
        }
    # 按 config 中 enabled 的 feeds 顺序构建返回列表，忽略已禁用或历史旧路由缓存。
    results = []
    for feed in feeds:
        url = feed.get("url", "")
        name = feed.get("name", url)
        if not url or not feed.get("enabled", True):
            continue
        s = stats_map.get(url, {})
        h = health_map.get(url, {})
        avg_score = s.get("avg_score", None)
        articles_total = s.get("articles_total", 0)
        # A source's "last checked" is the actual fetch-check time recorded by
        # feed_health.  Article publish times live in news_cache and are exposed
        # separately as ``latest_article_at``; mixing them made a future-dated
        # article render a future "last check".
        last_check = h.get("last_check", 0)
        success = h.get("success", 0) or (1 if articles_total else 0)
        results.append((
            url,
            name,
            last_check,
            h.get("response_time_ms", 0),
            success,
            h.get("fail", 0),
            articles_total,
            s.get("articles_passed", 0),
            round(avg_score, 2) if avg_score is not None else None,
            h.get("last_error"),
            h.get("consecutive_empty_checks", 0),
            h.get("last_nonempty_at", 0),
        ))
    
    empty_bucket = {
        "articles_total": 0,
        "articles_passed": 0,
        "other_contract_total": 0,
        "counts": DEFAULT_FEED_SCORE_COUNTS.copy(),
    }
    details = {
        row[0]: _feed_metric_detail(
            row,
            stats_map.get(row[0]) or empty_bucket,
            DB.get_feed_thresholds(cfg, row[0])["aggregation"],
            health_map.get(row[0], {}),
        ) for row in results
    }
    return results, details


def _get_health_from_news_cache():
    """Keep the existing 12-field health tuple contract for API consumers."""
    return _get_feed_health_snapshot()[0]


@dash_bp.route("/")
def index():
    cfg = _cfg()
    html = '<!DOCTYPE html><html><head><meta charset="utf-8"><title>AI-Filter</title>'
    html += '<style>body{font-family:sans-serif;max-width:600px;margin:40px auto;padding:20px;background:#0f0f1a;color:#e0e0e0}'
    html += 'h1{color:#f0c040}a{color:#4dabf7;text-decoration:none}a:hover{text-decoration:underline}'
    html += 'ul{line-height:2}</style></head><body>'
    html += '<h1>AI-Filter ' + html_escape(release_version()) + '</h1>'
    html += '<p>A-Share Macro Intelligence Filter | Local/Qwen first · Kimi deep review · configured fallback</p><ul>'
    html += '<li><a href="/health">/health</a> - Health Check</li>'
    html += '<li><a href="/dashboard">/dashboard</a> - Dashboard（含今日情报 Briefing）</li>'
    html += '<li><a href="/dashboard/events">/dashboard/events</a> - 统一事件雷达</li>'
    html += '<li><a href="/briefing?format=html">/briefing</a> - 今日情报 Briefing</li>'
    html += '<li><a href="/quotes">/quotes</a> - Market Data</li>'
    sample = (cfg.get("feeds") or [{}])[0].get("url", "http://127.0.0.1:1200/cls/depth")
    html += '<li><code>/filter?url=...</code> — 单源过滤（需 <code>X-API-Key</code> 或 <code>key=</code>，示例源：' + escape_xml(sample) + '）</li>'
    html += '<li><code>/filter/multi?urls=url1,url2</code> — 多源合并</li>'
    html += '</ul><p style="color:#888;font-size:12px;margin-top:40px">'
    thresholds = DB.get_feed_thresholds(cfg, "")
    similarity = (cfg.get("threshold") or {}).get("similarity", "N/A")
    html += 'Notify Threshold: ' + escape_xml(thresholds["notify"]) + ' | '
    html += 'Pass Threshold: ' + escape_xml(thresholds["pass"]) + ' | '
    html += 'Similarity: ' + escape_xml(similarity)
    html += '</p></body></html>'
    return Response(html, mimetype="text/html")


def _quotes_response(html):
    if request.args.getlist("view") == ["reading"]:
        from services.reading_market import fold_market_quotes

        html = fold_market_quotes(html)
    rsp = Response(html, mimetype="text/html")
    rsp.headers["Widget-Title"] = "Market Quotes"
    rsp.headers["Widget-Content-Type"] = "html"
    rsp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    rsp.headers["Pragma"] = "no-cache"
    rsp.headers["Expires"] = "0"
    return rsp


def _quotes_placeholder_html():
    return (
        '<div style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;">'
        + '<div style="padding:14px 16px;border-radius:16px;background:hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 5%),.66);'
        + 'border:1px solid hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 18%),.18);color:var(--color-text-subdue,inherit);font-size:12px;">'
        + '行情数据后台刷新中，不阻塞总控台加载。'
        + '</div></div>'
    )


@dash_bp.route("/quotes")
def quotes():
    html = cached_quotes_html()
    return _quotes_response(html if html is not None else _quotes_placeholder_html())


def _feedback_strategy_version() -> str:
    resolved = resolve_scoring_contract(load_config(), register_snapshot=False)
    return str(resolved.get("scoring_strategy_version") or "").strip()


def _enqueue_dashboard_snapshot_refresh(invalidation_token: str) -> str:
    from services.webhook_queue import submit_background_task

    return submit_background_task(
        {
            "task_type": "dashboard_snapshot_refresh",
            "snapshot_version": 1,
            "release_version": release_version(),
            "invalidation_token": invalidation_token,
        }
    )


@dash_bp.route("/feedback", methods=["POST"])
def feedback():
    auth = get_dashboard_auth()
    if auth is None:
        return _auth_error()
    if not verify_session_csrf(auth):
        return browser_error("Forbidden", 403)
    link = request.form.get("link", "").strip()[:2048]
    label = request.form.get("label", "").strip()[:32]
    target_score = request.form.get("target_score", "").strip()[:32]
    note = request.form.get("note", "").strip()[:1000]
    if link and label in {"good", "bad", "missed", "duplicate"}:
        try:
            score_val = float(target_score) if target_score else None
        except ValueError:
            score_val = None
        if score_val is not None:
            score_val = max(0.0, min(10.0, score_val)) if math.isfinite(score_val) else None
        from services.dashboard_snapshots import (
            model_quality_feedback_invalidation,
            snapshots_enabled,
        )

        if not snapshots_enabled():
            DB.add_article_feedback(link, label, score_val, note)
        else:
            # The marker is durable before the feedback commit.  Contract
            # lookup is allowed on this authenticated mutation path; the
            # public model-quality GET remains file-only.
            with model_quality_feedback_invalidation() as invalidation:
                try:
                    before = _feedback_strategy_version()
                except Exception:
                    logger.warning(
                        "Feedback pre-mutation contract lookup failed",
                        exc_info=True,
                    )
                    before = ""
                DB.add_article_feedback(link, label, score_val, note)
                invalidation.keep_invalidated()
                try:
                    after = _feedback_strategy_version()
                except Exception:
                    logger.warning(
                        "Feedback post-mutation contract lookup failed",
                        exc_info=True,
                    )
                    after = ""
                if before and after and before == after:
                    invalidation.restore_previous_state()
                else:
                    try:
                        outcome = _enqueue_dashboard_snapshot_refresh(
                            invalidation.token
                        )
                        logger.info(
                            "Feedback dashboard snapshot refresh=%s", outcome
                        )
                    except Exception:
                        # The marker must remain fail-closed after a committed
                        # contract mutation even if durable enqueue is down.
                        logger.exception(
                            "Feedback dashboard snapshot enqueue failed"
                        )
    return apply_browser_security_headers(redirect("/dashboard", code=303))


@dash_bp.route("/dashboard")
def dashboard():
    auth = get_dashboard_auth()
    if auth is None:
        if request.headers.get("X-API-Key") is None and request_prefers_html():
            return dashboard_login_redirect()
        return _auth_error()
    cfg = _cfg()
    flush_stats(DB.update_stats)
    stats_row = DB.get_stats()
    dist_rows = DB.get_score_distribution(days=7)
    quality_metrics = DB.get_quality_metrics(hours=24, cfg=cfg)
    # Share the same window and reason counts as the Feed widget.
    health_rows, feed_metric_details = _get_feed_health_snapshot()
    log_rows = DB.get_request_logs(limit=20)

    total_req = stats_row[0] if stats_row else 0
    api_calls = stats_row[1] if stats_row else 0
    cache_hits = stats_row[2] if stats_row else 0
    sim_hits = stats_row[3] if stats_row else 0
    blacklist_hits = stats_row[4] if stats_row else 0
    fast_pass_hits = stats_row[5] if stats_row else 0
    filtered = stats_row[6] if stats_row else 0
    passed = stats_row[7] if stats_row else 0
    total_processed = filtered + passed
    savings_rate = round((cache_hits + sim_hits + blacklist_hits + fast_pass_hits) / total_processed * 100, 1) if total_processed > 0 else 0
    pass_rate = round(passed/total_processed*100, 1) if total_processed else 0

    high_score_count = _get_recent_high_score_count(hours=48)
    summary_articles = _safe_dashboard_summary_articles(
        _get_dashboard_summary_articles(limit=20, hours=48)
    )
    briefing_hours = briefing_service.default_hours(cfg)
    briefing_rows = briefing_service.get_briefing_articles(
        limit=12,
        hours=briefing_hours,
        overfetch=True,
    )
    briefing_articles = briefing_service.articles_from_rows(briefing_rows)
    for article in briefing_articles:
        article["link"] = safe_http_url(article.get("link"))
    briefing = attach_quant_market_context(
        briefing_service.local_briefing_from_articles(
            briefing_articles,
            hours=briefing_hours,
            limit=12,
            cfg=cfg,
        )
    )
    briefing_html = render_themes_html(briefing, briefing_hours)
    llm_cost_stats = DB.get_llm_cost_stats(hours=24, cfg=cfg, all_strategies=True)
    quiet_enabled, quiet_raise = _is_quiet_mode(cfg)

    si = _staleness_info(cfg)
    refresh_running = is_refresh_job_running()
    dashboard_ops = build_dashboard_ops(
        cfg, health_rows, si, refresh_running=refresh_running, db_path=database.DB_PATH,
    )

    with open(DASHBOARD_TEMPLATE, "r", encoding="utf-8") as f:
        dash_tmpl = f.read()
    rendered = render_template_string(
        dash_tmpl,
        dashboard_ops=dashboard_ops,
        now=beijing_now().strftime("%Y-%m-%d %H:%M:%S"),
        total_req=total_req,
        savings_rate=savings_rate,
        pass_rate=pass_rate,
        passed=passed,
        total_processed=total_processed,
        api_calls=api_calls,
        dist_rows=dist_rows,
        quality_metrics=quality_metrics,
        health_rows=health_rows,
        feed_metric_details=feed_metric_details,
        log_rows=log_rows,
        high_score_count=high_score_count,
        summary_articles=summary_articles,
        briefing=briefing,
        briefing_html=briefing_html,
        llm_cost_stats=llm_cost_stats,
        quiet_enabled=quiet_enabled,
        quiet_raise=quiet_raise,
        strategy_version=cfg.get("scoring_strategy_version", ""),
        cfg=cfg,
        last_full_refresh=si.get("last_full_refresh_at"),
        refresh_stale=si.get("stale", False),
        staleness_threshold_seconds=si.get("staleness_threshold_seconds", 0),
        refresh_running=refresh_running,
        datetime=datetime,
        beijing_fromtimestamp=beijing_fromtimestamp,
        feed_data_health=feed_data_health,
        format_article_display_title=format_article_display_title,
        safe_http_url=safe_http_url,
        dashboard_auth_kind=auth.kind,
        news_home_origin=news_home_origin(),
        reading_url=reading_url(),
        reading_quality_url=((reading_url() or "").rstrip("/") + "/quality") if reading_url() else None,
        dashboard_csrf_token=auth.csrf_token,
        release_version=release_version(),
    )
    return apply_browser_security_headers(Response(rendered, mimetype="text/html"))


@dash_bp.route("/ops-summary")
def ops_summary_widget():
    """Glance 运维面板摘要小组件。"""
    def load_summary_state():
        cfg = _cfg()
        return (
            _staleness_info(cfg),
            is_refresh_job_running(),
            DB.get_stats(),
        )

    si, refresh_running, stats_row = _ops_cached_value(
        "ops-summary",
        _OPS_SUMMARY_CACHE_TTL_SEC,
        load_summary_state,
    )
    stale = bool(si.get("stale", False))
    degraded = bool(si.get("degraded", False))
    last_refresh = si.get("last_full_refresh_at") or 0
    now_ts = int(time.time())
    last_refresh_ts = 0
    if last_refresh:
        try:
            last_refresh_ts = int(last_refresh)
        except (TypeError, ValueError):
            try:
                last_refresh_ts = int(datetime.fromisoformat(str(last_refresh)).timestamp())
            except (TypeError, ValueError):
                last_refresh_ts = 0
    age_seconds = max(0, now_ts - last_refresh_ts) if last_refresh_ts else None

    def fmt_age(seconds):
        if seconds is None:
            return "无记录"
        if seconds < 60:
            return f"{seconds}秒前"
        if seconds < 3600:
            return f"{seconds // 60}分钟前"
        if seconds < 86400:
            return f"{seconds // 3600}小时前"
        return f"{seconds // 86400}天前"

    api_calls = stats_row[1] if stats_row else 0
    cache_hits = stats_row[2] if stats_row else 0
    sim_hits = stats_row[3] if stats_row else 0
    blacklist_hits = stats_row[4] if stats_row else 0
    fast_pass_hits = stats_row[5] if stats_row else 0
    filtered = stats_row[6] if stats_row else 0
    passed = stats_row[7] if stats_row else 0
    total_processed = filtered + passed
    pass_rate = round(passed / total_processed * 100, 1) if total_processed else 0
    savings_rate = round(
        (cache_hits + sim_hits + blacklist_hits + fast_pass_hits) / total_processed * 100,
        1,
    ) if total_processed else 0

    if refresh_running:
        status_text, status_color, status_bg = (
            "刷新中", "#2563eb", "rgba(37,99,235,.12)"
        )
    elif stale:
        status_text, status_color, status_bg = (
            "数据过期", "#dc2626", "rgba(220,38,38,.12)"
        )
    elif degraded:
        status_text, status_color, status_bg = (
            "部分源异常", "#d97706", "rgba(217,119,6,.12)"
        )
    else:
        status_text, status_color, status_bg = (
            "运行正常", "#16a34a", "rgba(22,163,74,.12)"
        )

    cards = [
        ("运行状态", status_text, "刷新任务正在执行" if refresh_running else "Feed 数据新鲜度", status_color),
        ("最近刷新", fmt_age(age_seconds), beijing_fromtimestamp(last_refresh_ts).strftime("%m-%d %H:%M") if last_refresh_ts else "等待首次全量刷新", "#475569"),
        ("通过率", f"{pass_rate}%", f"{passed}/{total_processed} 篇", "#7c3aed"),
        ("API 节省率", f"{savings_rate}%", f"LLM 调用 {api_calls} 次", "#ea580c"),
    ]

    cards_html = "".join(
        f'<div class="ops-summary-card" style="background:linear-gradient(135deg,hsla(var(--bgh),var(--bgs),calc(var(--bgl) - 2%),.98),hsla(var(--bgh),var(--bgs),calc(var(--bgl) - 6%),.88));'
        f'border:1px solid hsla(var(--bgh),var(--bgs),calc(var(--bgl) - 15%),.45);border-radius:16px;padding:13px;box-shadow:0 10px 24px rgba(15,23,42,.06);">'
        f'<div class="ops-summary-label" style="font-size:11px;color:var(--color-text-subdue,inherit);font-weight:700;letter-spacing:.06em;text-transform:uppercase;">{html_escape(label)}</div>'
        f'<div class="ops-summary-value" style="margin-top:7px;color:{color};font-size:20px;font-weight:850;letter-spacing:-.03em;">{html_escape(value)}</div>'
        f'<div class="ops-summary-note" style="margin-top:4px;color:var(--color-text-subdue,inherit);font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{html_escape(sub)}</div>'
        f'</div>'
        for label, value, sub, color in cards
    )

    html = (
        '<div class="ops-summary" style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;padding:4px 2px 8px;">'
        '<div class="ops-summary-head" style="display:flex;align-items:center;justify-content:space-between;margin-bottom:12px;">'
        '<div><div class="ops-summary-title" style="font-size:18px;font-weight:850;letter-spacing:-.03em;color:var(--color-text-base,inherit);">运维巡检摘要</div>'
        '<div class="ops-summary-subtitle" style="font-size:12px;color:var(--color-text-subdue,inherit);margin-top:2px;">AI-Filter / Feed / LLM 关键指标</div></div>'
        f'<div class="ops-summary-status" style="font-size:11px;font-weight:800;color:{status_color};background:{status_bg};padding:5px 10px;border-radius:999px;">{html_escape(status_text)}</div>'
        '</div>'
        f'<div class="ops-summary-grid" style="display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;">{cards_html}</div>'
        '</div>'
    )
    rsp = Response(html, mimetype="text/html")
    rsp.headers["Widget-Title"] = "Ops Summary"
    rsp.headers["Widget-Content-Type"] = "html"
    rsp.headers["Cache-Control"] = (
        f"public, max-age={int(_OPS_SUMMARY_CACHE_TTL_SEC)}"
    )
    return rsp


def _feed_health_badge(last_error, age, data_health, total, success):
    """Transport/data health stays separate from score acceptance."""
    if str(last_error or "").startswith("部分条目处理失败"):
        state, color, bg = "条目退化", "#ea580c", "rgba(234,88,12,.11)"
    elif str(last_error or "").startswith("条目处理全部失败"):
        state, color, bg = "处理失败", "#dc2626", "rgba(220,38,38,.1)"
    elif last_error:
        state, color, bg = "拉取失败", "#dc2626", "rgba(220,38,38,.1)"
    elif age is None:
        state, color, bg = "无数据", "#dc2626", "rgba(220,38,38,.1)"
    elif age > 6 * 3600:
        state, color, bg = "过久未更", "#ea580c", "rgba(234,88,12,.11)"
    elif data_health["data_degraded"]:
        state, color, bg = "连续空源", "#dc2626", "rgba(220,38,38,.1)"
    elif data_health["consecutive_empty_checks"] > 0:
        state, color, bg = "暂时为空", "#ea580c", "rgba(234,88,12,.11)"
    elif total > 0 or success:
        state, color, bg = "正常", "#16a34a", "rgba(22,163,74,.11)"
    else:
        state, color, bg = "无数据", "#dc2626", "rgba(220,38,38,.1)"
    return state, color, bg


def _dashboard_back_link_html() -> str:
    """Return a back link only when a browser is reading the HTML page.

    The same fragments are also served as Glance widgets, where a relative
    ``/dashboard`` link would point at the widget host instead of the backend.
    """
    if not request_prefers_html():
        return ""
    return (
        '<div style="max-width:960px;margin:0 auto 10px;padding:0 2px;font-size:12px;'
        'font-family:system-ui,-apple-system,sans-serif;">'
        '<a href="/dashboard" rel="noreferrer" style="color:#4dabf7;'
        'text-decoration:none;">← 返回后台</a></div>'
    )


@dash_bp.route("/ops-feeds")
def ops_feeds_widget():
    """Glance 运维面板 Feed 源明细小组件。"""
    cfg = _cfg()
    pass_threshold = "按源配置"
    now_ts = int(time.time())
    cache_signature = hashlib.sha256(
        json.dumps(
            {
                "feeds": cfg.get("feeds", []),
                "threshold": cfg.get("threshold", {}),
                "feed_health": cfg.get("feed_health", {}),
            },
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    rows, metric_details = _ops_cached_value(
        ("ops-feeds", cache_signature),
        _OPS_FEEDS_CACHE_TTL_SEC,
        _get_feed_health_snapshot,
    )

    def fmt_age(ts):
        if not ts:
            return "无数据"
        seconds = max(0, now_ts - int(ts))
        if seconds < 60:
            return "刚刚"
        if seconds < 3600:
            return f"{seconds // 60}分钟前"
        if seconds < 86400:
            return f"{seconds // 3600}小时前"
        return f"{seconds // 86400}天前"

    feed_cards = []
    for r in rows:
        _url, name, last_check, _response_ms, success, _fail, total, passed, avg_score, _last_error = r[:10]
        data_health = feed_data_health(r, cfg)
        metric = metric_details[_url]
        age = now_ts - int(last_check) if last_check else None
        state, color, bg = _feed_health_badge(
            _last_error, age, data_health, total, success
        )
        avg_text = f"{avg_score:.1f}" if avg_score is not None else "-"
        if data_health["consecutive_empty_checks"]:
            detail_text = (
                f"空源连击 {data_health['consecutive_empty_checks']} · "
                f"上次非空 {fmt_age(data_health['last_nonempty_at'])}"
            )
        else:
            detail_text = f"正式评分均值 {avg_text} · 成功检查 {success}"
        display_name = str(name or "").strip()
        if (
            not display_name
            or display_name == str(_url or "").strip()
            or display_name.lower().startswith(("http://", "https://"))
        ):
            display_name = "未命名源"
        reason_line = (
            f' · <span style="color:#c98a00;">零输出原因：'
            f'{html_escape(metric["zero_output_reason"])}</span>'
            if metric.get("zero_output_reason") else ""
        )
        feed_cards.append(
            f'<div class="ops-feed-row" style="display:grid;grid-template-columns:minmax(150px,1.3fr) 82px 52px 100px 88px;gap:10px;align-items:center;'
            f'padding:10px 12px;border-radius:13px;margin-bottom:8px;background:hsla(var(--bgh),var(--bgs),calc(var(--bgl) - 2%),.82);'
            f'border:1px solid hsla(var(--bgh),var(--bgs),calc(var(--bgl) - 13%),.42);">'
            f'<div style="min-width:0;"><div style="font-size:13px;font-weight:750;color:var(--color-text-base,inherit);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{html_escape(display_name)}</div>'
            f'<div style="margin-top:3px;font-size:11px;color:var(--color-text-subdue,inherit);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{detail_text}</div></div>'
            f'<div style="font-size:12px;font-weight:800;color:{color};background:{bg};border-radius:999px;padding:4px 8px;text-align:center;">{state}</div>'
            f'<div style="font-size:12px;color:var(--color-text-base,inherit);font-weight:700;text-align:right;">{total}</div>'
            f'<div style="font-size:12px;color:var(--color-text-base,inherit);font-weight:700;text-align:right;">{metric["rate_text"]}</div>'
            f'<div style="font-size:12px;color:var(--color-text-subdue,inherit);text-align:right;">{fmt_age(last_check)}</div>'
            f'<div style="grid-column:1/-1;font-size:11px;line-height:1.7;color:var(--color-text-subdue,inherit);">'
            f'达标阈值 {metric["threshold"]:g} 分 · {html_escape(metric["breakdown_text"])}{reason_line}'
            f'</div>'
            f'</div>'
        )

    empty = '<div style="padding:24px;text-align:center;color:var(--color-text-subdue,inherit);border:1px dashed rgba(148,163,184,.45);border-radius:16px;">暂无 Feed 统计数据</div>'
    html = OPS_FEED_LAYOUT_STYLE + _dashboard_back_link_html() + (
        '<div class="ops-feeds" style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;padding:4px 2px 8px;">'
        '<div style="display:flex;align-items:flex-end;justify-content:space-between;margin-bottom:12px;gap:12px;">'
        '<div><div style="font-size:18px;font-weight:850;letter-spacing:-.03em;color:var(--color-text-base,inherit);">Feed 源健康明细</div>'
        f'<div style="font-size:12px;color:var(--color-text-subdue,inherit);margin-top:2px;">近24h新闻时间 · 主来源统计 · 阈值{pass_threshold}</div></div>'
        '<div style="font-size:11px;color:var(--color-text-subdue,inherit);">样本 / 新增有效信号率 / 最近检查</div>'
        '</div>'
        '<div style="font-size:11px;line-height:1.7;margin-bottom:10px;color:var(--color-text-subdue,inherit);">'
        '新增有效信号率＝正式达标 / 全部样本，不是抓取成功率。重复稿不计为新增；'
        '中性处理区分格式/字段校验与来源依据校验，不等于新闻没有价值。多源同链接仅计主来源。'
        '模型链路失败与条目处理异常单独计数，不算正式达标；仅其他评分契约的样本不计入，'
        '无法归因时明确写“原因未完整记录”。'
        '</div>'
        f'{"".join(feed_cards) if feed_cards else empty}'
        '</div>'
    )
    rsp = Response(html, mimetype="text/html")
    rsp.headers["Widget-Title"] = "Feed Health"
    rsp.headers["Widget-Content-Type"] = "html"
    rsp.headers["Cache-Control"] = (
        f"public, max-age={int(_OPS_FEEDS_CACHE_TTL_SEC)}"
    )
    return rsp


@dash_bp.route("/briefing-card")
@rate_limit(max_requests=30, window_seconds=60)
def briefing_card_widget():
    """Glance 总控台专用 Briefing 卡片：默认本地聚合快速返回；llm=true 时显式调用 LLM 主题聚合。"""
    use_llm = _bool_arg("llm")
    if use_llm and not check_api_key():
        return _auth_error()
    hours = _bounded_int_arg("hours", briefing_service.default_hours(), 1, 168)
    limit = _bounded_int_arg("limit", 12, 1, 50)
    min_score = _bounded_float_arg("min_score", None, 0.0, 10.0)
    feed_url = request.args.get("feed_url", request.args.get("url", "")).strip()[:2048]
    # The Glance homepage uses one fixed, public profile.  In production Web
    # role it is a constant-time read of the worker-published last-good card.
    if (
        set(request.args) == {"min_score", "limit"}
        and request.args.getlist("min_score") == ["7"]
        and request.args.getlist("limit") == ["12"]
        and not use_llm
        and min_score == 7.0
        and limit == 12
        and not feed_url
    ):
        snapshot_response = _dashboard_snapshot_response(
            "briefing",
            title="Briefing",
            cache_seconds=30,
        )
        if snapshot_response is not None:
            return snapshot_response
    html, refresh_state = briefing_service.render_briefing_card(
        hours=hours, min_score=min_score, limit=limit, feed_url=feed_url, use_llm=use_llm,
    )
    rsp = Response(html, mimetype="text/html")
    rsp.headers["Widget-Title"] = "Briefing"
    rsp.headers["Widget-Content-Type"] = "html"
    if use_llm:
        rsp.headers["X-Briefing-Refresh"] = refresh_state
    return rsp


def _default_quality_snapshot_request() -> bool:
    """Serve the standard full and compact pages from the same worker HTML."""
    args = request.args
    return (
        set(args).issubset({"days", "view"})
        and args.getlist("days") in ([], ["90"])
        and args.getlist("view") in ([], ["compact"])
    )


@dash_bp.route("/score-backtest")
@rate_limit(max_requests=10, window_seconds=60)
def score_backtest_widget():
    days = _bounded_int_arg("days", 90, 1, 365)
    min_score = _bounded_float_arg("min_score", None, 0.0, 10.0)
    if _default_quality_snapshot_request():
        snapshot_response = _dashboard_snapshot_response(
            "model_quality",
            title="Score Backtest",
            cache_seconds=60,
            # The full page carries the inline 完整市场指标 entry; only the
            # lightweight card links out to /quality.
            drop_card_entry_link=(
                request.args.get("view", "").strip().lower() != "compact"
            ),
        )
        if snapshot_response is not None:
            return snapshot_response
    try:
        result, mapping_validation = model_quality_card.load_research(days, min_score)
    except model_quality_card.BacktestBusy:
        response = Response(
            json.dumps({"error": "backtest_busy", "retry_after": 30}),
            status=503,
            mimetype="application/json",
        )
        response.headers["Retry-After"] = "30"
        return response
    if request.args.get("format", "html").lower() == "json":
        # Return a detached public copy; never mutate the cached research
        # result or alter its keys, samples, denominators or flags.
        payload = mask_public_quality_metrics(dict(result))
        payload["mapping_validation"] = mask_public_quality_metrics(mapping_validation)
        return payload
    compact_view = (
        request.args.get("view", "").strip().lower() == "compact"
        or _bool_arg("compact")
    )
    html = model_quality_card.render_research(result, mapping_validation, compact=compact_view)
    rsp = Response(html, mimetype="text/html")
    # Widget-Title 必须为 ASCII：gunicorn/Werkzeug 以 latin-1 编码响应头，中文会导致 400/502。
    # 面板可见标题由 glance.yml 与 render_backtest_html 内的中文徽标提供。
    rsp.headers["Widget-Title"] = "Score Backtest"
    rsp.headers["Widget-Content-Type"] = "html"
    rsp.headers["Cache-Control"] = "public, max-age=60"
    return rsp


def _render_briefing_content(result, format_type, hours, min_score, limit):
    """Render a briefing and add the browser return link outside the route."""
    content, mimetype = render_digest(result, format_type, hours, min_score=min_score, limit=limit)
    if format_type == "html":
        content = _dashboard_back_link_html() + content
    return content, mimetype


def _briefing_refresh_response(refresh_state):
    if refresh_state == "invalid-feed":
        status = 400
    elif refresh_state == "full":
        status = 503
    else:
        status = 202
    payload = {
        "status": (
            "invalid_feed"
            if status == 400
            else "queue_full"
            if status == 503
            else "queued"
        ),
        "message": (
            "feed_url 未在当前配置中"
            if status == 400
            else "后台持久队列已满，请稍后重试"
            if status == 503
            else "LLM Briefing 正在后台生成；缓存命中后才能推送"
        ),
        "refresh_state": refresh_state,
    }
    response = Response(
        json.dumps(payload, ensure_ascii=False),
        status=status,
        mimetype="application/json",
    )
    response.headers["X-Briefing-Refresh"] = refresh_state
    response.headers["Retry-After"] = "30" if status == 503 else "10"
    return response



@dash_bp.route("/briefing", methods=["GET", "POST"])
def briefing():
    """跨文章主题聚合情报简报
    """
    use_llm = _bool_arg("llm")
    push_requested = _bool_arg("push")
    if (use_llm or push_requested) and not check_api_key():
        return _auth_error()
    if push_requested and request.method != "POST":
        response = Response(
            json.dumps({"error": "push requires POST"}),
            status=405,
            mimetype="application/json",
        )
        response.headers["Allow"] = "POST"
        return response

    hours = _bounded_int_arg("hours", briefing_service.default_hours(), 1, 168)
    min_score = _bounded_float_arg("min_score", None, 0.0, 10.0)
    limit = _bounded_int_arg("limit", 20, 1, 50)
    format_type = request.args.get('format', 'json', type=str).lower()
    if format_type == 'rss' and not briefing_public_base():
        return feed_unavailable_response()

    try:
        rows = briefing_service.get_briefing_articles(min_score=min_score, limit=limit, hours=hours, overfetch=True)
    except Exception as exc:
        if format_type != "rss":
            raise
        logger.warning("Briefing RSS read failed: %s", type(exc).__name__)
        return feed_unavailable_response()

    if not rows:
        empty_result = {
            "status": "ok",
            "message": f"近{hours}小时内无符合当前源阈值的高分文章",
            "themes": [],
            "overall_assessment": "暂无情报",
            "generated_at": beijing_now().isoformat()
        }
        empty_result = attach_quant_market_context(empty_result)
        content, mimetype = _render_briefing_content(empty_result, format_type, hours, min_score, limit)
        return Response(content, mimetype=mimetype)

    aggregation, refresh_state = briefing_service.select_briefing_result(
        rows,
        None,
        hours=hours,
        min_score=min_score,
        limit=limit,
        feed_url="",
        use_llm=use_llm,
    )
    aggregation["period_hours"] = hours
    aggregation["min_score"] = min_score
    assembly_enabled = normalize_briefing_policy(_cfg())["enabled"]
    if assembly_enabled:
        needed = ("article_count", "candidate_count", "articles")
        if any(field not in aggregation for field in needed):
            articles_info = briefing_service.articles_from_rows(rows)
            enriched_articles = dedupe_articles([
                enrich_article_analysis(article, trusted_only=True)
                for article in articles_info
            ])
            aggregation.setdefault("article_count", min(limit, len(articles_info)))
            aggregation.setdefault("candidate_count", len(enriched_articles))
            # A cache hit owns its own article-ID snapshot.  Never rebind ``a1``
            # etc. to a newer rolling query while the stable TTL entry is visible.
            aggregation.setdefault("articles", enriched_articles[:limit])
    else:
        # Pre-PR-2 response contract used the current query snapshot.
        articles_info = briefing_service.articles_from_rows(rows)
        enriched_articles = dedupe_articles([
            enrich_article_analysis(article, trusted_only=True)
            for article in articles_info
        ])
        aggregation["article_count"] = len(articles_info)
        aggregation["articles"] = enriched_articles
    aggregation.setdefault("generated_at", beijing_now().isoformat())
    aggregation["status"] = "ok"
    aggregation = attach_quant_market_context(aggregation)

    if push_requested and use_llm and refresh_state != "hit":
        return _briefing_refresh_response(refresh_state)

    content, mimetype = _render_briefing_content(aggregation, format_type, hours, min_score, limit)

    if push_requested:
        if not _push_digest_to_telegram(aggregation, _cfg()):
            return Response(
                json.dumps({"error": "telegram_push_failed"}),
                status=502,
                mimetype="application/json",
            )

    resp = Response(content, mimetype=mimetype)
    if format_type == "html":
        resp.headers["Widget-Content-Type"] = "html"
    if use_llm:
        resp.headers["X-Briefing-Refresh"] = refresh_state
    return resp


@dash_bp.route("/glance")
def glance_widget():
    """A股情报卡片，专为 glance extension widget 设计"""
    # Overfetch then fold punctuation/exact-normalized duplicates so a limit
    # of 15 unique headlines is not eaten by comma/space twins.
    rows = briefing_service.get_briefing_articles(limit=60, hours=48)
    summary_articles = fold_briefing_rows(
        [tuple(row[:8]) for row in rows], limit=15,
    )

    if not summary_articles:
        rsp = Response(
            '<div style="color:var(--color-text-subdue,inherit);text-align:center;padding:28px 16px;'
            'font-family:-apple-system,BlinkMacSystemFont,sans-serif;line-height:1.6;">'
            '<div style="font-size:28px;margin-bottom:8px;opacity:0.5">\u231b</div>'
            '<div style="font-size:14px;color:var(--color-text-base,inherit);font-weight:500;">'
            '\u6682\u65e0\u9ad8\u5206\u60c5\u62a5</div>'
            '<div style="font-size:12px;margin-top:6px;">\u7b49\u5f85\u5b9a\u65f6 /refresh \u6216\u624b\u52a8\u9884\u70ed\u7f13\u5b58\u540e\u5237\u65b0\u672c\u9875</div></div>',
            mimetype="text/html",
        )
        rsp.headers["Widget-Title"] = "AI Intelligence"
        rsp.headers["Widget-Content-Type"] = "html"
        return rsp

    n = len(summary_articles)
    cards = []
    summary_clamp = (
        "display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;"
        "overflow:hidden;word-break:break-word;"
    )
    for r in summary_articles:
        link, title, raw_title, score, tag, logic, summary, created_at = r
        score_color = "#f87171" if score >= 8 else "#fbbf24" if score >= 7 else "#34d399"
        tag_display = tag or "未分类"
        ts = beijing_fromtimestamp(created_at).strftime("%m-%d %H:%M") if created_at else "N/A"
        clean_title = format_article_display_title(title, raw_title)
        safe_href = html_escape(safe_http_url(link), quote=True)
        summary_html = escape_xml(summary or "暂\u65e0\u603b\u7ed3")

        cards.append(
            f'<div style="background:linear-gradient(180deg,hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 7%),0.70),hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 2%),0.45));'
            f'border-radius:16px;padding:14px 14px;margin-bottom:11px;'
            f'border:1px solid hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 22%),0.14);'
            f'border-left:3px solid {score_color};font-family:-apple-system,BlinkMacSystemFont,sans-serif;'
            f'box-shadow:0 12px 30px rgba(0,0,0,0.14);backdrop-filter:blur(10px);">'
            f'<div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;margin-bottom:8px;">'
            f'<a href="{safe_href}" target="_blank" rel="noopener noreferrer" '
            f'style="color:var(--color-text-base,inherit);text-decoration:none;font-size:14px;'
            f'font-weight:720;flex:1;line-height:1.45;min-width:0;">'
            f'{escape_xml(clean_title)}</a>'
            f'<span style="background:rgba(248,113,113,0.13);color:{score_color};padding:3px 8px;'
            f'border:1px solid rgba(248,113,113,0.24);border-radius:999px;'
            f'font-size:11px;font-weight:800;white-space:nowrap;flex-shrink:0;">{score}</span></div>'
            f'<div style="margin-bottom:8px;display:flex;flex-wrap:wrap;align-items:center;gap:6px;">'
            f'<span style="background:hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 10%),0.38);'
            f'color:var(--color-text-subdue,inherit);padding:2px 8px;border-radius:999px;font-size:11px;">'
            f'{escape_xml(tag_display)}</span>'
            f'<span style="color:var(--color-text-subdue,inherit);font-size:11px;">{ts}</span></div>'
            f'<div style="color:var(--color-text-base,inherit);font-size:12px;line-height:1.6;'
            f'background:hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 4%),0.30);'
            f'border:1px solid hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 18%),0.10);'
            f'border-radius:10px;padding:10px 11px;{summary_clamp}">'
            f"{summary_html}</div></div>"
        )

    html = (
        '<div style="padding:4px 2px 8px;font-family:-apple-system,BlinkMacSystemFont,sans-serif;">'
        f'<div style="font-size:11px;color:var(--color-text-subdue,inherit);margin:0 2px 11px;'
        f'letter-spacing:0.03em;text-transform:uppercase;">共 {n} 条 · 48h 内过阈情报</div>'
        f"{''.join(cards)}"
        '</div>'
    )
    rsp = Response(html, mimetype="text/html")
    rsp.headers["Widget-Title"] = "AI Intelligence"
    rsp.headers["Widget-Content-Type"] = "html"
    return rsp
