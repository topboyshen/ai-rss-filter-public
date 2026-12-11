"""Render mapping validation results without fetching or modifying observations."""

from __future__ import annotations

from typing import Any

from services.mapping_validation_policy import (
    _MIN_MAPPING_SAMPLES,
    _MIN_INDEPENDENT_EVENTS,
    _MIN_INDEPENDENT_RESULT_DAYS,
    _MIN_SECURITIES,
    _OPTIMIZATION_MIN_MAPPING_SAMPLES,
    _OPTIMIZATION_MIN_INDEPENDENT_EVENTS,
    _OPTIMIZATION_MIN_INDEPENDENT_RESULT_DAYS,
    _OPTIMIZATION_MIN_SECURITIES,
    _OPTIMIZATION_MIN_EVIDENCE_COVERAGE,
    _mapping_optimization_state,
    _market_date,
)
from utils.helpers import escape_html


def _pct(value: object, digits: int = 1) -> str:
    return f"{float(value):.{digits}f}%" if isinstance(value, (int, float)) else "—"


def _render_mapping_optimization_html(
    result: dict[str, Any], *, compact: bool
) -> str:
    state = result.get("optimization") or _mapping_optimization_state(
        result.get("horizons") or [], result.get("evidence_coverage")
    )
    requirements = state.get("requirements") or {}
    stage = str(state.get("stage") or "insufficient")
    color = (
        "#ef4444"
        if stage == "data_failed"
        else "#60a5fa"
        if stage == "candidate"
        else "#fbbf24"
    )
    progress = (
        f"{str(state.get('scope_label') or '当前统计窗口')} · "
        f"{str(state.get('basis_horizon') or 'T+1')} 后验进度：已结算方向样本 "
        f"{int(state.get('directional_pairs') or 0)}/"
        f"{int(requirements.get('directional_pairs') or _OPTIMIZATION_MIN_MAPPING_SAMPLES)} · "
        f"已结算独立事件 {int(state.get('independent_events') or 0)}/"
        f"{int(requirements.get('independent_events') or _OPTIMIZATION_MIN_INDEPENDENT_EVENTS)} · "
        f"已覆盖结果交易日 {int(state.get('independent_result_days') or 0)}/"
        f"{int(requirements.get('independent_result_days') or _OPTIMIZATION_MIN_INDEPENDENT_RESULT_DAYS)} · "
        f"已结算证券 {int(state.get('unique_securities') or 0)}/"
        f"{int(requirements.get('unique_securities') or _OPTIMIZATION_MIN_SECURITIES)} · "
        f"当前映射证据覆盖 {float(state.get('evidence_coverage') or 0):.2f}%/"
        f"{float(requirements.get('evidence_coverage') or _OPTIMIZATION_MIN_EVIDENCE_COVERAGE):.2f}%"
    )
    roadmap = " → ".join(
        str(item.get("label") or "") for item in state.get("roadmap") or []
    )
    margin = "margin:6px 0 0;" if compact else "margin:0 0 10px;"
    summary_html = (
        f'<div class="mapping-optimization-state" style="{margin}padding:8px 10px;border-radius:10px;'
        f'background:{color}12;border:1px solid {color}2e;font-size:11px;line-height:1.55;">'
        f'<div><b style="color:{color};margin-right:6px;">映射策略：{escape_html(state.get("stage_label") or "样本不足")}</b>'
        f'{escape_html(state.get("recommendation") or "保持现行映射标准。")} '
        '<span style="color:var(--color-text-subdue,inherit);">不自动应用</span></div>'
        f'<div style="color:var(--color-text-subdue,inherit);">{escape_html(progress)}'
        + (f' · {escape_html(roadmap)}' if roadmap and not compact else "")
        + '</div></div>'
    )
    return summary_html


def _short_contract_version(value: object) -> str:
    text = str(value or "—")
    prefix, separator, suffix = text.rpartition(":")
    if separator and len(suffix) > 8:
        return f"{prefix}:{suffix[:8]}"
    return text if len(text) <= 24 else text[:21] + "…"


