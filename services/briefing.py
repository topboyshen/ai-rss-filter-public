"""Briefing article selection, local rendering and durable LLM refresh commands."""

import hashlib
import json
import logging
import time

from core.config import config
from core.scorer import Scorer
from utils.beijing_time import beijing_now, beijing_fromtimestamp
from utils.helpers import format_article_display_title, normalize_direction
from services.briefing_reading import render_briefing_reading_html
from services.quant_market_context import attach_quant_market_context
from core.digest_engine import (
    aggregate_themes,
    briefing_evidence_fingerprint,
    briefing_representative_articles,
    briefing_source_confirmation,
    briefing_source_metrics,
    briefing_theme_sort_key,
    canonical_theme_name,
    dedupe_articles,
    enrich_article_analysis,
)
from core.briefing_assembly import (
    assemble_briefing_candidates,
    briefing_candidate_multiplier,
    briefing_policy_fingerprint,
    normalize_briefing_grounding_policy,
    normalize_briefing_policy,
)
from core.asset_mapping import (
    classify_policy_region,
    is_a_share_market_stress,
    is_consumption_policy,
)
from core.theme_rules import (
    article_primary_theme_text,
    is_broad_macro_theme_tag,
    is_subscription_only_theme,
    theme_display_name,
)

logger = logging.getLogger(__name__)
_BRIEFING_LLM_CACHE_TTL_SEC = 600
_BRIEFING_CACHE_VERSION = 4


def _cfg():
    return config.cfg


def default_hours(cfg=None):
    """Return the one bounded default window shared by every Briefing view."""
    cfg = _cfg() if cfg is None else cfg
    section = cfg.get("briefing") if isinstance(cfg, dict) else None
    section = section if isinstance(section, dict) else {}
    raw = section.get("default_hours", 24)
    try:
        hours = int(raw)
    except (TypeError, ValueError):
        hours = 24
    return max(1, min(168, hours))


def _briefing_theme_rules(cfg=None):
    cfg = _cfg() if cfg is None else cfg
    rules = cfg.get("briefing_themes", []) or []
    normalized = []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        # Compatibility-only union themes remain valid RSS subscriptions, but
        # must never become a display/quota bucket in 今日情报 Briefing.
        if bool(rule.get("subscription_only")):
            continue
        name = str(rule.get("name") or "").strip()
        keywords = [str(k).strip() for k in (rule.get("keywords") or []) if str(k).strip()]
        if name and keywords:
            normalized.append((name, keywords))
    return normalized


def _briefing_article_text(article):
    return " ".join(
        str(article.get(key) or "")
        for key in ("title", "raw_title", "tag", "logic", "summary")
    )


def _briefing_source_text(article):
    """Publisher-owned text used for geographic and factual boundaries."""
    return " ".join(
        str(article.get(key) or "") for key in ("title", "raw_title")
    )


_BRIEFING_DOMESTIC_MACRO_SOURCE_ANCHORS = (
    "中国央行", "中国人民银行", "人民银行", "央行", "逆回购", "MLF", "LPR",
    "降准", "降息", "社融", "M1", "M2", "净投放", "货币政策", "人民币",
    "国务院", "国常会", "政治局", "财政部", "证监会", "外汇管理局",
    "国家发展改革委", "发改委", "国家金融监督管理总局", "金融监管总局",
    "中央金融工作会议", "中央汇金", "资本市场", "稳增长", "宏观调控",
    "公开市场操作", "基础货币", "存款准备金", "利率互换", "财政政策",
    "跨境人民币", "互联互通", "国债期货",
)


def _has_broad_macro_tag(article):
    return is_broad_macro_theme_tag(article.get("tag"))


