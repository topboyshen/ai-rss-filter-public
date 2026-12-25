import pytest
from flask import Flask

from routes import ops_dashboard_routes as ops_routes
from services import ops_service_probes


@pytest.fixture()
def app():
    app = Flask(__name__, template_folder="../templates")
    app.register_blueprint(ops_routes.ops_dashboard_bp)
    app.testing = True
    return app


@pytest.mark.parametrize(
    "remote, trusted, header, allowed",
    [
        ("127.0.0.1", False, None, True),
        ("::1", False, None, True),
        ("100.100.1.2", False, None, True),
        ("172.19.0.2", False, None, True),
        ("10.1.2.3", False, None, True),
        ("192.168.1.9", False, None, True),
        ("8.8.8.8", False, None, False),
        ("172.17.0.1", True, None, False),
        ("172.17.0.1", True, "8.8.8.8", False),
        ("172.17.0.1", True, "100.100.1.2", True),
        ("172.17.0.1", True, "garbage", False),
        ("not-an-ip", False, None, False),
    ],
)
def test_ops_network_guard_requires_observed_client_and_legacy_ranges(app, monkeypatch, remote, trusted, header, allowed):
    monkeypatch.setattr(ops_routes, "request_from_trusted_proxy", lambda: trusted)
    headers = {"X-AI-Filter-Client-IP": header} if header is not None else {}
    environ = {"REMOTE_ADDR": remote}
    with app.test_request_context("/dashboard/ops", headers=headers, environ_base=environ):
        assert ops_routes.ops_network_allowed() is allowed


def test_ops_page_denies_public_before_auth_and_renders_for_authenticated_allowed(app, monkeypatch):
    calls = []
    page_data = {
        "generated_at": "x", "release_version": "v",
        "ops_summary": {"status_text": "正常运行", "status_note": "note", "last_refresh": "-", "pass_rate": "0%", "pass_detail": "0/0", "savings_rate": "0%", "api_detail": "0"},
        "host": {"checked_at": "-", "cpu": "未知", "memory": "未知", "disk": "未知", "users": "未知"},
        "services": [], "news": {"status": "ok", "label": "正常", "detail": "d", "last_full": "-", "attempt_time": "-", "attempt_result": "-"},
        "queue": {"status": "ok", "label": "正常", "detail": "d"},
        "market": [{"title": "收盘采集", "status": "ok", "label": "正常", "trade_date": "2026-12-23", "completed_at": "-", "origin": "collector_last.json", "detail": "收据"}],
        "host_service": {"status": "ok", "label": "ok", "detail": "d", "checked_at": "-", "checks": []},
        "attention": [], "feeds": [],
        "source_observations": [{"label": "财联社电报", "degraded": False, "note": "", "items": [{"title": "运维观察样例", "url": "", "score": "8.0", "observed": False}]}],
        "links": {k: "" for k in ("reading", "reading_quality", "reading_events", "dashboard", "events", "today", "briefing", "quotes", "reading_research", "miniflux", "rsshub", "health", "readiness", "rsshub_health", "miniflux_health", "status", "digest")},
    }
    monkeypatch.setattr(ops_routes, "build_ops_page_data", lambda: (calls.append(1) or page_data))
    monkeypatch.setattr(ops_routes, "request_from_trusted_proxy", lambda: False)
    client = app.test_client()
    with client:
        public = client.get("/dashboard/ops", environ_base={"REMOTE_ADDR": "8.8.8.8"}, headers={"Accept": "text/html"})
        assert public.status_code == 403
        assert calls == []
        monkeypatch.setattr(ops_routes, "get_dashboard_auth", lambda: None)
        anon = client.get("/dashboard/ops", environ_base={"REMOTE_ADDR": "127.0.0.1"}, headers={"Accept": "text/html"}, base_url="https://ai.example.invalid")
        assert anon.status_code == 302
        assert "/dashboard/login" in anon.headers["Location"]
        assert "next=/dashboard/ops" in anon.headers["Location"] or "next=%2Fdashboard%2Fops" in anon.headers["Location"]

        class Auth:
            kind = "session"
            csrf_token = "csrf"
        monkeypatch.setattr(ops_routes, "get_dashboard_auth", lambda: Auth())
        rendered = client.get("/dashboard/ops", environ_base={"REMOTE_ADDR": "127.0.0.1"}, headers={"Accept": "text/html"}, base_url="https://ai.example.invalid")
        assert rendered.status_code == 200
        body = rendered.get_data(as_text=True)
        assert "私有运维面板" in body and "主机资源" in body and "分源观察" in body
        assert "运维观察样例" in body and "评分 8.0" in body
        assert 'id="news-status"' in body and 'id="source-health"' in body
        assert 'id="market-close-details"' in body and "收盘收据详情" in body
        assert "collector_last.json" in body
        assert rendered.headers["Cache-Control"].startswith("no-store")


