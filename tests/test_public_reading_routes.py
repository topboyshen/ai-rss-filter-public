import json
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


def test_request_guard_rejects_body_and_long_query(app, monkeypatch):
    monkeypatch.setattr(api, "_fetch_events", lambda *a, **k: (200, b"{}", {}))
    client = _client(app)
    assert client.get("/api/v1/radar", data=b"x").status_code == 400
    assert client.get("/api/v1/radar?x=" + "a" * 1030).status_code == 400
    assert client.post("/api/v1/reports/daily").status_code == 405


def test_proxy_handles_value_error_and_unexpected_status(app, monkeypatch):
    client = _client(app)
    monkeypatch.setattr(api, "_fetch_events", lambda *a, **k: (_ for _ in ()).throw(ValueError("bad query")))
    bad = client.get("/api/v1/radar")
    assert bad.status_code == 400 and bad.get_json()["error"] == "invalid_query"
    monkeypatch.setattr(api, "_fetch_events", lambda *a, **k: (999, b"", {}))
    assert client.get("/api/v1/radar").status_code == 503
    monkeypatch.setattr(api, "_fetch_events", lambda *a, **k: (201, b"{}", {}))
    assert client.get("/api/v1/radar").status_code == 503
    monkeypatch.setattr(api, "_fetch_events", lambda *a, **k: (400, b"not json", {}))
    malformed = client.get("/api/v1/radar")
    assert malformed.status_code == 400 and malformed.get_json()["error"] == "invalid_query"
    monkeypatch.setattr(api, "_fetch_events", lambda *a, **k: (404, b"[]", {}))
    non_dict = client.get("/api/v1/radar")
    assert non_dict.status_code == 404 and non_dict.get_json()["status"] == 404


def test_unix_fetch_error_paths_and_success(monkeypatch):
    import shutil
    import socket
    import tempfile
    import threading
    from pathlib import Path

    monkeypatch.delenv("AI_FILTER_PUBLIC_EVENTS_SOCKET", raising=False)
    with pytest.raises(api._UpstreamError):
        api._fetch_events("/api/v1/radar", b"", 1.0)
    # AF_UNIX paths have a small platform limit; do not use pytest tmp_path here.
    root = tempfile.mkdtemp(prefix="air-", dir="/tmp")
    path = Path(root) / "s.sock"
    try:
        path.touch()
        monkeypatch.setenv("AI_FILTER_PUBLIC_EVENTS_SOCKET", str(path))
        with pytest.raises(ValueError):
            api._fetch_events("/api/v1/radar", b"\xff", 1.0)
        with pytest.raises(api._UpstreamError):
            api._fetch_events("/api/v1/radar", b"", 1.0)
        path.unlink()

        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(path))
        server.listen(1)
        received = []
        def serve():
            conn, _ = server.accept()
            try:
                received.append(conn.recv(4096))
                conn.sendall(b"HTTP/1.1 200 OK\r\nRetry-After: 5\r\nContent-Length: 2\r\n\r\n{}")
            finally:
                conn.close()
        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        try:
            status, body, headers = api._fetch_events("/api/v1/radar", b"scope=all", 2.0)
        finally:
            worker.join(2)
            server.close()
        assert status == 200 and body == b"{}" and headers["Retry-After"] == "5"
        assert received and b"/api/v1/radar?scope=all" in received[0]
    finally:
        shutil.rmtree(root, ignore_errors=True)
