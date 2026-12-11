"""Render the compact homepage card and the complete briefing from a finished result."""

import hashlib
import re
from datetime import datetime
from html import escape
from typing import Any
from zoneinfo import ZoneInfo

from core.briefing_sources import _briefing_source_label
from core.theme_rules import canonical_theme_name, theme_display_name
from services.quant_market_context import render_quant_market_context_html
from utils.beijing_time import beijing_now
from utils.helpers import escape_html, safe_http_url

_TZ = ZoneInfo("Asia/Shanghai")

_EVIDENCE_STYLE = (
    "<style>"
    ".briefing-reading-theme-tag{font-size:12px !important;font-weight:750;}"
    ".briefing-reading-news-title{font-size:17px !important;font-weight:650;line-height:1.5;"
    "overflow-wrap:anywhere;}"
    ".briefing-reading-meta,.briefing-reading-facts,.briefing-reading-coverage{"
    "font-size:12px !important;color:var(--color-text-subdue,inherit);overflow-wrap:anywhere;}"
    "</style>"
)


def _ingest_label(article: dict) -> str:
    """Explicit ingest timestamp first; a display string stays as-is."""
    for key in ("first_seen_at", "created_at", "time"):
        try:
            stamp = int(article.get(key))
        except (TypeError, ValueError):
            stamp = 0
        if stamp > 0:
            return "收录 " + datetime.fromtimestamp(stamp, _TZ).strftime("%m-%d %H:%M")
    text = str(article.get("time") or "").strip()
    if re.fullmatch(r"\d{2}-\d{2} \d{2}:\d{2}", text):
        return f"收录 {text}"
    return "收录时间未记录"


def _representative_article(theme: dict):
    """First stored representative item of the theme; never re-ranked."""
    articles = theme.get("articles")
    if isinstance(articles, list) and articles and isinstance(articles[0], dict):
        return articles[0]
    return None


def _render_theme(theme: dict) -> str:
    title = str(theme.get("theme_display_name") or theme_display_name(theme.get("theme", "")))
    direction = escape(str(theme.get("direction", "中性")))
    importance = escape(str(theme.get("importance", 0)))
    article = _representative_article(theme)
    parts = [
        '<div class="briefing-reading-theme" style="padding:9px 0;'
        'border-bottom:1px solid rgba(148,163,184,.16);">',
        f'<div class="briefing-reading-theme-tag" style="font-size:12px !important;font-weight:750;">'
        f"{escape(title)}</div>",
    ]
    if article is None:
        parts.append(
            '<div class="briefing-reading-news-title" style="font-size:17px !important;'
            'font-weight:650;line-height:1.5;overflow-wrap:anywhere;">暂无代表情报</div>'
        )
    else:
        news_title = escape(str(article.get("title") or "暂无代表情报"))
        raw_link = str(article.get("link") or article.get("url") or "").strip()
        link = safe_http_url(raw_link, "") if raw_link.startswith(("http://", "https://")) else ""
        if link == "#" or not link.startswith(("http://", "https://")):
            link = ""
        if link:
            parts.append(
                f'<a class="briefing-reading-news-title" style="font-size:17px !important;font-weight:650;'
                f'line-height:1.5;overflow-wrap:anywhere;" href="{escape(link)}" '
                f'target="_blank" rel="noopener noreferrer">{news_title}</a>'
            )
        else:
            parts.append(
                f'<div class="briefing-reading-news-title" style="font-size:17px !important;'
                f'font-weight:650;line-height:1.5;overflow-wrap:anywhere;">{news_title}</div>'
            )
        publisher = str(
            _briefing_source_label(article)
            or article.get("source_name") or article.get("source") or ""
        ).strip()
        prefix = f"{escape(publisher)} · " if publisher else ""
        parts.append(
            f'<div class="briefing-reading-meta" style="font-size:12px !important;">'
            f"{prefix}{_ingest_label(article)}</div>"
        )
    parts.append(
        f'<div class="briefing-reading-facts" style="font-size:12px !important;">'
        f"方向：{direction} · 主题重要度 {importance}/10</div>"
    )
    coverage = str(theme.get("source_confirmation") or "来源覆盖信息未记录")
    parts.append(
        '<div class="briefing-reading-coverage" style="font-size:12px !important;">转载关系未核验'
        '<details style="margin-top:4px;">'
        '<summary style="cursor:pointer;font-size:12px;">来源覆盖说明</summary>'
        f'<div style="margin-top:4px;">{escape(coverage)}</div></details></div>'
    )
    parts.append("</div>")
    return "".join(parts)


