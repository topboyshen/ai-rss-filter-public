"""Read-only public reading APIs served by the isolated reading API process.

``/api/v1/quality`` reads only the worker-published, validated public quality
artifact.  Radar and report routes are narrow proxies to the existing public
events reader over its private Unix socket; this process never opens the
business database and never forwards browser headers or request bodies.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import threading

from flask import Blueprint, Response, request

public_reading_bp = Blueprint("public_reading", __name__)

_EVENTS_ENDPOINTS = {
    "/api/v1/radar": ("radar", 2, 12.0),
    "/api/v1/reports/daily": ("daily", 2, 12.0),
    "/api/v1/reports/weekly": ("weekly", 1, 16.0),
}
_PROXY_SLOTS = {
    name: threading.BoundedSemaphore(limit)
    for name, limit, _timeout in _EVENTS_ENDPOINTS.values()
}
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class _UpstreamError(RuntimeError):
    pass


def _json_bytes(payload: object) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _json_response(payload: object, status: int, headers: dict[str, str] | None = None) -> Response:
    return Response(
        _json_bytes(payload),
        status=status,
        mimetype="application/json",
        headers=headers or {},
    )


def _error(error: str, status: int, *, retry_after: int | None = None) -> Response:
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    if retry_after is not None:
        headers["Retry-After"] = str(int(retry_after))
    return _json_response({"error": error, "status": int(status)}, status, headers)


def _request_guard() -> Response | None:
    if request.method not in ("GET", "HEAD"):
        return _error("method_not_allowed", 405)
    if request.content_length not in (None, 0) or request.headers.get("Transfer-Encoding"):
        return _error("invalid_request", 400)
    if len(request.query_string) > 1024:
        return _error("invalid_query", 400)
    return None


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self._socket_path)
        except OSError:
            sock.close()
            raise
        self.sock = sock


def _fetch_events(path: str, query: bytes, timeout: float) -> tuple[int, bytes, dict[str, str]]:
    socket_path = (os.environ.get("AI_FILTER_PUBLIC_EVENTS_SOCKET") or "").strip()
    if not socket_path or not os.path.exists(socket_path):
        raise _UpstreamError("events socket unavailable")
    try:
        query_text = query.decode("ascii", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValueError("invalid query encoding") from exc
    target = path + (f"?{query_text}" if query_text else "")
    connection = _UnixHTTPConnection(socket_path, timeout)
    try:
        connection.request(
            "GET",
            target,
            body=None,
            headers={
                "Host": "events-reader",
                "Accept": "application/json",
                "Connection": "close",
            },
        )
        upstream = connection.getresponse()
        body = upstream.read(_MAX_RESPONSE_BYTES + 1)
        if len(body) > _MAX_RESPONSE_BYTES:
            raise _UpstreamError("upstream response too large")
        headers: dict[str, str] = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        retry_after = upstream.getheader("Retry-After")
        if retry_after and retry_after.strip().isdigit():
            headers["Retry-After"] = retry_after.strip()
        return upstream.status, body, headers
    except (OSError, http.client.HTTPException) as exc:
        raise _UpstreamError("events reader unavailable") from exc
    finally:
        connection.close()


def _proxy_to_events(path: str) -> Response:
    guarded = _request_guard()
    if guarded is not None:
        return guarded
    name, _limit, timeout = _EVENTS_ENDPOINTS[path]
    slots = _PROXY_SLOTS[name]
    if not slots.acquire(blocking=False):
        return _error("rate_limited", 429, retry_after=5)
    try:
        try:
            status, body, headers = _fetch_events(path, request.query_string or b"", timeout)
        except ValueError:
            return _error("invalid_query", 400)
        except _UpstreamError:
            return _error("temporarily_unavailable", 503, retry_after=5)
        headers["Cache-Control"] = "no-store"
        headers["X-Content-Type-Options"] = "nosniff"
        if status < 200 or status >= 600:
            return _error("temporarily_unavailable", 503, retry_after=5)
        if status in (400, 404, 405, 429, 503):
            # Preserve the events reader's validated JSON error contract.
            try:
                parsed = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                parsed = {"error": "temporarily_unavailable" if status == 503 else "invalid_query", "status": status}
            if not isinstance(parsed, dict):
                parsed = {"error": "temporarily_unavailable", "status": status}
            return _json_response(parsed, status, headers)
        if status != 200:
            return _error("temporarily_unavailable", 503, retry_after=5)
        if name == "radar" and "event_id" not in request.args and not request.args.get("cursor"):
            from services.disclosure_digest import attach
            enriched = attach(body)
            if len(enriched) <= _MAX_RESPONSE_BYTES:
                body = enriched
        return Response(body, status=200, mimetype="application/json", headers=headers)
    finally:
        slots.release()


@public_reading_bp.route("/api/v1/radar", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"], provide_automatic_options=False)
def radar_api() -> Response:
    return _proxy_to_events("/api/v1/radar")


@public_reading_bp.route("/api/v1/reports/daily", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"], provide_automatic_options=False)
def daily_report_api() -> Response:
    return _proxy_to_events("/api/v1/reports/daily")


@public_reading_bp.route("/api/v1/reports/weekly", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"], provide_automatic_options=False)
def weekly_report_api() -> Response:
    return _proxy_to_events("/api/v1/reports/weekly")


@public_reading_bp.route("/api/v1/quality", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"], provide_automatic_options=False)
def quality_api() -> Response:
    guarded = _request_guard()
    if guarded is not None:
        return guarded
    if request.query_string:
        return _error("unexpected_query", 400)
    from services.public_quality import read_public_quality

    result = read_public_quality(
        directory=(os.environ.get("AI_FILTER_PUBLIC_QUALITY_DIR") or "").strip() or None
    )
    if result.get("status") == 200:
        return Response(
            result["encoded"],
            status=200,
            mimetype="application/json",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )
    error = "model_quality_invalidated" if result.get("reason") == "invalidated" else "model_quality_unavailable"
    return _error(error, 503)


__all__ = ["public_reading_bp"]
