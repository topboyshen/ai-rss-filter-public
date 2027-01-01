"""Read-only GET /api/v1/home contract, caching and artifact validation."""

from __future__ import annotations

import copy
import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from flask import Flask

from services import dashboard_snapshots as snapshots_store
from services import home_projection, home_snapshots

TZ = ZoneInfo("Asia/Shanghai")
VERSION = "my-ai-filter:home-api-test"
NOW_DT = datetime(2026, 12, 19, 10, 0, 0, tzinfo=TZ)
NOW = NOW_DT.timestamp()
ARTIFACT_FILES = {
    "news": "home_news.v1.json",
    "briefing": "home_briefing.v1.json",
    "event_changes": "home_event_changes.v1.json",
}


def _iso(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, TZ).isoformat(timespec="seconds")


def _news_data() -> dict:
    return {
        "fresh_count": 1,
        "fallback_count": 0,
        "items": [{
            "event_id": "11111111-1111-4111-8111-111111111111",
            "title": "澄川材料披露储能新线试产进度，量产时间仍待确认",
            "url": "https://news.example/trial",
            "source": "示例市产业通讯",
            "first_seen_at": "2026-12-19T09:30:00+08:00",
            "importance_score": 8.7,
            "direction": "中性",
            "section": "fresh_strong",
            "reason": "强信号 · 统一强信号 ≥8.5",
            "uncertainty": "评分来源：当前评分契约",
        }],
    }


def _briefing_data() -> dict:
    return {
        "period_hours": 24,
        "themes": [{
            "theme_display_name": "储能项目进展",
            "importance": 8.3,
            "direction": "中性",
            "source_confirmation": "两条报道分别涉及试产和招标，转载关系未核验。",
            "articles": [{
                "title": "澄川材料披露储能新线试产进度，量产时间仍待确认",
                "url": "https://news.example/trial",
                "source": "news.example",
                "first_seen_at": "2026-12-19T09:12:00+08:00",
            }],
        }],
        "market_background": [{
            "label": "方向关系", "value": "双轴独立观察", "note": "非当日涨跌判断",
        }],
    }


def _event_data(report_date: str = "2026-12-19", week: str = "2026-12-14") -> dict:
    return {
        "report_date": report_date,
        "week": week,
        "cutoff": "2026-12-19T15:29:50+08:00" if report_date == "2026-12-19"
        else "2026-12-18T15:29:50+08:00",
        "data_state": "ok",
        "highlights": [{
            "event_id": "11111111-1111-4111-8111-111111111111",
            "title": "澄川材料披露储能新线试产进度，量产时间仍待确认",
            "block": "new",
            "correction_kind": "",
            "change": "首次出现（此前 7 天内无同标题记录）",
            "priority": 8.7,
            "latest_at": "2026-12-19T15:12:00+08:00",
            "companies": ["澄川材料"],
            "sources": [{"url": "https://news.example/trial", "publisher": "news.example"}],
        }],
        "corrections": [{
            "event_id": "22222222-2222-4222-8222-222222222222",
            "title": "示例市否认储能示范项目已暂停招标",
            "block": "correction",
            "correction_kind": "denial",
            "change": "今日出现否认/更正",
            "priority": 7.6,
            "latest_at": "2026-12-19T14:36:00+08:00",
            "companies": [],
            "sources": [{"url": "https://news.example/denial", "publisher": "news.example"}],
        }],
    }


def _write(directory, module, generated_ts, data=None, ingestion="default", version=VERSION):
    if data is None:
        data = {
            "news": _news_data(), "briefing": _briefing_data(), "event_changes": _event_data(),
        }[module]
    if ingestion == "default":
        ingestion = None if module == "briefing" else "complete"
    stamp = _iso(generated_ts)
    payload = {
        "state": "ready", "generated_at": stamp,
        "ingestion_state": ingestion, "data": data,
    }
    previous = os.environ.get("AI_FILTER_ROLE")
    os.environ["AI_FILTER_ROLE"] = "worker"
    try:
        return home_snapshots.write_home_module_snapshot(
            module, payload,
            generated_at=stamp, published_at=stamp, release_version=version,
            snapshot_html_sha256="b" * 64, snapshot_dir=directory,
        )
    finally:
        if previous is None:
            os.environ.pop("AI_FILTER_ROLE", None)
        else:
            os.environ["AI_FILTER_ROLE"] = previous