def _render_mapping_contract_ledger(result: dict[str, Any]) -> str:
    current = {
        key: result.get(key)
        for key in (
            "strategy_version",
            "mapping_version",
            "actual_start_date",
            "actual_end_date",
            "selected_signals",
            "frozen_signals",
            "formal_pairs",
            "directional_pairs",
            "concept_pairs_excluded",
            "horizons",
            "status",
        )
    }
    cohorts = [(True, current)] + [
        (False, dict(item)) for item in result.get("historical_contracts") or []
    ]
    current_row = ""
    historical_rows: list[str] = []
    for is_current, cohort in cohorts:
        horizons = list(cohort.get("horizons") or [])
        t1 = next((row for row in horizons if row.get("horizon") == "T+1"), {})
        display_horizon = next(
            (row for row in horizons if bool(row.get("publishable"))), t1
        )
        if not bool(cohort.get("data_complete", result.get("data_complete", True))):
            posterior = "后验读取失败"
            maturity = "本契约暂停发布"
        elif display_horizon.get("publishable"):
            ci = display_horizon.get("excess_hit_rate_ci95") or {}
            posterior = (
                f"{display_horizon.get('horizon') or 'T+1'} 命中 "
                f"{_pct(display_horizon.get('excess_hit_rate'))} · "
                f"CI {ci.get('lower', '—')}–{ci.get('upper', '—')}%"
            )
            maturity = "本契约已达门槛"
        else:
            posterior = (
                f"{display_horizon.get('horizon') or 'T+1'} 到期/结算 "
                f"{int(display_horizon.get('due_pairs') or 0)}/"
                f"{int(display_horizon.get('complete_pairs') or 0)}"
            )
            maturity = "本契约未达门槛"
        date_start = str(cohort.get("actual_start_date") or "—")
        date_end = str(cohort.get("actual_end_date") or "—")
        date_label = date_start if date_start == date_end else f"{date_start} 至 {date_end}"
        badge = "当前正式" if is_current else "历史参考"
        badge_color = "#60a5fa" if is_current else "#a1a1aa"
        row_html = (
            '<div class="mapping-contract-row">'
            '<div class="mapping-contract-id">'
            f'<span style="color:{badge_color};border-color:{badge_color};">{badge}</span>'
            f'<b>{escape_html(_short_contract_version(cohort.get("strategy_version")))} × '
            f'{escape_html(_short_contract_version(cohort.get("mapping_version")))}</b>'
            f'<small>{escape_html(date_label)} · {escape_html(maturity)}</small></div>'
            '<div class="mapping-contract-stat"><span>入选 / 冻结</span>'
            f'<b>{escape_html(int(cohort.get("selected_signals") or 0))} / '
            f'{escape_html(int(cohort.get("frozen_signals") or 0))}</b></div>'
            '<div class="mapping-contract-stat"><span>正式映射 / 方向假设</span>'
            f'<b>{escape_html(int(cohort.get("formal_pairs") or 0))} / '
            f'{escape_html(int(cohort.get("directional_pairs") or 0))}</b>'
            f'<small>概念排除 {escape_html(int(cohort.get("concept_pairs_excluded") or 0))}</small></div>'
            '<div class="mapping-contract-stat"><span>独立后验</span>'
            f'<b>{escape_html(posterior)}</b>'
            f'<small>方向 {escape_html(int(display_horizon.get("directional_complete_pairs") or 0))} · '
            f'事件 {escape_html(int(display_horizon.get("independent_events") or 0))} · '
            f'结果日 {escape_html(int(display_horizon.get("independent_result_days") or 0))}</small></div>'
            '</div>'
        )
        if is_current:
            current_row = row_html
        else:
            historical_rows.append(row_html)
    truncated = int(result.get("historical_contracts_truncated") or 0)
    truncation_note = (
        f"；另有 {truncated} 个更早契约未载入本页" if truncated > 0 else ""
    )
    history_count = int(
        result.get("historical_contract_count") or len(historical_rows)
    )
    archived_selected = int(
        result.get("archived_contract_selected_signals")
        or sum(
            int(item.get("selected_signals") or 0)
            for item in result.get("historical_contracts") or []
        )
    )
    history_html = ""
    if historical_rows:
        history_html = (
            '<details class="mapping-contract-history">'
            '<summary><b>'
            f'历史契约 {escape_html(history_count)} 个 · 旧契约入选 {escape_html(archived_selected)} 条'
            '</b><span>默认折叠 · 仅作分版本参考'
            f'{escape_html(truncation_note)}</span></summary>'
            + "".join(historical_rows)
            + '</details>'
        )
    return (
        '<div class="mapping-contract-ledger">'
        '<div class="mapping-contract-title"><b>契约后验账本</b>'
        '<span>当前契约直接展示并用于正式结论；旧契约逐个独立结算，禁止跨契约合并命中率。</span></div>'
        + current_row
        + history_html
        + '</div>'
    )