def _has_supported_briefing_source_evidence(article, cfg=None):
    """Validate broad model tags against publisher-owned title fields."""
    source_view = {
        key: article.get(key)
        for key in ("title", "raw_title", "tag")
    }
    if classify_policy_region(source_view) in {"foreign", "mixed"}:
        return False
    if is_a_share_market_stress(source_view) or is_consumption_policy(source_view):
        return True
    source_text = " ".join(
        str(article.get(key) or "") for key in ("title", "raw_title")
    )
    if any(anchor in source_text for anchor in _BRIEFING_DOMESTIC_MACRO_SOURCE_ANCHORS):
        return True
    return any(
        keyword in source_text
        for _theme, keywords in _briefing_theme_rules(cfg)
        for keyword in keywords
    )


def _is_unsupported_broad_macro_tag(article, cfg=None):
    return (
        _has_broad_macro_tag(article)
        and not _has_supported_briefing_source_evidence(article, cfg=cfg)
    )


def _briefing_direction_for_article(article, raw_direction=None):
    raw = article.get("direction") if raw_direction is None else raw_direction
    direction = normalize_direction(raw or "", text=_briefing_article_text(article))
    # “指数跌超/集体收跌/普跌”是客观价格方向。仅在模型给出中性或旧数据
    # 缺失方向时做受限纠偏；显式看多/看空仍由结构化结果优先。
    if direction == "中性" and is_a_share_market_stress(article):
        return "看空"
    return direction


def _briefing_theme_for_article(article, cfg=None):
    # Market-wide moves and one national policy event often mention several
    # sectors.  Resolve these structural themes before broad configurable
    # keywords such as “涨停” or “AI”, otherwise one event is split or mislabeled.
    source_view = {
        key: article.get(key)
        for key in ("title", "raw_title")
    }
    if is_a_share_market_stress(source_view):
        return "A股极端行情"
    if is_consumption_policy(source_view):
        return "扩内需政策"
    # Geographic identity is authoritative before broad terms such as 央行、
    # 降息、财政政策 are compared with configured domestic theme keywords.
    policy_region = classify_policy_region(source_view)
    if policy_region == "foreign":
        return "海外宏观政策"
    if policy_region == "mixed":
        return "海外宏观与市场联动"
    text = article_primary_theme_text(article, cfg)
    for theme, keywords in _briefing_theme_rules(cfg):
        if any(keyword in text for keyword in keywords):
            return canonical_theme_name(theme)
    tag = str(article.get("tag") or "").strip()
    if tag and tag not in {"FastPass", "未知"} and not tag.isdigit():
        if is_subscription_only_theme(cfg, tag):
            return "其他高分情报"
        compact_tag = tag.replace(" ", "")
        if any(alias in compact_tag for alias in ("AI算力", "算力基建", "数字中国")):
            return canonical_theme_name("AI 算力链")
        if "国家级" in compact_tag and "政策" in compact_tag:
            return canonical_theme_name("国家产业政策")
        if _has_broad_macro_tag(article):
            return "国内宏观政策"
        return canonical_theme_name(tag)
    return "其他高分情报"


_BRIEFING_STRONG_OMNIBUS_PATTERNS = [
    "财经早知道", "早餐FM-Radio", "早餐FM Radio",
]

_BRIEFING_SOFT_OMNIBUS_PATTERNS = [
    "早知道", "早上好，今天是", "24小时热点", "过去24小时", "新闻汇总",
    "一网打尽", "今日要闻", "隔夜要闻", "早间新闻精选", "新闻精选",
    "盘前必读", "晨报", "早报", "早餐",
]

_BRIEFING_OMNIBUS_STRUCTURE_PATTERNS = [
    "十大消息", "十件大事", "要闻一览", "消息一览", "新闻汇总", "多条消息",
]

_BRIEFING_OMNIBUS_TOPIC_MARKERS = [
    "中俄", "中美", "商务部", "财政", "税收", "个税", "印花税", "央行", "美联储",
    "英伟达", "AI", "人工智能", "算力", "黄金", "原油", "房地产", "股市", "债券",
]


