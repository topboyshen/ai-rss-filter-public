"""Attach title mentions after news selection in one read-only batch."""

import logging

logger = logging.getLogger(__name__)
_MENTIONS_KEY = "_title_equity_mentions"


def attach_title_mentions(entries: list[dict]) -> list[dict]:
    """Bind one batch result to each final source title, never a display title."""
    if not entries:
        return []
    titles = [str(entry.get("raw_title") or "") for entry in entries]
    try:
        from db.database import get_direct_equity_mentions_batch

        results = get_direct_equity_mentions_batch(titles)
        if len(results) != len(titles):
            raise ValueError("Title mention batch length mismatch")
    except Exception as exc:
        # Log only the failure class. Titles and database paths stay private.
        logger.warning("Title mentions unavailable (%s)", type(exc).__name__)
        results = [{} for _ in titles]
    attached = []
    for entry, title, result in zip(entries, titles, results):
        if not isinstance(result, dict) or result.get("raw_title") != title:
            result = {
                "raw_title": title, "status": "unavailable", "mentions": [],
                "reason": "master_unavailable" if title.strip() else "missing_title",
            }
        attached.append({**entry, _MENTIONS_KEY: result})
    return attached
