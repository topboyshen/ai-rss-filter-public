"""Read-only homepage coverage of the latest completed collection attempt.

Snapshot freshness and successful collection are different facts. Read the
latest attempt, not ``last_full_refresh`` which intentionally retains an older
success after a partial/failed attempt. No feed or model work runs here.
"""
from datetime import datetime
import json
import logging
import re
import time
from urllib.parse import unquote
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)
_UNKNOWN = "最近采集：状态未知（最近一次结果不可用）；页面快照新鲜不代表采集完整。"
_PRIVATE_SOURCE = re.compile(
    r"(?:\b[a-z][a-z0-9+.-]*\s*:\s*[/\\]{2}|^\s*[/\\]{2}|"
    r"^\s*[a-z][a-z0-9+.-]*:\S|"
    r"\b(?:api[-_ ]?key|access[-_ ]?token|authorization|password|secret|token|key|"
    r"bearer|cookie|session(?:id)?|jwt)\s*[=:]|(?:密钥|密码|令牌)\s*[=:：]|"
    r"\bbearer\s+\S+|"
    r"(?:\b(?:[a-z0-9-]+\.)+[a-z]{2,63}|\b\d{1,3}(?:\.\d{1,3}){3})"
    r"(?::\d+)?[/?:#]|%[0-9a-f]{2}|[\x00-\x1f\x7f])",
    re.IGNORECASE,
)


def _public_source_name(value: str) -> str | None:
    """The writer may fall back to a private feed URL, not a publisher name."""
    raw = value.strip()
    # Check the full value before truncation so a trailing credential cannot
    # be hidden outside the display bound. Encoded URL/credential markers count.
    decoded = unquote(unquote(raw))
    if _PRIVATE_SOURCE.search(decoded):
        return None
    return raw[:200]


_PUBLIC_ATTEMPT_INTS = (
    "version", "started_at", "finished_at",
    "enabled_sources", "succeeded_sources", "failed_sources", "partial_sources",
    "source_unrecognized_entries", "source_invalid_entries",
    "source_entries", "usable_entries",
    "score_deferred_entries",
    "score_terminal_unscored_entries", "entry_errors", "score_deferred_unadmitted",
    "rss_overflow_pending", "rss_overflow_unadmitted",
    "rss_overflow_staged", "rss_overflow_errors",
)
_PUBLIC_CONTINUATION_INTS = (
    "attempted", "completed", "deferred", "terminal_unscored", "errors",
    "missing_verdict",
)
_PUBLIC_REMAINING_INTS = ("total", "active", "due", "terminal")
_PUBLIC_FAILURE_NAMES = 50
_PUBLIC_OVERFLOW_REASONS = frozenset({
    "overflow_journal_full", "overflow_invalid_payload", "overflow_journal_invalid",
    "overflow_journal_quarantined", "overflow_storage_busy",
    "overflow_storage_unavailable", "overflow_duplicate_read_failed",
    "overflow_unknown", "overflow_source_limit",
})


def public_refresh_attempt(attempt: object) -> dict | None:
    """Anonymous projection of the persisted refresh attempt.

    Liveness probes need status and counters, not the writer's raw failure
    text: error strings can carry internal hostnames or credential-bearing
    URLs, and a feed without ``name`` falls back to its full URL. The
    authenticated ``/status`` and keyed ``/readiness`` keep the full record.

    An explicit ``remaining: null``, and any non-dict remaining value, stays
    null. The refresh writer uses null when the post-feed journal cannot be
    read; dropping the key would make an unknown queue look like the legacy
    shape with no snapshot.
    """
    if not isinstance(attempt, dict):
        return None
    public: dict = {}
    status = attempt.get("status")
    if isinstance(status, str) and status in {"success", "partial", "failed", "noop"}:
        public["status"] = status
    for field in _PUBLIC_ATTEMPT_INTS:
        value = attempt.get(field)
        if type(value) is int:
            public[field] = value
    raw_reasons = attempt.get("rss_overflow_unadmitted_reasons")
    if isinstance(raw_reasons, dict):
        reasons = {
            key: value for key, value in raw_reasons.items()
            if isinstance(key, str) and key in _PUBLIC_OVERFLOW_REASONS
            and type(value) is int and value >= 0
        }
        if len(reasons) == len(raw_reasons):
            public["rss_overflow_unadmitted_reasons"] = dict(sorted(reasons.items()))
    failures = attempt.get("failures")
    if isinstance(failures, list):
        names: list[str] = []
        omitted = 0
        for item in failures:
            source = item.get("source") if isinstance(item, dict) else None
            name = _public_source_name(source) if isinstance(source, str) else None
            if name is None:
                omitted += 1
            elif not name or name in names:
                continue
            elif len(names) < _PUBLIC_FAILURE_NAMES:
                names.append(name)
            else:
                omitted += 1
        public["failures"] = {
            "count": len(failures),
            "sources": names,
            "omitted_sources": omitted,
        }
    continuation = attempt.get("score_continuations")
    if isinstance(continuation, dict):
        projection = {
            field: continuation[field]
            for field in _PUBLIC_CONTINUATION_INTS
            if type(continuation.get(field)) is int
        }
        if "remaining" in continuation:
            remaining = continuation.get("remaining")
            # A dict is a real snapshot. Null and every other shape mean the
            # queue is unknown; omitting the key would look like no snapshot.
            if isinstance(remaining, dict):
                projection["remaining"] = {
                    field: remaining[field]
                    for field in _PUBLIC_REMAINING_INTS
                    if type(remaining.get(field)) is int
                }
            else:
                projection["remaining"] = None
        public["score_continuations"] = projection
    return public


