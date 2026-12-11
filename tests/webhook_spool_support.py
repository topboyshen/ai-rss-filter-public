"""Synthetic deliveries and worker transitions shared by the spool tests."""

import time
from concurrent.futures import Future


def _task(number=1):
    return {
        "feed_url": "https://example.com/feed",
        "entries": [
            {
                "title": f"entry-{number}",
                "url": f"https://example.com/{number}",
                "content": "content",
            }
        ],
    }


def _pending_files(webhook_queue):
    directory = webhook_queue._ensure_spool_dir()
    return sorted(
        path
        for path in directory.glob("*.json")
        if webhook_queue._is_digest(path.stem)
    )


def _claim(webhook):
    claimed = webhook._claim_next_spooled_task(now=time.time() + 100_000)
    assert claimed is not None
    return claimed


def _finish(webhook, path, envelope, outcome):
    future = Future()
    if isinstance(outcome, BaseException):
        future.set_exception(outcome)
    else:
        future.set_result(outcome)
    assert webhook._webhook_slots.acquire(blocking=False)
    webhook._finish_spooled_task(future, path, envelope["digest"], envelope["owner"])


def _clear_owner_memory(webhook):
    """Spool files survive a worker restart while process-local ownership does not."""
    with webhook._webhook_inflight_lock:
        webhook._webhook_inflight.clear()
        webhook._webhook_claims.clear()
        webhook._webhook_retry_state.clear()
