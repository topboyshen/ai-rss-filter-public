"""Dual output, differential checks and fault isolation for home projections."""

from __future__ import annotations

import copy
from datetime import datetime
import json
import os
from html import unescape
import re
from zoneinfo import ZoneInfo

import pytest

from services import dashboard_snapshots as snapshots
from services import event_home_digest
from services import home_projection, home_snapshots

TZ = ZoneInfo("Asia/Shanghai")
VERSION = "my-ai-filter:home-test"
NOW_NEWS = 2_000_000_000


@pytest.fixture
def projection_env(tmp_path, monkeypatch):
    directory = tmp_path / "snapshots"
    database = tmp_path / "cache.db"
    monkeypatch.setenv("AI_FILTER_ROLE", "worker")
    monkeypatch.setenv("AI_FILTER_VERSION", VERSION)
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOTS", "1")
    monkeypatch.setenv("AI_FILTER_HOME_PROJECTION", "1")
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOT_DIR", str(directory))
    monkeypatch.setenv("AI_FILTER_PUBLIC_DASHBOARD_ORIGIN", "https://dashboard.example.test")
    monkeypatch.setattr("db.database.DB_PATH", str(database))
    return directory, database


def _minimal_data(module: str) -> dict:
    if module == "news":
        return {"fresh_count": 0, "fallback_count": 0, "items": []}
    if module == "briefing":
        return {"period_hours": 24, "themes": []}
    return {
        "report_date": "2026-12-19",
        "week": "2026-12-14",
        "cutoff": "2026-12-19T15:29:50+08:00",
        "data_state": "ok",
        "highlights": [],
        "corrections": [],
    }


def _minimal_payload(module: str, generated_at: str) -> dict:
    return {
        "state": "ready",
        "generated_at": generated_at,
        "ingestion_state": None if module == "briefing" else "complete",
        "data": _minimal_data(module),
    }


def _read(directory, module, version=VERSION):
    return home_snapshots.read_home_module_snapshot(
        module, snapshot_dir=directory, expected_release_version=version,
    )


def _write_valid(directory, module, generated_at="2026-12-19T10:00:00Z", payload=None):
    payload = payload or _minimal_payload(module, generated_at)
    return home_snapshots.write_home_module_snapshot(
        module, payload,
        generated_at=generated_at,
        published_at=generated_at,
        release_version=VERSION,
        snapshot_html_sha256="a" * 64,
        snapshot_dir=directory,
    )


def _seed_event_database(database, monkeypatch):
    from services import event_home_digest
    from test_event_daily_report import _report_event, _ts

    ids = [
        _report_event(
            database, "h1", "甲公司披露储能新线试产进度，量产时间仍待确认",
            "https://news.example/trial", at=_ts(5, 10), priority=8.7,
        ),
        _report_event(
            database, "h2", "乙公司完成首批样机测试，客户验收尚未结束",
            "https://news.example/sample", at=_ts(5, 9), priority=7.9,
        ),
        _report_event(
            database, "deny", "示例市否认储能示范项目已暂停招标",
            "https://news.example/denial", at=_ts(5, 11), priority=1,
        ),
    ]
    original = event_home_digest.load_home_event_digest
    monkeypatch.setattr(
        event_home_digest, "load_home_event_digest", lambda: original(now=_ts(5, 12))
    )
    return ids


def test_event_changes_dual_output_matches_html_order_and_fields(
    projection_env, database, monkeypatch
):
    directory, _path = projection_env
    ids = _seed_event_database(database, monkeypatch)
    coverage_calls = []

    def coverage():
        coverage_calls.append(1)
        return "complete", "最近采集：20/20 个订阅源完整完成。"

    monkeypatch.setattr("services.ingestion_status.read_refresh_coverage", coverage)
    envelope = snapshots._build_one_dashboard_snapshot(
        "event_radar", snapshot_dir=directory, db_path=database,
    )
    html_snapshot = snapshots.read_dashboard_snapshot(
        "event_radar", snapshot_dir=directory, db_path=database,
        expected_release_version=VERSION,
    )
    assert html_snapshot["html"] == envelope["html"]
    assert coverage_calls == [1]
    read = _read(directory, "event_changes")
    artifact, payload = read["artifact"], read["module_payload"]
    assert payload["state"] == "ready" and payload["ingestion_state"] == "complete"
    assert payload["generated_at"] == envelope["generated_at"]
    assert artifact["published_at"] == envelope["published_at"]
    assert artifact["snapshot_html_sha256"] == envelope["html_sha256"]
    data = payload["data"]
    html = html_snapshot["html"]
    assert f'data-report-date="{data["report_date"]}"' in html
    assert data["report_date"] == "2026-10-05" and data["week"] == "2026-10-05"
    assert data["cutoff"] == "2026-10-05T12:00:00+08:00" and data["data_state"] == "ok"
    titles = [
        unescape(title) for title in re.findall(
            r'<article class="event-radar-summary-item".*?'
            r'<h4 class="event-radar-summary-title">.*?<a[^>]*>(.*?)</a></h4>',
            html, re.S,
        )
    ]
    assert [item["title"] for item in data["highlights"] + data["corrections"]] == titles
    assert len(data["highlights"]) == 2 and len(data["corrections"]) == 1
    assert {item["event_id"] for item in data["highlights"] + data["corrections"]} == set(ids)
    first = data["highlights"][0]
    assert first["title"].startswith("甲公司披露")
    assert first["sources"] == [{
        "url": "https://news.example/trial",
        "publisher": "news.example",
        "observed_at": "2026-10-05T10:00:00+08:00",
    }]
    assert first["block_label"] == "新增" and first["background_note"] == ""
    assert data["data_state_label"] == "" and data["stale"] is False
    assert 'href="https://news.example/trial"' in html
    assert "新增" in html and "澄清" in html