def _write_raw(directory, module, content: bytes) -> None:
    directory.mkdir(mode=0o700, exist_ok=True)
    if os.name != "nt":
        directory.chmod(0o700)
    path = directory / ARTIFACT_FILES[module]
    path.write_bytes(content)
    if os.name != "nt":
        path.chmod(0o600)


def _artifact(directory, module) -> bytes:
    return (directory / ARTIFACT_FILES[module]).read_bytes()


@pytest.fixture
def api_env(tmp_path, monkeypatch):
    directory = tmp_path / "snapshots"
    monkeypatch.setenv("AI_FILTER_ROLE", "worker")
    monkeypatch.setenv("AI_FILTER_VERSION", VERSION)
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOTS", "1")
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOT_DIR", str(directory))
    monkeypatch.delenv("AI_FILTER_DASHBOARD_SNAPSHOT_MAX_AGE_SECONDS", raising=False)
    monkeypatch.setattr("db.database.DB_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setattr(home_snapshots, "_clock", lambda: NOW)
    import routes.home_routes as home_routes

    app = Flask(__name__)
    app.config["TESTING"] = True
    app.register_blueprint(home_routes.home_bp)
    return app.test_client(), directory


def _max_age(response) -> int:
    cache = response.headers["Cache-Control"]
    assert cache.startswith("public, max-age=")
    return int(cache.split("=", 1)[1])


def test_ready_home_contract_as_of_and_whitelist(api_env, monkeypatch):
    client, directory = api_env
    _write(directory, "news", NOW - 30, ingestion="complete")
    _write(directory, "briefing", NOW - 25, ingestion=None)
    _write(directory, "event_changes", NOW - 20, ingestion="incomplete")
    monkeypatch.setenv("AI_FILTER_ROLE", "web")
    response = client.get("/api/v1/home")
    assert response.status_code == 200
    assert response.content_type.startswith("application/json")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["ETag"].startswith('"') and response.headers["ETag"].endswith('"')
    assert 0 <= _max_age(response) <= 10
    body = response.get_json()
    assert set(body) == {"schema_version", "as_of", "modules"}
    assert body["schema_version"] == 1
    assert body["as_of"] == _iso(NOW - 20)
    assert set(body["modules"]) == {"news", "briefing", "event_changes"}
    for module in body["modules"].values():
        assert set(module) == {"state", "generated_at", "ingestion_state", "data"}
        assert module["state"] == "ready"
    news = body["modules"]["news"]
    assert news["ingestion_state"] == "complete"
    assert news["data"] == _news_data()
    item = news["data"]["items"][0]
    assert set(item) <= {
        "event_id", "title", "url", "source", "first_seen_at", "importance_score",
        "direction", "section", "reason", "uncertainty",
    }
    assert "feed_url" not in response.get_data(as_text=True)
    assert body["modules"]["briefing"]["ingestion_state"] is None
    assert body["modules"]["briefing"]["data"] == _briefing_data()
    event = body["modules"]["event_changes"]
    assert event["ingestion_state"] == "incomplete"
    assert event["data"] == _event_data()
    second = client.get("/api/v1/home")
    assert second.headers["ETag"] == response.headers["ETag"]
    assert second.get_data() == response.get_data()


def test_partial_and_corrupt_modules_degrade_independently(api_env, monkeypatch):
    client, directory = api_env
    _write(directory, "news", NOW - 30)
    monkeypatch.setenv("AI_FILTER_ROLE", "web")
    first = client.get("/api/v1/home")
    assert first.status_code == 200
    body = first.get_json()
    assert body["modules"]["news"]["state"] == "ready"
    for module in ("briefing", "event_changes"):
        assert body["modules"][module] == {
            "state": "unavailable", "generated_at": None, "ingestion_state": None, "data": None,
        }
    assert body["as_of"] == _iso(NOW - 30)
    _write_raw(directory, "briefing", b'{"schema":')
    _write_raw(directory, "event_changes", b"{}")
    second = client.get("/api/v1/home")
    assert second.status_code == 200
    assert second.get_json() == body
    assert second.headers["ETag"] == first.headers["ETag"]


def test_all_unavailable_returns_503_with_retry_after(api_env, monkeypatch):
    client, directory = api_env
    monkeypatch.setenv("AI_FILTER_ROLE", "web")
    empty = client.get("/api/v1/home")
    assert empty.status_code == 503
    assert empty.headers["Retry-After"] == "30"
    assert empty.headers["Cache-Control"] == "no-store"
    assert "ETag" not in empty.headers
    body = empty.get_json()
    assert body["schema_version"] == 1 and body["as_of"] is None
    assert all(module["state"] == "unavailable" for module in body["modules"].values())
    directory.mkdir(mode=0o700, exist_ok=True)
    if os.name != "nt":
        directory.chmod(0o700)
    for module in ARTIFACT_FILES:
        _write_raw(directory, module, b"not json")
    corrupt = client.get("/api/v1/home", headers={"If-None-Match": '"x"'})
    assert corrupt.status_code == 503
    assert corrupt.headers["Cache-Control"] == "no-store"
    assert corrupt.get_json() == body


def test_stale_age_and_cross_day_preserve_original_dates(api_env, monkeypatch):
    client, directory = api_env
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOT_MAX_AGE_SECONDS", "3600")
    _write(directory, "news", NOW - 3700)
    _write(directory, "briefing", NOW - 10)
    _write(directory, "event_changes", NOW - 5, data=_event_data("2026-12-18"))
    monkeypatch.setenv("AI_FILTER_ROLE", "web")
    response = client.get("/api/v1/home")
    assert response.status_code == 200
    body = response.get_json()
    assert body["modules"]["news"]["state"] == "stale"
    assert body["modules"]["news"]["data"] == _news_data()
    assert body["modules"]["briefing"]["state"] == "ready"
    event = body["modules"]["event_changes"]
    assert event["state"] == "stale"
    assert event["data"]["report_date"] == "2026-12-18"
    assert event["data"]["week"] == "2026-12-14"
    assert event["data"]["cutoff"] == "2026-12-18T15:29:50+08:00"
    assert body["as_of"] == _iso(NOW - 5)
    _write(directory, "event_changes", NOW - 4, data=_event_data())
    refreshed = client.get("/api/v1/home").get_json()
    assert refreshed["modules"]["event_changes"]["state"] == "ready"
    assert refreshed["modules"]["event_changes"]["data"]["report_date"] == "2026-12-19"


def test_future_timestamp_wrong_release_and_corrupt_hash_are_unavailable(api_env, monkeypatch):
    client, directory = api_env
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOT_MAX_AGE_SECONDS", "3600")
    _write(directory, "news", NOW - 10)
    _write(directory, "briefing", NOW + 300)
    _write(directory, "event_changes", NOW - 10, version="other-release")
    monkeypatch.setenv("AI_FILTER_ROLE", "web")
    response = client.get("/api/v1/home")
    assert response.status_code == 200
    body = response.get_json()
    assert body["modules"]["news"]["state"] == "ready"
    assert body["modules"]["briefing"]["state"] == "unavailable"
    assert body["modules"]["event_changes"]["state"] == "unavailable"
    assert body["as_of"] == _iso(NOW - 10)
    tampered = json.loads(_artifact(directory, "news").decode("utf-8"))
    tampered["module_payload"]["data"]["items"][0]["title"] = "篡改标题"
    _write_raw(directory, "news", json.dumps(tampered, ensure_ascii=False).encode("utf-8"))
    broken = client.get("/api/v1/home")
    assert broken.status_code == 503
    assert broken.get_json()["as_of"] is None


def test_etag_changes_with_state_and_conditional_get(api_env, monkeypatch):
    client, directory = api_env
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOT_MAX_AGE_SECONDS", "3600")
    _write(directory, "news", NOW - 30)
    monkeypatch.setenv("AI_FILTER_ROLE", "web")
    ready = client.get("/api/v1/home")
    etag = ready.headers["ETag"]
    cached = client.get("/api/v1/home", headers={"If-None-Match": etag})
    assert cached.status_code == 304 and cached.get_data() == b""
    assert cached.headers["ETag"] == etag
    assert cached.headers["Cache-Control"] == ready.headers["Cache-Control"]
    weak = client.get("/api/v1/home", headers={"If-None-Match": f"W/{etag}"})
    assert weak.status_code == 304
    monkeypatch.setattr(home_snapshots, "_clock", lambda: NOW + 3600)
    stale = client.get("/api/v1/home", headers={"If-None-Match": etag})
    assert stale.status_code == 200
    assert stale.get_json()["modules"]["news"]["state"] == "stale"
    stale_etag = stale.headers["ETag"]
    assert stale_etag != etag
    assert stale.get_json()["modules"]["news"]["data"] == _news_data()
    again = client.get("/api/v1/home", headers={"If-None-Match": stale_etag})
    assert again.status_code == 304


def test_cache_control_bounded_by_expiry_and_midnight(api_env, monkeypatch):
    client, directory = api_env
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOT_MAX_AGE_SECONDS", "3600")
    _write(directory, "news", NOW - 3595)
    monkeypatch.setenv("AI_FILTER_ROLE", "web")
    response = client.get("/api/v1/home")
    assert response.status_code == 200
    assert 0 <= _max_age(response) <= 5
    late = datetime(2026, 12, 19, 23, 59, 55, tzinfo=TZ).timestamp()
    monkeypatch.setattr(home_snapshots, "_clock", lambda: late)
    _write(directory, "news", late)
    _write(directory, "briefing", late)
    _write(directory, "event_changes", late, data=_event_data())
    near_midnight = client.get("/api/v1/home")
    assert near_midnight.get_json()["modules"]["event_changes"]["state"] == "ready"
    assert 0 <= _max_age(near_midnight) <= 5


def test_query_params_rejected_and_request_credentials_ignored(api_env, monkeypatch):
    client, directory = api_env
    _write(directory, "news", NOW - 30)
    monkeypatch.setenv("AI_FILTER_ROLE", "web")
    for path in ("/api/v1/home?x=1", "/api/v1/home?x=1&x=2", "/api/v1/home?x="):
        denied = client.get(path)
        assert denied.status_code == 400
        assert denied.headers["Cache-Control"] == "no-store"
        assert denied.get_json() == {"error": "unexpected_query"}
    anonymous = client.get("/api/v1/home")
    assert anonymous.status_code == 200
    for headers in (
        {"Cookie": "session=secret-cookie"},
        {"Authorization": "Bearer secret-token"},
        {"X-API-Key": "secret-key"},
        {"Cookie": "a=1", "Authorization": "Bearer t", "X-API-Key": "k"},
    ):
        response = client.get("/api/v1/home", headers=headers)
        assert response.status_code == 200
        assert response.get_data() == anonymous.get_data()
        assert response.headers["ETag"] == anonymous.headers["ETag"]
        assert "Set-Cookie" not in response.headers
    assert client.post("/api/v1/home").status_code == 405


def test_web_read_uses_no_database_model_or_writes(api_env, monkeypatch):
    client, directory = api_env
    for module, offset in (("news", 30), ("briefing", 25), ("event_changes", 20)):
        _write(directory, module, NOW - offset)
    monkeypatch.setenv("AI_FILTER_ROLE", "web")
    before = {
        path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()
    }

    def forbidden(*_args, **_kwargs):
        raise AssertionError("home web read must not compute or write")

    monkeypatch.setattr("db.database.get_connection", forbidden)
    monkeypatch.setattr("db.database.get_read_only_connection", forbidden)
    monkeypatch.setattr("services.briefing.get_briefing_articles", forbidden)
    monkeypatch.setattr("sse_engine._load_from_db", forbidden)
    monkeypatch.setattr("services.event_home_digest.load_home_event_digest", forbidden)
    monkeypatch.setattr("services.quant_market_context.get_quant_market_context", forbidden)
    monkeypatch.setattr("services.dashboard_snapshots.write_dashboard_snapshot", forbidden)
    monkeypatch.setattr("services.dashboard_snapshots._render_card", forbidden)
    monkeypatch.setattr("services.home_snapshots.write_home_module_snapshot", forbidden)
    response = client.get("/api/v1/home")
    assert response.status_code == 200
    assert response.get_json()["modules"]["news"]["state"] == "ready"
    after = {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()}
    assert after == before


def test_artifact_validation_rejects_tampered_envelopes(api_env):
    client, directory = api_env
    _write(directory, "news", NOW - 30)
    original = json.loads(_artifact(directory, "news").decode("utf-8"))

    def assert_rejected(mutate):
        data = copy.deepcopy(original)
        mutate(data)
        _write_raw(directory, "news", json.dumps(data, ensure_ascii=False).encode("utf-8"))
        read = home_snapshots.read_home_module_snapshot(
            "news", snapshot_dir=directory, expected_release_version=VERSION,
        )
        assert read is None

    assert_rejected(lambda data: data.update(extra=1))
    assert_rejected(lambda data: data.update(module="briefing"))
    assert_rejected(lambda data: data.update(schema_version=2))
    assert_rejected(lambda data: data.update(release_version="other"))
    assert_rejected(lambda data: data.update(published_at="2020-01-01T00:00:00Z"))
    assert_rejected(
        lambda data: data["module_payload"]["data"]["items"][0].update(title="篡改")
    )
    _write_raw(directory, "news", json.dumps(original, ensure_ascii=False).encode("utf-8"))
    assert home_snapshots.read_home_module_snapshot(
        "news", snapshot_dir=directory, expected_release_version=VERSION,
    ) is not None


def test_artifact_reader_rejects_unsafe_files_and_bad_payloads(api_env, monkeypatch):
    client, directory = api_env
    _write(directory, "news", NOW - 30)
    original = json.loads(_artifact(directory, "news").decode("utf-8"))
    original["module_payload"]["data"]["items"][0]["url"] = "javascript:alert(1)"
    original["content_sha256"] = home_projection.home_payload_sha256(
        original["module_payload"]
    )
    _write_raw(directory, "news", json.dumps(original, ensure_ascii=False).encode("utf-8"))
    assert home_snapshots.read_home_module_snapshot(
        "news", snapshot_dir=directory, expected_release_version=VERSION,
    ) is None
    _write(directory, "briefing", NOW - 30)
    with monkeypatch.context() as patch:
        patch.setattr(snapshots_store, "MAX_SNAPSHOT_BYTES", 64)
        assert home_snapshots.read_home_module_snapshot(
            "briefing", snapshot_dir=directory, expected_release_version=VERSION,
        ) is None
    if os.name != "nt":
        _write(directory, "news", NOW - 30)
        outside = directory.parent / "outside.json"
        outside.write_bytes(_artifact(directory, "news"))
        path = directory / ARTIFACT_FILES["news"]
        path.unlink()
        path.symlink_to(outside)
        assert home_snapshots.read_home_module_snapshot(
            "news", snapshot_dir=directory, expected_release_version=VERSION,
        ) is None
        path.unlink()
        directory.chmod(0o755)
        assert home_snapshots.read_home_module_snapshot(
            "news", snapshot_dir=directory, expected_release_version=VERSION,
        ) is None


def test_artifact_writer_enforces_role_and_payload_contract(api_env, monkeypatch):
    client, directory = api_env
    payload = {
        "state": "ready", "generated_at": _iso(NOW), "ingestion_state": "complete",
        "data": _news_data(),
    }
    with pytest.raises(home_snapshots.HomeSnapshotValidationError):
        home_snapshots.write_home_module_snapshot(
            "unknown", payload, generated_at=_iso(NOW), published_at=_iso(NOW),
            release_version=VERSION, snapshot_html_sha256="c" * 64,
            snapshot_dir=directory,
        )
    with pytest.raises(home_snapshots.HomeSnapshotValidationError):
        home_snapshots.write_home_module_snapshot(
            "news", payload, generated_at=_iso(NOW + 1), published_at=_iso(NOW),
            release_version=VERSION, snapshot_html_sha256="c" * 64,
            snapshot_dir=directory,
        )
    bad = copy.deepcopy(payload)
    bad["data"]["items"][0]["source"] = ""
    with pytest.raises(home_snapshots.HomeSnapshotValidationError):
        home_snapshots.write_home_module_snapshot(
            "news", bad, generated_at=_iso(NOW), published_at=_iso(NOW),
            release_version=VERSION, snapshot_html_sha256="c" * 64,
            snapshot_dir=directory,
        )
    monkeypatch.setenv("AI_FILTER_ROLE", "web")
    with pytest.raises(home_snapshots.HomeSnapshotSecurityError):
        home_snapshots.write_home_module_snapshot(
            "news", payload, generated_at=_iso(NOW), published_at=_iso(NOW),
            release_version=VERSION, snapshot_html_sha256="c" * 64,
            snapshot_dir=directory,
        )

def test_future_published_at_is_unavailable(api_env, monkeypatch):
    client, directory = api_env
    _write(directory, "news", NOW - 30)
    artifact = json.loads(_artifact(directory, "news").decode("utf-8"))
    artifact["published_at"] = _iso(NOW + 300)
    _write_raw(directory, "news", json.dumps(artifact, ensure_ascii=False).encode("utf-8"))
    monkeypatch.setenv("AI_FILTER_ROLE", "web")
    response = client.get("/api/v1/home")
    assert response.status_code == 503
    assert response.get_json()["modules"]["news"]["state"] == "unavailable"


def test_home_api_reuses_runtime_config_and_applies_reload(api_env, monkeypatch):
    client, directory = api_env
    from core import config as config_module

    config_calls = []
    fingerprint_calls = []

    def forbidden_config(*_args, **_kwargs):
        config_calls.append(1)
        raise AssertionError("home read must not reload config")

    def forbidden_fingerprint(*_args, **_kwargs):
        fingerprint_calls.append(1)
        raise AssertionError("home read must not recompute strategy fingerprint")

    monkeypatch.setattr(config_module, "load_config", forbidden_config)
    monkeypatch.setattr(config_module, "_strategy_code_digest", forbidden_fingerprint)
    _write(directory, "news", NOW - 30)
    monkeypatch.setenv("AI_FILTER_ROLE", "web")
    ok = client.get("/api/v1/home")
    assert ok.status_code == 200
    cached = client.get("/api/v1/home", headers={"If-None-Match": ok.headers["ETag"]})
    assert cached.status_code == 304
    (directory / ARTIFACT_FILES["news"]).unlink()
    unavailable = client.get("/api/v1/home")
    assert unavailable.status_code == 503
    assert config_calls == [] and fingerprint_calls == []

    _write(directory, "news", NOW - 20_000)
    stale = client.get("/api/v1/home").get_json()
    assert stale["modules"]["news"]["state"] == "stale"
    old_cfg = config_module.config.cfg
    try:
        config_module.config.reload({**old_cfg, "staleness_warn_seconds": 30_000})
        reloaded = client.get("/api/v1/home").get_json()
        assert reloaded["modules"]["news"]["state"] == "ready"
    finally:
        config_module.config.reload(old_cfg)
    assert config_calls == [] and fingerprint_calls == []


def test_fixture_matches_backend_payload_validator(api_env):
    from services.home_projection import validate_home_module_payload

    from pathlib import Path

    fixture_path = Path(__file__).resolve().parents[1] / "frontend/tests/fixtures/home/backend-event-changes.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    module = fixture["modules"]["event_changes"]
    assert validate_home_module_payload("event_changes", module) == []
    labels = [item["block_label"] for item in module["data"]["highlights"] + module["data"]["corrections"]]
    assert labels == ["待验证", "推进", "新增", "要求澄清／问询 · 非否认", "澄清／更正线索"]
    advanced = module["data"]["highlights"][1]
    assert "此前已有否认／更正" in advanced["background_note"]
    pending = module["data"]["highlights"][0]
    assert pending["sources"][0]["observed_at"] == "2026-12-18T15:08:00+08:00"
    assert pending["latest_at"] == "2026-12-18T15:10:00+08:00"
    assert pending["sources"][0]["observed_at"] != pending["latest_at"]


def test_backend_contract_fixtures_match_real_projection_and_http(api_env):
    """Fixture files are generated by the real projection, readback and HTTP route."""
    from home_contract_fixture import (
        INVALID_URL,
        VALID_URL,
        build_fixture_responses,
    )
    from services.public_content import is_public_json_url
    from pathlib import Path

    _client, directory = api_env
    responses = build_fixture_responses(directory, version=VERSION)
    fixture_root = Path(__file__).resolve().parents[1] / "frontend/tests/fixtures/home"
    assert json.loads((fixture_root / "backend-home-ready.json").read_text(encoding="utf-8")) == (
        responses["ready"]["body"]
    )
    assert json.loads((fixture_root / "backend-home-partial.json").read_text(encoding="utf-8")) == (
        responses["partial"]["body"]
    )
    assert json.loads((fixture_root / "backend-home-invalid-space-url.json").read_text(encoding="utf-8")) == (
        responses["invalid"]
    )
    assert responses["ready"]["status"] == 200
    assert responses["partial"]["status"] == 200
    ready = responses["ready"]["body"]
    for module in ready["modules"].values():
        assert module["state"] == "ready"
    assert ready["modules"]["news"]["data"]["items"][0]["url"] == VALID_URL
    partial = responses["partial"]["body"]
    assert partial["modules"]["news"] == {
        "state": "unavailable", "generated_at": None, "ingestion_state": None, "data": None,
    }
    assert partial["modules"]["briefing"]["state"] == "ready"
    assert partial["modules"]["event_changes"]["state"] == "ready"
    assert partial["as_of"] == "2026-12-19T10:00:00+08:00"
    assert responses["ready"]["etag"] != responses["partial"]["etag"]
    assert home_snapshots.read_home_module_snapshot(
        "news", snapshot_dir=directory, expected_release_version=VERSION,
    ) is None
    invalid = responses["invalid"]
    assert invalid["modules"]["news"]["data"]["items"][0]["url"] == INVALID_URL
    assert is_public_json_url(VALID_URL) is True
    assert is_public_json_url(INVALID_URL) is False


def test_progress_is_optional_file_only_and_not_part_of_frozen_snapshot(api_env, monkeypatch):
    import time
    from services import home_progress as status

    client, directory = api_env
    _write(directory, "news", NOW - 30, ingestion="incomplete")
    baseline = client.get("/api/v1/home")
    assert baseline.status_code == 200 and status.HEADER not in baseline.headers
    monkeypatch.setenv("AI_FILTER_HOME_PROJECTION", "1")
    now = int(time.time())
    attempt = {"version": 1, "status": "partial", "enabled_sources": 3, "succeeded_sources": 1,
               "partial_sources": 1, "failed_sources": 1, "rss_overflow_pending": 4,
               "rss_overflow_unadmitted": 1, "finished_at": now - 50, "started_at": now - 60,
               "failures": [{"source": "https://secret.example/", "error": "private"}]}
    summary = {"total": 12, "active": 5, "due": 4, "terminal": 7, "unscored_terminal": 0,
               "quarantined": 0, "max_active": 128, "staging": {"unreadable": 0, "staged": 3}}

    def get_meta(key):
        if key == "last_refresh_result":
            return json.dumps(attempt)
        return json.dumps({"as_of": now - 1, "summary": summary})

    status.publish(get_meta)
    response = client.get("/api/v1/home")
    assert response.data == baseline.data
    assert response.headers[status.HEADER] == f"v1,{now - 50},1,1,{now - 1},5,3"
    assert b"secret" not in (directory / status.FILE).read_bytes()
    summary["active"] = summary["staging"]["staged"] = 0
    status.publish(get_meta)
    updated = client.get("/api/v1/home", headers={"If-None-Match": baseline.headers["ETag"]})
    assert updated.status_code == 304 and updated.headers[status.HEADER].endswith(",0,0")
    assert status.header(clock=lambda: now + 2401)[status.HEADER] == f"v1,{now - 50},1,1"
    summary["staging"]["unreadable"] = 1
    status.publish(get_meta)
    assert status.header()[status.HEADER] == f"v1,{now - 50},1,1"
    for damaged in [b"[]", b"[true,0,0]", b"1,2", b"[" + b"9" * 130 + b"]"]:
        (directory / status.FILE).write_bytes(damaged)
        assert status.HEADER not in client.get("/api/v1/home").headers


def test_queue_badge_does_not_hide_terminal_invalid_or_unresolved_work():
    from services.home_progress import project
    attempt = dict(version=1, status="partial", enabled_sources=1, succeeded_sources=0,
                   partial_sources=1, failed_sources=0, score_deferred_entries=4,
                   score_continuations={"remaining": {"active": 4}}, started_at=80, finished_at=90)
    summary = dict(total=4, active=0, due=0, terminal=4, unscored_terminal=0, quarantined=0,
                   max_active=128, staging={"unreadable": 0, "staged": 0})

    def check(**values):
        return project(attempt, {"as_of": 95, "summary": dict(summary, **values)}, 100)

    assert check() == [90, 0, 0, 95, 0, 0]
    assert check(unscored_terminal=1, last_unscored_at=76) == [90, 0, 0, 95, 0, 0]
    for issue in (dict(unscored_terminal=1, last_unscored_at=81), dict(quarantined=1),
                  dict(staging=dict(summary["staging"], expired=1))):
        assert check(**issue) == [90, 0, 0]
    attempt["entry_errors"] = 1
    assert check() == [90, 0, 0]
