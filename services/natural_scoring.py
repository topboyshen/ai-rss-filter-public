"""Bounded continuations of polling scores, consumed only by natural refreshes.

No configuration/credentials are serialized. A matching scoring contract is
required before replaying the original input. Cache/ledger checks remain ahead
of the durable model-attempt checkpoint, including for webhook arrivals.
"""
import copy
import logging
import sqlite3
import time
from contextvars import ContextVar
from dataclasses import dataclass

import feedparser

from db import llm_budget
from services import natural_overflow_staging as staging
from services import natural_score_continuations as store
from services import overflow_reconciliation
from scoring_provenance import RECOGNIZED_SCORE_PATHS, normalize_score_path

logger = logging.getLogger(__name__)
DEFERRED = "score_deferred"
MISSING_VERDICT_REASON = "missing_cached_verdict"
TERMINAL_UNSCORED = "score_terminal_unscored"
_active = ContextVar("natural_score_continuation", default=None)
_last_head_deferral = ContextVar("last_head_deferral", default=None)


class ContinuationDeferred(Exception):
    """Fail closed without granting another scoring round."""


class ContinuationTerminalUnscored(Exception):
    """No final score is available and this identity cannot be resumed."""


class ContinuationCompletedWithoutVerdict(Exception):
    """A completed identity has no reusable verdict; keep it as an error."""


class ContinuationIsolationFailed(Exception):
    """A deterministic missing verdict could not be durably isolated."""


class CommittedVerdictUnavailable(ValueError):
    """A frozen score cannot be bound to exactly one historical title."""

    def __init__(self, reason: str):
        self.reason = str(reason or "missing_title")
        super().__init__(f"committed score lacks a verifiable verdict ({self.reason})")


@dataclass
class _Session:
    record: object = None
    scored: bool = False
    initial_attempts: int = 0
    awaiting_admission: bool = False
    budget_retry_at: float | None = None
    missing_verdict_reason: str = ""
    strategy: str = ""
    link: str = ""
    payload: dict | None = None
    frozen_staged: dict | None = None
    isolated: bool = False


def _entry_value(entry, key, default=None):
    if hasattr(entry, "get"):
        try:
            return entry.get(key, default)
        except Exception:
            pass
    return getattr(entry, key, default)


def _uses_scrapling_journal(cfg, feed_url):
    from utils import scrapling_profiles as profiles

    return (
        profiles.is_scrapling_endpoint_url(feed_url)
        or profiles.is_scrapling_feed_url(cfg, feed_url)
    )


def _payload(entry, prompt, feed_url, few_shot_context, cfg=None):
    payload = {
        "title": str(entry.title), "link": str(entry.link),
        "summary": str(entry.get("summary", "") or ""),
        "prompt": prompt, "feed_url": feed_url,
        "few_shot_context": few_shot_context,
    }
    reader_url = getattr(entry, "_reader_url", "")
    if reader_url:
        payload["reader_url"] = reader_url
    precision = str(_entry_value(entry, "published_precision", "") or "").strip().lower()
    if _uses_scrapling_journal(cfg, feed_url):
        for key in ("source_date", "published_precision"):
            value = _entry_value(entry, key)
            if isinstance(value, str) and value:
                payload[key] = value
        for key in ("published_at", "first_seen_at"):
            value = _entry_value(entry, key)
            if type(value) is int and value > 0:
                payload[key] = value
    if precision != "day":
        for key in ("published_parsed", "updated_parsed"):
            value = entry.get(key)
            if value:
                payload[key] = list(value)
    return payload


def _overflow_payload(entry, prompt, feed_url, few_shot_context, cfg=None):
    try:
        return _payload(entry, prompt, feed_url, few_shot_context, cfg)
    except (KeyError, TypeError, ValueError):
        return None


def _stage_unadmitted(strategy, link, payload, *, initial_attempts=0, retry_at=None, detail="unknown",
                      isolated=False):
    """Preserve one minimal input in the sibling staging store before discard."""
    if not strategy or not link or not isinstance(payload, dict):
        return "invalid"
    reason = str(detail or "unknown")
    try:
        return staging.stage(
            strategy, link, payload, initial_attempts=initial_attempts,
            retry_at=retry_at, reason=reason, isolated=bool(isolated),
        )
    except (OSError, ValueError, TypeError):
        return "unavailable"


def _detail_with_staging(detail, outcome):
    base = str(detail or "unknown")
    if outcome in {"stored", "duplicate"}:
        return base
    return f"staging_{outcome}"


