from copy import deepcopy
from datetime import datetime

import pytest

from core.asset_mapping import map_article_to_assets
from news_projection_support import project_item
from services.home_projection import HomeProjectionError
from sse_engine import _prepare_news_entries


INNOVATIVE_DRUG_TITLE = "中报窗口期机构密集调研，创新药步入业绩与国际化兑现期"
SOURCE_URL = "https://www.36kr.com/newsflashes/3934380360432776"
INNOVATIVE_DRUG_BACKGROUND = (
    "研发、临床和国际化兑现信号可能改善创新药产业链的业绩预期与风险偏好"
)
AI_STOCK_EXAMPLES = "中际旭创、新易盛、工业富联、浪潮信息、寒武纪"


def _ai_capacity_entry() -> dict:
    entry = _polluted_innovative_drug_entry()
    entry.update({
        "title": "AI算力订单增长带动服务器和光模块需求",
        "raw_title": "AI算力订单增长带动服务器和光模块需求",
        "link": "https://news.example/ai-capacity",
    })
    return entry


def _unmatched_entry() -> dict:
    entry = _polluted_innovative_drug_entry()
    entry.update({
        "title": "普通公司发布例行公告",
        "raw_title": "普通公司发布例行公告",
        "link": "https://news.example/routine-update",
    })
    return entry


def _polluted_innovative_drug_entry() -> dict:
    return {
        "title": (
            "[⭐8.5 📈 AI算力] "
            f"{INNOVATIVE_DRUG_TITLE} 💡算力需求扩张利好产业链"
        ),
        "raw_title": INNOVATIVE_DRUG_TITLE,
        "link": SOURCE_URL,
        "score": 8.5,
        "importance_score": 8.5,
        "direction": "看多",
        "tag": "AI算力",
        "logic": "算力需求扩张利好产业链",
        "assets": "成长风格、纳指映射",
        "sectors": "CPO、服务器、光模块、AI应用、半导体",
        "stocks": "中际旭创、新易盛、工业富联、浪潮信息、寒武纪",
        "score_reason": "产业趋势或订单变化可能提升成长股风险偏好",
        "watch": "观察订单兑现、业绩指引、海外龙头和成交额是否共振",
        "time": 2_000_000_000,
        "source": "36氪快讯",
        "feed_url": "http://rsshub:1200/36kr/newsflashes",
        "_selection_threshold": 7.5,
        "_realtime_section": "fresh_strong",
    }


def test_trusted_title_maps_innovative_drug_before_polluted_model_fields():
    mapping = map_article_to_assets(
        _polluted_innovative_drug_entry(),
        trusted_only=True,
    )

    assert mapping["mapped_theme"] == "创新药"
    assert "医药成长" in mapping["asset_classes"]
    assert "创新药" in mapping["sectors"]
    assert "CPO" not in mapping["sectors"]
    assert "中际旭创" not in mapping["stocks"]


def test_trusted_mapping_ignores_model_wrapped_title_when_raw_title_exists():
    entry = _polluted_innovative_drug_entry()
    entry["title"] = "[⭐8.5 📈 AI算力] 普通公司公告 💡GPU需求扩张"

    mapping = map_article_to_assets(entry, trusted_only=True)

    assert mapping["mapped_theme"] == "创新药"
    assert "CPO" not in mapping["sectors"]


@pytest.mark.parametrize(
    "title",
    [
        "生物医药公司高管辞职",
        "某医疗器械产品获FDA批准",
        "医疗服务公司披露常规临床数据",
        "公司仿制药药品获批",
        "连锁新药店开业",
        "连锁企业新药房开店",
    ],
)
def test_weak_medical_terms_do_not_create_innovative_drug_mapping(title):
    entry = _polluted_innovative_drug_entry()
    entry["title"] = title
    entry["raw_title"] = title

    mapping = map_article_to_assets(entry, trusted_only=True)

    assert mapping["mapped_theme"] != "创新药"
    assert mapping["mapping_confidence"] == 0.0


@pytest.mark.parametrize(
    "title",
    [
        "Retail sales growth slows",
        "Thailand raises rates",
        "Company said results improved",
    ],
)
def test_ascii_words_containing_ai_do_not_trigger_ai_mapping(title):
    entry = _polluted_innovative_drug_entry()
    entry["title"] = title
    entry["raw_title"] = title

    mapping = map_article_to_assets(entry, trusted_only=True)

    assert mapping["mapped_theme"] != "AI算力"
    assert mapping["mapping_confidence"] == 0.0


def test_explicit_openai_entity_can_trigger_ai_mapping():
    entry = _polluted_innovative_drug_entry()
    entry["title"] = "OpenAI扩大模型训练基础设施投入"
    entry["raw_title"] = entry["title"]

    mapping = map_article_to_assets(entry, trusted_only=True)

    assert mapping["mapped_theme"] == "AI算力"


