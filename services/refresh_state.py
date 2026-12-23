"""Refresh readiness predicates and shared refresh-status state."""

from __future__ import annotations

import json
import logging
import threading
import time

logger = logging.getLogger(__name__)

_REFRESH_STATUS_KEY = "refresh-status"
_REFRESH_STATUS_TTL_SECONDS = 3600

# Process-local refresh ownership. The cross-process status is mirrored in the
# shared cache with the same TTL and best-effort exception handling.
_refresh_state_lock = threading.Lock()
_refresh_running = False


def is_refresh_job_running() -> bool:
    with _refresh_state_lock:
        local_running = _refresh_running
    if local_running:
        return True
    try:
        from services.shared_cache import get_shared_json

        shared = get_shared_json(_REFRESH_STATUS_KEY)
        return bool(shared and shared.get("running") is True)
    except Exception as e:
        # 读不到共享状态时按「未运行」处理（保守、只影响展示与监控），
        # 但必须留痕，否则缓存故障会伪装成正常的空闲状态。
        logger.warning(
            "[refresh] shared refresh status unreadable: %s", str(e)[:160]
        )
        return False


def set_refresh_running(val: bool) -> None:
    global _refresh_running
    with _refresh_state_lock:
        _refresh_running = val
    try:
        from services.shared_cache import set_shared_json

        set_shared_json(
            _REFRESH_STATUS_KEY,
            {"running": bool(val), "updated_at": time.time()},
            _REFRESH_STATUS_TTL_SECONDS,
        )
    except Exception:
        logger.debug("Could not update shared refresh status", exc_info=True)


def try_acquire_refresh_lock() -> bool:
    """原子尝试获取 refresh 锁，返回是否成功。"""
    global _refresh_running
    with _refresh_state_lock:
        if _refresh_running:
            return False
        _refresh_running = True
    try:
        from services.shared_cache import set_shared_json

        set_shared_json(
            _REFRESH_STATUS_KEY,
            {"running": True, "updated_at": time.time()},
            _REFRESH_STATUS_TTL_SECONDS,
        )
    except Exception:
        logger.debug("Could not update shared refresh status", exc_info=True)
    return True


def rss_overflow_sampling_enabled(config: dict | None) -> bool:
    """Whether configured per-source RSS caps are accepted as sampling."""
    readiness = (config or {}).get("readiness")
    if not isinstance(readiness, dict):
        return False
    return bool(readiness.get("accept_rss_overflow", False))


RSS_OVERFLOW_CAP_SAMPLING_REASON = "overflow_source_limit"
_OVERFLOW_UNADMITTED_REASONS = frozenset({
    "overflow_journal_full", "overflow_invalid_payload", "overflow_journal_invalid",
    "overflow_journal_quarantined", "overflow_storage_busy",
    "overflow_storage_unavailable", "overflow_duplicate_read_failed",
    "overflow_unknown", RSS_OVERFLOW_CAP_SAMPLING_REASON,
})


def overflow_unadmitted_classification(attempt) -> dict:
    """Strictly classify persisted unadmitted overflow reasons.

    Only an explicit, complete ``overflow_source_limit`` breakdown can become
    bounded sampling.  Missing, unknown, malformed, mixed or storage reasons
    stay failures so a real tail write fault is never hidden by the flag.
    """
    result = {
        "total": 0, "sampled": 0, "failures": 0,
        "reasons_known": True, "reasons": {},
    }
    if not isinstance(attempt, dict):
        result["reasons_known"] = False
        return result
    raw_total = attempt.get("rss_overflow_unadmitted", 0)
    if raw_total is None:
        raw_total = 0
    if type(raw_total) is int and raw_total >= 0:
        total = raw_total
    else:
        try:
            total = max(0, int(raw_total))
        except (TypeError, ValueError):
            total = 0
        result["reasons_known"] = False
        result["total"] = result["failures"] = total
        return result
    result["total"] = total
    raw = attempt.get("rss_overflow_unadmitted_reasons")
    reasons = {}
    known = True
    if raw is not None:
        if not isinstance(raw, dict):
            known = False
        else:
            for key, value in raw.items():
                if (
                    not isinstance(key, str)
                    or key not in _OVERFLOW_UNADMITTED_REASONS
                    or type(value) is not int or value < 0
                ):
                    known = False
                    break
                if value:
                    reasons[key] = value
    if known and sum(reasons.values()) != total:
        known = False
    result["reasons_known"] = known
    if known:
        result["reasons"] = dict(sorted(reasons.items()))
        result["sampled"] = reasons.get(RSS_OVERFLOW_CAP_SAMPLING_REASON, 0)
        result["failures"] = total - result["sampled"]
    else:
        result["failures"] = total
    return result