def staged_state(cfg, link):
    """Return the current staging state for one identity, or an empty string."""
    strategy = str((cfg or {}).get("scoring_strategy_version") or "")
    try:
        record = staging.lookup(strategy, str(link or ""))
    except (OSError, ValueError, TypeError):
        return ""
    return str(record.get("state") or "") if isinstance(record, dict) else ""


def stage_overflow_input(cfg, entry, prompt, feed_url, few_shot_context, *,
                         initial_attempts=0, retry_at=None, detail="unknown"):
    """Stage a feed entry without touching the strict continuation journal."""
    strategy = str((cfg or {}).get("scoring_strategy_version") or "")
    link = str(entry.get("link") or "") if isinstance(entry, dict) else str(getattr(entry, "link", "") or "")
    payload = _overflow_payload(entry, prompt, feed_url, few_shot_context, cfg)
    if payload is None:
        return "invalid"
    return _stage_unadmitted(
        strategy, link, payload, initial_attempts=initial_attempts,
        retry_at=retry_at, detail=detail,
        isolated=_uses_scrapling_journal(cfg, feed_url),
    )


def remove_staged_input(cfg, link):
    strategy = str((cfg or {}).get("scoring_strategy_version") or "")
    try:
        staging.remove(strategy, str(link or ""))
    except (OSError, ValueError, TypeError):
        pass


def overflow_state(
    entry, prompt, cfg, feed_url, few_shot_context, *, capture, source_rejection="", submissions=None,
    details=None,
):
    """Stage unseen articles for one admission pass after resolving the feed."""
    strategy = str(cfg.get("scoring_strategy_version") or "")
    link = entry["link"]
    isolated = _uses_scrapling_journal(cfg, feed_url)
    staged = staging.lookup(strategy, link) if strategy and link else None
    if staged:
        if staged["state"] == "manual_review":
            return "invalid"
        if staged["state"] in staging.TERMINAL_STATES:
            return staged["state"]
        if "frozen_result" in staged:
            # Only the frozen-result promotion path may hand off this identity.
            if details is not None:
                details[link] = "staging_commit_pending"
            return "unadmitted"
    try:
        with store.locked_record(strategy, link, isolated=isolated) as record:
            if record is not None:
                if store.is_missing_verdict(record.data):
                    return MISSING_VERDICT_REASON
                return record.data["state"]
    except OSError as exc:
        if details is not None:
            details[link] = _lock_failure_detail(strategy, link, exc) or "storage_unavailable"
        logger.warning("[NaturalContinuation] overflow journal unavailable")
        if capture and not source_rejection and not isinstance(exc, store.ContinuationInvalid):
            payload = _overflow_payload(entry, prompt, feed_url, few_shot_context, cfg)
            outcome = _stage_unadmitted(
                strategy, link, payload,
                detail=(details.get(link) if details else "storage_busy") or "storage_busy",
                isolated=isolated,
            )
            if details is not None and outcome not in {"stored", "duplicate"}:
                details[link] = _detail_with_staging(details.get(link), outcome)
        return "unadmitted"
    if source_rejection:
        return source_rejection
    if not capture:
        return "pending"
    payload = _payload(entry, prompt, feed_url, few_shot_context, cfg)
    if submissions is None:
        inner = {}
        state = admit_overflow(
            cfg, {link: payload}, details=inner, isolated=isolated,
        ).get(link, "unadmitted")
        if details is not None and state == "unadmitted":
            details[link] = inner.get(link, "unknown")
        return state
    submissions[link] = payload
    return "unadmitted"  # Only the committed batch can change this to pending.


def admit_overflow(
    cfg, submissions, *, initial_attempts=None, details=None, isolated=None,
):
    """Handle a racing writer only after releasing the admission lock."""
    strategy = str(cfg.get("scoring_strategy_version") or "")
    if isolated is None:
        first = next(iter(submissions.values()), {})
        isolated = _uses_scrapling_journal(cfg, first.get("feed_url", ""))
    outcomes = store.enqueue_overflow(
        strategy, submissions, initial_attempts=initial_attempts,
        return_details=True, isolated=isolated,
    )
    states = {}
    for link, item in outcomes.items():
        if isinstance(item, dict):
            outcome, reason = str(item.get("outcome") or ""), str(item.get("reason") or "")
        else:
            outcome, reason = str(item), ""
        detail = ""
        if outcome == "stored":
            states[link] = "pending"
            detail = "stored"
            try:
                staging.remove(strategy, link)
            except (OSError, ValueError, TypeError):
                pass
        elif outcome == "duplicate":
            try:
                with store.locked_record(strategy, link, isolated=isolated) as record:
                    if record is not None:
                        states[link] = record.data["state"]
                        detail = f"existing_{record.data['state']}"
                    else:
                        detail = "duplicate_missing"
                try:
                    staging.remove(strategy, link)
                except (OSError, ValueError, TypeError):
                    pass
            except OSError:
                detail = "duplicate_read_failed"
                logger.warning("[NaturalContinuation] overflow duplicate unavailable")
        elif outcome == "full":
            detail = "capacity_full"
        elif outcome == "invalid":
            detail = reason or "journal_invalid"
        elif outcome == "unadmitted":
            detail = reason or "storage_unavailable"
        elif outcome == "active":
            detail = "existing_active"
        if outcome in {"full", "unadmitted"} and isinstance(submissions, dict) and link in submissions:
            attempts = initial_attempts.get(link, 0) if isinstance(initial_attempts, dict) else (initial_attempts or 0)
            staged = _stage_unadmitted(
                strategy, link, submissions[link], initial_attempts=attempts,
                detail=detail or outcome, isolated=isolated,
            )
            detail = _detail_with_staging(detail or outcome, staged)
        if details is not None:
            details[link] = detail or "unknown"
    return states


