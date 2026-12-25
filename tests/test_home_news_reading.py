"""Synthetic coverage for the homepage's news projection."""

from copy import deepcopy
import sqlite3

import pytest

import sse_engine
from news_projection_support import project_item, project_news
from services.home_projection import HomeProjectionError
from services.news_reading import restore_reading_titles


NOW = 2_000_000_000
LONG_TITLE = "央行公布结构性工具的实施安排，" + "明确申请流程和执行范围，" * 10 + "并说明下一阶段安排。"


def _entry(title=LONG_TITLE, **fields):
    return {
        "title": title, "raw_title": title, "score": 8.8,
        "importance_score": 8.8, "direction": "看多",
        "link": "https://news.example/article", "source": "测试来源",
        "feed_url": "https://feed.example/a", "time": NOW - 60,
        "_selection_threshold": 7.2, "_realtime_section": "fresh_strong",
        **fields,
    }


def _source(monkeypatch, entries):
    monkeypatch.setattr(sse_engine.time, "time", lambda: NOW)
    monkeypatch.setattr(sse_engine, "load_config", lambda: {
        "threshold": {"pass": 7},
        "feeds": [
            {"name": name, "url": f"https://feed.example/{suffix}", "enabled": True}
            for suffix, name in (("a", "测试来源"), ("b", "另一来源"), ("c", "回看来源"))
        ],
    })
    monkeypatch.setattr(sse_engine, "_load_from_db", lambda **_kwargs: deepcopy(entries))
    return sse_engine.build_news_source()


@pytest.mark.parametrize("link", ["javascript:alert(1)", "data:text/html,test", "//evil.example/x"])
def test_news_rejects_non_public_article_urls(link):
    with pytest.raises(HomeProjectionError, match="news.url"):
        project_item(_entry(link=link))


def test_news_projection_preserves_dedupe_counts_time_windows_and_full_titles(monkeypatch):
    entries = [
        _entry(),
        _entry(score=8.0, importance_score=8.0, time=NOW - 10,
               link="https://news.example/fresh-copy", source="另一来源", feed_url="https://feed.example/b"),
        _entry("回看新闻", score=7.2, importance_score=7.2, time=NOW - 13 * 3600,
               link="https://news.example/fallback", source="回看来源", feed_url="https://feed.example/c"),
        _entry("超过时间窗", time=NOW - 48 * 3600 - 1),
    ]
    before = deepcopy(entries)
    news = project_news(_source(monkeypatch, entries))

    assert entries == before
    assert news["fresh_count"] == news["fallback_count"] == 1
    fresh, older = news["items"]
    assert fresh["title"] == LONG_TITLE
    assert fresh["url"] == "https://news.example/fresh-copy"
    assert fresh["importance_score"] == 8.8
    assert fresh["source"] == "另一来源"
    assert older["title"] == "回看新闻"
    assert older["url"] == "https://news.example/fallback"
    assert older["importance_score"] == 7.2
    assert older["source"] == "回看来源"


@pytest.mark.parametrize("entries", [[], [_entry("&lt;span&gt;&lt;/span&gt;")]])
def test_news_without_usable_titles_has_no_items_or_counts(monkeypatch, entries):
    assert project_news(_source(monkeypatch, entries)) == {
        "fresh_count": 0, "fallback_count": 0, "items": [],
    }


def test_legacy_database_full_title_sidecar_does_not_change_selection_title(tmp_path, monkeypatch):
    path = tmp_path / "legacy-news.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE news_cache (link TEXT, title TEXT, score REAL, tag TEXT, "
                     "logic TEXT, created_at INTEGER, feed_url TEXT, direction TEXT)")
        conn.execute("INSERT INTO news_cache VALUES (?, ?, 8.8, '', '', ?, ?, '中性')",
                     ("https://news.example/legacy", LONG_TITLE, NOW, "https://feed.example/a"))
    import db.database as database

    monkeypatch.setattr(database, "DB_PATH", str(path))
    monkeypatch.setattr(sse_engine.time, "time", lambda: NOW)
    cfg = {"threshold": {"pass": 7}, "feeds": [{"name": "测试来源", "url": "https://feed.example/a"}]}
    entries = sse_engine._load_from_db(cfg=cfg)

    assert len(entries) == 1
    assert entries[0]["title"] == sse_engine._preferred_card_title("", LONG_TITLE)
    assert entries[0]["raw_title"] == ""
    monkeypatch.setattr(sse_engine, "load_config", lambda: cfg)
    [item] = project_news(sse_engine.build_news_source())["items"]
    assert item["title"] == LONG_TITLE


