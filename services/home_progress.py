"""Worker-published counts for the reader. The web process only validates a file."""
from __future__ import annotations

import json
import logging
import time

from services import dashboard_snapshots as store, home_snapshots as home
from services.ingestion_status import describe_refresh_coverage
from services.refresh_state import LIVE_QUEUE_META_KEY, LIVE_QUEUE_STALE_SECONDS, deferred_only_partial, parse_live_queue

logger = logging.getLogger(__name__)
FILE = "home-collection-progress-v1.json"
HEADER = "X-Collection-Progress"


def _count(value):
    return type(value) is int and 0 <= value <= 10_000_000


def _queue(raw, attempt, now):
    finished = attempt["finished_at"]
    parsed = parse_live_queue(raw)
    if not parsed or not finished <= parsed["as_of"] <= now:
        return []
    summary = parsed["summary"]
    staging = summary.get("staging")
    if not isinstance(staging, dict) or staging.get("unreadable") != 0:
        return []
    counts = [summary["active"], staging.get("staged")]
    if not all(_count(value) for value in counts):
        return []
    if not any(counts):
        # A drained queue alone must not obscure parse failures or lost work.
        last = summary.get("last_unscored_at")
        if (summary["quarantined"] or (summary["unscored_terminal"] and
                (not last or last >= attempt["started_at"])) or any(staging.get(key) for key in
                ("manual_review", "expired", "invalid", "contract_changed", "quarantined"))):
            return []
        if (attempt["status"] == "partial" and not attempt["failed_sources"]
                and not deferred_only_partial(attempt)):
            return []
    return [int(parsed["as_of"]), *counts]


def project(attempt, live, now):
    if describe_refresh_coverage(attempt, now=now)[0] in ("unknown", "noop"):
        return None
    failed = attempt["failed_sources"]
    not_queued = attempt.get("score_deferred_unadmitted", 0) + attempt.get("rss_overflow_unadmitted", 0)
    if not _count(failed) or not _count(not_queued):
        return None
    finished = attempt["finished_at"]
    return [finished, failed, not_queued, *_queue(live, attempt, now)]


def publish(get_meta, *, clock=time.time, live_available=True):
    """Never block collection on a public status projection."""
    if not home.home_projections_enabled():
        return
    try:
        directory = home.home_snapshot_directory()
        store._ensure_directory(directory)
        target = directory / FILE
        home._validate_existing_target(target)
        raw = get_meta("last_refresh_result")
        attempt = json.loads(raw) if isinstance(raw, str) and len(raw) <= 64_000 else None
        live = get_meta(LIVE_QUEUE_META_KEY) if live_available else None
        data = project(attempt, live, clock())
        home._atomic_write_bytes(directory, target, json.dumps(data or []).encode())
    except Exception as exc:
        logger.warning("Collection progress unavailable (%s)", type(exc).__name__)


def header(*, clock=time.time):
    """Only integers cross the boundary. A stale queue must not look drained."""
    try:
        directory = home.home_snapshot_directory()
        store._validate_directory(directory)
        raw = store._read_bounded_file(directory / FILE)
        if len(raw) > 128:
            return {}
        values = json.loads(raw)
        if not isinstance(values, list) or len(values) not in (3, 6):
            return {}
        finished, failed, not_queued, *queue = values
        now = clock()
        if type(finished) is not int or not 0 < finished <= now or not all(map(_count, (failed, not_queued))):
            return {}
        if queue and not (
            type(queue[0]) is int and finished <= queue[0] <= now
            and now - queue[0] <= LIVE_QUEUE_STALE_SECONDS and all(map(_count, queue[1:]))
        ):
            values = values[:3]
        return {HEADER: "v1," + ",".join(map(str, values))}
    except Exception:
        return {}
