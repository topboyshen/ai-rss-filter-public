"""AI-Filter 拉源服务。

从配置读取已启用的 feeds，逐源执行评分与筛选，写入 RSS 缓存，
并记录刷新健康状态。稳定事件、映射与相似关系由独立的事件投影链维护。
"""

import time
import logging
import fcntl
import threading
import os
import uuid
from contextlib import contextmanager

from core.config import ConfigError, cfg as _cfg
from core.prompts import resolve_prompt
from services import scrapling_feeds as scrapling
from utils import scrapling_profiles as profiles
from datetime import datetime, timezone
from core.scorer import capture_llm_calls
from core.processor import process_feed, process_entry, build_rss_xml
from services.natural_scoring import remaining_overview, resume_continuations
from services import overflow_reconciliation
from services.queue_live_state import live_overview
from services.refresh_state import (
    deferred_only_partial,
    record_live_queue,
    rss_overflow_sampling_enabled,
    set_refresh_running,
    try_acquire_refresh_lock,
)
from services.news_processing_trace import processing_origin
from services.admission_fence import guarded
from db.database import (
    DB,
    db_lock,
    get_connection,
    cleanup_old_entries,
)
from utils.helpers import (
    get_cached,
    set_cached,
    flush_stats,
    extract_score_from_title,
    strategy_cache_key,
    FeedEntry,
    format_article_display_title,
)

from core.user_feedback import resolve_scoring_contract

logger = logging.getLogger(__name__)

REFRESH_BUSY = "refresh_busy"


_refresh_execution_lock_state = threading.local()


