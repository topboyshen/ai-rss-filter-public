"""Select and prepare SQLite-backed news for the public home projection."""

import math
import time
import logging
import re as _re
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse
from core.config import load_config
from core.briefing_copies import display_copy_key
from core.relevance import is_explicitly_irrelevant
from core.digest_engine import dedupe_articles, enrich_article_analysis
from scoring_provenance import (
    NON_SUBSTANTIVE_SCORE_PATHS,
    PUBLIC_SCORE_PATHS,
)
from services.intelligence_query import IRRELEVANT_TAGS
from services.score_fidelity import (
    format_score_fidelity_plain,
    score_fidelity_view,
)
from services.news_reading import (
    attach_score_contract_labels,
    preferred_news_title,
    restore_reading_titles,
)
from utils.helpers import normalize_direction, plain_text_from_markup

logger = logging.getLogger(__name__)
_PUBLIC_REALTIME_SCORE_PATHS = tuple(sorted(
    PUBLIC_SCORE_PATHS - {"similarity"}
))

# ── 标签标准化 ──────────────────────────────────────────────

# 英文/系统标签 → 简洁显示
_TAG_DISPLAY_MAP = {
    "FastPass": "⚡",
    "重要异动": "",
    "未知": "",
    "主观标签": "",
}

# 重复前缀清洗（如 颠覆颠覆→颠覆）
_TAG_DEDUP_RE = _re.compile(r'(.{2,3})\1')


def _normalize_tag(tag: str) -> str:
    """标准化标签显示：英文→中文、长标签截断、空标签隐藏"""
    if not tag or not tag.strip():
        return ""
    tag = tag.strip()
    # 映射表
    mapped = _TAG_DISPLAY_MAP.get(tag)
    if mapped is not None:
        return mapped
    # 纯数字 → 隐藏
    if tag.isdigit():
        return ""
    # 去重前缀（颠覆颠覆→颠覆）
    tag = _TAG_DEDUP_RE.sub(r'\1', tag)
    # 截断：>5 字符 → 前5字 + …
    if len(tag) > 5:
        tag = tag[:5] + "…"
    return tag


_TITLE_MAX_LEN = 72
_LOGIC_MAX_LEN = 96
_DISPATCH_PREFIX_RE = _re.compile(r'^(?:财联社|格隆汇|华尔街见闻|金十数据)\s*\d{1,2}月\d{1,2}[日电]讯[，,]?\s*')
_QUESTION_SECTION_RE = _re.compile(r'\s+[一二三四五六七八九十]+、.*$')
_LONG_BRIEFING_SECTION_RE = _re.compile(r'(?:债市要闻|公开市场|一级市场|二级市场|海外债市|今日关注|24小时热点|相关情报)\s*[：:]?.*$', _re.S)
_BRACKET_SECTION_RE = _re.compile(r'【[^】]{12,}】')
_BREAKFAST_RADIO_RE = _re.compile(r"早餐\s*FM[\s-]*Radio", _re.IGNORECASE)
_FASTPASS_HINT_RE = _re.compile(
    r'(?:\s*[;；]\s*)?FastPass候选\s*[:：]\s*[^;；]*'
)


def _clip_text(text: str, max_len: int = _TITLE_MAX_LEN) -> str:
    text = _re.sub(r'\s+', ' ', str(text or '')).strip()
    max_len = max(0, int(max_len))
    if len(text) <= max_len:
        return text
    if max_len <= 0:
        return ""
    if max_len == 1:
        return "…"
    prefix = text[:max_len - 1].rstrip(' ，,。；;')
    return (prefix or text[:max_len - 1]) + '…'


def _extract_compact_title(text: str) -> str:
    text = _re.sub(r'\s+', ' ', str(text or '')).strip()
    if not text:
        return ""

    for pattern in (
        r'([^。！？；;]{6,70}?负责人[^。！？；;]{0,40}?解读)',
        r'([^。！？；;]{6,70}?就[^。！？；;]{0,40}?进行解读)',
        r'([^。！？；;]{6,70}?取得[^。！？；;]{0,30}?成果)',
    ):
        match = _re.search(pattern, text)
        if match:
            return _clip_text(match.group(1))

    first_sentence = _re.split(r'[。！？；;]', text, maxsplit=1)[0]
    first_sentence = _re.sub(r'^据[^，,]{2,30}[，,]', '', first_sentence).strip()
    return _clip_text(first_sentence or text)


def _sanitize_card_title(title: str) -> str:
    """清洗实时情报卡片标题；可见结果严格不超过 72 个字符。"""
    title_clean = plain_text_from_markup(title)
    title_clean = _re.sub(r'^\[⭐[\d.]+\s*[^\]]*\]\s*', '', title_clean)
    title_clean = _re.sub(r'\s*💡.*$', '', title_clean)
    title_clean = _QUESTION_SECTION_RE.sub('', title_clean)
    title_clean = _LONG_BRIEFING_SECTION_RE.sub('', title_clean)
    title_clean = _re.sub(r'\s+', ' ', title_clean).strip()
    if not title_clean:
        return ""

    if len(title_clean) > _TITLE_MAX_LEN or _DISPATCH_PREFIX_RE.match(title_clean):
        compact = _DISPATCH_PREFIX_RE.sub('', title_clean).strip()
        title_clean = _extract_compact_title(compact)

    return _clip_text(title_clean)


def _preferred_card_title(raw_title: str = "", title: str = "") -> str:
    """Choose between persisted title candidates without reconstruction.

    A provider/model-truncated title is never completed from the network or by
    guessing.  A cleaned scored title may win only when it strictly extends the
    cleaned source title (or vice versa); divergent candidates conservatively
    keep ``raw_title``.  The visible result is always bounded to 72 characters.
    """
    raw_clean = _sanitize_card_title(raw_title)
    title_clean = _sanitize_card_title(title)
    if not raw_clean:
        return title_clean
    if not title_clean or title_clean == raw_clean:
        return raw_clean

    raw_stem = raw_clean.removesuffix("…")
    title_stem = title_clean.removesuffix("…")
    if title_stem.startswith(raw_stem) and len(title_stem) > len(raw_stem):
        return title_clean
    if raw_stem.startswith(title_stem) and len(raw_stem) > len(title_stem):
        return raw_clean
    return raw_clean