def _render_mapping_eligibility_funnel_html(result: dict[str, Any]) -> str:
    funnel = result.get("eligibility_funnel")
    if not isinstance(funnel, dict):
        return ""
    signals = funnel.get("signals") if isinstance(funnel.get("signals"), dict) else {}
    pairs = funnel.get("pairs") if isinstance(funnel.get("pairs"), dict) else {}
    outcomes = funnel.get("outcomes") if isinstance(funnel.get("outcomes"), list) else []
    t1 = next(
        (
            row
            for row in outcomes
            if isinstance(row, dict) and row.get("horizon") == "T+1"
        ),
        {},
    )

    def card(label: str, value: object, note: str) -> str:
        return (
            '<div class="mapping-funnel-card">'
            f'<span>{escape_html(label)}</span><b>{escape_html(int(value or 0))}</b>'
            f'<small>{escape_html(note)}</small></div>'
        )

    return (
        '<section class="mapping-funnel">'
        '<div class="mapping-funnel-title"><b>映射资格漏斗</b>'
        '<span>先按信号检查冻结关系，再单列映射对和到期结果。</span></div>'
        '<div class="mapping-funnel-label">信号单位</div>'
        '<div class="mapping-funnel-grid">'
        + card("最终入选", signals.get("selected"), "当前精确契约")
        + card(
            "无有效冻结关系",
            signals.get("without_valid_frozen_mapping"),
            "保持缺失，不反向补写",
        )
        + card("仅概念关系", signals.get("concept_only"), "不进入正式方向分母")
        + card("正式个股映射", signals.get("formal_mapped"), "排除仅概念关系")
        + '</div><div class="mapping-funnel-label">映射对与事件结果（不同计量单位）</div>'
        '<div class="mapping-funnel-grid">'
        + card("正式映射对", pairs.get("formal"), "direct/upstream/downstream/ecosystem")
        + card("有方向假设", pairs.get("directional"), "正式映射对的子集")
        + card("时点证据支持", pairs.get("evidence_backed"), "与方向假设正交")
        + card(
            "T+1已结算方向",
            t1.get("directional_complete_pairs"),
            f"{int(t1.get('independent_events') or 0)}事件 / {int(t1.get('independent_result_days') or 0)}结果日",
        )
        + '</div><div class="mapping-funnel-note">'
        f'{escape_html(funnel.get("note") or "")} '
        f'T+1到期/完成 {escape_html(int(t1.get("due_pairs") or 0))}/'
        f'{escape_html(int(t1.get("complete_pairs") or 0))}；概念映射对排除 '
        f'{escape_html(int(pairs.get("concept_excluded") or 0))}。</div></section>'
    )


def render_mapping_validation_compact_html(result: dict[str, Any]) -> str:
    enabled = bool(result.get("enabled"))
    formal_pairs = int(result.get("formal_pairs") or 0)
    directional_pairs = int(result.get("directional_pairs") or 0)
    t1 = next(
        (row for row in result.get("horizons") or [] if row.get("horizon") == "T+1"),
        {},
    )
    if result.get("status") == "data_failed":
        summary = "后验只读链路失败 · 已停止发布结论"
        color = "#ef4444"
    elif not enabled:
        summary = "前瞻冻结账本尚未初始化"
        color = "#a1a1aa"
    elif formal_pairs == 0:
        summary = "前瞻冻结已启用 · 新样本 0"
        color = "#fbbf24"
    else:
        summary = (
            f"明确映射 {formal_pairs} · 有方向假设 {directional_pairs} · "
            f"T+1已结算 {int(t1.get('complete_pairs') or 0)}"
        )
        color = "#34d399" if bool(t1.get("publishable")) else "#fbbf24"
    ledger_selected = int(result.get("ledger_selected_signals") or 0)
    current_selected = int(result.get("selected_signals") or 0)
    contract_count = int(result.get("ledger_contract_count") or 0)
    archived_selected = int(result.get("archived_contract_selected_signals") or 0)
    if ledger_selected > 0:
        summary += (
            f"；前瞻账本 {ledger_selected} 条/{contract_count}个契约，"
            f"当前契约 {current_selected} 条"
        )
        if archived_selected > 0:
            summary += f"，旧契约 {archived_selected} 条分版本保留"
    status_label = str(result.get("status_label") or "待积累")
    if status_label == "数据积累中":
        status_label = "当前契约积累中"
    summary_html = (
        '<div class="mapping-validity-compact" style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;'
        'margin-top:9px;padding:9px 2px 1px;border-top:1px solid hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 18%),.16);'
        'display:flex;align-items:center;justify-content:space-between;gap:10px;font-size:11px;line-height:1.5;">'
        '<span style="min-width:0;color:var(--color-text-subdue,inherit);">'
        '<b style="color:var(--color-text-base,inherit);margin-right:5px;">个股映射后验</b>'
        f'{escape_html(summary)}；历史关联，不等于语义准确。</span>'
        f'<span style="color:{color};white-space:nowrap;">{escape_html(status_label)}</span>'
        '</div>'
    )
    return summary_html + _render_mapping_optimization_html(result, compact=True)


