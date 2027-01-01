"""Three independent, server-rendered, public event views. No application blueprint."""
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit, unquote, urlencode
from zoneinfo import ZoneInfo
import json
import math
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

# ---------------------------------------------------------------------------
# Read-only public JSON APIs (same process, same read-only SQLite boundary).
# ---------------------------------------------------------------------------

RADAR_API = "/api/v1/radar"
DAILY_API = "/api/v1/reports/daily"
WEEKLY_API = "/api/v1/reports/weekly"
JSON_PATHS = (RADAR_API, DAILY_API, WEEKLY_API)
JSON_FIELDS = {
    RADAR_API: {"scope", "event_id", "cursor", "limit", "tab", "has_stocks"},
    DAILY_API: {"date", "block", "page"},
    WEEKLY_API: {"week", "block", "page"},
}
_MEMBERSHIP_EVIDENCE_RELATIONS = frozenset({
    "direct", "direct_impact", "affected", "upstream", "downstream", "ecosystem",
})
_RELATION_LABELS_PUBLIC = {
    "direct": "直接影响", "direct_impact": "直接影响", "affected": "直接影响",
    "upstream": "上游", "downstream": "下游", "ecosystem": "生态", "concept": "概念",
}
_JSON_GATES = {path: threading.Lock() for path in JSON_PATHS}
_JSON_SLOTS = {path: threading.BoundedSemaphore(2) for path in JSON_PATHS}
_JSON_COLD = threading.BoundedSemaphore(2)
_JSON_CACHE_GUARD = threading.Lock()
_JSON_CACHE = OrderedDict()


class _JsonApiError(Exception):
    def __init__(self, status: int, error: str, *, retry_after: int | None = None):
        super().__init__(error)
        self.status = status
        self.error = error
        self.retry_after = retry_after


def _json_response(payload, status=200, headers=None):
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return Response(encoded, status=status, mimetype="application/json", headers=headers or {})


def _json_error(error, status, retry_after=None):
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    if retry_after is not None:
        headers["Retry-After"] = str(int(retry_after))
    return _json_response({"error": error, "status": int(status)}, status, headers)


def _iso_utc_or_cst(ts):
    try:
        return datetime.fromtimestamp(int(ts), TZ).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _strict_json_args(allowed):
    args = {}
    if set(request.args) - allowed:
        raise _JsonApiError(400, "invalid_query")
    for key in allowed:
        values = request.args.getlist(key)
        if len(values) > 1:
            raise _JsonApiError(400, "invalid_query")
        if values:
            value = values[0].strip()
            if not value:
                raise _JsonApiError(400, "invalid_query")
            args[key] = value
    return args


def _json_request_guard():
    if request.method not in ("GET", "HEAD"):
        return _json_error("method_not_allowed", 405)
    if request.environ.get("RAW_URI", request.full_path).split("?", 1)[0] != request.path:
        return _json_error("not_found", 404)
    if (
        len(request.query_string) > 1024
        or request.content_length not in (None, 0)
        or request.headers.get("Transfer-Encoding")
    ):
        return _json_error("invalid_request", 400)
    return None


def _json_cache_get(key, now, ttl):
    with _JSON_CACHE_GUARD:
        entry = _JSON_CACHE.get(key)
        if entry and 0 <= now - entry[0] < ttl:
            _JSON_CACHE.move_to_end(key)
            return entry
    return None


