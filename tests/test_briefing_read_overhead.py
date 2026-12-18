"""Behavior-preserving read-path optimizations for Briefing and report folding."""
import copy
import json
import sqlite3

import pytest
from flask import Flask

from routes import dashboard_routes
from services import briefing
from services import event_daily_report as daily


def _cfg(enabled=True):
    return {
        "briefing_assembly": {"enabled": enabled},
        "scoring_strategy_version": "synthetic-strategy-v1",
        "briefing_themes": [],
    }


def _app():
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.register_blueprint(dashboard_routes.dash_bp)
    return app


def _row(n=1):
    return (
        f"https://current.example/{n}", f"当前文章{n}", f"当前文章{n}", 8.0,
        "当前主题", "当前逻辑", "当前摘要", 1700000000 + n,
        "https://feed.example/rss", "中性",
    )


def _articles(n=1):
    return [{
        "link": f"https://current.example/{i}",
        "title": f"当前文章{i}",
        "raw_title": f"当前文章{i}",
        "score": 8.0,
        "tag": "当前主题",
        "logic": "当前逻辑",
        "summary": "当前摘要",
        "created_at": 1700000000 + i,
        "feed_url": "https://feed.example/rss",
        "direction": "中性",
    } for i in range(1, n + 1)]


def test_select_briefing_complete_cache_hit_skips_local_aggregation_and_row_mapping(monkeypatch):
    monkeypatch.setattr(briefing, "_cfg", lambda: _cfg())
    sentinel = {"themes": [], "overall_assessment": "cached-snapshot", "source": "llm"}
    monkeypatch.setattr(
        briefing, "local_briefing_from_articles",
        lambda *_a, **_kw: pytest.fail("cache hit must skip local aggregation"),
    )
    monkeypatch.setattr(
        briefing, "articles_from_rows",
        lambda _rows: pytest.fail("cache hit with a complete snapshot must not map rows"),
    )
    monkeypatch.setattr(briefing, "_get_cached_briefing_llm", lambda _name: sentinel)
    monkeypatch.setattr(
        briefing, "_queue_briefing_llm_refresh",
        lambda *_a, **_kw: pytest.fail("cache hit must not queue"),
    )
    result, state = briefing.select_briefing_result(
        [_row()], None, hours=24, min_score=None, limit=20, feed_url="", use_llm=True,
    )
    assert result is sentinel and state == "hit"


def test_select_briefing_miss_builds_local_once_and_queues(monkeypatch):
    monkeypatch.setattr(briefing, "_cfg", lambda: _cfg())
    calls = []
    articles = _articles()
    monkeypatch.setattr(briefing, "articles_from_rows", lambda rows: calls.append(("rows", rows)) or articles)
    monkeypatch.setattr(
        briefing, "local_briefing_from_articles",
        lambda value, *, hours, limit, cfg: calls.append(("local", value, hours, limit)) or {"local": value},
    )
    monkeypatch.setattr(briefing, "_get_cached_briefing_llm", lambda _name: None)
    monkeypatch.setattr(
        briefing, "_queue_briefing_llm_refresh",
        lambda hours, min_score, limit, feed_url, rows: calls.append(("queue", hours, limit)) or "stored",
    )
    result, state = briefing.select_briefing_result(
        [_row()], None, hours=24, min_score=6.0, limit=3, feed_url="", use_llm=True,
    )
    assert result == {"local": articles}
    assert state == "stored"
    assert [call[0] for call in calls] == ["rows", "local", "queue"]
    assert calls[1][1] is articles
    assert calls[1][2:] == (24, 3)


@pytest.mark.parametrize(("use_llm", "rows", "allowed", "state"), [
    (False, [_row()], True, "local"),
    (True, [], True, "empty"),
    (True, [_row()], False, "invalid-feed"),
])
def test_select_briefing_non_cache_paths_keep_local_fallback(monkeypatch, use_llm, rows, allowed, state):
    monkeypatch.setattr(briefing, "_cfg", lambda: _cfg())
    local_calls, cache_calls = [], []
    articles = _articles()
    monkeypatch.setattr(briefing, "articles_from_rows", lambda _rows: articles)
    monkeypatch.setattr(
        briefing, "local_briefing_from_articles",
        lambda value, **_kw: local_calls.append(value) or {"local": True},
    )
    monkeypatch.setattr(briefing, "_is_allowed_briefing_feed", lambda _url: allowed)
    monkeypatch.setattr(briefing, "_get_cached_briefing_llm", lambda _name: cache_calls.append("get"))
    monkeypatch.setattr(briefing, "_queue_briefing_llm_refresh", lambda *_a, **_kw: cache_calls.append("queue"))
    result, result_state = briefing.select_briefing_result(
        rows, None, hours=24, min_score=None, limit=20, feed_url="https://feed.example/rss" if not allowed else "",
        use_llm=use_llm,
    )
    assert result == {"local": True} and result_state == state
    assert local_calls == [articles]
    if state != "local":
        assert cache_calls == ([] if state in ("empty", "invalid-feed") else cache_calls)


