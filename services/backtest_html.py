"""Render already computed score research, including sparse legacy snapshots."""

from __future__ import annotations

import math
from typing import Any

from services.backtest_policy import (
    _MIN_INDEPENDENT_RESULT_DAYS,
    _MIN_STATISTICAL_SAMPLES,
    _OPTIMIZATION_MIN_INDEPENDENT_EVENTS,
    _OPTIMIZATION_MIN_INDEPENDENT_RESULT_DAYS,
    _OPTIMIZATION_MIN_PROXY_COVERAGE,
    _score_optimization_state,
)
from services.mapping_validation_html import (
    render_mapping_validation_compact_html,
    render_mapping_validation_html,
)
from utils.helpers import escape_html


_DIRECTION_METRICS = (
    ("映射资产 T0方向", "asset_direction"),
    ("映射资产 T+1方向", "asset_t1_direction"),
    ("映射资产 T+2方向", "asset_t2_direction"),
    ("上证基准 T0方向", "benchmark_direction"),
    ("上证基准 T+1方向", "benchmark_t1_direction"),
    ("上证基准 T+2方向", "benchmark_t2_direction"),
)
_RETURN_METRICS = (
    ("T+1目标日单日毛收益", "t1_avg_signal_return_pct", "t1_signal_return_samples", "t1_signal_return_unique_days"),
    ("T+1目标日单日毛超额", "t1_avg_excess_return_pct", "t1_excess_return_samples", "t1_excess_return_unique_days"),
    ("T+2目标日单日毛超额", "t2_avg_excess_return_pct", "t2_excess_return_samples", "t2_excess_return_unique_days"),
)


def _effective_metric_prefix(row: dict[str, Any], prefix: str) -> str:
    clustered = f"clustered_{prefix}"
    return clustered if f"{clustered}_samples" in row else prefix


def _active_backtest_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    active_rows = []
    for row in result.get("buckets") or []:
        if not isinstance(row, dict):
            continue
        try:
            sample_count = int(row.get("samples") or 0)
        except (TypeError, ValueError):
            sample_count = 0
        if sample_count > 0:
            active_rows.append(row)
    return active_rows


def _return_sufficiency_key(row: dict[str, Any], samples_key: str) -> str:
    base = samples_key.removesuffix("_samples")
    clustered = f"clustered_{samples_key}"
    return f"clustered_{base}_sample_sufficient" if clustered in row else f"{base}_sample_sufficient"


def _backtest_has_publishable_metric(active_rows: list[dict[str, Any]]) -> bool:
    return (
        any(row.get("theme_follow_sample_sufficient") for row in active_rows)
        or any(
            bool(row.get(f"{_effective_metric_prefix(row, prefix)}_sample_sufficient"))
            for row in active_rows
            for _, prefix in _DIRECTION_METRICS
        )
        or any(
            row.get(_return_sufficiency_key(row, samples_key)) is True
            for row in active_rows
            for _, _, samples_key, _ in _RETURN_METRICS
        )
    )


def _render_score_optimization_html(result: dict[str, Any], *, compact: bool) -> str:
    state = result.get("optimization") or _score_optimization_state(
        independent_events=0,
        independent_result_days=0,
        proxy_coverage=float(result.get("proxy_coverage") or 0),
    )
    requirements = state.get("requirements") or {}
    stage = str(state.get("stage") or "insufficient")
    color = "#60a5fa" if stage in {"candidate", "posterior_ready"} else "#fbbf24"
    progress = (
        f"{str(state.get('scope_label') or '当前统计窗口')} · 有效事件 {int(state.get('independent_events') or 0)}/"
        f"{int(requirements.get('independent_events') or _OPTIMIZATION_MIN_INDEPENDENT_EVENTS)} · "
        f"结果日 {int(state.get('independent_result_days') or 0)}/"
        f"{int(requirements.get('independent_result_days') or _OPTIMIZATION_MIN_INDEPENDENT_RESULT_DAYS)} · "
        f"代理覆盖 {float(state.get('proxy_coverage') or 0):.2f}%/"
        f"{float(requirements.get('proxy_coverage') or _OPTIMIZATION_MIN_PROXY_COVERAGE):.2f}% · "
        f"样本组 {str(state.get('cohort_label') or '仅生产入选信号')}"
    )
    roadmap = " → ".join(
        str(item.get("label") or "") for item in state.get("roadmap") or []
    )
    spacing = "margin:8px 0 0;" if compact else "margin:0 0 10px;"
    return (
        f'<div class="score-optimization-state" style="{spacing}padding:8px 10px;border-radius:10px;'
        f'background:{color}12;border:1px solid {color}2e;font-size:11px;line-height:1.55;">'
        f'<div><b style="color:{color};margin-right:6px;">调参研究资格：{escape_html(state.get("stage_label") or "调参样本待积累")}</b>'
        f'{escape_html(state.get("recommendation") or "保持现行策略。")} '
        '<span style="color:var(--color-text-subdue,inherit);">不自动应用</span></div>'
        f'<div style="color:var(--color-text-subdue,inherit);">{escape_html(progress)}'
        + '</div><div>指标展示与调参资格分开判断；样本达标不代表模型质量合格。</div>'
        + (f'<details><summary>后续研究流程</summary>{escape_html(roadmap)}</details>' if roadmap and not compact else "")
        + '</div>'
    )