def _entry(payload, link):
    entry = feedparser.FeedParserDict(
        title=payload["title"], link=payload.get("link", link), summary=payload["summary"],
    )
    if payload.get("reader_url"):
        entry._reader_url = payload["reader_url"]
    for key in ("published_parsed", "updated_parsed"):
        if payload.get(key):
            entry[key] = tuple(payload[key])
    for key in ("source_date", "published_precision"):
        if isinstance(payload.get(key), str):
            entry[key] = payload[key]
    for key in ("published_at", "first_seen_at"):
        if type(payload.get(key)) is int:
            entry[key] = payload[key]
    return entry


def finish_unattempted_overflow(cfg, link):
    """Retire a zero-attempt input when a concurrent scorer committed its verdict."""
    try:
        with store.locked_record(cfg["scoring_strategy_version"], link) as record:
            if record is None:
                return
            data = record.data
            if data["state"] == "pending" and data["attempts"] == 0 and not data.get("frozen_result"):
                data.update(state="completed", updated_at=max(time.time(), data["updated_at"]))
                record.save(data)
    except (store.ContinuationBusy, FileNotFoundError):
        # The owner completes its own record. The database verdict is usable.
        return
    except OSError as error:
        # The sweeper reports journal damage independently of the article
        # verdict that was already verified before this cleanup.
        logger.warning("[NaturalContinuation] overflow cleanup failed; committed verdict retained (%s)",
                       type(error).__name__)


def deferral_is_durable(cfg, link):
    """Require a stored input or a completed decision before advancing collection."""
    try:
        with store.locked_record(str(cfg.get("scoring_strategy_version") or ""), link) as record:
            if record is None or record.data["state"] not in store.ACTIVE_STATES | {"completed"}:
                return False
            record.confirm()
            return True
    except OSError:
        return False


def _finish_record(record, outcome, session):
    data = record.data
    if outcome[1] == MISSING_VERDICT_REASON:
        return
    if data["state"] in store.TERMINAL_STATES or data.get("manual_review"):
        return
    if outcome[1] == TERMINAL_UNSCORED:
        return
    if outcome[1] != DEFERRED:
        data["state"] = "completed"
    elif session.budget_retry_at is not None:
        data.update(state="pending", next_attempt_at=session.budget_retry_at,
                    budget_retry_at=session.budget_retry_at)
    elif not session.scored:
        return
    elif data["state"] != "commit_pending":
        data["state"] = "pending"
        data["next_attempt_at"] = time.time() + 60 * max(1, data["attempts"])
    data["updated_at"] = time.time()
    record.save(data)


def note_missing_verdict_reason(reason):
    session = _active.get()
    if session is not None:
        session.missing_verdict_reason = str(reason or "")


def missing_verdict_error_needed(link, strategy):
    """Deduplicate repeated diagnostics only for an unchanged completed record."""
    session = _active.get()
    try:
        completed = (
            session is not None and session.record is not None
            and session.record.data.get("state") == "completed"
        )
    except Exception:
        completed = False
    if not completed:
        return True
    try:
        from db import news_processing
        return not news_processing.has_recorded_error(
            str(link or ""), str(strategy or ""), "CommittedVerdictUnavailable",
        )
    except Exception:
        return True