def deferred_only_partial(
    attempt: dict | None, *, accept_rss_overflow: bool = False
) -> bool:
    """A partial refresh caused only by queued work or explicit cap sampling.

    Deferred entries are retried by the continuation worker.  They remain
    visible in ``score_deferred_entries`` and the continuation journal, but
    they should not page as a failed collection while no terminal or source
    error exists.  The full source pull did complete, so the refresh timestamp
    may advance even though the scoring status stays partial.

    ``accept_rss_overflow`` accepts only an explicit per-attempt breakdown
    whose unadmitted tail entries are all attributed to the configured
    per-source cap (``overflow_source_limit``).  Storage failures, missing or
    unknown reasons, and mixed causes stay incomplete.
    """
    if not isinstance(attempt, dict) or attempt.get("status") != "partial":
        return False
    rejected = ["failed_sources", "entry_errors", "score_deferred_unadmitted"]
    if any(int(attempt.get(key) or 0) for key in rejected):
        return False
    classification = overflow_unadmitted_classification(attempt)
    if classification["total"]:
        if (
            not accept_rss_overflow
            or not classification["reasons_known"]
            or classification["failures"] != 0
        ):
            return False
    if int(attempt.get("source_unrecognized_entries") or 0) != 0:
        return False
    if int(attempt.get("source_invalid_entries") or 0) != 0:
        return False
    if int(attempt.get("score_terminal_unscored_entries") or 0) != 0:
        return False
    continuation = attempt.get("score_continuations")
    if not isinstance(continuation, dict):
        return False
    if int(continuation.get("errors") or 0) != 0:
        return False
    if int(continuation.get("terminal_unscored") or 0) != 0:
        return False
    if int(continuation.get("missing_verdict") or 0) != 0:
        return False
    remaining = continuation.get("remaining")
    active = int(remaining.get("active") or 0) if isinstance(remaining, dict) else 0
    return bool(
        int(attempt.get("score_deferred_entries") or 0)
        or int(attempt.get("rss_overflow_pending") or 0)
        or int(continuation.get("deferred") or 0)
        or active
    )

# ---------------------------------------------------------------------------
# Live queue view
#
# ``last_refresh_result`` is a snapshot written once per refresh.  The
# continuation worker keeps draining (or dropping) work for hours afterwards, so
# readiness derived from the snapshot alone both over- and under-reports.  The
# worker and the refresh writer therefore also publish a small live record, and
# readiness combines the two.  The live record can only ADD reasons to be
# degraded; it never clears a snapshot reason.  An unadmitted article is not in
# the journal, so draining the queue says nothing about it: it is resolved only
# by a later refresh that re-reads the feed and reports ``unadmitted == 0``.
# ---------------------------------------------------------------------------

LIVE_QUEUE_META_KEY = "score_continuation_live"
# Three worker intervals (600s) plus slack; a longer silence with active work
# means nothing is draining.
LIVE_QUEUE_STALE_SECONDS = 2400
_LIVE_INT_FIELDS = (
    "total", "active", "due", "terminal", "unscored_terminal", "quarantined", "max_active",
)


def parse_live_queue(raw) -> dict | None:
    """Validate the stored live record; anything malformed is treated as absent."""
    try:
        data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    as_of = data.get("as_of")
    if type(as_of) not in (int, float) or as_of <= 0:
        return None
    summary = data.get("summary")
    if not isinstance(summary, dict):
        return None
    for field in _LIVE_INT_FIELDS:
        if type(summary.get(field)) is not int or summary[field] < 0:
            return None
    last = summary.get("last_unscored_at")
    if last is not None and (type(last) not in (int, float) or last <= 0):
        return None
    return {"as_of": float(as_of), "summary": summary}


def record_live_queue(set_meta, summary, *, now=None) -> bool:
    """Persist one live record through ``set_meta(key, json)``; never raises."""
    if not isinstance(summary, dict):
        return False
    payload = {"as_of": time.time() if now is None else now, "summary": summary}
    if parse_live_queue(payload) is None:
        return False
    try:
        set_meta(LIVE_QUEUE_META_KEY, json.dumps(payload, sort_keys=True))
    except Exception:
        return False
    return True


def snapshot_degraded(
    attempt: dict | None, has_feeds: bool, *, accept_rss_overflow: bool = False
) -> bool:
    status = str((attempt or {}).get("status") or "unknown")
    return bool(
        has_feeds
        and (
            status == "failed"
            or (
                status == "partial"
                and not deferred_only_partial(
                    attempt, accept_rss_overflow=accept_rss_overflow
                )
            )
        )
    )