def _render_score_cohort_history_html(
    result: dict[str, Any], *, compact: bool
) -> str:
    history = result.get("cohort_history")
    if not isinstance(history, dict):
        return ""
    current_scored = int(history.get("current_scored_signals") or 0)
    family_scored = int(history.get("family_scored_signals") or 0)
    if current_scored <= 0 and family_scored <= 0:
        return ""
    current_selected = int(history.get("current_selected_signals") or 0)
    current_days = int(history.get("current_selected_signal_days") or 0)
    family_selected = int(history.get("family_selected_signals") or 0)
    family_days = int(history.get("family_selected_signal_days") or 0)
    versions = int(history.get("version_count") or 0)
    archived_selected = int(history.get("archived_selected_signals") or 0)
    family = str(history.get("family") or "当前模型家族")
    current_version = str(history.get("current_version") or "")
    fingerprint = current_version.split(":", 1)[-1] if current_version else "—"

    if compact:
        archived = (
            f"；旧指纹入选 {archived_selected} 条仅作版本参考"
            if archived_selected > 0 else ""
        )
        text = (
            f"账本分层：当前指纹 {fingerprint}，全分数 {current_scored} / 入选 {current_selected} / {current_days}日；"
            f"{family} 家族全分数 {family_scored} / 入选 {family_selected} / {family_days}日"
            f"（{versions}个指纹）{archived}。"
        )
        return (
            '<div class="score-cohort-compact" style="margin:0 0 8px;padding:7px 9px;border-radius:9px;'
            'background:hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 3%),.22);'
            'font-size:10px;line-height:1.5;color:var(--color-text-subdue,inherit);">'
            f'{escape_html(text)}</div>'
        )

    archived_note = (
        f"旧指纹仍保留 {archived_selected} 条入选信号，供版本对比和漂移检查；"
        "它们不会被混入当前策略胜率。"
        if archived_selected > 0
        else "当前尚无需要隔离的旧指纹入选信号。"
    )
    contract_note = (
        "每次评分契约变更都会建立新的正式队列；新规则应先走影子验证，避免频繁重置当前队列。"
        if versions > 1
        else ""
    )
    return (
        '<section class="score-cohort-history">'
        '<div class="score-cohort-title">样本账本分层</div>'
        '<div class="score-cohort-grid">'
        '<div class="score-cohort-card"><span>当前策略正式队列</span>'
        f'<b>全分数 {escape_html(current_scored)} · 入选 {escape_html(current_selected)}</b>'
        f'<small>指纹 {escape_html(fingerprint)} · 入选信号日 {escape_html(current_days)}</small></div>'
        '<div class="score-cohort-card"><span>同模型家族历史参考</span>'
        f'<b>全分数 {escape_html(family_scored)} · 入选 {escape_html(family_selected)}</b>'
        f'<small>{escape_html(family)} · {escape_html(versions)}个指纹 · 入选信号日 {escape_html(family_days)}</small></div>'
        '</div>'
        f'<div class="score-cohort-note">{escape_html(archived_note)} '
        f'{escape_html(contract_note)} '
        '未入选评分同样保留在全分数账本中；需按全分数对照口径独立结算后，才可用于阈值候选。</div>'
        '</section>'
    )


def _render_audited_compatibility_html(
    result: dict[str, Any], *, compact: bool
) -> str:
    comparison = result.get("audited_compatibility")
    if not isinstance(comparison, dict):
        return ""
    exact = comparison.get("exact_current")
    bridge = comparison.get("bridge_preview")
    if not isinstance(exact, dict) or not isinstance(bridge, dict):
        return ""
    # Fail closed if a caller constructs a bridge payload that could be
    # mistaken for formal evidence.  The renderer never promotes such a row.
    if (
        comparison.get("formal_gate_effect") is not False
        or comparison.get("auto_apply") is not False
        or bridge.get("formal_eligible") is not False
        or bridge.get("included_in_current_gate") is not False
        or bridge.get("formal_gate_effect") is not False
        or bridge.get("auto_apply") is not False
    ):
        return ""

    def count(source: dict[str, Any], key: str) -> int:
        try:
            return max(0, int(source.get(key) or 0))
        except (TypeError, ValueError):
            return 0

    exact_scored = count(exact, "scored")
    exact_selected = count(exact, "selected")
    exact_unselected = count(exact, "unselected")
    exact_days = count(exact, "selected_signal_days")
    source_total = count(bridge, "source_total")
    candidate = count(bridge, "candidate")
    explicit_gpt = count(bridge, "explicit_gpt")
    unknown = count(bridge, "unknown")
    selected_candidate = count(bridge, "selected_candidate")
    candidate_days = count(bridge, "candidate_signal_days")
    manifest_count = count(bridge, "manifest_count")
    approval_required = bridge.get("approval_required") is True

    if compact:
        text = (
            f"契约分列：Exact current 全分数 {exact_scored} / 入选 {exact_selected}；"
            f"Bridge preview 源总数 {source_total} → 候选 {candidate}"
            f"（其中入选 {selected_candidate}），明确 GPT 参与 {explicit_gpt}，未知 {unknown}。"
            "Bridge 仅作旁路预览，正式门槛贡献为 0。"
        )
        return (
            '<div class="score-bridge-compact" style="margin:0 0 8px;padding:7px 9px;'
            'border-radius:9px;border:1px solid rgba(96,165,250,.22);'
            'background:rgba(96,165,250,.07);font-size:10px;line-height:1.5;'
            'color:var(--color-text-subdue,inherit);">'
            f'{escape_html(text)}</div>'
        )

    exact_strategy = str(exact.get("strategy_version") or "")
    bridge_sources = bridge.get("source_contracts")
    source_labels = []
    if isinstance(bridge_sources, list):
        for source in bridge_sources:
            if not isinstance(source, dict):
                continue
            value = str(source.get("strategy_version") or "")
            if value:
                source_labels.append(value.split(":", 1)[-1])
    source_label = "、".join(source_labels) or "固定历史契约"
    exact_label = exact_strategy.split(":", 1)[-1] if exact_strategy else "—"
    note = str(bridge.get("note") or "")
    return (
        '<section class="score-bridge-preview">'
        '<div class="score-bridge-title"><b>经审计兼容历史子集</b>'
        '<span>Exact current 与 Bridge preview 分列；统计人口绝不合并。</span></div>'
        '<div class="score-bridge-grid">'
        '<div class="score-bridge-card"><span>Exact current · 正式队列</span>'
        f'<b>全分数 {escape_html(exact_scored)} · 入选 {escape_html(exact_selected)}</b>'
        f'<small>未入选 {escape_html(exact_unselected)} · 入选信号日 {escape_html(exact_days)} · '
        f'指纹 {escape_html(exact_label)}</small></div>'
        '<div class="score-bridge-card is-preview"><span>Bridge preview · 旁路预览</span>'
        f'<b>源总数 {escape_html(source_total)} → 候选 {escape_html(candidate)}</b>'
        f'<small>候选中入选 {escape_html(selected_candidate)} · 明确 GPT 参与 {escape_html(explicit_gpt)} · '
        f'未知 {escape_html(unknown)} · 候选信号日 {escape_html(candidate_days)}</small></div>'
        '</div>'
        '<div class="score-bridge-note">'
        f'来源 {escape_html(source_label)} · 审计清单 {escape_html(manifest_count)} 个'
        f'{"（待审批）" if approval_required else "（已审批）"}。'
        '<b>formal_gate_effect=false · included_in_current_gate=false · auto_apply=false。</b> '
        f'{escape_html(note)}</div></section>'
    )