def test_legacy_long_titles_with_different_updates_keep_their_own_links_and_scores(monkeypatch):
    prefix = "企业发布投资计划并详细说明项目的建设和实施范围，" * 8
    low_title, high_title = prefix + "原先方案。", prefix + "更新方案。"
    entries = [
        _entry(low_title, raw_title="", score=7.5, importance_score=7.5, event_id="",
               time=NOW - 10, link="https://news.example/fresh-copy"),
        _entry(high_title, raw_title="", score=8.8, importance_score=8.8, event_id="",
               time=NOW - 60, source="另一来源", feed_url="https://feed.example/b"),
    ]
    items = project_news(_source(monkeypatch, entries))["items"]

    assert [(item["title"], item["url"], item["importance_score"]) for item in items] == [
        (high_title, "https://news.example/article", 8.8),
        (low_title, "https://news.example/fresh-copy", 7.5),
    ]


@pytest.mark.parametrize("raw_title", ["", "明确的原始标题"])
def test_ambiguous_full_title_owner_falls_back_to_selected_source_text(raw_title):
    selected = _entry("已有短标题…", raw_title=raw_title, event_id="", time=NOW)
    candidates = [
        {**selected, "_reading_title": "已有短标题的甲版延续", "link": "https://news.example/a"},
        {**selected, "_reading_title": "已有短标题的乙版延续", "link": "https://news.example/b"},
    ]
    before = deepcopy((selected, candidates))
    restored = restore_reading_titles([selected], candidates)

    assert (selected, candidates) == before
    assert restored[0]["_reading_title"] == (raw_title or "已有短标题…")
    assert {key: value for key, value in restored[0].items() if key != "_reading_title"} == selected


@pytest.mark.parametrize("timestamp", ["broken", float("inf"), None])
def test_bad_owner_timestamps_do_not_break_presentation(timestamp):
    selected = _entry("既有标题", raw_title="原始标题", created_at=timestamp)
    candidates = [{**selected, "_reading_title": "原始标题"}]
    assert restore_reading_titles([selected], candidates)[0]["_reading_title"] == "原始标题"


def test_unresolved_event_ids_do_not_borrow_full_titles_from_other_links():
    selected = _entry("既有标题", raw_title="")
    candidates = [{**selected, "event_id": "missing-event", "link": "https://news.example/other",
                   "_reading_title": "另一条新闻的完整标题"}]
    assert restore_reading_titles([selected], candidates)[0]["_reading_title"] == "既有标题"


def test_briefing_article_row_maps_first_seen_and_uses_it_for_display():
    from services import briefing

    row = (
        "https://example.test/a", "Title", "Title", 8.0, "政策", "logic",
        "summary", 1795838400 - 4 * 3600, "https://example.test/feed",
        "中性", "", 0, 1795838400,
    )
    article = briefing._briefing_article_from_row(row)
    assert article["created_at"] == 1795838400 - 4 * 3600
    assert article["first_seen_at"] == 1795838400
    assert briefing._article_ingest_timestamp(article) == 1795838400


def test_article_time_label_handles_missing_and_invalid_stamps():
    from services import briefing

    assert briefing._article_time_label({}) == ""
    assert briefing._article_time_label({"first_seen_at": "bad"}) == ""
    assert briefing._article_time_label({"created_at": 1795838400}) == "11-28 12:00"
    legacy = (
        "l", "t", "t", 8, "tag", "logic", "summary", 1795838400,
        "feed", "中性", "", 0,
    )
    assert briefing._briefing_article_from_row(legacy)["first_seen_at"] == 0


def test_briefing_articles_from_rows_uses_first_seen_for_display():
    from services import briefing

    row = (
        "l", "t", "t", 8, "tag", "logic", "summary", 1795838400 - 4 * 3600,
        "feed", "中性", "", 0, 1795838400,
    )
    [article] = briefing.articles_from_rows([row])
    assert article["time"] == "11-28 12:00"
