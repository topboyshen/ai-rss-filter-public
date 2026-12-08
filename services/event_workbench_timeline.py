"""Read-only timeline of the retained evidence for one canonical radar detail."""

from collections.abc import Callable
from typing import Any

from services.event_daily_report import _headline_correction_kind
from services.event_radar_query import _safe_external_url


def _timeline_entry(record, source, format_time):
    claim = record.get("claim_text") or ""
    return {
        "evidence_id": record.get("evidence_id"),
        "observed_at": record.get("observed_at"),
        "version": record.get("version") or 0,
        "observed": format_time(record.get("observed_at")),
        "published": format_time(record.get("announcement_at")),
        "claim": claim or "标题未留存",
        "correction_kind": _headline_correction_kind(claim, record.get("stance") or ""),
        "claim_label": record.get("claim_label") or "留存标题",
        "stance": record.get("stance_label"),
        "phase": record.get("phase_label"),
        "publisher": record.get("publisher") or source.get("publisher") or "来源",
        "url": _safe_external_url(record.get("url") or source.get("safe_url")),
        "repeats": [],
    }


def build_workbench_timeline(
    sources: list[dict[str, Any]],
    *,
    sources_truncated: bool,
    format_time: Callable[[object], dict[str, str]],
) -> dict[str, Any]:
    """Keep distinct observations visible and expand exact title snapshots on demand.

    Only records already scoped to the same canonical event enter this reader.
    Anchor repeats at the first observation so a later copy cannot displace
    a subsequent correction. A title snapshot does not establish authorship.
    """
    seen: set[str] = set()
    records = []
    truncated = sources_truncated
    for source in sources:
        truncated = truncated or bool(source.get("observations_truncated"))
        for record in (source, *(source.get("observations") or [])):
            evidence_id = record.get("evidence_id")
            if evidence_id and evidence_id in seen:
                continue
            if evidence_id:
                seen.add(evidence_id)
            records.append((record, source))
    records.sort(key=lambda pair: (
        pair[0].get("observed_at") or 0, pair[0].get("version") or 0, pair[0].get("evidence_id") or "",
    ))
    representatives = {}
    entries = []
    for record, source in records:
        entry = _timeline_entry(record, source, format_time)
        digest = record.get("_title_snapshot")
        published = record.get("announcement_at")
        stance = record.get("stance")
        if digest and entry["published"]["iso"] and stance and entry["evidence_id"]:
            key = (digest, published, stance, record.get("phase"))
            if key in representatives:
                representatives[key]["repeats"].append(entry)
                continue
            representatives[key] = entry
        entries.append(entry)
    return {
        "entries": list(reversed(entries)),
        "truncated": truncated,
        "has_conflict": any(source.get("has_stance_conflict") for source in sources),
    }
