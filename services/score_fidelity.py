"""Shared read-model for original score, final score, and degrade reason.

Presentation only: never decides a scoring path or relaxes grounding.
Contract and grounding safe-neutrals stay separately labeled.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Optional

from scoring_provenance import (
    NON_SUBSTANTIVE_SCORE_PATHS,
    SAFE_NEUTRAL_CONTRACT_SCORE_PATHS,
    SAFE_NEUTRAL_GROUNDING_SCORE_PATHS,
    normalize_score_path,
)

# Keep wording aligned with neutral-records / homepage evidence notes.
DEGRADE_REASON_LABELS = {
    "theme": "保守处理说明：主题关联未通过现有来源校验",
    "facts": "保守处理说明：事实表述未通过现有来源校验",
    "contract": "保守处理说明：输出格式或字段未通过校验",
    "initial": "保守处理说明：初次输出为保守中性，具体原因未记录",
    "insufficient": "信息不足：模型判断标题和摘要不足以识别主体或事件，未执行事实校验",
    "": "保守处理说明：具体原因未完整记录",
}

_DEGRADE_PATHS = frozenset(
    {
        *SAFE_NEUTRAL_CONTRACT_SCORE_PATHS.values(),
        *SAFE_NEUTRAL_GROUNDING_SCORE_PATHS.values(),
    }
)


def coerce_original_model_score(value) -> Optional[float]:
    """Accept only a finite model score on 0–10; never invent one."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or not 0.0 <= number <= 10.0:
        return None
    return number


def degrade_class(score_path: object) -> str:
    """Return contract / grounding / other for separate governance."""
    path = normalize_score_path(score_path)
    if path in SAFE_NEUTRAL_CONTRACT_SCORE_PATHS.values():
        return "contract"
    if path in SAFE_NEUTRAL_GROUNDING_SCORE_PATHS.values():
        return "grounding"
    if path in NON_SUBSTANTIVE_SCORE_PATHS:
        return "other_non_substantive"
    return ""


def score_fidelity_view(
    entry: Mapping | None = None,
    *,
    score=None,
    score_path=None,
    safe_neutral_reason=None,
    raw_score=None,
) -> dict:
    """One snapshot every outlet can render without re-deriving policy."""
    source = entry or {}
    path = normalize_score_path(
        score_path if score_path is not None else source.get("score_path")
    )
    try:
        final = float(
            score if score is not None else source.get("score", source.get("importance_score"))
        )
    except (TypeError, ValueError, OverflowError):
        final = None
    if final is not None and (not math.isfinite(final) or not 0.0 <= final <= 10.0):
        final = None
    reason = str(
        safe_neutral_reason
        if safe_neutral_reason is not None
        else source.get("safe_neutral_reason")
        or ""
    ).strip()
    original = coerce_original_model_score(
        raw_score if raw_score is not None else source.get("raw_score")
    )
    is_degraded = path in _DEGRADE_PATHS or (
        path in NON_SUBSTANTIVE_SCORE_PATHS and reason in DEGRADE_REASON_LABELS
    )
    # Distinct original only: identical 4.0/4.0 is not evidence of a pre-degrade model score.
    if (
        original is not None
        and final is not None
        and math.isclose(original, final, rel_tol=0, abs_tol=1e-9)
    ):
        original = None
    label = DEGRADE_REASON_LABELS.get(reason, DEGRADE_REASON_LABELS[""]) if is_degraded else ""
    return {
        "score_path": path,
        "degrade_class": degrade_class(path),
        "final_score": final,
        "original_score": original if is_degraded else None,
        "degrade_reason": reason if is_degraded else "",
        "degrade_label": label,
        "is_degraded": bool(is_degraded),
    }


def format_score_fidelity_plain(view: Mapping) -> str:
    """Plain text shared by body notes, RSS/Glance descriptions, and webhook meta."""
    if not view or not view.get("is_degraded"):
        return ""
    parts = []
    label = str(view.get("degrade_label") or "").strip()
    if label:
        parts.append(label)
    original = view.get("original_score")
    if original is not None:
        parts.append(f"模型原始分 {float(original):.1f}")
    final = view.get("final_score")
    if final is not None:
        parts.append(f"最终分 {float(final):.1f}")
    return "；".join(parts)


def fidelity_summary_for_persist(
    *,
    score,
    score_path,
    safe_neutral_reason,
    raw_score,
    existing_summary: str = "",
) -> str:
    """Write-time summary so RSS/Glance/body readers share one string."""
    existing = str(existing_summary or "").strip()
    if existing:
        return existing
    plain = format_score_fidelity_plain(
        score_fidelity_view(
            score=score,
            score_path=score_path,
            safe_neutral_reason=safe_neutral_reason,
            raw_score=raw_score,
        )
    )
    return plain