def _render_score_sample_explanation_html(result: dict[str, Any]) -> str:
    """Explain existing cohorts and maturity without changing their eligibility."""
    history = result.get("cohort_history")
    funnel = result.get("eligibility_funnel")
    if not isinstance(history, dict) or not isinstance(funnel, dict):
        return ""
    ledger = funnel.get("ledger") or {}
    state = result.get("optimization") or {}
    requirements = state.get("requirements") or {}
    scored = int(ledger.get("current_contract_scored", history.get("current_scored_signals")) or 0)
    selected = int(ledger.get("current_contract_selected", history.get("current_selected_signals")) or 0)
    revisions = int(ledger.get("all_contract_revisions") or 0)
    events = int(state.get("independent_events") or 0)
    days = int(state.get("independent_result_days") or 0)
    need_events = int(requirements.get("independent_events") or _OPTIMIZATION_MIN_INDEPENDENT_EVENTS)
    need_days = int(requirements.get("independent_result_days") or _OPTIMIZATION_MIN_INDEPENDENT_RESULT_DAYS)
    missing = []
    if events < need_events:
        missing.append(f"已结算独立事件 {events}/{need_events}")
    if days < need_days:
        missing.append(f"结果交易日 {days}/{need_days}")
    coverage = float(state.get("proxy_coverage") or 0)
    need_coverage = float(requirements.get("proxy_coverage") or _OPTIMIZATION_MIN_PROXY_COVERAGE)
    if coverage < need_coverage:
        missing.append(f"行情代理覆盖 {coverage:.2f}%/{need_coverage:.2f}%")
    if not state.get("control_cohort_ready"):
        missing.append("入选与未入选对照尚未独立结算充分")
    if missing:
        progress = "；".join(missing)
    elif state.get("can_tune_thresholds") is True and funnel.get("formal_eligible") is True:
        progress = "调参研究样本条件已满足；不代表模型质量合格，仍不自动调整策略"
    else:
        progress = "展示计数已达标，但实际优化资格尚未就绪；展示值有四舍五入，以原有优化状态为准"
    current = f"当前契约全分数 {scored} 条，其中入选 {selected} 条。"
    retained = (
        f"全库历史修订 {revisions} 条仅表示保留规模，含同一信号的修订，不等同独立样本。"
        if "all_contract_revisions" in ledger else "历史保留规模未提供。"
    )
    scope = (
        "当前为探索或旧缓存视图，不推进正式优化条件。"
        if funnel.get("formal_eligible") is not True else ""
    )
    return (
        '<details class="score-sample-explanation" style="margin:0 0 8px;font-size:11px;line-height:1.6;">'
        '<summary>样本口径与积累进度</summary>'
        '<div>“调参样本待积累”不等于所有指标不可看，也不等于历史记录丢失。</div>'
        f'<div>{escape_html(current)}{escape_html(retained)}</div>'
        '<div>历史样本按评分与映射契约分开保留，不自动计入当前队列；'
        '同模型家族也不等于同一契约，可复用范围需单独确认。</div>'
        f'<div>调参研究尚缺或当前状态：{escape_html(progress)}。{escape_html(scope)}</div>'
        '<div>指标展示门槛与策略优化条件不同，以各指标标注为准。'
        '信号自然日不等于结果交易日；反复刷新不会让 T+1/T+2 提前结算。'
        '镜像版本本身不决定策略指纹，评分源码、配置或反馈样本变化才可能改变契约。'
        '不通过降低门槛或混入旧样本消除提示。</div></details>'
    )


