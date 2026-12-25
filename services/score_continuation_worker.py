"""Drain due natural-score continuation entries on a short timer.

``refresh._execute_feed_refresh`` runs one continuation batch before it starts
fetching feeds.  An entry deferred later in that round, or created by a feed
that finishes after the batch, would otherwise wait for the next full round
(up to roughly two hours).  This worker runs the same bounded batch on its own
timer so the journal is drained between refreshes.

The batch never fetches sources, creates tasks, or starts a new refresh.  If a
full refresh is already running, the tick is skipped; the refresh owns the
scoring lane and its own continuation batch.
"""

from __future__ import annotations

import logging
import os
import threading
import uuid

from services.admission_fence import AdmissionClosed, guarded

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_SECONDS = 600
MIN_INTERVAL_SECONDS = 60
MAX_INTERVAL_SECONDS = 3600
DEFAULT_INITIAL_DELAY_SECONDS = 30

_INTERVAL_ENV = "AI_FILTER_SCORE_CONTINUATION_INTERVAL_SECONDS"
_INITIAL_DELAY_ENV = "AI_FILTER_SCORE_CONTINUATION_INITIAL_DELAY_SECONDS"


def _bounded_seconds(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, value))


def interval_seconds() -> int:
    return _bounded_seconds(
        _INTERVAL_ENV,
        DEFAULT_INTERVAL_SECONDS,
        MIN_INTERVAL_SECONDS,
        MAX_INTERVAL_SECONDS,
    )


def initial_delay_seconds() -> int:
    return _bounded_seconds(
        _INITIAL_DELAY_ENV,
        DEFAULT_INITIAL_DELAY_SECONDS,
        0,
        MAX_INTERVAL_SECONDS,
    )


def _refresh_running() -> bool:
    from services.refresh_state import is_refresh_job_running

    return is_refresh_job_running()


def _resolve_cfg():
    from core.config import cfg
    from core.user_feedback import resolve_scoring_contract

    return resolve_scoring_contract(cfg(), register_snapshot=False)


def _run_batch(cfg):
    from services.refresh import run_continuations_batch

    return run_continuations_batch(cfg, refresh_id=uuid.uuid4().hex)


def _publish_live_queue(cfg) -> None:
    """Record the journal as it is after this tick so readiness is not frozen."""
    from services.refresh import publish_live_queue

    publish_live_queue(cfg)


def _refresh_execution_lock():
    from services.refresh import refresh_execution_lock

    return refresh_execution_lock()


@guarded("score_continuations_timer", kind="intake")
def run_once(*, cfg=None):
    """Run one bounded batch only while owning the shared writer lane."""
    with _refresh_execution_lock() as acquired:
        if not acquired:
            retry = min(60, interval_seconds())
            logger.info("[ScoreContinuation] skipped: refresh execution lock busy")
            return {"skipped": "refresh_execution_lock_busy", "retry_after_seconds": retry}
        if _refresh_running():
            return {"skipped": "refresh_running"}
        if cfg is None:
            cfg = _resolve_cfg()
        result = _run_batch(cfg)
        if isinstance(result, dict) and result.get("skipped"):
            logger.info("[ScoreContinuation] skipped: %s", result.get("skipped"))
            return result
        _publish_live_queue(cfg)
        logger.info(
            "[ScoreContinuation] attempted=%d completed=%d deferred=%d "
            "terminal_unscored=%d errors=%d remaining=%s",
            result.get("attempted", 0),
            result.get("completed", 0),
            result.get("deferred", 0),
            result.get("terminal_unscored", 0),
            result.get("errors", 0),
            result.get("remaining"),
        )
        return result


@guarded("telegram_article_timer", kind="drain")
def _drain_article_notifications(cfg):
    from core.notifier import drain_due_notices

    drain_due_notices(cfg)


def _retry_article_notifications():
    from core.config import cfg

    current = cfg()
    if current.get("telegram", {}).get("enabled"):
        _drain_article_notifications(current)


def _loop(stop: threading.Event, *, run_once_fn=None) -> None:
    run = run_once_fn or run_once
    delay = initial_delay_seconds()
    if delay and stop.wait(delay):
        return
    while not stop.is_set():
        delay = interval_seconds()
        try:
            outcome = run()
            if isinstance(outcome, dict) and outcome.get("skipped") == "refresh_execution_lock_busy":
                retry = outcome.get("retry_after_seconds")
                if type(retry) in (int, float) and retry > 0:
                    delay = min(delay, max(1, int(retry)))
        except AdmissionClosed:
            logger.info("[ScoreContinuation] held by admission fence")
        except Exception:
            # A scoring or database failure must not kill the timer; the
            # journal keeps the record for the next tick.
            logger.exception("[ScoreContinuation] batch failed; timer retained")
        try:
            _retry_article_notifications()
        except AdmissionClosed:
            pass
        except Exception:
            logger.exception("Telegram outbox recovery tick failed")
        if stop.wait(delay):
            break


def start_score_continuation_worker(stop: threading.Event | None = None) -> threading.Thread:
    """Start the daemon timer; the caller's stop event ends it."""
    event = stop if stop is not None else threading.Event()
    thread = threading.Thread(
        target=_loop,
        args=(event,),
        name="score-continuation",
        daemon=True,
    )
    thread.start()
    logger.info(
        "[ScoreContinuation] worker started interval=%ss initial_delay=%ss",
        interval_seconds(),
        initial_delay_seconds(),
    )
    return thread
