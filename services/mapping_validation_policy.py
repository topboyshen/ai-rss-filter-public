"""Shared market date and readiness rules for mapping validation reports."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from utils.beijing_time import BEIJING_TZ as _MARKET_TZ


_MIN_MAPPING_SAMPLES = 30
_MIN_INDEPENDENT_EVENTS = 30
_MIN_INDEPENDENT_RESULT_DAYS = 30
_MIN_SECURITIES = 10
_OPTIMIZATION_MIN_MAPPING_SAMPLES = 100
_OPTIMIZATION_MIN_INDEPENDENT_EVENTS = 100
_OPTIMIZATION_MIN_INDEPENDENT_RESULT_DAYS = 60
_OPTIMIZATION_MIN_SECURITIES = 10
_OPTIMIZATION_MIN_EVIDENCE_COVERAGE = 90.0


def _market_date(timestamp: object) -> str | None:
    try:
        return datetime.fromtimestamp(int(timestamp), _MARKET_TZ).date().isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _mapping_optimization_state(
    horizons: list[dict[str, Any]], evidence_coverage: float | None
) -> dict[str, Any]:
    coverage = float(evidence_coverage or 0.0)

    def eligible_row(row: dict[str, Any]) -> bool:
        return (
            int(row.get("directional_complete_pairs") or 0)
            >= _OPTIMIZATION_MIN_MAPPING_SAMPLES
            and int(row.get("independent_events") or 0)
            >= _OPTIMIZATION_MIN_INDEPENDENT_EVENTS
            and int(row.get("independent_result_days") or 0)
            >= _OPTIMIZATION_MIN_INDEPENDENT_RESULT_DAYS
            and int(row.get("unique_securities") or 0)
            >= _OPTIMIZATION_MIN_SECURITIES
            and coverage >= _OPTIMIZATION_MIN_EVIDENCE_COVERAGE
        )

    eligible_horizons = [row for row in horizons if eligible_row(row)]
    best = max(
        eligible_horizons or horizons or [{}],
        key=lambda row: (
            int(row.get("independent_events") or 0),
            int(row.get("independent_result_days") or 0),
            int(row.get("directional_complete_pairs") or 0),
        ),
    )
    eligible = bool(eligible_horizons)
    return {
        "stage": "candidate" if eligible else "insufficient",
        "stage_label": "候选优化" if eligible else "样本不足",
        "recommendation": (
            "可生成映射候选规则；需人工语义抽检、结果日分块留出验证后进入影子验证。"
            if eligible
            else "保持现行映射关系、证据门槛与概念排除规则。"
        ),
        "auto_apply": False,
        "semantic_audit_required": True,
        "basis_horizon": str(best.get("horizon") or "T+1"),
        "directional_pairs": int(best.get("directional_complete_pairs") or 0),
        "independent_events": int(best.get("independent_events") or 0),
        "independent_result_days": int(best.get("independent_result_days") or 0),
        "unique_securities": int(best.get("unique_securities") or 0),
        "evidence_coverage": round(coverage, 2),
        "scope": "current_query_window",
        "scope_label": "当前统计窗口",
        "requirements": {
            "directional_pairs": _OPTIMIZATION_MIN_MAPPING_SAMPLES,
            "independent_events": _OPTIMIZATION_MIN_INDEPENDENT_EVENTS,
            "independent_result_days": _OPTIMIZATION_MIN_INDEPENDENT_RESULT_DAYS,
            "unique_securities": _OPTIMIZATION_MIN_SECURITIES,
            "evidence_coverage": _OPTIMIZATION_MIN_EVIDENCE_COVERAGE,
        },
        "roadmap": [
            {"stage": "insufficient", "label": "样本不足"},
            {"stage": "candidate", "label": "候选优化"},
            {"stage": "shadow", "label": "影子验证"},
            {"stage": "releasable", "label": "可发布"},
        ],
    }
