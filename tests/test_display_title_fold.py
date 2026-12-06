"""Prove display-only title folding (Phase 1 exact-normalized + Phase 2 guards)."""

from __future__ import annotations


from services.display_title_fold import (
    fold_briefing_rows,
    fold_event_stream_items,
    fold_possible_same_report_entries,
    has_denial_marker,
    headlines_possibly_same,
    normalize_display_headline,
    number_token_set,
)


WIND_COMMA = "我国海上风电装机容量突破5000万千瓦，占全球比重超过一半"
WIND_SPACE = "我国海上风电装机容量突破5000万千瓦 占全球比重超过一半"
WIND_HALF = "中国海上风电拿下全球半壁江山"
DEEPSEEK = "DeepSeek爆改成循环Transformer！4张GPU就能循环8轮"
OPENAI_A = "AI攻破密码？OpenAI、Anthropic齐发警告"
OPENAI_B = (
    "OpenAI和Anthropic罕见联合确认“攻破密码学底层，研究成果已封存”，"
    "给出“后量子转移”6个月大限"
)
OPENAI_C = "Anthropic和OpenAI将把后量子密码技术迁移提前至2027年上半年"
SHORT_DRAMA_A = "微短剧强监管落地 红果清理“重生”“甜宠”“穿越”等分类标签"
SHORT_DRAMA_B = "微短剧强监管落地，红果清理“重生”“甜宠”“穿越”等分类标签"
AIRSHOW_A = "珠海航展明天开幕 近50个国家和地区超3000件装备参展"
AIRSHOW_B = "珠海航展明天开幕，近50个国家和地区超3000件装备参展"


def test_normalize_folds_comma_space_wind_pair():
    assert normalize_display_headline(WIND_COMMA) == normalize_display_headline(WIND_SPACE)
    assert normalize_display_headline(WIND_COMMA) != normalize_display_headline(WIND_HALF)


def test_normalize_keeps_number_and_percent_distinctions():
    assert normalize_display_headline("增长1.5%") != normalize_display_headline("增长15%")
    assert number_token_set("突破5000万千瓦") != number_token_set("突破6000万千瓦")
    assert normalize_display_headline("突破5000万千瓦") != normalize_display_headline(
        "突破6000万千瓦"
    )


def test_phase1_stream_fold_collapses_wind_and_fills_limit():
    items = [
        {"event_id": "a", "title": WIND_COMMA, "priority": 8.0, "occurred_at": 200},
        {"event_id": "b", "title": WIND_SPACE, "priority": 7.9, "occurred_at": 199},
        {"event_id": "c", "title": "比亚迪巴西工厂员工规模突破1万人", "priority": 7.5, "occurred_at": 198},
        {"event_id": "d", "title": "安利股份：公司与苹果合作深化", "priority": 7.0, "occurred_at": 197},
        {"event_id": "e", "title": SHORT_DRAMA_A, "priority": 6.5, "occurred_at": 196},
        {"event_id": "f", "title": SHORT_DRAMA_B, "priority": 6.4, "occurred_at": 195},
        {"event_id": "g", "title": AIRSHOW_A, "priority": 6.3, "occurred_at": 194},
        {"event_id": "h", "title": AIRSHOW_B, "priority": 6.2, "occurred_at": 193},
        {"event_id": "i", "title": "独立事件填充位", "priority": 6.1, "occurred_at": 192},
    ]
    folded = fold_event_stream_items(items, limit=5)
    titles = [row["title"] for row in folded]
    assert titles[0] == WIND_COMMA
    assert WIND_SPACE not in titles
    assert SHORT_DRAMA_B not in titles
    assert AIRSHOW_B not in titles
    assert len(folded) == 5
    assert folded[0]["display_copy_count"] == 2
    # Limit is filled with unique normalized titles, not raw rows with twins.
    keys = [normalize_display_headline(t) for t in titles]
    assert len(keys) == len(set(keys))