def unadmitted_count(
    attempt: dict | None, *, accept_rss_overflow: bool = False
) -> int:
    """Count unadmitted work that must still degrade readiness.

    ``accept_rss_overflow`` excludes only explicit ``overflow_source_limit``
    entries.  Storage failures, mixed or unknown reasons and unadmitted
    scoring stay in the count.
    """
    if not isinstance(attempt, dict):
        return 0

    def _count(key):
        try:
            return max(0, int(attempt.get(key) or 0))
        except (TypeError, ValueError):
            return 0

    deferred = _count("score_deferred_unadmitted")
    classification = overflow_unadmitted_classification(attempt)
    overflow = classification["total"]
    if accept_rss_overflow and classification["reasons_known"]:
        overflow = classification["failures"]
    return deferred + overflow


def queue_assessment(
    attempt, live, *, has_feeds=True, now=None, refresh_running=False,
    accept_rss_overflow: bool = False,
) -> dict:
    """Combine the refresh snapshot with the live queue into one verdict.

    ``degraded`` is true when the snapshot is degraded OR the live queue shows a
    condition the snapshot cannot know about.  Reasons are stable identifiers.
    ``accept_rss_overflow`` turns bounded per-source cap overflow into the
    ``rss_overflow_sampled`` warning instead of a degraded reason.
    """
    now = time.time() if now is None else now
    reasons = []
    warnings = []
    status = str((attempt or {}).get("status") or "unknown")
    if has_feeds and status == "failed":
        reasons.append("last_refresh_failed")
    elif snapshot_degraded(
        attempt, has_feeds, accept_rss_overflow=accept_rss_overflow
    ):
        reasons.append("last_refresh_partial")
    unadmitted = unadmitted_count(
        attempt, accept_rss_overflow=accept_rss_overflow
    )
    if has_feeds and unadmitted and status in ("partial", "failed"):
        reasons.append("unadmitted_unresolved")
    rss_unadmitted = max(
        0, int((attempt or {}).get("rss_overflow_unadmitted") or 0)
    )
    overflow_classification = overflow_unadmitted_classification(attempt)
    if (
        accept_rss_overflow
        and has_feeds
        and overflow_classification["reasons_known"]
        and overflow_classification["sampled"] > 0
        and status in ("partial", "failed")
    ):
        warnings.append("rss_overflow_sampled")

    view = {"available": False}
    started = (attempt or {}).get("started_at")
    parsed = parse_live_queue(live)
    # A live record older than the attempt describes a superseded journal.
    if parsed is not None and not (type(started) is int and parsed["as_of"] < started):
        summary, as_of = parsed["summary"], parsed["as_of"]
        age = max(0, int(now - as_of))
        fresh = age <= LIVE_QUEUE_STALE_SECONDS
        view = {
            "available": True, "as_of": int(as_of), "age_seconds": age, "fresh": fresh,
            "active": summary["active"], "due": summary["due"],
            "max_active": summary["max_active"],
            "unscored_terminal": summary["unscored_terminal"],
            "oldest_active_age_seconds": summary.get("oldest_active_age_seconds"),
        }
        if summary["active"] >= summary["max_active"]:
            reasons.append("queue_at_capacity")
        if not fresh and summary["active"] > 0 and not refresh_running:
            reasons.append("continuation_worker_stalled")
        last = summary.get("last_unscored_at")
        if (last is not None and type(started) is int and last >= started
                and summary["unscored_terminal"] > 0):
            reasons.append("work_ended_unscored_after_refresh")
    deferred_unadmitted = max(
        0, int((attempt or {}).get("score_deferred_unadmitted") or 0)
    )
    if rss_unadmitted:
        view["rss_overflow_unadmitted"] = rss_unadmitted
        view["rss_overflow_cap_sampled"] = overflow_classification["sampled"]
        view["rss_overflow_unadmitted_failures"] = overflow_classification["failures"]
        if overflow_classification["reasons_known"]:
            view["rss_overflow_unadmitted_reasons"] = overflow_classification["reasons"]
    if deferred_unadmitted:
        view["score_deferred_unadmitted"] = deferred_unadmitted
    total_unadmitted = rss_unadmitted + deferred_unadmitted
    if total_unadmitted:
        view["unadmitted_at_last_refresh"] = total_unadmitted
        view["unadmitted_resolves_on"] = "next_refresh"
    return {
        "degraded": bool(reasons),
        "reasons": list(dict.fromkeys(reasons)),
        "warnings": list(dict.fromkeys(warnings)),
        "live_queue": view,
    }