def isolate_tail_missing_verdict(cfg, link, detail=""):
    """Persist a proven overflow verdict failure without rescoring it."""
    strategy = str((cfg or {}).get("scoring_strategy_version") or "")
    link = str(link or "")
    if not strategy or not link:
        return False
    try:
        _isolate_missing_verdict(None, strategy, link, True, str(detail or ""))
        return True
    except ContinuationIsolationFailed as exc:
        logger.warning("[NaturalContinuation] overflow missing-verdict isolation failed (%s)", exc)
    except (OSError, ValueError, TypeError):
        logger.warning("[NaturalContinuation] overflow missing-verdict isolation unavailable")
    return False


def _verified_missing_verdict(record, before):
    try:
        stored = store._read(record.path)
    except (OSError, ValueError, TypeError) as exc:
        raise ContinuationIsolationFailed("missing-verdict readback failed") from exc
    if not store.is_missing_verdict(stored):
        raise ContinuationIsolationFailed("missing-verdict marker absent")
    if stored["state"] == "commit_pending":
        if not stored.get("manual_review"):
            raise ContinuationIsolationFailed("manual review not marked")
    elif stored["state"] != store.MISSING_VERDICT_STATE:
        raise ContinuationIsolationFailed("missing-verdict state not isolated")
    fields = ["attempts"]
    if before.get("state") == "commit_pending" or before.get("frozen_result") is not None:
        fields.extend(("frozen_result", "payload"))
    for field in fields:
        if stored.get(field) != before.get(field):
            raise ContinuationIsolationFailed("frozen input changed during isolation")


def _isolate_missing_verdict(record, strategy, link, capture, reason=""):
    """Persist one deterministic title-binding failure without scoring again."""
    detail = str(reason or "")
    if record is not None:
        data = record.data
        if data["state"] in store.TERMINAL_STATES or data.get("manual_review"):
            if data["state"] == "completed" or store.is_missing_verdict(data):
                return
            try:
                record.confirm()
            except OSError as exc:
                raise ContinuationIsolationFailed("terminal confirmation failed") from exc
            return
        try:
            changed = store.stop_record(
                record, "missing_verdict", time.time(), detail=detail,
            )
            if not changed:
                raise ContinuationIsolationFailed("missing-verdict change rejected")
            _verified_missing_verdict(record, data)
            return
        except ContinuationIsolationFailed:
            raise
        except (OSError, ValueError, TypeError) as exc:
            raise ContinuationIsolationFailed("missing-verdict persistence failed") from exc
    if not capture:
        return
    try:
        outcome = store.record_missing_verdict(strategy, link, detail)
        if outcome == "active":
            with store.locked_record(strategy, link) as existing:
                if existing is None:
                    raise ContinuationIsolationFailed("missing-verdict record missing")
                return _isolate_missing_verdict(
                    existing, strategy, link, capture, reason=detail,
                )
        if outcome not in {"stored", "duplicate"}:
            raise ContinuationIsolationFailed("missing-verdict record not stored")
        with store.locked_record(strategy, link) as existing:
            if existing is None:
                raise ContinuationIsolationFailed("missing-verdict record cannot be read back")
            stored = existing.data
            if store.is_missing_verdict(stored):
                return
            if stored["state"] == "completed":
                return
            raise ContinuationIsolationFailed("missing-verdict record not isolated")
    except ContinuationIsolationFailed:
        raise
    except (OSError, ValueError, TypeError) as exc:
        raise ContinuationIsolationFailed("missing-verdict record unavailable") from exc


def _lock_failure_detail(strategy, link, exc):
    if isinstance(exc, store.ContinuationBusy):
        return "storage_busy"
    if isinstance(exc, store.ContinuationInvalid):
        try:
            key = store.identity(str(strategy or ""), str(link or ""))[2]
            quarantine = store._quarantine_path(store.journal_directory() / f"{key}.json")
            if quarantine.exists():
                return "journal_quarantined"
        except OSError:
            pass
        return "journal_invalid"
    if isinstance(exc, OSError):
        return "storage_unavailable"
    return ""


def _head_deferral_detail(strategy, link, attempted=""):
    try:
        with store.locked_record(str(strategy or ""), str(link or "")) as record:
            if record is None:
                return attempted or "unknown"
            if record.data["state"] in store.ACTIVE_STATES | {"completed"}:
                try:
                    record.confirm()
                except OSError:
                    return attempted or "storage_unavailable"
                return ""
            return attempted or "unknown"
    except store.ContinuationBusy:
        return "storage_busy"
    except store.ContinuationInvalid as exc:
        return _lock_failure_detail(strategy, link, exc)
    except OSError:
        return "storage_unavailable"