def test_worker_cache_hit_skips_candidate_preparation(monkeypatch):
    monkeypatch.setattr(briefing, "_cfg", lambda: _cfg())
    monkeypatch.setattr(briefing, "_is_allowed_briefing_feed", lambda _url: True)
    rows = [_row()]
    monkeypatch.setattr(briefing, "get_briefing_articles", lambda **_kw: rows)
    monkeypatch.setattr(briefing, "_get_cached_briefing_llm", lambda _name: {"themes": []})
    monkeypatch.setattr(
        briefing, "articles_from_rows",
        lambda _rows: pytest.fail("worker cache hit must skip article conversion"),
    )
    monkeypatch.setattr(
        briefing, "_prepare_briefing_candidates",
        lambda *_a, **_kw: pytest.fail("worker cache hit must skip candidate preparation"),
    )
    monkeypatch.setattr(
        briefing, "aggregate_themes",
        lambda *_a, **_kw: pytest.fail("worker cache hit must skip model aggregation"),
    )
    monkeypatch.setattr(
        "services.shared_cache.set_shared_json",
        lambda *_a, **_kw: pytest.fail("worker cache hit must not overwrite cache"),
    )
    assert briefing._run_briefing_refresh_admitted({
        "cache_version": briefing._BRIEFING_CACHE_VERSION,
        "hours": 24, "min_score": None, "limit": 12, "feed_url": "",
    }) is True


def test_worker_rejects_stale_task_before_data_reads(monkeypatch):
    monkeypatch.setattr(briefing, "_cfg", lambda: _cfg())
    monkeypatch.setattr(
        briefing, "get_briefing_articles",
        lambda **_kw: pytest.fail("stale task must not query articles"),
    )
    assert briefing._run_briefing_refresh_admitted({"cache_version": 0, "hours": 24}) is True


def test_route_complete_cache_hit_skips_row_conversion_and_enrichment(monkeypatch):
    cfg = _cfg()
    cached = {
        "themes": [{
            "theme": "缓存主题", "evidence_article_ids": ["a1"],
            "articles": [{"briefing_article_id": "a1", "title": "工作线程文章A",
                          "link": "https://worker.example/a", "score": 9.1}],
        }],
        "articles": [{"briefing_article_id": "a1", "title": "工作线程文章A",
                      "link": "https://worker.example/a", "score": 9.1}],
        "article_count": 1, "candidate_count": 1, "overall_assessment": "缓存结果", "source": "llm",
    }
    captured = []
    monkeypatch.setattr(dashboard_routes, "_cfg", lambda: cfg)
    monkeypatch.setattr(briefing, "_cfg", lambda: cfg)
    monkeypatch.setattr(dashboard_routes, "check_api_key", lambda: True)
    monkeypatch.setattr(dashboard_routes, "attach_quant_market_context", lambda value: value)
    monkeypatch.setattr(briefing, "get_briefing_articles", lambda **_kw: [_row()])
    monkeypatch.setattr(briefing, "_get_cached_briefing_llm", lambda _name: copy.deepcopy(cached))
    monkeypatch.setattr(
        briefing, "_queue_briefing_llm_refresh",
        lambda *_a, **_kw: pytest.fail("cache hit must not queue"),
    )
    monkeypatch.setattr(
        briefing, "articles_from_rows",
        lambda _rows: pytest.fail("complete cache hit must not prepare fallback rows"),
    )
    monkeypatch.setattr(
        dashboard_routes, "enrich_article_analysis",
        lambda *_a, **_kw: pytest.fail("complete cache hit must not enrich fallback rows"),
    )
    monkeypatch.setattr(
        dashboard_routes,
        "_render_briefing_content",
        lambda aggregation, *_args: captured.append(copy.deepcopy(aggregation)) or (
            json.dumps(aggregation, ensure_ascii=False), "application/json"),
    )
    response = _app().test_client().get("/briefing?llm=true&format=json")
    assert response.status_code == 200
    assert captured[0]["articles"][0]["link"] == "https://worker.example/a"
    assert captured[0]["themes"][0]["evidence_article_ids"] == ["a1"]
    assert captured[0]["article_count"] == 1 and captured[0]["candidate_count"] == 1