def _news_entry(title, *, link, source, feed_url, score, minutes, event_id=None, **extra):
    stamp = NOW_NEWS - minutes * 60
    entry = {
        "title": title, "raw_title": title, "score": score, "importance_score": score,
        "direction": "看多" if score >= 8.5 else "中性",
        "link": link, "source": source, "feed_url": feed_url,
        "time": stamp, "created_at": stamp,
        "score_path": "llm", "strategy_version": "", **extra,
    }
    if event_id:
        entry["event_id"] = event_id
        entry["event_version"] = 0
    return entry


EVENT_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
EVENT_B_MERGED = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
EVENT_UNMAPPED = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"


def _news_fixture():
    entries = [
        _news_entry(
            "澄川材料披露储能新线试产进度，量产时间仍待确认",
            link="https://news.example/trial", source="测试来源",
            feed_url="https://feed.example/a", score=8.9, minutes=30,
            event_id=EVENT_A,
        ),
        _news_entry(
            "松野电气完成配电改造项目首批设备交付",
            link="https://news.example/delivery", source="回看来源",
            feed_url="https://feed.example/c", score=8.6, minutes=20,
            event_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        ),
        _news_entry(
            "新港片区公布仓储设施改造计划，分两期实施",
            link="https://news.example/warehouse", source="另一来源",
            feed_url="https://feed.example/b", score=7.4, minutes=10,
            event_id=EVENT_UNMAPPED,
        ),
        _news_entry(
            "北湾港新增两条内河航线，首批班次下周开行",
            link="https://news.example/route", source="测试来源",
            feed_url="https://feed.example/a", score=8.1, minutes=20 * 60,
        ),
    ]
    cfg = {
        "threshold": {"pass": 7},
        "scoring_strategy_version": "",
        "feeds": [
            {"name": "测试来源", "url": "https://feed.example/a", "enabled": True,
             "aggregation_threshold": 7.0},
            {"name": "另一来源", "url": "https://feed.example/b", "enabled": True,
             "aggregation_threshold": 7.0},
            {"name": "回看来源", "url": "https://feed.example/c", "enabled": True,
             "aggregation_threshold": 7.0},
        ],
    }
    return entries, cfg


def test_news_dual_output_matches_html_order_and_counts(projection_env, monkeypatch):
    directory, database = projection_env
    import sse_engine

    entries, cfg = _news_fixture()
    load_calls, coverage_calls = [], []
    monkeypatch.setattr(sse_engine.time, "time", lambda: NOW_NEWS)
    monkeypatch.setattr(sse_engine, "load_config", lambda: cfg)
    monkeypatch.setattr(
        sse_engine, "_load_from_db",
        lambda **kwargs: load_calls.append(kwargs) or copy.deepcopy(entries),
    )
    monkeypatch.setattr(
        "services.news_mentions.attach_title_mentions", lambda items: list(items)
    )
    resolved_inputs = []
    references = {
        EVENT_A: (EVENT_A, 3),
        "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb": (EVENT_B_MERGED, 2),
    }

    def resolve(ids):
        resolved_inputs.append(set(ids))
        return {key: value for key, value in references.items() if key in ids}

    monkeypatch.setattr("db.event_queries.get_event_references", resolve)

    def coverage():
        coverage_calls.append(1)
        return "incomplete", "最近采集：18/20 个订阅源完整完成。"

    monkeypatch.setattr("services.ingestion_status.read_refresh_coverage", coverage)
    envelope = snapshots._build_one_dashboard_snapshot(
        "realtime", snapshot_dir=directory, db_path=database,
    )
    html_snapshot = snapshots.read_dashboard_snapshot(
        "realtime", snapshot_dir=directory, db_path=database,
        expected_release_version=VERSION,
    )
    html = html_snapshot["html"]
    assert html == envelope["html"]
    assert len(load_calls) == 1 and len(coverage_calls) == 1
    read = _read(directory, "news")
    payload, artifact = read["module_payload"], read["artifact"]
    assert payload["ingestion_state"] == "incomplete"
    assert payload["generated_at"] == envelope["generated_at"]
    assert artifact["snapshot_html_sha256"] == envelope["html_sha256"]
    data = payload["data"]
    assert data["fresh_count"] == 3 and data["fallback_count"] == 1
    assert len(data["items"]) == 4
    rendered = [
        (url, unescape(title)) for url, title in re.findall(
            r'<h3[^>]*><a href="([^"]+)"[^>]*>([^<]+)</a></h3>', html
        )
    ]
    assert [(item["url"], item["title"]) for item in data["items"]] == rendered
    assert [item["section"] for item in data["items"]] == [
        "fresh_strong", "fresh_strong", "fresh_observe", "fallback_observe",
    ]
    assert resolved_inputs == [{EVENT_A, "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", EVENT_UNMAPPED}]
    assert data["items"][0]["event_id"] == EVENT_A
    assert data["items"][0]["event_version"] == 3
    assert data["items"][1]["event_id"] == EVENT_B_MERGED
    assert data["items"][1]["event_version"] == 2
    assert data["items"][2]["event_id"] is None
    assert data["items"][2]["event_version"] is None
    assert data["items"][3]["event_id"] is None
    assert data["items"][3]["event_version"] is None
    expected_time = datetime.fromtimestamp(NOW_NEWS - 30 * 60, TZ).isoformat(timespec="seconds")
    assert data["items"][0]["first_seen_at"] == expected_time
    assert data["items"][0]["source"] == "测试来源"
    assert data["items"][0]["importance_score"] == 8.9
    assert data["items"][0]["direction"] == "看多"
    assert data["items"][0]["reason"] == "强信号 · 统一强信号 ≥8.5"
    assert "评分来源：" in data["items"][0]["uncertainty"]
    assert "测试来源" in html and "看多" in html