def _render_score_eligibility_funnel_html(
    result: dict[str, Any], *, compact: bool
) -> str:
    funnel = result.get("eligibility_funnel")
    if not isinstance(funnel, dict):
        return ""
    ledger = funnel.get("ledger") if isinstance(funnel.get("ledger"), dict) else {}
    selected = (
        funnel.get("selected_analysis")
        if isinstance(funnel.get("selected_analysis"), dict)
        else {}
    )
    control = (
        funnel.get("control_analysis")
        if isinstance(funnel.get("control_analysis"), dict)
        else {}
    )
    control_state = result.get("control_cohort")
    if not isinstance(control_state, dict):
        control_state = {}
    if compact:
        text = (
            f"资格漏斗：全库修订 {int(ledger.get('all_contract_revisions') or 0)} → "
            f"当前契约全分数 {int(ledger.get('current_contract_scored') or 0)}；"
            f"入选 {int(ledger.get('current_contract_selected') or 0)} / "
            f"未入选 {int(ledger.get('current_contract_unselected') or 0)}；"
            f"对照 T+1 已结算事件 {int(control.get('t1_settled_event_results') or 0)}。"
        )
        return (
            '<div class="score-funnel-compact" style="margin:0 0 8px;padding:7px 9px;border-radius:9px;'
            'border:1px solid hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 18%),.12);'
            'font-size:10px;line-height:1.5;color:var(--color-text-subdue,inherit);">'
            f'{escape_html(text)}</div>'
        )

    def card(label: str, value: object, note: str) -> str:
        return (
            '<div class="score-funnel-card">'
            f'<span>{escape_html(label)}</span><b>{escape_html(int(value or 0))}</b>'
            f'<small>{escape_html(note)}</small></div>'
        )

    return (
        '<section class="score-funnel">'
        '<div class="score-funnel-title"><b>样本资格漏斗</b>'
        '<span>先看同一精确契约的人口，再分别查看入选与未入选的后验结算。</span></div>'
        '<div class="score-funnel-label">账本人口（信号单位）</div>'
        '<div class="score-funnel-grid">'
        + card("全库历史修订", ledger.get("all_contract_revisions"), "仅作历史规模参考")
        + card("当前契约全分数", ledger.get("current_contract_scored"), "禁止并入旧契约")
        + card("冻结入选", ledger.get("current_contract_selected"), "生产入选口径")
        + card("冻结未入选", ledger.get("current_contract_unselected"), "独立对照总体")
        + '</div><div class="score-funnel-label">入选分析（信号 → 事件结果）</div>'
        '<div class="score-funnel-grid">'
        + card("查询入选", selected.get("query_rows"), "当前窗口最终修订")
        + card("有效分数", selected.get("valid_score"), "去重并排除无效分数")
        + card("代理可用", selected.get("proxy_mapped"), "冻结行情代理")
        + card(
            "T+1独立事件",
            selected.get("t1_independent_events"),
            f"{int(selected.get('t1_independent_result_days') or 0)}个结果日",
        )
        + '</div><div class="score-funnel-label">未入选独立对照（信号 → 严格T+1结果）</div>'
        '<div class="score-funnel-grid">'
        + card("对照记录", control.get("recorded"), "冻结 selected=false")
        + card("有效分数", control.get("valid_score"), "全局去重后分组")
        + card("代理可用", control.get("proxy_mapped"), "不使用今日映射回填")
        + card(
            "T+1已结算事件",
            control.get("t1_settled_event_results"),
            f"{int(control.get('t1_independent_result_days') or 0)}个结果日",
        )
        + '</div><div class="score-funnel-note">'
        f'{escape_html(funnel.get("note") or "")} '
        f'当前对照状态：{escape_html(control_state.get("status_label") or "待积累")}；'
        '未成熟时不展示组间胜率差，也不生成阈值候选。</div></section>'
    )


def _score_sample_label(result: dict[str, Any]) -> str:
    if str(result.get("selection_policy") or "") != "explicit_min_score":
        return "入选去重信号"
    try:
        min_score = float(result.get("min_score"))
    except (TypeError, ValueError):
        min_score = math.nan
    return "全分数去重信号" if min_score == 0.0 else "查询去重信号"


def _render_score_evidence(result: dict[str, Any], *, compact: bool) -> str:
    return (
        _render_score_optimization_html(result, compact=compact)
        + _render_score_cohort_history_html(result, compact=compact)
        + _render_audited_compatibility_html(result, compact=compact)
        + _render_score_eligibility_funnel_html(result, compact=compact)
        + _render_score_sample_explanation_html(result)
    )


def _backtest_badge(has_publishable_metric: bool, history_status: str | None) -> tuple[str, str]:
    if has_publishable_metric:
        return "已达统计门槛", "#34d399"
    if history_status == "legacy":
        return "短期缓存", "#a1a1aa"
    return "当前策略样本积累中", "#fbbf24"