def _run_json_api(path, args, builder, *, ttl, timeout):
    now = int(time.time())
    key = (path, tuple(sorted(args.items())), datetime.fromtimestamp(now, TZ).date())
    entry = _json_cache_get(key, now, ttl)
    if entry:
        return Response(entry[1], mimetype="application/json", headers={"X-Read-At": str(entry[0])})
    slots = _JSON_SLOTS[path]
    if not slots.acquire(blocking=False):
        return _json_error("rate_limited", 429, 5)
    if not _JSON_COLD.acquire(blocking=False):
        slots.release()
        return _json_error("rate_limited", 429, 5)
    gate = _JSON_GATES[path]
    acquired = False
    try:
        acquired = gate.acquire(timeout=timeout)
        if not acquired:
            return _json_error("rate_limited", 429, 5)
        now = int(time.time())
        key = (path, tuple(sorted(args.items())), datetime.fromtimestamp(now, TZ).date())
        entry = _json_cache_get(key, now, ttl)
        if entry:
            return Response(entry[1], mimetype="application/json", headers={"X-Read-At": str(entry[0])})
        payload = builder(args, now)
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        if len(encoded) > 1024 * 1024:
            raise _JsonApiError(503, "temporarily_unavailable", retry_after=5)
        entry = (now, encoded)
        with _JSON_CACHE_GUARD:
            _JSON_CACHE[key] = entry
            _JSON_CACHE.move_to_end(key)
            while len(_JSON_CACHE) > 48:
                _JSON_CACHE.popitem(last=False)
        return Response(encoded, mimetype="application/json", headers={"X-Read-At": str(now)})
    except _JsonApiError as exc:
        return _json_error(exc.error, exc.status, exc.retry_after)
    except radar.EventRadarNotFoundError:
        return _json_error("event_not_found", 404)
    except (radar.EventRadarQueryError, ValueError, TypeError):
        return _json_error("invalid_query", 400)
    except radar.EventRadarUnavailableError:
        return _json_error("temporarily_unavailable", 503, 5)
    except (sqlite3.Error, OSError, RuntimeError):
        return _json_error("temporarily_unavailable", 503, 5)
    finally:
        if acquired:
            gate.release()
        _JSON_COLD.release()
        slots.release()


def _finite_float(value):
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _public_stock_chip(raw):
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()[:255]
    if not name:
        return None
    relation = str(raw.get("relation_type") or "").strip().lower()[:64]
    confidence = _finite_float(raw.get("mapping_confidence", raw.get("confidence")))
    relevance = _finite_float(raw.get("relevance"))
    return {
        "name": name,
        "exchange": str(raw.get("exchange") or "").strip()[:32],
        "ticker": str(raw.get("ticker") or "").strip()[:32],
        "relation_type": relation,
        "relation_label": _RELATION_LABELS_PUBLIC.get(relation, relation or "关联"),
        "direction": str(raw.get("direction") or "").strip()[:64],
        "confidence": confidence,
        "relevance": relevance,
    }


def _public_event_summary(raw):
    event = dict(raw or {})
    event = views._event_view(event)
    occurred = event.get("occurred_at")
    stocks = [chip for chip in (_public_stock_chip(item) for item in (event.get("stocks") or [])[:3]) if chip]
    priority = _finite_float(event.get("priority", event.get("importance_score", 0))) or 0.0
    event_id = str(event.get("event_id") or "")
    title = str(event.get("title") or "").strip()[:1000]
    if not event_id or not title:
        return None
    return {
        "event_id": event_id,
        "title": title,
        "event_type": str(event.get("event_type") or "其他事件")[:64],
        "direction": str(event.get("direction") or "").strip()[:64],
        "priority": priority,
        "priority_label": f"{priority:.1f}",
        "occurred_at": _iso_utc_or_cst(occurred) if occurred else None,
        "occurred_at_label": event.get("occurred_at_label") or "时间未知",
        **({"radar_at": _iso_utc_or_cst(event["radar_at"])} if event.get("radar_at") else {}),
        "has_stocks": bool(stocks),
        "stocks": stocks,
        "source_count": int(event.get("source_count") or 0),
    }


def _public_source(raw):
    if not isinstance(raw, dict):
        return None
    url = public_link(raw.get("url"))
    publisher = views._source_label(
        {"source_name": str(raw.get("source_name") or ""), "url": url}, {}
    )
    claim = str(raw.get("claim_text") or "").strip()
    excerpt = str(raw.get("excerpt") or "").strip()
    observed = raw.get("observed_at")
    published = raw.get("announcement_at")
    stance = str(raw.get("stance") or "").strip()[:16]
    return {
        "publisher": publisher,
        "url": url,
        "claim_text": claim[:4000],
        "excerpt": excerpt[:1600],
        "stance": stance,
        "stance_label": {"supports": "支持", "contradicts": "否认", "context": "背景"}.get(stance, "未知"),
        "observed_at": _iso_utc_or_cst(observed) if observed else None,
        "observed_at_label": (views._time_view(observed)["label"] if observed else "时间未知"),
        "announcement_at_label": (
            views._time_view(published)["label"] if published else "发布时间未知"
        ),
        "observation_count": int(raw.get("observation_count") or 0),
        "has_stance_conflict": bool(raw.get("has_stance_conflict")),
    }


