"""Authenticated browser-only event tracking."""

from __future__ import annotations

import hashlib
import hmac
import logging
import re

from flask import Blueprint, Response, redirect, render_template, request, url_for
from itsdangerous import BadData

from routes.browser_auth import (
    DashboardAuth,
    _api_key_tag,
    _cookie_options,
    _serializer,
    apply_browser_security_headers,
    browser_error,
    dashboard_login_redirect,
    dashboard_session_secret,
    get_dashboard_auth,
    request_prefers_html,
    verify_session_csrf,
)
from routes.event_workbench_access import workbench_mode
from routes.security import rate_limit
from services.event_radar_query import EventRadarNotFoundError, _parse_uuid
from services.event_workbench_tracking import (
    RETENTION_SECONDS,
    TrackingLimitError,
    TrackingUnavailableError,
    followed_event,
    load_tracked_events,
    update_follow,
)


logger = logging.getLogger(__name__)
event_workbench_tracking_bp = Blueprint("event_workbench_tracking", __name__)
TRACKING_PATH = "/dashboard/events/tracking"
_TRACKING_COOKIE = "__Host-ai-filter-event-tracking"
_TRACKING_SALT = "ai-filter-event-tracking-v1"
_BROWSER_ID = re.compile(r"[A-Za-z0-9_-]{32,128}\Z")
_FILTERS = frozenset({"company", "industry"})
_FORM_FIELDS = _FILTERS | {"event_id", "action", "return_to", "csrf_token"}


def _tracking_profile(auth: DashboardAuth):
    secret = dashboard_session_secret()
    api_tag = _api_key_tag(secret) if secret else ""
    if not api_tag or not _BROWSER_ID.fullmatch(auth.session_id):
        raise TrackingUnavailableError("browser tracking profile unavailable")
    serializer = _serializer(secret, f"{_TRACKING_SALT}:{api_tag}")
    browser = hmac.new(
        secret.encode(), f"{_TRACKING_SALT}:browser:{auth.session_id}".encode(), hashlib.sha256,
    ).hexdigest()
    token = request.cookies.get(_TRACKING_COOKIE, "")
    if token and len(token) <= 512:
        try:
            remembered = serializer.loads(token, max_age=RETENTION_SECONDS)
        except BadData:
            remembered = ""
        if isinstance(remembered, str) and _BROWSER_ID.fullmatch(remembered):
            browser = remembered
    digest = hmac.new(secret.encode(), f"{_TRACKING_SALT}:{api_tag}:{browser}".encode(), hashlib.sha256)
    return f"ai-filter:event-tracking:{digest.hexdigest()}", serializer.dumps(browser)


def tracking_button_state(auth: DashboardAuth, event_id: str) -> bool | None:
    """Event detail can safely omit the button when tracking is unavailable."""
    if workbench_mode() == "off" or auth.kind != "session":
        return None
    try:
        key, _token = _tracking_profile(auth)
        return followed_event(key, event_id)
    except TrackingUnavailableError:
        logger.warning("Event tracking button unavailable")
        return None


def _filter_values(source) -> dict[str, str]:
    if any(len(source.getlist(key)) > 1 for key in _FILTERS):
        raise ValueError("duplicate tracking filter")
    company = _parse_uuid(source.get("company", ""), optional=True)
    industry = source.get("industry", "").strip()
    if (
        len(industry) > 255
        or any(ord(char) < 32 or ord(char) == 127 for char in industry)
    ):
        raise ValueError("invalid tracking industry filter")
    return {key: value for key, value in {"company": company, "industry": industry}.items() if value}


def _industry_matches(item: dict, filters: dict[str, str]) -> bool:
    industry = filters.get("industry")
    if industry == ":unknown":
        return bool(item.get("industry_unknown"))
    return not industry or industry in item.get("industries", [])


