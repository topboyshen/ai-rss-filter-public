"""Phase 1B incremental Scrapling feed adapter with isolated persistent state.

The adapter reuses ``utils.scrapling_feed_core`` for parsing, canonical links
and RSS serialization.  It never imports Scrapling at module import time and
never calls the scoring pipeline, models, the production database or webhooks.
"""
from __future__ import annotations

import fcntl
import hashlib
import os
import random
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from utils import scrapling_feed_core as core
from utils.helpers import capture_feed_fetch_trace, fetch_feed

ProbeError = core.ProbeError
SourceConfig = core.SourceConfig
ListingItem = core.ListingItem
ParseResult = core.ParseResult
FullParseResult = core.FullParseResult
build_rss = core.build_rss
load_sources = core.load_sources


def parse_listing(html, source, *, selector_cls=None):
    return core.parse_listing(
        html, source, selector_cls=selector_cls,
        reject_sensitive_links=True, require_time_of_day=True,
    )


def parse_listing_full(html, source, *, selector_cls=None):
    return core.parse_listing_full(
        html, source, selector_cls=selector_cls,
        reject_sensitive_links=True, require_time_of_day=True,
    )

RATE_LIMIT_MIN_INTERVAL_SECONDS = 900.0
RATE_LIMIT_JITTER_SECONDS = 60.0
RATE_LIMIT_FAILURE_THRESHOLD = 3
RATE_LIMIT_PAUSE_SECONDS = 3600.0
STATE_SCHEMA_VERSION = 2


@dataclass(frozen=True)
class RateLimitPolicy:
    min_interval_seconds: float = RATE_LIMIT_MIN_INTERVAL_SECONDS
    jitter_seconds: float = RATE_LIMIT_JITTER_SECONDS
    failure_threshold: int = RATE_LIMIT_FAILURE_THRESHOLD
    pause_seconds: float = RATE_LIMIT_PAUSE_SECONDS


DEFAULT_RATE_LIMIT_POLICY = RateLimitPolicy()


@dataclass(frozen=True)
class RoundResult:
    source: str
    status: str
    matched: int
    duplicate: int
    unrecognized: int
    pending_after_ack: int
    held_historical: int
    batch_id: str | None = None
    rss: bytes | None = None
    error_category: str = ""

    def report_row(self) -> dict[str, object]:
        return {
            "source": self.source,
            "status": self.status,
            "matched": self.matched,
            "duplicate": self.duplicate,
            "unrecognized": self.unrecognized,
            "pending_after_ack": self.pending_after_ack,
            "held_historical": self.held_historical,
        }


@dataclass(frozen=True)
class FetchAttempt:
    source: str
    status: str
    attempted: bool
    error_category: str = ""
    payload: bytes | None = None


_SCHEMA = """
CREATE TABLE source_state (
    source TEXT PRIMARY KEY,
    listing_url TEXT NOT NULL,
    baseline_established INTEGER NOT NULL DEFAULT 0,
    baseline_at TEXT,
    last_attempt_at TEXT,
    last_success_at TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    next_allowed_at TEXT,
    paused_until TEXT,
    next_pending_seq INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE items (
    source TEXT NOT NULL,
    link TEXT NOT NULL,
    title TEXT NOT NULL,
    source_date TEXT,
    date_status TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    published_at TEXT,
    state TEXT NOT NULL,
    held_reason TEXT NOT NULL DEFAULT '',
    pending_order INTEGER,
    PRIMARY KEY (source, link)
);
CREATE TABLE batches (
    batch_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    delivered_at TEXT,
    item_count INTEGER NOT NULL
);
CREATE TABLE batch_items (
    batch_id TEXT NOT NULL,
    source TEXT NOT NULL,
    link TEXT NOT NULL,
    position INTEGER NOT NULL,
    PRIMARY KEY (batch_id, link)
);
"""
_REQUIRED_COLUMNS = {
    "source_state": {
        "source", "listing_url", "baseline_established", "baseline_at", "last_attempt_at",
        "last_success_at", "consecutive_failures", "next_allowed_at",
        "paused_until", "next_pending_seq",
    },
    "items": {
        "source", "link", "title", "source_date", "date_status",
        "first_seen_at", "published_at", "state", "held_reason",
        "pending_order",
    },
    "batches": {
        "batch_id", "source", "status", "created_at", "delivered_at",
        "item_count",
    },
    "batch_items": {"batch_id", "source", "link", "position"},
}
_ALLOWED_ITEM_STATES = frozenset({"baseline", "pending", "delivered", "held"})
_STATE_LOCKS: dict[str, threading.Lock] = {}
_STATE_LOCKS_GUARD = threading.Lock()