def _sanitize_card_logic(logic: str) -> str:
    """将模型逻辑限制为一句可读摘要，防止整篇早报/研报正文进入实时卡片。"""
    logic_clean = _FASTPASS_HINT_RE.sub('', str(logic or ''))
    logic_clean = _re.sub(r'^[\s;；]+|[\s;；]+$', '', logic_clean)
    logic_clean = _re.sub(r'^\s*逻辑[：:]\s*', '', logic_clean)
    logic_clean = _re.sub(r'\s*相关情报\s*$', '', logic_clean)
    logic_clean = _LONG_BRIEFING_SECTION_RE.sub('', logic_clean)
    logic_clean = _QUESTION_SECTION_RE.sub('', logic_clean)
    logic_clean = _re.sub(r'\s+', ' ', logic_clean).strip()
    if not logic_clean:
        return ""

    bracket_count = len(_BRACKET_SECTION_RE.findall(logic_clean))
    if bracket_count >= 2 or len(logic_clean) > _LOGIC_MAX_LEN * 2:
        logic_clean = _extract_compact_title(logic_clean)

    return _clip_text(logic_clean, _LOGIC_MAX_LEN)

# 先展示近 12 小时信号，不足时再用 48 小时内内容补位。
REALTIME_PRIMARY_HOURS = 12
REALTIME_FEED_HOURS = 48
REALTIME_MAX_PER_SOURCE = 2
REALTIME_CARD_LIMIT = 15
REALTIME_STRONG_SCORE = 8.5

_SOURCE_BRAND_MARKERS = (
    (("wallstreetcn", "华尔街见闻"), "华尔街见闻"),
    (("gelonghui", "格隆汇"), "格隆汇"),
    (("36kr", "36氧", "36氪"), "36氪"),
    (("jin10", "金十"), "金十数据"),
    (("10jqka", "同花顺"), "同花顺"),
    (("/cls/", "财联社"), "财联社"),
    (("caixin", "财新"), "财新网"),
    (("eastmoney", "东方财富"), "东方财富"),
    (("/sse/", "上交所"), "上交所"),
    (("/szse/", "深交所"), "深交所"),
    (("/gov/csrc/", "证监会"), "证监会"),
)


def _cutoff_ts(hours: int = REALTIME_FEED_HOURS) -> int:
    return int(time.time()) - max(1, int(hours)) * 3600


def _entry_timestamp(entry: dict) -> int:
    """返回卡片时间戳；非法值按 0 处理。"""
    ts = entry.get("time", 0) or entry.get("created_at", 0) or entry.get("time_ts", 0)
    try:
        return int(ts)
    except (TypeError, ValueError):
        return 0


NEUTRAL_EVIDENCE_HINTS = {
    "insufficient": "来源信息不足，未形成有效评分",
    "theme": "保守处理说明：主题关联未通过现有来源校验",
    "facts": "保守处理说明：事实表述未通过现有来源校验",
    "contract": "保守处理说明：输出格式或字段未通过校验",
    "initial": "保守处理说明：初次输出为保守中性，具体原因未记录",
    "": "保守处理说明：具体原因未完整记录",
}


def _neutral_evidence_note(entry: dict) -> str:
    """Record-backed note for safe-neutral cards; never generated text."""
    view = score_fidelity_view(entry)
    plain = format_score_fidelity_plain(view)
    if plain:
        return plain
    path = str(entry.get("score_path") or "").strip().casefold()
    if path not in NON_SUBSTANTIVE_SCORE_PATHS:
        return ""
    reason = str(entry.get("safe_neutral_reason") or "").strip()
    return NEUTRAL_EVIDENCE_HINTS.get(reason, NEUTRAL_EVIDENCE_HINTS[""])


def _entry_importance(entry: dict) -> float:
    """Return the unsigned importance score used by the realtime card."""
    try:
        return float(entry.get("importance_score", entry.get("score", 0)) or 0)
    except (TypeError, ValueError):
        return 0.0


def _strategy_version_matches(cfg: dict, stored_version: object) -> bool:
    """Mirror the unified public-query strategy compatibility contract."""
    current = str((cfg or {}).get("scoring_strategy_version") or "").strip()
    if not current:
        return True
    stored = str(stored_version or "").strip()
    if not stored:
        return False
    if ":" in current:
        return stored.startswith(current.split(":", 1)[0] + ":")
    return stored == current


def _entry_matches_public_contract(entry: dict, cfg: dict) -> bool:
    """Apply the unified high-score public-read exclusions to cache entries."""
    if str(entry.get("score_path") or "") in {
        "similarity",
        "quality_quarantine",
    }:
        return False
    tag = str(entry.get("raw_tag", entry.get("tag")) or "")
    if tag in IRRELEVANT_TAGS or is_explicitly_irrelevant(tag, entry.get("logic")):
        return False
    return _strategy_version_matches(cfg, entry.get("strategy_version"))


def _source_name_from_url(feed_url: str) -> str:
    """配置缺少名称时生成一个可读的来源名。"""
    identity = str(feed_url or "").strip()
    lowered = identity.lower()
    for markers, label in _SOURCE_BRAND_MARKERS:
        if any(marker.lower() in lowered for marker in markers):
            return label
    try:
        parsed = urlparse(identity)
        path_parts = [part for part in parsed.path.split("/") if part]
        return (path_parts[0] if path_parts else parsed.netloc).strip()
    except Exception:
        return ""