def _tracking_view(items: list[dict], filters: dict[str, str]) -> dict:
    companies = {
        company["id"]: company for item in items for company in item.get("companies", [])
    }
    industry_names = sorted({industry for item in items for industry in item.get("industries", [])})
    company_filter = filters.get("company")
    industry_filter = filters.get("industry")
    shown = []
    for item in items:
        if not _industry_matches(item, filters):
            continue
        if company_filter:
            matching = [company for company in item.get("companies", []) if company["id"] == company_filter]
            if not matching:
                continue
            if industry_filter and (matching[0]["industry"] or ":unknown") != industry_filter:
                continue
        shown.append(item)
    return {
        "entries": shown, "total": len(items), "filters": filters,
        "companies": sorted(companies.values(), key=lambda company: (company["name"], company["ticker"])),
        "company_filter_missing": bool(company_filter and company_filter not in companies),
        "industry_names": industry_names,
        "industry_filter_missing": bool(
            industry_filter and industry_filter != ":unknown" and industry_filter not in industry_names
        ),
        "unknown_industry": any(item.get("industry_unknown") for item in items),
    }


@event_workbench_tracking_bp.route(TRACKING_PATH, methods=["GET"])
@rate_limit(max_requests=60, window_seconds=60)
def tracking_page() -> Response:
    if workbench_mode() == "off":
        return browser_error("Not found", 404)
    auth = get_dashboard_auth()
    if auth is None:
        if request.headers.get("X-API-Key") is None and request_prefers_html():
            return dashboard_login_redirect(next_path=TRACKING_PATH)
        return browser_error("Unauthorized", 401)
    if auth.kind != "session":
        return browser_error("请在浏览器登录后使用事件追踪", 403)
    if set(request.args) - _FILTERS:
        return browser_error("Invalid tracking filter", 400)
    try:
        filters = _filter_values(request.args)
    except ValueError:
        return browser_error("Invalid tracking filter", 400)
    try:
        key, _token = _tracking_profile(auth)
        view = _tracking_view(load_tracked_events(key), filters)
    except TrackingUnavailableError:
        logger.warning("Event tracking unavailable", exc_info=True)
        return browser_error("事件关注暂不可用", 503)
    response = Response(
        render_template("event_workbench_tracking.html", view=view, auth=auth),
        mimetype="text/html",
    )
    return apply_browser_security_headers(response)


@event_workbench_tracking_bp.route(TRACKING_PATH + "/follow", methods=["POST"])
@rate_limit(max_requests=30, window_seconds=60)
def tracking_follow() -> Response:
    if workbench_mode() == "off":
        return browser_error("Not found", 404)
    auth = get_dashboard_auth()
    if auth is None:
        return browser_error("Unauthorized", 401)
    if auth.kind != "session" or not verify_session_csrf(auth):
        return browser_error("Forbidden", 403)
    if set(request.form) - _FORM_FIELDS or any(len(values) != 1 for _, values in request.form.lists()):
        return browser_error("Invalid tracking form", 400)
    action = request.form.get("action")
    return_to = request.form.get("return_to", "tracking")
    if action not in {"follow", "unfollow"} or return_to not in {"tracking", "radar"}:
        return browser_error("Invalid tracking action", 400)
    try:
        event_id = _parse_uuid(request.form.get("event_id"))
        filters = _filter_values(request.form)
    except ValueError:
        return browser_error("Invalid tracking form", 400)
    try:
        key, token = _tracking_profile(auth)
        root = update_follow(key, event_id, action=action)
    except EventRadarNotFoundError:
        return browser_error("Event not found", 404)
    except TrackingLimitError as exc:
        return browser_error(str(exc), 409)
    except TrackingUnavailableError:
        logger.warning("Event tracking write unavailable", exc_info=True)
        return browser_error("暂不能更新事件关注", 503)
    if return_to == "radar":
        target = url_for(
            "event_radar.event_radar_page", event_id=root, tab="overview",
            view="workbench", _anchor="event-detail",
        )
    else:
        target = url_for("event_workbench_tracking.tracking_page", **filters)
    response = redirect(target, code=303)
    response.set_cookie(_TRACKING_COOKIE, token, **_cookie_options(RETENTION_SECONDS))
    return apply_browser_security_headers(response)