def _require_now(now: object) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ProbeError("now must be timezone-aware")
    return now.astimezone(timezone.utc)


@contextmanager
def _state_lock(state_path: Path):
    key = str(Path(state_path).resolve())
    with _STATE_LOCKS_GUARD:
        lock = _STATE_LOCKS.setdefault(key, threading.Lock())
    with lock:
        lock_path = Path(key + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def _validate_schema(conn: sqlite3.Connection) -> None:
    for table, required in _REQUIRED_COLUMNS.items():
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not required.issubset(columns):
            raise ProbeError("state file invalid")


def _validate_connection(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version != STATE_SCHEMA_VERSION:
        raise ProbeError("state file invalid")
    _validate_schema(conn)
    check = conn.execute("PRAGMA quick_check").fetchone()
    if not check or check[0] != "ok":
        raise ProbeError("state file invalid")


class StateStore:
    """One SQLite state file. All rows are explicitly keyed by source."""

    def __init__(self, path):
        self.path = Path(path)
        self._conn: sqlite3.Connection | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.path), timeout=5.0, isolation_level=None)
            self._conn = conn
            conn.execute("PRAGMA foreign_keys=ON")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                tables = [
                    row[0] for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' "
                        "AND name NOT LIKE 'sqlite_%'"
                    )
                ]
                if tables:
                    raise ProbeError("state file invalid")
                conn.executescript(_SCHEMA)
                conn.execute(f"PRAGMA user_version={STATE_SCHEMA_VERSION}")
            _validate_connection(conn)
        except ProbeError:
            self.close()
            raise
        except sqlite3.Error:
            self.close()
            raise ProbeError("state file invalid") from None

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    @contextmanager
    def transaction(self):
        assert self._conn is not None
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")


def _parse_state_dt(value: object) -> datetime | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ProbeError("state file invalid")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ProbeError("state file invalid") from None
    if parsed.tzinfo is None:
        raise ProbeError("state file invalid")
    return parsed.astimezone(timezone.utc)


def _source_state(
    conn: sqlite3.Connection, source: str, *, create: bool,
    listing_url: str | None = None,
):
    if create:
        if not isinstance(listing_url, str) or not listing_url:
            raise ProbeError("state file invalid")
        conn.execute(
            "INSERT OR IGNORE INTO source_state(source, listing_url) VALUES (?, ?)",
            (source, listing_url),
        )
    row = conn.execute(
        "SELECT baseline_established, baseline_at, last_attempt_at, "
        "last_success_at, consecutive_failures, next_allowed_at, "
        "paused_until, next_pending_seq, listing_url "
        "FROM source_state WHERE source=?",
        (source,),
    ).fetchone()
    if row is None:
        return None
    baseline, failures, seq, stored_url = row[0], row[4], row[7], row[8]
    if (
        baseline not in (0, 1)
        or type(failures) is not int
        or failures < 0
        or type(seq) is not int
        or seq < 0
        or not isinstance(stored_url, str)
        or not stored_url
    ):
        raise ProbeError("state file invalid")
    if listing_url is not None and stored_url != listing_url:
        raise ProbeError("source endpoint mismatch")
    return {
        "baseline_established": bool(baseline),
        "baseline_at": _parse_state_dt(row[1]),
        "last_attempt_at": _parse_state_dt(row[2]),
        "last_success_at": _parse_state_dt(row[3]),
        "consecutive_failures": failures,
        "next_allowed_at": _parse_state_dt(row[5]),
        "paused_until": _parse_state_dt(row[6]),
        "next_pending_seq": seq,
        "listing_url": stored_url,
    }


