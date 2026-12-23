"""Market quote publication for the worker and cache-only reads for the web."""

import logging
import math
import threading
import time
from html import escape as html_escape

from utils.beijing_time import beijing_fromtimestamp

logger = logging.getLogger(__name__)
_quotes_cache_lock = threading.Lock()
_quotes_refresh_lock = threading.Lock()
_quotes_cache: dict = {"html": None, "ts": 0.0}
QUOTES_CACHE_TTL_SEC = 300.0

_MARKET_QUOTE_SYMBOLS = ("sh000001", "sz399001", "sz399006", "usQQQ")
_MARKET_QUOTE_SYMBOL_KEYS = {symbol.casefold() for symbol in _MARKET_QUOTE_SYMBOLS}


def cached_quotes_html() -> str | None:
    from services.shared_cache import get_shared_json

    shared = get_shared_json("quotes")
    if shared and isinstance(shared.get("html"), str):
        return shared["html"]
    with _quotes_cache_lock:
        return _quotes_cache["html"]


def _quote_refresh_role_allowed() -> bool:
    """Production Web processes are cache readers and must never fetch quotes."""
    from services.shared_cache import process_role

    return process_role() in {"worker", "all"}


def _validated_market_snapshot(quotes, captured_at: int):
    """Return ordered quotes and DB rows only when the complete batch is valid."""
    if not isinstance(quotes, dict):
        raise ValueError("quote response must be a mapping")

    by_symbol = {}
    for quote in quotes.values():
        if not isinstance(quote, dict):
            raise ValueError("quote record must be a mapping")
        symbol = quote.get("symbol")
        if not isinstance(symbol, str):
            raise ValueError("quote symbol is missing")
        key = symbol.casefold()
        if key not in _MARKET_QUOTE_SYMBOL_KEYS or key in by_symbol:
            raise ValueError("unexpected or duplicate quote symbol")
        by_symbol[key] = quote

    if set(by_symbol) != _MARKET_QUOTE_SYMBOL_KEYS:
        raise ValueError("incomplete quote response")

    trade_date = beijing_fromtimestamp(captured_at).strftime("%Y-%m-%d")
    ordered = []
    rows = []
    for expected_symbol in _MARKET_QUOTE_SYMBOLS:
        quote = by_symbol[expected_symbol.casefold()]
        name = quote.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("quote name is missing")

        numeric = {}
        for field in ("price", "last_close", "change_amt", "change_pct"):
            value = quote.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"invalid quote field: {field}")
            value = float(value)
            if not math.isfinite(value):
                raise ValueError(f"non-finite quote field: {field}")
            numeric[field] = value
        if numeric["price"] <= 0 or numeric["last_close"] <= 0:
            raise ValueError("quote prices must be positive")

        normalized = {
            **quote,
            "symbol": expected_symbol,
            "name": name.strip(),
            **numeric,
        }
        ordered.append(normalized)
        rows.append(
            {
                "symbol": expected_symbol,
                "name": normalized["name"],
                "price": numeric["price"],
                "prev_close": numeric["last_close"],
                "change_amt": numeric["change_amt"],
                "change_pct": numeric["change_pct"],
                "ts": captured_at,
                "trade_date": trade_date,
            }
        )
    return ordered, rows


def _refresh_quotes_cache():
    from services.admission_fence import AdmissionClosed, admission

    try:
        with admission("quotes_poll", kind="intake"):
            return _refresh_quotes_admitted()
    except AdmissionClosed:
        return False


def _refresh_quotes_admitted():
    if not _quote_refresh_role_allowed():
        logger.error("[Quotes] web role attempted to start market refresh")
        return False
    if not _quotes_refresh_lock.acquire(blocking=False):
        return False
    try:
        from db.database import store_market_prices
        from modules.a_stock_data import tencent_quote
        from services.refresh import refresh_execution_lock
        from services.shared_cache import redis_enabled, set_shared_json

        captured_at = int(time.time())
        quotes = tencent_quote(list(_MARKET_QUOTE_SYMBOLS))
        ordered_quotes, snapshot_rows = _validated_market_snapshot(quotes, captured_at)

        cells = []
        for quote in ordered_quotes:
            is_up = quote["change_amt"] >= 0
            color_style = "color:#e74c3c" if is_up else "color:#3498db"
            sign = "\u25b2" if is_up else "\u25bc"
            cells.append(
                '<div style="background:linear-gradient(135deg,hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 7%),0.74),hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 2%),0.46));'
                "border-radius:18px;padding:13px 14px;"
                "border:1px solid hsla(var(--bgh),var(--bgs),calc(var(--bgl) + 22%),0.16);"
                "box-shadow:0 10px 28px rgba(0,0,0,.16);"
                'min-width:0;backdrop-filter:blur(10px);">'
                '<div style="font-size:11px;color:var(--color-text-subdue,inherit);'
                'margin-bottom:6px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">'
                + html_escape(quote["name"])
                + "</div>"
                '<div style="font-size:18px;font-weight:800;color:var(--color-text-base,inherit);'
                'letter-spacing:-0.035em;line-height:1.05;">'
                + html_escape(f'{quote["price"]:.2f}')
                + "</div>"
                '<div style="font-size:12px;margin-top:7px;font-weight:700;'
                + color_style
                + '">'
                + sign
                + " "
                + html_escape(f'{quote["change_amt"]:+.2f}')
                + ' <span style="opacity:0.78">('
                + html_escape(f'{quote["change_pct"]:+.2f}')
                + "%)</span></div></div>"
            )

        html = (
            '<div style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;">'
            + '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(132px,1fr));gap:10px;">'
            + "".join(cells)
            + "</div></div>"
        )

        shared_ok = set_shared_json(
            "quotes",
            {"html": html, "ts": captured_at},
            int(QUOTES_CACHE_TTL_SEC * 2),
        )
        if redis_enabled() and not shared_ok:
            logger.warning("[Quotes] Redis shared-cache write failed")
            return False

        # Persist only after the full response and shared-cache publication pass.
        # Event enrichment holds this cross-process writer lock around its long
        # BEGIN IMMEDIATE transaction.  The compatibility table is a replaceable
        # latest snapshot, so defer one frame instead of waiting on SQLite and
        # turning an otherwise fresh Redis publication into a refresh failure.
        with refresh_execution_lock() as persistence_lock_acquired:
            if persistence_lock_acquired:
                store_market_prices(snapshot_rows)
            else:
                logger.info(
                    "[Quotes] SQLite persistence deferred: refresh writer busy"
                )
        with _quotes_cache_lock:
            _quotes_cache["html"] = html
            _quotes_cache["ts"] = captured_at
        return True
    except Exception as e:
        logger.warning("[Quotes] 行情后台刷新失败: %s", str(e)[:120])
        return False
    finally:
        _quotes_refresh_lock.release()


