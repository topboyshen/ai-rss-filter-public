"""Read-only public home contract endpoint (GET /api/v1/home).

The route serves only validated worker-published JSON artifacts.  It never
queries SQLite, invokes a model, forwards cookies or authorization, or accepts
query parameters.
"""

from __future__ import annotations

import json

from flask import Blueprint, Response, request

home_bp = Blueprint("home", __name__)


def _json_response(payload: object, status: int, headers: dict[str, str]) -> Response:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return Response(body, status=status, mimetype="application/json", headers=headers)


def _no_store_error(error: str, status: int) -> Response:
    return _json_response(
        {"error": error},
        status,
        {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@home_bp.route("/api/v1/home", methods=["GET"])
def home_api() -> Response:
    if request.query_string:
        return _no_store_error("unexpected_query", 400)
    from services.home_snapshots import build_home_response, home_etag_matches
    from services.home_progress import header

    result = build_home_response()
    if result["status"] != 200:
        response = Response(
            result["encoded"],
            status=503,
            mimetype="application/json",
            headers={
                "Cache-Control": "no-store",
                "Retry-After": str(result["retry_after"]),
                "X-Content-Type-Options": "nosniff",
            },
        )
        return response
    headers = {
        "Cache-Control": f"public, max-age={result['cache_seconds']}",
        "ETag": result["etag"],
        **header(),
        "X-Content-Type-Options": "nosniff",
    }
    if home_etag_matches(request.headers.get("If-None-Match"), result["etag"]):
        return Response(status=304, headers=headers)
    return Response(
        result["encoded"],
        status=200,
        mimetype="application/json",
        headers=headers,
    )
