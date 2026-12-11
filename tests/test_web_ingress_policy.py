"""Prove default web ingress fails closed; public publish needs opt-in + auth."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
import yaml

from services import web_ingress_policy as policy


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SESSION_SECRET = "dashboard-session-secret-for-tests-only-0123456789"
API_KEY = "test-api-key-not-for-production-use-0001"


def test_default_compose_cannot_be_read_from_non_loopback_bind():
    compose = yaml.safe_load(
        (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    )
    hosts = policy.published_hosts_from_compose_ports(
        compose["services"]["ai-filter-web"]["ports"]
    )
    assert hosts == ["127.0.0.1"]
    assert policy.non_loopback_publish_hosts(hosts) == []
    ok, detail = policy.evaluate_host_publish_policy(
        published_hosts=hosts, allow_public=False, auth_ready=False
    )
    assert ok is True
    assert "loopback-only" in detail


@pytest.mark.parametrize(
    "ports,expected_exposed",
    [
        (["5000:5000"], ["0.0.0.0"]),
        (["0.0.0.0:5000:5000"], ["0.0.0.0"]),
        (["172.17.0.1:5000:5000"], ["172.17.0.1"]),
        (
            ["127.0.0.1:5000:5000", "172.17.0.1:5000:5000"],
            ["172.17.0.1"],
        ),
    ],
)
def test_non_loopback_compose_forms_are_treated_as_public(ports, expected_exposed):
    hosts = policy.published_hosts_from_compose_ports(ports)
    assert policy.non_loopback_publish_hosts(hosts) == expected_exposed
    ok, detail = policy.evaluate_host_publish_policy(
        published_hosts=hosts, allow_public=False, auth_ready=True
    )
    assert ok is False
    assert "allow_public_web_ingress" in detail


def test_bridge_overlay_requires_explicit_opt_in_and_browser_auth(monkeypatch):
    overlay = yaml.safe_load((PROJECT_ROOT / "docker-compose.host-gateway.yml").read_text())
    env = overlay["services"]["ai-filter-api"]["environment"]
    key = "AI_FILTER_ALLOW_PUBLIC_WEB_INGRESS"
    assert env[key] == "${AI_FILTER_ALLOW_PUBLIC_WEB_INGRESS:-}"
    monkeypatch.setenv("AI_FILTER_PUBLIC_BIND_REQUIRED", env["AI_FILTER_PUBLIC_BIND_REQUIRED"])
    monkeypatch.setenv(key, "")
    monkeypatch.setattr("routes.browser_auth.browser_login_ready", lambda: True)
    with pytest.raises(RuntimeError, match="allow_public_web_ingress"):
        policy.enforce_merged_public_web_ingress({})
    policy.enforce_merged_public_web_ingress({"security": {"allow_public_web_ingress": True}})
    monkeypatch.setenv(key, "1")
    monkeypatch.setattr("routes.browser_auth.browser_login_ready", lambda: False)
    with pytest.raises(RuntimeError, match="dashboard"):
        policy.enforce_merged_public_web_ingress({})
    monkeypatch.setattr("routes.browser_auth.browser_login_ready", lambda: True)
    policy.enforce_merged_public_web_ingress({})


def test_public_opt_in_without_dashboard_auth_fails():
    ok, detail = policy.evaluate_host_publish_policy(
        published_hosts=["172.17.0.1"],
        allow_public=True,
        auth_ready=False,
    )
    assert ok is False
    assert "dashboard authentication" in detail


def test_public_opt_in_with_dashboard_auth_passes():
    ok, detail = policy.evaluate_host_publish_policy(
        published_hosts=["172.17.0.1"],
        allow_public=True,
        auth_ready=True,
    )
    assert ok is True
    assert "dashboard authentication" in detail


def test_allow_public_reads_merged_env_not_yaml_alone(monkeypatch, tmp_path):
    """Startup must honor env opt-in even when the packaged YAML stays false."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "security:\n  allow_public_web_ingress: false\n  api_key: ''\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AI_FILTER_CONFIG_PATH", str(config_path))
    monkeypatch.delenv("AI_FILTER_ALLOW_PUBLIC_WEB_INGRESS", raising=False)

    from core.config import load_config

    cfg = load_config()
    assert cfg["security"]["allow_public_web_ingress"] is False
    assert policy.public_web_ingress_allowed(cfg) is False

    monkeypatch.setenv("AI_FILTER_ALLOW_PUBLIC_WEB_INGRESS", "1")
    cfg = load_config()
    assert cfg["security"]["allow_public_web_ingress"] is True
    assert policy.public_web_ingress_allowed(cfg) is True


