"""A missing detail must not suppress a relevant article, even on an old replica."""
import sqlite3
import time

import pytest

from core.relevance import is_explicitly_irrelevant
from services import intelligence_query
from services.news_reading import render_evidence_context


@pytest.mark.parametrize("tag,logic,expected", [
    ("不 相 关", "市场动态", True),
    ("宏观", "普通生活新闻，与 A 股 无关。", True),
    ("宏观", "本条消息与市场无关", True),
    ("其他", "不具备 A 股相关性", True),
    ("半导体", "公司中标芯片订单，暂无相关金额披露", False),
    ("半导体", "未提及A股，暂无相关公司公告", False),
    ("政策", "本条消息并非与A股无关", False),
    ("海外", "未提及A股", False),
    ("宏观", "业绩增长与市场无关，主要来自产品升级", False),
])
def test_only_an_explicit_verdict_disqualifies_a_story(tag, logic, expected):
    assert is_explicitly_irrelevant(tag, logic) is expected


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("view", ["feed_preview", "high_score"])
def test_relevance_applies_before_candidate_limit_on_current_and_legacy_storage(monkeypatch, legacy, view):
    conn = sqlite3.connect(":memory:")
    try:
        path = "" if legacy else ", score_path TEXT DEFAULT 'llm'"
        conn.execute(
            "CREATE TABLE news_cache (link TEXT, title TEXT, raw_title TEXT, score REAL, "
            "tag TEXT, logic TEXT, summary TEXT, created_at INTEGER, feed_url TEXT, "
            f"direction TEXT{path})"
        )
        now = int(time.time())
        conn.executemany(
            "INSERT INTO news_cache (link, title, score, tag, logic, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            [("excluded", "生活新闻", 10, "新闻", "与 A 股无关", now),
             ("valid", "公司中标芯片订单", 9, "半导体", "暂无相关金额披露", now - 1)],
        )
        conn.commit()
        conn.execute("PRAGMA query_only=ON")
        monkeypatch.setattr(intelligence_query, "locked_read_connection", lambda: conn)
        items = intelligence_query.query_intelligence_items({}, view=view, limit=1, candidate_multiplier=1)
        assert [item.link for item in items] == ["valid"]
    finally:
        conn.close()


@pytest.mark.parametrize("path,label", [
    ("insufficient_input", "信息不足（0分）"), ("stage2_insufficient_input", "信息不足（0分）"),
    ("market_flash_rule", "行情规则（3分）"), ("stage2_market_flash_rule", "行情规则（3分）"),
])
def test_historical_evidence_has_its_own_label(path, label):
    html = render_evidence_context({"score_path": path})
    assert f"缓存处理路径：{label}" in html