def _brand_bucket(identity: str) -> str:
    """Return a canonical publisher only when this single identity proves it."""
    lowered = str(identity or "").strip().lower()
    if not lowered:
        return ""
    for markers, label in _SOURCE_BRAND_MARKERS:
        if any(marker.lower() in lowered for marker in markers):
            return label
    return ""


_RUNTIME_FEED_HOSTS = {"127.0.0.1", "::1", "localhost", "rsshub", "ai-filter-web"}


def _runtime_feed_url_equivalent(configured_url: str, candidate_url: str) -> bool:
    """Allow only known loopback/Docker host rewrites of the configured URL."""
    configured_url = str(configured_url or "").strip()
    candidate_url = str(candidate_url or "").strip()
    if not configured_url or not candidate_url:
        return False
    if configured_url == candidate_url:
        return True
    try:
        configured = urlparse(configured_url)
        candidate = urlparse(candidate_url)
        configured_port = configured.port or (443 if configured.scheme == "https" else 80)
        candidate_port = candidate.port or (443 if candidate.scheme == "https" else 80)
    except (TypeError, ValueError):
        return False
    return (
        configured.hostname in _RUNTIME_FEED_HOSTS
        and candidate.hostname in _RUNTIME_FEED_HOSTS
        and configured_port == candidate_port
        and configured.path == candidate.path
        and configured.params == candidate.params
        and configured.query == candidate.query
    )


def _enabled_feed_config(cfg: dict, feed_url: str) -> dict:
    """Resolve only configured, enabled feeds; unknown/ad-hoc input fails closed."""
    from db.database import get_feed_config

    feed_url = str(feed_url or "").strip()
    feed_cfg = get_feed_config(cfg, feed_url)
    if not feed_cfg or not feed_cfg.get("enabled", True):
        return {}
    if not _runtime_feed_url_equivalent(feed_cfg.get("url", ""), feed_url):
        return {}
    return feed_cfg


def _source_bucket(entry: dict) -> str:
    """将同一出版方的多个子 feed 归入同一配额桶。

    Source identity is evaluated in trust order.  In particular, an article URL
    mentioning a different publisher must not override the configured feed/source
    identity and split one publisher across several quota buckets.
    """
    source = str(entry.get("source") or "").strip()
    feed_url = str(entry.get("feed_url") or "").strip()
    link = str(entry.get("link") or "").strip()
    source_brand = _brand_bucket(source)
    if source_brand:
        return source_brand
    feed_brand = _brand_bucket(feed_url)
    if feed_brand:
        return feed_brand
    if source:
        return source.casefold()
    if feed_url:
        return feed_url.casefold()
    link_brand = _brand_bucket(link)
    if link_brand:
        return link_brand
    try:
        domain = urlparse(link).netloc.casefold()
        if domain:
            return domain
    except Exception:
        pass
    return "unknown"


def _select_balanced_cards(
    entries: list[dict],
    limit: int = REALTIME_CARD_LIMIT,
    primary_hours: int = REALTIME_PRIMARY_HOURS,
    fallback_hours: int = REALTIME_FEED_HOURS,
    max_per_source: Optional[int] = REALTIME_MAX_PER_SOURCE,
    now_ts: Optional[int] = None,
    observations: list[dict] | None = None,
) -> tuple[list[dict], int, int]:
    """Freshness first; within each window show strong signals before observations."""
    if limit <= 0:
        return [], 0, 0

    now_ts = int(time.time()) if now_ts is None else int(now_ts)
    fallback_cutoff = now_ts - max(1, int(fallback_hours)) * 3600
    primary_cutoff = now_ts - max(1, int(primary_hours)) * 3600
    prepared = []
    for entry in entries or []:
        ts = _entry_timestamp(entry)
        if ts < fallback_cutoff:
            continue
        prepared.append({**entry, "time_ts": ts})

    deduped = dedupe_articles(prepared, display_surface="realtime")
    fresh = [entry for entry in deduped if _entry_timestamp(entry) >= primary_cutoff]
    fallback = [entry for entry in deduped if _entry_timestamp(entry) < primary_cutoff]
    selected: list[dict] = []
    source_counts: dict[str, int] = {}
    cap = None if max_per_source is None else max(1, int(max_per_source))

    def _spread_group(group: list[dict]) -> list[dict]:
        """Interleave publishers inside one observation group only."""
        pending = list(group)
        spread: list[dict] = []
        while pending:
            pick_index = 0
            if spread:
                previous_bucket = _source_bucket(spread[-1])
                pick_index = next(
                    (
                        index
                        for index, entry in enumerate(pending)
                        if _source_bucket(entry) != previous_bucket
                    ),
                    0,
                )
            spread.append(pending.pop(pick_index))
        return spread

    def _take(pool: list[dict], section: str, *, spread: bool) -> None:
        added: list[dict] = []
        for entry in pool:
            if len(selected) + len(added) >= limit:
                break
            bucket = _source_bucket(entry)
            if cap is not None and source_counts.get(bucket, 0) >= cap:
                continue
            added.append({**entry, "_realtime_section": section})
            source_counts[bucket] = source_counts.get(bucket, 0) + 1
        selected.extend(_spread_group(added) if spread else added)

    def _split(pool: list[dict]) -> tuple[list[dict], list[dict]]:
        strong = [entry for entry in pool if _entry_importance(entry) >= REALTIME_STRONG_SCORE]
        observe = [entry for entry in pool if _entry_importance(entry) < REALTIME_STRONG_SCORE]
        strong.sort(
            key=lambda entry: (_entry_importance(entry), _entry_timestamp(entry)),
            reverse=True,
        )
        return strong, observe

    fresh_strong, fresh_observe = _split(fresh)
    if observations is not None:
        observations.extend(fresh_observe)
    fallback_strong, fallback_observe = _split(fallback)

    _take(fresh_strong, "fresh_strong", spread=False)
    _take(fresh_observe, "fresh_observe", spread=True)
    fresh_count = len(selected)
    _take(fallback_strong, "fallback_strong", spread=False)
    _take(fallback_observe, "fallback_observe", spread=True)
    fallback_count = len(selected) - fresh_count
    return selected, fresh_count, fallback_count


