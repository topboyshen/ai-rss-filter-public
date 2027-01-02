import logging
import math
import re
import sqlite3
import time
import calendar
import threading
import uuid
from copy import copy, deepcopy
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Dict, Any, Tuple, Optional
from urllib.parse import urlsplit
from urllib.error import HTTPError, URLError
from zoneinfo import ZoneInfo

import feedparser

from db.database import DB
from db.event_core import EventCoreConflictError
from utils.helpers import (
    get_cached, strategy_cache_key, find_similar_article,
    extract_score_from_title, extract_tag_from_title,
    rfc822_date, escape_cdata, escape_html, escape_xml, safe_http_url,
    fetch_feed, bump_stat, clean_html,
    clean_title_for_compare, max_entries_for_feed_url,
    normalize_direction, direction_emoji, plain_text_from_markup,
)
from core.article_identity import (
    MAX_ARTICLE_LINK_CHARS, MAX_READER_URL_CHARS,
    bound_identity_url, canonical_article_url,
)
from core.relevance import is_explicitly_irrelevant
from core.scorer import (
    ScoreFlightRetryable,
    Scorer,
    bounded_coordination_deadline,
    capture_llm_calls,
    coordination_deadline_scope,
    is_usable_score_result,
    review_budget_scope,
)
from db.llm_budget import OptionalBudgetHeld
from services.score_evidence_capture import (
    capture_article_score,
    persist_scoring_evidence,
)
from services.news_processing_trace import (
    get_news_processing_call_metadata,
    mark_news_processing_reuse,
    trace_news_processing,
)
from scoring_explanation import EXPLANATION_FIELDS, build_score_explanation
from services.score_fidelity import (
    fidelity_summary_for_persist,
    format_score_fidelity_plain,
    score_fidelity_view,
)
from scoring_provenance import (
    ALLOWED_SEMANTIC_RESOLUTIONS,
    FORMAL_SIGNAL_SCORE_PATHS,
    MARKET_FLASH_VALUES,
    NON_SUBSTANTIVE_SCORE_PATHS,
    RECOGNIZED_SCORE_PATHS,
    RESOLUTION_SCORE_PATHS,
    SAFE_NEUTRAL_CONTRACT_VALUES,
    SEMANTIC_RESOLUTION_INSUFFICIENT_INPUT,
    SEMANTIC_RESOLUTION_MARKET_FLASH,
    is_fixed_safe_neutral_fields,
    is_insufficient_input_fields,
    is_real_model_identity,
    matches_scoring_model,
    normalize_score_path,
)
from core.metrics import get_metrics
from core.prompts import prompt_name_for_body, resolve_prompt
from core.asset_mapping import get_mapping_version, map_article_to_assets
from core.notifier import prepare_telegram_notice, send_telegram_notification
from core.user_feedback import resolve_scoring_contract
from services import natural_scoring, overflow_reconciliation

logger = logging.getLogger(__name__)
# Time windows in config (time_weight / quiet_mode) are Beijing wall-clock.
_SCHEDULE_TZ = ZoneInfo("Asia/Shanghai")

# A semantic rejection followed by a backend that gave no verdict (timeout,
# API error, rate-limit wait) is not a final safe-neutral.  The same link may be
# re-scored at most this many extra times per strategy version and process;
# after that the safe-neutral is persisted as final. Uncommitted results keep
# their slot instead of receiving a fresh model budget after a failed write.
# Ordinary ingestion retains its process-local budget. Natural deferrals also
# have a durable budget shared by later arrivals, so restarts cannot reset it.
TRANSPORT_RETRY_MAX = 2
_TRANSPORT_RETRY_TRACKED_MAX = 4096
_transport_retry_lock = threading.Lock()
@dataclass
class _TransportRetry:
    attempts: int = 0
    only_local_failures: bool = True
    terminal_write_pending: bool = False


_transport_retry_counts: "OrderedDict[tuple[str, str], _TransportRetry]" = OrderedDict()
_transport_pending_writes: dict = {}
# process_entry reason for such a deferral: nothing was persisted.  Refresh
# sweeps save it for a later natural refresh; webhook spools retain their entry.
SCORE_DEFERRED_REASON = "score_deferred"
SCORE_TERMINAL_UNSCORED_REASON = "score_terminal_unscored"
SCORE_MISSING_VERDICT_REASON = natural_scoring.MISSING_VERDICT_REASON
_TITLE_BINDING_MISSING_REASONS = frozenset({
    "ambiguous_title", "missing_title", "future_title_only",
    "invalid_title_snapshot", "missing_event",
})


class ScoringTransportRetryable(Exception):
    """Nothing was persisted; the caller should retry this entry later."""

    def __init__(self, link: str, attempt: int, message: Optional[str] = None):
        default_message = (
            "score deferred: transport retry capacity is full; waiting for a commit slot"
            if attempt == 0 else
            f"score deferred: backup backend gave no verdict (retry {attempt}/{TRANSPORT_RETRY_MAX})"
        )
        super().__init__(message or default_message)
        self.link = link
        self.attempt = attempt


class _StageOutcome(tuple):
    """The historical 4-tuple, plus whether the stage lacked a backup verdict."""

    transport_unverdicted = False
    retryable_no_verdict = False
    budget_retry_at = None
    original_model_score = None
_INTERNAL_WEB_HOSTS = {"ai-filter-web", "127.0.0.1", "localhost", "172.17.0.1"}


def _is_internal_jin10_feed(target_url: str) -> bool:
    try:
        parsed = urlsplit(str(target_url or ""))
    except (TypeError, ValueError):
        return False
    return (
        parsed.scheme.lower() in {"http", "https"}
        and (parsed.hostname or "").lower() in _INTERNAL_WEB_HOSTS
        and parsed.path.rstrip("/") == "/jin10/rss"
    )


def _format_fetch_error(exc) -> str:
    """Safe fetch diagnostic: distinguish request/phase/retry from XML parsing."""
    diag = getattr(exc, "ai_filter_fetch_diag", None)
    if isinstance(diag, dict):
        parts = [str(diag.get("kind") or type(exc).__name__)]
        if diag.get("phase"):
            parts.append(f"phase={diag['phase']}")
        if diag.get("attempt"):
            parts.append(f"attempt={diag['attempt']}/{diag.get('max_attempts', diag['attempt'])}")
        if diag.get("http_status") is not None:
            parts.append(f"http_status={diag['http_status']}")
        if diag.get("timeout_seconds") is not None:
            try:
                parts.append(f"timeout={float(diag['timeout_seconds']):g}s")
            except (TypeError, ValueError):
                pass
        if diag.get("elapsed_ms") is not None:
            parts.append(f"elapsed={diag['elapsed_ms']}ms")
        detail = " ".join(parts)
    else:
        kind = "timeout" if isinstance(exc, TimeoutError) else type(exc).__name__
        text = str(exc).strip().replace("\n", " ")
        if text.startswith("CSRC fetch "):
            detail = text
        else:
            detail = f"{kind}: {text}" if text else kind
    return f"RSS获取失败: {detail[:100]}"


def _load_feed_bytes(target_url: str, cfg: dict, timeout: int, attempts: int) -> bytes:
    """Load a feed without calling back into the same Gunicorn worker pool."""
    from utils.scrapling_profiles import is_scrapling_url
    if is_scrapling_url(cfg, target_url):
        raise ValueError("scrapling source requires worker")
    from services.publisher_feeds import load_publisher_feed

    native = load_publisher_feed(target_url, cfg, timeout, attempts)
    if native is not None:
        return native
    if _is_internal_jin10_feed(target_url):
        # Import lazily: services.jin10_feed uses build_rss_xml from this module.
        from services.jin10_feed import build_jin10_rss

        configured_limit = max_entries_for_feed_url(target_url, cfg)
        limit = configured_limit or int(cfg.get("max_entries", 15) or 15)
        xml = build_jin10_rss(target_url, cfg, limit=max(1, min(50, limit)))
        return xml.encode("utf-8")
    return fetch_feed(target_url, timeout, max_attempts=attempts, cfg=cfg)


def _get_time_bonus(cfg: dict) -> Tuple[float, str]:
    """返回当前时间窗口的加分值和标签。"""
    tw = cfg.get("time_weight", {})
    if not tw.get("enabled", False):
        return 0.0, ""
    now = datetime.now(_SCHEDULE_TZ)
    hour = now.hour + now.minute / 60.0
    for rule in tw.get("rules", []):
        sh = rule.get("start_hour", 0)
        eh = rule.get("end_hour", 24)
        if sh <= hour < eh:
            return float(rule.get("bonus", 0)), rule.get("label", "")
    return 0.0, ""


def _is_quiet_mode(cfg: dict) -> Tuple[bool, float]:
    """检查当前是否在静默模式。返回 (is_quiet, threshold_raise)。"""
    qm = cfg.get("quiet_mode", {})
    if not qm.get("enabled", False):
        return False, 0.0
    now = datetime.now(_SCHEDULE_TZ)
    current = now.hour * 60 + now.minute
    default_raise = float(qm.get("notify_threshold_raise", 0))
    for slot in qm.get("schedule", []):
        sh, sm = map(int, slot["start"].split(":"))
        eh, em = map(int, slot["end"].split(":"))
        start_m = sh * 60 + sm
        end_m = eh * 60 + em
        threshold_raise = float(slot.get("notify_threshold_raise", default_raise))
        # 跨天处理（如 15:00 到 09:15）
        if end_m < start_m:
            if current >= start_m or current < end_m:
                return True, threshold_raise
        else:
            if start_m <= current < end_m:
                return True, threshold_raise
    return False, 0.0


def _get_feed_config(cfg: dict, feed_url: str) -> dict:
    return DB.get_feed_config(cfg, feed_url) if feed_url else {}


def _source_tier(cfg: dict, feed_url: str) -> str:
    return _get_feed_config(cfg, feed_url).get("tier", "")


def _contains_any(text: str, words: list) -> bool:
    return any(w and w in text for w in words)


def _watchlist_code_matches(title: str, configured_code) -> bool:
    """Match an exact six-digit holding code, not part of another identifier."""
    value = str(configured_code or "").strip()
    code = re.fullmatch(
        r"(?:(?:SH|SZ|BJ)[.:]?)?([0-9]{6})(?:\.(?:SH|SZ|BJ))?",
        value,
        flags=re.IGNORECASE,
    )
    if code is None:
        return False
    return re.search(
        r"(?<![A-Za-z\d])(?:(?:SH|SZ|BJ)[.:]?)?"
        + re.escape(code.group(1))
        + r"(?:\.(?:SH|SZ|BJ))?(?![A-Za-z\d])",
        title,
        flags=re.IGNORECASE,
    ) is not None


def _match_fast_pass(title: str, cfg: dict, feed_url: str = "") -> Optional[Tuple[float, str, str, str, bool]]:
    """FastPass 默认只产生关注提示；持仓命中永远不决定分数或方向。
    返回 (score, tag, logic, sentiment, skip_llm) 或 None。
    只有非持仓规则自身显式 skip_llm: true 才可绕过模型。
    支持按 feed 粒度关闭：feed 配置中 fast_pass: false 即可。
    """
    fp = cfg.get("fast_pass", {})
    if not fp.get("enabled", False):
        return None
    
    # 按 feed 粒度覆写：可针对特定源关闭 FastPass
    if feed_url:
        fdef = _get_feed_config(cfg, feed_url)
        if fdef.get("fast_pass") is False:
            return None

    for tier in fp.get("tiers", []):
        if _contains_any(title, tier.get("exclude_keywords", [])):
            continue
        require_any = tier.get("require_any", [])
        if require_any and not _contains_any(title, require_any):
            continue
        is_watchlist = str(tier.get("name") or "").strip().casefold() == "watchlist"
        for kw in tier.get("keywords", []):
            matched = _watchlist_code_matches(title, kw) if is_watchlist else bool(kw and kw in title)
            if matched:
                return (
                    float(tier.get("score", fp.get("score", 8.5))),
                    tier.get("tag", fp.get("tag", "FastPass")),
                    tier.get("logic", fp.get("logic", "早盘核心关键词命中")),
                    "⚖️" if is_watchlist else "📈",
                    False if is_watchlist else tier.get("skip_llm") is True,
                )
    
    keywords = fp.get("keywords", [])
    watchlist = fp.get("watchlist", [])
    for kw in keywords:
        if kw and kw in title:
            return (
                float(fp.get("score", 8.5)),
                fp.get("tag", "FastPass"),
                fp.get("logic", "早盘核心关键词命中"),
                "📈",
                fp.get("skip_llm") is True,
            )
    for code in watchlist:
        if _watchlist_code_matches(title, code):
            return (
                float(fp.get("watchlist_score", fp.get("score", 8.5))),
                fp.get("watchlist_tag", fp.get("tag", "FastPass")),
                f"持仓股{code}命中，仅作关注提示",
                "⚖️",
                False,
            )
    return None


def _should_rescore_similar(title: str, cfg: dict, feed_url: str = "") -> bool:
    tier = _source_tier(cfg, feed_url)
    if tier in {"official", "primary_news"}:
        return _contains_any(title, cfg.get("similarity_rescore_keywords", []))
    return False


def _match_local_reject(title: str, cfg: dict) -> Optional[Tuple[float, str, str, str]]:
    reject_cfg = cfg.get("local_reject_rules", {})
    if not reject_cfg.get("enabled", False):
        return None
    import re
    global_protect = reject_cfg.get("protect_keywords", [])
    for rule in reject_cfg.get("rules", []):
        pattern = rule.get("pattern", "")
        if not pattern:
            continue
        protect_keywords = list(global_protect) + list(rule.get("protect_keywords", []))
        if _contains_any(title, protect_keywords):
            continue
        try:
            if re.search(pattern, title):
                return (
                    float(rule.get("score", 2.0)),
                    rule.get("tag", "本地拒绝"),
                    rule.get("logic", "本地低价值规则命中"),
                    "⚖️",
                )
        except re.error:
            logger.warning("local_reject_rules 无效 pattern %r", pattern)
    return None


def _model_name(scorer: Optional[Scorer]) -> str:
    try:
        if scorer and getattr(scorer, "backends", None):
            return getattr(scorer, "last_backend_name", "") or scorer.backends[0].model or scorer.backends[0].name
    except (AttributeError, IndexError, TypeError):
        # 只容忍「后端对象形状不符合预期」；其余异常说明 scorer 本身有问题，
        # 不应被一个展示字段静默掩盖。
        logger.debug("Could not read model identity from scorer", exc_info=True)
    return ""


def _score_stage_with_identity(
    scorer: Scorer,
    stage: str,
    *args: Any,
    **kwargs: Any,
) -> Tuple[Tuple[float, str, str, str], str, str, str]:
    """Return score fields and provenance from the same scoring invocation."""
    bound_name = f"score_{stage}_with_identity"
    # Inspect the type so MagicMock and dynamic proxy attributes do not invent
    # a bound-result API they do not actually implement.
    if callable(getattr(type(scorer), bound_name, None)):
        outcome = getattr(scorer, bound_name)(*args, **kwargs)
        values = getattr(outcome, "values", None)
        model_name = str(getattr(outcome, "model_name", "") or "").strip()
        semantic_resolution = str(
            getattr(outcome, "semantic_resolution", "") or ""
        ).strip()
        neutral_reason = str(getattr(outcome, "neutral_reason", "") or "").strip()
        if not isinstance(values, tuple) or len(values) != 4 or not model_name:
            raise TypeError(f"{bound_name} returned an invalid bound score")
        if semantic_resolution not in ALLOWED_SEMANTIC_RESOLUTIONS:
            raise TypeError(f"{bound_name} returned an invalid semantic resolution")
        if semantic_resolution == SEMANTIC_RESOLUTION_INSUFFICIENT_INPUT:
            if not is_insufficient_input_fields(*values):
                raise TypeError(f"{bound_name} returned an invalid insufficient-input tuple")
        elif semantic_resolution == SEMANTIC_RESOLUTION_MARKET_FLASH:
            if values != MARKET_FLASH_VALUES:
                raise TypeError(f"{bound_name} returned an invalid market-flash tuple")
        elif semantic_resolution and values != SAFE_NEUTRAL_CONTRACT_VALUES:
            raise TypeError(f"{bound_name} returned an invalid safe-neutral tuple")
        if neutral_reason and not semantic_resolution:
            raise TypeError(f"{bound_name} returned a reason without a resolution")
        stage_outcome = _StageOutcome(
            (values, model_name, semantic_resolution, neutral_reason)
        )
        stage_outcome.transport_unverdicted = bool(
            getattr(outcome, "transport_unverdicted", False)
        ) and bool(semantic_resolution)
        stage_outcome.retryable_no_verdict = bool(
            getattr(outcome, "retryable_no_verdict", False)
        )
        stage_outcome.budget_retry_at = getattr(outcome, "budget_retry_at", None)
        original = getattr(outcome, "original_model_score", None)
        try:
            stage_outcome.original_model_score = (
                float(original)
                if original is not None
                and not isinstance(original, bool)
                and 0.0 <= float(original) <= 10.0
                else None
            )
        except (TypeError, ValueError, OverflowError):
            stage_outcome.original_model_score = None
        return stage_outcome

    public_method = getattr(scorer, f"score_{stage}")
    values = public_method(*args, **kwargs)
    if not isinstance(values, tuple) or len(values) != 4:
        raise TypeError(f"score_{stage} returned an invalid score tuple")
    return values, _model_name(scorer), "", ""


def _is_usable_quality_repair_result(
    *,
    score: Any,
    tag: str,
    logic: str,
    score_path: str,
    error_type: str,
    model_name: str,
    stage1_model: str = "",
    stage2_model: str = "",
    is_similarity_copy: bool = False,
) -> bool:
    """Fail closed before a replay can replace a quarantine marker."""
    if not is_usable_score_result(score, tag, logic) or str(error_type or "").strip():
        return False
    path = str(score_path or "").strip()
    selected_model = str(model_name or "").strip()
    if is_similarity_copy:
        return path == "similarity" and not selected_model
    return matches_scoring_model(path, selected_model, stage1_model, stage2_model)


