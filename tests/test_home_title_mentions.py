"""Company mentions are bound to selected source titles and kept private."""

from copy import deepcopy

import pytest

import db.database as database
from news_projection_support import project_item, project_news
from services.news_mentions import attach_title_mentions
from test_home_news_reading import NOW, _entry, _source


def _result(title, name="示例药业", *, status="ok", reason="matched"):
    mentions = [{
        "security_id": "SSE:688001", "name": name,
        "ticker": "688001", "exchange": "SSE",
    }] if name else []
    return {"raw_title": title, "status": status, "reason": reason, "mentions": mentions}


def _stub_lookup(monkeypatch, lookup):
    monkeypatch.setattr(database, "get_direct_equity_mentions_batch", lookup)


@pytest.mark.parametrize("title", ["示例药业：子公司收到监管通知", "示例药业披露创新药研发进展"])
def test_direct_company_stays_bound_to_title_and_projection_has_no_lookup(monkeypatch, title):
    entries = [_entry(title)]
    before = deepcopy(entries)
    _stub_lookup(monkeypatch, lambda titles: [_result(t) for t in titles])
    [prepared] = attach_title_mentions(entries)

    def forbidden(_titles):
        pytest.fail("Projection must not read the master")

    _stub_lookup(monkeypatch, forbidden)
    assert prepared["_title_equity_mentions"] == _result(title)
    item = project_item(prepared)
    assert entries == before
    assert item["title"] == title
    assert "_title_equity_mentions" not in item
    assert "688001" not in str(item)


@pytest.mark.parametrize("reason", ["missing_title", "master_unavailable", "ambiguous", "no_match"])
def test_empty_result_preserves_its_reason(monkeypatch, reason):
    title = "" if reason == "missing_title" else "示例药业收到通知"
    status = "ok" if reason in ("ambiguous", "no_match") else "unavailable"
    _stub_lookup(monkeypatch, lambda titles: [_result(t, "", status=status, reason=reason) for t in titles])
    entry = _entry("示例药业的展示标题", raw_title=title, _reading_title="示例药业展示用全文")
    [prepared] = attach_title_mentions([entry])
    assert prepared["_title_equity_mentions"] == _result(title, "", status=status, reason=reason)
    assert project_item(prepared)["title"] == entry["_reading_title"]


def test_stale_result_is_rejected_without_hiding_current_news(monkeypatch):
    stale = _result("示例药业收到通知")
    _stub_lookup(monkeypatch, lambda _titles: [stale])
    [prepared] = attach_title_mentions([_entry("另一公司收到通知", _title_equity_mentions=stale)])
    assert prepared["_title_equity_mentions"]["status"] == "unavailable"
    assert prepared["_title_equity_mentions"]["mentions"] == []
    assert project_item(prepared)["title"] == "另一公司收到通知"


def test_batch_failure_keeps_all_cards_and_does_not_expose_exception(monkeypatch):
    def broken(_titles):
        raise RuntimeError("private-database-path-and-secret")

    _stub_lookup(monkeypatch, broken)
    entries = [_entry("新闻一"), _entry("创新药新闻二", link="https://news.example/two")]
    source = _source(monkeypatch, entries)
    assert [e["_title_equity_mentions"]["reason"] for e in source["entries"]] == [
        "master_unavailable", "master_unavailable",
    ]
    items = project_news(source)["items"]
    assert {item["title"] for item in items} == {"新闻一", "创新药新闻二"}
    assert "private-database-path-and-secret" not in str(items)


def test_only_final_selected_raw_titles_are_batched_after_dedupe(monkeypatch):
    prefix = "公司发布通知并详细说明相关事项的最新进展，" * 5
    older, newer = prefix + "甲公司收到通知", prefix + "乙公司收到通知"
    entries = [
        _entry(older, score=7.5, importance_score=7.5, time=NOW - 10,
               _title_equity_mentions=_result(older, "甲公司")),
        _entry(newer, score=8.8, importance_score=8.8, time=NOW - 60,
               source="另一来源", feed_url="https://feed.example/b",
               link="https://news.example/second"),
        _entry(newer, score=8.6, importance_score=8.6, time=NOW - 120,
               source="另一来源", feed_url="https://feed.example/b",
               link="https://news.example/reprint"),
        _entry("未选入的旧新闻", time=NOW - 49 * 3600),
    ]
    batches = []

    def lookup(titles):
        batches.append(titles)
        return [_result(t, "乙公司" if t == newer else "甲公司") for t in titles]

    _stub_lookup(monkeypatch, lookup)
    source = _source(monkeypatch, entries)
    assert batches == [[newer, older]]
    first, second = source["entries"]
    assert first["_title_equity_mentions"] == _result(newer, "乙公司")
    assert second["_title_equity_mentions"] == _result(older, "甲公司")
    assert first["duplicate_count"] == 2
    assert [item["title"] for item in project_news(source)["items"]] == [newer, older]


def test_source_only_input_and_batch_result_order_are_enforced(monkeypatch):
    entries = [_entry("包装标题：示例药业", raw_title="", logic="示例药业业绩增长"),
               _entry("展示标题", raw_title="原始标题", _reading_title="另一个公司展示全文")]
    captured = []

    def misordered(titles):
        captured.extend(titles)
        return [_result(t) for t in reversed(titles)]

    _stub_lookup(monkeypatch, misordered)
    prepared = attach_title_mentions(entries)
    assert captured == ["", "原始标题"]
    assert all(e["_title_equity_mentions"]["status"] == "unavailable" for e in prepared)
    assert all(not e["_title_equity_mentions"]["mentions"] for e in prepared)


def test_names_and_internal_scores_are_not_projected(monkeypatch):
    title = "测试公司收到通知"
    result = _result(title, '<svg/onload=alert(1)>')
    result["mentions"][0].update(confidence=0.96, relevance=10.0)
    _stub_lookup(monkeypatch, lambda _titles: [result])
    [prepared] = attach_title_mentions([_entry(title)])
    item = project_item(prepared)
    assert "_title_equity_mentions" not in item
    assert "<svg" not in str(item)
    assert "0.96" not in str(item) and "10.0" not in str(item)


def test_empty_batch_does_not_read_master(monkeypatch):
    def forbidden(_titles):
        pytest.fail("An empty card batch must not query securities")

    _stub_lookup(monkeypatch, forbidden)
    assert attach_title_mentions([]) == []