def _briefing_context():
    return {
        "schema_version": 1, "status": "ok", "available": True, "age_seconds": 30,
        "generated_at": "2026-12-18T07:00:00Z", "fetched_at": "2026-12-18T07:01:00Z",
        "market": {
            "available": True, "as_of": "2026-12-18", "expected_as_of": "2026-12-18",
            "breadth": {"limit_up": 45, "limit_down": 3},
        },
        "risk": {
            "available": True, "level": "stable", "normalized_state": "stable",
            "scope": "market", "observed_at": "2026-12-18T07:00:00Z",
            "age_seconds": 60, "vix": 18.2, "us_10y": 4.1, "crude_oil": 72.5,
        },
        "swing": {
            "available": True, "decision_time": "15:30 Asia/Shanghai",
            "signal_count": 1, "signals": [],
            "audit": {
                "state": "valid", "decision_date": "2026-12-18", "run_status": "success",
                "decision_outcome": "allowed", "consistent": True,
                "decision_eligible": True, "target_count": 5, "evaluated_count": 5,
                "signal_count": 1, "allowed_signal_count": 1, "blocked_signal_count": 0,
            },
            "effectiveness": {
                "state": "sample_insufficient", "sample_size": 5,
                "minimum_samples": 30, "primary_horizon_sessions": 20,
            },
        },
        "quality": {"degraded_reasons": []},
        "comparison": {
            "ai_bias": "neutral", "ai_label": "中性", "swing_bias": "neutral",
            "direction_axis": "unconfirmed", "risk_axis": "stable", "risk_scope": "market",
            "execution_state": "allowed", "relation": "independent",
            "relation_label": "双轴独立观察",
        },
    }


def _briefing_result():
    stamp = int(datetime(2026, 12, 18, 15, 12, tzinfo=TZ).timestamp())
    return {
        "overall_assessment": "近24小时共 4 个主题", "market_impact": "既有市场影响",
        "data_as_of": "2026-12-18T15:00:00+08:00", "generated_at": "2026-12-18T15:05:00+08:00",
        "source": "local", "quant_context": _briefing_context(),
        "themes": [
            {
                "theme": "储能项目进展", "theme_display_name": "储能项目进展",
                "direction": "中性", "importance": 8.3,
                "source_confirmation": "两条报道分别涉及试产和招标，转载关系未核验。",
                "articles": [{
                    "title": "澄川材料披露储能新线试产进度，量产时间仍待确认",
                    "link": "https://news.example/trial", "source_name": "示例市产业通讯",
                    "first_seen_at": stamp,
                }],
            },
            {
                "theme": "内河运输扩容", "theme_display_name": "内河运输扩容",
                "direction": "看多", "importance": 8.1, "source_confirmation": "单源观察",
                "articles": [{
                    "title": "北湾港新增两条内河航线，首批班次下周开行",
                    "link": "https://www.cls.cn/detail/1", "created_at": stamp + 60,
                }],
            },
            {
                "theme": "设备验收进度", "theme_display_name": "设备验收进度",
                "direction": "中性", "importance": 7.9, "source_confirmation": "",
                "articles": [{
                    "title": "霁原装备完成首批样机测试，客户验收尚未结束",
                    "link": "https://news.example/sample", "first_seen_at": stamp + 120,
                }],
            },
            {
                "theme": "项目招标澄清", "theme_display_name": "项目招标澄清",
                "direction": "中性", "importance": 7.6, "source_confirmation": "已澄清",
                "articles": [{
                    "title": "示例市否认储能示范项目已暂停招标",
                    "link": "https://news.example/denial", "first_seen_at": stamp + 180,
                }],
            },
        ],
    }


def test_briefing_dual_output_matches_html_themes_and_market_background(
    projection_env, monkeypatch
):
    directory, database = projection_env
    from services import briefing

    result = _briefing_result()
    calls = {"articles": 0, "select": 0}
    monkeypatch.setattr(briefing, "default_hours", lambda: 24)
    monkeypatch.setattr(
        briefing, "get_briefing_articles",
        lambda **kwargs: calls.__setitem__("articles", calls["articles"] + 1) or [],
    )
    monkeypatch.setattr(
        briefing, "select_briefing_result",
        lambda *args, **kwargs: (
            calls.__setitem__("select", calls["select"] + 1) or copy.deepcopy(result),
            "local",
        ),
    )
    monkeypatch.setattr(briefing, "attach_quant_market_context", lambda value: value)
    envelope = snapshots._build_one_dashboard_snapshot(
        "briefing", snapshot_dir=directory, db_path=database,
    )
    html = snapshots.read_dashboard_snapshot(
        "briefing", snapshot_dir=directory, db_path=database,
        expected_release_version=VERSION,
    )["html"]
    assert html == envelope["html"]
    assert calls == {"articles": 1, "select": 1}
    read = _read(directory, "briefing")
    payload, artifact = read["module_payload"], read["artifact"]
    assert payload["ingestion_state"] is None
    assert artifact["snapshot_html_sha256"] == envelope["html_sha256"]
    data = payload["data"]
    assert data["period_hours"] == 24
    assert [theme["theme_display_name"] for theme in data["themes"]] == [
        "储能项目进展", "内河运输扩容", "设备验收进度", "项目招标澄清",
    ]
    positions = [html.index(theme["theme_display_name"]) for theme in data["themes"]]
    assert positions == sorted(positions)
    first_theme = data["themes"][0]
    assert first_theme["importance"] == 8.3 and first_theme["direction"] == "中性"
    assert first_theme["source_confirmation"] == "两条报道分别涉及试产和招标，转载关系未核验。"
    assert data["themes"][2]["source_confirmation"] == "来源覆盖信息未记录"
    article = first_theme["articles"][0]
    assert article["title"] == "澄川材料披露储能新线试产进度，量产时间仍待确认"
    assert article["url"] == "https://news.example/trial"
    assert article["source"] == "news.example"
    expected = datetime.fromtimestamp(
        int(datetime(2026, 12, 18, 15, 12, tzinfo=TZ).timestamp()), TZ
    ).isoformat(timespec="seconds")
    assert article["first_seen_at"] == expected
    assert "https://news.example/trial" in html and "news.example" in html
    assert data["themes"][1]["articles"][0]["source"] == "财联社"
    assert "财联社" in html
    background = {item["label"]: item for item in data["market_background"]}
    assert set(background) == {
        "方向关系", "风险约束", "运行证据", "历史有效性", "A股收盘切片", "宏观指标", "快照与质量",
    }
    assert background["方向关系"]["value"] == "双轴独立观察"
    assert "双轴独立观察" in html
    assert background["A股收盘切片"]["value"].startswith("最近交易日收盘切片（2026-12-18）")
    assert "收盘涨停 45 / 跌停 3" in background["A股收盘切片"]["value"]
    assert background["宏观指标"]["value"] == "VIX 18.2 · 美债10Y 4.1% · 原油 72.5"
    assert "只读" in background["快照与质量"]["note"]
    assert all("change_pct" not in item and "direction" not in item for item in background.values())