def record_head_unadmitted(cfg, link, feed_url):
    """Record the final non-durable outcome once from the processor boundary."""
    strategy = str(cfg.get("scoring_strategy_version") or "")
    stored = _last_head_deferral.get()
    detail = ""
    if (isinstance(stored, tuple) and len(stored) == 3
            and stored[0] == strategy and stored[1] == str(link or "")):
        detail = stored[2]
    try:
        _last_head_deferral.set(None)
    except Exception:
        pass
    final = _head_deferral_detail(strategy, link, detail)
    if final:
        overflow_reconciliation.record_unadmitted(
            strategy, link, feed_url,
            overflow_reconciliation.reason_code("head", final),
        )
    return bool(final)


def clear_head_deferral():
    try:
        _last_head_deferral.set(None)
    except Exception:
        pass


def _clear_staged_after_success(session, strategy, link, outcome):
    if (session.frozen_staged is None
            or outcome[1] in {DEFERRED, MISSING_VERDICT_REASON, TERMINAL_UNSCORED}):
        return
    try:
        staging.remove(strategy, link, committed_result=session.frozen_staged)
    except (OSError, ValueError, TypeError):
        pass
    session.frozen_staged = None


def _recover_staged_decision(strategy, link, capture, *, isolated=False):
    """All arrivals must respect durable stops and the same transfer checks as the timer."""
    staged = staging.lookup(strategy, link)
    if not staged:
        return ""
    if staged["state"] in staging.TERMINAL_STATES or staged["state"] == "manual_review":
        logger.warning("[NaturalContinuation] staged input terminal (%s); not rescored", staged["state"])
        return "terminal"
    if "frozen_result" not in staged:
        return ""
    if capture:
        promoted = staging.promote(strategy, link=link, isolated=isolated)
        if promoted["promoted"] or promoted["duplicate"]:
            return ""
        if promoted["manual_review"]:
            return "terminal"
    _last_head_deferral.set((strategy, link, "staging_commit_pending"))
    return "deferred"


def run_with_continuation(entry, prompt, cfg, feed_url, few_shot_context, run, capture=False):
    """Run under a durable identity or capture deferral under the caller's link lock."""
    strategy, link = str(cfg.get("scoring_strategy_version") or ""), str(entry.link)
    arrival = entry
    clear_head_deferral()
    if not strategy or not link:
        return run(entry, prompt, feed_url, few_shot_context)
    session = _Session(strategy=strategy, link=link)
    token = _active.set(session)
    initial = None
    invoking = False
    attempt_detail = ""
    isolated = _uses_scrapling_journal(cfg, feed_url)
    try:
        staged_state = _recover_staged_decision(strategy, link, capture, isolated=isolated)
        if staged_state == "terminal":
            return None, TERMINAL_UNSCORED
        if staged_state == "deferred":
            return None, DEFERRED
        with store.locked_record(strategy, link, isolated=isolated) as record:
            session.record = record
            if record is not None and store.is_missing_verdict(record.data):
                return None, MISSING_VERDICT_REASON
            if record is not None and record.data.get("payload"):
                saved = record.data["payload"]
                entry, prompt = _entry(saved, link), saved["prompt"]
                feed_url, few_shot_context = saved["feed_url"], saved.get("few_shot_context", "")
            elif capture:
                initial = _payload(entry, prompt, feed_url, few_shot_context, cfg)
                session.payload = initial
                session.isolated = isolated
            invoking = True
            outcome = run(entry, prompt, feed_url, few_shot_context)
            invoking = False
            if outcome[1] == DEFERRED:
                retry_at = session.budget_retry_at or (record and record.data.get("budget_retry_at"))
                if retry_at and retry_at > time.time():
                    arrival.score_budget_retry_at = retry_at
            if record is not None:
                if outcome[1] == MISSING_VERDICT_REASON:
                    _isolate_missing_verdict(
                        record, strategy, link, capture, session.missing_verdict_reason,
                    )
                    return outcome
                _finish_record(record, outcome, session)
                return outcome
            _clear_staged_after_success(session, strategy, link, outcome)
        if outcome[1] == MISSING_VERDICT_REASON:
            _isolate_missing_verdict(
                None, strategy, link, capture, session.missing_verdict_reason,
            )
            return outcome
        if capture and outcome[1] == DEFERRED:
            try:
                admitted = store.enqueue(
                    strategy, link, initial,
                    initial_attempts=session.initial_attempts if session.scored else 0,
                    isolated=isolated,
                    **({"retry_at": session.budget_retry_at} if session.budget_retry_at else {}),
                    return_details=True,
                )
            except store.ContinuationBusy:
                attempt_detail = "storage_busy"
                raise
            except OSError:
                attempt_detail = "storage_unavailable"
                raise
            result = admitted.get("outcome", "") if isinstance(admitted, dict) else str(admitted)
            reason = admitted.get("reason", "") if isinstance(admitted, dict) else ""
            if result in {"stored", "duplicate"}:
                overflow_reconciliation.note_event(strategy, link, "admitted", feed_url=feed_url)
                try:
                    staging.remove(strategy, link)
                except (OSError, ValueError, TypeError):
                    pass
            else:
                attempt_detail = {
                    "full": "capacity_full", "invalid": reason or "journal_invalid",
                    "unadmitted": reason or "storage_unavailable",
                    "active": reason or "existing_active",
                }.get(result, reason or "unknown")
                staged = _stage_unadmitted(
                    strategy, link, initial,
                    initial_attempts=session.initial_attempts if session.scored else 0,
                    retry_at=session.budget_retry_at, detail=attempt_detail,
                    isolated=session.isolated,
                )
                if staged not in {"stored", "duplicate"}:
                    attempt_detail = _detail_with_staging(attempt_detail, staged)
                _last_head_deferral.set((strategy, link, attempt_detail))
                logger.warning("[NaturalContinuation] admission=%s; remains deferred", result)
        return outcome
    except ContinuationTerminalUnscored:
        return None, TERMINAL_UNSCORED
    except (ContinuationDeferred, OSError) as exc:
        if invoking and session.record is None and isinstance(exc, OSError):
            raise
        if not attempt_detail and session.record is None and not invoking:
            attempt_detail = _lock_failure_detail(strategy, link, exc)
        if attempt_detail:
            if capture and session.record is None:
                payload = _overflow_payload(entry, prompt, feed_url, few_shot_context)
                staged = _stage_unadmitted(
                    strategy, link, payload,
                    initial_attempts=session.initial_attempts if session.scored else 0,
                    retry_at=session.budget_retry_at, detail=attempt_detail,
                    isolated=session.isolated,
                )
                if staged not in {"stored", "duplicate"}:
                    attempt_detail = _detail_with_staging(attempt_detail, staged)
            _last_head_deferral.set((strategy, link, attempt_detail))
        # Never include original text, model messages, credentials or the URL.
        logger.warning("[NaturalContinuation] unavailable=%s; remains deferred", type(exc).__name__)
        return None, DEFERRED
    finally:
        _active.reset(token)