def _set_scoring_meta(entry, **meta) -> None:
    explanation = meta.pop("score_explanation", {}) or {}
    try:
        entry.scoring_meta = {**meta, **{key: explanation.get(key) for key in EXPLANATION_FIELDS}}
    except (AttributeError, TypeError):
        # 不可变/无该属性的条目类型属于预期内形状，降级为 debug；
        # 其它异常是编程错误，必须继续向上暴露。
        logger.debug(
            "Entry of type %s does not accept scoring_meta", type(entry).__name__
        )


def _stable_event_id(value: Any) -> str:
    """Accept only opaque UUID identities from the persistent event core."""
    if not isinstance(value, (str, uuid.UUID)):
        return ""
    try:
        return str(uuid.UUID(str(value).strip()))
    except (AttributeError, TypeError, ValueError):
        return ""


def _event_identity_from_value(value: Any) -> Tuple[str, int]:
    if isinstance(value, dict):
        raw_id = value.get("event_id")
        raw_version = value.get("event_version") or value.get("version")
    elif isinstance(value, (tuple, list)):
        raw_id = value[0] if value else None
        raw_version = value[1] if len(value) > 1 else None
    else:
        raw_id = value
        raw_version = None
    event_id = _stable_event_id(raw_id)
    try:
        event_version = int(raw_version or 0)
    except (TypeError, ValueError):
        event_version = 0
    return event_id, event_version if event_version > 0 else 0


def _entry_event_identity(entry: Any, frozen_signal: Optional[dict] = None) -> Tuple[str, int]:
    """Read a stable identity from a frozen signal or an already-written entry."""
    if frozen_signal:
        event_id, event_version = _event_identity_from_value(frozen_signal)
        if event_id:
            return event_id, event_version
    meta = getattr(entry, "scoring_meta", {}) or {}
    if not isinstance(meta, dict):
        meta = {}
    raw_id = getattr(entry, "event_id", None)
    raw_version = getattr(entry, "event_version", None)
    if hasattr(entry, "get"):
        raw_id = raw_id or entry.get("event_id", None)
        raw_version = raw_version or entry.get("event_version", None)
    return _event_identity_from_value({
        "event_id": raw_id or meta.get("event_id"),
        "event_version": raw_version or meta.get("event_version"),
    })


def _assign_event_identity(entry: Any, event_id: str, event_version: int) -> None:
    """Attach persisted identity without assuming a mutable feed-entry class."""
    if not event_id:
        return
    version = int(event_version or 0)
    attached = False
    try:
        entry.event_id = event_id
        entry.event_version = version
        attached = True
    except (AttributeError, TypeError):
        try:
            entry["event_id"] = event_id
            entry["event_version"] = version
            attached = True
        except (AttributeError, KeyError, TypeError):
            pass
    meta = dict(getattr(entry, "scoring_meta", {}) or {})
    meta.update({"event_id": event_id, "event_version": version})
    try:
        entry.scoring_meta = meta
        attached = True
    except (AttributeError, TypeError):
        pass
    if not attached:
        # ``FeedEntry`` 等带 __slots__ 的类型没有 event_id 槽位，身份本来就
        # 存在 scoring_meta 里，不算失败；只有三条路都不通才需要留痕。
        logger.debug(
            "Entry of type %s accepts neither attributes, items, nor scoring_meta; "
            "persisted event identity was not attached",
            type(entry).__name__,
        )


def _persisted_event_identity(entry: Any, write_result: Any = None) -> Tuple[str, int]:
    """Capture the identity returned by DB writes, with a legacy-safe lookup."""
    event_id, event_version = _event_identity_from_value(write_result)
    if not event_id:
        event_id, event_version = _entry_event_identity(entry)
    link = str(getattr(entry, "link", "") or "").strip()
    if not event_id and link:
        lookup = getattr(DB, "get_event_identity_for_link", None)
        try:
            if callable(lookup):
                event_id, event_version = _event_identity_from_value(lookup(link))
            else:
                event_id, event_version = _event_identity_from_value(
                    DB.get_cached_entry_meta(link)
                )
        except Exception:
            logger.warning(
                "Failed to read stable event identity for %s", link, exc_info=True
            )
    _assign_event_identity(entry, event_id, event_version)
    return event_id, event_version


def _similar_article_direction(similar) -> str:
    """Prefer the DB direction; infer from title only for legacy six-field rows."""
    if len(similar) > 6:
        return normalize_direction(similar[6])
    return normalize_direction(text=similar[1])


def _pass_threshold_for_feed(cfg: dict, feed_url: str = "") -> float:
    return DB.get_feed_thresholds(cfg, feed_url)["pass"]