def _public_equity(raw):
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()[:255]
    if not name:
        return None
    relations = []
    for rel in (raw.get("relations") or [])[:10]:
        if not isinstance(rel, dict):
            continue
        relation_type = str(rel.get("relation_type") or "").strip().lower()[:64]
        expected_gap = _finite_float(rel.get("expected_gap"))
        evidence = [item for item in (_public_source(e) for e in (rel.get("evidence") or [])[:5]) if item]
        relations.append({
            "relation_type": relation_type,
            "relation_label": str(rel.get("relation_label") or _RELATION_LABELS_PUBLIC.get(relation_type, relation_type))[:64],
            "direction": str(rel.get("direction") or "").strip()[:64],
            "expected_gap": expected_gap,
            "confidence": _finite_float(rel.get("mapping_confidence", rel.get("confidence"))),
            "relevance": _finite_float(rel.get("relevance")),
            "name_evidence": bool(rel.get("name_evidence")),
            "evidence": evidence,
        })
    return {
        "name": name,
        "exchange": str(raw.get("exchange") or "").strip()[:32],
        "ticker": str(raw.get("ticker") or "").strip()[:32],
        "industry": str(raw.get("industry") or "").strip()[:255],
        "best_relevance": _finite_float(raw.get("best_relevance")),
        "best_confidence": _finite_float(raw.get("best_mapping_confidence", raw.get("best_confidence"))),
        "has_direction_conflict": bool(raw.get("has_direction_conflict")),
        "relations": relations,
    }


def _public_outcome(raw):
    if not isinstance(raw, dict):
        return None
    security = raw.get("security") if isinstance(raw.get("security"), dict) else {}
    mapping = raw.get("mapping") if isinstance(raw.get("mapping"), dict) else {}
    return {
        "horizon": str(raw.get("horizon") or "")[:32],
        "security": {
            "name": str(security.get("name") or "").strip()[:255],
            "exchange": str(security.get("exchange") or "").strip()[:32],
            "ticker": str(security.get("ticker") or "").strip()[:32],
        },
        "relation_type": str(mapping.get("relation_type") or "").strip()[:64],
        "mapping_direction": str(mapping.get("direction") or "").strip()[:64],
        "gross_return": _finite_float(raw.get("gross_return")),
        "benchmark_return": _finite_float(raw.get("benchmark_return")),
        "excess_return": _finite_float(raw.get("excess_return")),
        "mfe": _finite_float(raw.get("mfe")),
        "mae": _finite_float(raw.get("mae")),
        "direction_hit": raw.get("direction_hit") if isinstance(raw.get("direction_hit"), bool) else None,
        "data_quality": _finite_float(raw.get("data_quality")),
        "data_status": str(raw.get("data_status") or "")[:64],
        "tradability_status": str(raw.get("tradability_status") or "")[:64],
        "suspension_status": str(raw.get("suspension_status") or "")[:64],
        "limit_status": str(raw.get("limit_status") or "")[:64],
        "sample_size": int(raw.get("sample_size") or 0),
        "independent_trading_days": int(raw.get("independent_trading_days") or 0),
        "direction_hit_rate": _finite_float(raw.get("direction_hit_rate")),
        "confidence_interval_low": _finite_float(raw.get("confidence_interval_low")),
        "confidence_interval_high": _finite_float(raw.get("confidence_interval_high")),
        "sample_sufficient": bool(raw.get("sample_sufficient")),
    }


