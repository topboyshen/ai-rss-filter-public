"""Read-only timeline of the retained evidence for one canonical radar detail."""

from collections.abc import Callable
from typing import Any

from services.event_daily_report import _headline_correction_kind
from services.event_radar_query import _safe_external_url


def build_workbench_timeline(
    sources: list[dict[str, Any]],
    *,
    sources_truncated: bool,
    format_time: Callable[[object], dict[str, str]],
) -> dict[str, Any]:
    """Combine the source heads and their bounded observation histories.

    The detail reader has already scoped these records to one canonical group
    and read boundary.  The same evidence ID can appear in both the source head
    and its history. A shared URL, headline, or stance is not an identity key.
    """
    seen: set[str] = set()
    entries: list[dict[str, Any]] = []
    truncated = sources_truncated
    for source in sources:
        truncated = truncated or bool(source.get("observations_truncated"))
        for record in (source, *(source.get("observations") or [])):
            evidence_id = record.get("evidence_id")
            if evidence_id:
                if evidence_id in seen:
                    continue
                seen.add(evidence_id)
            observed = record.get("observed_at")
            claim = record.get("claim_text") or ""
            entries.append({
                "evidence_id": evidence_id,
                "observed_at": observed,
                "version": record.get("version") or 0,
                "observed": format_time(observed),
                "published": format_time(record.get("announcement_at")),
                "claim": claim or "标题未留存",
                "correction_kind": _headline_correction_kind(claim, record.get("stance") or ""),
                "claim_label": record.get("claim_label") or "留存标题",
                "stance": record.get("stance_label"),
                "phase": record.get("phase_label"),
                "publisher": source.get("publisher") or "来源",
                "url": _safe_external_url(record.get("url") or source.get("safe_url")),
            })
    entries.sort(key=lambda entry: (
        entry["observed_at"] or 0, entry["version"], entry["evidence_id"] or "",
    ), reverse=True)
    return {
        "entries": entries,
        "earlier_denials": sum(entry["correction_kind"] == "denial" for entry in entries[1:]),
        "truncated": truncated,
        "has_conflict": any(source.get("has_stance_conflict") for source in sources),
    }