def render_backtest_compact_html(
    result: dict[str, Any], mapping_validation: dict[str, Any] | None = None
) -> str:
    """Render the homepage status strip for production-selection history.

    Full bucket, horizon and confidence-interval details belong on the model
    quality page.  This view answers only whether the evidence is mature and
    how much retained production-selected history currently exists.
    """
    try:
        active_rows = _active_backtest_rows(result)
    except (TypeError, ValueError):
        active_rows = []
    has_publishable_metric = _backtest_has_publishable_metric(active_rows)
    history_status = str(result.get("history_status") or "")
    badge, badge_color = _backtest_badge(has_publishable_metric, history_status)

    selection_policy = str(result.get("selection_policy") or "")
    if selection_policy == "stored_aggregation_threshold":
        policy_label = "生产入选口径"
    elif selection_policy == "explicit_min_score":
        policy_label = "自定义分数口径"
    else:
        policy_label = "当前可用口径"

    start_date = result.get("actual_start_date") or "尚无快照"
    end_date = result.get("actual_end_date") or "—"
    sample_count = result.get("deduped_samples", 0)
    has_samples = bool(sample_count) if isinstance(sample_count, (int, float)) else False
    proxy_coverage = (
        result.get("proxy_coverage", result.get("mapping_coverage", 0))
        if has_samples else "—"
    )
    proxy_display = f"{proxy_coverage}%" if has_samples else "—"
    if has_publishable_metric:
        maturity = "已有指标达到展示门槛；不代表调参研究样本条件满足。"
    elif history_status == "legacy":
        maturity = "当前仅有短期缓存，不代表请求的完整历史窗口。"
    elif not has_samples:
        maturity = "尚无有效信号快照；胜率与收益结论暂不展示。"
    else:
        maturity = "样本仍在积累，暂不据此展示胜率或收益结论。"
    min_samples = result.get("min_statistical_samples", _MIN_STATISTICAL_SAMPLES)
    min_days = result.get("min_independent_result_days", _MIN_INDEPENDENT_RESULT_DAYS)
    score_html = (
        '<div class="score-validity-compact" style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;padding:2px;">'
        '<div style="display:flex;align-items:flex-start;justify-content:space-between;gap:10px;margin-bottom:9px;">'
        '<div><div style="font-size:13px;font-weight:850;color:var(--color-text-base,inherit);">AI评分有效性</div>'
        f'<div style="font-size:11px;color:var(--color-text-subdue,inherit);margin-top:2px;">{escape_html(policy_label)} · '
        f'请求{escape_html(result.get("requested_days", result.get("days", 0)))}天，实际覆盖{escape_html(result.get("actual_window_days", 0))}天 · '
        f'{escape_html(start_date)} 至 {escape_html(end_date)}</div></div>'
        f'<div style="font-size:10px;font-weight:750;white-space:nowrap;color:{badge_color};border:1px solid {badge_color};'
        f'border-radius:999px;padding:3px 7px;opacity:.9;">{escape_html(badge)}</div></div>'
        f'{_render_score_evidence(result, compact=True)}'
        '<div style="display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:7px;margin-bottom:8px;">'
        '<div style="padding:7px 8px;border-radius:9px;background:hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 3%),.3);">'
        f'<span style="display:block;font-size:10px;color:var(--color-text-subdue,inherit);">{escape_html(_score_sample_label(result))}</span><b>{escape_html(result.get("deduped_samples", 0))}</b></div>'
        '<div style="padding:7px 8px;border-radius:9px;background:hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 3%),.3);">'
        f'<span style="display:block;font-size:10px;color:var(--color-text-subdue,inherit);">信号自然日</span><b>{escape_html(result.get("unique_signal_days", 0))}</b></div>'
        '<div style="padding:7px 8px;border-radius:9px;background:hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 3%),.3);">'
        f'<span style="display:block;font-size:10px;color:var(--color-text-subdue,inherit);">行情代理覆盖</span><b>{escape_html(proxy_display)}</b></div>'
        '</div>'
        '<div style="display:flex;align-items:center;justify-content:space-between;gap:10px;font-size:10px;line-height:1.45;">'
        f'<span style="color:var(--color-text-subdue,inherit);">{escape_html(maturity)} 价格指标需 n≥{escape_html(min_samples)} 且独立结果交易日≥{escape_html(min_days)}；主题复现需观察满72小时的样本≥{escape_html(min_samples)}、信号自然日≥{escape_html(min_days)}。历史关联，非交易回测。</span>'
        '<span class="quality-card-entry"><a href="/quality" style="color:var(--color-primary,inherit);text-decoration:none;white-space:nowrap;">完整统计 →</a></span>'
        '</div></div>'
    )
    if mapping_validation is not None:
        score_html += render_mapping_validation_compact_html(mapping_validation)
    # Only the complete worker snapshot opts into full details. Other compact
    # callers retain their lightweight input contract (including sparse buckets).
    if result.get("_include_full_research") is True:
        score_html += (
            '<details class="quality-full-statistics"><summary>完整市场指标</summary>'
            + render_backtest_html(result, mapping_validation, include_overview=False)
            + '</details>'
        )
    return _quality_page(result, score_html)


def _quality_page(result: dict[str, Any], research_html: str) -> str:
    # The overview module also loads worker telemetry. Standalone research
    # fragments only need the frozen result and skip that dependency.
    from services.model_quality_overview import render_quality_overview

    return (
        render_quality_overview(result)
        + '<details class="quality-market-research" style="margin:16px 0;line-height:1.7;">'
        '<summary style="cursor:pointer;font-weight:650;">市场研究与历史统计（仅事后参考）</summary>'
        '<p>以下门槛只用于市场统计与调参研究，不代表解释质量；'
        '无需等到这些门槛满足，就可以核对具体新闻。历史契约保留但不混算。</p>'
        + research_html + '</details>'
    )


def _backtest_percentage(value: Any, digits: int = 1) -> str:
    return f"{float(value):.{digits}f}%" if isinstance(value, (int, float)) else "—"


def _direction_detail(row: dict[str, Any], prefix: str) -> str:
    samples = int(row.get(f"{prefix}_samples") or 0)
    days = int(row.get(f"{prefix}_unique_days") or 0)
    effective = row.get(f"{prefix}_effective_days")
    detail = f"n={samples} · {days}个结果日"
    if isinstance(effective, (int, float)):
        detail += f" · 有效日数 {effective:.2f}"
    ci = row.get(f"{prefix}_win_rate_ci95") or {}
    if row.get(f"{prefix}_sample_sufficient") and isinstance(ci, dict) and isinstance(ci.get("lower"), (int, float)):
        detail += f" · 近似95%CI {ci['lower']:.1f}–{ci['upper']:.1f}%"
    return detail


def _render_direction_metric(row: dict[str, Any], label: str, prefix: str) -> str:
    prefix = _effective_metric_prefix(row, prefix)
    samples = int(row.get(f"{prefix}_samples") or 0)
    if samples <= 0:
        return ""
    sufficient = bool(row.get(f"{prefix}_sample_sufficient"))
    display_value = _backtest_percentage(row.get(f"{prefix}_win_rate")) if sufficient else "待积累"
    detail = _direction_detail(row, prefix)
    return (
        f'<div class="score-validity-metric{"" if sufficient else " is-pending"}">'
        f'<span>{escape_html(label)}</span>'
        f'<b>{escape_html(display_value)}</b>'
        f'<small>{escape_html(detail)}</small>'
        '</div>'
    )