def test_explicit_class_one_new_drug_can_trigger_innovative_drug_mapping():
    entry = _polluted_innovative_drug_entry()
    entry["title"] = "国产1类新药获批上市"
    entry["raw_title"] = entry["title"]

    mapping = map_article_to_assets(entry, trusted_only=True)

    assert mapping["mapped_theme"] == "创新药"



@pytest.mark.parametrize("tag", ["AI算力", "创新药"])
def test_trusted_preparation_recomputes_theme_from_raw_title_without_reusing_model_logic(tag):
    entry = _polluted_innovative_drug_entry()
    entry["tag"] = tag
    [prepared] = _prepare_news_entries([entry])
    assert prepared["mapped_theme"] == "创新药"
    assert prepared["assets"] == "医药成长、创新药产业链、港股生物科技"
    assert prepared["sectors"] == "创新药、生物制品、CXO、医疗研发服务"
    assert "中际旭创" not in prepared["stocks"]
    assert prepared["score_reason"] == INNOVATIVE_DRUG_BACKGROUND
    assert prepared["watch"] == "观察中报业绩、临床进展、授权出海交易、海外审批和医保放量是否兑现"

    item = project_item(prepared)
    assert item["title"] == INNOVATIVE_DRUG_TITLE
    assert item["url"] == SOURCE_URL
    assert item["reason"] == "强信号 · 统一强信号 ≥8.5"
    assert {"logic", "tag", "score_reason", "stocks", "assets", "sectors", "watch"}.isdisjoint(item)
    for value in ("AI算力", "CPO", "中际旭创", entry["logic"], entry["score_reason"], entry["watch"]):
        assert value not in str(item)


def test_trusted_ai_mapping_keeps_stock_examples_out_of_public_news():
    [prepared] = _prepare_news_entries([_ai_capacity_entry()])
    assert prepared["mapped_theme"] == "AI算力"
    assert prepared["assets"] == "成长风格、纳指映射"
    assert prepared["sectors"] == "CPO、服务器、光模块、AI应用、半导体"
    assert prepared["stocks"] == AI_STOCK_EXAMPLES
    item = project_item(prepared)
    assert item["title"] == prepared["raw_title"]
    assert "中际旭创" not in str(item)


@pytest.mark.parametrize("title", ["普通公司发布例行公告", "美国财政部官员出席例行活动"])
def test_zero_confidence_titles_do_not_reuse_model_mapping(title):
    entry = _unmatched_entry()
    entry.update(title=title, raw_title=title)
    [prepared] = _prepare_news_entries([entry])
    assert prepared["mapping_confidence"] == 0.0
    assert "中际旭创" not in prepared["stocks"]
    item = project_item(prepared)
    assert item["title"] == title
    assert "海外宏观政策" not in str(item)
    assert "AI算力" not in str(item)
    assert "算力需求扩张利好产业链" not in str(item)


@pytest.mark.parametrize("direction", ["看多", "看空", "中性"])
def test_news_projection_preserves_score_direction_selection_and_input(direction):
    entry = _polluted_innovative_drug_entry()
    entry["direction"] = direction
    before = deepcopy(entry)
    [prepared] = _prepare_news_entries([entry])
    item = project_item(prepared)
    assert entry == before
    assert item["importance_score"] == 8.5
    assert item["direction"] == direction
    assert item["section"] == "fresh_strong"
    assert item["reason"] == "强信号 · 统一强信号 ≥8.5"
    assert "保守处理说明" not in item["uncertainty"]


@pytest.mark.parametrize("stamp", [
    "2026-09-18T00:00:00+08:00", "2026-09-17T23:59:00+08:00", "2026-09-16T15:35:00+08:00",
])
def test_first_seen_preserves_ingest_date_and_offset(stamp):
    entry = _polluted_innovative_drug_entry()
    entry["time"] = int(datetime.fromisoformat(stamp).timestamp())
    entry["created_at"] = entry["time"] - 3600
    assert project_item(entry)["first_seen_at"] == stamp


@pytest.mark.parametrize("stamp", [0, None, "created", -1, float("inf")])
def test_news_rejects_missing_or_invalid_ingest_time(stamp):
    entry = _polluted_innovative_drug_entry()
    entry["time"] = stamp
    with pytest.raises(HomeProjectionError, match="news.first_seen_at"):
        project_item(entry)


def test_cache_card_entry_labels_first_sighting_not_publish_time():
    from sse_engine import _cache_card_entry

    row = {
        "title": "t", "score": 8.0, "direction": "中性", "tag": "政策",
        "logic": "l", "created_at": 100, "first_seen_at": 200,
        "score_path": "llm", "strategy_version": "v",
        "safe_neutral_reason": "", "display_score_strategy_version": "v",
        "display_direction_strategy_version": "v",
        "display_logic_strategy_version": "v",
    }
    entry = _cache_card_entry(
        row, title="t", raw_title="t", link="l", event_id="",
        event_version=0, feed_url="f", source="s",
    )
    assert entry["time"] == 200

    row["first_seen_at"] = 0
    assert _cache_card_entry(
        row, title="t", raw_title="t", link="l", event_id="",
        event_version=0, feed_url="f", source="s",
    )["time"] == 100
