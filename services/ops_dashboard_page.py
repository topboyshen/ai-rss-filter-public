"""Read-only data builder for the protected /dashboard/ops page."""

from __future__ import annotations

import os
import time
from datetime import datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from db import database as database_module
from routes.shared import DB, _cfg, _staleness_info, is_refresh_job_running
from services.dashboard_ops import build_dashboard_ops
from services.navigation_origins import dashboard_origin, reading_url
from services.ops_service_probes import collect_service_probes
from services.release_info import release_version
from utils.helpers import feed_data_health, format_article_display_title, plain_text_from_markup


_CST = ZoneInfo("Asia/Shanghai")


def _freshness_time_text(value) -> str:
    if value is None or value == "":
        return "无记录"
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            parsed = datetime.fromtimestamp(float(value), _CST)
        else:
            text = str(value).strip()
            if text.isdigit():
                parsed = datetime.fromtimestamp(int(text), _CST)
            else:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
                if parsed.tzinfo is not None:
                    parsed = parsed.astimezone(_CST)
        return parsed.strftime("%m-%d %H:%M")
    except (ValueError, TypeError, OverflowError, OSError):
        return "无记录"


def _bytes_text(value) -> str:
    if type(value) is not int or value < 0:
        return "未知"
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    size = float(value)
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return "未知"


def _ratio_text(used, total) -> str:
    if type(used) is not int or type(total) is not int or total <= 0 or used < 0:
        return "未知"
    return f"{used / total * 100:.1f}%"


def _host_metrics_view(metrics):
    host = metrics.get("host") if isinstance(metrics, dict) else None
    if not isinstance(host, dict):
        return {
            "available": False, "checked_at": "未知", "cpu": "未知", "memory": "未知",
            "disk": "未知", "users": "未知",
        }
    cpu_count = host.get("cpu_count")
    usage = host.get("cpu_usage_pct")
    load = [host.get("load_1m"), host.get("load_5m"), host.get("load_15m")]
    if type(cpu_count) is int and cpu_count > 0 and isinstance(usage, (int, float)) and all(
        isinstance(v, (int, float)) for v in load
    ):
        cpu_text = f"使用率 {usage:.1f}% · 负载 {load[0]:.2f}/{load[1]:.2f}/{load[2]:.2f} · {cpu_count} 核"
    else:
        cpu_text = "未知"
    mem_total, mem_used = host.get("memory_total_bytes"), host.get("memory_used_bytes")
    if type(mem_total) is int and type(mem_used) is int and mem_total > 0:
        mem_text = f"{_bytes_text(mem_used)} / {_bytes_text(mem_total)}（{_ratio_text(mem_used, mem_total)}）"
    else:
        mem_text = "未知"
    disk_total, disk_used = host.get("disk_total_bytes"), host.get("disk_used_bytes")
    if type(disk_total) is int and type(disk_used) is int and disk_total > 0:
        disk_text = f"挂载 / · {_bytes_text(disk_used)} / {_bytes_text(disk_total)}（{_ratio_text(disk_used, disk_total)}）"
    else:
        disk_text = "未知"
    users = host.get("logged_in_users")
    users_text = f"{users} 个登录用户" if type(users) is int and users >= 0 else "未知"
    collected = host.get("collected_at")
    checked_at = time.strftime("%Y-%m-%d %H:%M:%S CST", time.localtime(collected)) if type(collected) is int and collected > 0 else "未知"
    return {
        "available": True,
        "checked_at": checked_at,
        "cpu": cpu_text,
        "memory": mem_text,
        "disk": disk_text,
        "users": users_text,
    }


def _feed_rows(cfg, now):
    from routes.dashboard_routes import _ops_cached_value, _get_feed_health_snapshot, _feed_health_badge

    def load():
        return _get_feed_health_snapshot()

    rows, details = _ops_cached_value("dashboard-ops-feeds", 30.0, load)
    result = []
    for row in rows:
        if not isinstance(row, (tuple, list)) or len(row) < 12:
            continue
        url, name = row[0], row[1] or "未命名源"
        last_check, success, _fail, total, passed, avg_score = (
            row[2], row[4], row[5], row[6], row[7], row[8]
        )
        last_error, consecutive = row[9], row[10]
        data_health = feed_data_health(row, cfg)
        metric = details.get(url) or {
            "threshold": 0, "rate_text": "暂无24h样本", "breakdown_text": "暂无24小时样本",
            "zero_output_reason": "", "counts": {},
        }
        age = max(0, int(now - int(last_check))) if last_check else None
        state, color, bg = _feed_health_badge(last_error, age, data_health, total, success)
        if age is None:
            age_text = "无数据"
        elif age < 60:
            age_text = "刚刚"
        elif age < 3600:
            age_text = f"{age // 60}分钟前"
        elif age < 86400:
            age_text = f"{age // 3600}小时前"
        else:
            age_text = f"{age // 86400}天前"
        result.append({
            "name": str(name)[:120],
            "state": state,
            "state_color": color,
            "state_bg": bg,
            "total": int(total or 0),
            "passed": int(passed or 0),
            "rate_text": str(metric.get("rate_text") or ""),
            "threshold": metric.get("threshold"),
            "breakdown": str(metric.get("breakdown_text") or ""),
            "zero_reason": str(metric.get("zero_output_reason") or ""),
            "age": age_text,
            "avg_score": f"{avg_score:.1f}" if isinstance(avg_score, (int, float)) else "—",
            "has_error": bool(last_error),
            "consecutive_empty": int(consecutive or 0),
        })
    return result