def before_score(cfg=None):
    """Reserve one whole pipeline round durably BEFORE any model request."""
    session = _active.get()
    if session is None:
        return
    if session.record is None:
        session.scored = True
        return
    data = session.record.data
    if data["state"] == "completed":
        raise ContinuationCompletedWithoutVerdict("completed identity has no reusable verdict")
    if data["state"] in store.TERMINAL_STATES or data.get("manual_review"):
        raise ContinuationTerminalUnscored(data["state"])
    if store.effective_age(data, time.time()) >= store.TTL_SECONDS:
        store.stop_record(session.record, "expired", time.time())
        raise ContinuationTerminalUnscored("expired")
    if data["attempts"] >= store.MAX_ATTEMPTS:
        data["state"] = "exhausted"
        data["updated_at"] = time.time()
        session.record.save(data)
        raise ContinuationTerminalUnscored("exhausted")
    if data["next_attempt_at"] > time.time():
        raise ContinuationDeferred("not due")
    session.awaiting_admission = True
    if llm_budget.status(cfg) == "disabled":
        reserve_admitted_round()


def reserve_admitted_round():
    """Checkpoint once under the identity lock before an admitted SDK dispatch."""
    session = _active.get()
    if session is None or not session.awaiting_admission:
        return
    data = session.record.data
    data.update(state="running", attempts=data["attempts"] + 1, updated_at=time.time())
    data.pop("budget_retry_at", None)
    data["next_attempt_at"] = time.time() + 60 * data["attempts"]
    session.record.save(data)
    session.scored = True
    session.awaiting_admission = False


def defer_for_budget(retry_at, initial_attempts):
    session = _active.get()
    if session is not None:
        session.budget_retry_at = max(time.time(), retry_at)
        session.initial_attempts = initial_attempts
    raise ContinuationDeferred("daily model budget")


def before_uncommitted_work():
    """Allow committed reuse, but never revive terminal/expired pending writes."""
    session = _active.get()
    if session is None or session.record is None:
        return
    data = session.record.data
    if data["state"] == "completed":
        raise ContinuationCompletedWithoutVerdict("completed identity has no reusable verdict")
    if data["state"] in store.TERMINAL_STATES or data.get("manual_review"):
        raise ContinuationTerminalUnscored(data["state"])
    if store.effective_age(data, time.time()) >= store.TTL_SECONDS:
        store.stop_record(session.record, "expired", time.time())
        raise ContinuationTerminalUnscored("expired")
    if data["next_attempt_at"] > time.time():
        raise ContinuationDeferred("not due")


