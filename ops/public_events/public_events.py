"""Three independent, server-rendered, public event views. No application blueprint."""
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit, unquote, urlencode
from zoneinfo import ZoneInfo
import logging
import re
import sqlite3
import threading
import time

from flask import Flask, Response, abort, render_template, request, redirect
from jinja2 import ChoiceLoader, DictLoader
from services import event_radar_query as radar, event_daily_report as daily, event_weekly_report as stock_weekly
from routes import event_radar_routes as views
from utils.report_paging import parse_report_paging, parse_weekly_paging

from radar_plan import RadarConnection
from weekly_reader import weekly_reader
from weekly_inputs import validated_overview

ROOT = "/dashboard/events"
DAY, WEEK = ROOT + "/daily", ROOT + "/weekly"
FIELDS = {ROOT: {"event_id", "cursor", "limit", "tab", "has_stocks"},
          DAY: {"date", "block", "page"}, WEEK: {"week", "block", "page"}}
DB = Path("/source/cache.db")
TZ = ZoneInfo("Asia/Shanghai")
TEMPLATES = Path(views.__file__).resolve().parents[1] / "templates"
app = Flask(__name__, static_folder=None, template_folder=str(TEMPLATES))
# _equity_views builds this URL, but the public template omits the private link.
app.add_url_rule("/dashboard/stocks/<exchange>/<ticker>", endpoint="security_history.security_history_page", build_only=True)
app.url_map.merge_slashes = False
logging.disable(logging.WARNING)
# A cold weekly page can exceed the original five seconds under the container CPU cap.
# Serialize each report type independently. All use their own read connections.
weekly = weekly_reader(stock_weekly)
weekly._build_weekly_report = validated_overview(weekly)
weekly.MAX_REPORT_SECONDS = 13.0
gates = {path: threading.Lock() for path in FIELDS}
# One builder and one waiter per endpoint. Across all endpoints keep one
# of the four worker threads available for readiness checks and cache hits.
path_slots = {path: threading.BoundedSemaphore(2) for path in FIELDS}
cold_slots = threading.BoundedSemaphore(3)
cache_guard = threading.Lock()
cache = OrderedDict()
local = threading.local()

def public_link(raw):
    value = str(raw or "")
    try:
        p = urlsplit(value)
        domain = (p.hostname or "").lower().rstrip(".")
        if (p.scheme not in ("https", "http") or p.username is not None or p.password is not None
                or p.port not in (None, 80, 443)
                or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,63}", domain)
                or domain.endswith((".local", ".internal", ".localhost", ".lan", ".ts.net", ".home.arpa"))
                or re.search(r"[\\\x00-\x20]|(?:[?&]|/)(?:access[_-]?token|api[_-]?key|key|password|token|secret|sig(?:nature)?|auth|session|x-amz-[^=]+)[=/]", unquote(value), re.I)):
            return ""
        return value
    except ValueError:
        return ""

def source_label(source, _):
    url = public_link(source.get("url"))
    if not url:
        return "来源"
    return views_original_label({"url": url, "source_name": ""}, {})

views_original_label = views._source_label
views._source_label = source_label
views._feed_name_map = dict
views.release_version = lambda: ""
app.jinja_env.filters["public_link"] = public_link
overrides = {}
for name in ("event_radar", "event_radar_daily", "event_radar_weekly", "event_radar_report_blocks"):
    key = name + ".html"
    t = (TEMPLATES / key).read_text()
    today = '<a class="top-link" href="/dashboard/events/daily">今日</a>'
    t = t.replace('<a class="top-link" href="/dashboard">管理总览</a>',
                  today if name == "event_radar_daily" else "")
    t = re.sub(r'<a class="top-link" href="/dashboard/events/(today|tracking)">[^<]*</a>', "", t)
    t = t.replace('aria-label="管理导航"', 'aria-label="阅读导航"')
    t = re.sub(r'<a class="top-link" href="/briefing[^"]*">今日情报</a>', "", t)
    t = re.sub(r"{% if equity.history_url %}.*?{% endif %}", "", t)
    t = t.replace("source.safe_url or source.url or source.source_uri or ''", "(source.safe_url or source.url or source.source_uri or '')|public_link")
    t = t.replace("evidence.safe_url or evidence.url or ''", "(evidence.safe_url or evidence.url or '')|public_link")
    t = t.replace("if source.url %}", "if source.url|public_link %}").replace("{{ source.url }}", "{{ source.url|public_link }}")
    t = t.replace(" or source.source_name or ", " or ")
    overrides[key] = t
app.jinja_loader = ChoiceLoader([DictLoader(overrides), app.jinja_loader])

ALLOWED = {sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT, sqlite3.SQLITE_TRANSACTION,
           sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
def authorize(action, table, *rest):
    return sqlite3.SQLITE_OK if action in ALLOWED else sqlite3.SQLITE_DENY

@contextmanager
def readonly(*, factory=sqlite3.Connection):
    start = time.monotonic()
    delay = 0.05
    while True:
        conn = None
        try:
            conn = sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True, timeout=0.25, factory=factory)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.execute("PRAGMA cache_size=-6144")
            if conn.execute("PRAGMA query_only").fetchone()[0] != 1:
                raise RuntimeError("read-only connection required")
            conn.set_authorizer(authorize)
            conn.set_progress_handler(lambda: int(time.monotonic() - start > 18), 2000)
            conn.execute("SELECT observed_at FROM event_evidence LIMIT 1").fetchone()
            break
        except Exception as exc:
            if conn is not None:
                conn.close()
            if (not isinstance(exc, sqlite3.OperationalError)
                    or getattr(exc, "sqlite_errorcode", 0) & 255 not in (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_BUSY)
                    or not DB.is_file() or time.monotonic() + delay > start + 6):
                raise
            time.sleep(delay)
            delay = min(0.18, delay * 1.5)
    try:
        yield conn
        if conn.total_changes:
            raise RuntimeError("unexpected database write")
        local.checked = True
    finally:
        conn.close()