def _read_pending_count(state_path, source: str) -> int:
    path = Path(state_path)
    if not path.exists() or path.stat().st_size == 0:
        return 0
    try:
        conn = sqlite3.connect(
            f"file:{path}?mode=ro", uri=True, timeout=5.0
        )
    except sqlite3.Error:
        raise ProbeError("state file invalid") from None
    try:
        _validate_connection(conn)
        row = conn.execute(
            "SELECT COUNT(*) FROM items WHERE source=? AND state='pending'",
            (source,),
        ).fetchone()
        return int(row[0])
    except sqlite3.Error:
        raise ProbeError("state file invalid") from None
    finally:
        conn.close()


def _validate_listing_url(value: str) -> None:
    try:
        parsed = urlsplit(value)
    except ValueError:
        raise ProbeError("listing URL is not allowed") from None
    if core._query_has_sensitive_parameter(parsed.query):
        raise ProbeError("listing URL is not allowed")


def _verify_existing_endpoint(state_path, source: SourceConfig) -> None:
    path = Path(state_path)
    if not path.exists() or path.stat().st_size == 0:
        return
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error:
        raise ProbeError("state file invalid") from None
    try:
        _validate_connection(conn)
        row = conn.execute(
            "SELECT listing_url FROM source_state WHERE source=?",
            (source.name,),
        ).fetchone()
        if row is not None:
            stored = row[0]
            if not isinstance(stored, str) or not stored:
                raise ProbeError("state file invalid")
            if stored != source.listing_url:
                raise ProbeError("source endpoint mismatch")
    except sqlite3.Error:
        raise ProbeError("state file invalid") from None
    finally:
        conn.close()


def resolve_source(
    config_path,
    source_name: str | None = None,
    *,
    target_url: str | None = None,
    require_enabled: bool = True,
) -> SourceConfig:
    """Validate config, unique name/endpoint and explicit enabled flag."""
    sources = load_sources(Path(config_path))
    for source in sources:
        _validate_listing_url(source.listing_url)
    endpoints = [source.listing_url for source in sources]
    if len(set(endpoints)) != len(endpoints):
        raise ProbeError("ambiguous source endpoint")
    normalized_target = None
    if target_url is not None:
        try:
            normalized_target, _host = core._listing_url_parts(target_url)
        except ProbeError:
            raise ProbeError("source endpoint mismatch") from None
        _validate_listing_url(normalized_target)
    if source_name is not None:
        matches = [source for source in sources if source.name == source_name]
        if len(matches) != 1:
            raise ProbeError("source not found")
        source = matches[0]
    elif normalized_target is not None:
        matches = [
            source for source in sources
            if source.listing_url == normalized_target
            and (not require_enabled or source.enabled)
        ]
        if len(matches) != 1:
            raise ProbeError("source endpoint mismatch")
        source = matches[0]
    else:
        raise ProbeError("source not found")
    if normalized_target is not None and source.listing_url != normalized_target:
        raise ProbeError("source endpoint mismatch")
    if require_enabled and not source.enabled:
        raise ProbeError("source is not enabled")
    return source


def _new_batch_id(conn: sqlite3.Connection, source: str, links: tuple[str, ...]) -> str:
    base = hashlib.sha256(
        (source + "\n" + "\n".join(links)).encode("utf-8")
    ).hexdigest()[:16]
    candidate = f"{source}-{base}"
    suffix = 1
    while conn.execute(
        "SELECT 1 FROM batches WHERE batch_id=?", (candidate,)
    ).fetchone():
        suffix += 1
        candidate = f"{source}-{base}-{suffix}"
    return candidate