def _is_realtime_card_noise(entry: dict) -> bool:
    # Only the publisher title identifies this named roundup. Generated
    # titles/rationales and ordinary breakfast business news are not evidence.
    if _BREAKFAST_RADIO_RE.search(str(entry.get("raw_title") or "")):
        return True
    text = f"{entry.get('title', '')} {entry.get('logic', '')}"
    omnibus_markers = ("债市早参", "财经早知道", "早知道", "早报", "晨报", "24小时热点", "债市要闻")
    if any(marker in text for marker in omnibus_markers):
        return True
    if len(str(entry.get("logic") or "")) > 800 and len(_BRACKET_SECTION_RE.findall(str(entry.get("logic") or ""))) >= 3:
        return True
    return False


def _prepare_news_entries(entries: list[dict]) -> list[dict]:
    """Normalize selected entries for the public news projection."""
    prepared = []
    for entry in entries:
        # Only publisher-owned title fields can supply asset mapping evidence.
        enriched = enrich_article_analysis(entry, trusted_only=True)
        title = _preferred_card_title(
            enriched.get("raw_title", ""), enriched.get("title", "")
        )
        if not title:
            continue
        reading_title = enriched.get("_reading_title") or preferred_news_title(
            enriched.get("raw_title", ""), enriched.get("title", "")
        )
        prepared.append({**enriched, "title": title, "_reading_title": reading_title})
    return prepared


def _card_level(score: float) -> str:
    if score >= 8.5:
        return "强信号"
    if score >= 7.5:
        return "关注"
    return "观察"


def _card_selection_reason(score: float, selection_threshold) -> str:
    if score >= REALTIME_STRONG_SCORE:
        return f"统一强信号 ≥{REALTIME_STRONG_SCORE:.1f}"
    try:
        return f"源门槛 ≥{float(selection_threshold):.1f}"
    except (TypeError, ValueError):
        return "重点观察"


def _card_direction(entry: dict) -> str:
    return normalize_direction(entry.get("direction", ""), text=entry.get("title", ""))


def _card_time_timestamp(entry: dict):
    return entry.get("time", 0) or entry.get("created_at", 0)


def _card_display_title(entry: dict, title: str) -> str:
    return preferred_news_title(title=entry.get("_reading_title", title))


def _row_safe_neutral_reason(row) -> str:
    """Read safe_neutral_reason; legacy rows without the column stay unknown."""
    try:
        return str(row["safe_neutral_reason"] or "")
    except (KeyError, IndexError):
        return ""


def _cache_score_source_projection(columns, event_columns) -> str:
    """Describe the actual COALESCE owners without borrowing cache identity."""
    cache_version = "cache.strategy_version" if "strategy_version" in columns else "''"
    event_version = "event.strategy_version" if "strategy_version" in event_columns else "''"
    has_event = {"event_id", "event_version"}.issubset(columns)
    priority_version = event_version
    if "merged_into" in event_columns:
        # Merge/reconcile retains the descendant maximum, not its scoring
        # owner. The root's latest contract therefore cannot identify this
        # aggregate priority, even after a later root rescore. Keep the value
        # and selection unchanged; only its contract becomes unknown.
        priority_version = (
            "CASE WHEN EXISTS (SELECT 1 FROM events AS merged_member "
            "WHERE merged_member.merged_into = event.event_id) "
            f"THEN '' ELSE {event_version} END"
        )
    score_version = (
        f"CASE WHEN event.priority IS NOT NULL THEN {priority_version} ELSE {cache_version} END"
        if has_event else cache_version
    )
    direction_version = "''"
    if "direction" in columns:
        direction_version = (
            f"CASE WHEN event.direction IS NOT NULL THEN {event_version} ELSE {cache_version} END"
            if has_event else cache_version
        )
    return (f"{score_version} AS display_score_strategy_version, "
            f"{direction_version} AS display_direction_strategy_version, "
            f"{cache_version} AS display_logic_strategy_version")


def _cache_column_projections(columns, event_columns=()) -> tuple:
    """Legacy-safe SELECT projections for the realtime cache read path."""
    has_event_identity = {"event_id", "event_version"}.issubset(columns)
    return (
        has_event_identity,
        "cache.event_id, cache.event_version"
        if has_event_identity
        else "'' AS event_id, 0 AS event_version",
        "COALESCE(event.direction, cache.direction) AS direction"
        if has_event_identity and "direction" in columns
        else "cache.direction AS direction"
        if "direction" in columns
        else "'中性' AS direction",
        "COALESCE(event.priority, cache.score)"
        if has_event_identity else "cache.score",
        "cache.raw_title AS raw_title"
        if "raw_title" in columns else "'' AS raw_title",
        "cache.score_path AS score_path"
        if "score_path" in columns else "'' AS score_path",
        "cache.strategy_version AS strategy_version"
        if "strategy_version" in columns else "'' AS strategy_version",
        "cache.safe_neutral_reason AS safe_neutral_reason"
        if "safe_neutral_reason" in columns
        else "'' AS safe_neutral_reason",
        "cache.raw_score AS raw_score" if "raw_score" in columns else "NULL AS raw_score",
        _cache_score_source_projection(columns, event_columns),
        "cache.summary AS summary" if "summary" in columns else "'' AS summary",
    )