def before_source_rejection():
    """A changed/bad arrival cannot disguise a failed terminal identity as filtered."""
    session = _active.get()
    if session is None or session.record is None:
        return
    data = session.record.data
    if data["state"] in store.TERMINAL_STATES - {"completed"} or data.get("manual_review"):
        raise ContinuationTerminalUnscored(data["state"])


def durable_attempt():
    session = _active.get()
    if session is None or session.record is None:
        return None
    return session.record.data["attempts"]


def exhaust_without_verdict():
    """Close the locked journal after its last paid round produced no score."""
    session = _active.get()
    data = session.record.data
    data.update(state="exhausted", updated_at=time.time())
    session.record.save(data)
    raise ContinuationTerminalUnscored("exhausted")


def current_processing_metadata():
    """Describe the locked journal actually used by this processing execution.

    Read after the processor finishes, so the attempt includes any durable
    reservation. Reuse keeps the existing count; it never becomes a new model
    attempt. An initial deferral is traced before journal admission completes.
    """
    session = _active.get()
    if session is None or session.record is None:
        return {"continuation_key": "", "continuation_attempt": None}
    data = session.record.data
    return {
        "continuation_key": data["article_key"],
        "continuation_attempt": data["attempts"],
    }


def note_deferred_attempt(attempt):
    session = _active.get()
    if session is not None and session.record is None:
        session.initial_attempts = attempt


def freeze_write(value):
    """A completed decision survives write failure/restart without more models."""
    session = _active.get()
    if session is None:
        return
    if session.record is not None:
        data = session.record.data
        if data["state"] in store.TERMINAL_STATES:
            raise ContinuationTerminalUnscored(data["state"])
        data.update(state="commit_pending", frozen_result=value, updated_at=time.time())
        session.record.save(data)
        return
    if not session.payload or not session.strategy or not session.link:
        return
    attempts = 1 if session.scored else session.initial_attempts
    try:
        stored = staging.stage(
            session.strategy, session.link, session.payload,
            initial_attempts=attempts, reason="commit_pending",
            frozen_result=value, isolated=session.isolated,
        )
    except (OSError, ValueError, TypeError):
        stored = "unavailable"
    if stored == "stored":
        session.frozen_staged = copy.deepcopy(value)
    elif stored != "duplicate":
        logger.warning("[NaturalContinuation] frozen result staging unavailable (%s)", stored)


def pending_write():
    session = _active.get()
    if session is None or session.record is None:
        return None
    return session.record.data.get("frozen_result")


def bound_feed():
    session = _active.get()
    if session is not None and session.record is not None:
        return session.record.data.get("payload", {}).get("feed_url")
    return None