def _is_omnibus_briefing_article(article):
    title = f"{article.get('title', '')} {article.get('raw_title', '')}"
    if any(pattern in title for pattern in _BRIEFING_STRONG_OMNIBUS_PATTERNS):
        return True
    text = f"{title} {article.get('summary', '')}"
    if not any(pattern in text for pattern in _BRIEFING_SOFT_OMNIBUS_PATTERNS):
        return False
    if any(pattern in text for pattern in _BRIEFING_OMNIBUS_STRUCTURE_PATTERNS):
        return True
    marker_count = sum(1 for marker in _BRIEFING_OMNIBUS_TOPIC_MARKERS if marker in text)
    # One monetary event can naturally contain two broad markers.  “央行购金”
    # is not an omnibus merely because both 央行 and 黄金 occur in its title.
    if (
        marker_count == 2
        and "央行" in text
        and "黄金" in text
        and any(pattern in text for pattern in ("购金", "增持黄金", "黄金储备"))
    ):
        return False
    return marker_count >= 2


def _article_has_theme_contamination(article):
    title = str(article.get("title") or "")
    logic = str(article.get("logic") or "")
    summary = str(article.get("summary") or "")
    ai_hit = any(k in f"{title} {logic} {summary}" for k in ["英伟达", "NVIDIA", "AI", "人工智能", "算力", "GPU", "光模块"])
    macro_hit = any(k in f"{title} {logic} {summary}" for k in ["中俄", "中美", "商务部", "财政", "税收", "个税", "印花税", "央行", "美联储"])
    return ai_hit and macro_hit and _is_omnibus_briefing_article(article)


_BRIEFING_A_SHARE_ANCHORS = [
    "A股", "中国央行", "中国人民银行", "人民银行", "央行今日", "央行开展",
    "北向资金", "社融", "M2", "M1", "人民币", "沪深", "上证", "深证", "创业板",
    "科创板", "港股", "中概", "国常会", "政治局", "证监会", "财政部", "商务部",
]

_BRIEFING_FOREIGN_MACRO_NOISE_PATTERNS = [
    "美联储隔夜逆回购", "隔夜逆回购协议", "固定利率逆回购", "RRP", "交易对手",
    "美联储", "美国5月CPI", "美国CPI", "美核心通胀", "核心通胀", "CPI创",
    "加息概率大于降息", "短期内加息概率", "不降息、不加息", "不加息也不降息",
    "既不加息也不降息", "降息概率", "加息概率", "降息梦", "能源冲击延续",
    "加拿大央行", "欧洲央行", "高盛：", "Apollo联席总裁", "宏观脱水",
]


def _has_a_share_anchor(text):
    return any(anchor in text for anchor in _BRIEFING_A_SHARE_ANCHORS)


def _is_foreign_macro_briefing_noise(article):
    text = _briefing_source_text(article)
    region = classify_policy_region(article)
    if region == "mixed" or _has_a_share_anchor(text):
        return False
    if region == "foreign":
        return True
    return any(
        pattern in text for pattern in _BRIEFING_FOREIGN_MACRO_NOISE_PATTERNS
    )


_BRIEFING_AI_CHAIN_ANCHORS = [
    "算力", "光模块", "光电芯片", "芯片", "半导体", "国产替代", "服务器",
    "资本开支", "数据中心", "液冷", "PCB", "CPO", "英伟达", "NVIDIA", "甲骨文",
]

_BRIEFING_PURE_FOREIGN_TECH_PATTERNS = [
    "OpenAI据悉", "俄亥俄州", "租赁", "海外数据中心",
]


def _is_pure_foreign_tech_noise(article):
    text = " ".join(str(article.get(k) or "") for k in ("title", "raw_title", "tag", "logic", "summary"))
    if _has_a_share_anchor(text):
        return False
    if not any(pattern in text for pattern in _BRIEFING_PURE_FOREIGN_TECH_PATTERNS):
        return False
    return not any(anchor in text for anchor in _BRIEFING_AI_CHAIN_ANCHORS)


