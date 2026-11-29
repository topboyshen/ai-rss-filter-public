"""Conservative text comparison for read-only news displays."""
import re


# Retain the wire date, bracketed company names, numbers, units and signs.
_WIRE_NAME = re.compile(r"^(?:财联社|格隆汇|华尔街见闻|金十数据)(?=\s*\d{1,2}月\d{1,2}日电)")
_PUNCTUATION = str.maketrans({"，": ",", "：": ":", "％": "%"})


def display_copy_key(article, timestamp, *, distinguish_wire=False, compare_direction=True):
    title = article.get("raw_title") or article.get("title")
    try:
        timestamp = int(timestamp or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    if not isinstance(title, str) or timestamp <= 0:
        return None
    title = " ".join(title.split())
    if not title or title.endswith(("…", "...")):
        return None
    if not distinguish_wire:
        if len(title) < 12:
            return None
        title = _WIRE_NAME.sub("", title).strip().translate(_PUNCTUATION)
    # The day prevents recurring releases from collapsing across editions.
    day = (timestamp + 8 * 3600) // 86400
    evidence = tuple(str(article.get(k) or "") for k in ("raw_content", "content"))
    direction = str(article.get("direction") or "") if compare_direction else ""
    return day, title, evidence, direction