def _select_or_create_batch(conn: sqlite3.Connection, source: str, now_utc: datetime):
    open_rows = conn.execute(
        "SELECT batch_id, item_count FROM batches WHERE source=? AND status='open' "
        "ORDER BY created_at, batch_id",
        (source,),
    ).fetchall()
    if len(open_rows) > 1:
        raise ProbeError("state file invalid")
    if open_rows:
        batch_id, count = open_rows[0][0], open_rows[0][1]
        links = tuple(
            row[0] for row in conn.execute(
                "SELECT bi.link FROM batch_items bi JOIN items i "
                "ON i.source=bi.source AND i.link=bi.link "
                "WHERE bi.batch_id=? AND bi.source=? AND i.state='pending' "
                "ORDER BY bi.position",
                (batch_id, source),
            )
        )
        if len(links) != count:
            raise ProbeError("state file invalid")
        return batch_id, links
    rows = conn.execute(
        "SELECT link FROM items WHERE source=? AND state='pending' "
        "ORDER BY pending_order, link LIMIT ?",
        (source, core.MAX_ITEMS),
    ).fetchall()
    if not rows:
        return None, ()
    links = tuple(row[0] for row in rows)
    batch_id = _new_batch_id(conn, source, links)
    conn.execute(
        "INSERT INTO batches(batch_id, source, status, created_at, item_count) "
        "VALUES (?, ?, 'open', ?, ?)",
        (batch_id, source, now_utc.isoformat(), len(links)),
    )
    for position, link in enumerate(links, 1):
        conn.execute(
            "INSERT INTO batch_items(batch_id, source, link, position) "
            "VALUES (?, ?, ?, ?)",
            (batch_id, source, link, position),
        )
    return batch_id, links


def _insert_item(
    conn: sqlite3.Connection,
    source: str,
    item: ListingItem,
    *,
    state: str,
    held_reason: str,
    pending_order: int | None,
    now_utc: datetime,
) -> None:
    if state not in _ALLOWED_ITEM_STATES:
        raise ProbeError("state file invalid")
    published_at = (
        item.published.astimezone(timezone.utc).isoformat()
        if item.published is not None else None
    )
    source_date = item.source_date.isoformat() if item.source_date is not None else None
    try:
        conn.execute(
            "INSERT INTO items(source, link, title, source_date, date_status, "
            "first_seen_at, published_at, state, held_reason, pending_order) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                source, item.link, item.title, source_date, item.date_status,
                now_utc.isoformat(), published_at, state, held_reason,
                pending_order,
            ),
        )
    except sqlite3.IntegrityError:
        raise ProbeError("state file invalid") from None


def _classify_held(item: ListingItem, crawl_date) -> str:
    if item.date_status != "ok" or item.source_date is None:
        return "invalid_date" if item.date_status == "invalid" else "missing_date"
    if item.source_date > crawl_date:
        return "future_date"
    if item.source_date < crawl_date:
        return "historical"
    return ""


def _batch_items(conn: sqlite3.Connection, source: str, links: tuple[str, ...]):
    items = []
    for link in links:
        row = conn.execute(
            "SELECT title, published_at, state FROM items WHERE source=? AND link=?",
            (source, link),
        ).fetchone()
        if row is None or row[2] != "pending":
            raise ProbeError("state file invalid")
        published = _parse_state_dt(row[1])
        items.append(ListingItem(title=row[0], link=link, published=published))
    return tuple(items)