def _public_similar(raw):
    if not isinstance(raw, dict):
        return None
    event = raw.get("event") if isinstance(raw.get("event"), dict) else {}
    event_view = views._event_view(dict(event))
    event_id = str(event_view.get("event_id") or raw.get("event_id") or "")
    title = str(event_view.get("title") or "").strip()[:1000]
    if not event_id or not title:
        return None
    return {
        "event_id": event_id,
        "title": title,
        "event_type": str(event_view.get("event_type") or "其他事件")[:64],
        "direction": str(event_view.get("direction") or "").strip()[:64],
        "priority": _finite_float(event_view.get("priority")) or 0.0,
        "occurred_at": _iso_utc_or_cst(event_view.get("occurred_at")) if event_view.get("occurred_at") else None,
        "occurred_at_label": event_view.get("occurred_at_label") or "时间未知",
        "similarity": _finite_float(raw.get("similarity")),
        "method": str(raw.get("method") or "")[:64],
        "common_securities": [
            str(item)[:120] for item in (raw.get("common_securities") or [])[:10] if isinstance(item, str)
        ],
    }


def _public_detail(detail):
    if not isinstance(detail, dict):
        return None
    event_raw = detail.get("event") if isinstance(detail.get("event"), dict) else {}
    event_payload = _public_event_summary({
        **event_raw,
        "stocks": detail.get("stocks") or [],
        "source_count": detail.get("source_count") or 0,
    })
    sources = [item for item in (_public_source(s) for s in (detail.get("sources") or [])[:20]) if item]
    stocks = [item for item in (_public_equity(s) for s in (detail.get("stocks") or [])[:3]) if item]
    outcomes = [item for item in (_public_outcome(o) for o in (detail.get("outcomes") or [])[:50]) if item]
    similar = [item for item in (_public_similar(s) for s in (detail.get("similar_events") or [])[:20]) if item]
    canonical = str(event_raw.get("event_id") or "")
    requested = str(detail.get("requested_event_id") or canonical)
    return {
        "event": event_payload,
        "canonical_event_id": canonical,
        "requested_event_id": requested,
        "canonicalized": bool(requested and canonical and requested != canonical),
        "summary": str(detail.get("summary") or "").strip()[:4000],
        "sources": sources,
        "sources_truncated": bool(detail.get("sources_truncated")),
        "stocks": stocks,
        "outcomes": outcomes,
        "outcomes_truncated": bool(detail.get("outcomes_truncated")),
        "outcome_contract_state": str(detail.get("outcome_contract_state") or "")[:64],
        "outcome_contract_note": str(detail.get("outcome_contract_note") or "")[:1000],
        "similar": {
            "items": similar,
            "truncated": bool(detail.get("similarities_truncated")),
            "disclaimer": "相似性仅供回顾，不预测本次结果。",
        },
    }


def _build_radar_json(args, now):
    scope = args.get("scope", "all").strip().lower()
    if scope not in {"all", "mapped"}:
        raise _JsonApiError(400, "invalid_query")
    if scope == "mapped":
        if "event_id" in args or "cursor" in args:
            raise _JsonApiError(400, "invalid_query")
        raw_limit = args.get("limit", "30")
        try:
            limit = radar._parse_limit(raw_limit)
        except radar.EventRadarQueryError as exc:
            raise _JsonApiError(400, "invalid_query") from exc
        if limit > 30:
            raise _JsonApiError(400, "invalid_query")
        if "has_stocks" in args and args["has_stocks"] != "1":
            raise _JsonApiError(400, "invalid_query")
        model = radar.load_event_stream(
            limit=limit,
            has_stocks=True,
            min_priority=6.0,
            require_non_concept_stock=True,
            excluded_event_types=("海外无关消息",),
        )
        events = []
        for raw in model.get("events") or []:
            event = dict(raw)
            eligible_stocks = [
                stock for stock in (event.get("stocks") or [])
                if str(stock.get("relation_type") or "").strip().lower()
                in _MEMBERSHIP_EVIDENCE_RELATIONS
            ]
            if not eligible_stocks:
                continue
            event["stocks"] = eligible_stocks
            summary = _public_event_summary(event)
            if summary:
                events.append(summary)
        return {
            "schema_version": 1,
            "scope": "mapped",
            "events": events,
            "pagination": {"limit": limit, "next_cursor": None, "has_more": False},
            "filters": {"has_stocks": True, "min_priority": 6.0},
            "read_at": _iso_utc_or_cst(model.get("read_at")),
        }
    event_id = args.get("event_id")
    cursor = args.get("cursor")
    limit = args.get("limit")
    tab = args.get("tab", "overview")
    has_stocks = args.get("has_stocks", "0")
    model = radar.load_event_radar(
        event_id=event_id,
        cursor=cursor,
        limit=limit,
        tab=tab,
        has_stocks=has_stocks,
    )
    events = [item for item in (_public_event_summary(e) for e in model.get("events") or []) if item]
    raw_tab = model.get("tab") or "overview"
    public_tab = "reaction" if raw_tab == "market" else raw_tab
    pagination = model.get("pagination") or {}
    return {
        "schema_version": 1,
        "scope": "all",
        "events": events,
        "pagination": {
            "limit": int(pagination.get("limit") or 30),
            "cursor": str(pagination.get("cursor") or ""),
            "next_cursor": pagination.get("next_cursor") or None,
            "has_more": bool(pagination.get("has_more")),
        },
        "filters": {"has_stocks": bool((model.get("filters") or {}).get("has_stocks"))},
        "tab": public_tab,
        "selected_event_id": model.get("selected_event_id") or None,
        "read_at": _iso_utc_or_cst(model.get("read_at")),
        "detail": _public_detail(model.get("detail")),
    }