def _continuation_gaps(attempt: dict) -> tuple[int, int, int, int] | None:
    """Read only explicit batch gaps; historical terminal totals are not new failures."""
    continuation = attempt.get("score_continuations", {})
    if not isinstance(continuation, dict):
        return None
    remaining = continuation.get("remaining", {})
    if not isinstance(remaining, dict):
        return None
    values = (remaining.get("active", 0), continuation.get("deferred", 0),
              continuation.get("terminal_unscored", 0), continuation.get("errors", 0))
    return values if all(type(value) is int and value >= 0 for value in values) else None


def _classify_failures(attempt: dict) -> tuple[int, int, list[str], list[str], bool]:
    """Classify failure records without exposing raw error text or URLs."""
    failures = attempt.get("failures")
    failure_items = [item for item in failures if isinstance(item, dict)] if isinstance(failures, list) else []
    fetch_failures = processing_failures = 0
    failure_names: list[str] = []
    partial_names: list[str] = []
    private_names = False
    for item in failure_items:
        error = item.get("error")
        source = item.get("source")
        if isinstance(error, str) and error.startswith("采集或评分未完整完成"):
            kind = "partial"
        elif isinstance(error, str) and error.startswith(("RSS获取失败:", "RSS解析失败:")):
            kind = "fetch"
        elif isinstance(error, str) and error.startswith("条目处理全部失败"):
            kind = "processing"
        else:
            kind = "unknown"
        name = _public_source_name(source) if isinstance(source, str) else None
        if isinstance(source, str) and name is None:
            private_names = True
        if kind == "partial":
            if name and name not in partial_names and len(partial_names) < _PUBLIC_FAILURE_NAMES:
                partial_names.append(name)
            continue
        if kind == "fetch":
            fetch_failures += 1
        elif kind == "processing":
            processing_failures += 1
        if name and name not in failure_names and len(failure_names) < _PUBLIC_FAILURE_NAMES:
            failure_names.append(name)
    return fetch_failures, processing_failures, failure_names, partial_names, private_names