def _acknowledge_batch(
    store: StateStore, source: str, batch_id: str, links: tuple[str, ...],
    now_utc: datetime,
) -> None:
    with store.transaction() as conn:
        cursor = conn.execute(
            "UPDATE batches SET status='delivered', delivered_at=? "
            "WHERE batch_id=? AND source=? AND status='open'",
            (now_utc.isoformat(), batch_id, source),
        )
        if cursor.rowcount != 1:
            raise ProbeError("state file invalid")
        conn.execute(
            "UPDATE source_state SET last_success_at=? WHERE source=?",
            (now_utc.isoformat(), source),
        )
        for link in links:
            cursor = conn.execute(
                "UPDATE items SET state='delivered', pending_order=NULL "
                "WHERE source=? AND link=? AND state='pending'",
                (source, link),
            )
            if cursor.rowcount != 1:
                raise ProbeError("state file invalid")


def _finish_batch(
    source: SourceConfig,
    result: RoundResult,
    store: StateStore,
    batch_id: str,
    links: tuple[str, ...],
    *,
    now_utc: datetime,
    write_batch,
) -> RoundResult:
    if write_batch is None:
        raise ProbeError("write_batch is required")
    items = _batch_items(store._conn, source.name, links)
    missing_time = sum(1 for item in items if item.published is None)
    parse_result = ParseResult(
        matched=len(items),
        items=items,
        duplicate=0,
        unrecognized=0,
        over_limit=0,
        missing_time=missing_time,
    )
    rss = build_rss(source, parse_result)
    write_batch(batch_id, rss)
    _acknowledge_batch(store, source.name, batch_id, links, now_utc)
    pending = _read_pending_count(store.path, source.name)
    return RoundResult(
        source=source.name,
        status="delta",
        matched=result.matched,
        duplicate=result.duplicate,
        unrecognized=result.unrecognized,
        pending_after_ack=pending,
        held_historical=result.held_historical,
        batch_id=batch_id,
        rss=rss,
    )


def _process_source_round(
    source: SourceConfig,
    html: bytes | str,
    *,
    now_utc: datetime,
    state_path,
    write_batch,
) -> RoundResult:
    try:
        full = parse_listing_full(html, source)
    except ProbeError:
        pending = _read_pending_count(state_path, source.name)
        return RoundResult(source.name, "error", 0, 0, 0, pending, 0)
    if full.matched == 0 or not full.items:
        pending = _read_pending_count(state_path, source.name)
        return RoundResult(
            source.name, "error", full.matched, full.duplicate,
            full.unrecognized, pending, 0,
        )
    if full.unrecognized > 0:
        pending = _read_pending_count(state_path, source.name)
        return RoundResult(
            source.name, "partial", full.matched, full.duplicate,
            full.unrecognized, pending, 0,
        )
    crawl_date = now_utc.astimezone(source.tz).date()
    with _state_lock(state_path):
        store = StateStore(state_path)
        try:
            batch_id = None
            links: tuple[str, ...] = ()
            held_historical = 0
            with store.transaction() as conn:
                state = _source_state(
                    conn, source.name, create=True,
                    listing_url=source.listing_url,
                )
                assert state is not None
                if not state["baseline_established"]:
                    for item in full.items:
                        _insert_item(
                            conn, source.name, item, state="baseline",
                            held_reason="", pending_order=None, now_utc=now_utc,
                        )
                    conn.execute(
                        "UPDATE source_state SET baseline_established=1, "
                        "baseline_at=?, last_success_at=? WHERE source=?",
                        (now_utc.isoformat(), now_utc.isoformat(), source.name),
                    )
                    status = "baseline"
                else:
                    known = {
                        row[0] for row in conn.execute(
                            "SELECT link FROM items WHERE source=?",
                            (source.name,),
                        )
                    }
                    sequence = state["next_pending_seq"]
                    any_held = False
                    for item in full.items:
                        if item.link in known:
                            continue
                        known.add(item.link)
                        reason = _classify_held(item, crawl_date)
                        if reason:
                            if reason == "historical":
                                held_historical += 1
                            any_held = True
                            _insert_item(
                                conn, source.name, item, state="held",
                                held_reason=reason, pending_order=None,
                                now_utc=now_utc,
                            )
                            continue
                        sequence += 1
                        _insert_item(
                            conn, source.name, item, state="pending",
                            held_reason="", pending_order=sequence,
                            now_utc=now_utc,
                        )
                    conn.execute(
                        "UPDATE source_state SET next_pending_seq=? WHERE source=?",
                        (sequence, source.name),
                    )
                    batch_id, links = _select_or_create_batch(
                        conn, source.name, now_utc
                    )
                    if batch_id is None:
                        conn.execute(
                            "UPDATE source_state SET last_success_at=? WHERE source=?",
                            (now_utc.isoformat(), source.name),
                        )
                        status = "held" if any_held else "unchanged"
                    else:
                        status = "delta"
            if batch_id is None:
                pending = _read_pending_count(store.path, source.name)
                return RoundResult(
                    source.name, status, full.matched, full.duplicate,
                    full.unrecognized, pending, held_historical,
                )
            preliminary = RoundResult(
                source.name, status, full.matched, full.duplicate,
                full.unrecognized, 0, held_historical,
            )
            return _finish_batch(
                source, preliminary, store, batch_id, links,
                now_utc=now_utc, write_batch=write_batch,
            )
        finally:
            store.close()