def _is_briefing_noise(article, cfg=None):
    if not isinstance(article, dict):
        return False
    if _is_omnibus_briefing_article(article):
        return True
    if _is_unsupported_broad_macro_tag(article, cfg=cfg):
        return True
    if _article_has_theme_contamination(article):
        return True
    if _is_foreign_macro_briefing_noise(article):
        return True
    if _is_pure_foreign_tech_noise(article):
        return True
    text = f"{article.get('title', '')} {article.get('tag', '')} {article.get('logic', '')}"
    hard_noise_patterns = ["ETF", "LOF", "赎回业务", "申购", "中签", "可转债", "股权登记", "除权除息"]
    if any(pattern in text for pattern in hard_noise_patterns):
        return True
    noise_patterns = [
        "减持", "停牌", "复牌", "撤销退市风险警示", "风险警示", "简称变更",
        "ST", "*ST", "回购进展",
    ]
    protect_patterns = ["存储", "SSD", "长鑫", "兆易创新", "大普微", "华工科技", "黄金", "债券", "央行"]
    return any(pattern in text for pattern in noise_patterns) and not any(pattern in text for pattern in protect_patterns)


def _briefing_theme_insight(group, max_score):
    event_count = len(group)
    update_count = sum(max(1, int(article.get("duplicate_count") or 1)) for article in group)
    if event_count == 1:
        return f"单条 {max_score:.1f} 分信号，处于观察窗口"
    return f"{event_count} 个去重事件、{update_count} 条更新，最高 {max_score:.1f} 分"


def _briefing_why_now(group, hours):
    """Build a source-title-anchored reason without another model call."""
    top = group[0]
    title = format_article_display_title(
        str(top.get("title") or ""),
        str(top.get("raw_title") or "") or None,
    ).strip()
    if len(title) > 54:
        title = title[:53].rstrip() + "…"
    title = title or "该高分事件"
    return f"近{hours}小时出现“{title}”，已进入主题观察窗口"


def _briefing_overall_assessment(themes, hours):
    if not themes:
        return "暂无有效高分情报"
    summary = "；".join(
        f"{theme_display_name(theme.get('theme', '高分情报'))}"
        f"（{theme.get('direction', '中性')}）"
        for theme in themes[:3]
    )
    return f"近{hours}小时主线：{summary}"


def _briefing_market_impact(themes):
    directions = {theme.get("direction") for theme in themes}
    if "看多" in directions and "看空" in directions:
        return "政策利好与市场风险信号并存，优先观察指数修复、成交额和市场广度"
    if "看空" in directions:
        return "风险信号占优，优先观察市场广度、成交额和政策对冲是否改善"
    if "看多" in directions:
        return "利好信号占优，仍需用成交放大和价格趋势验证持续性"
    return "方向尚未形成共识，等待更多事件与资产价格反馈"