@pytest.mark.parametrize("cached_fields", [
    {},
    {"article_count": 99},
])
def test_route_old_cache_fallback_fills_missing_fields_from_current_snapshot(monkeypatch, cached_fields):
    cfg = _cfg()
    cached = {"themes": [], "overall_assessment": "旧缓存格式", "source": "llm", **cached_fields}
    captured = []
    articles = _articles(2)
    monkeypatch.setattr(dashboard_routes, "_cfg", lambda: cfg)
    monkeypatch.setattr(briefing, "_cfg", lambda: cfg)
    monkeypatch.setattr(dashboard_routes, "check_api_key", lambda: True)
    monkeypatch.setattr(dashboard_routes, "attach_quant_market_context", lambda value: value)
    monkeypatch.setattr(briefing, "get_briefing_articles", lambda **_kw: [_row(1), _row(2)])
    monkeypatch.setattr(briefing, "_get_cached_briefing_llm", lambda _name: copy.deepcopy(cached))
    monkeypatch.setattr(briefing, "articles_from_rows", lambda _rows: articles)
    monkeypatch.setattr(dashboard_routes, "dedupe_articles", lambda values: values)
    monkeypatch.setattr(dashboard_routes, "enrich_article_analysis", lambda value, **_kw: value)
    monkeypatch.setattr(
        dashboard_routes,
        "_render_briefing_content",
        lambda aggregation, *_args: captured.append(copy.deepcopy(aggregation)) or (
            json.dumps(aggregation, ensure_ascii=False), "application/json"),
    )
    response = _app().test_client().get("/briefing?llm=true&format=json&limit=1")
    assert response.status_code == 200
    payload = captured[0]
    assert payload["overall_assessment"] == "旧缓存格式"
    assert payload["article_count"] == cached_fields.get("article_count", 1)
    assert payload["candidate_count"] == len(articles)
    assert [item["link"] for item in payload["articles"]] == ["https://current.example/1"]


def test_route_disabled_assembly_overwrites_with_current_snapshot(monkeypatch):
    cfg = _cfg(enabled=False)
    cached = {
        "themes": [], "overall_assessment": "旧缓存", "source": "llm",
        "article_count": 99, "candidate_count": 99,
        "articles": [{"link": "https://worker.example/old"}],
    }
    captured = []
    articles = _articles(2)
    monkeypatch.setattr(dashboard_routes, "_cfg", lambda: cfg)
    monkeypatch.setattr(briefing, "_cfg", lambda: cfg)
    monkeypatch.setattr(dashboard_routes, "check_api_key", lambda: True)
    monkeypatch.setattr(dashboard_routes, "attach_quant_market_context", lambda value: value)
    monkeypatch.setattr(briefing, "get_briefing_articles", lambda **_kw: [_row(1), _row(2)])
    monkeypatch.setattr(briefing, "_get_cached_briefing_llm", lambda _name: copy.deepcopy(cached))
    monkeypatch.setattr(briefing, "articles_from_rows", lambda _rows: articles)
    monkeypatch.setattr(dashboard_routes, "dedupe_articles", lambda values: values)
    monkeypatch.setattr(dashboard_routes, "enrich_article_analysis", lambda value, **_kw: value)
    monkeypatch.setattr(
        dashboard_routes,
        "_render_briefing_content",
        lambda aggregation, *_args: captured.append(copy.deepcopy(aggregation)) or (
            json.dumps(aggregation, ensure_ascii=False), "application/json"),
    )
    response = _app().test_client().get("/briefing?llm=true&format=json&limit=1")
    assert response.status_code == 200
    payload = captured[0]
    assert payload["article_count"] == 2
    assert [item["link"] for item in payload["articles"]] == [
        "https://current.example/1", "https://current.example/2",
    ]


def test_fold_report_blocks_shared_degradation_and_counts(monkeypatch):
    calls = []
    monkeypatch.setattr(daily, "active_possible_same_pairs", lambda _conn: (_ for _ in ()).throw(sqlite3.Error("no table")))
    monkeypatch.setattr(
        daily, "fold_possible_same_report_entries",
        lambda entries: (calls.append(("same", list(entries))) or (entries, 1)),
    )
    monkeypatch.setattr(
        daily, "fold_event_possible_same_entries",
        lambda entries, pairs: (calls.append(("event", list(entries), pairs)) or (entries, 2)),
    )
    blocks = [{"entries": [{"title": "a"}]}, {"entries": [{"title": "b"}, {"title": "c"}]}]
    possible, event = daily.fold_report_blocks(None, blocks)
    assert (possible, event) == (2, 4)
    assert blocks[0]["entries"] == [{"title": "a"}]
    assert calls[1] == ("event", [{"title": "a"}], [])
    assert [call[0] for call in calls] == ["same", "event", "same", "event"]