def process_round(
    config_path,
    source_name: str,
    html: bytes | str,
    *,
    now: datetime,
    state_path,
    write_batch=None,
) -> RoundResult:
    """Process one complete/partial/empty page for one explicitly enabled source."""
    source = resolve_source(config_path, source_name, require_enabled=True)
    now_utc = _require_now(now)
    _verify_existing_endpoint(state_path, source)
    return _process_source_round(
        source, html, now_utc=now_utc, state_path=state_path,
        write_batch=write_batch,
    )


def _random_unit(random_source) -> float:
    value = random.random() if random_source is None else random_source()
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ProbeError("random source invalid") from None
    return min(max(number, 0.0), 1.0)


def _classify_fetch_error(exc: BaseException, trace) -> str:
    from urllib.error import HTTPError, URLError

    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, HTTPError):
        code = exc.code if type(exc.code) is int else 0
        if code in (403, 429):
            return f"http_{code}"
        return "http_error"
    if isinstance(exc, PermissionError):
        status = getattr(trace, "http_status", None)
        if type(status) is int and 300 <= status < 400:
            return "redirect_rejected"
        if getattr(trace, "phase", None) == "dns":
            return "dns_rejected"
        return "policy_rejected"
    if isinstance(exc, ValueError):
        if "exceeds" in str(exc):
            return "size_limit"
        return "invalid_response"
    if isinstance(exc, TypeError):
        return "invalid_response"
    if isinstance(exc, URLError):
        return "network_error"
    if isinstance(exc, OSError):
        return "network_error"
    return "fetch_error"


def _record_failure(
    conn: sqlite3.Connection,
    source: SourceConfig,
    now_utc: datetime,
    policy: RateLimitPolicy,
    random_source,
    *,
    touch_attempt: bool,
) -> int:
    state = _source_state(
        conn, source.name, create=True, listing_url=source.listing_url
    )
    assert state is not None
    failures = state["consecutive_failures"] + 1
    if failures >= policy.failure_threshold:
        paused_until = now_utc + timedelta(seconds=policy.pause_seconds)
        next_allowed_at = paused_until
    else:
        paused_until = None
        jitter = _random_unit(random_source) * policy.jitter_seconds
        next_allowed_at = now_utc + timedelta(
            seconds=policy.min_interval_seconds + jitter
        )
    if touch_attempt:
        conn.execute(
            "UPDATE source_state SET last_attempt_at=?, consecutive_failures=?, "
            "next_allowed_at=?, paused_until=? WHERE source=?",
            (
                now_utc.isoformat(), failures, next_allowed_at.isoformat(),
                paused_until.isoformat() if paused_until else None, source.name,
            ),
        )
    else:
        conn.execute(
            "UPDATE source_state SET consecutive_failures=?, "
            "next_allowed_at=?, paused_until=? WHERE source=?",
            (
                failures, next_allowed_at.isoformat(),
                paused_until.isoformat() if paused_until else None, source.name,
            ),
        )
    return failures