def _prepare_briefing_candidates(articles_info, *, limit, cfg=None):
    """Build the one shared, read-side corpus used by local and LLM Briefing."""
    cfg = _cfg() if cfg is None else cfg
    filtered_articles = []
    for article in articles_info:
        if _is_briefing_noise(article, cfg=cfg):
            continue
        normalized = dict(article)
        normalized["direction"] = _briefing_direction_for_article(normalized)
        filtered_articles.append(normalized)
    surface = "briefing" if normalize_briefing_policy(cfg)["enabled"] else None
    deduped = [
        enrich_article_analysis(article, trusted_only=True)
        for article in dedupe_articles(filtered_articles, display_surface=surface)
    ]
    selected, audit = assemble_briefing_candidates(
        deduped,
        cfg,
        limit=limit,
        theme_resolver=_briefing_theme_for_article,
    )
    primary_themes = list(audit.get("selected_primary_themes") or [])
    assembly_enabled = bool(audit.get("enabled"))
    prepared = []
    for index, article in enumerate(selected):
        cloned = dict(article)
        if assembly_enabled:
            cloned["briefing_article_id"] = f"a{index + 1}"
            cloned["briefing_theme"] = canonical_theme_name(
                primary_themes[index]
                if index < len(primary_themes) and primary_themes[index]
                else _briefing_theme_for_article(cloned, cfg=cfg)
            )
        else:
            for key in tuple(cloned):
                if key.startswith("briefing_"):
                    cloned.pop(key, None)
        prepared.append(cloned)
    audit = dict(audit)
    excluded = audit.get("excluded") if isinstance(audit.get("excluded"), dict) else {}
    quota_suppressed = int(excluded.get("theme_limit") or 0) + int(
        excluded.get("theme_cap") or 0
    )
    audit.update({
        "raw_input_count": len(articles_info or []),
        "noise_excluded_count": len(articles_info or []) - len(filtered_articles),
        "deduplicated_count": len(deduped),
        "quota_suppressed_count": quota_suppressed,
        "limit_suppressed_count": int(excluded.get("target_limit") or 0),
        "candidate_multiplier": briefing_candidate_multiplier(cfg),
        "grounding_policy": normalize_briefing_grounding_policy(cfg),
        "scope": "briefing_presentation_only",
    })
    return prepared, audit


def local_briefing_from_articles(articles_info, hours=24, limit=None, cfg=None):
    from collections import defaultdict
    cfg = _cfg() if cfg is None else cfg
    requested_limit = len(articles_info or []) if limit is None else max(0, int(limit))
    filtered_articles, assembly_audit = _prepare_briefing_candidates(
        articles_info,
        limit=requested_limit,
        cfg=cfg,
    )
    assembly_enabled = bool(assembly_audit.get("enabled"))
    groups = defaultdict(list)
    for article in filtered_articles:
        theme = (
            str(article.get("briefing_theme") or "其他高分情报")
            if assembly_enabled
            else _briefing_theme_for_article(article, cfg=cfg)
        )
        groups[theme].append(article)
    themes = []
    for tag, group in groups.items():
        group = sorted(
            group,
            key=lambda article: (
                float(article.get("score") or 0),
                int(article.get("created_at") or 0),
            ),
            reverse=True,
        )
        avg_score = sum(float(a.get("score") or 0) for a in group) / max(1, len(group))
        max_score = max(float(a.get("score") or 0) for a in group)
        top = group[0]
        analysis = enrich_article_analysis(top, trusted_only=True)
        source_metrics = briefing_source_metrics(group)
        source_count = source_metrics["source_count"]
        top_event_source_count = source_metrics["top_event_source_count"]
        impact_parts = []
        if analysis.get("assets"):
            impact_parts.append(f"影响资产：{analysis['assets']}")
        if analysis.get("sectors"):
            impact_parts.append(f"关注板块：{analysis['sectors']}")
        from core.digest_engine import infer_theme_direction
        theme_result = {
            "theme": tag,
            "theme_display_name": theme_display_name(tag),
            "direction": infer_theme_direction(group),
            "importance": round(max_score * 0.7 + avg_score * 0.3, 1),
            "insight": _briefing_theme_insight(group, max_score),
            "source_confirmation": briefing_source_confirmation(group),
            "action": analysis.get("watch", "关注后续验证"),
            # The score rationale belongs to the scoring card.  Repeating it
            # here made “为什么现在重要” and “评分理由” indistinguishable.
            "background": "",
            "why_it_matters": _briefing_why_now(group, hours),
            "market_impact": "；".join(impact_parts) or "等待资产价格确认",
            "articles": briefing_representative_articles(group, limit=3),
            "evidence_fingerprint": briefing_evidence_fingerprint(group),
            "signal_count": sum(max(1, int(a.get("duplicate_count") or 1)) for a in group),
            "source_count": source_count,
            "top_event_source_count": top_event_source_count,
            "latest_at": max(int(a.get("created_at") or 0) for a in group),
        }
        if assembly_enabled:
            theme_result["grounding"] = {
                "status": "local_derived",
                "fields": {
                    field: {"status": "local_derived", "reason": "deterministic_rule"}
                    for field in ("insight", "why_it_matters", "market_impact", "action")
                },
            }
            theme_result["direction_validation"] = {
                "status": "local_consensus",
                "evidence_direction": infer_theme_direction(group),
            }
        themes.append(theme_result)
    themes.sort(key=briefing_theme_sort_key, reverse=True)
    theme_limit = normalize_briefing_policy(cfg)["max_themes"] if assembly_enabled else 4
    themes = themes[:theme_limit]
    bearish = next(
        (
            theme for theme in themes
            if theme.get("direction") == "看空" and float(theme.get("importance") or 0) >= 8.0
        ),
        None,
    )
    result = {
        "themes": themes,
        "overall_assessment": _briefing_overall_assessment(themes, hours),
        "market_impact": _briefing_market_impact(themes) if filtered_articles else "",
        "background": "",
        "why_it_matters": (
            "仅汇总入选主题及其来源支持情况" if assembly_enabled else ""
        ),
        "risk_alert": (
            f"{bearish.get('theme')}出现高分看空信号，注意下跌扩散与流动性压力"
            if bearish else ""
        ),
        "action_hint": "优先查看近期高分主题及其价格反馈",
        "confidence": min(0.86, 0.5 + 0.03 * len(filtered_articles)) if filtered_articles else 0.0,
        "article_count": len(filtered_articles),
        "data_as_of": (
            beijing_fromtimestamp(max(int(a.get("created_at") or 0) for a in filtered_articles)).isoformat()
            if filtered_articles else ""
        ),
        "generated_at": beijing_now().isoformat(),
    }
    if assembly_enabled:
        result.update({
            "briefing_input_count": len(filtered_articles),
            "candidate_count": int(assembly_audit.get("deduplicated_count") or 0),
            "quota_suppressed_count": int(
                assembly_audit.get("quota_suppressed_count") or 0
            ),
            "briefing_assembly": assembly_audit,
            "briefing_policy_fingerprint": briefing_policy_fingerprint(cfg),
            "source": "local",
            "articles": filtered_articles,
        })
    return result