@contextmanager
def refresh_execution_lock():
    """Try to hold the cross-process refresh writer lock without waiting.

    The host enrichment job and the worker see the same bind-mounted inode.
    Callers that only persist replaceable snapshots can therefore defer their
    SQLite write while a long event-core transaction owns the writer lane.
    The lock is re-entrant within one thread so a refresh can call the
    continuation batch without opening a second descriptor to the same file.
    """
    if getattr(_refresh_execution_lock_state, "held", False):
        yield True
        return
    execution_lock = None
    acquired = False
    try:
        lock_path = os.environ.get(
            "AI_FILTER_REFRESH_LOCK", _runtime_lock_path(".refresh-execution.lock")
        )
        os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
        execution_lock = open(lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(
                execution_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB
            )
        except BlockingIOError:
            yield False
            return
        acquired = True
        _refresh_execution_lock_state.held = True
        yield True
    finally:
        if acquired:
            _refresh_execution_lock_state.held = False
        if execution_lock is not None:
            try:
                execution_lock.close()
            except OSError:
                pass


# ---------- Feed refresh ----------

def _incomplete_feed_reason(stats):
    missing = int(stats.get("source_unrecognized", 0))
    invalid = int(stats.get("source_invalid", 0))
    deferred = int(stats.get("score_deferred", 0))
    terminal = int(stats.get("score_terminal_unscored", 0))
    errors = int(stats.get("entry_errors", 0))
    overflow = int(stats.get("rss_overflow_pending", 0))
    if missing or invalid or deferred or terminal or errors or overflow:
        return (f"采集或评分未完整完成: source_unrecognized={missing}, "
                f"source_invalid={invalid}, "
                f"score_deferred={deferred}, score_deferred_unadmitted={stats.get('score_deferred_unadmitted', 0)}, "
                f"score_terminal_unscored={terminal}, entry_errors={errors}, "
                f"rss_overflow_pending={overflow}, rss_overflow_unadmitted={stats.get('rss_overflow_unadmitted', 0)}")
    return None


def _record_remaining(cfg, continuations):
    """Replace the pre-feed snapshot with the journal this attempt leaves behind."""
    remaining = remaining_overview(cfg)
    if remaining is not None:
        continuations["remaining"] = remaining
    elif "remaining" in continuations:
        # The batch started with a readable journal; never reuse its stale counts.
        continuations["remaining"] = None
        continuations["errors"] = continuations.get("errors", 0) + 1
    publish_live_queue(cfg)


def _publish_progress(*, live_available=True):
    try:
        from services.home_progress import publish
        publish(DB.get_app_meta, live_available=live_available)
    except Exception:
        logger.warning("[Refresh] progress unavailable", exc_info=True)


def publish_live_queue(cfg) -> bool:
    """Publish the journal's current state for readiness; failures only log."""
    try:
        summary = live_overview(cfg)
        recorded = summary is not None and record_live_queue(DB.set_app_meta, summary)
        _publish_progress(live_available=recorded)
        return recorded
    except Exception:
        _publish_progress(live_available=False)
        logger.warning("[Refresh] live queue state not published", exc_info=True)
        return False


def run_continuations_batch(cfg, *, refresh_id=None):
    """Run one bounded continuation batch and account for its LLM calls.

    Refresh uses this before fetching sources while already holding the shared
    refresh/enrichment writer lane.  The worker timer uses the same entry point
    and acquires that same cross-process lock before touching SQLite, so a
    continuation tick cannot race an enrichment transaction or a refresh that
    started after its pre-check.
    """
    with refresh_execution_lock() as acquired:
        if not acquired:
            logger.info("[Refresh] continuation batch skipped: refresh execution lock busy")
            return {
                "attempted": 0, "completed": 0, "deferred": 0,
                "terminal_unscored": 0, "missing_verdict": 0, "errors": 0,
                "remaining": None,
                "skipped": "refresh_execution_lock_busy",
                "retry_after_seconds": min(60, score_continuation_retry_seconds()),
            }
        try:
            from services import llm_call_accounting
            llm_call_accounting.recover_with_database()
        except Exception:
            logger.warning("[Refresh] pending LLM call accounting recovery unavailable")
        tracker = overflow_reconciliation.current()
        owns_tracker = tracker is None
        if owns_tracker:
            tracker = overflow_reconciliation.safe_start(str(cfg.get("scoring_strategy_version") or ""))
        try:
            batch_id = refresh_id or uuid.uuid4().hex
            with capture_llm_calls() as continuation_calls:
                with processing_origin("natural_continuation", batch_id):
                    continuations = resume_continuations(cfg, run_entry=process_entry)
            continuations["api_calls"] = continuation_calls.total
            return continuations
        finally:
            if owns_tracker:
                overflow_reconciliation.safe_close(tracker)


def score_continuation_retry_seconds() -> int:
    """Bounded retry hint for a continuation tick skipped by the writer lane."""
    try:
        value = int(os.environ.get("AI_FILTER_SCORE_CONTINUATION_INTERVAL_SECONDS", "600"))
    except (TypeError, ValueError):
        value = 600
    return max(60, min(3600, value))


def _scrapling_now():
    return datetime.fromtimestamp(time.time(), tz=timezone.utc)


def _scrapling_cache_url(cfg, url):
    return strategy_cache_key(url, cfg)


def _has_existing_subscription_window(cfg, feed_url, cache_url):
    try:
        if get_cached(cache_url, cfg.get("cache_ttl", 600) or 600) is not None:
            return True
    except Exception:
        return True
    try:
        rows = DB.get_entries_for_cached_rss(
            cfg, hours=48, limit=1, feed_url=feed_url,
        )
        if rows:
            return True
    except Exception:
        # An unreadable window must not be replaced by an invented empty one.
        return True
    return False


def _write_scrapling_cache(cache_url, xml, name):
    try:
        set_cached(cache_url, xml)
    except Exception as exc:
        # Cache persistence is presentation only; confirmation never depends
        # on it and reads can still fall back to durable DB rows.
        logger.warning(
            "[Refresh] Scrapling cache write failed [%s]: %s",
            name, type(exc).__name__,
        )


def _scrapling_empty_xml(name, url, cfg):
    return build_rss_xml(
        [], "AI 智能过滤: " + name, url,
        "http://localhost:5000/filter?url=" + url, cfg,
    )


def _scrapling_result_xml(passed, name, url, cfg):
    passed.sort(key=lambda entry: extract_score_from_title(entry.title), reverse=True)
    max_items = cfg.get("output", {}).get("max_items", 0)
    if max_items > 0:
        passed = passed[:max_items]
    return build_rss_xml(
        passed, "AI 智能过滤: " + name, url,
        "http://localhost:5000/filter?url=" + url, cfg,
    )


def _cached_xml_entries(xml):
    if not xml:
        return []
    try:
        import feedparser
        parsed = feedparser.parse(xml)
        if getattr(parsed, "bozo", False):
            return []
        entries = []
        for entry in parsed.entries:
            link = str(entry.get("link") or "").strip()
            if not link:
                continue
            entries.append(FeedEntry(
                str(entry.get("title") or "未命名情报"), link,
                str(entry.get("summary") or ""),
                published_parsed=entry.get("published_parsed") or entry.get("updated_parsed"),
            ))
        return entries
    except Exception:
        return []


def _merged_scrapling_result_xml(
    cached_xml, passed, name, url, cfg, *, durable_entries=(),
):
    by_link = {}
    for entry in _cached_xml_entries(cached_xml):
        by_link[entry.link] = entry
    for entry in durable_entries:
        by_link[entry.link] = entry
    for entry in passed:
        by_link[entry.link] = entry
    return _scrapling_result_xml(list(by_link.values()), name, url, cfg)


def _durable_scrapling_window_entries(cfg, url):
    try:
        entries, _row_links = _scrapling_window_entries(cfg, url)
        return entries
    except Exception as exc:
        logger.warning(
            "[Refresh] Scrapling window rebuild failed [%s]: %s",
            url, type(exc).__name__,
        )
        return ()


def _enrich_scrapling_publication_metadata(passed, cfg):
    links = [str(getattr(entry, "link", "") or "") for entry in passed]
    try:
        meta_map = DB.get_publication_metadata_by_links(links) or {}
    except Exception:
        return
    for entry in passed:
        meta = meta_map.get(str(getattr(entry, "link", "") or ""))
        if not isinstance(meta, dict) or meta.get("published_precision") != "datetime":
            continue
        published = meta.get("published_at")
        if not isinstance(published, int) or published <= 0:
            continue
        try:
            entry["published_parsed"] = time.gmtime(published)
            entry["published_precision"] = "datetime"
            entry["published_at"] = published
        except Exception:
            pass


def _record_scrapling_health(
    url, name, duration_ms, success, total=0, passed=0, error=None,
):
    try:
        DB.update_feed_health(
            url, name, int(duration_ms), bool(success),
            int(total), int(passed), None, error,
        )
    except Exception:
        logger.warning("[Refresh] feed_health update failed [%s]", name)


def _scrapling_window_entries(cfg, url):
    rows = DB.get_entries_for_cached_rss(
        cfg, hours=48,
        limit=int(cfg.get("output", {}).get("max_items", 30) or 30),
        feed_url=url,
    )
    if not rows:
        return [], set()
    meta_map = DB.get_publication_metadata_by_links(
        [row[0] for row in rows], feed_urls=[url],
    ) or {}
    entries = []
    for row in rows:
        link, title, raw_title, score, _tag, _logic, summary, created_at = row[:8]
        meta = meta_map.get(link) or {}
        precision = str(meta.get("published_precision") or "")
        if precision == "day":
            published = None
        elif precision == "datetime" and isinstance(meta.get("published_at"), int):
            published = time.gmtime(meta["published_at"])
        else:
            published = None
        display_title = format_article_display_title(title, raw_title)
        entries.append(FeedEntry(
            display_title, link, summary or "", published_parsed=published,
        ))
    return entries, {str(row[0]) for row in rows}


def _refresh_scrapling_subscription_cache(cfg, url, name, cache_url):
    try:
        entries, row_links = _scrapling_window_entries(cfg, url)
    except Exception as exc:
        logger.warning(
            "[Refresh] Scrapling window read failed [%s]: %s",
            name, type(exc).__name__,
        )
        return
    cached = get_cached(cache_url, cfg.get("cache_ttl", 600) or 600)
    if not entries:
        if not _has_existing_subscription_window(cfg, url, cache_url):
            _write_scrapling_cache(
                cache_url, _scrapling_empty_xml(name, url, cfg), name,
            )
        return
    cached_links = set()
    if cached:
        try:
            import feedparser
            parsed = feedparser.parse(cached)
            if not getattr(parsed, "bozo", False):
                cached_links = {str(entry.get("link") or "") for entry in parsed.entries}
        except Exception:
            cached_links = set()
    if row_links.issubset(cached_links):
        return
    xml = _scrapling_result_xml(entries, name, url, cfg)
    _write_scrapling_cache(cache_url, xml, name)


def _scrapling_non_handoff_result(
    cfg, name, url, state_path, stats, outcome, feed_start,
):
    status = outcome.status
    if status == "skipped":
        stats["scrapling_skipped"] = 1
        return stats, None, None
    if status == "error":
        error = f"scrapling error: {outcome.error_category or 'unknown'}"
        stats["total"] = int(outcome.matched or 0)
        _record_scrapling_health(
            url, name, (time.time() - feed_start) * 1000,
            False, stats["total"], 0, error,
        )
        return stats, error, None
    if status == "partial":
        stats["source_unrecognized"] = int(outcome.unrecognized or 0)
        stats["total"] = int(outcome.matched or 0)
        stats["source_entries"] = int(outcome.matched or 0)
        error = f"scrapling partial: unrecognized={int(outcome.unrecognized or 0)}"
        _record_scrapling_health(
            url, name, (time.time() - feed_start) * 1000,
            False, stats["total"], 0, error,
        )
        return stats, None, error
    if status in {"baseline", "unchanged", "held"}:
        stats["total"] = int(outcome.matched or 0)
        stats["source_entries"] = int(outcome.matched or 0)
        stats["scrapling_collection_performed"] = 1
        stats["scrapling_delivery_only"] = 0
        stats["scrapling_unconfirmed"] = 0
        stats["scrapling_held_historical"] = int(outcome.held_historical or 0)
        stats["scrapling_held_missing"] = int(outcome.held_missing or 0)
        stats["scrapling_held_invalid"] = int(outcome.held_invalid or 0)
        stats["scrapling_held_future"] = int(outcome.held_future or 0)
        _record_scrapling_health(
            url, name, (time.time() - feed_start) * 1000,
            True, stats["total"], 0, None,
        )
        cache_url = _scrapling_cache_url(cfg, url)
        _refresh_scrapling_subscription_cache(cfg, url, name, cache_url)
        logger.info(
            "[Refresh] Scrapling %s done in %.1fs | %s matched=%d",
            name, time.time() - feed_start, status, stats["total"],
        )
        return stats, None, None
    return None


def _write_scrapling_delivery_window(cfg, url, name, passed, collected):
    cache_url = _scrapling_cache_url(cfg, url)
    cached_xml = None
    try:
        cached_xml = get_cached(cache_url, cfg.get("cache_ttl", 600) or 600)
    except Exception:
        cached_xml = None
    if passed:
        durable = (
            _durable_scrapling_window_entries(cfg, url)
            if not collected else ()
        )
        xml = _merged_scrapling_result_xml(
            cached_xml, passed, name, url, cfg,
            durable_entries=durable,
        )
    elif not collected:
        durable = _durable_scrapling_window_entries(cfg, url)
        xml = _merged_scrapling_result_xml(
            cached_xml, [], name, url, cfg,
            durable_entries=durable,
        )
    else:
        xml = _scrapling_empty_xml(name, url, cfg)
    _write_scrapling_cache(cache_url, xml, name)


def _deliver_scrapling_handoff(
    cfg, name, url, source, state_path, stats, handoff, feed_start,
):
    collected = bool(getattr(handoff, "from_fetch", False))
    stats["scrapling_collection_performed"] = int(collected)
    stats["scrapling_delivery_only"] = int(not collected)
    stats["scrapling_unconfirmed"] = 0
    prompt = resolve_prompt(url, cfg)[1]
    try:
        passed, pstats, perror, _title = process_feed(
            url, prompt, name, cfg,
            check_output_cache=False, persist_deferred=True,
            preloaded_xml=handoff.rss,
            publication_metadata=handoff.metadata,
        )
    except Exception as exc:
        logger.exception("[Refresh] Scrapling processing failed [%s]", name)
        stats.update({"total": len(handoff.links), "entry_errors": len(handoff.links)})
        error = f"scrapling processing failed: {type(exc).__name__}"
        stats["scrapling_unconfirmed"] = 1
        if collected:
            _record_scrapling_health(
                url, name, (time.time() - feed_start) * 1000,
                False, len(handoff.links), 0, error,
            )
        return stats, error, None
    stats = dict(pstats or stats)
    stats.setdefault("total", len(handoff.links))
    stats["scrapling_batch_id"] = handoff.batch_id
    stats["scrapling_collection_performed"] = int(collected)
    stats["scrapling_delivery_only"] = int(not collected)
    stats["scrapling_unconfirmed"] = 0
    verify_error = None
    try:
        audit = scrapling.verify_worker_batch(
            cfg, source, handoff.batch_id, state_path,
            now=_scrapling_now(), confirm=True, processing_stats=pstats,
        )
    except Exception as exc:
        logger.warning(
            "[Refresh] Scrapling verification failed [%s]: %s",
            name, type(exc).__name__,
        )
        audit = None
        verify_error = "scrapling verification unavailable"
    duration_ms = (time.time() - feed_start) * 1000
    if audit is None:
        stats["scrapling_unconfirmed"] = 1
        if collected:
            _record_scrapling_health(
                url, name, duration_ms, False, stats["total"], 0, verify_error,
            )
        return stats, verify_error, None
    if not audit.confirmed:
        reason = (
            f"scrapling unconfirmed: scored={audit.scored} "
            f"filtered={audit.filtered} deferred={audit.deferred} "
            f"unadmitted={audit.unadmitted} unknown={audit.unknown}"
        )
        stats["scrapling_unconfirmed"] = 1
        if collected:
            _record_scrapling_health(
                url, name, duration_ms, False, stats["total"], 0, reason,
            )
        if perror:
            return stats, perror, reason
        return stats, None, reason
    if collected:
        try:
            scrapling.record_worker_round_outcome(
                source, "delta", state_path=state_path, now=_scrapling_now(),
            )
        except Exception:
            logger.warning("[Refresh] Scrapling outcome update failed [%s]", name)
    incomplete = _incomplete_feed_reason(stats)
    if perror and not incomplete:
        incomplete = perror
    if not perror and not incomplete:
        _write_scrapling_delivery_window(
            cfg, url, name, passed, collected,
        )
    health_error = None
    health_success = True
    if perror:
        health_success = False
        health_error = perror
    elif stats.get("entry_errors") or stats.get("score_deferred_unadmitted"):
        health_success = False
        health_error = incomplete or "scrapling processing incomplete"
    elif incomplete:
        health_error = incomplete
    if collected:
        _record_scrapling_health(
            url, name, duration_ms, health_success,
            stats.get("total", 0), stats.get("passed", 0), health_error,
        )
    logger.info(
        "[Refresh] Scrapling %s done in %.1fs | batch=%s collection=%s "
        "total=%d passed=%d scored=%d filtered=%d deferred=%d unadmitted=%d "
        "unknown=%d error=%s",
        name, time.time() - feed_start, handoff.batch_id, collected,
        stats.get("total", 0), stats.get("passed", 0),
        audit.scored, audit.filtered, audit.deferred,
        audit.unadmitted, audit.unknown,
        perror or incomplete or "None",
    )
    return stats, perror, incomplete

def _refresh_scrapling_feed(feed, cfg, name):
    feed_start = time.time()
    url = str(feed.get("url") or "")
    stats = {"total": 0, "passed": 0, "api_calls": 0}
    try:
        source = scrapling.authorize_configured_feed(cfg, url)
    except scrapling.ProbeError:
        stats["scrapling_rejected"] = 1
        return stats, "scrapling source rejected", None
    state_path = scrapling.runtime_state_path()
    try:
        outcome = scrapling.prepare_worker_round(
            source, state_path=state_path, now=_scrapling_now(),
        )
    except scrapling.ProbeError:
        _record_scrapling_health(
            url, name, (time.time() - feed_start) * 1000,
            False, 0, 0, "scrapling state rejected",
        )
        return stats, "scrapling state rejected", None
    except Exception as exc:
        logger.exception("[Refresh] Scrapling worker failed [%s]", name)
        try:
            scrapling.record_worker_round_outcome(
                source, "error", state_path=state_path, now=_scrapling_now(),
            )
        except Exception:
            logger.warning("[Refresh] Scrapling failure state update failed [%s]", name)
        _record_scrapling_health(
            url, name, (time.time() - feed_start) * 1000,
            False, 0, 0, "scrapling worker failed",
        )
        return stats, f"scrapling worker failed: {type(exc).__name__}", None
    handled = _scrapling_non_handoff_result(
        cfg, name, url, state_path, stats, outcome, feed_start,
    )
    if handled is not None:
        return handled
    handoff = outcome.handoff
    if handoff is None:
        _record_scrapling_health(
            url, name, (time.time() - feed_start) * 1000,
            False, 0, 0, "scrapling handoff missing",
        )
        return stats, "scrapling handoff missing", None
    return _deliver_scrapling_handoff(
        cfg, name, url, source, state_path, stats, handoff, feed_start,
    )

def _refresh_one_feed(feed, cfg, name):
    if isinstance(feed, dict) and profiles.is_scrapling_feed_config(feed):
        return _refresh_scrapling_feed(feed, cfg, name)
    feed_start = time.time()
    url = feed["url"]
    prompt = resolve_prompt(url, cfg)[1]
    passed, stats, error, _ = process_feed(
        url, prompt, name, cfg, check_output_cache=False, persist_deferred=True
    )
    incomplete = _incomplete_feed_reason(stats)
    if not error and not incomplete:
        passed.sort(key=lambda entry: extract_score_from_title(entry.title), reverse=True)
        max_items = cfg.get("output", {}).get("max_items", 0)
        if max_items > 0:
            passed = passed[:max_items]
        xml = build_rss_xml(
            passed, "AI 智能过滤: " + name, url,
            "http://localhost:5000/filter?url=" + url, cfg,
        )
        # Cache the zero-selection round too: otherwise /filter keeps serving
        # the previous round's items and labels them as this round's complete
        # result.  The empty feed carries an explicit complete-round marker.
        set_cached(strategy_cache_key(url, cfg), xml)
    logger.info(
        "[Refresh] %s done in %.1fs | total=%d passed=%d api=%d error=%s",
        name, time.time() - feed_start, stats["total"], stats["passed"],
        stats["api_calls"], error or incomplete or "None",
    )
    return stats, error, incomplete


def _refresh_status(enabled, succeeded, partial, continuations):
    if not enabled:
        return "noop"
    if succeeded != enabled:
        return "partial" if succeeded or partial else "failed"
    if (continuations["deferred"] or continuations["errors"] or continuations["terminal_unscored"]
            or (continuations.get("remaining") or {}).get("active", 0)):
        return "partial"
    return "success"


def _merge_unadmitted_reasons(target, stats):
    for reason, count in (stats.get("rss_overflow_unadmitted_reasons") or {}).items():
        if isinstance(reason, str) and type(count) is int and count >= 0:
            target[reason] = target.get(reason, 0) + count


def _collection_complete(status, result, cfg):
    """A full source round, including bounded sampling, advances freshness."""
    if (result.get("scrapling_skipped_sources", 0)
            or result.get("scrapling_delivery_only", 0)
            or result.get("scrapling_unconfirmed", 0)):
        return False
    return status == "success" or (
        status == "partial"
        and deferred_only_partial(
            result, accept_rss_overflow=rss_overflow_sampling_enabled(cfg),
        )
    )


_REFRESH_TOTAL_FIELDS = (
    "entry_errors", "score_deferred_unadmitted", "rss_overflow_seen",
    "rss_overflow_unique_entries", "rss_overflow_duplicate_entries",
    "rss_overflow_admitted_pending", "rss_overflow_staged", "rss_overflow_errors",
    "missing_cached_verdict", "head_entries", "rss_overflow_pending",
    "rss_overflow_unadmitted",
    "scrapling_collection_performed", "scrapling_delivery_only",
    "scrapling_unconfirmed",
)
_SOURCE_RESULT_FIELDS = (
    "source_entries", "usable_entries", "head_entries",
    "rss_overflow_seen", "rss_overflow_unique_entries",
    "rss_overflow_duplicate_entries", "rss_overflow_pending",
    "rss_overflow_unadmitted", "rss_overflow_admitted_pending",
    "rss_overflow_staged", "rss_overflow_errors", "score_deferred",
    "score_deferred_unadmitted", "score_terminal_unscored", "entry_errors",
    "missing_cached_verdict", "passed", "blacklist_hits",
    "cache_hits", "similarity_hits",
)


def _source_error_kind(error, incomplete):
    if error:
        text = str(error)
        if text.startswith("RSS获取失败"):
            return "fetch"
        if text.startswith("RSS解析失败"):
            return "parse"
        if text.startswith("条目处理全部失败"):
            return "processing"
        return "unknown"
    return "partial" if incomplete else "complete" if incomplete is False else ""


def _source_result_record(name, stats, error, incomplete):
    return {
        "source": str(name)[:200],
        "status": "failed" if error else ("partial" if incomplete else "complete"),
        "error_kind": _source_error_kind(error, incomplete),
        **{field: int(stats.get(field, 0) or 0) for field in _SOURCE_RESULT_FIELDS},
    }

def _validated_refresh_config():
    raw_cfg = _cfg()
    try:
        profiles.validate_scrapling_config(raw_cfg)
    except ValueError as exc:
        raise ConfigError(str(exc)) from None
    return resolve_scoring_contract(raw_cfg, register_snapshot=True)


def _flush_refresh_stats():
    try:
        flush_stats(DB.update_stats)
    except Exception:
        logger.exception("[Refresh] Stats flush failed")

def _cleanup_after_refresh(cfg):
    """Prune old low-score entries after a successful collection."""
    try:
        with db_lock:
            with get_connection() as conn:
                cleanup_old_entries(conn, cfg)
    except Exception:
        logger.exception("[Refresh] Cleanup failed")


@guarded("execute_feed_refresh", kind="inherit")
def _execute_feed_refresh():
    """处理全部启用源并返回可持久化的刷新结果。

    三源状态之和等于启用总数；未识别/待评分/终止条目另行汇总，全部源采集完成
    后允许推进采集时间。``partial`` 保留可用内容但不写完整结果缓存。
    """
    cfg = _validated_refresh_config()
    feeds = cfg.get("feeds", [])
    enabled_feeds = [feed for feed in feeds if feed.get("enabled", True)]
    started_at = int(time.time())
    refresh_id = uuid.uuid4().hex
    tracker = overflow_reconciliation.safe_start(str(cfg.get("scoring_strategy_version") or ""))
    succeeded_sources = partial_sources = source_unrecognized = source_invalid = scrapling_skipped_sources = 0
    source_entries = usable_entries = score_deferred = score_terminal_unscored = 0
    totals = dict.fromkeys((
        *_REFRESH_TOTAL_FIELDS,
        "scrapling_collection_performed", "scrapling_delivery_only",
        "scrapling_unconfirmed",
    ), 0)
    overflow_reasons = {}
    failures: list[dict[str, str]] = []
    source_results: list[dict] = []
    logger.info("[Refresh] 后台刷新开始，共 %d 个启用 feeds", len(enabled_feeds))
    logger.info("[Refresh] refresh_id=%s", refresh_id)
    try:
        continuations = run_continuations_batch(cfg, refresh_id=refresh_id)
        for feed in enabled_feeds:
            name = str(feed.get("name") or feed.get("url") or "invalid-feed")
            try:
                with processing_origin("natural_feed", refresh_id):
                    stats, error, incomplete = _refresh_one_feed(feed, cfg, name)
                source_unrecognized += int(stats.get("source_unrecognized", 0))
                source_invalid += int(stats.get("source_invalid", 0))
                source_entries += int(stats.get("source_entries", 0))
                usable_entries += int(stats.get("usable_entries", 0))
                score_deferred += int(stats.get("score_deferred", 0))
                score_terminal_unscored += int(stats.get("score_terminal_unscored", 0))
                scrapling_skipped_sources += int(stats.get("scrapling_skipped", 0) or 0)
                for key in totals:
                    totals[key] += int(stats.get(key, 0))
                _merge_unadmitted_reasons(overflow_reasons, stats)
                if incomplete and not error:
                    partial_sources += 1
                if error or incomplete:
                    failures.append({"source": str(name)[:200], "error": str(error or incomplete)[:500]})
                else:
                    succeeded_sources += 1
                source_results.append(_source_result_record(name, stats, error, incomplete))
            except Exception as exc:
                failures.append(
                    {
                        "source": str(name)[:200],
                        "error": f"{type(exc).__name__}: {exc}"[:500],
                    }
                )
                source_results.append({
                    "source": str(name)[:200], "status": "failed",
                    "exception_type": type(exc).__name__,
                })
                logger.exception("[Refresh] %s failed", name)

        _record_remaining(cfg, continuations)

        _flush_refresh_stats()
        enabled_sources = len(enabled_feeds)
        failed_sources = enabled_sources - succeeded_sources - partial_sources
        status = _refresh_status(enabled_sources, succeeded_sources, partial_sources, continuations)
        finished_at = int(time.time())
        result = {
            "version": 1,
            "refresh_id": refresh_id,
            "status": status,
            "started_at": started_at,
            "finished_at": finished_at,
            "enabled_sources": enabled_sources,
            "succeeded_sources": succeeded_sources,
            "failed_sources": failed_sources,
            "partial_sources": partial_sources,
            "source_unrecognized_entries": source_unrecognized,
            "source_invalid_entries": source_invalid,
            "source_entries": source_entries, "usable_entries": usable_entries,
            "score_deferred_entries": score_deferred,
            "score_terminal_unscored_entries": score_terminal_unscored,
            "failures": failures,
            "source_results": source_results,
            "scrapling_skipped_sources": scrapling_skipped_sources,
            "score_continuations": continuations,
            "overflow_reconciliation": overflow_reconciliation.safe_flush(tracker),
            "rss_overflow_unadmitted_reasons": dict(sorted(overflow_reasons.items())),
            **totals,
        }
        # The source pull can be complete while scoring is still queued.  Keep
        # the partial status for scoring, but advance the full-refresh clock
        # so a deferred-only round does not alert as a stale collection.
        collection_complete = _collection_complete(status, result, cfg)
        result["collection_complete"] = collection_complete
        DB.record_refresh_attempt(
            result,
            successful_at=finished_at if collection_complete else None,
        )
        _publish_progress()

        if succeeded_sources > 0:
            _cleanup_after_refresh(cfg)

        if status == "partial":
            logger.warning(
                "[Refresh] partial: %d/%d sources succeeded; failed=%s",
                succeeded_sources,
                enabled_sources,
                ", ".join(item["source"] for item in failures),
            )
        elif status == "failed":
            logger.error("[Refresh] failed: no enabled source completed successfully")
        return result
    finally:
        overflow_reconciliation.safe_close(tracker)
        logger.info("[Refresh] 全部完成")


@guarded("refresh_command", kind="inherit")
def run_refresh_command() -> bool | str:
    """Execute one refresh inside the dedicated worker process."""
    if not try_acquire_refresh_lock():
        logger.info("[Refresh] skipped: another refresh is running")
        return REFRESH_BUSY
    try:
        with refresh_execution_lock() as acquired:
            if not acquired:
                logger.info("[Refresh] another worker owns the execution lock")
                return REFRESH_BUSY
            result = _execute_feed_refresh()
        if os.environ.get("AI_FILTER_SZSE_CATALOGUE") == "1":
            try:
                from services.szse_sync import start_if_enabled
                start_if_enabled()
            except Exception as exc:
                logger.warning("[SZSE] independent catalogue unavailable (%s)", type(exc).__name__)
        return result.get("status") in {"success", "partial", "noop"}
    finally:
        set_refresh_running(False)


def _runtime_lock_path(name: str) -> str:
    data_dir = os.path.dirname(
        os.environ.get("AI_FILTER_DB_PATH", "/app/data/cache.db")
    )
    return os.path.join(data_dir or "/tmp", name)