def _source_observations(cfg, now):
    """Three observed sources, at most two cached items each (six total)."""
    rsshub = (os.environ.get("AI_FILTER_RSSHUB_BASE_URL") or "http://rsshub:1200").strip().rstrip("/")
    sources = (
        ("cls", "财联社电报", rsshub + "/cls/telegraph/watch"),
        ("wallstreetcn", "华尔街见闻实时", rsshub + "/wallstreetcn/live"),
        ("gelonghui", "格隆汇", rsshub + "/gelonghui/home"),
    )
    output = []
    for key, label, url in sources:
        items = []
        degraded = False
        note = ""
        try:
            rows = list(DB.get_entries_for_cached_rss(cfg, hours=48, limit=2, feed_url=url) or [])
            if not rows:
                degraded = True
                rows = list(DB.get_recent_entries_for_feed_preview(
                    cfg, hours=24 * 7, limit=2, feed_url=url, order_by="recent"
                ) or [])
                note = "以观察流/最近记录显示" if rows else "暂无缓存观察（可能采集暂停或该源尚无条目）"
            for row in rows[:2]:
                if not isinstance(row, (tuple, list)) or len(row) < 8:
                    continue
                link, title, raw_title, score, _tag, logic, summary, created_at = row[:8]
                if any("\ufffd" in str(value) for value in row):
                    continue
                display = plain_text_from_markup(format_article_display_title(title, raw_title)) or plain_text_from_markup(raw_title or title) or "未命名情报"
                if len(display) > 96:
                    display = display[:95].rstrip() + "…"
                safe_link = ""
                try:
                    parsed = urlsplit(str(link or ""))
                    if parsed.scheme in {"http", "https"} and parsed.netloc and parsed.username is None and parsed.password is None:
                        safe_link = str(link)
                except ValueError:
                    safe_link = ""
                try:
                    score_text = f"{float(score):.1f}"
                except (TypeError, ValueError):
                    score_text = "--"
                items.append({
                    "title": display,
                    "url": safe_link,
                    "score": score_text,
                    "created_at": int(created_at) if isinstance(created_at, (int, float)) and not isinstance(created_at, bool) else None,
                    "observed": degraded,
                })
        except Exception:
            degraded = True
            note = "缓存读取失败，当前观察不可用"
        output.append({
            "key": key,
            "label": label,
            "items": items[:2],
            "degraded": bool(degraded),
            "note": note,
        })
    return output


def _valid_public_url(value: str | None) -> str:
    if not isinstance(value, str) or len(value) > 2048:
        return ""
    try:
        parsed = urlsplit(value)
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password:
        return ""
    if parsed.query or parsed.fragment:
        return ""
    return value.rstrip("/")


def _links():
    origin = dashboard_origin() or ""
    reading = reading_url()
    rsshub = _valid_public_url(os.environ.get("AI_FILTER_RSSHUB_PUBLIC_URL"))
    miniflux = _valid_public_url(os.environ.get("AI_FILTER_MINIFLUX_PUBLIC_URL"))
    return {
        "dashboard_origin": origin,
        "dashboard": origin + "/dashboard" if origin else "/dashboard",
        "events": origin + "/dashboard/events" if origin else "/dashboard/events",
        "today": origin + "/dashboard/events/today" if origin else "/dashboard/events/today",
        "briefing": origin + "/briefing?format=html" if origin else "/briefing?format=html",
        "quotes": origin + "/quotes" if origin else "/quotes",
        "reading": reading or "",
        "reading_quality": (reading.rstrip("/") + "/quality") if reading else "",
        "reading_events": (reading.rstrip("/") + "/events") if reading else "",
        "reading_research": (reading.rstrip("/") + "/research") if reading else "",
        "reading_news": (reading.rstrip("/") + "/news") if reading else "",
        "rsshub": rsshub,
        "rsshub_health": (rsshub + "/healthz") if rsshub else "",
        "miniflux": miniflux,
        "miniflux_health": (miniflux + "/healthcheck") if miniflux else "",
        "health": origin + "/health" if origin else "",
        "readiness": origin + "/readiness" if origin else "",
        "status": origin + "/status" if origin else "",
        "digest": origin + "/digest?format=html&hours=24&min_score=8" if origin else "",
    }