def test_projection_omits_market_background_when_unavailable():
    data = home_projection._project_market_background({"available": False})
    assert data is None


def test_projection_rejects_unsafe_or_missing_fields():
    data = _briefing_result()
    data["themes"][0]["articles"][0]["link"] = "javascript:alert(1)"
    with pytest.raises(home_projection.HomeProjectionError, match="url"):
        home_projection._project_briefing_data({"result": data, "period_hours": 24})
    news_entry = _news_entry(
        "标题", link="javascript:alert(1)", source="来源",
        feed_url="https://feed.example/a", score=8.0, minutes=1,
    )
    with pytest.raises(home_projection.HomeProjectionError, match="url"):
        home_projection._project_news_data({
            "entries": [news_entry], "fresh_count": 1, "fallback_count": 0,
        })
    news_entry = _news_entry(
        "标题", link="https://news.example/a", source="",
        feed_url="https://feed.example/a", score=8.0, minutes=1,
    )
    with pytest.raises(home_projection.HomeProjectionError, match="source"):
        home_projection._project_news_data({
            "entries": [news_entry], "fresh_count": 1, "fallback_count": 0,
        })
    news_entry = _news_entry(
        "标题", link="https://news.example/a", source="http://rsshub:1200/?api_key=secret",
        feed_url="https://feed.example/a", score=8.0, minutes=1,
    )
    with pytest.raises(home_projection.HomeProjectionError, match="source"):
        home_projection._project_news_data({
            "entries": [news_entry], "fresh_count": 1, "fallback_count": 0,
        })


def test_projection_switch_defaults_off_and_drills_off_on_off(projection_env, monkeypatch):
    directory, database = projection_env
    from services.home_projection import CARD_HOME_MODULES

    rendered_calls = []

    def fake_render(card):
        rendered_calls.append(card)
        return snapshots._RenderedCard(
            html=f"<div>{card}</div>",
            generated_at=snapshots._utc_now(),
            home_source={"fake": card},
        )

    project_calls = []

    def fake_project(card, source, *, generated_at, ingestion_state=None):
        module = CARD_HOME_MODULES[card]
        project_calls.append(module)
        return _minimal_payload(module, generated_at)

    monkeypatch.setattr(snapshots, "_render_card", fake_render)
    monkeypatch.setattr(home_projection, "project_home_module", fake_project)
    monkeypatch.setattr(snapshots, "_current_model_quality_contract", lambda: ("s:v1", "m:v1"))
    monkeypatch.delenv("AI_FILTER_HOME_PROJECTION", raising=False)
    assert home_snapshots.home_projections_enabled() is False
    result = snapshots.build_realtime_dashboard_snapshots(
        snapshot_dir=directory, db_path=database,
    )
    assert result == {
        "ok": ["briefing", "realtime", "event_radar"],
        "failed": [], "deferred": [], "errors": {},
    }
    assert project_calls == [] and rendered_calls == ["briefing", "realtime", "event_radar"]
    assert not list(directory.glob("home_*.json"))

    monkeypatch.setenv("AI_FILTER_HOME_PROJECTION", "1")
    result = snapshots.build_realtime_dashboard_snapshots(
        snapshot_dir=directory, db_path=database,
    )
    assert project_calls == ["briefing", "news", "event_changes"]
    assert result["home_projection"]["ok"] == ["briefing", "event_changes", "news"]
    assert result["home_projection"]["failed"] == []
    assert result["home_projection"]["errors"] == {}
    files = {path.name: path.read_bytes() for path in directory.glob("home_*.json")}
    assert set(files) == {
        "home_news.v1.json", "home_briefing.v1.json", "home_event_changes.v1.json",
    }

    monkeypatch.setenv("AI_FILTER_HOME_PROJECTION", "0")
    project_calls.clear()
    result = snapshots.build_realtime_dashboard_snapshots(
        snapshot_dir=directory, db_path=database,
    )
    assert project_calls == [] and "home_projection" not in result
    assert {path.name: path.read_bytes() for path in directory.glob("home_*.json")} == files
    # The disabled writer stops updating; the existing artifact still expires by age.
    generated_ts = home_snapshots.snapshots_store._parse_timestamp(
        _read(directory, "news")["module_payload"]["generated_at"], "generated_at"
    ).timestamp()
    older = home_snapshots.build_home_response(
        now=generated_ts + 100_000, snapshot_dir=directory, expected_release_version=VERSION,
    )
    assert older["body"]["modules"]["news"]["state"] == "stale"


def test_html_publish_failure_never_marks_json_success(projection_env, monkeypatch):
    directory, database = projection_env
    _write_valid(directory, "event_changes", "2026-12-19T09:00:00Z")
    before = (directory / "home_event_changes.v1.json").read_bytes()
    calls = []
    monkeypatch.setattr(
        home_projection, "project_home_module",
        lambda *args, **kwargs: calls.append(1) or _minimal_payload(
            "event_changes", "2026-12-19T09:05:00Z"
        ),
    )
    monkeypatch.setattr(
        snapshots, "_render_card",
        lambda card: snapshots._RenderedCard(
            html="<div>event</div>", generated_at="2026-12-19T09:05:00Z",
            home_source={"digest": {}},
        ),
    )

    def fail_write(*_args, **_kwargs):
        raise snapshots.DashboardSnapshotBuildError("html publish failed")

    monkeypatch.setattr(snapshots, "write_dashboard_snapshot", fail_write)
    with pytest.raises(snapshots.DashboardSnapshotBuildError):
        snapshots._build_one_dashboard_snapshot(
            "event_radar", snapshot_dir=directory, db_path=database,
        )
    assert calls == []
    assert (directory / "home_event_changes.v1.json").read_bytes() == before