def _render_return_metric(
    row: dict[str, Any],
    label: str,
    value_key: str,
    samples_key: str,
    result_days_key: str,
    min_samples: int,
    min_result_days: int,
) -> str:
    clustered_samples_key = f"clustered_{samples_key}"
    if clustered_samples_key in row:
        samples = int(row[clustered_samples_key])
        value_key = f"clustered_{value_key}"
        result_days_key = f"clustered_{samples_key.removesuffix('_samples')}_unique_days"
    else:
        samples = int(row.get(samples_key) or 0)
    if samples <= 0:
        return ""
    result_days = int(row.get(result_days_key) or 0)
    sufficient = row.get(_return_sufficiency_key(row, samples_key)) is True
    display_value = _backtest_percentage(row.get(value_key), 3) if sufficient else "待积累"
    return (
        f'<div class="score-validity-metric{"" if sufficient else " is-pending"}">'
        f'<span>{escape_html(label)}</span><b>{escape_html(display_value)}</b>'
        f'<small>n={escape_html(samples)} · {escape_html(result_days)}个独立交易日</small>'
        '</div>'
    )


def _render_backtest_bucket(row: dict[str, Any], min_samples: int, min_result_days: int) -> str:
    themes = "、".join(f"{x['theme']}({x['count']})" for x in row.get("top_themes", [])[:3]) or "-"
    unknown = row.get("theme_unknown_samples")
    unknown_label = f" · 主题未知 {int(unknown)}条" if unknown is not None else ""
    # Old cached results without a maturity denominator cannot publish a
    # recurrence rate under the corrected observation contract.
    sample_count = int(row.get("theme_follow_samples") or 0)
    signal_days = int(row.get("theme_follow_unique_days") or 0)
    pending_count = row.get("theme_follow_pending_samples")
    pending_label = "未知" if pending_count is None else str(int(pending_count))
    recurrence_sufficient = row.get("theme_follow_sample_sufficient") is True
    recurrence_value = (
        _backtest_percentage(row.get("theme_follow_rate")) if recurrence_sufficient else "待积累"
    )
    direction_cards = "".join(
        _render_direction_metric(row, label, prefix) for label, prefix in _DIRECTION_METRICS
    )
    direction_html = (
        '<div class="score-validity-group-title">方向关联</div>'
        '<div class="score-validity-metrics">'
        f'{direction_cards}</div>'
        if direction_cards
        else '<div class="score-validity-wait">行情结果尚未形成；收盘数据到齐后展示 T0/T+1/T+2 方向关联。</div>'
    )
    return_cards = "".join(
        _render_return_metric(row, *spec, min_samples, min_result_days) for spec in _RETURN_METRICS
    )
    return_html = (
        '<div class="score-validity-group-title">目标日收益关联</div>'
        f'<div class="score-validity-metrics">{return_cards}</div>'
        if return_cards else ""
    )
    return (
        '<div class="score-validity-row" style="padding:10px 11px;margin-bottom:8px;border-radius:13px;'
        'background:hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 5%),0.34);'
        'border:1px solid hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 18%),0.12);font-size:12px;">'
        '<div style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:8px;">'
        f'<div style="font-weight:850;color:var(--color-text-base,inherit);font-size:13px;">{escape_html(row["bucket"])}</div>'
        f'<div style="font-size:11px;color:var(--color-text-subdue,inherit);">样本 {escape_html(row["samples"])} · 信号自然日 {escape_html(row.get("unique_signal_days", 0))}</div>'
        '</div>'
        '<div class="score-validity-metrics">'
        f'<div class="score-validity-metric"><span>均分</span><b>{escape_html(row["avg_score"])}</b></div>'
        f'<div class="score-validity-metric"><span>行情代理覆盖</span><b>{escape_html(row["mapping_coverage"])}%</b></div>'
        f'<div class="score-validity-metric{"" if recurrence_sufficient else " is-pending"}"><span>72小时主题复现</span><b>{escape_html(recurrence_value)}</b><small>已观察满72小时 n={escape_html(sample_count)} · {escape_html(signal_days)}个成熟信号自然日 · 待观察 {escape_html(pending_label)}条（不计成功或失败）{escape_html(unknown_label)}</small></div>'
        '</div>'
        f'{direction_html}{return_html}'
        '<div class="score-validity-themes">'
        '<span style="display:block;margin-bottom:3px;color:var(--color-text-subdue,inherit);font-size:11px;font-weight:650;">高频主题</span>'
        f'<div style="color:var(--color-text-base,inherit);font-size:12px;line-height:1.45;white-space:normal;overflow-wrap:anywhere;word-break:break-word;">{escape_html(themes)}</div>'
        '</div>'
        '</div>'
    )


def _clustered_theme_sample_count(theme_row: dict[str, Any]) -> int:
    if "clustered_t1_samples" in theme_row:
        return max(
            int(theme_row.get("clustered_t1_samples") or 0),
            int(theme_row.get("clustered_t2_samples") or 0),
        )
    return max(
        int(theme_row.get("t1_samples") or 0),
        int(theme_row.get("t2_samples") or 0),
    )


def _theme_horizon(theme: dict[str, Any], horizon: str) -> tuple[str, str]:
    prefix = _effective_metric_prefix(theme, horizon)
    sufficient = bool(theme.get(f"{prefix}_sample_sufficient"))
    rate = _backtest_percentage(theme.get(f"{prefix}_win_rate")) if sufficient else "待积累"
    return rate, _direction_detail(theme, prefix)


