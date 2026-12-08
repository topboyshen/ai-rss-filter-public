"""Refresh readiness predicates shared by the writer and read models."""

from __future__ import annotations


def rss_overflow_sampling_enabled(config: dict | None) -> bool:
    """Whether configured per-source RSS caps are accepted as sampling."""
    readiness = (config or {}).get("readiness")
    if not isinstance(readiness, dict):
        return False
    return bool(readiness.get("accept_rss_overflow", False))


def deferred_only_partial(
    attempt: dict | None, *, accept_rss_overflow: bool = False
) -> bool:
    """A partial refresh caused only by durably queued scoring is not degraded.

    Deferred entries are retried by the continuation worker.  They remain
    visible in ``score_deferred_entries`` and the continuation journal, but
    they should not page as a failed collection while no terminal or source
    error exists.  The full source pull did complete, so the refresh timestamp
    may advance even though the scoring status stays partial.

    ``accept_rss_overflow`` treats the configured per-source entry cap as
    sampling: refused entries stay visible in ``rss_overflow_unadmitted`` and
    readiness warnings, but they do not make the collection incomplete.  An
    unadmitted scoring deferral still does.
    """
    if not isinstance(attempt, dict) or attempt.get("status") != "partial":
        return False
    rejected = ["failed_sources", "entry_errors", "score_deferred_unadmitted"]
    if not accept_rss_overflow:
        rejected.append("rss_overflow_unadmitted")
    if any(int(attempt.get(key) or 0) for key in rejected):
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
    remaining = continuation.get("remaining")
    active = int(remaining.get("active") or 0) if isinstance(remaining, dict) else 0
    return bool(
        int(attempt.get("score_deferred_entries") or 0)
        or int(attempt.get("rss_overflow_pending") or 0)
        or int(continuation.get("deferred") or 0)
        or active
    )