def _attempt_live_source(
    source: SourceConfig,
    *,
    state_path,
    now: datetime,
    random_source,
    policy: RateLimitPolicy,
    fetch_func,
) -> FetchAttempt:
    now_utc = _require_now(now)
    with _state_lock(state_path):
        store = StateStore(state_path)
        try:
            with store.transaction() as conn:
                state = _source_state(
                    conn, source.name, create=True,
                    listing_url=source.listing_url,
                )
                assert state is not None
            paused = state["paused_until"]
            next_allowed = state["next_allowed_at"]
            if (paused is not None and now_utc < paused) or (
                next_allowed is not None and now_utc < next_allowed
            ):
                return FetchAttempt(source.name, "skipped", False, "rate_limited")
            trace = None
            try:
                with capture_feed_fetch_trace() as trace:
                    payload = core.fetch_listing_raw(source.listing_url, fetch_func)
            except Exception as exc:
                category = _classify_fetch_error(exc, trace)
                with store.transaction() as conn:
                    _record_failure(
                        conn, source, now_utc, policy, random_source,
                        touch_attempt=True,
                    )
                return FetchAttempt(source.name, "error", True, category)
            jitter = _random_unit(random_source) * policy.jitter_seconds
            next_allowed_at = now_utc + timedelta(
                seconds=policy.min_interval_seconds + jitter
            )
            with store.transaction() as conn:
                conn.execute(
                    "UPDATE source_state SET last_attempt_at=?, "
                    "next_allowed_at=?, paused_until=NULL WHERE source=?",
                    (
                        now_utc.isoformat(), next_allowed_at.isoformat(),
                        source.name,
                    ),
                )
            return FetchAttempt(source.name, "success", True, payload=payload)
        finally:
            store.close()


def _record_round_outcome(
    source: SourceConfig,
    status: str,
    *,
    state_path,
    now_utc: datetime,
    random_source,
    policy: RateLimitPolicy,
) -> None:
    with _state_lock(state_path):
        store = StateStore(state_path)
        try:
            with store.transaction() as conn:
                if status in {"baseline", "delta", "held", "unchanged"}:
                    conn.execute(
                        "UPDATE source_state SET consecutive_failures=0, "
                        "paused_until=NULL, last_success_at=? WHERE source=?",
                        (now_utc.isoformat(), source.name),
                    )
                else:
                    _record_failure(
                        conn, source, now_utc, policy, random_source,
                        touch_attempt=False,
                    )
        finally:
            store.close()


def attempt_live_fetch(
    config_path,
    source_name: str | None = None,
    *,
    target_url: str | None = None,
    state_path,
    now: datetime,
    random_source=None,
    policy: RateLimitPolicy | None = None,
    fetch_fn=None,
) -> FetchAttempt:
    """Make at most one fetch attempt for one uniquely enabled source.

    A successful download only reserves the request interval; the round result
    decides whether consecutive failures reset.
    """
    policy = DEFAULT_RATE_LIMIT_POLICY if policy is None else policy
    source = resolve_source(
        config_path, source_name, target_url=target_url, require_enabled=True
    )
    fetch_func = fetch_feed if fetch_fn is None else fetch_fn
    return _attempt_live_source(
        source, state_path=state_path, now=now, random_source=random_source,
        policy=policy, fetch_func=fetch_func,
    )