def test_enforce_merged_public_ingress_requires_browser_login_ready(
    monkeypatch, tmp_path
):
    import routes.browser_auth as browser_auth

    monkeypatch.setenv("AI_FILTER_ALLOW_PUBLIC_WEB_INGRESS", "1")
    monkeypatch.delenv("AI_FILTER_SESSION_SECRET", raising=False)
    monkeypatch.delenv("AI_FILTER_SESSION_SECRET_FILE", raising=False)
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "security:\n  allow_public_web_ingress: false\n  api_key: ''\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AI_FILTER_CONFIG_PATH", str(config_path))
    monkeypatch.setenv("AI_FILTER_API_KEY", API_KEY)
    monkeypatch.setattr(
        browser_auth, "_security_cfg", lambda: {"api_key": API_KEY}
    )

    from core.config import load_config

    cfg = load_config()
    with pytest.raises(RuntimeError, match="allow_public_web_ingress"):
        policy.enforce_merged_public_web_ingress(cfg)

    monkeypatch.setenv("AI_FILTER_SESSION_SECRET", SESSION_SECRET)
    policy.enforce_merged_public_web_ingress(load_config())


def test_gunicorn_hook_validates_merged_public_ingress(monkeypatch, tmp_path):
    path = PROJECT_ROOT / "gunicorn.conf.py"
    spec = importlib.util.spec_from_file_location("gunicorn_conf_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    monkeypatch.setenv("AI_FILTER_ALLOW_PUBLIC_WEB_INGRESS", "1")
    monkeypatch.setenv("AI_FILTER_API_KEY", API_KEY)
    monkeypatch.delenv("AI_FILTER_SESSION_SECRET", raising=False)
    monkeypatch.delenv("AI_FILTER_SESSION_SECRET_FILE", raising=False)
    config_path = tmp_path / "config.yaml"
    config_path.write_text("security:\n  api_key: ''\n", encoding="utf-8")
    monkeypatch.setenv("AI_FILTER_CONFIG_PATH", str(config_path))
    monkeypatch.setattr(
        "routes.shared._security_cfg",
        lambda: {"api_key": API_KEY},
    )
    monkeypatch.setattr(
        "routes.browser_auth._security_cfg",
        lambda: {"api_key": API_KEY},
    )

    class _Worker:
        production_slot = (0, 0)

    with pytest.raises(RuntimeError, match="allow_public_web_ingress|dashboard"):
        module.post_worker_init(_Worker())


def test_doctor_web_ingress_fails_when_compose_publishes_bridge_without_opt_in(
    monkeypatch, tmp_path
):
    from ops import ai_filter_ops_check as monitor
    from tests.test_ops_monitor import _settings

    compose = tmp_path / "docker-compose.yml"
    compose.write_text(
        "services:\n  ai-filter-web:\n    ports:\n"
        '      - "172.17.0.1:5000:5000"\n',
        encoding="utf-8",
    )
    settings = _settings(tmp_path, root=tmp_path)
    monkeypatch.setenv("OPS_COMPOSE_FILE", str(compose))
    monkeypatch.delenv("AI_FILTER_ALLOW_PUBLIC_WEB_INGRESS", raising=False)
    monkeypatch.setattr(monitor, "_live_web_publish_hosts", lambda _settings: None)

    result = monitor.check_web_ingress(settings, 1)
    assert result.ok is False
    assert result.name == "web_ingress"
    assert "allow_public_web_ingress" in result.detail
    assert SESSION_SECRET not in result.detail
    assert API_KEY not in result.detail


def test_doctor_web_ingress_passes_loopback_compose_without_public_opt_in(
    monkeypatch, tmp_path
):
    from ops import ai_filter_ops_check as monitor
    from tests.test_ops_monitor import _settings

    compose = tmp_path / "docker-compose.yml"
    compose.write_text(
        "services:\n  ai-filter-web:\n    ports:\n"
        '      - "127.0.0.1:5000:5000"\n',
        encoding="utf-8",
    )
    settings = _settings(tmp_path, root=tmp_path)
    monkeypatch.setenv("OPS_COMPOSE_FILE", str(compose))
    monkeypatch.delenv("AI_FILTER_ALLOW_PUBLIC_WEB_INGRESS", raising=False)
    monkeypatch.setattr(monitor, "_live_web_publish_hosts", lambda _settings: None)

    result = monitor.check_web_ingress(settings, 1)
    assert result.ok is True
    assert "loopback-only" in result.detail


@pytest.fixture
def auth_dashboard(monkeypatch):
    """Local copy of the browser-auth harness (distinct fixture name for ruff)."""
    import app as app_module
    import routes.browser_auth as browser_auth
    import routes.shared as shared
    from tests.test_dashboard_browser_auth import API_KEY, SESSION_SECRET

    monkeypatch.setenv("AI_FILTER_NEWS_HOME_ORIGIN", "https://news.example.test")
    monkeypatch.setenv(
        "AI_FILTER_PUBLIC_DASHBOARD_ORIGIN", "https://dashboard.example.test"
    )
    security = {"api_key": API_KEY, "allow_query_api_key": True}
    monkeypatch.setenv("AI_FILTER_SESSION_SECRET", SESSION_SECRET)
    monkeypatch.delenv("AI_FILTER_SESSION_SECRET_FILE", raising=False)
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SESSION_TTL_SECONDS", "28800")
    monkeypatch.setattr(browser_auth, "_security_cfg", lambda: security)
    monkeypatch.setattr(shared, "_security_cfg", lambda: security)
    monkeypatch.setattr(
        browser_auth, "_consume_login_attempt", lambda _secret: (True, 1)
    )
    monkeypatch.setattr(browser_auth, "_clear_login_attempts", lambda _secret: None)
    active = set()
    monkeypatch.setattr(
        browser_auth,
        "_store_session",
        lambda _secret, session_id: active.add(session_id),
    )
    monkeypatch.setattr(
        browser_auth,
        "_session_record_valid",
        lambda _secret, session_id: session_id in active,
    )
    monkeypatch.setattr(
        browser_auth,
        "_revoke_session",
        lambda _secret, session_id: active.discard(session_id),
    )
    app_module.app.config["TESTING"] = True
    app_module.init_db()
    with app_module.app.test_client() as client:
        yield client, security


def test_old_session_cannot_bypass_after_auth_required(auth_dashboard):
    """Leftover session cookie must not keep working after auth material rotates."""
    from tests.test_dashboard_browser_auth import BASE_URL, _login

    client, security = auth_dashboard
    assert _login(client).status_code == 303
    # Session cookie remains on the test client; rotating api_key must lock it out.
    security["api_key"] = "rotated-api-key-must-invalidate-old-session-0002"
    blocked = client.get(
        "/dashboard",
        base_url=BASE_URL,
        headers={"Accept": "text/html"},
    )
    assert blocked.status_code in {302, 303, 401}
    location = blocked.headers.get("Location", "")
    body = blocked.get_data(as_text=True).lower()
    assert (
        "/dashboard/login" in location
        or "login" in body
        or "unauthorized" in body
    )
