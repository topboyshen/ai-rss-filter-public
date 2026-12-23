"""Cached, read-only service observations for the protected ops page.

Only fixed HTTP(S) GET probes with a short timeout are used.  Results are held
briefly in memory; the page never pulls feeds, scores articles, sends
notifications or invokes recovery.  URLs come from deployment configuration
and are never rendered into responses.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

_PROBE_TTL_SECONDS = 30.0
_PROBE_TIMEOUT_SECONDS = 2.5
_PROBE_MAX_BYTES = 64 * 1024
_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, tuple[float, list[dict]]] = {}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _clean_text(value: object, limit: int = 200) -> str:
    return " ".join(str(value or "").split())[:limit]


def _probe_url(url: str, *, accept: tuple[int, ...], must_contain: str | None = None) -> dict:
    started = time.monotonic()
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "ai-filter-ops-readonly", "Accept": "*/*"},
        method="GET",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=_PROBE_TIMEOUT_SECONDS) as response:
            status = int(response.status)
            body = response.read(_PROBE_MAX_BYTES + 1)
        if len(body) > _PROBE_MAX_BYTES:
            return {"status": "warn", "label": "响应过大", "detail": "只读探测响应超过上限", "latency_ms": None}
        if status not in accept:
            return {"status": "warn", "label": f"HTTP {status}", "detail": "只读探测返回非预期状态", "latency_ms": round((time.monotonic() - started) * 1000)}
        if must_contain and must_contain.encode("utf-8") not in body:
            return {"status": "warn", "label": "内容校验失败", "detail": "页面返回 200 但缺少新版入口标记", "latency_ms": round((time.monotonic() - started) * 1000)}
        return {"status": "ok", "label": "可访问", "detail": f"HTTP {status}", "latency_ms": round((time.monotonic() - started) * 1000)}
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        if code in accept:
            try:
                exc.close()
            except Exception:
                pass
            return {"status": "ok", "label": "可访问", "detail": f"HTTP {code}", "latency_ms": round((time.monotonic() - started) * 1000)}
        return {"status": "warn", "label": f"HTTP {code}", "detail": "只读探测返回错误状态", "latency_ms": round((time.monotonic() - started) * 1000)}
    except (OSError, ValueError, TimeoutError) as exc:
        return {"status": "warn", "label": "不可达", "detail": type(exc).__name__, "latency_ms": round((time.monotonic() - started) * 1000)}


def _configured_specs() -> list[dict]:
    specs = []
    admin_base = (os.environ.get("AI_FILTER_WEB_BASE_URL") or "").strip().rstrip("/")
    if not admin_base:
        admin_base = "http://127.0.0.1:5000"
    specs.append({
        "key": "process",
        "label": "进程存活（主 API/Web）",
        "url": admin_base + "/health",
        "accept": (200,),
        "must_contain": None,
        "detail_note": "探测主服务 /health，不执行恢复",
    })
    rsshub = (os.environ.get("AI_FILTER_RSSHUB_BASE_URL") or "").strip().rstrip("/")
    if rsshub:
        specs.append({
            "key": "rsshub",
            "label": "RSSHub",
            "url": rsshub + "/healthz",
            "accept": (200,),
            "must_contain": None,
            "detail_note": "探测 RSSHub /healthz",
        })
    else:
        specs.append({"key": "rsshub", "label": "RSSHub", "url": None, "detail_note": "未配置 RSSHub 观测地址"})
    configurable = (
        ("reading", "阅读站", "AI_FILTER_READING_PROBE_URL", (200,), b"/reading/"),
        ("npm", "NPM", "AI_FILTER_NPM_PROBE_URL", (200, 301, 302, 308), None),
        ("miniflux", "Miniflux", "AI_FILTER_MINIFLUX_PROBE_URL", (200,), None),
    )
    for key, label, env_name, accept, marker in configurable:
        url = (os.environ.get(env_name) or "").strip()
        specs.append({
            "key": key,
            "label": label,
            "url": url or None,
            "accept": accept,
            "must_contain": marker.decode() if marker else None,
            "detail_note": "只读 HTTP 探测；未配置观测地址时显示未知",
        })
    return specs


def _run_spec(spec: dict) -> dict:
    base = {
        "key": spec["key"],
        "label": spec["label"],
        "checked_at": int(time.time()),
        "note": spec.get("detail_note", ""),
    }
    url = spec.get("url")
    if not url:
        return {**base, "status": "unknown", "label_text": "未知", "detail": "未配置观测地址", "latency_ms": None}
    if not isinstance(url, str) or not (url.startswith("http://") or url.startswith("https://")):
        return {**base, "status": "unknown", "label_text": "未知", "detail": "观测地址无效", "latency_ms": None}
    result = _probe_url(url, accept=spec.get("accept", (200,)), must_contain=spec.get("must_contain"))
    return {
        **base,
        "status": result["status"],
        "label_text": result["label"],
        "detail": result["detail"],
        "latency_ms": result["latency_ms"],
    }


def collect_service_probes(now: float | None = None) -> list[dict]:
    current = time.time() if now is None else float(now)
    with _CACHE_LOCK:
        cached = _CACHE.get("services")
        if cached and 0 <= current - cached[0] < _PROBE_TTL_SECONDS:
            return cached[1]
    specs = _configured_specs()
    try:
        with ThreadPoolExecutor(max_workers=min(5, len(specs))) as executor:
            results = list(executor.map(_run_spec, specs))
    except Exception:
        results = [
            {"key": spec["key"], "label": spec["label"], "status": "unknown", "label_text": "未知", "detail": "探测未完成", "latency_ms": None, "checked_at": int(current), "note": spec.get("detail_note", "")}
            for spec in specs
        ]
    with _CACHE_LOCK:
        _CACHE["services"] = (current, results)
    return results


def _reset_for_tests() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


__all__ = ["collect_service_probes"]