def _coerce_entry_epoch(value) -> Optional[int]:
    """Normalize a webhook/API publish time to epoch seconds, or None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, datetime):
        stamp = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        seconds = stamp.timestamp()
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if re.fullmatch(r"\d{10,13}", text):
            seconds = float(text)
        else:
            try:
                stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                try:
                    stamp = parsedate_to_datetime(text)
                except (TypeError, ValueError):
                    return None
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            seconds = stamp.timestamp()
    else:
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    if seconds >= 1e12:  # milliseconds
        seconds /= 1000.0
    return int(seconds)


def _parsed_entry_timestamp(entry) -> Optional[int]:
    for attr in ("published_parsed", "updated_parsed"):
        value = getattr(entry, attr, None)
        if value:
            try:
                # feedparser normalizes RFC 822/Atom dates to UTC struct_time.
                # mktime() would reinterpret it in the container's Asia/Shanghai
                # timezone and move every RSS entry eight hours into the past.
                return int(calendar.timegm(value))
            except (OverflowError, TypeError, ValueError):
                continue
    for attr in ("published_at", "updated_at"):
        coerced = _coerce_entry_epoch(getattr(entry, attr, None))
        if coerced is not None:
            return coerced
    return None


def _entry_timestamp(entry) -> int:
    parsed = _parsed_entry_timestamp(entry)
    if parsed is not None:
        return parsed
    return int(time.time())


def _entry_publication_value(entry, key: str, default=None):
    candidates = []
    try:
        candidates.append(getattr(entry, key, None))
    except Exception:
        pass
    getter = getattr(entry, "get", None)
    if callable(getter):
        try:
            candidates.append(getter(key, None))
        except Exception:
            pass
    for value in candidates:
        if value is None:
            continue
        if isinstance(value, (str, int, float, bool, tuple, list, dict)):
            return value
    return default


def _entry_first_seen(entry):
    for key in ("received_at", "first_seen_at"):
        value = _coerce_entry_epoch(_entry_publication_value(entry, key, None))
        if value is not None:
            return value
    return None


def _publication_metadata_for_entry(entry, cfg: Optional[dict] = None) -> dict:
    """Derive durable publication fields; day-only never invents a timestamp."""
    precision_raw = str(
        _entry_publication_value(entry, "published_precision", "") or ""
    ).strip().lower()
    precision = {
        "exact": "datetime", "time": "datetime", "timestamp": "datetime",
        "datetime": "datetime", "date": "day", "day": "day",
        "unknown": "unknown", "none": "unknown", "": "",
    }.get(precision_raw, precision_raw)
    source_date = str(_entry_publication_value(entry, "source_date", "") or "").strip()
    first_seen = _entry_first_seen(entry)
    explicit_published = _coerce_entry_epoch(
        _entry_publication_value(entry, "published_at", None)
    )
    parsed = _parsed_entry_timestamp(entry)
    if precision == "day":
        return {
            "source_date": source_date,
            "first_seen_at": first_seen,
            "published_at": None,
            "published_precision": "day",
        }
    if parsed is not None:
        return {
            "source_date": source_date,
            "first_seen_at": first_seen,
            "published_at": parsed,
            "published_precision": "datetime",
        }
    if explicit_published is not None:
        return {
            "source_date": source_date,
            "first_seen_at": first_seen,
            "published_at": explicit_published,
            "published_precision": "datetime",
        }
    return {
        "source_date": source_date,
        "first_seen_at": first_seen,
        "published_at": None,
        "published_precision": precision or "unknown",
    }


def _attach_publication_metadata(entry, meta: dict) -> None:
    """Attach already validated source/date precision metadata to an entry."""
    if not isinstance(meta, dict):
        raise ValueError("publication metadata missing")
    precision_raw = str(meta.get("published_precision") or "").strip().lower()
    precision = {
        "exact": "datetime", "time": "datetime", "timestamp": "datetime",
        "datetime": "datetime", "date": "day", "day": "day",
        "unknown": "unknown", "none": "unknown",
    }.get(precision_raw, "")
    if precision not in {"day", "datetime", "unknown"}:
        raise ValueError("publication precision invalid")
    source_date = str(meta.get("source_date") or "").strip()
    if source_date:
        try:
            if datetime.strptime(source_date, "%Y-%m-%d").strftime("%Y-%m-%d") != source_date:
                raise ValueError
        except (TypeError, ValueError):
            raise ValueError("source date invalid") from None
    published = meta.get("published_at")
    if published is not None:
        published = _coerce_entry_epoch(published)
        if published is None:
            raise ValueError("published timestamp invalid")
    first_seen = meta.get("first_seen_at")
    if first_seen is not None:
        first_seen = _coerce_entry_epoch(first_seen)
        if first_seen is None:
            raise ValueError("first seen timestamp invalid")
    if precision == "day":
        if published is not None:
            raise ValueError("day-only metadata carries timestamp")
        try:
            entry.pop("published_parsed", None)
            entry.pop("updated_parsed", None)
            entry.pop("published", None)
            entry.pop("updated", None)
        except AttributeError:
            for key in ("published_parsed", "updated_parsed", "published", "updated"):
                try:
                    setattr(entry, key, None)
                except Exception:
                    pass
    values = {
        "source_date": source_date,
        "published_precision": precision,
        "published_at": published,
        "first_seen_at": first_seen,
    }
    for key, value in values.items():
        if value is None:
            continue
        try:
            entry[key] = value
        except Exception:
            try:
                setattr(entry, key, value)
            except Exception:
                raise ValueError("entry metadata unsupported") from None
    if precision == "datetime" and published is not None and not getattr(entry, "published_parsed", None):
        # Keep explicit exact timestamps available even if only metadata came in.
        try:
            entry["published_parsed"] = time.gmtime(published)
        except Exception:
            pass


def _record_terminal_decision(entry, cfg, feed_url, reason, raw_title) -> None:
    strategy = str(cfg.get("scoring_strategy_version") or "")
    if not strategy:
        return
    DB.record_terminal_decision(
        entry.link,
        feed_url,
        strategy,
        str(reason),
        str(raw_title),
        publication_metadata=_publication_metadata_for_entry(entry, cfg),
        first_seen_at=_entry_first_seen(entry),
        decided_at=int(time.time()),
    )


def _record_reused_observation(ctx) -> None:
    feed_url = str(getattr(ctx, "feed_url", "") or "").strip()
    if not feed_url:
        return
    DB.record_article_observation(
        ctx.entry.link,
        feed_url,
        publication_metadata=_publication_metadata_for_entry(ctx.entry, ctx.cfg),
        first_seen_at=_entry_first_seen(ctx.entry),
    )


def _copy_publication_metadata(source, target) -> None:
    """Carry explicit precision fields to a frozen/reused entry."""
    meta = {
        "source_date": _entry_publication_value(source, "source_date", "") or "",
        "published_precision": _entry_publication_value(source, "published_precision", "") or "",
        "published_at": _entry_publication_value(source, "published_at", None),
        "first_seen_at": _entry_publication_value(source, "first_seen_at", None),
    }
    if not str(meta["published_precision"] or "").strip():
        parsed = _parsed_entry_timestamp(source)
        if parsed is not None:
            meta["published_precision"] = "datetime"
            meta["published_at"] = parsed
        else:
            return
    meta["published_precision"] = {
        "exact": "datetime", "datetime": "datetime",
        "date": "day", "day": "day",
    }.get(str(meta["published_precision"]).strip().lower(), "unknown")
    if meta["published_precision"] == "day":
        _attach_publication_metadata(target, meta)
    else:
        for key in ("source_date", "published_precision", "published_at", "first_seen_at"):
            value = meta.get(key)
            if value is None or value == "":
                continue
            try:
                target[key] = value
            except Exception:
                setattr(target, key, value)


def _repair_cached_feed_origins(entries: list, feed_url: str, cfg: dict) -> Dict[str, tuple]:
    """Repair metadata for cached RSS rows, including items beyond scoring cap."""
    links = [
        str(getattr(entry, "link", "") or entry.get("link", ""))
        for entry in entries
        if str(getattr(entry, "link", "") or entry.get("link", ""))
    ]
    cached = DB.get_cached_entries_by_links(links)
    canonical_url = DB.canonical_feed_url(cfg, feed_url)
    repairs = []
    source_only_sightings = []
    for entry in entries:
        link = str(getattr(entry, "link", "") or entry.get("link", ""))
        if link not in cached:
            continue
        published_at = _parsed_entry_timestamp(entry)
        if published_at is not None:
            repairs.append((link, published_at, canonical_url))
        else:
            # Some webhook/RSS entries omit publication timestamps. They are
            # still valid source sightings and must not disappear merely
            # because no news_cache origin timestamp can be repaired.
            source_only_sightings.append((link, canonical_url))
    if repairs:
        DB.update_cached_entry_origins(repairs)
    if source_only_sightings:
        DB.record_article_sources(source_only_sightings)
    return cached


def _aggregation_threshold_for_feed(cfg: dict, feed_url: str = "") -> float:
    return DB.get_feed_thresholds(cfg, feed_url)["aggregation"]


def _map_publisher_title_assets(article: dict) -> dict:
    """Keep generated scoring metadata out of forward mapping recognition."""
    return map_article_to_assets({**article, "tag": "", "logic": "", "summary": ""})


def _signal_selected(score, aggregation_threshold, non_substantive, content_capped, score_path="") -> bool:
    """Capped, non-substantive and non-formal rule results are never highlighted."""
    if non_substantive or content_capped:
        return False
    if normalize_score_path(score_path) not in FORMAL_SIGNAL_SCORE_PATHS:
        return False
    return float(score) >= float(aggregation_threshold)


def _signal_mapping_snapshot(article: dict, frozen_signal: dict) -> tuple[dict, str, str]:
    """Reuse a frozen mapping verbatim or map only the publisher title."""
    raw_title, tag = article["raw_title"], article["tag"]
    if frozen_signal:
        mapping = {
            "mapped_theme": str(frozen_signal.get("mapped_theme") or ""),
            "backtest_symbol": frozen_signal.get("backtest_symbol"),
            "mapping_confidence": frozen_signal.get("mapping_confidence", 0.0),
            "mapping_relevance": frozen_signal.get("mapping_relevance", 0.0),
            "expected_gap": frozen_signal.get("expected_gap"),
            "security_candidates": frozen_signal.get("security_candidates") or [],
            "market_references": frozen_signal.get("market_references") or [],
        }
        event_key = str(frozen_signal.get("event_key") or "")
        mapping_version = str(
            frozen_signal.get("mapping_version") or get_mapping_version()
        )
    else:
        try:
            mapping = _map_publisher_title_assets(article)
        except Exception:
            logger.exception("[Backtest] asset mapping failed for %s", raw_title[:80])
            mapping = {
                "mapped_theme": str(tag or "").strip(),
                "backtest_symbol": None,
                "mapping_confidence": 0.0,
                "mapping_relevance": 0.0,
                "expected_gap": None,
                "security_candidates": [],
                "market_references": [],
            }
        try:
            from core.digest_engine import normalize_event_key

            event_key = normalize_event_key(raw_title)
        except Exception:
            event_key = ""
        mapping_version = get_mapping_version()
    return mapping, event_key, mapping_version


def _build_backtest_signal_snapshot(
    *,
    entry,
    raw_title: str,
    score: float,
    tag: str,
    logic: str,
    summary: str,
    direction: str,
    score_path: str,
    score_confidence: float,
    strategy_version: str,
    feed_url: str,
    scored_at: int,
    cfg: dict,
    is_similarity_copy: bool = False,
    content_capped: bool = False,
    revision_key: str = "base",
    signal_stage: str = "base",
    auto_revision: bool = False,
    require_insert: bool = False,
    frozen_signal: Optional[dict] = None,
    independence_key: str = "",
) -> dict:
    """Build a point-in-time signal snapshot without I/O or model calls."""
    article = {
        "title": raw_title,
        "raw_title": raw_title,
        "tag": tag,
        "logic": logic,
        "summary": summary,
        "direction": direction,
    }
    frozen_signal = frozen_signal or {}
    event_id, event_version = _entry_event_identity(entry, frozen_signal)
    mapping, event_key, mapping_version = _signal_mapping_snapshot(article, frozen_signal)
    aggregation_threshold = _aggregation_threshold_for_feed(cfg, feed_url)
    non_substantive = score_path in NON_SUBSTANTIVE_SCORE_PATHS
    published_at = _parsed_entry_timestamp(entry)
    available_at = int(time.time())
    snapshot = {
        "event_id": event_id or None,
        "event_version": int(event_version or 0),
        "event_key": event_key or str(getattr(entry, "link", "") or ""),
        "link": str(getattr(entry, "link", "") or "").strip(),
        "feed_url": feed_url,
        "raw_title": raw_title,
        "event_type": tag or "news",
        "logic": logic,
        "summary": summary,
        "source_tier": _source_tier(cfg, feed_url),
        # The score cannot be acted on before scoring completes and the local
        # write begins.  RSS publication time is retained separately and never
        # substitutes for actual signal availability.
        "available_at": max(int(scored_at), available_at),
        "scored_at": int(scored_at),
        "published_at": int(published_at) if published_at is not None else None,
        "score": float(score),
        "direction": normalize_direction(direction),
        # A fixed safe-neutral resolution is a fail-closed outcome, not model
        # confidence. Keep the configured threshold for audit, but never mark
        # this resolution actionable even when a feed threshold is <= 4.
        "score_confidence": (
            0.0 if non_substantive else float(score_confidence or 0.0)
        ),
        "strategy_version": str(strategy_version or ""),
        "mapping_version": mapping_version,
        "mapped_theme": str(mapping.get("mapped_theme") or ""),
        "backtest_symbol": mapping.get("backtest_symbol"),
        # These fields describe the event-to-asset relationship only.  They
        # are deliberately independent of score_confidence (distance from the
        # article selection threshold).  First-layer scoring does not invent a
        # signed expected gap, so it remains NULL unless a dedicated mapping
        # stage has supplied one.
        "mapping_confidence": float(mapping.get("mapping_confidence") or 0.0),
        "mapping_relevance": float(mapping.get("mapping_relevance") or 0.0),
        "expected_gap": (
            None
            if mapping.get("expected_gap") in (None, "")
            else float(mapping.get("expected_gap"))
        ),
        "security_candidates": list(mapping.get("security_candidates") or []),
        "market_references": list(mapping.get("market_references") or []),
        "score_path": score_path,
        "revision_key": str(revision_key or "base"),
        "signal_stage": str(signal_stage or score_path or "base"),
        "independence_key": str(
            event_id
            or independence_key
            or frozen_signal.get("independence_key")
            or event_key
            or getattr(entry, "link", "")
            or ""
        ),
        "aggregation_threshold": float(aggregation_threshold),
        "selected": _signal_selected(
            score, aggregation_threshold, non_substantive,
            content_capped or is_explicitly_irrelevant(tag, logic),
            score_path,
        ),
        "content_capped": bool(content_capped),
        "irrelevance_veto": is_explicitly_irrelevant(tag, logic),
        "veto_tag": str(tag or "") if is_explicitly_irrelevant(tag, logic) else "",
        "veto_logic": str(logic or "") if is_explicitly_irrelevant(tag, logic) else "",
        "is_similarity_copy": bool(is_similarity_copy),
    }
    if auto_revision:
        snapshot["auto_revision"] = True
    if require_insert:
        snapshot["require_insert"] = True
    return snapshot


def _irrelevance_floor_for_feed(cfg: dict, feed_url: str = "") -> float:
    fdef = _get_feed_config(cfg, feed_url)
    policy = cfg.get("irrelevance_policy", {}) or {}
    return float(fdef.get("irrelevance_floor", policy.get("default_floor", 4.0)))


def _cap_irrelevant_high_score(score: float, tag: str, logic: str, cfg: Optional[dict] = None, feed_url: str = "") -> Tuple[float, str, str]:
    """Apply the configured feed floor before time weighting."""
    cfg = cfg or {}
    tag_text = (tag or "").strip()
    logic_text = (logic or "").strip()
    irrelevant = is_explicitly_irrelevant(tag_text, logic_text)
    floor = _irrelevance_floor_for_feed(cfg, feed_url)
    trigger_score = max(6.0, floor)
    if irrelevant and score > trigger_score:
        return floor, tag_text or "无相关", logic_text or f"明确无相关内容，按源策略降至{floor:.1f}"
    return score, tag, logic


def _irrelevance_ceiling(cfg, feed_url):
    # Keep one displayed score step below every decision threshold. A zero
    # threshold still requires an explicit veto at each action boundary.
    thresholds = DB.get_feed_thresholds(cfg, feed_url)
    return max(0.0, round(min(thresholds.values()) - 0.1, 4))


_LOW_VALUE_ANNOUNCEMENT_TITLE = re.compile(
    r"会议|论坛|年会|现场会|致辞|学术年会|峰会|研讨会|座谈会|拍卖"
)
_LOW_VALUE_POLICY_RESEARCH = re.compile(
    r"(?:深化|提出|加强|推进|开展)[^。；\n]{0,24}研究"
)
_LOW_VALUE_CONCRETE_ACTION = re.compile(
    r"订单|中标|签约|合同|获批|批准|业绩|营收|净利|利润|指引|回购|重组|并购|收购|"
    r"投资|产能|投产|扩产|涨价|降价|裁员|上市|注册|证书|批文|发布|亮相|"
    r"超预期|不及预期|同比|环比"
)
_LOW_VALUE_COMPANY = re.compile(
    r"[\u4e00-\u9fffA-Za-z0-9]{2,}(?:公司|集团|银行|证券|基金|科技|医药|半导体|"
    r"能源|汽车|电子|控股|股份)"
)
# A meeting/forum title can still carry a checkable fact in its title or
# summary.  Only a confirmed quantified action lifts the cap; denial,
# expectation, discussion, ordinary agenda counts and cross-clause/sentence
# stitching do not.  The same detector is used for both fields.
_LOW_VALUE_SENTENCE_SPLIT = re.compile(r"[。；;！!？?\n]+")
# Keep a list together for qualification. The action matcher itself still
# forbids joining an action and a quantity across the enumeration mark (、).
_LOW_VALUE_CLAUSE_SPLIT = re.compile(r"[，,：:]+")
_LOW_VALUE_ACTION = re.compile(
    r"(?:降准|降息|加息|上调|下调|印发|出台|投放|发行|回购|增持|减持|中标|签约|订单|"
    r"投资|融资|补贴|减税|降费|涨价|降价|扩产|投产|开工|交付|获批|批准|收购|并购|重组)"
)
_LOW_VALUE_REFERENCE = r"(?:该|此|这一|上述|相关|有关)?(?:消息|说法|传闻|报道|信息)"
_LOW_VALUE_FALSE_REPORT = r"不实|不属实|失实|与事实不符|并非事实|纯属谣言|系谣言|没有此事|无此事"
_LOW_VALUE_DENIAL_REPLY = re.compile(
    r'(?:对此|随后|但)?'
    r'(?:[^，,：:]{0,16}(?:回应称?|表示|澄清|称)|央行|官方|有关方面|相关部门)?'
    rf'["“‘]?(?:对此|对?{_LOW_VALUE_REFERENCE})?'
    r'(?:已?被(?:央行|官方|有关方面)?|已)?(?:明确|予以|并|均)?'
    rf'(?:(?:否认|辟谣)(?:了?{_LOW_VALUE_REFERENCE})?|{_LOW_VALUE_FALSE_REPORT})'
    r'["”’]?'
)
_LOW_VALUE_NAMED_DENIAL = re.compile(rf"否认|辟谣|{_LOW_VALUE_FALSE_REPORT}")
_LOW_VALUE_NEGATED_DENIAL = re.compile(r"(?:不予|未|没有|拒绝|不)(?:明确|直接)?(?:否认|辟谣)")
_LOW_VALUE_UNCONFIRMED = re.compile(
    r"否认|辟谣|澄清|反驳|拒绝|驳回|网传|不实|不属实|失实|"
    r"预期|预计|有望|可能|或将|拟|拟议|计划|考虑|酝酿|传闻|据传|据悉|消息称|"
    r"讨论|探讨|商议|研究(?!决定)|建议|呼吁|提议|"
    r"尚未|并未|没有|不会|不可能|不能|不得|不予|暂不|暂无|维持不变|保持不变|"
    r"若|如果|倘若|一旦|"
    r"强调|表示|认为|指出|声称|看好|关注|"
    r"(?:不|未|没(?:有)?)(?!断|仅|但|过|久|少|只|来)[^。；;！!？?\n，,、：:]{0,4}"
    + _LOW_VALUE_ACTION.pattern
)
_LOW_VALUE_SUBSTANTIVE_ACTION = re.compile(
    rf"{_LOW_VALUE_ACTION.pattern}"
    r"[^。；;，,、：:！!？?\n]{0,16}\d+(?:\.\d+)?"
    r"(?:%|％|个百分点|亿元|万元|亿|万|吨|台|辆|架|座|项(?!议程|议题|日程|安排))"
)
_LOW_VALUE_TAGS = {"艺术", "拍卖"}
_LOW_VALUE_CAP = 5.0


def _confirmed_in_sentence(sentence: str, allow_concrete: bool) -> bool:
    """Keep independent facts when a reply denies only a named action."""
    claims: list[set[str]] = []
    denied: set[str] = set()
    topic: set[str] = set()
    qualified = False
    for clause in _LOW_VALUE_CLAUSE_SPLIT.split(sentence):
        names = set(_LOW_VALUE_ACTION.findall(clause))
        # A reply can name the subject itself or refer back across punctuation:
        # “对于降息传闻，央行回应：消息不实”. A generic denial covers all facts.
        named_denial = names and _LOW_VALUE_NAMED_DENIAL.search(clause)
        if named_denial or _LOW_VALUE_DENIAL_REPLY.fullmatch(clause):
            if not _LOW_VALUE_NEGATED_DENIAL.search(clause):
                if not names and not topic:
                    return False
                denied.update(names or topic)
            topic = set()
            qualified = True
            continue
        # An expectation can qualify all later actions. Keep reading for
        # corrections to *earlier* facts, even after a qualifying clause.
        if _LOW_VALUE_UNCONFIRMED.search(clause):
            qualified = True
        if names and (qualified or re.search(r"针对|对于|关于", clause)):
            topic = names
        if qualified:
            continue
        # “签约投资50亿元” is one claim. A separately enumerated action
        # can still be valid if only the first one was denied.
        for item in clause.split("、"):
            concrete = set(_LOW_VALUE_CONCRETE_ACTION.findall(item)) if allow_concrete else set()
            if concrete or _LOW_VALUE_SUBSTANTIVE_ACTION.search(item):
                claims.append(concrete | set(_LOW_VALUE_ACTION.findall(item)))
    return any(claim.isdisjoint(denied) for claim in claims)


def _has_confirmed_action(text: str, *, allow_concrete: bool = False) -> bool:
    """Keep each action local to its clause and a denial local to its sentence."""
    return any(
        _confirmed_in_sentence(re.sub(r"\s+", "", sentence), allow_concrete)
        for sentence in _LOW_VALUE_SENTENCE_SPLIT.split(str(text or ""))
    )


def _cap_low_value_announcement(score: float, tag: str, logic: str, raw_title: str, raw_summary: str = "") -> Tuple[float, str, str]:
    """Cap routine meetings, speeches, auctions and principle-only research.

    The contract puts these in 3-4, but the model sometimes scores them 6.0 and
    the aggregation threshold then selects them.  The cap only applies when the
    title names no company and states no confirmed concrete action, so a
    conference with an order, launch or filing keeps its score.  A confirmed
    quantified action in either the title or the summary also keeps it; a plain
    meeting note, denial, expectation, discussion or stance does not.
    """
    if score <= _LOW_VALUE_CAP:
        return score, tag, logic
    title = re.sub(r"\s+", "", raw_title or "")
    normalized_tag = re.sub(r"\s+", "", tag or "")
    low_value = (
        normalized_tag in _LOW_VALUE_TAGS
        or _LOW_VALUE_ANNOUNCEMENT_TITLE.search(title) is not None
        or _LOW_VALUE_POLICY_RESEARCH.search(title) is not None
    )
    if not low_value:
        return score, tag, logic
    if _LOW_VALUE_COMPANY.search(title):
        return score, tag, logic
    if _has_confirmed_action(raw_title, allow_concrete=True) or _has_confirmed_action(raw_summary):
        return score, tag, logic
    return _LOW_VALUE_CAP, tag, logic


def _apply_score_adjustments(score, tag, logic, cfg, feed_url, raw_title, non_substantive, raw_summary=""):
    """Apply the existing cap and time weight without changing their order."""
    if non_substantive:
        return score, tag, logic, False
    score, tag, logic = _cap_irrelevant_high_score(score, tag, logic, cfg, feed_url)
    # 时间窗口动态权重
    time_bonus, time_label = _get_time_bonus(cfg)
    if score >= 0 and time_bonus != 0:
        score = min(10.0, max(0.0, score + time_bonus))
        logger.info("[TimeWeight] '%s' %s bonus %+.1f -> %.1f", raw_title[:40], time_label, time_bonus, score)
    if is_explicitly_irrelevant(tag, logic):
        score = min(score, _irrelevance_ceiling(cfg, feed_url))
    before_low_value_cap = score
    score, tag, logic = _cap_low_value_announcement(score, tag, logic, raw_title, raw_summary)
    # The low-value cap only lowers a score to _LOW_VALUE_CAP.  Report that it
    # fired so selection can be decided explicitly instead of relying on every
    # feed keeping its aggregation floor above 5.0.
    return score, tag, logic, score < before_low_value_cap


def _effective_notify_threshold(cfg, feed_url, notify_threshold, raw_title):
    """Keep quiet-mode notification changes separate from the pass threshold."""
    is_quiet, threshold_raise = _is_quiet_mode(cfg)
    threshold = notify_threshold if notify_threshold is not None else DB.get_feed_thresholds(cfg, feed_url)["notify"]
    if is_quiet:
        threshold += threshold_raise
        logger.info("[QuietMode] '%s' threshold raised by +%.1f -> %.1f", raw_title[:40], threshold_raise, threshold)
    return threshold


def _refresh_cached_entry_origin(
    entry,
    cfg: dict,
    feed_url: str,
    *,
    score,
    score_path: str,
    strategy_version: str,
    reader_url: str = "",
) -> None:
    """Repair cache provenance, requiring actionable selection to commit."""
    # Scoring can be reused, but publication metadata must follow the
    # current RSS item. This repairs legacy rows written with the UTC
    # struct_time interpreted as Asia/Shanghai and Radar rows whose
    # source label was previously stored in feed_url.
    published_at = _parsed_entry_timestamp(entry)
    if published_at is not None or feed_url:
        selection_upgrade = None
        try:
            aggregation_threshold = _aggregation_threshold_for_feed(cfg, feed_url)
            if (
                score_path != "similarity"
                and score_path not in NON_SUBSTANTIVE_SCORE_PATHS
                and strategy_version
                and score is not None
                and float(score) >= aggregation_threshold
            ):
                selection_upgrade = {
                    "strategy_version": strategy_version,
                    "aggregation_threshold": aggregation_threshold,
                }
            DB.update_cached_entry_origin(
                entry.link,
                created_at=published_at,
                feed_url=feed_url,
                backtest_selection=selection_upgrade,
                **({"reader_url": reader_url} if reader_url else {}),
            )
        except Exception:
            logger.warning(
                "Failed to refresh cached entry origin for %s",
                entry.link,
                exc_info=True,
            )
            # A cache score that first becomes actionable under this
            # feed's aggregation policy must not be emitted unless the
            # same transaction recorded that point-in-time transition.
            # Metadata-only repair remains best effort, but a failed
            # selection upgrade is fail-closed for ledger integrity.
            if selection_upgrade is not None:
                raise
    try:
        DB.record_article_observation(
            entry.link, feed_url,
            publication_metadata=_publication_metadata_for_entry(entry, cfg),
            first_seen_at=_entry_first_seen(entry),
        )
    except Exception:
        # Worker batch confirmation separately audits metadata durability.
        logger.warning("Failed to persist publication metadata for %s", entry.link)


@dataclass
class _EntryContext:
    """Per-entry inputs; only an authorized quarantine repair replaces source text."""

    entry: Any
    cfg: dict
    feed_url: str
    raw_title: str
    source_summary: str
    pass_threshold: float
    strategy_version: str
    prompt_name: str
    quality_repair: bool = False
    quality_repair_summary: str = ""
    similarity_identity: Any = None
    reader_url: str = ""


class _SimilarityIdentitySnapshot:
    """Lazy, per-feed master snapshot; never query the full master per card."""

    def __init__(self):
        self.loaded = False
        self.index = None

    def compare(self, new_title, old_title):
        from core.score_evidence import prepare_reuse_identity_index, reuse_identity_comparison

        same_title = reuse_identity_comparison(new_title, old_title, None)
        if same_title is not None:
            return same_title
        if not self.loaded:
            self.loaded = True
            self.index = prepare_reuse_identity_index(DB.get_similarity_identity_rows())
        return reuse_identity_comparison(new_title, old_title, self.index)


@dataclass
class _EntryScore:
    """Incremental scoring evidence, including completed stages on later failure."""

    score: float = -1.0
    tag: str = ""
    logic: str = ""
    sentiment: str = ""
    score_path: str = "llm"
    error_type: str = ""
    score_latency_ms: int = 0
    stage1_score: Optional[float] = None
    stage1_model: str = ""
    stage1_resolution: str = ""
    stage2_score: Optional[float] = None
    stage2_model: str = ""
    stage2_resolution: str = ""
    selected_model: str = ""
    score_confidence: float = 0.0
    review_reason: str = ""
    neutral_reason: str = ""
    used_fast_pass: bool = False
    used_local_fast: bool = False
    fast_pass_hint: Optional[dict] = None
    raw_score: float = -1.0
    original_model_score: Optional[float] = None
    transport_unverdicted: bool = False
    retryable_no_verdict: bool = False
    budget_retry_at: Optional[float] = None


@dataclass
class _PendingTransportWrite:
    """A completed, terminal decision waiting only for its database commit."""

    ctx: _EntryContext
    result: _EntryScore
    meta: dict
    scored_at: int
    snapshot: dict


def _validate_entry_feedback_context(cfg, few_shot_context):
    if (cfg.get("few_shot_feedback", {}) or {}).get("enabled", False):
        if not cfg.get("_scoring_contract_resolved"):
            raise RuntimeError("few-shot scoring contract was not resolved")
        if not cfg.get("_scoring_contract_registered"):
            raise RuntimeError("few-shot scoring contract was not registered")
        contract_context = str(cfg.get("_few_shot_context") or "")
        if few_shot_context != contract_context:
            raise RuntimeError("few-shot context does not match registered contract")
        return contract_context
    return few_shot_context


def _normalize_entry_source(entry, cfg):
    """Reject poisoned input before normalizing the shared ingestion boundary."""
    raw_title = plain_text_from_markup(entry.title)
    if not raw_title:
        return raw_title, "", "empty_title"
    if raw_title.startswith(("[⭐", "[★")):
        return raw_title, "", "already_scored_title"
    source_summary = entry.get("summary", "")
    normalized_source_summary = plain_text_from_markup(source_summary)
    if "\ufffd" in raw_title or "\ufffd" in normalized_source_summary:
        logger.error(
            "[InputQuality] Refusing irreversibly decoded source text for %s",
            str(getattr(entry, "link", "") or "")[:160],
        )
        return raw_title, source_summary, "invalid_source_text"
    # Normalize before blacklist, similarity, scoring, persistence, and event
    # creation so every ingestion path shares the same clean write boundary.
    entry.title = raw_title
    entry._raw_title = raw_title
    blacklist_re = cfg.get("_blacklist_re")
    if blacklist_re is None:
        try:
            from core.config import config as _config_mod

            blacklist_re = _config_mod.blacklist_re
        except Exception:
            blacklist_re = None
    reason = "blacklist" if blacklist_re and blacklist_re.search(raw_title) else ""
    return raw_title, source_summary, reason


def _cached_entry_scoring_meta(entry, cached, strategy_version):
    """Decode both the current tuple and legacy metadata lookup without writes."""
    meta = {
        "strategy_version": "",
        "score_path": "",
        "score_confidence": 0.0,
        "direction": "",
        "event_id": "",
        "event_version": 0,
    }
    if len(cached) > 7:
        meta.update(
            {
                "strategy_version": str(cached[7] or ""),
                "score_path": str(cached[8] or "") if len(cached) > 8 else "",
                "score_confidence": float(cached[9] or 0.0) if len(cached) > 9 else 0.0,
                "direction": str(cached[10] or "") if len(cached) > 10 else "",
            }
        )
        event_id, event_version = _event_identity_from_value(
            {
                "event_id": cached[11] if len(cached) > 11 else None,
                "event_version": cached[12] if len(cached) > 12 else None,
            }
        )
        meta.update(event_id=event_id, event_version=event_version)
    elif strategy_version:
        cached_meta = DB.get_cached_entry_meta(entry.link)
        meta.update(
            {
                "strategy_version": str(cached_meta.get("strategy_version", "")),
                "score_path": str(cached_meta.get("score_path") or ""),
                "score_confidence": float(cached_meta.get("score_confidence") or 0.0),
                "direction": str(cached_meta.get("direction") or ""),
            }
        )
        event_id, event_version = _event_identity_from_value(cached_meta)
        meta.update(event_id=event_id, event_version=event_version)
    meta["score_path"] = normalize_score_path(meta["score_path"])
    return meta


def _prepare_entry_quality_repair(ctx, raw_title_cached, summary, meta):
    """Bind explicit replay to the clean source and already frozen event identity."""
    repair_raw_title = plain_text_from_markup(raw_title_cached or ctx.raw_title)
    ctx.quality_repair_summary = str(summary or "")
    if (
        not repair_raw_title
        or "\ufffd" in repair_raw_title
        or "\ufffd" in ctx.quality_repair_summary
    ):
        logger.error(
            "[QualityRepair] Refusing poisoned quarantine source for %s",
            ctx.entry.link,
        )
        return None, "quality_quarantine"
    event_id, event_version = meta["event_id"], meta["event_version"]
    if event_id:
        _assign_event_identity(ctx.entry, event_id, event_version)
    if not event_id or event_version < 1:
        logger.error(
            "[QualityRepair] Missing frozen event identity for %s",
            ctx.entry.link,
        )
        return None, "quality_quarantine"
    ctx.raw_title = repair_raw_title
    ctx.entry.title = repair_raw_title
    ctx.entry._raw_title = repair_raw_title
    ctx.quality_repair = True
    return None


def _ledger_verdict_is_explicit_veto(verdict: dict) -> bool:
    """Only persisted per-decision evidence, never score/selection, proves a veto."""
    if not isinstance(verdict, dict):
        return False
    return bool(verdict.get("irrelevance_veto")) or is_explicitly_irrelevant(
        verdict.get("veto_tag"), verdict.get("veto_logic"),
    )


def _ledger_filter_reason(link, strategy, pass_threshold):
    verdict = DB.get_latest_signal_verdict(link, strategy)
    if verdict:
        score, path = verdict.get("score"), normalize_score_path(verdict.get("score_path"))
        if path == "similarity":
            return "similarity"
        if _ledger_verdict_is_explicit_veto(verdict):
            return "filtered"
        if path in NON_SUBSTANTIVE_SCORE_PATHS or (
            path in RECOGNIZED_SCORE_PATHS and type(score) in (int, float)
            and 0 <= score < pass_threshold
        ):
            return "filtered"
    return None


def _ledger_missing_reason(verdict):
    """Return a bounded diagnostic code without exposing article text."""
    path = normalize_score_path(verdict.get("score_path"))
    if path not in RECOGNIZED_SCORE_PATHS:
        return "unrecognized_score_path"
    if path == "similarity" or bool(verdict.get("is_similarity_copy")):
        return "unverifiable_verdict"
    if path in NON_SUBSTANTIVE_SCORE_PATHS or path in {"parse_error", "quality_quarantine"}:
        return "unverifiable_verdict"
    score = verdict.get("score")
    if type(score) not in (int, float) or not 0 <= score <= 10:
        return "invalid_score"
    status = str(verdict.get("title_status") or "")
    if status in _TITLE_BINDING_MISSING_REASONS:
        return status
    return "unverifiable_verdict"


def _ledger_verdict_outcome(ctx, verdict):
    """Classify one frozen ledger verdict; reuse never scores or delivers.

    The cache row is a bounded read model and the ledger is the long-lived
    decision record.  When retention removes the cache row, a passing verdict
    must stay a passing reuse instead of becoming ``filtered`` or
    ``missing_cached_verdict``.
    """
    score = verdict.get("score")
    path = normalize_score_path(verdict.get("score_path"))
    if path not in RECOGNIZED_SCORE_PATHS:
        return None, "missing_cached_verdict"
    raw_title = plain_text_from_markup(verdict.get("raw_title") or "")
    title_bound = bool(raw_title) and verdict.get("title_status", "unique") in {"unique", "bound"}
    # A Scrapling handoff requires proof of the original title even for a
    # rejection. Ordinary feeds can reuse a non-displaying outcome without it.
    if not title_bound:
        from utils.scrapling_profiles import is_scrapling_url

        if is_scrapling_url(getattr(ctx, "cfg", None), getattr(ctx, "feed_url", "")):
            return None, "missing_cached_verdict"
    if path == "similarity" or bool(verdict.get("is_similarity_copy")):
        _record_reused_observation(ctx)
        return None, "similarity"
    if path in NON_SUBSTANTIVE_SCORE_PATHS or path in {
        "parse_error", "quality_quarantine",
    }:
        _record_reused_observation(ctx)
        return None, "filtered"
    if _ledger_verdict_is_explicit_veto(verdict):
        _record_reused_observation(ctx)
        return None, "filtered"
    if type(score) not in (int, float) or not 0 <= score <= 10:
        # Keep an unreadable committed verdict visible in refresh metrics
        # without buying a second score for the same strategy identity.
        return None, "missing_cached_verdict"
    if score < ctx.pass_threshold:
        _record_reused_observation(ctx)
        return None, "filtered"
    if not title_bound:
        return None, "missing_cached_verdict"
    direction = normalize_direction(verdict.get("direction"), text=raw_title)
    event_id = str(verdict.get("event_id") or "").strip()
    event_version = int(verdict.get("event_version") or 0)
    # RSS readers also use publisher summaries and dates. Never carry fields
    # from a later delivery over to a historical decision.
    _record_reused_observation(ctx)
    frozen = feedparser.FeedParserDict(
        link=ctx.entry.link, title=f"[⭐{score} {direction_emoji(direction)}] {raw_title}",
        ai_summary="", _raw_title=raw_title,
    )
    _copy_publication_metadata(ctx.entry, frozen)
    _set_scoring_meta(
        frozen,
        score_path=path,
        score_confidence=float(verdict.get("score_confidence") or 0.0),
        strategy_version=ctx.strategy_version,
        direction=direction,
        event_id=event_id,
        event_version=event_version,
    )
    if event_id:
        _assign_event_identity(frozen, event_id, event_version)
    return frozen, "cache"


def _reuse_cached_entry(ctx, cached, meta):
    title, raw_title_cached, score, tag, logic, _created_at, summary = cached[:7]
    path = meta["score_path"]
    if ctx.strategy_version:
        try:
            latest_veto = DB.get_latest_signal_veto(ctx.entry.link, ctx.strategy_version)
        except Exception:
            logger.warning("Failed to read frozen signal veto for cache reuse")
            latest_veto = None
        if latest_veto and _ledger_verdict_is_explicit_veto(latest_veto):
            # A frozen same-strategy veto survives cache reason loss and later
            # writes; a cache hit cannot promote the link into a selection.
            _record_reused_observation(ctx)
            return None, "filtered"
    if path not in RECOGNIZED_SCORE_PATHS or (
        path != "similarity" and path not in NON_SUBSTANTIVE_SCORE_PATHS
        and (type(score) not in (int, float) or not 0 <= score <= 10)
    ):
        reason = _ledger_filter_reason(ctx.entry.link, ctx.strategy_version, ctx.pass_threshold)
        if reason:
            return None, reason
        raise ValueError("cached score lacks a verifiable verdict")
    irrelevant = is_explicitly_irrelevant(tag, logic)
    _refresh_cached_entry_origin(
        ctx.entry,
        ctx.cfg,
        ctx.feed_url,
        score=None if irrelevant else score,
        score_path=path,
        strategy_version=meta["strategy_version"],
        reader_url=getattr(ctx, "reader_url", ""),
    )
    # An exact-link hit on a similarity copy remains a duplicate, not a new
    # independent article or a fresh backtest sample.
    if path == "similarity":
        return None, "similarity"
    if irrelevant or path in NON_SUBSTANTIVE_SCORE_PATHS:
        return None, "filtered"
    if score is not None and score >= ctx.pass_threshold:
        ctx.entry.title = plain_text_from_markup(title)
        ctx.entry.ai_summary = summary or ""
        ctx.entry._raw_title = plain_text_from_markup(raw_title_cached or ctx.raw_title)
        _set_scoring_meta(
            ctx.entry,
            score_path=meta["score_path"],
            score_confidence=meta["score_confidence"],
            strategy_version=meta["strategy_version"],
            direction=normalize_direction(meta["direction"], text=title),
            event_id=meta["event_id"],
            event_version=meta["event_version"],
            score_explanation=dict(zip(EXPLANATION_FIELDS, cached[13:19])),
        )
        if meta["event_id"]:
            _assign_event_identity(ctx.entry, meta["event_id"], meta["event_version"])
        else:
            _persisted_event_identity(ctx.entry)
        return ctx.entry, "cache"
    return None, "filtered"


def _process_entry_cache(ctx, link_cache):
    """Return a terminal cache decision, or None to continue with scoring."""
    # A batch-level ``link_cache`` is prefetched before this entry's
    # same-link turn; a concurrent source may have committed this link since.
    # Re-read only this link so reuse follows the committed row.  The snapshot
    # remains the fallback only when no current row exists.
    cached = DB.get_cached_entry(ctx.entry.link)
    if cached is None and link_cache is not None:
        cached = link_cache.get(ctx.entry.link)
    if cached is None:
        return None
    # Keep tuple validation ahead of metadata lookup and every repair side effect.
    _title, raw_title_cached, _score, _tag, _logic, _created_at, summary = cached[:7]
    meta = _cached_entry_scoring_meta(ctx.entry, cached, ctx.strategy_version)
    if meta["score_path"] == "quality_quarantine":
        if not bool(ctx.cfg.get("_allow_quality_quarantine_repair", False)):
            # Ordinary polling cannot partially unquarantine a failed batch.
            return None, "quality_quarantine"
        if ctx.strategy_version and meta["strategy_version"] != ctx.strategy_version:
            return _prepare_entry_quality_repair(ctx, raw_title_cached, summary, meta)
    if ctx.strategy_version and meta["strategy_version"] != ctx.strategy_version:
        return None
    return _reuse_cached_entry(ctx, cached, meta)


def _quality_snapshot_options(ctx):
    return (
        {
            "revision_key": "quality_repair:auto",
            "signal_stage": "quality_repair",
            "auto_revision": True,
            "require_insert": True,
        }
        if ctx.quality_repair
        else {}
    )


def _persist_similar_entry(ctx, similar_info, notify_threshold):
    entry, cfg, raw_title, feed_url = ctx.entry, ctx.cfg, ctx.raw_title, ctx.feed_url
    score, tag, logic = (similar_info[key] for key in ("score", "tag", "logic"))
    direction = similar_info["direction"]
    irrelevant = is_explicitly_irrelevant(tag, logic)
    if irrelevant:
        score = min(score, _irrelevance_ceiling(cfg, feed_url))
    if ctx.quality_repair and not _is_usable_quality_repair_result(
        score=score,
        tag=tag,
        logic=logic,
        score_path="similarity",
        error_type="",
        model_name="",
        is_similarity_copy=True,
    ):
        logger.error(
            "[QualityRepair] Refusing unusable similarity repair for %s",
            entry.link,
        )
        return None, "quality_quarantine"
    similar_scored_at = int(time.time())
    formatted_title = f"[⭐{score} {direction_emoji(direction)} {tag}] {raw_title}"
    summary = ctx.quality_repair_summary if ctx.quality_repair else ""
    signal_snapshot = _build_backtest_signal_snapshot(
        entry=entry,
        raw_title=raw_title,
        score=score,
        tag=tag,
        logic=logic,
        summary=summary,
        direction=direction,
        score_path="similarity",
        score_confidence=0.0,
        strategy_version=str(cfg.get("scoring_strategy_version", "")),
        feed_url=feed_url,
        scored_at=similar_scored_at,
        cfg=cfg,
        is_similarity_copy=True,
        **_quality_snapshot_options(ctx),
    )
    # A reused score still produces a fresh alert, so quiet hours must raise its
    # bar exactly like the main scoring path.
    effective_notify = _effective_notify_threshold(
        cfg, feed_url, notify_threshold, raw_title
    )
    write_result = DB.set_cached_entry(
        entry.link,
        formatted_title,
        raw_title,
        score,
        tag,
        logic,
        summary,
        feed_url=feed_url,
        telegram_notice=None if irrelevant else prepare_telegram_notice(
            raw_title, entry.link, score, tag, logic, cfg, effective_notify,
        ),
        score_path="similarity",
        prompt_key=ctx.prompt_name,
        model_name="",
        latency_ms=0,
        source_tier=_source_tier(cfg, feed_url),
        strategy_version=str(cfg.get("scoring_strategy_version", "")),
        direction=direction,
        created_at=_entry_timestamp(entry),
        first_seen_at=_entry_first_seen(entry),
        backtest_signal=signal_snapshot,
        publication_metadata=_publication_metadata_for_entry(entry, cfg),
        reader_url=getattr(ctx, "reader_url", ""),
    )
    event_id, event_version = _persisted_event_identity(entry, write_result)
    if event_id:
        signal_snapshot.update(
            {
                "event_id": event_id,
                "event_version": event_version,
                "independence_key": event_id,
            }
        )
    if not irrelevant and score >= effective_notify:
        send_telegram_notification(
            raw_title, entry.link, score, tag, logic, cfg, effective_notify, True
        )
    _set_scoring_meta(
        entry,
        score_path="similarity",
        prompt_key=ctx.prompt_name,
        model_name="",
        latency_ms=0,
        error_type="",
        source_tier=_source_tier(cfg, feed_url),
        direction=direction,
        event_id=event_id,
        event_version=event_version,
    )
    return None, "similarity"


def _process_entry_similarity(ctx, recent_entries, notify_threshold):
    similar, sim_score = find_similar_article(
        ctx.raw_title, recent_entries, ctx.cfg["threshold"]["similarity"]
    )
    similar_info = None
    if similar is not None:
        _, _similar_title, _, score, tag, logic = similar[:6]
        direction = _similar_article_direction(similar)
        if is_usable_score_result(
            score, tag, logic
        ) and not is_fixed_safe_neutral_fields(score, tag, logic, direction):
            similar_info = {
                "score": score,
                "tag": tag,
                "logic": logic,
                "similarity": sim_score,
                "direction": direction,
            }
        else:
            logger.warning(
                "[Similarity] Refusing unusable cached score for %s; rescoring %s",
                str(similar[0] or "")[:160],
                str(getattr(ctx.entry, "link", "") or "")[:160],
            )
        old_title = str(similar[2] or similar[1] or "")
        from core.score_evidence import event_reuse_conflicts, similar_logic_ungrounded
        identity = getattr(ctx, "similarity_identity", None) or _SimilarityIdentitySnapshot()
        compared = identity.compare(ctx.raw_title, old_title) if similar_info is not None else None
        if similar_info is not None and (
            compared is None
            or event_reuse_conflicts(ctx.raw_title, old_title)
            or similar_logic_ungrounded(
                ctx.raw_title,
                str(getattr(ctx, "source_summary", "") or ""),
                similar_info,
            )
            or _should_rescore_similar(ctx.raw_title, ctx.cfg, ctx.feed_url)
        ):
            logger.info(
                "[Similarity] candidate only; rescoring '%s'",
                str(ctx.raw_title or "")[:80],
            )
            return similar_info, None
        if similar_info is not None:
            return similar_info, _persist_similar_entry(
                ctx, similar_info, notify_threshold
            )
    return similar_info, None


def _match_entry_scoring_rules(ctx):
    """Preserve hint metrics and explicit fast/local rule precedence before LLM."""
    cfg, raw_title = ctx.cfg, ctx.raw_title
    fp = _match_fast_pass(raw_title, cfg, feed_url=ctx.feed_url)
    result = _EntryScore()
    if fp is not None:
        result.score, result.tag, result.logic, result.sentiment, skip_llm = fp
        result.fast_pass_hint = {
            "score": result.score,
            "tag": result.tag,
            "logic": result.logic,
        }
        get_metrics().record_fast_pass(str(result.tag or "FastPass")[:64])
        if skip_llm:
            result.used_fast_pass = True
            result.score_path = "fast_pass"
            logger.info(
                "[FastPass] '%s' -> %.1f (%s)",
                raw_title[:50],
                result.score,
                result.logic,
            )
        else:
            logger.info(
                "[FastPass:hint] '%s' matched, but skip_llm=false", raw_title[:50]
            )
    if not result.used_fast_pass:
        loc = _match_local_reject(raw_title, cfg)
        if loc is None:
            fr_max = float(cfg.get("local_fast_reject_max_rule_score") or 0)
            if fr_max > 0:
                old_loc = Scorer.best_explicit_local_rule(raw_title, cfg)
                if old_loc is not None and old_loc[0] <= fr_max:
                    loc = old_loc
        if loc is not None:
            result.score, result.tag, result.logic, result.sentiment = loc
            result.used_local_fast = True
            result.score_path = "local_reject"
    return result


def _entry_stage2_reasons(ctx, result, similar_info):
    cfg = ctx.cfg.get("two_stage_scoring", {}) or {}
    reasons = []
    if cfg.get("enabled", False) and not result.stage1_resolution:
        lo = float(cfg.get("stage2_min_score", 6.5) or 6.5)
        hi = float(cfg.get("stage2_max_score", 8.5) or 8.5)
        if lo <= result.score < hi:
            reasons.append("boundary_score")
        if result.fast_pass_hint and cfg.get("stage2_on_fast_pass_hint", True):
            reasons.append("fast_pass_hint")
        if (
            similar_info
            and similar_info.get("score", 0) > result.score
            and cfg.get("stage2_on_similar_higher_score", True)
        ):
            reasons.append("similar_higher_score")
        high_tiers = set(cfg.get("high_value_source_tiers", []) or [])
        if _source_tier(ctx.cfg, ctx.feed_url) in high_tiers and lo <= result.score:
            reasons.append("high_value_source")
    return reasons


def _review_entry_score(
    ctx, result, scorer, raw_summary, prompt_text, few_shot_context, reasons
):
    t0 = time.time()
    result.review_reason = ",".join(dict.fromkeys(reasons))
    keep_stage1 = result.score_path == "llm" and is_usable_score_result(
        result.score, result.tag, result.logic
    )
    try:
        with review_budget_scope(keep_stage1):
            stage2_outcome = _score_stage_with_identity(
                scorer,
                "stage2",
                ctx.raw_title,
                raw_summary,
                prompt_text,
                ctx.cfg,
                few_shot_context=few_shot_context,
            )
        values, result.stage2_model, result.stage2_resolution, stage2_reason = stage2_outcome
        review_budget = getattr(stage2_outcome, "budget_retry_at", None)
        if result.retryable_no_verdict and review_budget:
            result.budget_retry_at = min(result.budget_retry_at or review_budget, review_budget)
        if (keep_stage1 or result.retryable_no_verdict) and (
            not is_real_model_identity(result.stage2_model)
            or result.stage2_model == "local_market_flash_rule"
            or not (result.stage2_resolution or is_usable_score_result(*values[:3]))
        ):
            result.review_reason += ",stage2_no_verdict"
            return
    except OptionalBudgetHeld:
        if not keep_stage1:
            raise
        result.review_reason += ",stage2_budget_reserved"
        return
    except Exception:
        if not (keep_stage1 or result.retryable_no_verdict):
            raise
        logger.warning("[Score] Stage2 review unavailable; retaining Stage1", exc_info=True)
        result.review_reason += ",stage2_unavailable"
        return
    finally:
        result.score_latency_ms += int((time.time() - t0) * 1000)
    result.transport_unverdicted = bool(
        getattr(stage2_outcome, "transport_unverdicted", False)
    )
    result.retryable_no_verdict = bool(
        getattr(stage2_outcome, "retryable_no_verdict", False)
    )
    score, tag, logic, sentiment = values
    result.stage2_score = score
    result.selected_model = result.stage2_model
    result.score, result.tag, result.logic, result.sentiment = (
        score,
        tag,
        logic,
        sentiment,
    )
    if result.stage2_model == "fallback_local":
        result.score_path = "fallback_local"
        result.error_type = "llm_backends_exhausted"
        result.neutral_reason = ""
        result.original_model_score = None
    elif result.stage2_resolution:
        result.score_path = RESOLUTION_SCORE_PATHS[
            result.stage2_resolution
        ]["stage2"]
        result.error_type = ""
        result.neutral_reason = stage2_reason
        result.original_model_score = getattr(
            stage2_outcome, "original_model_score", None
        )
    else:
        result.score_path = "stage2"
        result.error_type = ""
        result.neutral_reason = ""
        result.original_model_score = None


def _annotate_entry_model_score(ctx, result, similar_info):
    non_substantive = result.score_path in NON_SUBSTANTIVE_SCORE_PATHS
    result.score_confidence = (
        0.0
        if non_substantive
        else min(1.0, max(0.0, abs(float(result.score) - ctx.pass_threshold) / 3.0))
    )
    if result.score < 0:
        result.score_path = "parse_error"
        result.error_type = "parse_error"
    if (
        not non_substantive
        and result.fast_pass_hint
        and result.score < result.fast_pass_hint["score"]
    ):
        result.logic = f"{result.logic}; FastPass候选:{result.fast_pass_hint['tag']}"
    if not non_substantive and similar_info and result.score < similar_info["score"]:
        result.logic = f"{result.logic}; 相似旧分:{similar_info['score']}"


@capture_article_score
def _score_entry_with_llm(
    ctx, result, scorer, raw_summary, prompt_text, few_shot_context, similar_info
):
    """Keep both stages inside the same exception boundary and retain partial evidence."""
    try:
        t0 = time.time()
        stage1_outcome = _score_stage_with_identity(
            scorer,
            "stage1",
            ctx.raw_title,
            raw_summary,
            prompt_text,
            ctx.cfg,
        )
        values, result.stage1_model, result.stage1_resolution, stage1_reason = (
            stage1_outcome
        )
        result.transport_unverdicted = bool(
            getattr(stage1_outcome, "transport_unverdicted", False)
        )
        result.retryable_no_verdict = bool(
            getattr(stage1_outcome, "retryable_no_verdict", False)
        )
        result.budget_retry_at = getattr(stage1_outcome, "budget_retry_at", None)
        result.score, result.tag, result.logic, result.sentiment = values
        result.stage1_score = result.score
        result.selected_model = result.stage1_model
        result.original_model_score = getattr(
            stage1_outcome, "original_model_score", None
        )
        if result.stage1_model == "fallback_local":
            result.score_path = "fallback_local"
            result.error_type = "llm_backends_exhausted"
            result.neutral_reason = ""
            result.original_model_score = None
        elif result.stage1_resolution:
            result.score_path = RESOLUTION_SCORE_PATHS[
                result.stage1_resolution
            ]["stage1"]
            result.neutral_reason = stage1_reason
        result.score_latency_ms = int((time.time() - t0) * 1000)
        reasons = _entry_stage2_reasons(ctx, result, similar_info)
        if reasons:
            _review_entry_score(
                ctx,
                result,
                scorer,
                raw_summary,
                prompt_text,
                few_shot_context,
                reasons,
            )
        _annotate_entry_model_score(ctx, result, similar_info)
    except ScoreFlightRetryable:
        raise
    except (ValueError, TypeError) as error:
        logger.warning("Scoring parsing error for '%s': %s", ctx.raw_title[:50], error)
        result.score, result.tag, result.logic, result.sentiment = (
            -1.0,
            "解析异常",
            "LLM输出格式无法解析",
            "⚖️",
        )
        result.score_path = "parse_error"
        result.error_type = "parse_error"
        result.transport_unverdicted = False
        result.retryable_no_verdict = False
    except Exception:
        logger.exception("Scoring failed for: %s", ctx.raw_title[:50])
        result.score, result.tag, result.logic, result.sentiment = (
            scorer._fallback_local_score(ctx.raw_title, ctx.cfg)
        )
        result.score_path = "fallback_local"
        result.error_type = "score_error"
        result.selected_model = "fallback_local"
        result.transport_unverdicted = False
        result.retryable_no_verdict = not ctx.cfg.get("local_scoring", {}).get("enabled", False)


def _entry_quality_repair_is_usable(ctx, result):
    if ctx.quality_repair and not _is_usable_quality_repair_result(
        score=result.score,
        tag=result.tag,
        logic=result.logic,
        score_path=result.score_path,
        error_type=result.error_type,
        model_name=result.selected_model,
        stage1_model=result.stage1_model,
        stage2_model=result.stage2_model,
        is_similarity_copy=False,
    ):
        logger.error(
            "[QualityRepair] Refusing non-model or unusable repair for %s "
            "(path=%s, error=%s, model=%s)",
            ctx.entry.link,
            result.score_path,
            result.error_type,
            result.selected_model,
        )
        return False
    return True



def _cache_write_meta(meta: dict) -> dict:
    """Drop display-only fidelity keys that set_cached_entry does not accept."""
    payload = dict(meta)
    payload.pop("score_fidelity", None)
    return payload


def _entry_score_metadata(ctx, result):
    # DB.log_llm_call owns the global attempts counter; non-substantive paths
    # do not enter the substantive score distribution.
    if result.score_path not in NON_SUBSTANTIVE_SCORE_PATHS:
        DB.record_score(result.score)
    direction = normalize_direction(
        result.sentiment, text=f"{ctx.raw_title} {result.logic}"
    )
    scored_at = int(time.time())
    explanation = build_score_explanation(
        raw_score=result.raw_score,
        score=result.score,
        score_path=result.score_path,
        score_threshold=ctx.pass_threshold,
        stage1_score=result.stage1_score,
        stage2_score=result.stage2_score,
        stage1_model=result.stage1_model,
        stage2_model=result.stage2_model,
        fast_pass_hint=result.fast_pass_hint,
    )
    fidelity_plain = format_score_fidelity_plain(
        score_fidelity_view(
            score=result.score,
            score_path=result.score_path,
            safe_neutral_reason=result.neutral_reason,
            raw_score=result.raw_score,
        )
    )
    meta = {
        "score_path": result.score_path,
        "prompt_key": ctx.prompt_name,
        "model_name": result.selected_model,
        "latency_ms": result.score_latency_ms,
        "error_type": result.error_type,
        "safe_neutral_reason": result.neutral_reason,
        "source_tier": _source_tier(ctx.cfg, ctx.feed_url),
        "strategy_version": ctx.strategy_version,
        "stage1_score": result.stage1_score,
        "stage1_model": result.stage1_model,
        "stage2_score": result.stage2_score,
        "stage2_model": result.stage2_model,
        "score_confidence": result.score_confidence,
        "review_reason": result.review_reason,
        "direction": direction,
        "score_explanation": explanation,
        "score_fidelity": fidelity_plain,
    }
    return meta, scored_at


def _entry_signal_snapshot(ctx, result, meta, scored_at, summary):
    snapshot = _build_backtest_signal_snapshot(
        entry=ctx.entry,
        raw_title=ctx.raw_title,
        score=result.score,
        tag=result.tag,
        logic=result.logic,
        summary=summary,
        direction=meta["direction"],
        score_path=result.score_path,
        score_confidence=result.score_confidence,
        strategy_version=ctx.strategy_version,
        feed_url=ctx.feed_url,
        scored_at=scored_at,
        cfg=ctx.cfg,
        content_capped=bool(getattr(result, "content_capped", False)),
        **_quality_snapshot_options(ctx),
    )
    snapshot.update(meta["score_explanation"])
    return snapshot


def _bind_entry_persisted_identity(entry, write_result, meta, signal_snapshot):
    event_id, event_version = _persisted_event_identity(entry, write_result)
    if event_id:
        meta.update({"event_id": event_id, "event_version": event_version})
        signal_snapshot.update(
            {
                "event_id": event_id,
                "event_version": event_version,
                "independence_key": event_id,
            }
        )
    persist_scoring_evidence(entry, signal_snapshot)


def _formatted_entry_score_title(ctx, result, meta):
    return (
        f"[⭐{result.score} {direction_emoji(meta['direction'])} {result.tag}] "
        f"{ctx.raw_title} 💡{result.logic}"
    )


def _persist_filtered_entry(ctx, result, meta, scored_at):
    summary = ctx.quality_repair_summary if ctx.quality_repair else ""
    snapshot = _entry_signal_snapshot(ctx, result, meta, scored_at, summary)
    natural_scoring.freeze_write({
        "kind": "filtered", "result": asdict(result), "meta": meta,
        "scored_at": scored_at, "snapshot": snapshot,
    })
    if result.transport_unverdicted and not ctx.quality_repair:
        pending = _remember_transport_write(ctx, result, meta, scored_at, snapshot)
        return _commit_transport_write(pending, ctx.entry)
    return _commit_filtered_entry(ctx, result, meta, scored_at, snapshot)


def _commit_filtered_entry(ctx, result, meta, scored_at, snapshot):
    summary = ctx.quality_repair_summary if ctx.quality_repair else ""
    summary = fidelity_summary_for_persist(
        score=result.score,
        score_path=result.score_path,
        safe_neutral_reason=result.neutral_reason,
        raw_score=result.raw_score,
        existing_summary=summary,
    )
    if ctx.quality_repair or ctx.cfg.get("cache_rejected_entries", True):
        formatted_title = _formatted_entry_score_title(ctx, result, meta)
        write_result = DB.set_cached_entry(
            ctx.entry.link,
            formatted_title,
            ctx.raw_title,
            result.score,
            result.tag,
            result.logic,
            summary,
            feed_url=ctx.feed_url,
            created_at=_entry_timestamp(ctx.entry),
            first_seen_at=_entry_first_seen(ctx.entry),
            backtest_signal=snapshot,
            publication_metadata=_publication_metadata_for_entry(ctx.entry, ctx.cfg),
            reader_url=getattr(ctx, "reader_url", ""),
            **_cache_write_meta(meta),
        )
    else:
        # Rejected-entry caching never controls retention of the long-lived
        # scored population needed for future monotonicity analysis.
        write_result = DB.store_backtest_signal(snapshot)
        try:
            DB.upsert_publication_metadata(
                ctx.entry.link, ctx.feed_url,
                publication_metadata=_publication_metadata_for_entry(ctx.entry, ctx.cfg),
            )
        except Exception:
            logger.warning("Failed to persist publication metadata for %s", ctx.entry.link)
    _bind_entry_persisted_identity(ctx.entry, write_result, meta, snapshot)
    _set_scoring_meta(ctx.entry, **meta)
    return None, "filtered"


def _summarize_scored_entry(ctx, result, scorer, raw_summary, fp_cfg):
    min_sum = float(ctx.cfg.get("summary_min_score", 0) or 0)
    # Repairs must reuse the quarantine transaction's frozen clean snapshot;
    # re-summarizing would violate its cache/ledger compare-and-swap contract.
    want_sum = (
        not ctx.quality_repair
        and bool(ctx.cfg.get("generate_summary", False))
        and (min_sum <= 0 or result.score + 1e-9 >= min_sum)
    )
    if result.used_fast_pass and fp_cfg.get("skip_summary", False):
        want_sum = False
    if ctx.quality_repair:
        return ctx.quality_repair_summary
    if want_sum:
        try:
            return scorer.summarize(ctx.raw_title, raw_summary, ctx.cfg)
        except (ValueError, TypeError) as error:
            logger.warning("Summarize parsing error: %s", error)
        except Exception:
            logger.exception("Summarize failed for: %s", ctx.raw_title[:50])
    return ""


def _persist_scored_entry(
    ctx, result, meta, scored_at, scorer, raw_summary, fp_cfg, notify_threshold
):
    summary = _summarize_scored_entry(ctx, result, scorer, raw_summary, fp_cfg)
    snapshot = _entry_signal_snapshot(ctx, result, meta, scored_at, summary)
    natural_scoring.freeze_write({
        "kind": "scored", "result": asdict(result), "meta": meta,
        "scored_at": scored_at, "snapshot": snapshot, "summary": summary,
        "notify_threshold": notify_threshold,
    })
    return _commit_scored_entry(
        ctx, result, meta, scored_at, snapshot, summary, notify_threshold,
    )


def _commit_scored_entry(ctx, result, meta, scored_at, snapshot, summary, notify_threshold):
    formatted_title = _formatted_entry_score_title(ctx, result, meta)
    write_result = DB.set_cached_entry(
        ctx.entry.link,
        formatted_title,
        ctx.raw_title,
        result.score,
        result.tag,
        result.logic,
        summary,
        feed_url=ctx.feed_url,
        created_at=_entry_timestamp(ctx.entry),
        first_seen_at=_entry_first_seen(ctx.entry),
        telegram_notice=prepare_telegram_notice(
            ctx.raw_title, ctx.entry.link, result.score, result.tag, result.logic, ctx.cfg, notify_threshold,
        ),
        backtest_signal=snapshot,
        publication_metadata=_publication_metadata_for_entry(ctx.entry, ctx.cfg),
        reader_url=getattr(ctx, "reader_url", ""),
        **_cache_write_meta(meta),
    )
    _bind_entry_persisted_identity(ctx.entry, write_result, meta, snapshot)
    ctx.entry.title = formatted_title
    ctx.entry.ai_summary = summary
    ctx.entry._raw_title = ctx.raw_title
    _set_scoring_meta(ctx.entry, **meta)
    if result.score >= notify_threshold:
        send_telegram_notification(
            ctx.raw_title,
            ctx.entry.link,
            result.score,
            result.tag,
            result.logic,
            ctx.cfg,
            notify_threshold,
            True,
        )
    if result.used_fast_pass:
        return ctx.entry, "fast_pass"
    return ctx.entry, "local_fast" if result.used_local_fast else "scored"


# One article link can arrive from several feeds in parallel webhook/refresh
# tasks.  The cache/ledger pre-checks below are deliberately read-only, so two
# concurrent tasks could both miss them, both call the model, and the slower
# writer would then (correctly) be rejected by the frozen ledger/cache guards.
# Serializing per link inside this process lets the second task observe the
# first task's committed result through the unchanged pre-checks instead.
_ENTRY_LINK_WAIT_SECONDS = 120.0
_entry_link_slots: Dict[str, list] = {}
_entry_link_slots_guard = threading.Lock()


@contextmanager
def _entry_link_single_flight(link: str, coordination_deadline: Optional[float] = None, *, wait=True):
    key = str(link or "").strip()
    if not key:
        yield
        return
    with _entry_link_slots_guard:
        slot = _entry_link_slots.get(key)
        if slot is None:
            slot = _entry_link_slots[key] = [threading.RLock(), 0]
        slot[1] += 1
    wait_seconds = _ENTRY_LINK_WAIT_SECONDS
    if coordination_deadline is not None:
        wait_seconds = min(
            wait_seconds, max(0.0, coordination_deadline - time.monotonic())
        )
    acquired = slot[0].acquire(timeout=wait_seconds if wait else 0)
    try:
        if wait and not acquired:
            raise ScoringTransportRetryable(
                key, 0, "score deferred: same-link wait timed out"
            )
        yield acquired
    finally:
        if acquired:
            slot[0].release()
        with _entry_link_slots_guard:
            slot[1] -= 1
            if slot[1] <= 0 and _entry_link_slots.get(key) is slot:
                del _entry_link_slots[key]


def _transport_retry_key(ctx):
    return (str(ctx.strategy_version or ""), str(getattr(ctx.entry, "link", "") or ""))


def _clear_transport_retry(ctx):
    with _transport_retry_lock:
        key = _transport_retry_key(ctx)
        _transport_retry_counts.pop(key, None)
        _transport_pending_writes.pop(key, None)


def _reserve_transport_retry_slot(ctx):
    """Never evict uncommitted work and accidentally grant it another budget."""
    key = _transport_retry_key(ctx)
    if natural_scoring.durable_attempt() is not None:
        with _transport_retry_lock:
            _transport_retry_counts.pop(key, None)
        return
    if ctx.quality_repair or not key[1]:
        return
    with _transport_retry_lock:
        if key not in _transport_retry_counts:
            if len(_transport_retry_counts) >= _TRANSPORT_RETRY_TRACKED_MAX:
                logger.warning("[Score] transport retry capacity full; deferring before scoring")
                raise ScoringTransportRetryable(key[1], 0)
            _transport_retry_counts[key] = _TransportRetry()


def _remember_transport_write(ctx, result, meta, scored_at, snapshot):
    key = _transport_retry_key(ctx)
    with _transport_retry_lock:
        pending = _transport_pending_writes.get(key)
        if pending is None:
            frozen_ctx = copy(ctx)
            frozen_ctx.entry = copy(ctx.entry)
            frozen_ctx.cfg = {"cache_rejected_entries": ctx.cfg.get("cache_rejected_entries", True)}
            frozen_ctx.source_summary = ""
            frozen_ctx.similarity_identity = None
            pending = _PendingTransportWrite(
                frozen_ctx, deepcopy(result), deepcopy(meta), scored_at, deepcopy(snapshot),
            )
            _transport_pending_writes[key] = pending
        return pending


def _commit_transport_write(pending, entry):
    snapshot, meta = deepcopy(pending.snapshot), deepcopy(pending.meta)
    # Preserve the scoring decision, but never backdate first availability to a
    # write that failed. A committed previous attempt exits through cache/ledger.
    snapshot["available_at"] = max(pending.scored_at, int(time.time()))
    outcome = _commit_filtered_entry(
        pending.ctx, pending.result, meta, pending.scored_at, snapshot,
    )
    _set_scoring_meta(entry, **meta)
    if meta.get("event_id"):
        _assign_event_identity(entry, meta["event_id"], meta["event_version"])
    _clear_transport_retry(pending.ctx)
    return outcome


def _resume_transport_write(ctx):
    with _transport_retry_lock:
        key = _transport_retry_key(ctx)
        retries = _transport_retry_counts.get(key)
        if retries and retries.terminal_write_pending:
            raise natural_scoring.ContinuationTerminalUnscored("exhausted")
        pending = _transport_pending_writes.get(key)
    return _commit_transport_write(pending, ctx.entry) if pending is not None else None


def _defer_unverdicted_safe_neutral(ctx, result) -> None:
    """Retry a missing verdict before writes. Only a semantic neutral can finalize."""
    key = _transport_retry_key(ctx)
    unverdicted = (
        (
            result.transport_unverdicted
            and result.score_path in NON_SUBSTANTIVE_SCORE_PATHS
        )
        or getattr(result, "retryable_no_verdict", False)
    ) and not ctx.quality_repair and bool(key[1])
    physical_attempts = get_news_processing_call_metadata().get("attempt_ordinal")
    if unverdicted and getattr(result, "budget_retry_at", None) and not physical_attempts:
        with _transport_retry_lock:
            previous = _transport_retry_counts.get(key, _TransportRetry()).attempts
            if not previous:
                _transport_retry_counts.pop(key, None)
        logger.info("[Score] deferred before dispatch budget_retry_at=%s", result.budget_retry_at)
        natural_scoring.defer_for_budget(result.budget_retry_at, previous)
    if unverdicted:
        # Circuit-open calls and shared no-verdict results keep the normal round bound.
        natural_scoring.reserve_admitted_round()
    persisted_attempt = natural_scoring.durable_attempt()
    if persisted_attempt is not None:
        if unverdicted and persisted_attempt <= TRANSPORT_RETRY_MAX:
            raise ScoringTransportRetryable(key[1], persisted_attempt)
        if unverdicted and result.retryable_no_verdict:
            natural_scoring.exhaust_without_verdict()
        return
    with _transport_retry_lock:
        if not unverdicted:
            _transport_retry_counts.pop(key, None)
            return
        if key not in _transport_retry_counts and len(_transport_retry_counts) >= _TRANSPORT_RETRY_TRACKED_MAX:
            raise ScoringTransportRetryable(key[1], 0)
        retries = _transport_retry_counts.setdefault(key, _TransportRetry())
        retries.attempts = attempt = min(retries.attempts + 1, TRANSPORT_RETRY_MAX + 1)
        retries.only_local_failures &= (
            getattr(result, "error_type", "") == "score_error" and physical_attempts == 0
        )
        if attempt > TRANSPORT_RETRY_MAX:
            if result.retryable_no_verdict:
                if retries.only_local_failures:
                    raise natural_scoring.ContinuationTerminalUnscored("local_unavailable")
                raise natural_scoring.ContinuationTerminalUnscored("exhausted")
            logger.warning(
                "[Score] no-verdict scoring retries exhausted; persisting as final"
            )
            return
    raise ScoringTransportRetryable(key[1], attempt)


def _observe_entry_outcome(cfg, entry, feed_url, outcome):
    try:
        overflow_reconciliation.observe_outcome(
            str(cfg.get("scoring_strategy_version") or ""),
            getattr(entry, "link", ""), outcome[1], feed_url=feed_url,
        )
    except Exception:
        logger.warning("[OverflowReconciliation] entry outcome not tracked")


def _entry_reader_url(entry) -> str:
    for attr in ("_reader_url", "reader_url"):
        value = getattr(entry, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    if isinstance(entry, dict):
        for key in ("_reader_url", "reader_url"):
            value = entry.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _entry_reader_identity(entry) -> tuple[str, str, bool]:
    """Return (processing_link, reader_link, mutated_processing_link).

    Durable webhook tasks carry the bounded internal link plus a separate
    reader_url. Direct callers may hand a complete canonical URL longer than
    the internal bound; it is mapped to the same bounded identity for storage
    while the original target stays available to the returned reading entry.
    """
    link = str(getattr(entry, "link", "") or "").strip()
    explicit = _entry_reader_url(entry)
    if explicit:
        return link, explicit, False
    if MAX_ARTICLE_LINK_CHARS < len(link) <= MAX_READER_URL_CHARS:
        try:
            if canonical_article_url(link) == link:
                internal = bound_identity_url(link, MAX_ARTICLE_LINK_CHARS)
                if internal and internal != link:
                    return internal, link, True
        except Exception:
            pass
    return link, "", False


def _restore_reader_outcome(outcome, reader_link: str):
    if reader_link and isinstance(outcome, tuple) and outcome and outcome[0] is not None:
        try:
            outcome[0].link = reader_link
        except Exception:
            pass
    return outcome


def process_entry(
    entry,
    recent_entries: list,
    prompt_text: str,
    cfg: dict,
    scorer: Optional[Scorer] = None,
    *,
    few_shot_context: str = "",
    link_cache: Optional[Dict[str, tuple]] = None,
    feed_url: str = "",
    notify_threshold: Optional[float] = None,
    similarity_identity=None,
    persist_deferred: bool = False,
    coordination_deadline: Optional[float] = None,
) -> Tuple[Optional[Any], str]:
    """Process one RSS item through ordered phases, preserving each early exit."""
    few_shot_context = _validate_entry_feedback_context(cfg, few_shot_context)
    coordination_deadline = bounded_coordination_deadline(coordination_deadline)
    original_link = str(getattr(entry, "link", "") or "")
    internal_link, reader_link, mutated_link = _entry_reader_identity(entry)
    if mutated_link:
        entry.link = internal_link
    if reader_link:
        try:
            entry._reader_url = reader_link
        except Exception:
            pass

    def run(original, prompt, source, context):
        threshold = notify_threshold
        if natural_scoring.bound_feed():
            threshold = DB.get_feed_thresholds(cfg, source)["notify"]
        return _traced_process_entry(
            original, recent_entries, prompt, cfg, scorer,
            few_shot_context=context, link_cache=link_cache, feed_url=source,
            notify_threshold=threshold, similarity_identity=similarity_identity,
        )

    try:
        # Keep every precheck and the journal capture inside the same-link lock.
        with _entry_link_single_flight(
            getattr(entry, "link", ""), coordination_deadline
        ), coordination_deadline_scope(coordination_deadline):
            outcome = natural_scoring.run_with_continuation(
                entry, prompt_text, cfg, DB.canonical_feed_url(cfg, feed_url),
                few_shot_context, run, capture=persist_deferred,
            )
            _observe_entry_outcome(cfg, entry, feed_url, outcome)
            return _restore_reader_outcome(outcome, reader_link)
    except ScoringTransportRetryable as exc:
        # Only the link-lock acquisition reaches this boundary. Scoring and
        # flight retryables are converted by _traced_process_entry above.
        logger.info("[Score] entry deferred before any write: %s", exc)
        if not persist_deferred:
            return None, SCORE_DEFERRED_REASON

        attempt = exc.attempt

        def defer_without_scoring(original, prompt, source, context):
            natural_scoring.note_deferred_attempt(attempt)
            return None, SCORE_DEFERRED_REASON

        outcome = natural_scoring.run_with_continuation(
            entry, prompt_text, cfg, DB.canonical_feed_url(cfg, feed_url),
            few_shot_context, defer_without_scoring, capture=True,
        )
        _observe_entry_outcome(cfg, entry, feed_url, outcome)
        return _restore_reader_outcome(outcome, reader_link)
    finally:
        if mutated_link:
            try:
                entry.link = original_link
            except Exception:
                pass


def _record_terminal_outcome(strategy, link, cause):
    key = (strategy, link)
    status = "stored"
    if strategy and cause == "exhausted" and natural_scoring.durable_attempt() is None:
        try:
            status = natural_scoring.store.record_exhaustion(strategy, link)
        except OSError:
            status = "unavailable"
    with _transport_retry_lock:
        if status in {"full", "unavailable"}:
            # Retry the marker write before another dispatch can use this identity.
            _transport_retry_counts[key].terminal_write_pending = True
            natural_scoring.note_deferred_attempt(TRANSPORT_RETRY_MAX + 1)
            return None, SCORE_DEFERRED_REASON
        _transport_retry_counts.pop(key, None)
        _transport_pending_writes.pop(key, None)
    return None, SCORE_DEFERRED_REASON if status == "active" else SCORE_TERMINAL_UNSCORED_REASON


def _traced_process_entry(entry, recent_entries, prompt_text, cfg, scorer, **kwargs):
    with trace_news_processing(entry, cfg, kwargs["feed_url"]) as trace:
        try:
            outcome = _process_entry_phases(
                entry, recent_entries, prompt_text, cfg, scorer, **kwargs,
            )
        except (ScoringTransportRetryable, ScoreFlightRetryable) as exc:
            natural_scoring.reserve_admitted_round()
            natural_scoring.note_deferred_attempt(exc.attempt)
            logger.info("[Score] entry deferred before any write: %s", exc)
            outcome = None, SCORE_DEFERRED_REASON
        except natural_scoring.ContinuationDeferred:
            outcome = None, SCORE_DEFERRED_REASON
        except natural_scoring.ContinuationTerminalUnscored as exc:
            outcome = _record_terminal_outcome(
                str(cfg.get("scoring_strategy_version") or ""), str(entry.link or ""), str(exc)
            )
        except natural_scoring.CommittedVerdictUnavailable as exc:
            natural_scoring.note_missing_verdict_reason(exc.reason)
            if natural_scoring.missing_verdict_error_needed(entry.link, cfg.get("scoring_strategy_version")):
                trace["error_type"] = type(exc).__name__
            else:
                trace["skip_record"] = True
            logger.warning("[Score] frozen verdict title unavailable (%s); entry isolated", exc.reason)
            outcome = None, SCORE_MISSING_VERDICT_REASON
        trace["result"] = outcome
        return outcome


def _process_entry_phases(
    entry,
    recent_entries: list,
    prompt_text: str,
    cfg: dict,
    scorer: Optional[Scorer],
    *,
    few_shot_context: str,
    link_cache: Optional[Dict[str, tuple]],
    feed_url: str,
    notify_threshold: Optional[float],
    similarity_identity=None,
) -> Tuple[Optional[Any], str]:
    few_shot_context = _validate_entry_feedback_context(cfg, few_shot_context)
    # Persist one canonical identity across polling URLs and pre-rewrite URLs.
    feed_url = DB.canonical_feed_url(cfg, feed_url)
    raw_title, source_summary, reason = _normalize_entry_source(entry, cfg)
    if reason:
        if reason == "blacklist":
            _record_terminal_decision(entry, cfg, feed_url, reason, raw_title)
        natural_scoring.before_source_rejection()
        return None, reason
    ctx = _EntryContext(
        entry=entry,
        cfg=cfg,
        feed_url=feed_url,
        raw_title=raw_title,
        source_summary=source_summary,
        pass_threshold=_pass_threshold_for_feed(cfg, feed_url),
        strategy_version=str(cfg.get("scoring_strategy_version", "")),
        # Persisted prompt_key names the text this call hands to the model.
        prompt_name=prompt_name_for_body(prompt_text, feed_url, cfg),
        similarity_identity=similarity_identity,
        reader_url=_entry_reader_url(entry),
    )
    cached_result = _process_entry_cache(ctx, link_cache)
    if cached_result is not None:
        mark_news_processing_reuse("cache")
        _clear_transport_retry(ctx)
        return cached_result
    reused = _reuse_committed_verdict(ctx)
    if reused is not None:
        return reused
    try:
        natural_scoring.before_uncommitted_work()
    except (natural_scoring.ContinuationDeferred, natural_scoring.ContinuationTerminalUnscored):
        _clear_transport_retry(ctx)
        raise
    pending_result = _resume_transport_write(ctx)
    if pending_result is not None:
        return pending_result
    pending_result = _resume_natural_write(ctx)
    if pending_result is not None:
        return pending_result
    similar_info, similar_result = _process_entry_similarity(
        ctx, recent_entries, notify_threshold
    )
    if similar_result is not None:
        if similar_result[1] == "similarity":
            mark_news_processing_reuse("similarity")
            _clear_transport_retry(ctx)
        return similar_result
    raw_summary = (
        ctx.quality_repair_summary if ctx.quality_repair else ctx.source_summary
    )
    if raw_summary and ("<" in raw_summary and ">" in raw_summary):
        raw_summary = clean_html(raw_summary)
    scorer = scorer or Scorer()
    fp_cfg = cfg.get("fast_pass", {})
    result = _match_entry_scoring_rules(ctx)
    if not result.used_local_fast and not result.used_fast_pass:
        _reserve_transport_retry_slot(ctx)
        natural_scoring.before_score(cfg)
        _score_entry_with_llm(
            ctx,
            result,
            scorer,
            raw_summary,
            prompt_text,
            few_shot_context,
            similar_info,
        )
    _defer_unverdicted_safe_neutral(ctx, result)
    non_substantive = result.score_path in NON_SUBSTANTIVE_SCORE_PATHS
    if non_substantive and result.original_model_score is not None:
        result.raw_score = float(result.original_model_score)
    else:
        result.raw_score = result.score
    result.score, result.tag, result.logic, result.content_capped = _apply_score_adjustments(
        result.score,
        result.tag,
        result.logic,
        cfg,
        feed_url,
        ctx.raw_title,
        non_substantive,
        raw_summary,
    )
    if not _entry_quality_repair_is_usable(ctx, result):
        return None, "quality_quarantine"
    effective_notify = _effective_notify_threshold(
        cfg, feed_url, notify_threshold, ctx.raw_title
    )
    meta, scored_at = _entry_score_metadata(ctx, result)
    if non_substantive or result.score < ctx.pass_threshold or is_explicitly_irrelevant(result.tag, result.logic):
        return _persist_filtered_entry(ctx, result, meta, scored_at)
    return _persist_scored_entry(
        ctx,
        result,
        meta,
        scored_at,
        scorer,
        raw_summary,
        fp_cfg,
        effective_notify,
    )


def _resume_natural_write(ctx):
    pending = natural_scoring.pending_write()
    if pending is None:
        return None
    result = _EntryScore(**pending["result"])
    meta, snapshot = deepcopy(pending["meta"]), deepcopy(pending["snapshot"])
    scored_at = pending["scored_at"]
    snapshot["available_at"] = max(scored_at, int(time.time()))
    # A pending write may have been frozen before irrelevance became a veto.
    irrelevant = is_explicitly_irrelevant(result.tag, result.logic)
    if irrelevant:
        snapshot["selected"] = False
    if pending["kind"] == "filtered" or irrelevant:
        outcome = _commit_filtered_entry(ctx, result, meta, scored_at, snapshot)
    else:
        outcome = _commit_scored_entry(
            ctx, result, meta, scored_at, snapshot, pending["summary"],
            pending["notify_threshold"],
        )
    _clear_transport_retry(ctx)
    return outcome


def _reuse_committed_verdict(ctx):
    """Reuse an already frozen strategy decision, or return None to continue.

    Cache expiry does not authorize a second score for an already frozen
    strategy. Only explicitly authorized quality replay bypasses this exit.
    """
    if ctx.quality_repair or not ctx.strategy_version:
        return None
    verdict = DB.get_latest_signal_verdict(ctx.entry.link, ctx.strategy_version)
    if verdict is None:
        return None
    mark_news_processing_reuse("ledger")
    _clear_transport_retry(ctx)
    outcome = _ledger_verdict_outcome(ctx, verdict)
    if outcome[1] == "missing_cached_verdict":
        reason = _ledger_missing_reason(verdict)
        if reason in _TITLE_BINDING_MISSING_REASONS:
            raise natural_scoring.CommittedVerdictUnavailable(reason)
        # An unreadable score/path stays an ordinary error: it is not a
        # deterministic title-binding failure and must not be isolated as one.
        raise ValueError("committed score lacks a verifiable verdict")
    return outcome


def _validated_feed_entries(feed) -> list:
    """Return usable entries or reject an unrecognizable/malformed empty feed."""
    raw_entries = list(getattr(feed, "entries", None) or [])
    valid_entries = [
        entry
        for entry in raw_entries
        if (entry.get("title") or "").strip()
        and (entry.get("link") or "").strip()
    ]
    # feedparser reports malformed input through ``bozo`` instead of raising.
    # A CDN/SSO HTML error page can otherwise look like a valid empty feed and
    # incorrectly advance source freshness. Preserve tolerant parsing when at
    # least one usable entry survived, and allow genuinely empty feeds only
    # when RSS/Atom metadata is recognizable.
    bozo = bool(getattr(feed, "bozo", False))
    feed_metadata = getattr(feed, "feed", None) or {}
    feed_version = str(getattr(feed, "version", "") or "").strip()
    if not valid_entries and (bozo or (not feed_metadata and not feed_version)):
        detail = str(getattr(feed, "bozo_exception", "invalid feed document"))
        raise ValueError(detail.replace("\n", " ")[:100])
    return valid_entries


def _feed_entry_accounting(feed):
    """Return usable entries plus source-level counts, including malformed rows."""
    raw_entries = list(getattr(feed, "entries", None) or [])
    valid_entries = _validated_feed_entries(feed)
    return valid_entries, {
        "source_entries": len(raw_entries),
        "usable_entries": len(valid_entries),
        "source_invalid": max(0, len(raw_entries) - len(valid_entries)),
    }


def _new_feed_stats() -> dict:
    return {
        "total": 0, "passed": 0, "cache_hits": 0,
        "similarity_hits": 0, "blacklist_hits": 0,
        "fast_pass_hits": 0, "api_calls": 0, "entry_errors": 0,
        "duration_ms": 0, "score_deferred": 0, "score_terminal_unscored": 0,
        "missing_cached_verdict": 0, "head_entries": 0,
        "rss_overflow_unique_entries": 0, "rss_overflow_duplicate_entries": 0,
        "rss_overflow_admitted_pending": 0, "rss_overflow_staged": 0,
        "rss_overflow_errors": 0,
        "rss_overflow_unadmitted_reasons": {},
        "source_unrecognized": 0, "source_invalid": 0,
        "source_entries": 0, "usable_entries": 0, "link_outcomes": {},
    }


def feed_processing_complete(stats: dict, error=None) -> bool:
    """A pending score or missing publisher item cannot populate a full cache."""
    return not (
        error or stats.get("entry_errors", 0)
        or stats.get("score_deferred", 0) or stats.get("source_unrecognized", 0)
        or stats.get("source_invalid", 0)
        or stats.get("score_terminal_unscored", 0) or stats.get("rss_overflow_pending", 0)
    )


def _feed_health_warning(stats, entry_count, error):
    warnings = []
    if stats["entry_errors"]:
        detail = error or (
            "committed verdict unavailable" if stats.get("missing_cached_verdict") else "unknown error"
        )
        warnings.append((
            f"部分条目处理失败: {stats['entry_errors']}/{entry_count}; {detail}"
        )[:300])
    if stats["source_unrecognized"]:
        warnings.append(f"来源内容缺口: {stats['source_unrecognized']}条未识别")
    if stats.get("source_invalid", 0):
        warnings.append(
            f"来源条目异常: {stats['source_invalid']}条缺标题或链接，未进入评分"
        )
    if stats.get("rss_overflow_pending"):
        warnings.append(f"RSS 超出本轮上限: {stats['rss_overflow_pending']}条待处理"
                        f"，其中{stats['rss_overflow_unadmitted']}条尚未入队")
    if stats["score_deferred"]:
        warnings.append(f"待评分: {stats['score_deferred']}条，其中{stats.get('score_deferred_unadmitted', 0)}条尚未确认入队，未计入过滤")
    if stats.get("score_terminal_unscored", 0):
        warnings.append(f"终止未评分: {stats['score_terminal_unscored']}条，不再续作，未计入过滤")
    if stats.get("missing_cached_verdict", 0):
        warnings.append(
            f"缺结论隔离: {stats['missing_cached_verdict']}条，未计入过滤或完成，不自动重评"
        )
    return "; ".join(warnings)[:500] or None


def _unfinished_score_stat(reason):
    return {
        SCORE_DEFERRED_REASON: "score_deferred",
        SCORE_TERMINAL_UNSCORED_REASON: "score_terminal_unscored",
    }.get(reason)


def _plan_feed_batch(valid_entries, target_url, cfg, stats):
    me_global = int(cfg.get("max_entries", 15) or 15)
    me_cap = max_entries_for_feed_url(target_url, cfg)
    max_entries = me_cap if me_cap is not None else me_global
    try:
        repair_limit = int(cfg.get("metadata_repair_max_entries", 100) or 100)
    except (TypeError, ValueError):
        repair_limit = 100
    repair_limit = max(max_entries, min(300, max(1, repair_limit)))
    link_cache = _repair_cached_feed_origins(
        valid_entries[:repair_limit], target_url, cfg
    )
    entries = valid_entries[:max_entries]
    seen = {e["link"] for e in entries}
    tail = []
    stats["head_entries"] = len(entries)
    stats["rss_overflow_seen"] = len(valid_entries) - len(entries)
    for item in valid_entries[max_entries:]:
        if item["link"] not in seen:
            seen.add(item["link"])
            tail.append(item)
    stats["rss_overflow_unique_entries"] = len(tail)
    stats["rss_overflow_duplicate_entries"] = max(0, stats["rss_overflow_seen"] - len(tail))
    return entries, link_cache, tail


def _feed_overflow_outcome(item, prompt, cfg, source, capture):
    """Apply the same admission and final reread to a single overflow item."""
    return _resolve_feed_overflow([item], prompt, cfg, source, capture)[item["link"]]


def _admit_feed_overflow(cfg, submissions):
    """Share the scorer's link guard and transfer spent rounds before journal admission."""
    strategy = str(cfg.get("scoring_strategy_version") or "")
    ready = {}
    with ExitStack() as guards:
        for link, payload in submissions.items():
            # Never wait on an executing scorer or hold a journal lock here.
            # A busy identity stays unadmitted until the post-admission reread.
            if guards.enter_context(_entry_link_single_flight(link, wait=False)):
                ready[link] = payload
        if not ready:
            return {}, {}
        with _transport_retry_lock:
            attempts = {
                link: _transport_retry_counts.get((strategy, link), _TransportRetry()).attempts
                for link in ready
            }
        details = {}
        states = natural_scoring.admit_overflow(
            cfg, ready, initial_attempts=attempts, details=details,
        )
        return states, details