# 常驻行情刷新线程（每 worker 一条）：启动即预热，TTL 过半即续期，失败短间隔重试。
# 请求路径只读缓存，永不发起外部请求。
_quotes_refresher_lock = threading.Lock()
_quotes_refresher_stop = threading.Event()
_quotes_refresher_thread: threading.Thread | None = None
QUOTES_REFRESH_INTERVAL_SEC = QUOTES_CACHE_TTL_SEC / 2
QUOTES_RETRY_INTERVAL_SEC = 15.0


def _quotes_refresher_loop():
    while not _quotes_refresher_stop.is_set():
        ok = _refresh_quotes_cache()
        _quotes_refresher_stop.wait(
            QUOTES_REFRESH_INTERVAL_SEC if ok else QUOTES_RETRY_INTERVAL_SEC
        )


def ensure_quotes_refresher() -> threading.Thread | None:
    global _quotes_refresher_thread
    if not _quote_refresh_role_allowed():
        return None

    with _quotes_refresher_lock:
        if _quotes_refresher_thread is not None:
            if _quotes_refresher_thread.is_alive():
                return _quotes_refresher_thread
            logger.error("[Quotes] refresher thread died; starting replacement")
        _quotes_refresher_stop.clear()
        thread = threading.Thread(
            target=_quotes_refresher_loop, name="quotes-refresher", daemon=True
        )
        thread.start()
        _quotes_refresher_thread = thread
        return thread


def stop_quotes_refresher(timeout: float = 10.0) -> bool:
    global _quotes_refresher_thread
    with _quotes_refresher_lock:
        _quotes_refresher_stop.set()
        if _quotes_refresher_thread is not None:
            _quotes_refresher_thread.join(timeout=timeout)
            if _quotes_refresher_thread.is_alive():
                return False
            _quotes_refresher_thread = None
        return True


def latest_public_market_quotes(now: int | None = None) -> list[dict[str, object]] | None:
    """Read the latest persisted four-index quote snapshot without fetching.

    These are cached observations, not live quotes; missing symbols stay null
    instead of being zero-filled.
    """
    import sqlite3
    from db.database import get_read_only_connection
    from utils.beijing_time import beijing_fromtimestamp

    labels = (
        ("sh000001", "上证指数"),
        ("sz399001", "深证成指"),
        ("sz399006", "创业板指"),
        ("usQQQ", "纳指100ETF-Invesco"),
    )
    by_symbol: dict[str, dict[str, object]] = {}
    try:
        with get_read_only_connection() as conn:
            rows = conn.execute(
                "SELECT symbol, name, price, prev_close, change_pct, ts, trade_date "
                "FROM market_prices WHERE symbol IN (?, ?, ?, ?) "
                "ORDER BY ts DESC, symbol ASC",
                tuple(symbol for symbol, _label in labels),
            ).fetchall()
        for row in rows:
            symbol = str(row["symbol"] if hasattr(row, "keys") else row[0])
            if symbol in by_symbol:
                continue
            if hasattr(row, "keys"):
                by_symbol[symbol] = dict(row)
            else:
                by_symbol[symbol] = {
                    "symbol": symbol, "name": row[1], "price": row[2],
                    "prev_close": row[3], "change_pct": row[4], "ts": row[5],
                    "trade_date": row[6],
                }
    except (sqlite3.Error, OSError):
        return None
    items: list[dict[str, object]] = []
    for symbol, fallback_name in labels:
        row = by_symbol.get(symbol)
        if not row:
            items.append({
                "label": fallback_name, "value": None, "change_pct": None,
                "direction": None, "note": "暂无行情缓存",
            })
            continue
        name = str(row.get("name") or fallback_name).strip() or fallback_name
        try:
            price = float(row.get("price"))
        except (TypeError, ValueError):
            price = float("nan")
        try:
            change_pct = float(row.get("change_pct"))
        except (TypeError, ValueError):
            change_pct = float("nan")
        ts = row.get("ts")
        trade_date = str(row.get("trade_date") or "").strip()
        direction = None
        if change_pct == change_pct and abs(change_pct) != float("inf"):
            direction = "up" if change_pct > 0 else "down" if change_pct < 0 else "flat"
        else:
            change_pct = None
        value = f"{price:.2f}" if price == price and abs(price) != float("inf") else None
        try:
            stamp = beijing_fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError, OverflowError, OSError):
            stamp = "时间未知"
        if trade_date:
            note = f"行情缓存（非实时报价）· {trade_date} · 采集 {stamp}"
        else:
            note = f"行情缓存（非实时报价）· 采集 {stamp}"
        items.append({
            "label": name, "value": value, "change_pct": change_pct,
            "direction": direction, "note": note,
        })
    return items