def render_briefing_reading_html(result: Any, period_hours: int) -> str:
    """Preview three existing themes with their first stored news item."""
    if not isinstance(result, dict):
        raise ValueError("Briefing result must be a mapping")
    themes = result.get("themes", [])
    if not isinstance(themes, list) or any(not isinstance(t, dict) for t in themes):
        raise ValueError("Briefing themes must be a list of mappings")
    full_html = render_themes_html(result, period_hours)
    shown = min(3, len(themes))
    counter = (
        f"展示前 {shown} 个，共 {len(themes)} 个主题"
        if len(themes) > shown else f"共 {len(themes)} 个主题"
    )
    parts = [
        _EVIDENCE_STYLE,
        '<section class="briefing-reading" '
        'style="font-family:system-ui,-apple-system,sans-serif;line-height:1.55;">',
        '<div style="font-size:12px;color:var(--color-text-subdue,inherit);margin-bottom:8px;">'
        f"{counter}</div>",
    ]
    if not themes:
        parts.append(
            '<p style="font-size:12px;">当前结果暂无主题；展开查看完整简报与数据时间。</p>'
        )
    for theme in themes[:3]:
        parts.append(_render_theme(theme))
    parts.append(
        '<details class="briefing-reading-full" style="margin-top:10px;">'
        '<summary style="cursor:pointer;font-size:12px;font-weight:650;">'
        f"查看全部 {len(themes)} 个主题</summary>\n{full_html}\n</details></section>"
    )
    return "\n".join(parts)


def _render_assembly_audit(result: dict) -> str:
    assembly_audit = result["briefing_assembly"]
    candidate_count = int(
        assembly_audit.get("deduplicated_count")
        or assembly_audit.get("input_count")
        or 0
    )
    selected_count = int(assembly_audit.get("selected_count") or 0)
    excluded = (
        assembly_audit.get("excluded")
        if isinstance(assembly_audit.get("excluded"), dict)
        else {}
    )
    quota_suppressed = int(
        assembly_audit.get("quota_suppressed_count")
        or int(excluded.get("theme_limit") or 0)
        + int(excluded.get("theme_cap") or 0)
    )
    limit_suppressed = int(
        assembly_audit.get("limit_suppressed_count")
        or excluded.get("target_limit")
        or 0
    )
    if result.get("source") == "llm":
        grounding_policy = assembly_audit.get("grounding_policy") or {}
        if not grounding_policy.get("enabled"):
            commentary_status = "事实锚定已关闭"
        else:
            field_states = [
                field_state
                for theme in (result.get("themes") or [])
                for field_state in (
                    ((theme.get("grounding") or {}).get("fields") or {}).values()
                    if isinstance(theme, dict) else []
                )
                if isinstance(field_state, dict)
            ]
            llm_field_states = [
                state for state in field_states
                if state.get("reason") != "action_not_llm_owned"
            ]
            grounded_count = sum(
                state.get("status") == "grounded" for state in llm_field_states
            )
            commentary_status = (
                f"事实锚定 {grounded_count}/{len(llm_field_states)}"
                if llm_field_states else "事实锚定待验证"
            )
            if any(
                state.get("reason") == "action_not_llm_owned"
                and state.get("status") == "local_derived"
                for state in field_states
            ):
                commentary_status += " · 操作本地规则"
    else:
        commentary_status = "评论由本地规则生成"
    selection_status = f"候选 {candidate_count} · 入选 {selected_count}"
    if assembly_audit.get("display_copy_count"):
        selection_status += f" · 同稿折叠 {int(assembly_audit['display_copy_count'])}"
    if quota_suppressed:
        selection_status += f" · 配额剔除 {quota_suppressed}"
    if limit_suppressed:
        selection_status += f" · 展示上限 {limit_suppressed}"
    return (
        '<div style="font-size:11px;color:var(--color-text-subdue,inherit);margin:-6px 2px 10px;line-height:1.5;">'
        f'{escape_html(selection_status)} · '
        f'{escape_html(commentary_status)}</div>'
    )


