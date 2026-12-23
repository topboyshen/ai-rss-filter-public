import json
import time
from datetime import datetime, timezone

import pytest
from flask import Flask

from routes import public_reading_routes as api
from services import public_quality as pq


@pytest.fixture()
def app():
    app = Flask(__name__)
    app.register_blueprint(api.public_reading_bp)
    app.testing = True
    return app


def _client(app):
    return app.test_client()


def test_quality_reader_serves_validated_artifact_only(app, tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FILTER_ROLE", "worker")
    monkeypatch.setenv("AI_FILTER_VERSION", "reading-test")
    monkeypatch.setenv("AI_FILTER_REVISION", "rev-1")
    directory = tmp_path / "quality"
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    payload = pq.build_public_quality_payload(
        {"strategy_version": "s", "mapping_version": "m", "deduped_samples": 1},
        {"strategy_version": "s", "mapping_version": "m", "selected_signals": 1},
        {"available": True, "hours": 24, "strategy_version": "s", "observed_at": now, "transport_attempts": 1, "transport_succeeded": 1, "transport_failed": 0, "validation_attempts": 1, "final_paths": {"llm": 1}},
    )
    pq.write_public_quality_snapshot(payload, strategy_version="s", mapping_version="m", generated_at=now, published_at=now, directory=directory)
    monkeypatch.setenv("AI_FILTER_PUBLIC_QUALITY_DIR", str(directory))
    monkeypatch.setenv("AI_FILTER_PUBLIC_QUALITY_RELEASE", "reading-test")
    client = _client(app)
    response = client.get("/api/v1/quality")
    assert response.status_code == 200
    assert response.mimetype == "application/json"
    assert response.headers["Cache-Control"] == "no-store"
    body = response.get_json()
    assert body["state"] == "ready" and body["score_backtest"]["deduped_samples"] == 1
    assert client.get("/api/v1/quality?x=1").status_code == 400
    assert client.post("/api/v1/quality").status_code == 405
    assert client.head("/api/v1/quality").status_code == 200
    pq.write_invalidation_marker(directory, b'{"token":"x"}')
    invalid = client.get("/api/v1/quality")
    assert invalid.status_code == 503 and invalid.get_json()["error"] == "model_quality_invalidated"
    pq.remove_invalidation_marker(directory)
    (directory / pq.PUBLIC_QUALITY_FILENAME).unlink()
    missing = client.get("/api/v1/quality")
    assert missing.status_code == 503 and missing.get_json()["error"] == "model_quality_unavailable"


@pytest.mark.parametrize("path, upstream_status, payload, expected", [
    ("/api/v1/radar?scope=mapped&limit=30", 200, {"schema_version": 1, "events": []}, 200),
    ("/api/v1/reports/daily?date=2026-12-22", 200, {"schema_version": 1, "report_type": "daily"}, 200),
    ("/api/v1/reports/weekly?week=2026-12-21", 200, {"schema_version": 1, "report_type": "weekly"}, 200),
    ("/api/v1/radar?scope=bad", 400, {"error": "invalid_query", "status": 400}, 400),
    ("/api/v1/radar?event_id=missing", 404, {"error": "event_not_found", "status": 404}, 404),
    ("/api/v1/reports/weekly", 429, {"error": "rate_limited", "status": 429}, 429),
    ("/api/v1/reports/daily", 503, {"error": "temporarily_unavailable", "status": 503}, 503),
])
def test_proxy_preserves_status_and_never_forwards_browser_headers(app, monkeypatch, path, upstream_status, payload, expected):
    calls = []
    def fake_fetch(target, query, timeout):
        calls.append((target, query, timeout))
        return upstream_status, json.dumps(payload).encode(), {"Cache-Control": "no-store", "Retry-After": "5"}
    monkeypatch.setattr(api, "_fetch_events", fake_fetch)
    client = _client(app)
    response = client.get(path, headers={"Cookie": "secret=1", "Authorization": "Bearer x", "X-API-Key": "key"})
    assert response.status_code == expected
    assert response.mimetype == "application/json"
    assert response.headers.get("X-Content-Type-Options") == "nosniff"
    assert response.headers.get("Cache-Control") == "no-store"
    assert "secret" not in response.get_data(as_text=True)
    assert calls and calls[0][0] == path.split("?", 1)[0]
    assert calls[0][1] == (path.split("?", 1)[1].encode() if "?" in path else b"")


def test_proxy_errors_are_real_json_states_and_slots_are_bounded(app, monkeypatch):
    client = _client(app)
    monkeypatch.setattr(api, "_fetch_events", lambda *args, **kwargs: (_ for _ in ()).throw(api._UpstreamError("down")))
    down = client.get("/api/v1/radar")
    assert down.status_code == 503 and down.get_json()["error"] == "temporarily_unavailable"
    assert down.headers["Retry-After"] == "5"
    monkeypatch.setattr(api, "_fetch_events", lambda *args, **kwargs: (200, b'{"ok":true}', {}))
    assert client.post("/api/v1/radar").status_code == 405
    slots = api._PROXY_SLOTS["radar"]
    assert slots.acquire(False) and slots.acquire(False)
    try:
        limited = client.get("/api/v1/radar")
        assert limited.status_code == 429 and limited.get_json()["error"] == "rate_limited"
    finally:
        slots.release()
        slots.release()
