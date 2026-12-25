"""Presentation-only helpers for the homepage's news reading surface."""

import re

from utils.helpers import plain_text_from_markup


def preferred_news_title(raw_title: str = "", title: str = "") -> str:
    """Clean persisted title candidates without clipping or inventing text."""
    def clean(value):
        text = plain_text_from_markup(value)
        text = re.sub(r'^\[⭐[\d.]+\s*[^\]]*\]\s*', '', text)
        return re.sub(r'\s*💡.*$', '', text).strip()

    raw_clean, title_clean = clean(raw_title), clean(title)
    if not raw_clean:
        return title_clean
    raw_stem, title_stem = raw_clean.removesuffix("…"), title_clean.removesuffix("…")
    if title_stem.startswith(raw_stem) and len(title_stem) > len(raw_stem):
        return title_clean
    return raw_clean


def _reading_owner_timestamp(entry: dict) -> int:
    """Mirror the deduper's forgiving timestamp rank after card preparation."""
    try:
        return int(entry.get("created_at") or entry.get("time") or entry.get("time_ts") or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _same_reading_identity(candidate: dict, selected: dict) -> bool:
    """Legacy title groups cross links; unresolved persisted IDs must not."""
    source_id = str(candidate.get("event_id") or "")
    selected_id = str(selected.get("event_id") or "")
    if selected_id:
        return source_id == selected_id
    if not source_id:
        return True
    return candidate.get("link") == selected.get("link")


def _bound_score_source_version(entry: dict, field: str, value) -> str:
    """An unbound or malformed cached sidecar cannot establish provenance."""
    sources = entry.get("_score_sources")
    source = sources.get(field) if isinstance(sources, dict) else None
    if not isinstance(source, dict) or "value" not in source or source["value"] != value:
        return ""
    return str(source.get("version") or "").strip()


def _restore_score_sources(entry: dict, owners: list[dict]) -> dict:
    """Keep display-score ownership and restore swapped semantic provenance.

    Dedupe preserves ``importance_score`` from its first copy but replaces
    direction/logic with its semantic owner. Never copy a whole sidecar from
    the freshest publisher or treat conflicting owner identities as current.
    """
    sources = dict(entry.get("_score_sources") or {})
    for field in ("direction", "logic"):
        identities = {
            _bound_score_source_version(owner, field, owner.get(field))
            for owner in owners if owner.get("logic") == entry.get("logic")
        }
        sources[field] = {
            "version": next(iter(identities)) if len(identities) == 1 else "",
            "value": entry.get(field),
        }
    return sources


def _score_contract_state(entry: dict, current_version: str) -> str:
    """Compare full identities bound to the supplied, actually displayed values."""
    if not current_version:
        return "unknown"
    versions = []
    values = {"score": entry.get("importance_score", entry.get("score", 0)),
              "direction": entry.get("direction"), "logic": entry.get("logic")}
    for field, value in values.items():
        version = _bound_score_source_version(entry, field, value)
        if not version:
            return "unknown"
        versions.append(version)
    return "current" if all(version == current_version for version in versions) else "historical"


def attach_score_contract_labels(entries: list[dict], cfg: dict) -> list[dict]:
    """Prepare pure display metadata; do not change scoring or public selection."""
    current = str((cfg or {}).get("scoring_strategy_version") or "").strip()
    return [{**entry, "_score_contract_current_version": current,
             "_score_contract_state": _score_contract_state(entry, current)}
            for entry in entries]


def score_contract_label(entry: dict) -> str:
    """Missing cached provenance is unknown, never a default current result."""
    labels = {"current": "当前评分契约", "historical": "历史评分，未按当前契约重算"}
    return "评分来源：" + labels.get(
        _score_contract_state(entry, str(entry.get("_score_contract_current_version") or "")),
        "评分契约未记录，当前有效性未知",
    )


def restore_reading_titles(selected: list[dict], candidates: list[dict]) -> list[dict]:
    """Reattach full titles to their scoring owner after unchanged deduplication.

    Dedupe owns compact ``title`` and scoring fields, while its freshest copy
    owns the link/source/time. A display-only sidecar must follow the scoring
    owner rather than whichever copy happened to be seen first. This lookup
    changes no selection, identity, mapping, or stored input fields.
    """
    semantic_fields = ("title", "raw_title", "score", "direction")
    restored = []
    for entry in selected:
        owners = [
            candidate for candidate in candidates
            if all(candidate.get(field) == entry.get(field) for field in semantic_fields)
            and _same_reading_identity(candidate, entry)
        ]
        newest = max((_reading_owner_timestamp(owner) for owner in owners), default=0)
        titles = {
            preferred_news_title(title=owner.get("_reading_title")) or preferred_news_title(
                owner.get("raw_title", ""), owner.get("title", "")
            )
            for owner in owners if _reading_owner_timestamp(owner) == newest
        }
        # Equal semantic ranks with conflicting full titles cannot establish an
        # owner. Keep selected source text; never infer an unseen continuation.
        title = next(iter(titles)) if len(titles) == 1 else preferred_news_title(
            entry.get("raw_title", ""), entry.get("title", "")
        )
        result = {**entry, "_reading_title": title}
        if "_score_sources" in entry or any("_score_sources" in owner for owner in owners):
            result["_score_sources"] = _restore_score_sources(entry, owners)
        restored.append(result)
    return restored