def _render_backtest_themes(result: dict[str, Any]) -> str:
    theme_rows = []
    ranked_themes = sorted(
        result.get("theme_win_rates", {}).items(),
        key=lambda item: (
            _clustered_theme_sample_count(item[1]),
            int(item[1].get("count") or 0),
        ),
        reverse=True,
    )[:6]
    for theme, t in ranked_themes:
        posterior_samples = _clustered_theme_sample_count(t)
        if posterior_samples <= 0:
            continue
        t1, t1_detail = _theme_horizon(t, "t1")
        t2, t2_detail = _theme_horizon(t, "t2")
        symbols = "/".join(str(item) for item in t.get("asset_symbols", [])) or "无行情代理"
        theme_rows.append(
            '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:7px 8px;'
            'border-radius:8px;background:hsla(var(--bgh),var(--bgs),calc(var(--bgl)+4%),0.26);margin-bottom:5px;'
            'font-size:12px;">'
            f'<div style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">'
            f'<span style="font-weight:700;color:var(--color-text-base,inherit);">{escape_html(theme)}</span>'
            f'<span style="color:var(--color-text-subdue,inherit);font-size:11px;margin-left:5px;">信号n={escape_html(t.get("count"))} · 后验n={escape_html(posterior_samples)} · {escape_html(symbols)} · 均分{escape_html(t.get("avg_score"))}</span></div>'
            f'<div style="max-width:62%;overflow-wrap:anywhere;color:var(--color-text-subdue,inherit);font-size:11px;text-align:right;line-height:1.45;">'
            f'<div>T+1 {escape_html(t1)} · {escape_html(t1_detail)}</div>'
            f'<div>T+2 {escape_html(t2)} · {escape_html(t2_detail)}</div></div></div>'
        )
    return (
        '<div style="margin-top:12px;">'
        '<div style="font-size:12px;color:var(--color-text-subdue,inherit);margin-bottom:6px;font-weight:650;">'
        'AI 主题 → 历史后验方向关联</div>'
        + "".join(theme_rows)
        + '</div>'
    ) if theme_rows else ""