def run_live_round(
    config_path,
    source_name: str | None = None,
    *,
    target_url: str | None = None,
    state_path,
    now: datetime,
    random_source=None,
    policy: RateLimitPolicy | None = None,
    fetch_fn=None,
    write_batch=None,
) -> RoundResult:
    """One rate-limited fetch attempt followed by the normal incremental round."""
    policy = DEFAULT_RATE_LIMIT_POLICY if policy is None else policy
    source = resolve_source(
        config_path, source_name, target_url=target_url, require_enabled=True
    )
    now_utc = _require_now(now)
    fetch_func = fetch_feed if fetch_fn is None else fetch_fn
    attempt = _attempt_live_source(
        source, state_path=state_path, now=now, random_source=random_source,
        policy=policy, fetch_func=fetch_func,
    )
    if attempt.status == "skipped":
        pending = _read_pending_count(state_path, source.name)
        return RoundResult(source.name, "skipped", 0, 0, 0, pending, 0)
    if attempt.status == "error":
        pending = _read_pending_count(state_path, source.name)
        return RoundResult(
            source.name, "error", 0, 0, 0, pending, 0,
            error_category=attempt.error_category,
        )
    assert attempt.payload is not None
    result = _process_source_round(
        source, attempt.payload, now_utc=now_utc, state_path=state_path,
        write_batch=write_batch,
    )
    _record_round_outcome(
        source, result.status, state_path=state_path, now_utc=now_utc,
        random_source=random_source, policy=policy,
    )
    return result


def state_snapshot(state_path, source: str) -> dict[str, object]:
    """Read-only state summary for tests and isolated evidence files."""
    path = Path(state_path)
    if not path.exists():
        return {
            "exists": False,
            "source": source,
            "baseline_established": False,
            "counts": {"baseline": 0, "pending": 0, "delivered": 0, "held": 0},
            "held_reasons": {},
            "open_batch_id": None,
            "consecutive_failures": 0,
            "last_attempt_at": None,
            "last_success_at": None,
            "next_allowed_at": None,
            "paused_until": None,
        }
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error:
        raise ProbeError("state file invalid") from None
    try:
        _validate_connection(conn)
        state = _source_state(conn, source, create=False)
        if state is None:
            state = {
                "baseline_established": False,
                "last_attempt_at": None,
                "last_success_at": None,
                "consecutive_failures": 0,
                "next_allowed_at": None,
                "paused_until": None,
            }
        counts = {name: 0 for name in ("baseline", "pending", "delivered", "held")}
        for state_name, count in conn.execute(
            "SELECT state, COUNT(*) FROM items WHERE source=? GROUP BY state",
            (source,),
        ):
            if state_name not in counts:
                raise ProbeError("state file invalid")
            counts[state_name] = int(count)
        reasons = {
            row[0]: int(row[1]) for row in conn.execute(
                "SELECT held_reason, COUNT(*) FROM items "
                "WHERE source=? AND state='held' GROUP BY held_reason",
                (source,),
            )
        }
        open_row = conn.execute(
            "SELECT batch_id FROM batches WHERE source=? AND status='open'",
            (source,),
        ).fetchone()
        return {
            "exists": True,
            "source": source,
            "listing_url": state.get("listing_url"),
            "baseline_established": state["baseline_established"],
            "counts": counts,
            "held_reasons": reasons,
            "open_batch_id": open_row[0] if open_row else None,
            "consecutive_failures": state["consecutive_failures"],
            "last_attempt_at": (
                state["last_attempt_at"].isoformat()
                if state["last_attempt_at"] else None
            ),
            "last_success_at": (
                state["last_success_at"].isoformat()
                if state["last_success_at"] else None
            ),
            "next_allowed_at": (
                state["next_allowed_at"].isoformat()
                if state["next_allowed_at"] else None
            ),
            "paused_until": (
                state["paused_until"].isoformat()
                if state["paused_until"] else None
            ),
        }
    except sqlite3.Error:
        raise ProbeError("state file invalid") from None
    finally:
        conn.close()
