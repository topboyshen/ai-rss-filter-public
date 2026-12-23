"""Protected private operations page and read-only JSON endpoint."""

from __future__ import annotations

import ipaddress
import json

from flask import Blueprint, Response, render_template, request

from routes.browser_auth import (
    apply_browser_security_headers,
    browser_error,
    dashboard_login_redirect,
    get_dashboard_auth,
    request_prefers_html,
)
from routes.security import request_from_trusted_proxy
from services.ops_dashboard_page import build_ops_page_data

ops_dashboard_bp = Blueprint("ops_dashboard", __name__)

_NETWORKS = (
    ipaddress.ip_network("127.0.0.1/32"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("192.168.0.0/16"),
)


def _ops_client_ip():
    if request_from_trusted_proxy():
        raw = (request.headers.get("X-AI-Filter-Client-IP") or "").strip()
        if not raw:
            return None
    else:
        raw = (request.remote_addr or "").strip()
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address


def ops_network_allowed() -> bool:
    address = _ops_client_ip()
    if address is None:
        return False
    return any(address.version == network.version and address in network for network in _NETWORKS)


def _forbidden():
    return apply_browser_security_headers(Response("Forbidden", status=403, mimetype="text/plain"))


def _require_ops_auth(*, html: bool):
    if not ops_network_allowed():
        return _forbidden()
    auth = get_dashboard_auth()
    if auth is None:
        if html and request.headers.get("X-API-Key") is None and request_prefers_html():
            return dashboard_login_redirect("/dashboard/ops")
        return browser_error("Unauthorized", 401)
    return auth


@ops_dashboard_bp.route("/dashboard/ops", methods=["GET"])
def ops_dashboard_page():
    auth = _require_ops_auth(html=True)
    if isinstance(auth, Response):
        return auth
    data = build_ops_page_data()
    html = render_template(
        "dashboard_ops.html",
        data=data,
        dashboard_auth_kind=auth.kind,
        dashboard_csrf_token=auth.csrf_token,
    )
    return apply_browser_security_headers(Response(html, mimetype="text/html"))


@ops_dashboard_bp.route("/dashboard/ops/data", methods=["GET"])
def ops_dashboard_data():
    auth = _require_ops_auth(html=False)
    if isinstance(auth, Response):
        return auth
    if request.query_string:
        return browser_error("Invalid ops query", 400)
    data = build_ops_page_data()
    return apply_browser_security_headers(
        Response(json.dumps(data, ensure_ascii=False, separators=(",", ":")), mimetype="application/json")
    )


__all__ = ["ops_dashboard_bp"]
