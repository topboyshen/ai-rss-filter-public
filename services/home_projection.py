"""Whitelisted public home v1 projections from existing pre-render data.

Each builder reuses the exact display inputs already loaded for the published
HTML card.  It performs no database query, model call, external request or
HTML parsing, and it never copies an internal model.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime
import re
from typing import Any
from zoneinfo import ZoneInfo

HOME_SCHEMA_VERSION = 1
HOME_MODULE_NAMES = ("news", "briefing", "event_changes")
CARD_HOME_MODULES = {
    "realtime": "news",
    "briefing": "briefing",
    "event_radar": "event_changes",
}
INGESTION_STATES = frozenset({"complete", "incomplete", "noop", "unknown"})
_TZ = ZoneInfo("Asia/Shanghai")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_TIMESTAMP_RE = re.compile(
    r"^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})"
    r"(?:\.[0-9]{1,9})?(Z|[+-][0-9]{2}:[0-9]{2})$"
)
_DATE_RE = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})$")


class HomeProjectionError(ValueError):
    """The pre-render input cannot be projected into the public contract."""


def canonical_home_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def home_payload_sha256(payload: Any) -> str:
    return hashlib.sha256(canonical_home_json(payload)).hexdigest()


def _valid_timestamp(value: object) -> bool:
    if not isinstance(value, str):
        return False
    match = _TIMESTAMP_RE.fullmatch(value)
    if match is None:
        return False
    year, month, day, hour, minute, second, zone = match.groups()
    try:
        datetime(int(year), int(month), int(day), int(hour), int(minute), int(second))
    except ValueError:
        return False
    if zone != "Z":
        offset_hour, offset_minute = int(zone[1:3]), int(zone[4:6])
        if offset_hour > 14 or offset_minute > 59:
            return False
    return True


def _valid_date(value: object) -> bool:
    if not isinstance(value, str):
        return False
    match = _DATE_RE.fullmatch(value)
    if match is None:
        return False
    try:
        datetime(int(match[1]), int(match[2]), int(match[3]))
    except ValueError:
        return False
    return True


def _non_empty(value: object) -> bool:
    return isinstance(value, str) and any(not char.isspace() for char in value)


_JIN10_HISTORICAL_LINK = "https://www.jin10.com/"


def _public_url(value: object) -> str:
    from services.public_content import public_article_url

    return public_article_url(value, normalize_scheme=True, reject_whitespace=True)


def _news_public_link(value: object) -> str:
    """Explicit legacy-link policy for the news projection.

    Empty links never produce a fallback article URL (the old HTML card keeps
    its historical Jin10 homepage fallback, but JSON must not fabricate an
    original for a non-Jin10 item).  Only the explicit historical ``jin10://``
    scheme maps to the public Jin10 homepage.
    """
    raw = str(value or "").strip()
    if not raw:
        return ""
    if raw.startswith("jin10://"):
        return _JIN10_HISTORICAL_LINK
    return _public_url(raw)


def _valid_json_url(value: object) -> bool:
    from services.public_content import is_public_json_url

    return is_public_json_url(value)


def _valid_source_name(value: object) -> bool:
    from services.public_content import is_public_source_name

    return is_public_source_name(value)


def _iso_from_epoch(value: object, field: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HomeProjectionError(f"{field}: missing trusted timestamp")
    if not math.isfinite(float(value)) or float(value) <= 0:
        raise HomeProjectionError(f"{field}: missing trusted timestamp")
    try:
        moment = datetime.fromtimestamp(float(value), _TZ)
    except (OverflowError, OSError, ValueError) as exc:
        raise HomeProjectionError(f"{field}: invalid timestamp") from exc
    return moment.isoformat(timespec="seconds")


def _score(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HomeProjectionError(f"{field}: expected number")
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 10.0:
        raise HomeProjectionError(f"{field}: expected number from 0 to 10")
    return number


def _public_source_label(value: object) -> str:
    from services.public_content import public_source_name

    return public_source_name(value)


def _uuid_or_none(value: object) -> str | None:
    if isinstance(value, str) and _UUID_RE.fullmatch(value.strip()):
        return value.strip()
    return None


def _count(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise HomeProjectionError(f"{field}: expected non-negative integer")
    return value


def _project_news_item(entry: dict) -> dict[str, Any]:
    from sse_engine import (
        _card_direction,
        _card_display_title,
        _card_level,
        _card_selection_reason,
        _card_time_timestamp,
        _neutral_evidence_note,
    )
    from services.news_reading import score_contract_label

    review = entry.get("_publisher_review") is True
    title = _card_display_title(entry, str(entry.get("title") or ""))
    if not _non_empty(title):
        raise HomeProjectionError("news.title: expected non-empty string")
    url = _news_public_link(entry.get("link"))
    if not url:
        raise HomeProjectionError("news.url: expected public http(s) URL")
    source = _public_source_label(entry.get("source"))
    if not _non_empty(source):
        raise HomeProjectionError("news.source: expected public non-empty string")
    first_seen = _iso_from_epoch(_card_time_timestamp(entry), "news.first_seen_at")
    score = _score(entry.get("importance_score", entry.get("score", 0)), "news.importance_score")
    direction = _card_direction(entry)
    if not _non_empty(direction):
        raise HomeProjectionError("news.direction: expected non-empty string")
    section = str(entry.get("_realtime_section") or "").strip()
    if not _non_empty(section):
        raise HomeProjectionError("news.section: expected non-empty string")
    level = _card_level(score)
    selection_reason = _card_selection_reason(score, entry.get("_selection_threshold"))
    uncertainty = "；".join(
        value for value in (_neutral_evidence_note(entry), score_contract_label(entry)) if value
    )
    if review:
        title = "【原文待核】" + title
        score, direction = 4.0, "未判断"
        level, selection_reason = "观察", "出版方原文"
        uncertainty = "模型依据未通过校验，请以原文为准"
    event_id = None if review else _uuid_or_none(entry.get("event_id"))
    event_version = None
    if event_id is not None:
        raw_version = entry.get("event_version")
        if isinstance(raw_version, bool) or not isinstance(raw_version, int) or raw_version < 0:
            raise HomeProjectionError("news.event_version: expected canonical event version")
        event_version = raw_version
    return {
        "event_id": event_id,
        "event_version": event_version,
        "title": title,
        "url": url,
        "source": source,
        "first_seen_at": first_seen,
        "importance_score": score,
        "direction": direction,
        "section": section,
        "reason": f"{level} · {selection_reason}",
        "uncertainty": uncertainty or None,
    }


def _project_news_data(source: dict[str, Any]) -> dict[str, Any]:
    entries = source.get("entries")
    if not isinstance(entries, list):
        raise HomeProjectionError("news: prepared entries are missing")
    fresh_count = _count(source.get("fresh_count"), "news.fresh_count")
    fallback_count = _count(source.get("fallback_count"), "news.fallback_count")
    items = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise HomeProjectionError("news: prepared entry is invalid")
        items.append(_project_news_item(entry))
    if len(items) > 15:
        raise HomeProjectionError("news.items: at most 15 items")
    return {"fresh_count": fresh_count, "fallback_count": fallback_count, "items": items}


def _briefing_article_epoch(article: dict) -> int | None:
    for key in ("first_seen_at", "created_at"):
        try:
            stamp = int(article.get(key) or 0)
        except (TypeError, ValueError, OverflowError):
            stamp = 0
        if stamp > 0:
            return stamp
    return None


def _project_briefing_article(article: object) -> dict[str, Any]:
    from core.briefing_sources import _briefing_source_label

    if not isinstance(article, dict):
        raise HomeProjectionError("briefing.article: expected object")
    title = str(article.get("title") or "").strip()
    if not _non_empty(title):
        raise HomeProjectionError("briefing.article.title: expected non-empty string")
    raw_link = str(article.get("link") or article.get("url") or "").strip()
    url = _public_url(raw_link) if raw_link.lower().startswith(("http://", "https://")) else ""
    if not url:
        raise HomeProjectionError("briefing.article.url: expected public http(s) URL")
    publisher = _public_source_label(
        _briefing_source_label(article)
        or article.get("source_name")
        or article.get("source")
        or ""
    )
    if not _non_empty(publisher):
        raise HomeProjectionError("briefing.article.source: expected public non-empty string")
    epoch = _briefing_article_epoch(article)
    if epoch is None:
        raise HomeProjectionError("briefing.article.first_seen_at: missing trusted timestamp")
    return {
        "title": title,
        "url": url,
        "source": publisher,
        "first_seen_at": _iso_from_epoch(epoch, "briefing.article.first_seen_at"),
    }


def _project_market_background(context: object, market_quotes: object = None) -> list[dict[str, Any]] | None:
    from services import quant_market_context as qmc

    items: list[dict[str, Any]] = []
    if isinstance(context, dict) and context.get("available") is True:
        comparison = (
            context.get("comparison")
            if isinstance(context.get("comparison"), dict)
            else qmc._build_comparison({}, context)
        )
        market = context.get("market") if isinstance(context.get("market"), dict) else {}
        risk = context.get("risk") if isinstance(context.get("risk"), dict) else {}
        breadth = market.get("breadth") if isinstance(market.get("breadth"), dict) else {}
        limit_up = qmc._number_label(breadth.get("limit_up"), 0)
        limit_down = qmc._number_label(breadth.get("limit_down"), 0)
        market_line = qmc._market_slice_label(context)
        if limit_up or limit_down:
            market_line += f"：收盘涨停 {limit_up or '—'} / 跌停 {limit_down or '—'}"
        macro = qmc.quant_macro_evidence(risk)
        state_label = "只读 · 部分降级" if context.get("status") == "degraded" else "只读"
        relation_label = qmc._short_text(comparison.get("relation_label"), 48) or "双轴独立观察"
        ai_label = qmc._short_text(comparison.get("ai_label"), 32) or "中性"
        quant_bias = {"bullish": "偏多", "bearish": "偏空", "mixed": "多空混合", "neutral": "未确认"}.get(
            qmc._short_text(comparison.get("swing_bias"), 32), "未确认"
        )
        risk_age = qmc._age_label(risk.get("age_seconds"), unavailable="观测时间未知")
        cache_age = qmc._age_label(context.get("age_seconds"), unavailable="无新鲜快照")
        items.extend([
            {
                "label": "方向关系",
                "value": relation_label,
                "note": f"AI题材{ai_label} · Quant技术{quant_bias}（非当日涨跌判断）",
            },
            {
                "label": "风险约束",
                "value": qmc._risk_axis_summary(comparison),
                "note": f"风险等级：{qmc._risk_label(context)}",
            },
            {"label": "运行证据", "value": qmc._swing_label(context)},
            {"label": "历史有效性", "value": qmc._effectiveness_label(context)},
            {"label": "A股收盘切片", "value": market_line},
            {
                "label": "宏观指标",
                "value": " · ".join(macro) if macro else "暂不可用",
                "note": f"风控观测 {risk_age}",
            },
            {
                "label": "快照与质量",
                "value": f"同步 {cache_age} · 数据质量：{qmc._quality_label(context)}",
                "note": f"{state_label}；A股为收盘切片，海外风险为独立风控轴；仅作旁证，不参与 AI 筛选、评分或交易决策",
            },
        ])
    if isinstance(market_quotes, list):
        for raw in market_quotes[:8]:
            if not isinstance(raw, dict):
                continue
            label = raw.get("label")
            if not isinstance(label, str) or not label.strip():
                continue
            value = raw.get("value")
            change_pct = raw.get("change_pct")
            direction = raw.get("direction")
            note = raw.get("note")
            if value is not None and not isinstance(value, str):
                value = None
            if change_pct is not None and (
                isinstance(change_pct, bool) or not isinstance(change_pct, (int, float))
                or not math.isfinite(float(change_pct))
            ):
                change_pct = None
            if direction not in {"up", "down", "flat", None}:
                direction = None
            if note is not None and not isinstance(note, str):
                note = None
            items.append({
                "label": label.strip()[:80],
                "value": None if value is None else value.strip()[:80],
                "change_pct": change_pct,
                "direction": direction,
                "note": None if note is None else note.strip()[:240],
            })
    return items or None


def _project_briefing_data(source: dict[str, Any]) -> dict[str, Any]:
    from core.theme_rules import theme_display_name

    result = source.get("result")
    period_hours = source.get("period_hours")
    if not isinstance(result, dict):
        raise HomeProjectionError("briefing: prepared result is missing")
    if (
        isinstance(period_hours, bool)
        or not isinstance(period_hours, (int, float))
        or not math.isfinite(float(period_hours))
        or not 0 < float(period_hours) <= 720
    ):
        raise HomeProjectionError("briefing.period_hours: expected number in (0, 720]")
    raw_themes = result.get("themes")
    if not isinstance(raw_themes, list):
        raise HomeProjectionError("briefing.themes: expected array")
    themes = []
    for theme in raw_themes:
        if not isinstance(theme, dict):
            raise HomeProjectionError("briefing.theme: expected object")
        display_name = str(
            theme.get("theme_display_name") or theme_display_name(theme.get("theme", ""))
        ).strip()
        if not _non_empty(display_name):
            raise HomeProjectionError("briefing.theme_display_name: expected non-empty string")
        direction = str(theme.get("direction", "中性")).strip()
        if not _non_empty(direction):
            raise HomeProjectionError("briefing.direction: expected non-empty string")
        raw_articles = theme.get("articles")
        if not isinstance(raw_articles, list) or not raw_articles:
            raise HomeProjectionError("briefing.articles: expected non-empty array")
        themes.append({
            "theme_display_name": display_name,
            "importance": _score(theme.get("importance"), "briefing.importance"),
            "direction": direction,
            "source_confirmation": str(
                theme.get("source_confirmation") or "来源覆盖信息未记录"
            ),
            "articles": [_project_briefing_article(item) for item in raw_articles[:3]],
        })
    data: dict[str, Any] = {"period_hours": period_hours, "themes": themes}
    market_background = _project_market_background(
        result.get("quant_context"), source.get("market_quotes")
    )
    if market_background is not None:
        data["market_background"] = market_background
    return data


def _project_event_change_item(item: object) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise HomeProjectionError("event_changes.item: expected object")
    title = str(item.get("title") or "").strip()
    block = str(item.get("block") or "").strip()
    change = str(item.get("change") or "").strip()
    if not _non_empty(title) or not _non_empty(block) or not _non_empty(change):
        raise HomeProjectionError("event_changes.item: missing required text")
    raw_companies = item.get("companies")
    if not isinstance(raw_companies, list):
        raise HomeProjectionError("event_changes.companies: expected array")
    companies = [
        company.strip() for company in raw_companies
        if isinstance(company, str) and company.strip()
    ][:3]
    raw_sources = item.get("sources")
    if not isinstance(raw_sources, list) or not raw_sources:
        raise HomeProjectionError("event_changes.sources: expected non-empty array")
    sources = []
    for source in raw_sources[:1]:
        if not isinstance(source, dict):
            raise HomeProjectionError("event_changes.source: expected object")
        url = _public_url(source.get("url"))
        publisher = _public_source_label(source.get("publisher"))
        if not url or not _non_empty(publisher):
            raise HomeProjectionError("event_changes.source: invalid public link")
        sources.append({
            "url": url,
            "publisher": publisher,
            "observed_at": _iso_from_epoch(
                source.get("observed_at"), "event_changes.source.observed_at"
            ),
        })
    correction_kind = str(item.get("correction_kind") or "")
    from services.event_home_digest import public_change_label

    block_label = str(item.get("block_label") or "").strip() or public_change_label(
        block, correction_kind
    )
    return {
        "event_id": _uuid_or_none(item.get("event_id")),
        "title": title,
        "block": block,
        "block_label": block_label,
        "correction_kind": correction_kind,
        "change": change,
        "background_note": str(item.get("background_note") or ""),
        "priority": _score(item.get("priority"), "event_changes.priority"),
        "latest_at": _iso_from_epoch(item.get("latest_at"), "event_changes.latest_at"),
        "companies": companies,
        "sources": sources,
    }


def _project_event_changes_data(source: dict[str, Any]) -> dict[str, Any]:
    digest = source.get("digest")
    if not isinstance(digest, dict):
        raise HomeProjectionError("event_changes: prepared digest is missing")
    report_date = str(digest.get("date") or "")
    week = str(digest.get("week") or "")
    data_state = str(digest.get("data_state") or "").strip()
    if not _valid_date(report_date) or not _valid_date(week):
        raise HomeProjectionError("event_changes: invalid report date or week")
    if not _non_empty(data_state):
        raise HomeProjectionError("event_changes.data_state: expected non-empty string")
    raw_highlights = digest.get("highlights")
    raw_corrections = digest.get("corrections")
    if not isinstance(raw_highlights, list) or not isinstance(raw_corrections, list):
        raise HomeProjectionError("event_changes: highlights or corrections invalid")
    freshness = digest.get("freshness")
    stale = bool(isinstance(freshness, dict) and freshness.get("stale") is True)
    return {
        "report_date": report_date,
        "week": week,
        "cutoff": _iso_from_epoch(digest.get("cutoff"), "event_changes.cutoff"),
        "data_state": data_state,
        "data_state_label": str(digest.get("data_state_label") or ""),
        "stale": stale,
        "highlights": [_project_event_change_item(item) for item in raw_highlights[:3]],
        "corrections": [_project_event_change_item(item) for item in raw_corrections[:2]],
    }


def _ingestion_state(value: object, *, required: bool) -> str | None:
    if value is None or value == "":
        if required:
            raise HomeProjectionError("ingestion_state: missing collection state")
        return None
    if value not in INGESTION_STATES:
        raise HomeProjectionError("ingestion_state: unexpected value")
    return str(value)


def project_home_module(
    card: str,
    source: dict[str, Any] | None,
    *,
    generated_at: str,
    ingestion_state: object = None,
) -> dict[str, Any]:
    """Build one validated home module payload from pre-render worker data."""
    module = CARD_HOME_MODULES.get(card)
    if module is None:
        raise HomeProjectionError(f"no home module for card: {card}")
    if not isinstance(source, dict):
        raise HomeProjectionError(f"{module}: pre-render source is missing")
    if not _valid_timestamp(generated_at):
        raise HomeProjectionError("generated_at: invalid timestamp")
    if module == "news":
        data = _project_news_data(source)
        state = _ingestion_state(ingestion_state, required=True)
    elif module == "briefing":
        data = _project_briefing_data(source)
        state = None
    else:
        data = _project_event_changes_data(source)
        state = _ingestion_state(ingestion_state, required=True)
    payload = {
        "state": "ready",
        "generated_at": generated_at,
        "ingestion_state": state,
        "data": data,
    }
    errors = validate_home_module_payload(module, payload)
    if errors:
        raise HomeProjectionError(errors[0])
    return payload


def _exact_keys(value: dict, required: tuple[str, ...], optional: tuple[str, ...] = ()) -> bool:
    keys = set(value)
    required_set = set(required)
    return required_set.issubset(keys) and keys.issubset(required_set | set(optional))


def _is_number(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _is_score(value: object) -> bool:
    return _is_number(value) and 0.0 <= float(value) <= 10.0


def _is_nullable_uuid(value: object) -> bool:
    return value is None or (isinstance(value, str) and bool(_UUID_RE.fullmatch(value)))


def _validate_article_ref(value: object, path: str, errors: list[str]) -> None:
    if not isinstance(value, dict) or not _exact_keys(
        value, ("title", "url", "source", "first_seen_at")
    ):
        errors.append(f"{path}: invalid article reference")
        return
    if not _non_empty(value.get("title")) or not _valid_source_name(value.get("source")):
        errors.append(f"{path}: missing title or public source")
    if not _valid_json_url(value.get("url")):
        errors.append(f"{path}: invalid public url")
    if not _valid_timestamp(value.get("first_seen_at")):
        errors.append(f"{path}: invalid first_seen_at")


def _validate_news_item(value: object, path: str, errors: list[str]) -> None:
    required = (
        "event_id", "title", "url", "source", "first_seen_at",
        "importance_score", "direction", "section",
    )
    if not isinstance(value, dict) or not _exact_keys(
        value, required, ("event_version", "reason", "uncertainty")
    ):
        errors.append(f"{path}: invalid news item fields")
        return
    if not _is_nullable_uuid(value.get("event_id")):
        errors.append(f"{path}: invalid event_id")
    if "event_version" in value:
        version = value["event_version"]
        if version is not None and (
            isinstance(version, bool) or not isinstance(version, int) or version < 0
        ):
            errors.append(f"{path}: invalid event_version")
    if not all(
        _non_empty(value.get(field))
        for field in ("title", "direction", "section")
    ) or not _valid_source_name(value.get("source")):
        errors.append(f"{path}: missing required text or public source")
    if not _valid_json_url(value.get("url")):
        errors.append(f"{path}: invalid public url")
    if not _valid_timestamp(value.get("first_seen_at")):
        errors.append(f"{path}: invalid first_seen_at")
    if not _is_score(value.get("importance_score")):
        errors.append(f"{path}: invalid importance_score")
    for field in ("reason", "uncertainty"):
        if field in value and value[field] is not None and not isinstance(value[field], str):
            errors.append(f"{path}: invalid {field}")


def _validate_news_data(value: object, path: str, errors: list[str]) -> None:
    if not isinstance(value, dict) or not _exact_keys(
        value, ("fresh_count", "fallback_count", "items")
    ):
        errors.append(f"{path}: invalid news data")
        return
    for field in ("fresh_count", "fallback_count"):
        count = value.get(field)
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            errors.append(f"{path}.{field}: invalid count")
    items = value.get("items")
    if not isinstance(items, list) or len(items) > 15:
        errors.append(f"{path}.items: invalid array")
        return
    for index, item in enumerate(items):
        _validate_news_item(item, f"{path}.items[{index}]", errors)


def _validate_market_item(value: object, path: str, errors: list[str]) -> None:
    if not isinstance(value, dict) or not _exact_keys(
        value, ("label",), ("value", "change_pct", "direction", "note")
    ):
        errors.append(f"{path}: invalid market background item")
        return
    if not _non_empty(value.get("label")):
        errors.append(f"{path}.label: invalid")
    if "value" in value and value["value"] is not None and not isinstance(value["value"], str):
        errors.append(f"{path}.value: invalid")
    if "change_pct" in value and value["change_pct"] is not None and not _is_number(
        value["change_pct"]
    ):
        errors.append(f"{path}.change_pct: invalid")
    if "direction" in value and value["direction"] not in {"up", "down", "flat", None}:
        errors.append(f"{path}.direction: invalid")
    if "note" in value and value["note"] is not None and not isinstance(value["note"], str):
        errors.append(f"{path}.note: invalid")


def _validate_briefing_theme(value: object, path: str, errors: list[str]) -> None:
    required = ("theme_display_name", "importance", "direction", "source_confirmation", "articles")
    if not isinstance(value, dict) or not _exact_keys(value, required):
        errors.append(f"{path}: invalid briefing theme fields")
        return
    if not _non_empty(value.get("theme_display_name")) or not _non_empty(value.get("direction")):
        errors.append(f"{path}: missing required text")
    if not isinstance(value.get("source_confirmation"), str):
        errors.append(f"{path}: invalid source_confirmation")
    if not _is_score(value.get("importance")):
        errors.append(f"{path}: invalid importance")
    articles = value.get("articles")
    if not isinstance(articles, list) or not articles:
        errors.append(f"{path}.articles: expected non-empty array")
        return
    for index, article in enumerate(articles):
        _validate_article_ref(article, f"{path}.articles[{index}]", errors)


def _validate_briefing_data(value: object, path: str, errors: list[str]) -> None:
    if not isinstance(value, dict) or not _exact_keys(
        value, ("period_hours", "themes"), ("market_background",)
    ):
        errors.append(f"{path}: invalid briefing data")
        return
    hours = value.get("period_hours")
    if not _is_number(hours) or not 0 < float(hours) <= 720:
        errors.append(f"{path}.period_hours: invalid")
    themes = value.get("themes")
    if not isinstance(themes, list):
        errors.append(f"{path}.themes: invalid array")
    else:
        for index, theme in enumerate(themes):
            _validate_briefing_theme(theme, f"{path}.themes[{index}]", errors)
    if "market_background" in value:
        background = value["market_background"]
        if not isinstance(background, list):
            errors.append(f"{path}.market_background: invalid array")
        else:
            for index, item in enumerate(background):
                _validate_market_item(item, f"{path}.market_background[{index}]", errors)


def _validate_event_change_item(value: object, path: str, errors: list[str]) -> None:
    required = (
        "event_id", "title", "block", "correction_kind", "change",
        "priority", "latest_at", "companies", "sources",
    )
    if not isinstance(value, dict) or not _exact_keys(
        value, required, ("block_label", "background_note")
    ):
        errors.append(f"{path}: invalid event change fields")
        return
    if not _is_nullable_uuid(value.get("event_id")):
        errors.append(f"{path}: invalid event_id")
    if not all(_non_empty(value.get(field)) for field in ("title", "block", "change")):
        errors.append(f"{path}: missing required text")
    if "block_label" in value and not _non_empty(value.get("block_label")):
        errors.append(f"{path}: invalid block_label")
    if "background_note" in value and not isinstance(value.get("background_note"), str):
        errors.append(f"{path}: invalid background_note")
    if not isinstance(value.get("correction_kind"), str):
        errors.append(f"{path}: invalid correction_kind")
    if not _is_score(value.get("priority")):
        errors.append(f"{path}: invalid priority")
    if not _valid_timestamp(value.get("latest_at")):
        errors.append(f"{path}: invalid latest_at")
    companies = value.get("companies")
    if not isinstance(companies, list) or not all(_non_empty(item) for item in companies):
        errors.append(f"{path}.companies: invalid")
    sources = value.get("sources")
    if not isinstance(sources, list) or not sources:
        errors.append(f"{path}.sources: expected non-empty array")
        return
    for index, source in enumerate(sources):
        source_path = f"{path}.sources[{index}]"
        if not isinstance(source, dict) or not _exact_keys(
            source, ("url", "publisher"), ("observed_at",)
        ):
            errors.append(f"{source_path}: invalid source")
            continue
        if not _valid_json_url(source.get("url")) or not _valid_source_name(
            source.get("publisher")
        ):
            errors.append(f"{source_path}: invalid public link")
        if "observed_at" in source and not _valid_timestamp(source.get("observed_at")):
            errors.append(f"{source_path}: invalid observed_at")


def _validate_event_changes_data(value: object, path: str, errors: list[str]) -> None:
    required = (
        "report_date", "week", "cutoff", "data_state", "highlights", "corrections",
    )
    if not isinstance(value, dict) or not _exact_keys(
        value, required, ("data_state_label", "stale")
    ):
        errors.append(f"{path}: invalid event changes data")
        return
    if not _valid_date(value.get("report_date")) or not _valid_date(value.get("week")):
        errors.append(f"{path}: invalid report_date or week")
    if not _valid_timestamp(value.get("cutoff")) or not _non_empty(value.get("data_state")):
        errors.append(f"{path}: invalid cutoff or data_state")
    if "data_state_label" in value and not isinstance(value.get("data_state_label"), str):
        errors.append(f"{path}: invalid data_state_label")
    if "stale" in value and not isinstance(value.get("stale"), bool):
        errors.append(f"{path}: invalid stale")
    for field, limit in (("highlights", 3), ("corrections", 2)):
        items = value.get(field)
        if not isinstance(items, list) or len(items) > limit:
            errors.append(f"{path}.{field}: invalid array")
            continue
        for index, item in enumerate(items):
            _validate_event_change_item(item, f"{path}.{field}[{index}]", errors)


_DATA_VALIDATORS = {
    "news": _validate_news_data,
    "briefing": _validate_briefing_data,
    "event_changes": _validate_event_changes_data,
}


def validate_home_module_payload(module: str, payload: object) -> list[str]:
    """Validate one stored module object against the public home v1 contract."""
    errors: list[str] = []
    if module not in _DATA_VALIDATORS:
        return ["module: unknown home module"]
    if not isinstance(payload, dict) or not _exact_keys(
        payload, ("state", "generated_at", "ingestion_state", "data")
    ):
        return ["module: invalid module fields"]
    if payload.get("state") != "ready":
        errors.append("module.state: stored artifacts must be ready")
    if not _valid_timestamp(payload.get("generated_at")):
        errors.append("module.generated_at: invalid timestamp")
    ingestion = payload.get("ingestion_state")
    if ingestion is not None and ingestion not in INGESTION_STATES:
        errors.append("module.ingestion_state: invalid value")
    if module == "briefing" and ingestion is not None:
        errors.append("module.ingestion_state: briefing must be null")
    _DATA_VALIDATORS[module](payload.get("data"), "data", errors)
    return errors