def _cache_table_columns(conn, table: str) -> set[str]:
    """Inspect a bounded cache/event schema without opening another connection."""
    if table not in {"news_cache", "events"}:
        raise ValueError("Unsupported realtime table")
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _optional_card_projections(conn):
    """Use the ingest clock, per-source claims and mapped-event guard if present."""
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
        "('article_sources','event_securities','event_evidence')"
    )}
    first_seen = "NULL AS first_seen_at"
    if "article_sources" in tables:
        first_seen = (
            "(SELECT MIN(s.first_seen_at) FROM article_sources AS s "
            "WHERE s.link = cache.link) AS first_seen_at"
        )
    claim_cte = ""
    claim_column = "''"
    copy_source = "representatives"
    if "event_evidence" in tables:
        evidence_columns = {
            str(row[1]) for row in conn.execute("PRAGMA table_info(event_evidence)")
        }
        if {"event_id", "source_uri", "claim_text", "observed_at", "claim_key"}.issubset(
            evidence_columns
        ):
            # All stored claims for this candidate article, joined by its own
            # link. Other sources of the same root never lend their claim here.
            claim_column = "evidence_claim"
            copy_source = "claimed"
            claim_cte = (
                ", claimed AS ("
                " SELECT representatives.*, evidence.claims AS evidence_claim"
                " FROM representatives"
                " LEFT JOIN ("
                "  SELECT source_uri, GROUP_CONCAT(claim_text, char(31)) AS claims"
                "  FROM ("
                "   SELECT DISTINCT source_uri, claim_text FROM event_evidence"
                "   WHERE source_uri IN (SELECT link FROM representatives)"
                "  ) GROUP BY source_uri"
                " ) AS evidence ON evidence.source_uri = representatives.link"
                ")"
            )
    copy_partition = (
        "realtime_copy_key(raw_title, direction, COALESCE(first_seen_at, created_at), "
        f"summary, {claim_column}, selection_identity)"
    )
    if "event_securities" in tables:
        copy_partition = (
            "CASE WHEN EXISTS (SELECT 1 FROM event_securities AS m WHERE "
            "m.event_id=canonical_id AND m.is_current=1) "
            f"THEN selection_identity ELSE {copy_partition} END"
        )
    return first_seen, copy_partition, claim_cte, copy_source


def _cache_card_entry(row, *, title, raw_title, link, event_id, event_version, feed_url, source):
    """Keep query/selection fields stable and carry the full stored display title."""
    try:
        first_seen_at = int(row["first_seen_at"] or 0)
    except (IndexError, KeyError, TypeError, ValueError):
        first_seen_at = 0
    # Display-only dedupe evidence from this row and its own source claim.
    # The public projection omits this evidence.
    try:
        summary_evidence = str(row["summary"] or "")
    except (IndexError, KeyError, TypeError):
        summary_evidence = ""
    try:
        claim_evidence = str(row["evidence_claim"] or "")
    except (IndexError, KeyError, TypeError):
        claim_evidence = ""
    copy_evidence = (
        summary_evidence,
        _copy_claim_key(claim_evidence, raw_title),
    )
    entry = {
        "event_id": event_id,
        "event_version": event_version,
        "title": title.strip(),
        "raw_title": raw_title,
        "_reading_title": preferred_news_title(raw_title, row["title"] or ""),
        "link": link,
        "score": row["score"] or 0,
        "importance_score": row["score"] or 0,
        "direction": normalize_direction(row["direction"], text=title),
        "raw_tag": str(row["tag"] or ""),
        "tag": _normalize_tag(row["tag"]),
        "logic": _sanitize_card_logic(row["logic"] or ""),
        "time": first_seen_at or row["created_at"],
        "feed_url": feed_url,
        "source": source,
        "score_path": str(row["score_path"] or ""),
        "safe_neutral_reason": _row_safe_neutral_reason(row),
        "raw_score": row["raw_score"] if "raw_score" in row.keys() else None,
        "strategy_version": str(row["strategy_version"] or ""),
        "_copy_evidence": copy_evidence,
    }
    entry["_score_sources"] = {
        field: {"version": str(row[f"display_{field}_strategy_version"] or ""),
                "value": entry["importance_score" if field == "score" else field]}
        for field in ("score", "direction", "logic")
    }
    return entry


def _realtime_identity_ctes(has_event_graph: bool) -> str:
    """Batch canonical resolution with the same 64-node bound as event core."""
    if not has_event_graph:
        return """
            identified AS (
                SELECT *, '' AS canonical_id, 0 AS canonical_version,
                       'link:' || COALESCE(link, '') AS selection_identity
                FROM eligible
            )
        """
    return """
        event_walk(original_id, event_id, version, merge_state, merged_into, depth) AS (
            SELECT DISTINCT event_id, event_id, resolved_event_version,
                            event_merge_state, event_merged_into, 0
            FROM eligible WHERE COALESCE(event_id, '') != ''
            UNION ALL
            SELECT walk.original_id, parent.event_id, parent.version,
                   parent.merge_state, parent.merged_into, walk.depth + 1
            FROM event_walk AS walk JOIN events AS parent ON parent.event_id = walk.merged_into
            WHERE walk.merge_state = 'merged' AND walk.depth < 63
        ), roots AS (
            SELECT original_id, event_id AS canonical_id, version AS canonical_version
            FROM event_walk WHERE merge_state = 'active' AND merged_into IS NULL
        ), identified AS (
            SELECT eligible.*, COALESCE(roots.canonical_id, '') AS canonical_id,
                   COALESCE(roots.canonical_version, 0) AS canonical_version,
                   CASE WHEN roots.canonical_id IS NOT NULL THEN 'event:' || roots.canonical_id
                        ELSE 'link:' || COALESCE(eligible.link, '') END AS selection_identity
            FROM eligible LEFT JOIN roots ON roots.original_id = eligible.event_id
        )
    """


# Only a space or a comma between two Han characters is a clause boundary.
# English commas, separators between digits, colons, enumeration commas and
# question marks can change scope, number or verification, so they stay.
_COPY_CJK_SEPARATOR_RUN = _re.compile(
    r"(?<=[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])[\s,\uff0c]+"
    r"(?=[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])"
)
_COPY_SEPARATOR = "\u0001"