def get_briefing_articles(
    min_score=None,
    limit=12,
    hours=24,
    feed_url=None,
    *,
    overfetch=False,
):
    """Briefing 专用数据源：统一情报查询层高分视图。"""
    from services.intelligence_query import query_briefing_tuples

    cfg = _cfg()
    multiplier = (
        briefing_candidate_multiplier(cfg)
        if overfetch and normalize_briefing_policy(cfg)["enabled"]
        else 1
    )
    query_limit = min(500, max(1, int(limit)) * multiplier)
    # Keep the SQL scan budget approximately unchanged: the enlarged Python
    # candidate pool replaces, rather than multiplies, the historical x80 scan.
    sql_candidate_multiplier = max(1, 80 // multiplier)
    return query_briefing_tuples(
        cfg,
        min_score=min_score,
        limit=query_limit,
        hours=hours,
        feed_url=feed_url,
        noise_filter=lambda article: _is_briefing_noise(article, cfg=cfg),
        candidate_multiplier=sql_candidate_multiplier,
    )


def _briefing_article_from_row(row):
    raw_direction = row[9] if len(row) > 9 else ""
    article = {
        "link": row[0],
        "title": format_article_display_title(row[1], row[2]),
        "raw_title": row[2],
        "score": row[3],
        "tag": row[4],
        "logic": row[5],
        "summary": row[6],
        "created_at": row[7],
        "feed_url": row[8] if len(row) > 8 else "",
        "event_id": row[10] if len(row) > 10 else "",
        "event_version": int(row[11] or 0) if len(row) > 11 else 0,
        "first_seen_at": int(row[12] or 0) if len(row) > 12 else 0,
    }
    article["direction"] = _briefing_direction_for_article(article, raw_direction=raw_direction)
    return article


def _article_ingest_timestamp(article):
    """First sighting wins; publish time is only a legacy fallback."""
    try:
        return int(article.get("first_seen_at") or article.get("created_at") or 0)
    except (TypeError, ValueError):
        return 0


def _article_time_label(article):
    """Render the same ingest clock on every Briefing surface."""
    stamp = _article_ingest_timestamp(article)
    return beijing_fromtimestamp(stamp).strftime("%m-%d %H:%M") if stamp else ""


def articles_from_rows(rows):
    """Map Briefing rows to articles with the shared ingest clock."""
    articles = []
    for row in rows:
        article = _briefing_article_from_row(row)
        article["time"] = _article_time_label(article)
        articles.append(article)
    return articles


def _briefing_rows_fingerprint(rows):
    payload = [
        [str(value or "") for value in row[:12]]
        for row in rows
    ]
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _briefing_llm_cache_name(hours, min_score, limit, feed_url, _rows=None):
    cfg = _cfg()
    identity = {
        "cache_version": _BRIEFING_CACHE_VERSION,
        "cache_mode": "stable-ttl-v1",
        "hours": int(hours),
        "min_score": min_score,
        "limit": int(limit),
        "feed_url": str(feed_url or ""),
        "strategy": str(cfg.get("scoring_strategy_version") or ""),
        "briefing_policy": briefing_policy_fingerprint(cfg),
    }
    encoded = json.dumps(identity, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return "briefing:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _get_cached_briefing_llm(cache_name):
    from services.shared_cache import get_shared_json

    cached = get_shared_json(cache_name)
    if cached and isinstance(cached.get("result"), dict):
        return cached["result"]
    return None


def _queue_briefing_llm_refresh(hours, min_score, limit, feed_url, _rows=None):
    from services.webhook_queue import submit_background_task

    task = {
        "task_type": "briefing_refresh",
        "cache_version": _BRIEFING_CACHE_VERSION,
        "request_window": int(time.time() // _BRIEFING_LLM_CACHE_TTL_SEC),
        "hours": int(hours),
        "min_score": min_score,
        "limit": int(limit),
        "feed_url": str(feed_url or ""),
        "briefing_policy": briefing_policy_fingerprint(_cfg()),
    }
    outcome = submit_background_task(task)
    if outcome == "full":
        logger.warning("[Briefing] durable background queue is full")
    return outcome


def _is_allowed_briefing_feed(feed_url):
    feed_url = str(feed_url or "").strip()
    if not feed_url:
        return True
    cfg = _cfg()
    allowed = {
        str(feed.get("url") or "").strip()
        for feed in (cfg.get("feeds") or [])
        if str(feed.get("url") or "").strip()
    }
    aliases = cfg.get("_runtime_feed_url_aliases") or {}
    if isinstance(aliases, dict):
        for canonical, originals in aliases.items():
            allowed.add(str(canonical or "").strip())
            if isinstance(originals, (list, tuple)):
                allowed.update(str(value or "").strip() for value in originals)
    return feed_url in allowed


def select_briefing_result(rows, articles_info, *, hours, min_score, limit, feed_url, use_llm):
    local = local_briefing_from_articles(
        articles_info,
        hours=hours,
        limit=limit,
        cfg=_cfg(),
    )
    if not use_llm:
        return local, "local"
    if not rows:
        return local, "empty"
    if feed_url and not _is_allowed_briefing_feed(feed_url):
        logger.warning("[Briefing] rejected unconfigured feed filter from LLM queue")
        return local, "invalid-feed"
    cache_name = _briefing_llm_cache_name(hours, min_score, limit, feed_url, rows)
    cached = _get_cached_briefing_llm(cache_name)
    if cached is not None:
        return cached, "hit"
    outcome = _queue_briefing_llm_refresh(hours, min_score, limit, feed_url, rows)
    return local, outcome


def run_briefing_refresh_command(task):
    from services.admission_fence import admission, current_kind

    with admission("briefing_worker", kind=current_kind()):
        return _run_briefing_refresh_admitted(task)


def _run_briefing_refresh_admitted(task):
    """Worker-only command: compute LLM Briefing and publish it via Redis."""
    from services.shared_cache import set_shared_json

    if int(task.get("cache_version") or 0) != _BRIEFING_CACHE_VERSION:
        logger.info("[Briefing] discarded stale cache-version task")
        return True
    cfg = _cfg()
    task_policy = str(task.get("briefing_policy") or "").strip()
    current_policy = briefing_policy_fingerprint(cfg)
    if task_policy and task_policy != current_policy:
        logger.info("[Briefing] discarded stale policy-fingerprint task")
        return True
    hours = max(
        1,
        min(168, int(task.get("hours") or default_hours(cfg))),
    )
    limit = max(1, min(50, int(task.get("limit") or 12)))
    raw_min_score = task.get("min_score")
    min_score = None if raw_min_score is None else max(0.0, min(10.0, float(raw_min_score)))
    feed_url = str(task.get("feed_url") or "")[:2048]
    if feed_url and not _is_allowed_briefing_feed(feed_url):
        logger.warning("[Briefing] rejected worker task with unconfigured feed filter")
        return True
    rows = get_briefing_articles(
        min_score=min_score,
        limit=limit,
        hours=hours,
        feed_url=feed_url or None,
        overfetch=True,
    )
    articles = articles_from_rows(rows)
    enriched, assembly_audit = _prepare_briefing_candidates(
        articles,
        limit=limit,
        cfg=cfg,
    )
    cache_name = _briefing_llm_cache_name(hours, min_score, limit, feed_url, rows)
    if _get_cached_briefing_llm(cache_name) is not None:
        return True
    result = aggregate_themes(
        enriched,
        scorer=Scorer(),
        period_hours=hours,
        cfg=cfg,
        limit=limit,
        assembly_audit=assembly_audit,
    )
    if result.get("source") != "llm":
        logger.warning("[Briefing] LLM aggregation degraded; retrying without caching fallback")
        return False
    result.update({
        "period_hours": hours,
        "min_score": min_score,
        "status": "ok",
        "candidate_fingerprint": _briefing_rows_fingerprint(rows),
    })
    return set_shared_json(
        cache_name,
        {"result": result},
        _BRIEFING_LLM_CACHE_TTL_SEC,
    )


def _briefing_tuple_from_article(article):
    return (
        article.get("link", ""),
        article.get("title", ""),
        article.get("raw_title", ""),
        article.get("score"),
        article.get("tag", ""),
        article.get("logic", ""),
        article.get("summary", ""),
        article.get("created_at"),
        article.get("feed_url", ""),
        normalize_direction(article.get("direction", ""), text=article.get("title", "")),
        article.get("event_id", ""),
        int(article.get("event_version") or 0),
    )


def render_briefing_card(*, hours, min_score, limit, feed_url, use_llm) -> tuple[str, str]:
    rows = get_briefing_articles(
        min_score=min_score,
        limit=limit,
        hours=hours,
        feed_url=feed_url or None,
        overfetch=True,
    )
    articles_info = articles_from_rows(rows)
    briefing, refresh_state = select_briefing_result(
        rows,
        articles_info,
        hours=hours,
        min_score=min_score,
        limit=limit,
        feed_url=feed_url,
        use_llm=use_llm,
    )
    briefing = attach_quant_market_context(briefing)
    html = render_briefing_reading_html(briefing, hours)
    return html, refresh_state


def render_default_briefing_card() -> str:
    """Render the fixed public card without a request or an LLM refresh."""
    html, _ = render_briefing_card(
        hours=default_hours(), min_score=7.0, limit=12, feed_url="", use_llm=False,
    )
    return html