def _clean_report_cell(value):
    if not isinstance(value, dict):
        return None
    return {
        "claim_text": str(value.get("claim_text") or "").strip()[:4000],
        "time_label": str(value.get("time_label") or "")[:80],
    }


def _public_report_source(raw):
    if not isinstance(raw, dict):
        return None
    url = public_link(raw.get("url"))
    publisher = views._source_label(
        {"source_name": str(raw.get("source_name") or ""), "url": url}, {}
    )
    return {
        "publisher": publisher,
        "url": url,
        "claim_text": str(raw.get("claim_text") or "").strip()[:4000],
        "stance": str(raw.get("stance") or "")[:16],
        "correction_kind": str(raw.get("correction_kind") or "")[:32],
        "same_link_previous": str(raw.get("same_link_previous") or "").strip()[:4000],
        "published_label": str(raw.get("published_label") or "")[:120],
        "observed_label": str(raw.get("observed_label") or "")[:120],
    }


def _public_report_entry(entry):
    if not isinstance(entry, dict):
        return None
    sources = [
        s for s in (_public_report_source(item) for item in (entry.get("sources") or [])[:6]) if s
    ]
    uncertainties = []
    for item in entry.get("uncertainties") or []:
        text = str(item or "").strip()
        if text:
            uncertainties.append(text[:1000])
    payload = {
        "block": str(entry.get("block") or "")[:32],
        "correction_kind": str(entry.get("correction_kind") or "")[:32],
        "event_id": str(entry.get("event_id") or ""),
        "title": str(entry.get("title") or "").strip()[:1000],
        "event_type": str(entry.get("event_type") or "").strip()[:64],
        "priority": _finite_float(entry.get("priority")) or 0.0,
        "priority_label": str(entry.get("priority_label") or "")[:16],
        "change": str(entry.get("change") or "").strip()[:4000],
        "previous": _clean_report_cell(entry.get("previous")),
        "earliest": _clean_report_cell(entry.get("earliest")),
        "sources": sources,
        "sources_more": int(entry.get("sources_more") or 0),
        "report_count": int(entry.get("report_count") or 0),
        "merged_group_count": int(entry.get("merged_group_count") or 0),
        "uncertainties": uncertainties[:10],
        "next_check": str(entry.get("next_check") or "")[:1000],
        "latest_at": _iso_utc_or_cst(entry.get("latest_at")) if entry.get("latest_at") else None,
        "companies": [str(c)[:120] for c in (entry.get("companies") or [])[:5]],
        "rule_association_count": int(entry.get("rule_association_count") or 0),
    }
    if "unique_change_count" in entry:
        payload["unique_change_count"] = int(entry.get("unique_change_count") or 0)
    return payload