def _sqlite_retryable_busy(exc) -> bool:
    """Only SQLite busy/locked is a transient local write/read deferral."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if type(code) is int and (code & 0xFF) in (5, 6):
        return True
    text = str(exc or "").lower()
    return "database is locked" in text or "database is busy" in text or "sqlite_busy" in text


def _stage_failed_overflow(item, prompt, cfg, source, capture, detail):
    if not capture:
        return detail
    staged = natural_scoring.stage_overflow_input(
        cfg, item, prompt, source, str(cfg.get("_few_shot_context") or ""),
        detail=detail,
    )
    if staged in {"stored", "duplicate"}:
        return detail
    return f"staging_{staged}"


def _resolve_feed_overflow(tail, prompt, cfg, source, capture, *, reason_details=None):
    """Keep database reads outside the journal's batched admission lock."""
    outcomes, submissions, unresolved, details = {}, {}, [], {}
    for item in tail:
        try:
            result, reason = _reuse_feed_tail_entry(item, cfg, source)
            if reason != "rss_overflow":
                outcomes[item["link"]] = (result, reason)
                continue
            _, _, rejected = _normalize_entry_source(copy(item), cfg)
            state = natural_scoring.overflow_state(
                item, prompt, cfg, source, str(cfg.get("_few_shot_context") or ""),
                capture=capture, source_rejection=rejected, submissions=submissions,
                details=details,
            )
            if not capture and state == "pending":
                state = "source_limit"
                details[item["link"]] = "source_limit"
            unresolved.append((item, state, rejected))
        except Exception as exc:
            if _sqlite_retryable_busy(exc):
                logger.warning("[Overflow] entry read busy (%s); deferred", type(exc).__name__)
                details[item["link"]] = _stage_failed_overflow(
                    item, prompt, cfg, source, capture, "storage_busy",
                )
                outcomes[item["link"]] = (None, "unadmitted")
            else:
                logger.exception("Overflow entry read failed")
                outcomes[item["link"]] = (None, "overflow_error")

    admitted, admission_details = (
        _admit_feed_overflow(cfg, submissions) if submissions else ({}, {})
    )
    # A scorer can commit independently between the first read and admission.
    for item, state, rejected in unresolved:
        try:
            result, reason = _reuse_feed_tail_entry(item, cfg, source)
            if reason == "rss_overflow":
                reason = admitted.get(item["link"], state)
                if reason == "completed":
                    reason = rejected or "missing_cached_verdict"
                elif reason == "source_limit":
                    reason = "unadmitted"
            outcomes[item["link"]] = (result, reason)
        except Exception as exc:
            if _sqlite_retryable_busy(exc):
                logger.warning("[Overflow] verdict recheck busy (%s); deferred", type(exc).__name__)
                details[item["link"]] = _stage_failed_overflow(
                    item, prompt, cfg, source, capture, "storage_busy",
                )
                outcomes[item["link"]] = (None, "unadmitted")
            else:
                logger.exception("Overflow verdict recheck failed")
                outcomes[item["link"]] = (None, "overflow_error")
    strategy = str(cfg.get("scoring_strategy_version") or "")
    for item in tail:
        result, reason = outcomes[item["link"]]
        if capture and reason == "blacklist":
            # Resolve pending jobs and concurrent verdicts first. A tail hit must
            # leave the same durable observation as a hit in the head batch.
            try:
                _record_terminal_decision(item, cfg, source, reason, plain_text_from_markup(item.title))
            except Exception:
                logger.exception("Could not persist overflow blacklist decision")
                outcomes[item["link"]] = (None, "overflow_error")
                continue
        if reason == "unadmitted":
            detail = details.get(item["link"]) or admission_details.get(item["link"]) or "unknown"
            code = overflow_reconciliation.reason_code("overflow", detail)
            if reason_details is not None:
                reason_details[item["link"]] = code
            overflow_reconciliation.record_unadmitted(strategy, item["link"], source, code)
        elif reason == "overflow_error":
            continue
        else:
            if reason == "missing_cached_verdict" and capture:
                natural_scoring.isolate_tail_missing_verdict(
                    cfg, item["link"], "unverifiable_verdict",
                )
            overflow_reconciliation.observe_outcome(strategy, item["link"], reason, feed_url=source)
    if capture:
        for link, (_, reason) in outcomes.items():
            if reason in ("cache", "filtered", "similarity", "quality_quarantine"):
                natural_scoring.finish_unattempted_overflow(cfg, link)
    return outcomes


