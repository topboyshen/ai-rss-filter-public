"""Display-only title folding for read models.

Never scores, writes, merges stored event_id values, or calls a model.
Phase 1 folds punctuation/width/case variants that share one normalized
headline key. Phase 2 only adds a conservative "possible same event"
grouping inside daily/weekly report cards.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from typing import Any, Callable, Iterable, TypeVar

from utils.helpers import plain_text_from_markup

T = TypeVar("T")

# Numbers keep sign, decimals and units; comparison symbols stay as tokens.
# Other punctuation and whitespace are ignored so "，" and " " fold together.
SIGN_TRANSLATION = str.maketrans({
    "\u2212": "-", "\u2013": "-", "\u2014": "-",
    "\u2266": "≤", "\u2267": "≥", "\u2a7d": "≤", "\u2a7e": "≥",
})
_SIGN_TRANSLATION_CHARS = tuple(map(chr, SIGN_TRANSLATION))
KEY_TOKEN_RE = re.compile(
    r"[+-]?\d+(?:[.,]\d+)*(?:[%‰‱]|bp|bps)?|[^\W\d_]+|[%‰‱$¥€£°]|[<>=≤≥≠]"
)
_NUMBER_TOKEN_RE = re.compile(
    r"[+-]?\d+(?:[.,]\d+)*(?:[%‰‱]|bp|bps)?"
)
# Party denial / correction cues. Asymmetry blocks Phase-2 grouping.
_DENIAL_MARKER_RE = re.compile(
    r"否认|辟谣|澄清|不实|失实|不属实|更正|勘误|没有此事|纯属谣言|子虚乌有|并非事实"
)
# Equal-length 1–2 character swaps that change the subject, not cosmetics.
_MICRO_DIFF_PAIRS = frozenset({
    frozenset(("子", "母")),
    frozenset(("东", "南")),
    frozenset(("东", "北")),
    frozenset(("南", "北")),
    frozenset(("东", "西")),
    frozenset(("南", "西")),
    frozenset(("北", "西")),
})
_POSSIBLE_SAME_NOTE = (
    "可能为同一事件（按标题相似归并，不是已确认的事件身份）"
)
# High bars: do not relax to catch specific 2026-12-06 wording pairs.
_PHASE2_RATIO_MIN = 0.90
_PHASE2_JACCARD_MIN = 0.75
_PHASE2_LENGTH_MIN = 0.85


def _headline_key_text(text: object) -> str:
    value = unicodedata.normalize("NFKC", plain_text_from_markup(text or ""))
    if any(sign in value for sign in _SIGN_TRANSLATION_CHARS):
        value = value.translate(SIGN_TRANSLATION)
    return value.casefold()


def normalize_display_headline(text: object) -> str:
    """Width/case/punctuation-insensitive headline identity; numbers intact."""
    return " ".join(KEY_TOKEN_RE.findall(_headline_key_text(text)))


def number_token_set(text: object) -> frozenset[str]:
    return frozenset(_NUMBER_TOKEN_RE.findall(normalize_display_headline(text)))


def has_denial_marker(text: object) -> bool:
    return bool(_DENIAL_MARKER_RE.search(plain_text_from_markup(text or "")))


def _compact_chars(normalized: str) -> str:
    return "".join(normalized.split())


def _micro_diff_blocked(left: str, right: str) -> bool:
    """Block equal-length 1–2 character subject swaps (子公司/母公司, 华东/华南)."""
    a, b = _compact_chars(left), _compact_chars(right)
    if not a or not b or len(a) != len(b):
        return False
    diffs = [(a[i], b[i]) for i in range(len(a)) if a[i] != b[i]]
    if not diffs or len(diffs) > 2:
        return False
    return any(frozenset(pair) in _MICRO_DIFF_PAIRS for pair in diffs)


def _char_bigrams(normalized: str) -> set[str]:
    compact = _compact_chars(normalized)
    if len(compact) < 2:
        return {compact} if compact else set()
    return {compact[i:i + 2] for i in range(len(compact) - 1)}


def _subject_prefix_mismatch(left: str, right: str) -> bool:
    """Reject when the leading subject tokens clearly disagree."""
    left_tokens = left.split()
    right_tokens = right.split()
    if not left_tokens or not right_tokens:
        return False
    a, b = left_tokens[0], right_tokens[0]
    if a == b:
        return False
    # Shared long prefix is fine ("我国"/"我国…"); short divergent heads are not.
    if min(len(a), len(b)) >= 2 and a[:2] != b[:2]:
        # Allow when one token contains the other (publisher wire trim).
        if a in b or b in a:
            return False
        return True
    return False


def headlines_possibly_same(left: object, right: object) -> bool:
    """Conservative Phase-2 similarity. Prefer false negatives over false merges.

    Exact normalized equality is Phase-1 / identity-claim work. Phase-2 must not
    collapse cards merely because a mutable current event title now matches.
    """
    na = normalize_display_headline(left)
    nb = normalize_display_headline(right)
    if not na or not nb or na == nb:
        return False
    if number_token_set(na) != number_token_set(nb):
        return False
    if has_denial_marker(left) != has_denial_marker(right):
        return False
    shorter, longer = sorted((len(na), len(nb)))
    if longer == 0 or shorter / longer < _PHASE2_LENGTH_MIN:
        return False
    if _micro_diff_blocked(na, nb):
        return False
    if _subject_prefix_mismatch(na, nb):
        return False
    ratio = difflib.SequenceMatcher(None, na, nb).ratio()
    if ratio < _PHASE2_RATIO_MIN:
        return False
    # CJK headlines often tokenize as one unit; use character bigrams.
    ta, tb = _char_bigrams(na), _char_bigrams(nb)
    if not ta or not tb:
        return False
    jaccard = len(ta & tb) / len(ta | tb)
    return jaccard >= _PHASE2_JACCARD_MIN


def fold_by_normalized_headline(
    items: Iterable[T],
    *,
    title_of: Callable[[T], object],
    limit: int | None = None,
    count_attr: str | None = "display_copy_count",
) -> list[T]:
    """Keep the first item per normalized headline; fill until ``limit``.

    Callers must pass items already ordered by their display preference
    (report/card priority, else higher score then later timestamp). The first
    survivor of each key is the representative. Stored rows are not mutated
    beyond an optional copy-count attribute on mapping-like items.
    """
    selected: list[T] = []
    seen: dict[str, int] = {}
    for item in items:
        key = normalize_display_headline(title_of(item)) or f"__empty__:{id(item)}"
        index = seen.get(key)
        if index is not None:
            if count_attr and isinstance(selected[index], dict):
                current = selected[index].get(count_attr) or 1
                try:
                    selected[index][count_attr] = int(current) + 1
                except (TypeError, ValueError):
                    selected[index][count_attr] = 2
            continue
        if isinstance(item, dict):
            cloned = dict(item)
            if count_attr:
                cloned[count_attr] = 1
            selected.append(cloned)  # type: ignore[arg-type]
        else:
            selected.append(item)
        seen[key] = len(selected) - 1
        if limit is not None and len(selected) >= limit:
            break
    return selected


def fold_event_stream_items(
    items: list[dict[str, Any]], *, limit: int | None = None
) -> list[dict[str, Any]]:
    """Phase-1 fold for event radar / card stream dicts."""
    return fold_by_normalized_headline(
        items, title_of=lambda row: row.get("title") or "", limit=limit
    )


def fold_briefing_rows(
    rows: list[tuple], *, limit: int | None = None, title_index: int = 2
) -> list[tuple]:
    """Phase-1 fold for briefing/glance row tuples.

    Prefer ``raw_title`` (index 2) when present, else ``title`` (index 1).
    """

    def title_of(row: tuple) -> object:
        raw = row[title_index] if len(row) > title_index else ""
        title = row[1] if len(row) > 1 else ""
        return raw or title

    # Tuples are immutable; count_attr is skipped.
    return fold_by_normalized_headline(
        rows, title_of=title_of, limit=limit, count_attr=None
    )


def fold_possible_same_report_entries(
    entries: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Phase-2: cluster report cards by conservative title similarity.

    Matching is greedy against the cluster representative only (no weak
    global transitive closure). Returns (folded_entries, groups_folded).
    """
    clusters: list[dict[str, Any]] = []
    folded = 0
    for entry in entries:
        title = str(entry.get("title") or "")
        matched: dict[str, Any] | None = None
        for cluster in clusters:
            if headlines_possibly_same(title, cluster["title"]):
                matched = cluster
                break
        if matched is None:
            cloned = dict(entry)
            cloned.setdefault("possible_same_titles", [])
            cloned.setdefault("possible_same_event_ids", [])
            cloned.setdefault("possible_same_note", "")
            clusters.append(cloned)
            continue
        folded += 1
        alts = list(matched.get("possible_same_titles") or [])
        alt_ids = list(matched.get("possible_same_event_ids") or [])
        if title and title not in alts and title != matched.get("title"):
            alts.append(title)
        event_id = str(entry.get("event_id") or "")
        if event_id and event_id not in alt_ids and event_id != matched.get("event_id"):
            alt_ids.append(event_id)
        # Prefer the higher-priority (then later) card as the visible title.
        try:
            entry_priority = float(entry.get("priority") or 0)
            matched_priority = float(matched.get("priority") or 0)
        except (TypeError, ValueError):
            entry_priority = 0.0
            matched_priority = 0.0
        try:
            entry_latest = int(entry.get("latest_at") or 0)
            matched_latest = int(matched.get("latest_at") or 0)
        except (TypeError, ValueError):
            entry_latest = 0
            matched_latest = 0
        replace = (
            entry_priority > matched_priority
            or (
                entry_priority == matched_priority
                and entry_latest > matched_latest
            )
        )
        if replace:
            previous_title = str(matched.get("title") or "")
            previous_id = str(matched.get("event_id") or "")
            matched.update(dict(entry))
            if previous_title and previous_title not in alts and previous_title != matched.get("title"):
                alts.insert(0, previous_title)
            if previous_id and previous_id not in alt_ids and previous_id != matched.get("event_id"):
                alt_ids.insert(0, previous_id)
        matched["possible_same_titles"] = alts
        matched["possible_same_event_ids"] = alt_ids
        matched["possible_same_note"] = _POSSIBLE_SAME_NOTE
        # Display-only merge stats; do not invent stored identity links.
        try:
            matched["merged_group_count"] = max(
                int(matched.get("merged_group_count") or 1), 1
            ) + max(int(entry.get("merged_group_count") or 1), 1)
        except (TypeError, ValueError):
            matched["merged_group_count"] = 1 + len(alt_ids)
        try:
            matched["report_count"] = max(
                int(matched.get("report_count") or 0), 0
            ) + max(int(entry.get("report_count") or 0), 0)
        except (TypeError, ValueError):
            pass
        # Attach alternate sources without claiming one event_id.
        extra_sources = list(entry.get("sources") or [])
        if extra_sources:
            combined = list(matched.get("sources") or []) + extra_sources
            matched["sources"] = combined[:10]
    return clusters, folded


__all__ = [
    "KEY_TOKEN_RE",
    "SIGN_TRANSLATION",
    "fold_briefing_rows",
    "fold_by_normalized_headline",
    "fold_event_stream_items",
    "fold_possible_same_report_entries",
    "has_denial_marker",
    "headlines_possibly_same",
    "normalize_display_headline",
    "number_token_set",
]