def test_projection_failure_keeps_html_and_old_json_then_retries(projection_env, monkeypatch):
    directory, database = projection_env
    _write_valid(directory, "event_changes", "2026-12-19T10:00:00Z")
    before = (directory / "home_event_changes.v1.json").read_bytes()
    monkeypatch.setattr(snapshots, "_utc_now", lambda: "2026-12-19T10:00:10Z")
    monkeypatch.setattr(snapshots, "snapshots_enabled", lambda: True)
    monkeypatch.setattr(
        snapshots, "_render_card",
        lambda card: snapshots._RenderedCard(
            html="<div>new html</div>", generated_at=snapshots._utc_now(),
            home_source={"digest": {}},
        ),
    )
    monkeypatch.setattr(
        home_projection, "project_home_module",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            home_projection.HomeProjectionError("bad projection")
        ),
    )
    report = {}
    envelope = snapshots._build_one_dashboard_snapshot(
        "event_radar", snapshot_dir=directory, db_path=database,
        projection_report=report,
    )
    assert envelope["html"] == "<div>new html</div>"
    assert (directory / "home_event_changes.v1.json").read_bytes() == before
    assert report["status"] == "failed" and report["module"] == "event_changes"
    assert "HomeProjectionError" in report["error"]
    assert report["skew_seconds"] == 10
    stored = snapshots.read_dashboard_snapshot(
        "event_radar", snapshot_dir=directory, db_path=database,
        expected_release_version=VERSION,
    )
    assert stored["html"] == "<div>new html</div>"

    monkeypatch.setattr(
        home_projection, "project_home_module",
        lambda card, source, *, generated_at, ingestion_state=None: _minimal_payload(
            "event_changes", generated_at
        ),
    )
    monkeypatch.setattr(snapshots, "_utc_now", lambda: "2026-12-19T10:00:20Z")
    envelope = snapshots._build_one_dashboard_snapshot(
        "event_radar", snapshot_dir=directory, db_path=database,
        projection_report=report,
    )
    assert report["status"] == "ok" and report["skew_seconds"] == 0
    read = _read(directory, "event_changes")
    assert read["module_payload"]["generated_at"] == envelope["generated_at"]


def test_realtime_build_reports_projection_failure_without_failing_cards(
    projection_env, monkeypatch
):
    directory, database = projection_env
    from services.home_projection import CARD_HOME_MODULES

    _write_valid(directory, "event_changes", "2026-12-19T10:00:00Z")
    old = (directory / "home_event_changes.v1.json").read_bytes()
    monkeypatch.setattr(snapshots, "_utc_now", lambda: "2026-12-19T10:00:10Z")
    monkeypatch.setattr("services.ingestion_status.read_refresh_coverage", lambda: ("complete", "x"))

    def fake_render(card):
        return snapshots._RenderedCard(
            html=f"<div>{card}</div>", generated_at=snapshots._utc_now(),
            home_source={"fake": card},
        )

    def fake_project(card, source, *, generated_at, ingestion_state=None):
        if card == "event_radar":
            raise home_projection.HomeProjectionError("projection failed")
        return _minimal_payload(CARD_HOME_MODULES[card], generated_at)

    monkeypatch.setattr(snapshots, "_render_card", fake_render)
    monkeypatch.setattr(home_projection, "project_home_module", fake_project)
    result = snapshots.build_realtime_dashboard_snapshots(
        snapshot_dir=directory, db_path=database,
    )
    assert result["ok"] == ["briefing", "realtime", "event_radar"]
    assert result["failed"] == [] and result["deferred"] == []
    summary = result["home_projection"]
    assert summary["ok"] == ["briefing", "news"]
    assert summary["failed"] == ["event_changes"]
    assert "HomeProjectionError" in summary["errors"]["event_changes"]
    assert summary["skew_seconds"]["event_changes"] == 10
    assert summary["skew_seconds"]["news"] == 0
    assert (directory / "home_event_changes.v1.json").read_bytes() == old

def test_title_restore_never_writes_event_ids():
    from services.news_reading import restore_reading_titles

    selected = {
        "title": "短标题", "raw_title": "短标题", "score": 8.5,
        "direction": "看多", "link": "https://news.example/a",
    }
    candidate = {**selected, "event_id": EVENT_A, "event_version": 3, "_reading_title": "短标题完整版"}
    restored = restore_reading_titles([selected], [candidate])
    assert restored[0]["_reading_title"] == "短标题完整版"
    assert "event_id" not in restored[0]
    assert "event_version" not in restored[0]


def test_news_public_link_and_source_rules_preserve_safe_values_and_reject_unsafe():
    base = _news_entry(
        "标题", link="https://news.example/a?id=42&ai_filter_item=abc",
        source="测试来源", feed_url="https://feed.example/a", score=8.0, minutes=1,
        _realtime_section="fresh_observe", _selection_threshold=7.0,
    )
    data = home_projection._project_news_data({
        "entries": [base], "fresh_count": 1, "fallback_count": 0,
    })
    assert data["items"][0]["url"] == "https://news.example/a?id=42&ai_filter_item=abc"
    assert data["items"][0]["event_version"] is None
    jin10 = {**base, "link": "jin10://flash/detail/1"}
    data = home_projection._project_news_data({
        "entries": [jin10], "fresh_count": 1, "fallback_count": 0,
    })
    assert data["items"][0]["url"] == "https://www.jin10.com/"
    for bad_link in (
        "",
        "https://news.example/a?signature=topsecret",
        "https://news.example/a?X-Amz-Signature=topsecret",
        "https://news.example/a?api_key=topsecret",
        "http://127.0.0.1/a",
        "http://localhost/a",
        "http://svc.internal/a",
        "javascript:alert(1)",
    ):
        entry = {**base, "link": bad_link}
        with pytest.raises(home_projection.HomeProjectionError) as raised:
            home_projection._project_news_data({
                "entries": [entry], "fresh_count": 1, "fallback_count": 0,
            })
        assert "topsecret" not in str(raised.value)
        assert not bad_link or bad_link not in str(raised.value)
    bad_source = {**base, "source": "http://rsshub:1200/?api_key=topsecret"}
    with pytest.raises(home_projection.HomeProjectionError) as raised:
        home_projection._project_news_data({
            "entries": [bad_source], "fresh_count": 1, "fallback_count": 0,
        })
    assert "topsecret" not in str(raised.value)