def build_ops_page_data(*, now: float | None = None) -> dict:
    current = time.time() if now is None else float(now)
    cfg = _cfg()
    freshness = _staleness_info(cfg)
    refresh_running = is_refresh_job_running()
    stats_row = DB.get_stats()
    rows, _details = (lambda pair: pair)(__import__("routes.dashboard_routes", fromlist=["_ops_cached_value", "_get_feed_health_snapshot"])._ops_cached_value(
        "dashboard-ops-feeds", 30.0,
        lambda: __import__("routes.dashboard_routes", fromlist=["_get_feed_health_snapshot"])._get_feed_health_snapshot(),
    ))
    dashboard_ops = build_dashboard_ops(
        cfg, rows, freshness, refresh_running=refresh_running,
        db_path=database_module.DB_PATH, now=current,
    )
    total_req, api_calls, cache_hits, sim_hits, blacklist_hits, fast_pass_hits, filtered, passed = (
        list(stats_row[:8]) if stats_row else [0] * 8
    )
    total_processed = int(filtered or 0) + int(passed or 0)
    pass_rate = round(int(passed or 0) / total_processed * 100, 1) if total_processed else 0.0
    savings_rate = round(
        (int(cache_hits or 0) + int(sim_hits or 0) + int(blacklist_hits or 0) + int(fast_pass_hits or 0))
        / total_processed * 100,
        1,
    ) if total_processed else 0.0
    if refresh_running:
        status_key, status_text = "info", "刷新中"
    elif freshness.get("stale"):
        status_key, status_text = "warn", "数据过期"
    elif freshness.get("degraded"):
        status_key, status_text = "warn", "部分源异常"
    else:
        status_key, status_text = "ok", "运行正常"
    last_full_text = _freshness_time_text(freshness.get("last_full_refresh_at"))
    services = collect_service_probes(now=current)
    host_checks = {c.get("name"): c for c in dashboard_ops["service"].get("checks", [])}
    data_state = dashboard_ops["news"]
    data_service = {
        "key": "data_freshness",
        "label": "数据新鲜度",
        "status": "warn" if freshness.get("stale") or freshness.get("degraded") or refresh_running else data_state.get("status", "unknown"),
        "label_text": status_text,
        "detail": data_state.get("detail", ""),
        "checked_at": data_state.get("attempt_time") or last_full_text,
        "note": "只读状态；采集暂停期间不触发拉源或恢复",
        "latency_ms": None,
    }
    # Add recorded release-container status to the process item without hiding the live probe.
    release_check = host_checks.get("release_containers")
    for item in services:
        if item.get("key") == "process" and release_check:
            item["note"] = f"{item.get('note','')} · 宿主发布与容器检查：{release_check.get('label','未知')}"
    ordered_services = [services[0] if services and services[0].get("key") == "process" else {
        "key": "process", "label": "进程存活（主 API/Web）", "status": "unknown", "label_text": "未知", "detail": "未记录", "latency_ms": None, "checked_at": int(current), "note": "",
    }, data_service]
    for key in ("reading", "npm", "rsshub", "miniflux"):
        match = next((item for item in services if item.get("key") == key), None)
        ordered_services.append(match or {
            "key": key, "label": key, "status": "unknown", "label_text": "未知", "detail": "未配置", "latency_ms": None, "checked_at": int(current), "note": "",
        })
    return {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S CST", time.localtime(current)),
        "release_version": release_version(),
        "refresh_running": bool(refresh_running),
        "ops_summary": {
            "status_key": status_key,
            "status_text": status_text,
            "status_note": "刷新任务正在执行" if refresh_running else "Feed 数据新鲜度",
            "last_refresh": last_full_text,
            "pass_rate": f"{pass_rate}%",
            "pass_detail": f"{int(passed or 0)}/{total_processed} 篇",
            "savings_rate": f"{savings_rate}%",
            "api_detail": f"LLM 调用 {int(api_calls or 0)} 次",
        },
        "host": _host_metrics_view(dashboard_ops["service"].get("metrics")),
        "host_service": dashboard_ops["service"],
        "news": dashboard_ops["news"],
        "queue": dashboard_ops["queue"],
        "market": dashboard_ops.get("market") or [],
        "attention": dashboard_ops["attention"],
        "feeds": _feed_rows(cfg, current),
        "source_observations": _source_observations(cfg, current),
        "services": ordered_services,
        "links": _links(),
    }