def test_phase1_glance_exact_duplicate_deepseek_folds():
    rows = [
        ("https://a", DEEPSEEK, DEEPSEEK, 8.5, "AI", "", "s1", 100),
        ("https://b", DEEPSEEK, DEEPSEEK, 8.4, "AI", "", "s2", 90),
        ("https://c", WIND_COMMA, WIND_COMMA, 8.0, "能源", "", "s3", 80),
        ("https://d", WIND_SPACE, WIND_SPACE, 7.9, "能源", "", "s4", 70),
        ("https://e", "其他独立情报", "其他独立情报", 7.0, "其他", "", "s5", 60),
    ]
    folded = fold_briefing_rows(rows, limit=3)
    titles = [row[2] for row in folded]
    assert titles.count(DEEPSEEK) == 1
    assert WIND_SPACE not in titles
    assert len(folded) == 3
    assert "其他独立情报" in titles


def test_phase2_guards_denial_vs_original():
    original = "甲公司获得大额订单"
    denial = "甲公司否认获得大额订单"
    assert has_denial_marker(denial)
    assert not has_denial_marker(original)
    assert not headlines_possibly_same(original, denial)


def test_phase2_guards_subsidiary_vs_parent_and_region():
    assert not headlines_possibly_same("甲子公司中标项目", "甲母公司中标项目")
    assert not headlines_possibly_same("华东市场需求上升", "华南市场需求上升")


def test_phase2_real_2026_12_06_examples_stay_apart_under_conservative_rules():
    """Do not weaken rules to force a green merge for different wording."""
    # OpenAI / Anthropic trio: different wording and different number tokens.
    assert not headlines_possibly_same(OPENAI_A, OPENAI_B)
    assert not headlines_possibly_same(OPENAI_A, OPENAI_C)
    assert not headlines_possibly_same(OPENAI_B, OPENAI_C)
    # Wind wording variants that are not punctuation-only.
    assert not headlines_possibly_same(WIND_COMMA, WIND_HALF)
    assert not headlines_possibly_same(WIND_SPACE, WIND_HALF)


def test_phase2_report_fold_does_not_force_openai_or_wind_wording_merges():
    entries = [
        {"event_id": "1", "title": OPENAI_A, "priority": 9.0, "latest_at": 3, "sources": [], "merged_group_count": 1, "report_count": 1},
        {"event_id": "2", "title": OPENAI_B, "priority": 9.0, "latest_at": 2, "sources": [], "merged_group_count": 1, "report_count": 1},
        {"event_id": "3", "title": OPENAI_C, "priority": 8.5, "latest_at": 1, "sources": [], "merged_group_count": 1, "report_count": 1},
        {"event_id": "4", "title": WIND_COMMA, "priority": 8.0, "latest_at": 5, "sources": [], "merged_group_count": 1, "report_count": 1},
        {"event_id": "5", "title": WIND_HALF, "priority": 7.5, "latest_at": 4, "sources": [], "merged_group_count": 1, "report_count": 1},
        # Exact-normalized twins are Phase-1 work; Phase-2 must not collapse them
        # via mutable current titles either.
        {"event_id": "6", "title": WIND_SPACE, "priority": 7.4, "latest_at": 4, "sources": [], "merged_group_count": 1, "report_count": 1},
    ]
    folded, n = fold_possible_same_report_entries(entries)
    titles = [row["title"] for row in folded]
    assert OPENAI_A in titles and OPENAI_B in titles and OPENAI_C in titles
    assert WIND_HALF in titles
    assert WIND_COMMA in titles and WIND_SPACE in titles
    assert n == 0


def test_phase2_positive_near_paraphrase_can_group():
    left = "甲公司宣布启动股份回购计划扩大规模"
    right = "甲公司宣布启动股份回购计划扩张规模"
    assert headlines_possibly_same(left, right)
    folded, n = fold_possible_same_report_entries([
        {"event_id": "a", "title": left, "priority": 8.0, "latest_at": 2, "sources": [{"url": "https://a"}], "merged_group_count": 1, "report_count": 1},
        {"event_id": "b", "title": right, "priority": 7.5, "latest_at": 1, "sources": [{"url": "https://b"}], "merged_group_count": 1, "report_count": 1},
    ])
    assert n == 1
    assert len(folded) == 1
    assert folded[0]["title"] == left
    assert right in folded[0]["possible_same_titles"]
    assert folded[0]["possible_same_note"]


def test_daily_normalize_alias_matches_shared():
    from services import event_daily_report as daily

    assert daily._normalize_headline(WIND_COMMA) == normalize_display_headline(WIND_COMMA)
    assert daily._normalize_headline(WIND_COMMA) == daily._normalize_headline(WIND_SPACE)