def _record_feed_overflow(tail, prompt, cfg, target_url, stats, passed_entries, scores, *, capture):
    """Resolve every tail item after the capped batch, without model calls."""
    stats.update(rss_overflow_pending=0, rss_overflow_unadmitted=0, rss_overflow_errors=0)
    if not tail:
        return
    source = DB.canonical_feed_url(cfg, target_url)
    reason_details = {}
    outcomes = _resolve_feed_overflow(
        tail, prompt, cfg, source, capture, reason_details=reason_details,
    )
    unadmitted_reasons = stats.setdefault("rss_overflow_unadmitted_reasons", {})
    for item in tail:
        result, reason = outcomes[item["link"]]
        stats["link_outcomes"][str(item.get("link") or "")] = reason
        if reason in natural_scoring.store.ACTIVE_STATES or reason == "unadmitted":
            stats["rss_overflow_pending"] += 1
            if reason == "unadmitted":
                code = reason_details.get(item["link"]) or overflow_reconciliation.reason_code(
                    "overflow", "unknown",
                )
                unadmitted_reasons[code] = unadmitted_reasons.get(code, 0) + 1
            stats["rss_overflow_unadmitted"] += int(reason == "unadmitted")
            stats["rss_overflow_admitted_pending"] += int(reason != "unadmitted")
            if natural_scoring.staged_state(cfg, item["link"]) == "staged":
                stats["rss_overflow_staged"] += 1
            continue
        stats["total"] += 1
        if reason == "overflow_error":
            stats["entry_errors"] += 1
            stats["rss_overflow_errors"] += 1
        elif reason in natural_scoring.store.TERMINAL_STATES:
            stats["score_terminal_unscored"] += 1
        else:
            _feed_result_stats(reason, result, stats, passed_entries, scores)