def _public_report_blocks(blocks):
    result = []
    for block in blocks or []:
        if not isinstance(block, dict):
            continue
        pagination = block.get("pagination") if isinstance(block.get("pagination"), dict) else {}
        result.append({
            "key": str(block.get("key") or "")[:32],
            "label": str(block.get("label") or "")[:80],
            "total": int(block.get("total") or 0),
            "hidden_low_priority": int(block.get("hidden_low_priority") or 0),
            "hidden_overflow": int(block.get("hidden_overflow") or 0),
            "empty_label": str(block.get("empty_label") or "")[:500],
            "pagination": {
                "page": int(pagination.get("page") or 1),
                "page_count": int(pagination.get("page_count") or 1),
                "eligible_total": int(pagination.get("eligible_total") or 0),
                "start_index": int(pagination.get("start_index") or 0),
                "end_index": int(pagination.get("end_index") or 0),
            },
            "entries": [e for e in (_public_report_entry(item) for item in (block.get("entries") or [])[:20]) if e],
        })
    return result


def _report_freshness(value):
    if not isinstance(value, dict):
        return {"latest_label": "时间未知", "age_label": "", "stale": True}
    return {
        "latest_label": str(value.get("latest_label") or "时间未知")[:120],
        "age_label": str(value.get("age_label") or "")[:120],
        "stale": bool(value.get("stale")),
    }


def _public_report(report, *, kind):
    if not isinstance(report, dict):
        raise _JsonApiError(503, "temporarily_unavailable", retry_after=5)
    generated = report.get("generated_at")
    if isinstance(generated, (int, float)) and not isinstance(generated, bool):
        generated = _iso_utc_or_cst(generated)
    else:
        generated = None
    notes = [str(note)[:1000] for note in (report.get("notes") or []) if str(note).strip()][:20]
    base = {
        "schema_version": 1,
        "report_type": kind,
        "data_state": str(report.get("data_state") or "")[:64],
        "data_state_label": str(report.get("data_state_label") or "")[:1000],
        "cutoff": _iso_utc_or_cst(report.get("cutoff")) if report.get("cutoff") else None,
        "cutoff_label": str(report.get("cutoff_label") or "")[:120],
        "generated_at": generated,
        "generated_at_label": str(report.get("generated_at_label") or "")[:120],
        "freshness": _report_freshness(report.get("freshness")),
        "partial": bool(report.get("partial")),
        "is_historical": bool(report.get("is_historical")),
        "historical_note": str(report.get("historical_note") or "")[:1000],
        "coverage_label": str(report.get("coverage_label") or "")[:1000],
        "notes": notes,
        "evidence_count": int(report.get("evidence_count") or 0),
        "event_group_count": int(report.get("event_group_count") or 0),
        "duplicate_groups_folded": int(report.get("duplicate_groups_folded") or 0),
        "repeat_event_count": int(report.get("repeat_event_count") or 0),
        "display_min_priority": _finite_float(report.get("display_min_priority")),
        "pagination_block": report.get("pagination_block") or None,
        "pagination_notice": str(report.get("pagination_notice") or "")[:500],
    }
    if kind == "daily":
        base.update({
            "date": str(report.get("date") or "")[:10],
            "prev_date": str(report.get("prev_date") or "") or None,
            "next_date": str(report.get("next_date") or "") or None,
            "min_date": str(report.get("min_date") or "") or None,
            "max_date": str(report.get("max_date") or "") or None,
            "is_today": bool(report.get("is_today")),
        })
    else:
        coverage_days = []
        for row in report.get("coverage_days") or []:
            if isinstance(row, dict) and isinstance(row.get("date"), str):
                count = row.get("evidence_count")
                coverage_days.append({
                    "date": row["date"][:10],
                    "has_evidence": bool(row.get("has_evidence")),
                    "partial": bool(row.get("partial")),
                    "evidence_count": count if isinstance(count, int) and not isinstance(count, bool) else None,
                })
        base.update({
            "week": str(report.get("week") or "")[:10],
            "start_date": str(report.get("start_date") or "")[:10],
            "end_date": str(report.get("end_date") or "")[:10],
            "prev_week": str(report.get("prev_week") or "") or None,
            "next_week": str(report.get("next_week") or "") or None,
            "min_week": str(report.get("min_week") or "") or None,
            "max_week": str(report.get("max_week") or "") or None,
            "is_current_week": bool(report.get("is_current_week")),
            "coverage_complete": bool(report.get("coverage_complete")),
            "coverage_days": coverage_days,
            "missing_dates": [str(d)[:10] for d in (report.get("missing_dates") or [])[:10]],
            "highlights": [e for e in (_public_report_entry(h) for h in (report.get("highlights") or [])[:10]) if e],
            "highlights_label": str(report.get("highlights_label") or "")[:200],
        })
    base["blocks"] = _public_report_blocks(report.get("blocks"))
    return base