def _render_representative_articles(articles: list) -> list[str]:
    html_parts = []
    html_parts.append('<div style="margin-top:7px;">')
    html_parts.append('<div style="font-size:11px;color:var(--color-text-subdue,inherit);font-weight:700;margin:5px 0 3px;">代表情报</div>')
    for a in articles[:3]:
        duplicate_count = int(a.get("duplicate_count") or 1)
        duplicate_note = f' <span style="color:var(--color-text-subdue,inherit);font-size:11px;">合并{duplicate_count}条</span>' if duplicate_count > 1 else ""
        article_url = escape_html(safe_http_url(a.get("link")))
        source_label = _briefing_source_label(a)
        article_time = str(a.get("time") or "").strip()
        source_time = " · ".join(value for value in (source_label, article_time) if value)
        time_note = (
            f'<span style="color:var(--color-text-subdue,inherit);font-size:10px;white-space:nowrap;">{escape_html(source_time)}</span>'
            if source_time else ""
        )
        html_parts.append(
            '<div style="display:flex;align-items:flex-start;gap:7px;font-size:12px;color:var(--color-text-base,inherit);margin:4px 0;padding:6px 7px;'
            'background:hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 4%),0.30);'
            'border:1px solid hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 18%),0.12);'
            'border-radius:9px;line-height:1.4;">'
            f'<span style="display:inline-block;color:#f59e0b;background:rgba(245,158,11,0.12);'
            f'border:1px solid rgba(245,158,11,0.24);font-weight:750;'
            f'padding:1px 6px;border-radius:999px;white-space:nowrap;">{escape_html(a.get("score", 0))}分</span>'
            f'<a href="{article_url}" target="_blank" rel="noopener noreferrer" '
            f'style="color:inherit;text-decoration:none;flex:1;min-width:0;display:-webkit-box;'
            f'-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;">{escape_html(a.get("title", ""))}{duplicate_note}</a>'
            f'{time_note}</div>'
        )
    html_parts.append('</div>')
    return html_parts


def theme_anchor(theme):
    name = canonical_theme_name(theme.get("theme") or theme.get("theme_display_name"))
    return "theme-" + hashlib.sha256(name.encode()).hexdigest()[:24]


def _render_full_theme(theme: dict, enhanced_briefing: bool) -> list[str]:
    html_parts = []
    direction_colors = {"看多": "#f87171", "看空": "#60a5fa", "中性": "#a1a1aa"}
    dir_val = theme.get("direction", "中性")
    color = direction_colors.get(dir_val, "#757575")
    display_theme = str(
        theme.get("theme_display_name")
        or theme_display_name(theme.get("theme", ""))
    )
    full_theme = str(theme.get("theme") or display_theme)
    html_parts.append(
        f'<div id="{theme_anchor(theme)}" style="border-left:3px solid {color};padding:10px 11px 10px 10px;margin-bottom:9px;'
        f'border-radius:14px;background:linear-gradient(180deg,hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 7%),0.62),hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 2%),0.38));'
        f'border-top:1px solid hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 22%),0.12);'
        f'border-right:1px solid hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 22%),0.10);'
        f'border-bottom:1px solid hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 22%),0.10);'
        f'box-shadow:0 12px 28px rgba(0,0,0,0.12);">'
    )
    html_parts.append(
        f'<div title="{escape_html(f"完整主题：{full_theme}")}" style="font-size:14px;font-weight:700;color:{color};margin-bottom:4px;">'
        f'{escape_html(dir_val)} {escape_html(display_theme)} <span style="font-size:12px;color:var(--color-text-subdue,inherit);">重要度 {escape_html(theme.get("importance", 0))}/10</span></div>'
    )
    if enhanced_briefing:
        commentary_added = False
        if theme.get("insight"):
            html_parts.append(f'<div style="font-size:12px;color:var(--color-text-base,inherit);line-height:1.5;">洞察：{escape_html(theme.get("insight", ""))}</div>')
            commentary_added = True
        if theme.get("source_confirmation"):
            html_parts.append(f'<div style="font-size:12px;color:var(--color-text-base,inherit);line-height:1.5;margin-top:3px;">入选发布方覆盖：{escape_html(theme.get("source_confirmation", ""))}</div>')
            commentary_added = True
        if theme.get("why_it_matters"):
            html_parts.append(f'<div style="font-size:12px;color:var(--color-text-base,inherit);line-height:1.5;margin-top:3px;">为什么现在重要：{escape_html(theme.get("why_it_matters", ""))}</div>')
            commentary_added = True
        if theme.get("market_impact"):
            html_parts.append(f'<div style="font-size:12px;color:var(--color-text-base,inherit);line-height:1.5;">{escape_html(theme.get("market_impact", ""))}</div>')
            commentary_added = True
        if theme.get("background"):
            html_parts.append(f'<div style="font-size:12px;color:var(--color-text-subdue,inherit);line-height:1.5;margin-top:3px;">评分理由：{escape_html(theme.get("background", ""))}</div>')
            commentary_added = True
        if theme.get("action"):
            html_parts.append(f'<div style="font-size:12px;color:{color};font-weight:600;margin-top:3px;">后续观察：{escape_html(theme.get("action", ""))}</div>')
            commentary_added = True
        if not commentary_added:
            html_parts.append('<div style="font-size:12px;color:var(--color-text-subdue,inherit);line-height:1.5;">评论证据不足，已隐藏</div>')
    else:
        html_parts.append(f'<div style="font-size:12px;color:var(--color-text-base,inherit);line-height:1.5;">洞察：{escape_html(theme.get("insight", ""))}</div>')
        if theme.get("market_impact"):
            html_parts.append(f'<div style="font-size:12px;color:var(--color-text-base,inherit);line-height:1.5;">{escape_html(theme.get("market_impact", ""))}</div>')
        if theme.get("background"):
            html_parts.append(f'<div style="font-size:12px;color:var(--color-text-subdue,inherit);line-height:1.5;margin-top:3px;">评分理由：{escape_html(theme.get("background", ""))}</div>')
        html_parts.append(f'<div style="font-size:12px;color:{color};font-weight:600;margin-top:3px;">后续观察：{escape_html(theme.get("action", ""))}</div>')
    articles = theme.get("articles", [])
    if articles:
        html_parts.extend(_render_representative_articles(articles))
    html_parts.append('</div>')
    return html_parts