def _reuse_feed_tail_entry(entry, cfg, feed_url):
    """Read the committed verdict after the head finishes, without scoring."""
    cached = DB.get_cached_entry(entry["link"])
    strategy = str(cfg.get("scoring_strategy_version") or "")
    if cached is None or len(cached) <= 7 or cached[7] != strategy:
        verdict = DB.get_latest_signal_verdict(entry["link"], strategy)
        if verdict is None:
            return None, "rss_overflow"
        raw_title, summary, reason = _normalize_entry_source(entry, cfg)
        if reason:
            return None, reason
        ctx = _EntryContext(
            entry=entry, cfg=cfg,
            feed_url=DB.canonical_feed_url(cfg, feed_url),
            raw_title=raw_title, source_summary=summary,
            pass_threshold=_pass_threshold_for_feed(cfg, feed_url),
            strategy_version=strategy, prompt_name="",
            reader_url=_entry_reader_url(entry),
        )
        outcome = _ledger_verdict_outcome(ctx, verdict)
        if outcome[1] == SCORE_MISSING_VERDICT_REASON:
            logger.warning("[Score] frozen verdict missing (%s); overflow isolated", _ledger_missing_reason(verdict))
        return outcome
    raw_title, summary, reason = _normalize_entry_source(entry, cfg)
    if reason:
        return None, reason
    meta = _cached_entry_scoring_meta(entry, cached, strategy)
    if meta["score_path"] == "quality_quarantine":
        return None, "quality_quarantine"
    ctx = _EntryContext(
        entry=entry, cfg=cfg, feed_url=DB.canonical_feed_url(cfg, feed_url),
        raw_title=raw_title, source_summary=summary, pass_threshold=_pass_threshold_for_feed(cfg, feed_url),
        strategy_version=strategy, prompt_name="",
        reader_url=_entry_reader_url(entry),
    )
    return _reuse_cached_entry(ctx, cached, meta)