def test_unsafe_briefing_link_keeps_previous_json_while_html_still_publishes(
    projection_env, monkeypatch
):
    directory, database = projection_env
    from services import briefing

    _write_valid(directory, "briefing", "2026-12-18T10:00:00Z")
    before = (directory / "home_briefing.v1.json").read_bytes()
    bad = _briefing_result()
    bad["themes"][0]["articles"][0]["link"] = (
        "https://news.example/trial?signature=topsecret"
    )
    monkeypatch.setattr(briefing, "default_hours", lambda: 24)
    monkeypatch.setattr(briefing, "get_briefing_articles", lambda **kwargs: [])
    monkeypatch.setattr(
        briefing, "select_briefing_result",
        lambda *args, **kwargs: (copy.deepcopy(bad), "local"),
    )
    monkeypatch.setattr(briefing, "attach_quant_market_context", lambda value: value)
    monkeypatch.setattr(snapshots, "_utc_now", lambda: "2026-12-18T10:00:10Z")
    report = {}
    envelope = snapshots._build_one_dashboard_snapshot(
        "briefing", snapshot_dir=directory, db_path=database,
        projection_report=report,
    )
    assert envelope["html"]
    assert (directory / "home_briefing.v1.json").read_bytes() == before
    assert report["status"] == "failed"
    assert report["artifact_state"] == "previous_preserved"
    assert "topsecret" not in report["error"] and "signature" not in report["error"]
    assert report["skew_seconds"] == 10
    read = _read(directory, "briefing")
    assert read["module_payload"]["generated_at"] == "2026-12-18T10:00:00Z"


def test_real_event_projection_carries_labels_background_note_and_evidence_time(
    database,
):
    from test_event_daily_report import _evidence, _ts
    from test_event_home_digest import _seed

    pending_id = _seed(database, "pending-target", "甲公司披露投资项目", day=4, priority=8)
    _evidence(database, pending_id, "https://news.example/plan2", "甲公司计划投资3亿元", at=_ts(5, 9))
    _evidence(database, pending_id, "https://news.example/meeting2", "甲公司召开项目讨论会", at=_ts(5, 11))
    advanced_id = _seed(database, "advanced-target", "甲公司否认并购传闻", day=4, priority=8)
    _evidence(database, advanced_id, "https://news.example/denial-copy", "甲公司否认并购传闻", at=_ts(5, 9))
    _evidence(database, advanced_id, "https://news.example/update", "甲公司披露项目进展", at=_ts(5, 11))
    _seed(database, "request", "交易所要求己公司澄清", hour=10, priority=7)
    _seed(database, "denial", "戊公司否认获得订单", hour=10, priority=1)
    digest = event_home_digest.load_home_event_digest(now=_ts(5, 12))
    payload = home_projection.project_home_module(
        "event_radar", {"digest": digest},
        generated_at="2026-12-19T00:00:00Z", ingestion_state="complete",
    )
    data = payload["data"]
    by_title = {item["title"]: item for item in data["highlights"] + data["corrections"]}
    pending = by_title["甲公司计划投资3亿元"]
    assert pending["block_label"] == "待验证"
    assert pending["sources"][0]["observed_at"] == "2026-10-05T09:00:00+08:00"
    assert pending["latest_at"] == "2026-10-05T11:00:00+08:00"
    assert pending["sources"][0]["observed_at"] != pending["latest_at"]
    advanced = by_title["甲公司披露项目进展"]
    assert advanced["block_label"] == "推进"
    assert advanced["background_note"] == "此前已有否认／更正，新增报道不代表推翻"
    assert by_title["交易所要求己公司澄清"]["block_label"] == "要求澄清／问询 · 非否认"
    assert by_title["戊公司否认获得订单"]["block_label"] == "澄清／更正线索"
    assert data["data_state_label"] == "" and data["stale"] is False
    assert home_projection.validate_home_module_payload("event_changes", payload) == []


def test_market_background_marks_degraded_state_and_omits_missing_values():
    context = _briefing_context()
    context["status"] = "degraded"
    context["risk"] = {**context["risk"], "vix": None, "us_10y": None, "crude_oil": None}
    context["market"] = {**context["market"], "breadth": {"limit_up": None, "limit_down": None}}
    items = {item["label"]: item for item in home_projection._project_market_background(context)}
    assert items["宏观指标"]["value"] == "暂不可用"
    assert "0%" not in items["宏观指标"]["value"] or items["宏观指标"]["value"] == "暂不可用"
    assert "0" not in items["宏观指标"]["value"]
    assert "只读 · 部分降级" in items["快照与质量"]["note"]
    assert "收盘涨停" not in items["A股收盘切片"]["value"]


def test_projection_failure_reports_artifact_state_by_phase(projection_env, monkeypatch):
    directory, database = projection_env
    envelope = {
        "generated_at": "2026-12-19T10:00:10Z",
        "published_at": "2026-12-19T10:00:10Z",
        "release_version": VERSION,
        "html_sha256": "d" * 64,
    }
    rendered = snapshots._RenderedCard(
        html="<div>x</div>", generated_at="2026-12-19T10:00:10Z",
        home_source={"digest": {}, "ingestion_state": "complete"},
    )
    monkeypatch.setattr(
        home_projection, "project_home_module",
        lambda card, source, *, generated_at, ingestion_state=None: _minimal_payload(
            "event_changes", generated_at
        ),
    )
    for replaced, phase, expected in (
        (False, "before_replace", "previous_preserved"),
        (True, "after_replace", "new_visible_unconfirmed"),
    ):
        error = home_snapshots.HomeSnapshotPublishError(
            "io failure", phase=phase, replaced=replaced,
        )
        monkeypatch.setattr(
            home_snapshots, "write_home_module_snapshot",
            lambda *args, _error=error, **kwargs: (_ for _ in ()).throw(_error),
        )
        report = snapshots._publish_home_projection(
            "event_radar", rendered, envelope,
            ingestion_state="complete", snapshot_dir=directory, db_path=database,
        )
        assert report["status"] == "failed"
        assert report["phase"] == phase
        assert report["artifact_state"] == expected