def _copy_title_key(value):
    """Fold a clause separator only between two Han characters."""
    return _COPY_CJK_SEPARATOR_RUN.sub(_COPY_SEPARATOR, str(value or "")).strip(
        _COPY_SEPARATOR
    )


def _copy_claim_key(value, title):
    """Keep every stored claim with its original punctuation.

    A claim that only restates this row's own title adds no fact beyond the
    title, so it uses the title key instead of blocking an otherwise equal
    copy. Every other claim stays exact and order-independent.
    """
    title_key = _copy_title_key(title)
    claims = set()
    for part in str(value or "").split("\u001f"):
        part = part.strip()
        if not part or _copy_title_key(part) == title_key:
            continue
        claims.add(part)
    return "\u001f".join(sorted(claims))


def _display_copy_partition(
    raw_title, direction, timestamp, summary, claim, selection_identity,
):
    # Distinct persisted events can be newspaper reprints. This key is used
    # only to select a whole card; it never reassigns evidence or scores.
    # Stored summary and this source's own claims are display evidence:
    # identical copies fold; a different or one-sided input stays separate.
    # Missing evidence is not treated as proof of the same fact.
    identity = display_copy_key(
        {
            "raw_title": raw_title,
            "direction": direction,
            "raw_content": str(summary or ""),
            "content": _copy_claim_key(claim, raw_title),
        },
        timestamp,
    )
    if identity is None:
        return selection_identity
    day, title, evidence, direction_key = identity
    # display_copy_key already collapsed whitespace and translated full-width
    # punctuation. Fold only a remaining space/comma run between two Han
    # characters; keep every other mark that can change the reported fact.
    title = _copy_title_key(title)
    return "copy:" + repr((day, title, evidence, direction_key))


def _realtime_candidate_rows(conn, query, params, *, cfg, feed_urls, min_score, limit,
                             has_event_graph, copy_partition, claim_cte, copy_source):
    """Bound returned candidates per source/window after eligibility and identity.

    The 48-hour SQL population is scanned/ranked, but at most
    ``2 * enabled feed URLs * limit`` rows leave SQLite. Repeated copies and
    excluded titles cannot consume a source's candidate slots. Event resolution
    is batched inside this query, without a query per candidate or displayed card.
    """
    from db.database import get_feed_thresholds

    thresholds = {
        url: float(min_score) if min_score is not None
        else get_feed_thresholds(cfg, url)["aggregation"]
        for url in feed_urls
    }

    def eligible(raw_title, title, tag, logic, score, feed_url):
        try:
            score = float(score)
        except (TypeError, ValueError, OverflowError):
            return False
        threshold = thresholds.get(feed_url)
        if (threshold is None or not math.isfinite(score)
                or not 0 <= score <= 10 or score < threshold
                or is_explicitly_irrelevant(tag, logic)):
            return False
        raw_title = plain_text_from_markup(raw_title or "")
        title = _preferred_card_title(raw_title, title or "")
        return bool(title) and not _is_realtime_card_noise({
            "raw_title": raw_title, "title": title, "logic": logic or "",
        })

    conn.create_function("realtime_eligible", 6, eligible)
    conn.create_function("realtime_copy_key", 6, _display_copy_partition)
    return conn.execute(f"""
        WITH RECURSIVE candidates AS ({query}), eligible AS (
            SELECT *, created_at >= ? AS fresh_window
            FROM candidates
            WHERE realtime_eligible(raw_title, title, tag, logic, score, feed_url)
        ), {_realtime_identity_ctes(has_event_graph)}, owners AS (
            SELECT *, ROW_NUMBER() OVER (
                PARTITION BY selection_identity
                ORDER BY score DESC, created_at DESC, link
            ) AS semantic_rank, ROW_NUMBER() OVER (
                PARTITION BY selection_identity
                ORDER BY created_at DESC, score DESC, link
            ) AS freshness_rank FROM identified
        ), representatives AS (
            SELECT fresh.title, fresh.raw_title, fresh.link, semantic.score,
                   semantic.tag, semantic.logic, fresh.created_at,
                   fresh.first_seen_at, fresh.feed_url,
                   semantic.direction, semantic.event_id, semantic.event_version,
                   semantic.score_path, semantic.strategy_version, semantic.safe_neutral_reason,
                   semantic.raw_score,
                   semantic.display_score_strategy_version, semantic.display_direction_strategy_version,
                   semantic.display_logic_strategy_version, semantic.canonical_id,
                   semantic.canonical_version, semantic.selection_identity, fresh.fresh_window,
                   fresh.summary, fresh.reader_url AS reader_url
            FROM owners AS semantic JOIN owners AS fresh
              ON fresh.selection_identity = semantic.selection_identity
             AND fresh.freshness_rank = 1
            WHERE semantic.semantic_rank = 1
        ){claim_cte}, copies AS (
            SELECT *, ROW_NUMBER() OVER (
                PARTITION BY {copy_partition}
                ORDER BY created_at DESC, score DESC, link
            ) AS copy_rank FROM {copy_source}
        ), ranked AS (
            SELECT *, ROW_NUMBER() OVER (
                PARTITION BY feed_url, fresh_window
                ORDER BY (score >= {REALTIME_STRONG_SCORE}) DESC,
                         CASE WHEN score >= {REALTIME_STRONG_SCORE} THEN score ELSE 0 END DESC,
                         created_at DESC, link
            ) AS candidate_rank FROM copies WHERE copy_rank = 1
        )
        SELECT * FROM ranked WHERE candidate_rank <= ?
        ORDER BY score DESC, created_at DESC, link
    """, (*params, _cutoff_ts(REALTIME_PRIMARY_HOURS), max(0, int(limit)))).fetchall()