def _committed_identities(identities):
    """Only a reusable ledger decision can take over from a completion tombstone."""
    from db.query_support import locked_read_connection

    confirmed = set()
    try:
        with locked_read_connection() as conn:
            size = max(1, min(400, conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) // 2))
            for offset in range(0, len(identities), size):
                batch = identities[offset:offset + size]
                values = ",".join("(?,?)" for _ in batch)
                rows = conn.execute(
                    "WITH requested(strategy, link) AS (VALUES " + values + ") "
                    "SELECT requested.strategy, requested.link, ("
                    "SELECT signal.score_path FROM backtest_signals AS signal "
                    "WHERE signal.link = requested.link AND signal.strategy_version = requested.strategy "
                    "ORDER BY signal.available_at DESC, signal.id DESC LIMIT 1"
                    ") FROM requested",
                    [value for identity in batch for value in identity],
                )
                for strategy, link, path in rows:
                    if normalize_score_path(path) in RECOGNIZED_SCORE_PATHS:
                        confirmed.add((strategy, link))
    except (OSError, sqlite3.Error):
        logger.warning("[NaturalContinuation] ledger unavailable, retaining completion records")
        return set()
    return confirmed


def _configured_feed_sets(cfg):
    from db.database import DB

    enabled, configured = set(), set()
    for feed in cfg.get("feeds", []) or []:
        if not isinstance(feed, dict):
            continue
        url = str(feed.get("url") or "").strip()
        if not url:
            continue
        canonical = DB.canonical_feed_url(cfg, url)
        configured.add(canonical)
        if feed.get("enabled", True):
            enabled.add(canonical)
    return configured, enabled


def _sync_pause_state(cfg, now):
    configured, enabled = _configured_feed_sets(cfg)
    try:
        store.sync_pause_state(
            str(cfg.get("scoring_strategy_version") or ""),
            enabled, configured - enabled, now=now,
        )
    except (OSError, ValueError):
        logger.warning("[NaturalContinuation] pause state unavailable")


def resume_continuations(cfg, *, run_entry):
    """One bounded batch; never fetch sources, create tasks or run extra rounds."""
    from db.database import DB
    from services.news_processing_trace import current_refresh_id, processing_origin

    result = {
        "attempted": 0, "completed": 0, "deferred": 0, "terminal_unscored": 0,
        "missing_verdict": 0, "errors": 0,
    }
    strategy = str(cfg.get("scoring_strategy_version") or "")
    if not strategy and not store.journal_directory().exists():
        return result
    terminal_counts = {}
    terminalized = []
    _sync_pause_state(cfg, time.time())
    try:
        promoted_before = staging.promote(strategy, isolated=None)
    except (OSError, ValueError, TypeError):
        promoted_before = {"promoted": 0, "errors": 1}
        logger.warning("[NaturalContinuation] overflow staging promotion unavailable")
    try:
        jobs = store.pending(
            strategy, terminal_counts=terminal_counts,
            confirm_committed=_committed_identities, terminalized=terminalized,
        )
    except (OSError, ValueError):
        logger.warning("[NaturalContinuation] pending journal unavailable")
        result["terminal_unscored"] = sum(terminal_counts.values())
        result["errors"] = 1
        return result
    result["terminal_unscored"] = sum(terminal_counts.values())
    for old_strategy, old_link, old_feed in terminalized:
        overflow_reconciliation.note_event(
            old_strategy, old_link, "terminal_unscored", feed_url=old_feed,
        )
    configured, enabled = _configured_feed_sets(cfg)
    for job in jobs:
        saved = job["payload"]
        try:
            if saved["feed_url"] not in enabled:
                if saved["feed_url"] in configured:
                    continue
                with store.locked_record(strategy, job["link"]) as record:
                    if record and store.stop_record(record, "contract_changed", time.time()):
                        result["terminal_unscored"] += 1
                        overflow_reconciliation.note_event(
                            strategy, job["link"], "terminal_unscored",
                            feed_url=saved["feed_url"],
                        )
                continue
            result["attempted"] += 1
            with processing_origin("natural_continuation", current_refresh_id()):
                outcome = run_entry(
                    _entry(saved, job["link"]), DB.get_recent_entries(cfg=cfg), saved["prompt"], cfg,
                    feed_url=saved["feed_url"], few_shot_context=saved.get("few_shot_context", ""),
                )
            outcome_key = {
                DEFERRED: "deferred", TERMINAL_UNSCORED: "terminal_unscored",
                MISSING_VERDICT_REASON: "missing_verdict",
            }.get(outcome[1], "completed")
            result[outcome_key] += 1
            if outcome_key == "missing_verdict":
                result["terminal_unscored"] += 1
        except CommittedVerdictUnavailable as exc:
            result["missing_verdict"] += 1
            result["terminal_unscored"] += 1
            logger.warning("[NaturalContinuation] committed verdict unavailable (%s); isolated", exc.reason)
        except Exception:
            result["errors"] += 1
            logger.warning("[NaturalContinuation] execution failed; journal retained")
    try:
        promoted_after = staging.promote(strategy)
    except (OSError, ValueError, TypeError):
        promoted_after = {"promoted": 0, "errors": 1}
        logger.warning("[NaturalContinuation] overflow staging promotion unavailable")
    result["staging"] = {
        "promoted_before": promoted_before, "promoted_after": promoted_after,
    }
    try:
        store.compact_journal()
    except (OSError, ValueError):
        logger.warning("[NaturalContinuation] drained journal compaction unavailable")
    try:
        result["remaining"] = store.overview(strategy)
    except OSError:
        result["errors"] += 1
        logger.warning("[NaturalContinuation] remaining work could not be counted")
    return result


def remaining_overview(cfg):
    """Journal counts after feed write-backs; ``None`` when they are unknown.

    ``resume_continuations`` snapshots ``remaining`` before the feeds run, so an
    entry deferred by a feed would still be reported as an empty queue. Refresh
    calls this again at the end so the recorded attempt describes the journal it
    actually leaves behind. An unreadable journal stays unknown instead of
    reusing the stale pre-feed counts.
    """
    strategy = str(cfg.get("scoring_strategy_version") or "")
    if not strategy and not store.journal_directory().exists():
        return None
    try:
        _sync_pause_state(cfg, time.time())
        return store.overview(strategy)
    except OSError:
        logger.warning("[NaturalContinuation] remaining work could not be counted after feeds")
        return None