def test_atomic_write_distinguishes_before_and_after_replace_failures(tmp_path, monkeypatch):
    directory = tmp_path / "snapshots"
    directory.mkdir(mode=0o700)
    if os.name != "nt":
        directory.chmod(0o700)
    target = directory / "home_news.v1.json"
    target.write_bytes(b"old")
    if os.name != "nt":
        target.chmod(0o600)
    real_replace = home_snapshots.os.replace

    def fail_replace(*_args, **_kwargs):
        raise OSError("replace denied")

    monkeypatch.setattr(home_snapshots.os, "replace", fail_replace)
    with pytest.raises(home_snapshots.HomeSnapshotPublishError) as raised:
        home_snapshots._atomic_write_bytes(directory, target, b"new")
    assert raised.value.phase == "before_replace" and raised.value.replaced is False
    assert target.read_bytes() == b"old"
    assert not list(directory.glob(".*.tmp"))
    monkeypatch.setattr(home_snapshots.os, "replace", real_replace)

    def fail_fsync(*_args, **_kwargs):
        raise OSError("directory sync failed")

    monkeypatch.setattr(home_snapshots.snapshots_store, "_fsync_directory", fail_fsync)
    with pytest.raises(home_snapshots.HomeSnapshotPublishError) as raised:
        home_snapshots._atomic_write_bytes(directory, target, b"new")
    assert raised.value.phase == "after_replace" and raised.value.replaced is True
    assert target.read_bytes() == b"new"


def test_artifact_reader_rejects_private_and_signed_links(projection_env):
    directory, _database = projection_env
    payload = {
        "state": "ready",
        "generated_at": "2026-12-19T10:00:00Z",
        "ingestion_state": "complete",
        "data": {
            "fresh_count": 1,
            "fallback_count": 0,
            "items": [{
                "event_id": None,
                "event_version": None,
                "title": "标题",
                "url": "https://news.example/a",
                "source": "测试来源",
                "first_seen_at": "2026-12-19T09:00:00+08:00",
                "importance_score": 8.0,
                "direction": "中性",
                "section": "fresh_observe",
            }],
        },
    }
    _write_valid(directory, "news", "2026-12-19T10:00:00Z", payload)
    artifact = home_snapshots.read_home_module_snapshot(
        "news", snapshot_dir=directory, expected_release_version=VERSION,
    )["artifact"]
    for bad_url in (
        "https://news.example/a?signature=secret",
        "http://127.0.0.1/a",
    ):
        changed = copy.deepcopy(artifact)
        changed["module_payload"]["data"]["items"][0]["url"] = bad_url
        changed["content_sha256"] = home_projection.home_payload_sha256(
            changed["module_payload"]
        )
        path = directory / home_snapshots._ARTIFACT_FILES["news"]
        path.write_text(json.dumps(changed, ensure_ascii=False), encoding="utf-8")
        if os.name != "nt":
            path.chmod(0o600)
        assert home_snapshots.read_home_module_snapshot(
            "news", snapshot_dir=directory, expected_release_version=VERSION,
        ) is None


def test_legacy_and_dual_renderers_produce_identical_html(monkeypatch, database):
    import sse_engine
    from services import briefing

    entries, cfg = _news_fixture()
    monkeypatch.setattr(sse_engine.time, "time", lambda: NOW_NEWS)
    monkeypatch.setattr(sse_engine, "load_config", lambda: cfg)
    monkeypatch.setattr(
        sse_engine, "_load_from_db", lambda **kwargs: copy.deepcopy(entries)
    )
    monkeypatch.setattr(
        "services.news_mentions.attach_title_mentions", lambda items: list(items)
    )
    monkeypatch.setattr("db.event_queries.get_event_references", lambda ids: {})
    old_news = sse_engine.render_realtime_card(strict=True)
    new_news, news_source = sse_engine.render_realtime_card_with_home()
    assert new_news == old_news
    assert news_source["fresh_count"] == 3 and news_source["fallback_count"] == 1

    result = _briefing_result()
    monkeypatch.setattr(briefing, "default_hours", lambda: 24)
    monkeypatch.setattr(briefing, "get_briefing_articles", lambda **kwargs: [])
    monkeypatch.setattr(
        briefing, "select_briefing_result",
        lambda *args, **kwargs: (copy.deepcopy(result), "local"),
    )
    monkeypatch.setattr(briefing, "attach_quant_market_context", lambda value: value)
    old_brief = briefing.render_default_briefing_card()
    new_brief, brief_source = briefing.render_default_briefing_card_with_home()
    assert new_brief == old_brief
    assert brief_source["period_hours"] == 24

    _events = _seed_event_database(database, monkeypatch)
    monkeypatch.setattr(
        "services.ingestion_status.read_refresh_coverage",
        lambda: ("complete", "最近采集：20/20 个订阅源完整完成。"),
    )
    old_event, old_state = event_home_digest.render_home_event_card()
    new_event, new_state, _digest = event_home_digest.render_home_event_card_with_home()
    assert new_event == old_event and new_state == old_state == "complete"


def test_event_projection_marks_insufficient_data_state(database, monkeypatch):
    from test_event_daily_report import _ts

    digest = event_home_digest.load_home_event_digest(now=_ts(5, 12))
    payload = home_projection.project_home_module(
        "event_radar", {"digest": digest},
        generated_at="2026-10-05T12:00:00+08:00", ingestion_state="unknown",
    )
    data = payload["data"]
    assert data["data_state"] == "before_coverage"
    assert "证据不足" in data["data_state_label"]
    assert data["stale"] is True
    assert data["highlights"] == [] and data["corrections"] == []