def _allowed_feed_urls(conn, cfg: dict, feed_url: Optional[str], cutoff: str) -> list[str]:
    """Return configured feed URLs present in the cache window."""
    target_feed_cfg = _enabled_feed_config(cfg, feed_url) if feed_url else {}
    if feed_url and not target_feed_cfg:
        return []
    target_config_url = str(target_feed_cfg.get("url") or "")
    allowed: list[str] = []
    for row in conn.execute(
        "SELECT DISTINCT feed_url FROM news_cache WHERE created_at >= ?",
        (cutoff,),
    ).fetchall():
        row_feed_url = str(row[0] or "")
        row_feed_cfg = _enabled_feed_config(cfg, row_feed_url)
        if not row_feed_cfg:
            continue
        if target_config_url and str(row_feed_cfg.get("url") or "") != target_config_url:
            continue
        allowed.append(row_feed_url)
    return allowed


def _realtime_event_sql(has_event_identity, event_columns):
    event_join = (
        "LEFT JOIN events AS event ON event.event_id = cache.event_id"
        if has_event_identity else ""
    )
    has_event_graph = has_event_identity and {"merge_state", "merged_into"}.issubset(event_columns)
    event_graph_projection = (
        "event.version AS resolved_event_version, event.merge_state AS event_merge_state, "
        "event.merged_into AS event_merged_into" if has_event_graph
        else "0 AS resolved_event_version, '' AS event_merge_state, NULL AS event_merged_into"
    )
    return event_join, has_event_graph, event_graph_projection


def _realtime_score_path_sql(columns: set[str]) -> tuple[str, list[str]]:
    if "score_path" not in columns:
        return "", []
    paths = list(_PUBLIC_REALTIME_SCORE_PATHS)
    placeholders = ",".join("?" for _ in paths)
    return f"AND LOWER(TRIM(COALESCE(score_path, ''))) IN ({placeholders})", paths


def _load_from_db(
    limit: int = 10,
    min_score: Optional[float] = None,
    hours: int = REALTIME_FEED_HOURS,
    feed_url: Optional[str] = None,
    cfg: Optional[dict] = None,
    *,
    strict: bool = False,
) -> list[dict]:
    """从 SQLite 只读加载实时高分条目。"""
    conn = None
    try:
        import sqlite3
        from db.database import (
            DB_PATH,
            SQLITE_BUSY_TIMEOUT_SECONDS,
            get_feed_thresholds,
        )
        cfg = load_config() if cfg is None else cfg
        # Read-only URI: a missing/renamed DB must fail loudly instead of
        # creating an empty file, and the connection itself cannot write.
        conn = sqlite3.connect(
            Path(DB_PATH).resolve().as_uri() + "?mode=ro",
            uri=True,
            timeout=SQLITE_BUSY_TIMEOUT_SECONDS,
        )
        conn.row_factory = sqlite3.Row
        cutoff = _cutoff_ts(hours)

        allowed_feed_urls = _allowed_feed_urls(conn, cfg, feed_url, cutoff)
        if not allowed_feed_urls:
            return []

        columns = _cache_table_columns(conn, "news_cache")
        event_columns = _cache_table_columns(conn, "events") if "event_id" in columns else set()
        (
            has_event_identity,
            event_projection,
            direction_projection,
            importance_projection,
            raw_title_projection,
            score_path_projection,
            strategy_projection,
            safe_neutral_projection, raw_score_projection,
            score_sources_projection,
            summary_projection,
        ) = _cache_column_projections(columns, event_columns)
        # Reuse the unified public intelligence-query strategy contract.  A
        # current production configuration must fail closed if an old rolling
        # schema cannot prove either strategy or quarantine state.
        from services.intelligence_query import _strategy_clause

        current_strategy = str(cfg.get("scoring_strategy_version") or "").strip()
        if current_strategy and not {"score_path", "strategy_version"}.issubset(columns):
            return []
        public_score_path_filter, public_score_path_params = _realtime_score_path_sql(columns)
        reader_url_projection = (
            "cache.reader_url AS reader_url" if "reader_url" in columns
            else "'' AS reader_url"
        )
        strategy_params: list[object] = []
        strategy_filter = (
            _strategy_clause(cfg, strategy_params)
            if "strategy_version" in columns else ""
        )
        event_join, has_event_graph, event_graph_projection = _realtime_event_sql(has_event_identity, event_columns)
        placeholders = ",".join("?" for _ in allowed_feed_urls)
        irrelevant_tags = sorted(IRRELEVANT_TAGS)
        irrelevant_placeholders = ",".join("?" for _ in irrelevant_tags)
        params = [
            cutoff,
            *allowed_feed_urls,
            *irrelevant_tags,
            *public_score_path_params,
            *strategy_params,
        ]
        (
            first_seen_projection, copy_partition, claim_cte, copy_source,
        ) = _optional_card_projections(conn)
        query = f"""
            SELECT cache.title, {raw_title_projection}, cache.link,
                   {importance_projection} AS score,
                   cache.tag, cache.logic, cache.created_at, {first_seen_projection}, cache.feed_url,
                   {direction_projection},
                   {event_projection},
                   {score_path_projection}, {strategy_projection},
                   {safe_neutral_projection}, {raw_score_projection}, {score_sources_projection},
                   {summary_projection},
                   {event_graph_projection},
                   {reader_url_projection}
            FROM (
                SELECT * FROM news_cache
                WHERE created_at >= ? AND feed_url IN ({placeholders})
                  AND score IS NOT NULL
                  AND COALESCE(tag, '') NOT IN ({irrelevant_placeholders})
                  {public_score_path_filter}
                  {strategy_filter}
            ) AS cache
            {event_join}
        """
        rows = _realtime_candidate_rows(
            conn, query, params, cfg=cfg, feed_urls=allowed_feed_urls,
            min_score=min_score, limit=limit, has_event_graph=has_event_graph,
            copy_partition=copy_partition, claim_cte=claim_cte, copy_source=copy_source,
        )
        clean = []
        for r in rows:
            row_feed_url = r["feed_url"] or ""
            feed_cfg = _enabled_feed_config(cfg, row_feed_url)
            if not feed_cfg:
                continue
            score = r["score"]
            threshold = float(min_score) if min_score is not None else get_feed_thresholds(cfg, r["feed_url"] or "")["aggregation"]
            if score is None or float(score) < threshold:
                continue
            raw_title = plain_text_from_markup(r["raw_title"] or "")
            title_clean = _preferred_card_title(raw_title, r["title"] or "")
            if _is_realtime_card_noise({"raw_title": raw_title, "title": title_clean, "logic": r["logic"] or ""}):
                continue
            link = r["reader_url"] or r["link"] or ""
            # jin10:// 协议统一替换为金十首页（浏览器不可识别的自定义协议）
            if link.startswith("jin10://"):
                link = "https://www.jin10.com/"
            if not title_clean.strip():
                continue
            event_id = str(r["canonical_id"] or "")
            event_version = max(0, int(r["canonical_version"] or 0))
            # SQL representatives already bind scoring to its semantic owner
            # and source/time/link to the freshest copy before source quotas.
            source = str(feed_cfg.get("name") or "").strip() or _source_name_from_url(row_feed_url)
            clean.append(_cache_card_entry(
                r, title=title_clean, raw_title=raw_title, link=link,
                event_id=event_id, event_version=event_version,
                feed_url=row_feed_url, source=source,
            ))
        return attach_score_contract_labels(clean, cfg)
    except Exception as exc:
        if strict:
            raise
        # Keep the historical fail-neutral return, but make the failure
        # observable without titles/URLs (exception type only).
        logger.warning("Realtime DB load failed: %s", type(exc).__name__)
        return []
    finally:
        if conn is not None:
            conn.close()