# Restrict join hints to radar model reads. Reports and peer lookup keep the
# stock SQLite connection, with exactly the same read-only policy.
def radar_readonly():
    return readonly(factory=RadarConnection)


radar.get_read_only_connection = radar_readonly
views.get_read_only_connection = readonly

def page_for(path, args, now):
    if path == ROOT:
        model = radar.load_event_radar(**args)
        canonical = model.get("selected_event_id")
        if args.get("event_id") and canonical and args["event_id"] != canonical:
            return redirect(ROOT + "?" + urlencode(dict(args, event_id=canonical)), code=308)
        return views._render_model(model, None).get_data(as_text=True)
    is_day = path == DAY
    block, page = (parse_report_paging if is_day else parse_weekly_paging)(args.get("block"), args.get("page"))
    raw = args.get("date" if is_day else "week")
    if block and not raw:
        abort(400)
    when = (daily.parse_report_date if is_day else weekly.parse_report_week)(raw, now=now)
    with readonly() as conn:
        conn.execute("BEGIN")
        try:
            if is_day:
                report = daily.build_daily_report(conn, when, now, block=block, page=page if block else 1)
            else:
                report = weekly.build_weekly_report(conn, when, now, block=block, page=page if block else None)
        finally:
            conn.rollback()
    views._daily_report_source_labels(report)
    return render_template("event_radar_daily.html" if is_day else "event_radar_weekly.html",
                           report=report, auth=None, release_version="", workbench_available=False)

@app.after_request
def public_headers(res):
    res.headers.update({
        "X-Event-Reader": "public-events-v1", "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
        "X-Robots-Tag": "noindex, nofollow, noarchive",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    })
    res.headers.pop("Set-Cookie", None)
    return res

def side_file_present(suffix):
    try:
        return DB.with_name(DB.name + suffix).is_file()
    except OSError:
        return "unknown"


def unavailable():
    return Response("事件页暂时不可用，请稍后刷新。", 503, {"Retry-After": "5"}, mimetype="text/plain")

def _cached(key, now, ttl):
    with cache_guard:
        entry = cache.get(key)
        if entry and 0 <= now - entry[0] < ttl:
            cache.move_to_end(key)
            return entry
    return None


def _cache_key(path, args, now):
    return path, tuple(sorted(args.items())), datetime.fromtimestamp(now, TZ).date()


def _response(entry):
    return Response(entry[1], mimetype="text/html", headers={"X-Events-Read-At": str(entry[0])})


def public_page():
    path = request.path
    if request.method not in ("GET", "HEAD"):
        abort(405)
    if request.environ.get("RAW_URI", request.full_path).split("?", 1)[0] != path:
        abort(404)
    if (len(request.query_string) > 1024 or request.content_length not in (None, 0)
            or request.headers.get("Transfer-Encoding") or set(request.args) - FIELDS[path]
            or any(len(request.args.getlist(k)) != 1 for k in request.args)):
        abort(400)
    args = request.args.to_dict()
    ttl = 60 if path == WEEK else 30 if path == DAY else 15
    now = int(time.time())
    entry = _cached(_cache_key(path, args, now), now, ttl)
    if entry:
        return _response(entry)
    slots = path_slots[path]
    if not slots.acquire(blocking=False):
        return unavailable()
    if not cold_slots.acquire(blocking=False):
        slots.release()
        return unavailable()
    gate = gates[path]
    acquired = False
    try:
        acquired = gate.acquire(timeout=14 if path == WEEK else 10)
        if not acquired:
            return unavailable()
        now = int(time.time())
        key = _cache_key(path, args, now)
        entry = _cached(key, now, ttl)
        if entry:
            return _response(entry)
        local.checked = False
        body = page_for(path, args, now)
        if isinstance(body, Response):
            return body
        if not local.checked or re.search(r'(?i)(?:<script|type="password"|name="csrf_token"|(?:/root/|/opt/)|\.ts\.net\b|https?://(?:localhost|127\.0\.0\.1)\b)', body):
            raise RuntimeError("output check failed")
        entry = (now, body)
        with cache_guard:
            cache[key] = entry
            cache.move_to_end(key)
            while len(cache) > 32:
                cache.popitem(last=False)
        return _response(entry)
    except radar.EventRadarNotFoundError:
        abort(404)
    except (radar.EventRadarQueryError, ValueError, TypeError):
        abort(400)
    except (sqlite3.Error, OSError, RuntimeError, radar.EventRadarUnavailableError) as exc:
        reason = "weekly deadline" if "weekly report read deadline" in str(exc) else getattr(exc, "sqlite_errorname", "")
        # The radar wraps SQLite exceptions. Keep the code and file presence
        # for diagnosis without logging requests, paths to data or SQL values.
        if not reason:
            reason = getattr(exc.__cause__, "sqlite_errorname", "")
        print("read failure", path, type(exc).__name__, reason,
              "wal", side_file_present("-wal"),
              "shm", side_file_present("-shm"), flush=True)
        return unavailable()
    finally:
        if acquired:
            gate.release()
        cold_slots.release()
        slots.release()

for route in FIELDS:
    app.add_url_rule(route, view_func=public_page, methods=["GET"], provide_automatic_options=False)

@app.route("/_ready", methods=["GET"], provide_automatic_options=False)
def local_readiness():
    # Only the local socket can reach this check. No report rebuild or cache hit.
    try:
        with readonly():
            pass
        return Response(status=204)
    except (sqlite3.Error, OSError, RuntimeError):
        return unavailable()