def _parse_json_report_args(args, *, kind):
    key = "date" if kind == "daily" else "week"
    raw_period = args.get(key)
    block = args.get("block")
    page = args.get("page")
    if raw_period is None and (block is not None or page is not None):
        raise _JsonApiError(400, "invalid_query")
    if raw_period is not None and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_period):
        raise _JsonApiError(400, "invalid_query")
    try:
        if kind == "daily":
            block, page = parse_report_paging(block, page)
        else:
            block, page = parse_weekly_paging(block, page)
    except ValueError as exc:
        raise _JsonApiError(400, "invalid_query") from exc
    return raw_period, block, page


def _build_daily_json(args, now):
    raw_date, block, page = _parse_json_report_args(args, kind="daily")
    try:
        day = daily.parse_report_date(raw_date, now=now)
    except ValueError as exc:
        raise _JsonApiError(400, "invalid_query") from exc
    with readonly() as conn:
        conn.execute("BEGIN")
        try:
            report = daily.build_daily_report(
                conn, day, now, block=block, page=page if block else 1
            )
        finally:
            conn.rollback()
    return _public_report(report, kind="daily")


def _build_weekly_json(args, now):
    raw_week, block, page = _parse_json_report_args(args, kind="weekly")
    try:
        week = weekly.parse_report_week(raw_week, now=now)
    except ValueError as exc:
        raise _JsonApiError(400, "invalid_query") from exc
    with readonly() as conn:
        conn.execute("BEGIN")
        try:
            report = weekly.build_weekly_report(
                conn, week, now, block=block, page=page if block else None
            )
        finally:
            conn.rollback()
    return _public_report(report, kind="weekly")


@app.route(RADAR_API, methods=["GET"], provide_automatic_options=False)
def public_radar_json():
    guarded = _json_request_guard()
    if guarded is not None:
        return guarded
    try:
        args = _strict_json_args(JSON_FIELDS[RADAR_API])
    except _JsonApiError as exc:
        return _json_error(exc.error, exc.status)
    ttl = 15 if args.get("scope", "all") == "all" else 20
    return _run_json_api(RADAR_API, args, _build_radar_json, ttl=ttl, timeout=10)


@app.route(DAILY_API, methods=["GET"], provide_automatic_options=False)
def public_daily_report_json():
    guarded = _json_request_guard()
    if guarded is not None:
        return guarded
    try:
        args = _strict_json_args(JSON_FIELDS[DAILY_API])
    except _JsonApiError as exc:
        return _json_error(exc.error, exc.status)
    return _run_json_api(DAILY_API, args, _build_daily_json, ttl=30, timeout=10)


@app.route(WEEKLY_API, methods=["GET"], provide_automatic_options=False)
def public_weekly_report_json():
    guarded = _json_request_guard()
    if guarded is not None:
        return guarded
    try:
        args = _strict_json_args(JSON_FIELDS[WEEKLY_API])
    except _JsonApiError as exc:
        return _json_error(exc.error, exc.status)
    return _run_json_api(WEEKLY_API, args, _build_weekly_json, ttl=60, timeout=14)


@app.errorhandler(404)
def _json_404(error):
    if request.path.startswith("/api/v1/"):
        return _json_error("not_found", 404)
    return error


@app.errorhandler(405)
def _json_405(error):
    if request.path.startswith("/api/v1/"):
        return _json_error("method_not_allowed", 405)
    return error


app.json_api_registered = True