def test_ops_data_endpoint_requires_auth_and_never_exposes_probe_urls(app, monkeypatch):
    monkeypatch.setattr(ops_routes, "request_from_trusted_proxy", lambda: False)
    monkeypatch.setattr(ops_routes, "get_dashboard_auth", lambda: None)
    client = app.test_client()
    assert client.get("/dashboard/ops/data", environ_base={"REMOTE_ADDR": "8.8.8.8"}).status_code == 403
    assert client.get("/dashboard/ops/data", environ_base={"REMOTE_ADDR": "127.0.0.1"}).status_code == 401

    class Auth:
        kind = "session"
        csrf_token = "csrf"
    monkeypatch.setattr(ops_routes, "get_dashboard_auth", lambda: Auth())
    monkeypatch.setattr(ops_routes, "build_ops_page_data", lambda: {"generated_at": "x", "services": [{"label": "阅读站", "status": "ok"}]})
    response = client.get("/dashboard/ops/data", environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert response.status_code == 200
    assert response.get_json()["services"][0]["label"] == "阅读站"
    assert response.headers["Cache-Control"].startswith("no-store")
    assert client.get("/dashboard/ops/data?x=1", environ_base={"REMOTE_ADDR": "127.0.0.1"}).status_code == 400


def test_service_probe_unconfigured_is_unknown_and_reset(monkeypatch):
    ops_service_probes._reset_for_tests()
    for key in ("AI_FILTER_NPM_PROBE_URL", "AI_FILTER_READING_PROBE_URL", "AI_FILTER_MINIFLUX_PROBE_URL", "AI_FILTER_RSSHUB_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AI_FILTER_WEB_BASE_URL", "http://127.0.0.1:9")
    probes = ops_service_probes.collect_service_probes(now=1234.0)
    by_key = {item["key"]: item for item in probes}
    assert by_key["npm"]["status"] == "unknown"
    assert by_key["reading"]["status"] == "unknown"
    assert by_key["miniflux"]["status"] == "unknown"
    assert by_key["rsshub"]["status"] == "unknown"
    assert "url" not in by_key["npm"]
    assert all("http" not in str(item) for item in probes)
    ops_service_probes._reset_for_tests()


def test_build_ops_page_data_reads_snapshot_metrics_and_six_observations(tmp_path, monkeypatch):
    import json
    from services import ops_dashboard_page as ops_page
    from db import database as database_module

    now = 1_800_000_000
    db_path = tmp_path / "cache.db"
    db_path.write_bytes(b"")
    ops_dir = tmp_path / "ops"
    ops_dir.mkdir()
    (ops_dir / "host_status.json").write_text(json.dumps({
        "version": 2, "producer": "ai-filter-ops-check",
        "started_at": now - 120, "completed_at": now - 60,
        "release_ref": "my-ai-filter:test",
        "checks": [
            {"name": name, "status": "PASS"}
            for name in (
                "release_containers", "metrics", "notification_transport",
                "event_enrichment", "db_maintenance", "market_timer",
                "market_history", "trading_calendar", "root_disk",
                "backup", "restore_drill", "offsite_upload", "web_ingress",
                "handoff_capacity", "restore_gate",
            )
        ],
        "metrics": {"host": {
            "cpu_count": 2, "cpu_usage_pct": 12.5,
            "load_1m": 0.2, "load_5m": 0.1, "load_15m": 0.1,
            "memory_total_bytes": 4096, "memory_available_bytes": 2048,
            "memory_used_bytes": 2048, "disk_mount": "/",
            "disk_total_bytes": 10000, "disk_used_bytes": 5000,
            "disk_free_bytes": 5000, "logged_in_users": 1,
            "collected_at": now - 61,
        }},
    }), encoding="utf-8")
    monkeypatch.setattr(database_module, "DB_PATH", str(db_path))
    monkeypatch.setattr(ops_page, "_cfg", lambda: {})
    monkeypatch.setattr(ops_page, "_staleness_info", lambda cfg: {
        "stale": False, "degraded": False, "last_full_refresh_at": "2026-12-22T09:38:11",
        "last_attempt": {"status": "success", "finished_at": now - 300,
                         "enabled_sources": 2, "succeeded_sources": 2,
                         "partial_sources": 0, "failed_sources": 0},
    })
    monkeypatch.setattr(ops_page, "is_refresh_job_running", lambda: False)
    monkeypatch.setattr(ops_page.DB, "get_stats", lambda: (10, 2, 3, 1, 1, 1, 1, 9))
    monkeypatch.setattr(ops_page, "release_version", lambda: "my-ai-filter:test")
    monkeypatch.setattr(ops_page, "collect_service_probes", lambda now=None: [])
    row = ("https://example.invalid/a", "观察条目", "原始标题", 8.5, "", "", "", now - 10)
    monkeypatch.setattr(ops_page.DB, "get_entries_for_cached_rss", lambda cfg, **kw: [row, row])
    monkeypatch.setattr(ops_page.DB, "get_recent_entries_for_feed_preview", lambda cfg, **kw: [])
    from services import dashboard_ops
    monkeypatch.setattr(dashboard_ops, "release_version", lambda: "my-ai-filter:test")
    import routes.dashboard_routes as dashboard_routes
    monkeypatch.setattr(dashboard_routes, "_ops_cached_value", lambda key, ttl, loader: ([], {}))
    monkeypatch.setattr(dashboard_routes, "_get_feed_health_snapshot", lambda: ([], {}))

    data = ops_page.build_ops_page_data(now=now)
    assert data["host"]["available"] is True
    assert "12.5%" in data["host"]["cpu"]
    assert "1 个登录用户" in data["host"]["users"]
    assert len(data["source_observations"]) == 3
    assert [len(item["items"]) for item in data["source_observations"]] == [2, 2, 2]
    assert all(item["items"][0]["title"] for item in data["source_observations"])
    assert all(item["degraded"] is False for item in data["source_observations"])
    assert data["ops_summary"]["pass_rate"] == "90.0%"
    assert data["ops_summary"]["last_refresh"] == "12-22 09:38"


def test_ops_page_formatting_and_host_metric_views():
    from services import ops_dashboard_page as ops_page

    assert ops_page._bytes_text("bad") == "未知"
    assert ops_page._bytes_text(0) == "0 B"
    assert ops_page._bytes_text(1536) == "1.5 KiB"
    assert ops_page._bytes_text(1024 ** 2 * 3) == "3.0 MiB"
    assert ops_page._bytes_text(1024 ** 3 * 2) == "2.0 GiB"
    assert ops_page._bytes_text(1024 ** 4 * 2) == "2.0 TiB"
    assert ops_page._ratio_text(True, 10) == "未知"
    assert ops_page._ratio_text(1, 0) == "未知"
    assert ops_page._ratio_text(1, 4) == "25.0%"
    assert ops_page._freshness_time_text(None) == "无记录"
    assert ops_page._freshness_time_text("") == "无记录"
    assert ops_page._freshness_time_text("not-a-date") == "无记录"
    assert ops_page._freshness_time_text(0) == "01-01 08:00"
    assert ops_page._freshness_time_text("0") == "01-01 08:00"
    assert ops_page._freshness_time_text("2026-12-22T09:38:11+00:00") == "12-22 17:38"
    assert ops_page._freshness_time_text("2026-12-22T09:38:11") == "12-22 09:38"
    assert ops_page._host_metrics_view(None)["available"] is False
    unknown = ops_page._host_metrics_view({"host": {"cpu_count": 0, "cpu_usage_pct": None,
                                                    "memory_total_bytes": 0, "disk_total_bytes": 0,
                                                    "logged_in_users": -1, "collected_at": 0}})
    assert unknown["cpu"] == "未知" and unknown["memory"] == "未知" and unknown["disk"] == "未知"
    assert unknown["users"] == "未知" and unknown["checked_at"] == "未知"
    valid = ops_page._host_metrics_view({"host": {
        "cpu_count": 2, "cpu_usage_pct": 12.5, "load_1m": 0.2, "load_5m": 0.1, "load_15m": 0.1,
        "memory_total_bytes": 4096, "memory_used_bytes": 2048,
        "disk_total_bytes": 1000, "disk_used_bytes": 500,
        "logged_in_users": 2, "collected_at": 1_800_000_000,
    }})
    assert valid["available"] is True and "50.0%" in valid["memory"] and "2 个登录用户" in valid["users"]
    assert valid["checked_at"] != "未知"


def test_feed_rows_age_buckets_and_malformed_rows(monkeypatch):
    from services import ops_dashboard_page as ops_page
    import routes.dashboard_routes as dashboard_routes

    now = 1_800_000_000
    rows = [
        ("short",),
        ("https://a.invalid", "源A", now - 10, 1, 1, 0, 3, 2, 8.5, "", 0, now - 10),
        ("https://b.invalid", None, now - 300, 1, 0, 1, 1, 0, None, "err", 2, now - 300),
        ("https://c.invalid", "源C", now - 5000, 1, 1, 0, 1, 1, 9.0, "", 0, now - 5000),
        ("https://d.invalid", "源D", now - 200000, 1, 1, 0, 1, 1, 9.0, "", 0, now - 200000),
        ("https://e.invalid", "源E", 0, 1, 1, 0, 1, 1, 9.0, "", 0, 0),
    ]
    details = {"https://a.invalid": {"rate_text": "66.7%", "threshold": 1, "breakdown_text": "明细", "zero_output_reason": "原因"}}
    monkeypatch.setattr(dashboard_routes, "_ops_cached_value", lambda key, ttl, loader: (rows, details))
    monkeypatch.setattr(dashboard_routes, "_feed_health_badge", lambda *args: ("正常", "#0", "#1"))
    monkeypatch.setattr(ops_page, "feed_data_health", lambda row, cfg: {})
    result = ops_page._feed_rows({}, now)
    assert [item["age"] for item in result] == ["刚刚", "5分钟前", "1小时前", "2天前", "无数据"]
    assert result[0]["rate_text"] == "66.7%" and result[1]["has_error"] is True
    assert result[1]["avg_score"] == "—" and result[2]["name"] == "源C"


def test_source_observations_fallback_skip_and_failure(monkeypatch):
    from services import ops_dashboard_page as ops_page

    now = 1_800_000_000
    long_title = "标" * 120
    def cached(cfg, **kw):
        if kw["feed_url"].endswith("/cls/telegraph/watch"):
            return [
                ("https://ok.invalid/a", long_title, "", 8.5, "", "", "", now - 1),
                ("http://[bad", "坏链接", "", "bad", "", "", "", now - 2),
                ("short",),
                ("https://skip.invalid", "skip \ufffd", "", 8.0, "", "", "", now - 3),
            ]
        if kw["feed_url"].endswith("/wallstreetcn/live"):
            raise RuntimeError("cache down")
        return []
    monkeypatch.setattr(ops_page.DB, "get_entries_for_cached_rss", staticmethod(cached))
    monkeypatch.setattr(ops_page.DB, "get_recent_entries_for_feed_preview", lambda cfg, **kw: [])
    monkeypatch.setattr(ops_page, "format_article_display_title", lambda title, raw: title or raw)
    monkeypatch.setattr(ops_page, "plain_text_from_markup", lambda text: text or "")
    result = ops_page._source_observations({}, now)
    assert len(result) == 3
    assert len(result[0]["items"]) == 2 and result[0]["items"][0]["title"].endswith("…")
    assert result[0]["items"][1]["url"] == "" and result[0]["items"][1]["score"] == "--"
    assert result[1]["degraded"] is True and result[1]["note"] == "缓存读取失败，当前观察不可用"
    assert result[2]["degraded"] is True and result[2]["items"] == []


def test_ops_links_validation_and_build_state_branches(monkeypatch, tmp_path):
    from services import ops_dashboard_page as ops_page
    from db import database as database_module

    assert ops_page._valid_public_url(None) == ""
    assert ops_page._valid_public_url("ftp://x.invalid") == ""
    assert ops_page._valid_public_url("https://user:pass@x.invalid") == ""
    assert ops_page._valid_public_url("https://x.invalid/?a=1") == ""
    assert ops_page._valid_public_url("https://x.invalid/#f") == ""
    assert ops_page._valid_public_url("http://[bad") == ""
    assert ops_page._valid_public_url("https://x.invalid/base/") == "https://x.invalid/base"
    monkeypatch.setattr(ops_page, "dashboard_origin", lambda: "https://admin.example.test")
    monkeypatch.setattr(ops_page, "reading_url", lambda: "https://reading.example.test/")
    monkeypatch.setenv("AI_FILTER_RSSHUB_PUBLIC_URL", "https://rss.example.test/")
    monkeypatch.setenv("AI_FILTER_MINIFLUX_PUBLIC_URL", "bad-url")
    links = ops_page._links()
    assert links["dashboard"] == "https://admin.example.test/dashboard"
    assert links["reading_events"] == "https://reading.example.test/events"
    assert links["rsshub_health"] == "https://rss.example.test/healthz"
    assert links["miniflux"] == "" and links["digest"].startswith("https://admin.example.test/digest")

    monkeypatch.setattr(database_module, "DB_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setattr(ops_page, "_cfg", lambda: {})
    monkeypatch.setattr(ops_page, "release_version", lambda: "my-ai-filter:test")
    monkeypatch.setattr(ops_page.DB, "get_stats", lambda: None)
    monkeypatch.setattr(ops_page, "_feed_rows", lambda cfg, now: [])
    monkeypatch.setattr(ops_page, "_source_observations", lambda cfg, now: [])
    import routes.dashboard_routes as dashboard_routes
    monkeypatch.setattr(dashboard_routes, "_ops_cached_value", lambda key, ttl, loader: ([], {}))
    service = {"status": "ok", "label": "ok", "detail": "d", "checked_at": "-",
               "checks": [{"name": "release_containers", "label": "检查通过"}]}
    monkeypatch.setattr(ops_page, "collect_service_probes", lambda now=None: [{"key": "process", "label": "进程", "status": "ok", "label_text": "可访问", "detail": "HTTP 200", "latency_ms": 1, "checked_at": int(now), "note": "n"}])
    monkeypatch.setattr(ops_page, "build_dashboard_ops", lambda *a, **k: {
        "service": service, "news": {"status": "ok", "label": "正常", "detail": "d", "attempt_time": ""},
        "queue": {"status": "ok", "label": "正常", "detail": "d"},
        "attention": [], "market": [],
    })
    for stale, degraded, running, expected in [
        (False, False, True, "刷新中"), (True, False, False, "数据过期"),
        (False, True, False, "部分源异常"), (False, False, False, "运行正常"),
    ]:
        monkeypatch.setattr(ops_page, "_staleness_info", lambda cfg, s=stale, d=degraded: {"stale": s, "degraded": d, "last_full_refresh_at": None})
        monkeypatch.setattr(ops_page, "is_refresh_job_running", lambda r=running: r)
        data = ops_page.build_ops_page_data(now=1_800_000_000)
        assert data["ops_summary"]["status_text"] == expected
        assert data["ops_summary"]["pass_rate"] == "0.0%"
        assert "宿主发布与容器检查" in data["services"][0]["note"]
        assert len(data["ops_summary"]["api_detail"]) > 0
