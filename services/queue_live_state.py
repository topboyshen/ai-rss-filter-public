"""Read-only live view of the natural-score continuation journal for readiness.

Kept outside the strategy-fingerprinted modules on purpose: it only counts
journal records for /readiness and never influences scoring, so adding it must
not change ``core.config._strategy_code_fingerprint``.
"""

from __future__ import annotations

import logging

from services import natural_score_continuations as store

logger = logging.getLogger(__name__)


UNSCORED_TERMINAL_STATES = store.TERMINAL_STATES - {"completed"}


def live_summary(strategy, *, now=None) -> dict:
    """One read-only pass that describes the journal as it is right now.

    Unlike ``overview`` this also reports the newest work that ended without a
    verdict (``last_unscored_at``) and the age of the oldest active record, so a
    reader can tell "drained" from "dropped" without keeping a refresh-time
    snapshot.  It never writes, creates files, or mutates expired records.
    """
    if isinstance(strategy, dict):
        strategy = strategy.get("scoring_strategy_version")
    if not isinstance(strategy, str) or not strategy.strip():
        raise store.ContinuationInvalid("current strategy is required")
    strategy, now = strategy.strip(), store._now(now)
    result = {"total": 0, "active": 0, "due": 0, "terminal": 0, "unscored_terminal": 0, "manual_review": 0,
              "last_unscored_at": None, "oldest_active_age_seconds": None}
    result.update({state: 0 for state in sorted(store.TERMINAL_STATES)})
    directory = store.journal_directory()
    oldest = None
    for path in store._paths(directory):
        try:
            data = store._read(path)
        except FileNotFoundError:
            continue
        result["total"] += 1
        state = data["state"]
        if state in store.TERMINAL_STATES:
            result["terminal"] += 1
            result[state] += 1
            if state in UNSCORED_TERMINAL_STATES:
                result["unscored_terminal"] += 1
                stamp = float(data["updated_at"])
                if result["last_unscored_at"] is None or stamp > result["last_unscored_at"]:
                    result["last_unscored_at"] = stamp
        else:
            result["active"] += 1
            created = float(data["created_at"])
            oldest = created if oldest is None else min(oldest, created)
            if data.get("manual_review"):
                result["manual_review"] += 1
                continue
            if (data["strategy_version"] == strategy and now - created < store.TTL_SECONDS
                    and data["next_attempt_at"] <= now):
                result["due"] += 1
    if oldest is not None:
        result["oldest_active_age_seconds"] = max(0, int(now - oldest))
    result["quarantined"] = len(store._paths(directory / ".quarantine"))
    result["total"] += result["quarantined"]
    result["max_active"] = store.MAX_ACTIVE_RECORDS
    result["max_records"] = store.MAX_RECORDS
    try:
        from services import natural_overflow_staging as staging
        result["staging"] = staging.overview(strategy, now=now)
    except (OSError, ValueError, TypeError):
        result["staging"] = {"unreadable": 1}
    return result


def live_overview(cfg):
    """Current journal state for readiness; ``None`` when it cannot be read."""
    strategy = str(cfg.get("scoring_strategy_version") or "")
    if not strategy:
        return None
    try:
        return live_summary(strategy)
    except OSError:
        logger.warning("[NaturalContinuation] live queue state could not be read")
        return None