def _before_fallback(entries):
    # Always preserve a nonempty baseline's lead, even on a quiet day.
    return next((i for i, e in enumerate(entries) if i and
                 e["_realtime_section"].startswith("fallback_")), len(entries))


def build_news_source(
    *, feed_url: str | None = None, min_score: float | None = None, strict: bool = True,
) -> dict:
    """Prepare news entries and counts. By default a failed load preserves the last snapshot."""
    if min_score is not None:
        if not isinstance(min_score, (int, float)) or not 0.0 <= min_score <= 10.0:
            raise ValueError("min_score must be a finite number from 0 through 10")
    cfg = load_config()
    if feed_url and not _enabled_feed_config(cfg, feed_url):
        return {"entries": [], "fresh_count": 0, "fallback_count": 0}

    db_entries = _load_from_db(
        limit=30, min_score=min_score, feed_url=feed_url, cfg=cfg, strict=strict,
    )

    from db.database import get_feed_thresholds

    candidates = []
    for entry in db_entries:
        if _is_realtime_card_noise(entry):
            continue
        if not _entry_matches_public_contract(entry, cfg):
            continue
        if not _enabled_feed_config(cfg, entry.get("feed_url", "")):
            continue
        threshold = (
            float(min_score)
            if min_score is not None
            else get_feed_thresholds(cfg, entry.get("feed_url", ""))["aggregation"]
        )
        if _entry_importance(entry) < threshold:
            continue
        title = _preferred_card_title(
            entry.get("raw_title", ""), entry.get("title", "")
        )
        if not title:
            continue
        candidates.append({
            **entry, "title": title, "_selection_threshold": threshold,
            "_reading_title": entry.get("_reading_title") or preferred_news_title(
                entry.get("raw_title", ""), entry.get("title", "")
            ),
        })
    observations = [] if not feed_url and min_score is None else None
    selected, fresh_count, fallback_count = _select_balanced_cards(
        candidates,
        limit=REALTIME_CARD_LIMIT,
        max_per_source=None if feed_url else REALTIME_MAX_PER_SOURCE,
        observations=observations,
    )
    checks = []
    if observations is not None:
        from db.database import DB_PATH
        from services.publisher_review import extend_view, review_titles

        now = int(time.time())
        reviews = review_titles(DB_PATH, now, cfg, _enabled_feed_config, _entry_matches_public_contract)
        selected, extra = extend_view(
            selected, observations, reviews, now, bucket=_source_bucket,
            cap=REALTIME_MAX_PER_SOURCE, limit=REALTIME_CARD_LIMIT,
        )
        if extra:
            checks = [e for e in extra if e.get("_publisher_review")]
            start = _before_fallback(selected)
            selected[start:start] = [e for e in extra if not e.get("_publisher_review")]
            fallback_count = sum(e["_realtime_section"].startswith("fallback_") for e in selected)
            fresh_count = len(selected) + len(checks) - fallback_count
    # Dedupe may keep semantic fields from the highest-scored copy but delivery
    # metadata from the freshest publisher.  Rebind the explanation to that
    # final feed so the displayed source and source threshold cannot diverge.
    selected = [
        {
            **entry,
            "_selection_threshold": (
                min_score
                if min_score is not None
                else get_feed_thresholds(cfg, entry.get("feed_url", ""))["aggregation"]
            ),
        }
        for entry in selected
    ]
    selected = restore_reading_titles(selected, candidates)
    selected = attach_score_contract_labels(selected, cfg)
    from services.news_mentions import attach_title_mentions

    selected = attach_title_mentions(selected)
    prepared = _prepare_news_entries(selected)
    if checks:
        # Raw titles have no generated text, entity suggestions or trading references.
        start = _before_fallback(prepared)
        prepared[start:start] = checks
    return {
        "entries": prepared,
        "fresh_count": fresh_count,
        "fallback_count": fallback_count,
    }