def test_event_projection_rejects_unsafe_source_without_leaking_value():
    digest = {
        "date": "2026-12-19", "week": "2026-12-14", "cutoff": 1797665400,
        "data_state": "ok", "data_state_label": "", "freshness": {"stale": False},
        "highlights": [{
            "event_id": None, "title": "标题", "block": "new", "block_label": "新增",
            "correction_kind": "", "change": "变化", "background_note": "",
            "priority": 8.0, "latest_at": 1797577800, "companies": [],
            "sources": [{
                "url": "http://127.0.0.1/private?token=topsecret",
                "publisher": "news.example", "observed_at": 1797577680,
            }],
        }],
        "corrections": [],
    }
    with pytest.raises(home_projection.HomeProjectionError) as raised:
        home_projection.project_home_module(
            "event_radar", {"digest": digest},
            generated_at="2026-12-19T10:00:00Z", ingestion_state="complete",
        )
    assert "topsecret" not in str(raised.value)
    assert "127.0.0.1" not in str(raised.value)


def test_realtime_build_records_unconfirmed_new_file_without_failing_card(
    projection_env, monkeypatch
):
    directory, database = projection_env
    from services.home_projection import CARD_HOME_MODULES

    monkeypatch.setattr(
        "services.ingestion_status.read_refresh_coverage", lambda: ("complete", "x")
    )
    monkeypatch.setattr(
        snapshots, "_render_card",
        lambda card: snapshots._RenderedCard(
            html=f"<div>{card}</div>", generated_at=snapshots._utc_now(),
            home_source={"fake": card},
        ),
    )
    monkeypatch.setattr(
        home_projection, "project_home_module",
        lambda card, source, *, generated_at, ingestion_state=None: _minimal_payload(
            CARD_HOME_MODULES[card], generated_at
        ),
    )

    def fail_after(*args, **kwargs):
        raise home_snapshots.HomeSnapshotPublishError(
            "directory sync failed", phase="after_replace", replaced=True,
        )

    monkeypatch.setattr(home_snapshots, "write_home_module_snapshot", fail_after)
    result = snapshots.build_realtime_dashboard_snapshots(
        snapshot_dir=directory, db_path=database,
    )
    assert result["ok"] == ["briefing", "realtime", "event_radar"]
    assert result["failed"] == [] and result["deferred"] == []
    summary = result["home_projection"]
    assert summary["failed"] == ["briefing", "event_changes", "news"]
    assert set(summary["artifact_state"].values()) == {"new_visible_unconfirmed"}
    for card in ("briefing", "realtime", "event_radar"):
        assert snapshots.read_dashboard_snapshot(
            card, snapshot_dir=directory, db_path=database,
            expected_release_version=VERSION,
        ) is not None


@pytest.mark.parametrize("module", ["news", "briefing", "event_changes"])
def test_projection_rejects_unencoded_whitespace_in_every_public_url(module):
    from home_contract_fixture import (
        GENERATED_AT, INVALID_URL, VALID_URL, projection_sources,
    )

    card, source, ingestion = projection_sources(VALID_URL)[module]
    valid = home_projection.project_home_module(
        card, source, generated_at=GENERATED_AT, ingestion_state=ingestion,
    )
    assert VALID_URL in json.dumps(valid, ensure_ascii=False)
    card, invalid_source, ingestion = projection_sources(INVALID_URL)[module]
    with pytest.raises(home_projection.HomeProjectionError) as raised:
        home_projection.project_home_module(
            card, invalid_source, generated_at=GENERATED_AT, ingestion_state=ingestion,
        )
    assert INVALID_URL not in str(raised.value)


@pytest.mark.parametrize("card,module", [
    ("briefing", "briefing"),
    ("realtime", "news"),
    ("event_radar", "event_changes"),
])
def test_invalid_whitespace_url_preserves_previous_and_only_degrades_its_module(
    projection_env, monkeypatch, card, module,
):
    import sse_engine
    from home_contract_fixture import (
        INVALID_URL, NOW, projection_sources,
    )

    directory, database = projection_env
    stamp = "2026-12-19T09:59:50+08:00"
    for other in ("news", "briefing", "event_changes"):
        _write_valid(directory, other, stamp)
    target = directory / home_snapshots._ARTIFACT_FILES[module]
    before = target.read_bytes()
    selected_card, source, ingestion = projection_sources(INVALID_URL)[module]
    assert selected_card == card
    rendered = snapshots._RenderedCard(
        html="<div>candidate</div>",
        generated_at="2026-12-19T10:00:05+08:00",
        home_source=source,
    )
    monkeypatch.setattr(snapshots, "_render_card", lambda _card: rendered)
    monkeypatch.setattr(snapshots, "_utc_now", lambda: "2026-12-19T10:00:10+08:00")
    monkeypatch.setattr(
        sse_engine, "prepend_realtime_ingestion_coverage",
        lambda html: (html, "complete"),
    )
    report = {}
    snapshot = snapshots._build_one_dashboard_snapshot(
        card, snapshot_dir=directory, db_path=database, projection_report=report,
    )
    assert snapshot["html"]
    assert report["status"] == "failed"
    assert report["artifact_state"] == "previous_preserved"
    assert target.read_bytes() == before
    read = _read(directory, module)
    assert read["module_payload"]["generated_at"] == stamp

    target.unlink()
    second_report = {}
    snapshots._build_one_dashboard_snapshot(
        card, snapshot_dir=directory, db_path=database, projection_report=second_report,
    )
    assert second_report["status"] == "failed"
    assert not target.exists()
    response = home_snapshots.build_home_response(
        now=NOW, snapshot_dir=directory, expected_release_version=VERSION,
    )
    assert response["status"] == 200
    body = response["body"]
    assert body["modules"][module] == {
        "state": "unavailable", "generated_at": None, "ingestion_state": None, "data": None,
    }
    for other in ("news", "briefing", "event_changes"):
        if other != module:
            assert body["modules"][other]["state"] == "ready"