def describe_refresh_coverage(attempt: object, *, now: float | None = None) -> tuple[str, str]:
    """Validate persisted counters before making a completeness claim."""
    if not isinstance(attempt, dict):
        return "unknown", _UNKNOWN
    fields = ("enabled_sources", "succeeded_sources", "failed_sources", "started_at", "finished_at")
    if any(type(attempt.get(field)) is not int for field in fields):
        return "unknown", _UNKNOWN
    total, succeeded, failed, started, finished = (attempt[field] for field in fields)
    extra = tuple(attempt.get(field, 0) for field in (
        "partial_sources", "source_unrecognized_entries", "source_invalid_entries",
        "score_deferred_entries",
        "score_terminal_unscored_entries", "entry_errors", "score_deferred_unadmitted",
        "rss_overflow_pending", "rss_overflow_unadmitted",
        "rss_overflow_staged", "rss_overflow_errors",
    ))
    if any(type(value) is not int or value < 0 for value in extra):
        return "unknown", _UNKNOWN
    (partial, unrecognized, invalid, deferred, terminal, errors,
     deferred_unadmitted, overflow, overflow_unadmitted,
     overflow_staged, overflow_errors) = extra
    continuation = _continuation_gaps(attempt)
    if continuation is None:
        return "unknown", _UNKNOWN
    active, continued_deferred, continued_terminal, continued_errors = continuation
    continuation_gap = sum(continuation)
    status = attempt.get("status")
    clock = time.time() if now is None else now
    if (
        min(total, succeeded, failed) < 0 or total != succeeded + partial + failed
        or started <= 0 or started > finished or finished > clock
        or type(attempt.get("version")) is not int or attempt["version"] != 1
        or not isinstance(status, str) or status not in {"success", "partial", "failed", "noop"}
        or deferred_unadmitted > deferred or overflow_unadmitted > overflow
        or overflow_staged > overflow or overflow_errors > overflow
        or (status == "success" and (total == 0 or failed + sum(extra) + continuation_gap != 0))
        or (status == "partial" and (succeeded + partial == 0 or failed + partial + continuation_gap == 0))
        or (status == "failed" and (succeeded + partial != 0 or failed == 0))
        or (status == "noop" and total != 0)
    ):
        return "unknown", _UNKNOWN
    try:
        stamp = datetime.fromtimestamp(finished, ZoneInfo("Asia/Shanghai")).strftime("%m-%d %H:%M")
    except (ValueError, OSError, OverflowError):
        return "unknown", _UNKNOWN
    suffix = f"（{stamp}，北京时间；完成时刻）"
    if status == "noop":
        return "noop", f"最近采集：0/0 {suffix}；未启用订阅源，不代表采集完成。"
    text = f"最近采集：{succeeded}/{total} 个订阅源完整完成{suffix}"
    if status == "success":
        return "complete", text + "；采集完整度与页面快照新鲜度分别统计。"
    if partial:
        text += (f"；部分完成 {partial} 源（未识别内容 {unrecognized} 条、"
                 f"条目异常 {invalid} 条、待评分 {deferred} 条"
                 f"、终止未评分 {terminal} 条）")
    fetch_failures, processing_failures, failure_names, partial_names, private_names = _classify_failures(attempt)
    if failed:
        if fetch_failures == failed:
            text += f"；抓取/解析失败 {failed} 源"
        elif processing_failures == failed:
            text += f"；条目处理失败 {failed} 源"
        else:
            text += f"；未完整完成 {failed} 源"
            classified = []
            if fetch_failures:
                classified.append(f"抓取/解析失败 {fetch_failures} 源")
            if processing_failures:
                classified.append(f"条目处理失败 {processing_failures} 源")
            if classified:
                text += "（" + "、".join(classified) + "）"
    if overflow:
        text += f"；超出本轮评分上限 {overflow} 条"
    if deferred_unadmitted or overflow_unadmitted:
        text += f"；尚未确认入队 {deferred_unadmitted + overflow_unadmitted} 条"
    if errors:
        text += f"；条目处理异常 {errors} 条"
    if overflow_staged:
        text += f"；其中 {overflow_staged} 条已暂存待续作"
    if overflow_errors:
        text += f"；尾部条目异常 {overflow_errors} 条"
    if continuation_gap:
        text += (f"；续作批次（上轮结束时）：待续作 {active} 条，本批递延 {continued_deferred} 条"
                 f"、终止未评分 {continued_terminal} 条、执行异常 {continued_errors} 条")
    pending_evidence = bool(deferred or overflow or active or continued_deferred)
    if (status == "partial" and pending_evidence
            and not (deferred_unadmitted or overflow_unadmitted or terminal or errors)):
        label = (
            "已采待评：上轮抓取未见失败记录，上轮有条目延后评分" if failed == 0
            else "已采待评：上轮有条目延后评分"
        )
        if active > 0:
            text += f"；{label}（上轮结束时待续评 {active} 条）"
        else:
            text += f"；{label}"
    # Never expose upstream errors or the writer's feed-URL name fallback.
    if private_names:
        detail = "、".join(failure_names) + "（另有来源名不可公开）" if failure_names else "来源名不可公开，详情暂不可用"
        text += f"；异常源：{detail}"
    elif failure_names:
        text += f"；异常源：{'、'.join(failure_names)}"
    elif failed:
        text += "；异常源：未记录，详情暂不可用"
    if partial_names:
        text += f"；部分完成来源：{'、'.join(partial_names)}"
    return "incomplete", text + "。页面快照新鲜不代表采集完整。"


def read_refresh_coverage() -> tuple[str, str]:
    """One bounded read per worker/live build; file-only Web never calls this."""
    from db.database import get_read_only_connection

    try:
        with get_read_only_connection() as conn:
            conn.execute("PRAGMA busy_timeout=100")
            row = conn.execute(
                "SELECT substr(v, 1, 64001) FROM app_meta WHERE k = ?", ("last_refresh_result",)
            ).fetchone()
        raw = row[0] if row else None
        if not isinstance(raw, str) or len(raw) > 64_000:
            return "unknown", _UNKNOWN
        return describe_refresh_coverage(json.loads(raw))
    except Exception:
        logger.warning("Could not read latest collection coverage", exc_info=True)
        return "unknown", _UNKNOWN