def render_themes_html(
    result: dict[str, Any],
    period_hours: int,
) -> str:
    enhanced_briefing = bool(
        isinstance(result.get("briefing_assembly"), dict)
        and result["briefing_assembly"].get("enabled")
    )
    overall_assessment = str(result.get("overall_assessment") or "").replace("近48小时共 ", "近48小时 · ")
    html_parts = [
        '<div style="font-family:system-ui,-apple-system,sans-serif;padding:4px 2px 8px;max-width:960px;margin:0 auto;">',
        f'<div style="font-size:12px;color:var(--color-text-subdue,inherit);margin:0 2px 12px;line-height:1.55;">{escape_html(overall_assessment)}</div>',
    ]
    if enhanced_briefing:
        html_parts.append(_render_assembly_audit(result))
    if result.get("market_impact"):
        html_parts.append(
            f'<div style="font-size:12px;color:var(--color-text-subdue,inherit);margin-bottom:12px;line-height:1.6;">市场影响：{escape_html(result.get("market_impact", ""))}</div>'
        )
    if "quant_context" in result:
        html_parts.append(
            render_quant_market_context_html(result.get("quant_context"))
        )
    for theme in result.get("themes", []):
        html_parts.extend(_render_full_theme(theme, enhanced_briefing))
    if result.get("risk_alert"):
        html_parts.append(
            f'<div style="background:rgba(245,158,11,0.12);border:1px solid rgba(245,158,11,0.24);border-radius:8px;padding:8px;margin-top:10px;font-size:12px;color:#f59e0b;">风险提示：{escape_html(result["risk_alert"])}</div>'
        )
    data_as_of = str(result.get("data_as_of") or "")
    display_data_time = data_as_of[:16].replace("T", " ") if data_as_of else "暂无数据时间"
    generated_at = str(result.get("generated_at") or "")
    display_time = generated_at[:16].replace("T", " ") if generated_at else beijing_now().strftime("%Y-%m-%d %H:%M")
    html_parts.append(
        f'<div style="font-size:11px;color:var(--color-text-subdue,inherit);margin-top:12px;text-align:right;">'
        f'数据截至：{escape_html(display_data_time)} · 生成：{escape_html(display_time)}</div></div>'
    )
    return "\n".join(html_parts)