def _finish_head_deferral(cfg, link, target_url, stats):
    unadmitted = natural_scoring.record_head_unadmitted(
        cfg, link, DB.canonical_feed_url(cfg, target_url),
    )
    if unadmitted:
        stats["score_deferred_unadmitted"] = stats.get("score_deferred_unadmitted", 0) + 1
    return unadmitted


def _note_entry_error(stats, entry):
    stats["entry_errors"] += 1
    stats["link_outcomes"][str(entry.get("link") or "")] = "entry_error"


def _record_feed_entry_result(
    cfg, entry, reason, result_entry, stats, passed_entries, scores,
    target_url, persist_deferred,
):
    _feed_result_stats(reason, result_entry, stats, passed_entries, scores)
    outcome = reason
    if reason == SCORE_DEFERRED_REASON and persist_deferred:
        if _finish_head_deferral(cfg, entry["link"], target_url, stats):
            outcome = "unadmitted"
    stats["link_outcomes"][str(entry.get("link") or "")] = outcome


def _feed_result_stats(reason, result_entry, stats, passed_entries, scores):
    if unfinished := _unfinished_score_stat(reason):
        stats[unfinished] += 1
    elif reason == "missing_cached_verdict":
        stats["entry_errors"] += 1
        stats["missing_cached_verdict"] = stats.get("missing_cached_verdict", 0) + 1
    elif reason == "blacklist":
        stats["blacklist_hits"] += 1
    elif reason == "similarity":
        stats["similarity_hits"] += 1
    elif reason in ("cache", "scored", "local_fast", "fast_pass"):
        stats["cache_hits"] += int(reason == "cache")
        stats["fast_pass_hits"] += int(reason == "fast_pass")
        passed_entries.append(result_entry)
        scores.append(0 if reason == "cache" else extract_score_from_title(result_entry.title))


