"""Shared evidence thresholds and tuning eligibility for score research."""

from __future__ import annotations

import math
from typing import Any


_MIN_STATISTICAL_SAMPLES = 30
_MIN_INDEPENDENT_RESULT_DAYS = 30
_OPTIMIZATION_MIN_INDEPENDENT_EVENTS = 100
_OPTIMIZATION_MIN_INDEPENDENT_RESULT_DAYS = 60
_OPTIMIZATION_MIN_PROXY_COVERAGE = 80.0


def wilson_interval(hits: float, total: float, z: float = 1.96) -> dict[str, float] | None:
    """Return a 95% Wilson score interval in percentage points."""
    if total <= 0:
        return None
    p = hits / total
    z2 = z * z
    denominator = 1.0 + z2 / total
    center = (p + z2 / (2.0 * total)) / denominator
    margin = (
        z
        * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total)
        / denominator
    )
    return {
        "lower": round(max(0.0, center - margin) * 100.0, 1),
        "upper": round(min(1.0, center + margin) * 100.0, 1),
    }


def result_day_interval(
    hits: int, samples: int, day_counts: dict[str, int],
) -> tuple[float, dict[str, float] | None]:
    """Approximate Wilson interval with each result day treated as a cluster.

    Preserve the observed article/event-weighted proportion. Under perfect
    within-day dependence and independent days, Kish's effective sample size
    uses each day's observation count as its weight. Repeating every event
    the same number of times therefore adds no precision to the interval.
    """
    if not samples or sum(day_counts.values()) != samples:
        return 0.0, None
    effective_days = samples**2 / sum(count**2 for count in day_counts.values())
    interval = wilson_interval((hits / samples) * effective_days, effective_days)
    return round(effective_days, 2), interval


def _score_optimization_state(
    *,
    independent_events: int,
    independent_result_days: int,
    proxy_coverage: float,
    control_cohort_available: bool = False,
    control_cohort_recorded: bool = False,
    control_cohort_unselected_signals: int = 0,
    control_query_mode: str = "production_selected",
) -> dict[str, Any]:
    """Describe tuning admission without changing any production parameter."""
    posterior_ready = (
        independent_events >= _OPTIMIZATION_MIN_INDEPENDENT_EVENTS
        and independent_result_days >= _OPTIMIZATION_MIN_INDEPENDENT_RESULT_DAYS
        and proxy_coverage >= _OPTIMIZATION_MIN_PROXY_COVERAGE
    )
    control_cohort_ready = bool(control_cohort_available)
    recorded_unselected = max(0, int(control_cohort_unselected_signals))
    control_cohort_recorded = bool(control_cohort_recorded or recorded_unselected > 0)
    can_tune_thresholds = posterior_ready and control_cohort_ready
    stage = (
        "candidate"
        if can_tune_thresholds
        else "posterior_ready"
        if posterior_ready
        else "insufficient"
    )
    query_mode = str(control_query_mode or "production_selected")
    exploratory_query = query_mode.startswith("exploratory_")
    return {
        "stage": stage,
        "stage_label": {
            "candidate": "调参研究样本条件满足",
            "posterior_ready": "入选样本达标，对照待补齐",
            "insufficient": "调参样本待积累",
        }[stage],
        "recommendation": (
            "仅具备研究候选参数的样本条件，不代表模型质量合格；仍须留出验证。"
            if can_tune_thresholds
            else "入选研究样本已达标；全分数对照尚未独立结算，保持现行评分阈值。"
            if posterior_ready and control_cohort_recorded
            else "入选研究样本已达标；缺少全分数未入选对照，保持现行评分阈值。"
            if posterior_ready
            else (
                f"全分数对照已记录，未入选{recorded_unselected}条；"
                "调参样本仍在积累；各指标是否可展示另行判断。"
            )
            if control_cohort_recorded
            else "保持现行评分、来源门槛与筛选标准。"
        ),
        "auto_apply": False,
        "posterior_ready": posterior_ready,
        "can_tune_thresholds": can_tune_thresholds,
        # Compatibility: ``available`` means an independently settled control
        # result is ready for tuning, not merely that rejected scores exist.
        "control_cohort_available": control_cohort_ready,
        "control_cohort_ready": control_cohort_ready,
        "control_cohort_recorded": control_cohort_recorded,
        "control_cohort_unselected_signals": recorded_unselected,
        "control_query_mode": str(control_query_mode or "production_selected"),
        "cohort_label": (
            "全分数入选/未入选对照"
            if control_cohort_ready
            else "全分数对照已记录，待独立结算"
            if control_cohort_recorded
            else "仅生产入选信号"
        ),
        "independent_events": int(independent_events),
        "independent_result_days": int(independent_result_days),
        "proxy_coverage": round(float(proxy_coverage), 2),
        "scope": (
            query_mode
            if exploratory_query
            else "current_query_window"
        ),
        "scope_label": (
            "探索性全分数视图（不用于调参门控）"
            if query_mode == "exploratory_full_score"
            else "探索性分数阈值视图（不用于调参门控）"
            if exploratory_query
            else "当前统计窗口"
        ),
        "metric_basis": "mapped_asset_t1_event_result_day",
        "requirements": {
            "independent_events": _OPTIMIZATION_MIN_INDEPENDENT_EVENTS,
            "independent_result_days": _OPTIMIZATION_MIN_INDEPENDENT_RESULT_DAYS,
            "proxy_coverage": _OPTIMIZATION_MIN_PROXY_COVERAGE,
            "full_score_control_cohort": True,
        },
        "roadmap": [
            {"stage": "insufficient", "label": "调参样本待积累"},
            {"stage": "posterior_ready", "label": "入选样本达标，对照待补齐"},
            {"stage": "candidate", "label": "调参研究样本条件满足"},
            {"stage": "shadow", "label": "影子验证"},
            {"stage": "releasable", "label": "可发布"},
        ],
    }