def render_backtest_html(
    result: dict[str, Any], mapping_validation: dict[str, Any] | None = None,
    *, include_overview: bool = True,
) -> str:
    min_samples = int(result.get("min_statistical_samples") or _MIN_STATISTICAL_SAMPLES)
    min_result_days = int(
        result.get("min_independent_result_days") or _MIN_INDEPENDENT_RESULT_DAYS
    )
    active_rows = _active_backtest_rows(result)
    has_publishable_metric = _backtest_has_publishable_metric(active_rows)
    badge, _ = _backtest_badge(has_publishable_metric, result.get("history_status"))
    rows_html = "".join(
        _render_backtest_bucket(row, min_samples, min_result_days) for row in active_rows
    ) or '<div style="color:var(--color-text-subdue,inherit);padding:18px;text-align:center;">暂无足够样本</div>'
    theme_html = _render_backtest_themes(result)
    unknown = result.get("theme_unknown_samples")
    unknown_label = f" · 主题未知 {int(unknown)}条" if unknown is not None else ""
    maturity_message = (
        "已有指标达到展示门槛；不代表调参研究样本条件满足。"
        if has_publishable_metric
        else f"价格指标需 n≥{min_samples} 且独立结果交易日≥{min_result_days}；主题复现需观察满72小时的样本≥{min_samples}、信号自然日≥{min_result_days}。未满观察期不算失败。"
    )
    score_html = (
        '<div class="score-validity" style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;padding:2px 2px 8px;max-width:100%;overflow:hidden;">'
        '<style>'
        '.score-validity *{box-sizing:border-box;}'
        '.score-validity-summary{font-size:12px;color:var(--color-text-subdue,inherit);line-height:1.45;min-width:0;}'
        '.score-validity-top{display:flex;align-items:flex-start;justify-content:space-between;gap:8px;margin-bottom:10px;min-width:0;}'
        '.score-validity-badge{font-size:11px;color:#fbbf24;background:rgba(251,191,36,.12);border:1px solid rgba(251,191,36,.22);padding:4px 8px;border-radius:999px;white-space:nowrap;flex-shrink:0;}'
        '.score-validity-maturity{margin-bottom:10px;padding:8px 10px;border-radius:10px;background:rgba(251,191,36,.08);border:1px solid rgba(251,191,36,.16);font-size:11px;line-height:1.5;color:var(--color-text-subdue,inherit);}'
        '.score-validity-maturity b{color:#fbbf24;margin-right:5px;}'
        '.score-validity-metrics{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:7px;margin-bottom:8px;}'
        '.score-validity-metric{min-width:0;border-radius:9px;background:hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 2%),0.28);padding:6px 7px;}'
        '.score-validity-metric.is-pending b{color:var(--color-text-subdue,inherit);font-weight:650;}'
        '.score-validity-metric span{display:block;color:var(--color-text-subdue,inherit);font-size:11px;margin-bottom:2px;}'
        '.score-validity-metric b{display:block;color:var(--color-text-base,inherit);font-size:13px;line-height:1.2;overflow-wrap:anywhere;}'
        '.score-validity-metric small{display:block;color:var(--color-text-subdue,inherit);font-size:10px;line-height:1.4;margin-top:3px;overflow-wrap:anywhere;}'
        '.score-validity-group-title{font-size:11px;color:var(--color-text-subdue,inherit);font-weight:650;margin:9px 0 5px;}'
        '.score-validity-wait{font-size:11px;color:var(--color-text-subdue,inherit);padding:7px 8px;margin-bottom:8px;border-radius:8px;border:1px dashed hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 18%),0.18);}'
        '.score-validity-note{font-size:11px;color:var(--color-text-subdue,inherit);line-height:1.55;margin-top:8px;overflow-wrap:anywhere;}'
        '.score-validity-note summary{cursor:pointer;font-weight:650;}'
        '.score-validity-note div{margin-top:6px;}'
        '.score-cohort-history{margin:0 0 10px;padding:9px 10px;border-radius:11px;background:hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 3%),.2);border:1px solid hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 18%),.12);}'
        '.score-cohort-title{font-size:11px;color:var(--color-text-subdue,inherit);font-weight:700;margin-bottom:6px;}'
        '.score-cohort-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px;}'
        '.score-cohort-card{min-width:0;padding:7px 8px;border-radius:9px;background:hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 5%),.28);}'
        '.score-cohort-card span,.score-cohort-card small{display:block;color:var(--color-text-subdue,inherit);font-size:10px;line-height:1.45;overflow-wrap:anywhere;}'
        '.score-cohort-card b{display:block;color:var(--color-text-base,inherit);font-size:13px;margin:2px 0;overflow-wrap:anywhere;}'
        '.score-cohort-note{font-size:10px;color:var(--color-text-subdue,inherit);line-height:1.55;margin-top:6px;}'
        '.score-bridge-preview{margin:0 0 10px;padding:9px 10px;border-radius:11px;background:rgba(96,165,250,.06);border:1px solid rgba(96,165,250,.2)}'
        '.score-bridge-title{display:flex;justify-content:space-between;gap:8px;font-size:11px;line-height:1.45}.score-bridge-title span,.score-bridge-note{color:var(--color-text-subdue,inherit)}'
        '.score-bridge-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px;margin-top:7px}.score-bridge-card{min-width:0;padding:7px 8px;border-radius:9px;background:hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 5%),.28)}.score-bridge-card.is-preview{border:1px dashed rgba(96,165,250,.3)}'
        '.score-bridge-card span,.score-bridge-card small{display:block;color:var(--color-text-subdue,inherit);font-size:10px;line-height:1.45;overflow-wrap:anywhere}.score-bridge-card b{display:block;color:var(--color-text-base,inherit);font-size:13px;margin:2px 0;overflow-wrap:anywhere}.score-bridge-note{font-size:10px;line-height:1.55;margin-top:7px}.score-bridge-note b{color:#60a5fa}'
        '.score-funnel{margin:0 0 10px;padding:9px 10px;border-radius:11px;border:1px solid hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 18%),.12);}'
        '.score-funnel-title{display:flex;justify-content:space-between;gap:8px;font-size:11px;line-height:1.45}.score-funnel-title span,.score-funnel-label,.score-funnel-note{color:var(--color-text-subdue,inherit)}'
        '.score-funnel-label{font-size:10px;font-weight:650;margin:8px 0 4px}.score-funnel-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px}'
        '.score-funnel-card{min-width:0;padding:6px 7px;border-radius:8px;background:hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 3%),.24)}.score-funnel-card span,.score-funnel-card small{display:block;font-size:10px;line-height:1.4;color:var(--color-text-subdue,inherit);overflow-wrap:anywhere}.score-funnel-card b{display:block;font-size:13px;color:var(--color-text-base,inherit);margin:2px 0}.score-funnel-note{font-size:10px;line-height:1.5;margin-top:7px}'
        '@media (max-width:520px){.score-funnel-title,.score-bridge-title{display:block}.score-funnel-title span,.score-bridge-title span{display:block;margin-top:2px}.score-funnel-grid,.score-bridge-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}'
        '@media (max-width:380px){.score-validity-top{flex-direction:column;}.score-validity-badge{align-self:flex-start;}.score-validity-metrics{grid-template-columns:repeat(2,minmax(0,1fr))!important;}}'
        '</style>'
        '<div class="score-validity-top">'
        f'<div class="score-validity-summary">请求窗口 {escape_html(result.get("requested_days", result.get("days")))}天 · '
        f'实际 {escape_html(result.get("actual_start_date") or "尚无快照")} 至 {escape_html(result.get("actual_end_date") or "—")} '
        f'({escape_html(result.get("actual_window_days", 0))}天) · {escape_html(_score_sample_label(result))} {escape_html(result.get("deduped_samples"))} · '
        f'信号自然日 {escape_html(result.get("unique_signal_days", 0))}{escape_html(unknown_label)}</div>'
        f'<div class="score-validity-badge">{escape_html(badge)}</div>'
        '</div>'
        f'{_render_score_evidence(result, compact=False)}'
        f'<div class="score-validity-maturity"><b>{escape_html(badge)}</b>{escape_html(maturity_message)}</div>'
        f'{rows_html}'
        f'{theme_html}'
        '<details class="score-validity-note"><summary>口径与限制</summary><div>'
        f'{escape_html(result.get("note"))} '
        f'数据源：{escape_html(result.get("data_source", "legacy_news_cache"))}；原始{escape_html(result.get("raw_samples"))}条，'
        f'原子事件去重{escape_html(result.get("dedupe_removed"))}条，事后剔除{escape_html(result.get("invalid_samples"))}条。'
        f'行情代理覆盖率 {escape_html(result.get("proxy_coverage", result.get("mapping_coverage", 0)))}%；'
        f'聚类身份回退 {escape_html(result.get("cluster_identity_fallback_samples", 0))} 条，'
        f'不可聚类指标观察 {escape_html(result.get("unclusterable_metric_observations", 0))} 条，'
        f'结果日无法确定 {escape_html(result.get("cluster_result_date_unavailable_observations", 0))} 条。</div></details>'
        '</div>'
    )
    if mapping_validation is not None:
        score_html += render_mapping_validation_html(mapping_validation)
    return _quality_page(result, score_html) if include_overview else score_html
