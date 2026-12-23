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


def _ctx(client, *, remote="127.0.0.1", trusted=False, header=None, path="/dashboard/ops"):
    def make():
        from flask import request
        assert request.path == path
        return app_ctx
    return None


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