def render_mapping_validation_html(result: dict[str, Any]) -> str:
    enabled = bool(result.get("enabled"))
    relation_rows = []
    for row in result.get("relation_rows") or []:
        coverage = (
            row.get("evidence_backed_pairs", 0) / row.get("pairs", 1) * 100.0
            if int(row.get("pairs") or 0) > 0
            else None
        )
        relation_rows.append(
            '<div class="mapping-validity-relation">'
            f'<b>{escape_html(row.get("label"))}</b>'
            f'<span>{escape_html(row.get("pairs", 0))}对 · 方向{escape_html(row.get("directional_pairs", 0))} · '
            f'证据{escape_html(_pct(coverage))}</span></div>'
        )
    horizon_rows = []
    for row in result.get("horizons") or []:
        if row.get("publishable"):
            ci = row.get("excess_hit_rate_ci95") or {}
            association = (
                f"{_pct(row.get('excess_hit_rate'))} "
                f"(95%CI {ci.get('lower', '—')}–{ci.get('upper', '—')}%)"
            )
            excess = f"均值 {_pct(row.get('mean_signed_excess'), 3)}"
        elif result.get("status") == "data_failed":
            association = "读取失败"
            excess = "停止发布"
        else:
            association = "待积累"
            excess = "暂不展示"
        horizon_rows.append(
            '<div class="mapping-validity-horizon">'
            f'<b>{escape_html(row.get("horizon"))}</b>'
            f'<span>到期/结算 {escape_html(row.get("due_pairs", 0))}/{escape_html(row.get("complete_pairs", 0))}</span>'
            f'<span>已结算方向 n={escape_html(row.get("directional_complete_pairs", 0))} · '
            f'{escape_html(row.get("independent_events", 0))}事件 · '
            f'{escape_html(row.get("independent_result_days", 0))}日</span>'
            f'<span>{escape_html(association)}</span><span>{escape_html(excess)}</span>'
            '</div>'
        )
    if not horizon_rows:
        horizon_rows.append(
            '<div class="mapping-validity-empty">前瞻冻结已启用，等待新的最终入选映射形成。</div>'
        )
    started = (
        _market_date(result.get("started_at")) if result.get("started_at") else "—"
    )
    status_color = (
        "#34d399"
        if result.get("status") == "threshold_met"
        else "#ef4444"
        if result.get("status") == "data_failed"
        else "#fbbf24"
    )
    if not enabled:
        status_color = "#a1a1aa"
    status_label = str(result.get("status_label") or "待积累")
    if status_label == "数据积累中":
        status_label = "当前契约积累中"
    cohort_history = _render_mapping_contract_ledger(result)
    return (
        '<section class="mapping-validity" style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;'
        'margin-top:14px;padding:13px 2px 5px;border-top:1px solid hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 18%),.18);">'
        '<style>'
        '.mapping-validity *{box-sizing:border-box}.mapping-validity-head{display:flex;justify-content:space-between;gap:10px;align-items:flex-start;margin-bottom:10px}'
        '.mapping-validity-sub{font-size:11px;color:var(--color-text-subdue,inherit);line-height:1.5;margin-top:3px}'
        '.mapping-validity-badge{font-size:11px;padding:4px 8px;border-radius:999px;white-space:nowrap}'
        '.mapping-validity-metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:7px;margin-bottom:9px}'
        '.mapping-validity-metric,.mapping-validity-relation{padding:7px 8px;border-radius:9px;background:hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 3%),.28);min-width:0}'
        '.mapping-validity-metric span,.mapping-validity-relation span{display:block;font-size:10px;color:var(--color-text-subdue,inherit);margin-bottom:2px}'
        '.mapping-validity-metric b,.mapping-validity-relation b{font-size:13px;color:var(--color-text-base,inherit);overflow-wrap:anywhere}'
        '.mapping-validity-relations{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;margin:8px 0}'
        '.mapping-validity-relation span{margin:3px 0 0;line-height:1.35}'
        '.mapping-validity-horizon{display:grid;grid-template-columns:.45fr .9fr 1.3fr 1.25fr .75fr;gap:7px;align-items:center;padding:8px 9px;border-radius:8px;margin-bottom:5px;background:hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 2%),.24);font-size:11px;line-height:1.45;color:var(--color-text-subdue,inherit)}'
        '.mapping-validity-horizon b{color:var(--color-text-base,inherit)}.mapping-validity-empty{font-size:11px;color:var(--color-text-subdue,inherit);padding:9px;border:1px dashed hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 18%),.18);border-radius:8px}'
        '.mapping-validity-note{font-size:11px;color:var(--color-text-subdue,inherit);line-height:1.6;margin-top:8px}'
        '.mapping-contract-ledger{margin:0 0 10px;border:1px solid hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 18%),.14);border-radius:10px;overflow:hidden}'
        '.mapping-contract-title{display:flex;justify-content:space-between;gap:10px;padding:8px 10px;background:hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 3%),.28);font-size:11px;line-height:1.5}.mapping-contract-title span{color:var(--color-text-subdue,inherit);text-align:right}'
        '.mapping-contract-row{display:grid;grid-template-columns:minmax(190px,1.35fr) minmax(75px,.55fr) minmax(85px,.65fr) minmax(180px,1.2fr);gap:8px;align-items:center;padding:8px 9px;border-top:1px solid hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 18%),.1)}'
        '.mapping-contract-id,.mapping-contract-stat{min-width:0}.mapping-contract-id span{display:inline-block;margin-right:5px;padding:2px 5px;border:1px solid;border-radius:999px;font-size:10px;vertical-align:1px}.mapping-contract-id b,.mapping-contract-stat b{font-size:11px;color:var(--color-text-base,inherit);overflow-wrap:anywhere}.mapping-contract-id small,.mapping-contract-stat span,.mapping-contract-stat small{display:block;margin-top:2px;font-size:10px;line-height:1.4;color:var(--color-text-subdue,inherit)}'
        '.mapping-contract-history{border-top:1px solid hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 18%),.12)}.mapping-contract-history summary{display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:7px;padding:8px 10px;cursor:pointer;font-size:11px;line-height:1.5;color:var(--color-text-base,inherit);list-style:none}.mapping-contract-history summary::-webkit-details-marker{display:none}.mapping-contract-history summary::before{content:"▸";color:var(--color-text-subdue,inherit)}.mapping-contract-history[open] summary::before{content:"▾"}.mapping-contract-history summary span{color:var(--color-text-subdue,inherit);text-align:right;font-weight:400}.mapping-contract-history summary:focus-visible{outline:2px solid var(--color-primary,#60a5fa);outline-offset:-2px}.mapping-contract-history[open] summary{background:hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 3%),.2)}'
        '.mapping-funnel{margin:0 0 10px;padding:9px 10px;border-radius:10px;border:1px solid hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 18%),.14)}.mapping-funnel-title{display:flex;justify-content:space-between;gap:8px;font-size:11px;line-height:1.45}.mapping-funnel-title span,.mapping-funnel-label,.mapping-funnel-note{color:var(--color-text-subdue,inherit)}.mapping-funnel-label{font-size:10px;font-weight:650;margin:8px 0 4px}.mapping-funnel-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px}.mapping-funnel-card{min-width:0;padding:6px 7px;border-radius:8px;background:hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 3%),.24)}.mapping-funnel-card span,.mapping-funnel-card small{display:block;font-size:10px;line-height:1.4;color:var(--color-text-subdue,inherit);overflow-wrap:anywhere}.mapping-funnel-card b{display:block;font-size:13px;color:var(--color-text-base,inherit);margin:2px 0}.mapping-funnel-note{font-size:10px;line-height:1.5;margin-top:7px}'
        '@media(max-width:520px){.mapping-validity-metrics{grid-template-columns:repeat(2,minmax(0,1fr))}.mapping-validity-relations{grid-template-columns:1fr 1fr}.mapping-validity-horizon{grid-template-columns:.5fr 1fr 1.4fr}.mapping-validity-horizon span:nth-last-child(-n+2){display:none}.mapping-contract-title{display:block}.mapping-contract-title span{display:block;text-align:left;margin-top:2px}.mapping-contract-history summary{grid-template-columns:auto minmax(0,1fr)}.mapping-contract-history summary span{grid-column:2;text-align:left}.mapping-contract-row,.mapping-funnel-grid{grid-template-columns:1fr 1fr}.mapping-contract-id{grid-column:1/-1}.mapping-contract-stat:last-child{grid-column:1/-1}}'
        '</style>'
        '<div class="mapping-validity-head"><div>'
        '<div style="font-size:14px;font-weight:850;color:var(--color-text-base,inherit);">个股映射后验关联</div>'
        f'<div class="mapping-validity-sub">前瞻冻结起始 {escape_html(started)} · 当前策略 {escape_html(result.get("strategy_version") or "—")} · '
        f'映射契约 {escape_html(result.get("mapping_version") or "—")}</div></div>'
        f'<div class="mapping-validity-badge" style="color:{status_color};border:1px solid {status_color};">'
        f'{escape_html(status_label)}</div></div>'
        f'{_render_mapping_optimization_html(result, compact=False)}'
        f'{cohort_history}'
        f'{_render_mapping_eligibility_funnel_html(result)}'
        '<div class="mapping-validity-metrics">'
        f'<div class="mapping-validity-metric"><span>最终入选信号</span><b>{escape_html(result.get("selected_signals", 0))}</b></div>'
        f'<div class="mapping-validity-metric"><span>明确映射对</span><b>{escape_html(result.get("formal_pairs", 0))}</b></div>'
        f'<div class="mapping-validity-metric"><span>有方向假设</span><b>{escape_html(result.get("directional_pairs", 0))}</b></div>'
        f'<div class="mapping-validity-metric"><span>证据完备率</span><b>{escape_html(_pct(result.get("evidence_coverage")))}</b></div>'
        '</div>'
        f'<div class="mapping-validity-sub">明确映射覆盖 {escape_html(_pct(result.get("formal_mapping_coverage")))} · '
        f'{escape_html(result.get("unique_events", 0))}个独立事件 · {escape_html(result.get("unique_securities", 0))}只股票 · '
        f'概念候选排除 {escape_html(result.get("concept_pairs_excluded", 0))} 对</div>'
        f'<div class="mapping-validity-relations">{"".join(relation_rows)}</div>'
        f'{"".join(horizon_rows)}'
        '<div class="mapping-validity-note">'
        f'发布门槛：已结算方向样本≥{escape_html(result.get("min_mapping_samples", _MIN_MAPPING_SAMPLES))}、'
        f'已结算独立事件≥{escape_html(result.get("min_independent_events", _MIN_INDEPENDENT_EVENTS))}、'
        f'独立结果交易日≥{escape_html(result.get("min_independent_result_days", _MIN_INDEPENDENT_RESULT_DAYS))}、'
        f'已结算证券≥{escape_html(result.get("min_securities", _MIN_SECURITIES))}；未达门槛不展示命中率和收益。'
        f' 已排除 {escape_html(result.get("legacy_v4_outcomes_excluded", 0))} 条映射未冻结的旧 V4 结果。'
        '“证据完备”只表示映射有当时可见的支持材料；市场表现是后验关联，不证明因果、荐股价值或语义映射正确。'
        '真正的映射 precision/recall 仍需人工标注；Wilson 区间未校正同一结果日跨事件相关性，'
        '候选规则还须按结果日分块留出验证。 '
        '<a href="/events" style="color:var(--color-primary,inherit);text-decoration:none;">查看映射样本 →</a>'
        '</div></section>'
    )