def _distinct_feed_results(passed_entries):
    best = {}
    for entry in passed_entries:
        title = clean_title_for_compare(entry.title)
        score = extract_score_from_title(entry.title)
        if title not in best or score > best[title][0]:
            best[title] = (score, entry)
    return [entry for _, entry in best.values()]


def _load_feed_document(
    target_url, feed_name, cfg, stats, *, preloaded_xml=None, publication_metadata=None,
):
    """Fetch and parse one feed, keeping fetch and XML errors distinct."""
    if preloaded_xml is not None:
        return _load_preloaded_feed(preloaded_xml, publication_metadata, stats)
    from utils.scrapling_profiles import is_scrapling_url
    if is_scrapling_url(cfg, target_url):
        return None, None, "scrapling source requires worker", 0
    rss_start = time.time()
    attempts = max(1, int(cfg.get("rss_max_fetch_attempts", 3) or 1))
    try:
        raw = _load_feed_bytes(target_url, cfg, cfg.get("rss_timeout", 10), attempts)
    except Exception as e:
        fetch_failure = (
            getattr(e, "ai_filter_fetch_diag", None) is not None
            or isinstance(e, (TimeoutError, HTTPError, URLError, OSError, PermissionError))
        )
        if fetch_failure:
            error_msg = _format_fetch_error(e)
            logger.warning("Feed fetch failed [%s]: %s", feed_name, error_msg)
        else:
            error_msg = f"RSS解析失败: {str(e)[:100]}"
            logger.warning("Feed parse failed [%s]: %s", feed_name, error_msg)
        DB.update_feed_health(target_url, feed_name, 0, False, 0, 0, None, error_msg)
        return None, None, error_msg, 0
    try:
        feed = feedparser.parse(raw)
        valid_entries, entry_counts = _feed_entry_accounting(feed)
        stats.update(entry_counts)
        from services.publisher_feeds import publisher_source_coverage

        stats.update(publisher_source_coverage(feed))
        rss_duration = int((time.time() - rss_start) * 1000)
        return feed, valid_entries, None, rss_duration
    except Exception as e:
        error_msg = f"RSS解析失败: {str(e)[:100]}"
        logger.warning("Feed parse failed [%s]: %s", feed_name, error_msg)
        DB.update_feed_health(target_url, feed_name, 0, False, 0, 0, None, error_msg)
        return None, None, error_msg, 0


def _load_preloaded_feed(preloaded_xml, publication_metadata, stats):
    """Parse durable worker handoff XML and attach its exact date precision."""
    try:
        if not isinstance(preloaded_xml, (bytes, bytearray)):
            raise ValueError("invalid handoff payload")
        raw = bytes(preloaded_xml)
        if len(raw) > 2 * 1024 * 1024:
            raise ValueError("handoff payload too large")
        feed = feedparser.parse(raw)
        if getattr(feed, "bozo", False):
            raise ValueError("invalid handoff XML")
        valid_entries, entry_counts = _feed_entry_accounting(feed)
        stats.update(entry_counts)
        if not valid_entries:
            raise ValueError("empty handoff XML")
        if not isinstance(publication_metadata, dict):
            raise ValueError("handoff metadata missing")
        for entry in valid_entries:
            link = str(entry.get("link") or "")
            meta = publication_metadata.get(link)
            if not isinstance(meta, dict):
                raise ValueError("handoff metadata missing")
            _attach_publication_metadata(entry, meta)
        return feed, valid_entries, None, 0
    except ValueError as exc:
        return None, None, f"RSS解析失败: {str(exc)[:100]}", 0
    except Exception as exc:
        return None, None, f"RSS解析失败: {str(exc)[:100]}", 0


def _scrapling_process_rejection(target_url, cfg, preloaded_xml):
    """Fail closed before any fetch/cache/DB action for misrouted Scrapling work."""
    from utils import scrapling_profiles as profiles
    scrapling = profiles.is_scrapling_url(cfg, target_url)
    if scrapling and preloaded_xml is None:
        return "scrapling source requires worker"
    if preloaded_xml is not None and not scrapling:
        return "scrapling source rejected"
    if not scrapling:
        return None
    try:
        profiles.validate_scrapling_config(cfg)
        matches = [
            feed for feed in (cfg.get("feeds") or [])
            if isinstance(feed, dict) and feed.get("url") == target_url
            and profiles.is_scrapling_feed_config(feed)
        ]
        if len(matches) != 1:
            raise ValueError("source mismatch")
        profiles.validate_scrapling_feed(matches[0], require_enabled=True)
    except ValueError:
        return "scrapling source rejected"
    return None


def _feed_output_cache_shortcut(target_url, cfg):
    output_cache_key = strategy_cache_key(target_url, cfg)
    cached_xml = get_cached(output_cache_key, cfg["cache_ttl"])
    if cached_xml is None:
        return None
    bump_stat(DB.update_stats, total_requests=1, cache_hits=1)
    return [], {
        "total": 0, "passed": 0, "cache_hits": 1,
        "similarity_hits": 0, "blacklist_hits": 0,
        "api_calls": 0, "duration_ms": 0
    }, None, None


def process_feed(
    target_url: str,
    prompt_text: Optional[str] = None,
    feed_name: Optional[str] = None,
    cfg: Optional[dict] = None,
    *,
    check_output_cache: bool = True, persist_deferred: bool = False,
    preloaded_xml: Optional[bytes] = None,
    publication_metadata: Optional[dict] = None,
) -> Tuple[list, Dict[str, Any], Optional[str], Optional[str]]:
    """处理单个 RSS 源，返回 (passed_entries, 统计字典, 错误信息, feed 频道标题或 None)"""
    start_time = time.time()
    if cfg is None:
        from core.config import config as _config_mod
        cfg = _config_mod.cfg
    if guard_error := _scrapling_process_rejection(target_url, cfg, preloaded_xml):
        return [], _new_feed_stats(), guard_error, None
    if not cfg.get("_blacklist_re"):
        from core.config import config as _config_mod
        cfg = {**cfg, "_blacklist_re": _config_mod.blacklist_re}
    cfg = resolve_scoring_contract(cfg, register_snapshot=True)
    prompt_text = prompt_text or resolve_prompt(target_url, cfg)[1]
    feed_name = feed_name or target_url
    if check_output_cache:
        shortcut = _feed_output_cache_shortcut(target_url, cfg)
        if shortcut is not None:
            return shortcut

    stats = _new_feed_stats()
    error_msg = None
    passed_entries = []
    scores = []

    feed, valid_entries, error_msg, rss_duration = _load_feed_document(
        target_url, feed_name, cfg, stats,
        preloaded_xml=preloaded_xml, publication_metadata=publication_metadata,
    )
    if error_msg is not None:
        return [], stats, error_msg, None

    recent_entries = DB.get_recent_entries(cfg=cfg)
    entries, link_cache, tail = _plan_feed_batch(valid_entries, target_url, cfg, stats)
    stats["total"] = len(entries)

    few_shot_context = str(cfg.get("_few_shot_context") or "")

    scorer, similarity_identity = Scorer(), _SimilarityIdentitySnapshot()
    # 确保 scorer 已初始化
    if not scorer.backends:
        scorer._init_backends()

    # Qwen 7B 单后端 + 3s rate_limit，实际串行，去掉线程开销
    notify_threshold = DB.get_feed_thresholds(cfg, target_url)["notify"]

    # Count real outbound attempts at the transport boundary instead of
    # inferring them from the final scoring reason. This includes filtered
    # articles, stage-2 review, summaries, and backend failover while excluding
    # local/runtime-cache paths. ContextVar isolation keeps parallel feeds apart.
    with capture_llm_calls() as llm_calls:
        # Record per-link outcomes for durable handoff verification.
        for e in entries:
            try:
                result_entry, reason = process_entry(
                    e, recent_entries, prompt_text, cfg, scorer,
                    few_shot_context=few_shot_context, link_cache=link_cache,
                    feed_url=target_url, persist_deferred=persist_deferred,
                    notify_threshold=notify_threshold, similarity_identity=similarity_identity,
                )
            except EventCoreConflictError as exc:
                _note_entry_error(stats, e)
                error_msg = type(exc).__name__
                logger.warning("Frozen score-path conflict (%s)", error_msg)
                continue
            except Exception as exc:
                _note_entry_error(stats, e)
                error_msg = f"{type(exc).__name__}: {exc}"[:160]
                logger.exception("Entry processing failed")
                continue

            _record_feed_entry_result(cfg, e, reason, result_entry, stats,
                                      passed_entries, scores, target_url, persist_deferred)
    stats["api_calls"] = llm_calls.total
    _record_feed_overflow(
        tail, prompt_text, cfg, target_url, stats, passed_entries, scores, capture=persist_deferred,
    )

    if stats["total"] and stats["entry_errors"] == stats["total"]:
        duration_ms = int((time.time() - start_time) * 1000)
        stats["duration_ms"] = duration_ms
        error_msg = (
            f"条目处理全部失败: {stats['entry_errors']}/{stats['total']}; "
            f"{error_msg or 'unknown error'}"
        )[:300]
        if preloaded_xml is None:
            DB.update_feed_health(
                target_url,
                feed_name,
                rss_duration,
                True,
                stats["total"],
                0,
                None,
                error_msg,
            )
        bump_stat(
            DB.update_stats,
            total_requests=1,
        )
        logger.error("Feed processing failed [%s]: %s", feed_name, error_msg)
        feed_title = (feed.feed.get("title") or "").strip() or None
        return [], stats, error_msg, feed_title

    passed_entries = _distinct_feed_results(passed_entries)
    stats["passed"] = len(passed_entries)
    duration_ms = int((time.time() - start_time) * 1000)
    stats["duration_ms"] = duration_ms

    avg_score = sum(scores) / len(scores) if scores else None
    health_warning = _feed_health_warning(stats, stats["total"], error_msg)
    if health_warning:
        logger.warning("Feed processing degraded [%s]: %s", feed_name, health_warning)
    # Keep usable entries without disguising a source gap or pending score as a
    # complete refresh. Downstream consumers must also inspect completeness stats.
    error_msg = None
    if preloaded_xml is None:
        DB.update_feed_health(
            target_url, feed_name, rss_duration,
            not (stats["source_unrecognized"] or stats["source_invalid"]),
            stats["total"], stats["passed"], avg_score, health_warning
        )

    bump_stat(
        DB.update_stats,
        total_requests=1,
        cache_hits=stats["cache_hits"],
        similarity_hits=stats["similarity_hits"],
        blacklist_hits=stats["blacklist_hits"],
        fast_pass_hits=stats["fast_pass_hits"],
        filtered_count=max(
            0, stats["total"] - stats["passed"] - stats["entry_errors"]
            - stats["score_deferred"] - stats["score_terminal_unscored"]
        ),
        passed_count=stats["passed"]
    )

    feed_title = (feed.feed.get("title") or "").strip() or None
    return passed_entries, stats, error_msg, feed_title


def build_json_feed(
    passed_entries: list,
    channel_title: str,
    target_url: str,
    cfg: dict,
    *,
    channel_description: str | None = None,
) -> str:
    import json
    items = []
    for entry in passed_entries:
        event_id, event_version = _entry_event_identity(entry)
        meta = getattr(entry, "scoring_meta", {}) or {}
        structured_score = meta.get("score") if isinstance(meta, dict) else None
        try:
            if isinstance(structured_score, bool):
                raise ValueError("boolean is not a score")
            score = float(structured_score)
            if not math.isfinite(score):
                raise ValueError("score must be finite")
        except (TypeError, ValueError):
            score = extract_score_from_title(getattr(entry, "title", ""))
        items.append({
            "title": getattr(entry, "title", ""),
            "link": getattr(entry, "link", ""),
            "summary": getattr(entry, "ai_summary", ""),
            "score": score,
            "event_id": event_id or None,
            "event_version": event_version,
        })
    payload = {
        "title": channel_title,
        "link": target_url,
        "strategy_version": str(cfg.get("scoring_strategy_version") or ""),
        "items": items,
    }
    if channel_description is not None:
        payload["description"] = str(channel_description)
    return json.dumps(payload, ensure_ascii=False, indent=2)


def build_html_feed(
    passed_entries: list,
    channel_title: str,
    target_url: str,
    cfg: dict,
    *,
    channel_description: str | None = None,
) -> str:
    cards = []
    for entry in passed_entries:
        title = escape_html(getattr(entry, "title", ""))
        link = escape_html(safe_http_url(getattr(entry, "link", "")))
        summary = escape_html(getattr(entry, "ai_summary", ""))
        cards.append(
            f'<div style="background:#151525;border-left:4px solid #f0c040;border-radius:10px;padding:14px;margin:10px 0;">'
            f'<a href="{link}" target="_blank" rel="noopener noreferrer" style="color:#f0c040;font-weight:700;text-decoration:none;">{title}</a>'
            f'<div style="color:#cbd5e1;font-size:13px;line-height:1.6;margin-top:8px;">{summary}</div></div>'
        )
    return (
        '<!doctype html><html><head><meta charset="utf-8"><title>' + escape_html(channel_title) + '</title></head>'
        '<body style="background:#0f0f1a;color:#e5e7eb;font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;max-width:860px;margin:0 auto;padding:24px;">'
        f'<h1 style="color:#f0c040;">{escape_html(channel_title)}</h1>'
        f'<div style="color:#94a3b8;font-size:12px;margin-bottom:18px;">{escape_html(target_url)} · 策略 {escape_html(cfg.get("scoring_strategy_version") or "")}</div>'
        + (
            '<div style="color:#cbd5e1;background:#151525;border:1px solid #293247;border-radius:10px;padding:10px 12px;margin-bottom:18px;font-size:12px;line-height:1.6;">'
            + escape_html(channel_description)
            + '</div>'
            if channel_description is not None
            else ''
        )
        + ("".join(cards) if cards else '<div style="color:#94a3b8;">暂无情报</div>') + '</body></html>'
    )


def build_rss_xml(
    passed_entries: list,
    channel_title: str,
    target_url: str,
    request_url: str,
    cfg: dict,
    *,
    channel_description: str | None = None,
) -> str:
    """构建标准 RSS 2.0 XML"""
    description = (
        "AI Filtered RSS Feed for A-Share Macro Intelligence"
        if channel_description is None
        else str(channel_description)
    )
    xml_parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">',
        '<channel>',
        f'<title>{escape_xml(channel_title)}</title>',
        f'<link>{escape_xml(safe_http_url(target_url, fallback=""))}</link>',
        f'<description>{escape_xml(description)}</description>',
        '<language>zh-CN</language>',
        f'<lastBuildDate>{rfc822_date()}</lastBuildDate>',
        f'<atom:link href="{escape_xml(safe_http_url(request_url, fallback=""))}" rel="self" type="application/rss+xml"/>'
    ]
    if not passed_entries:
        # A successful round can select nothing.  This marker lets readers
        # serve the empty result as complete instead of the previous round.
        xml_parts.append("<!-- ai-filter-round-complete -->")

    for entry in passed_entries:
        pub_date = ""
        precision = _entry_publication_value(entry, "published_precision", "")
        day_only = str(precision or "").strip().lower() in {"day", "date"}
        if not day_only and hasattr(entry, 'published_parsed') and entry.published_parsed:
            pub_date = f'<pubDate>{rfc822_date(calendar.timegm(entry.published_parsed))}</pubDate>'
        elif not day_only and hasattr(entry, 'updated_parsed') and entry.updated_parsed:
            pub_date = f'<pubDate>{rfc822_date(calendar.timegm(entry.updated_parsed))}</pubDate>'

        # 使用预编译正则提取标签（替代 re.search）
        tag = extract_tag_from_title(entry.title) or ""
        if "｜" in tag:
            # Compact dashboard titles begin with "📈 8.5｜..."; the score and
            # headline are presentation, not an RSS category.
            tag = ""
        tag_xml = f'<category><![CDATA[{escape_cdata(tag)}]]></category>' if tag else ""

        title_text = escape_xml(getattr(entry, "title", ""))
        description_value = getattr(entry, "ai_summary", "")
        if not description_value and hasattr(entry, "get"):
            description_value = entry.get("summary", "")
        description = escape_xml(description_value or "")
        entry_url = safe_http_url(getattr(entry, "link", ""), fallback="")

        xml_parts.extend([
            '<item>',
            f'<title>{title_text}</title>',
            f'<link>{escape_xml(entry_url)}</link>',
            f'<guid isPermaLink="{"true" if entry_url else "false"}">{escape_xml(entry_url)}</guid>',
            f'<description>{description}</description>',
        ])
        if pub_date:
            xml_parts.append(pub_date)
        if tag_xml:
            xml_parts.append(tag_xml)
        xml_parts.append('</item>')

    xml_parts.extend(['</channel>', '</rss>'])
    return "\n".join(xml_parts)
