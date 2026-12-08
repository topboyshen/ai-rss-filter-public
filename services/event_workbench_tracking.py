"""Browser-scoped follows and read-only views of their current event identities."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime
import sqlite3
import time
from zoneinfo import ZoneInfo

from redis.exceptions import RedisError, WatchError

from db.database import get_read_only_connection
from db.event_core import EventCoreConflictError, canonical_event_id
from services.event_daily_report import (
    _AssociationTexts,
    _COMPANY_RELATIONS,
    _compact,
    _is_named,
    _load_security_names,
)
from services.event_radar_query import (
    _event_group_cte,
    _event_group_has_public_evidence,
    _parse_uuid,
    _PUBLIC_SCORE_PATH_VALUES,
    _public_cache_evidence_predicate,
    _RELATION_SQL_VALUES,
    _safe_external_url,
    EventRadarNotFoundError,
    EventRadarQueryError,
)
from services.shared_cache import redis_client
from utils.helpers import plain_text_from_markup


MAX_FOLLOWS = 50
RETENTION_SECONDS = 365 * 86400
MAX_RECENT_EVIDENCE = 100
MARKET_TZ = ZoneInfo("Asia/Shanghai")

MAX_UPDATE_ATTEMPTS = 4


class TrackingUnavailableError(RuntimeError):
    """The browser's follows or event data could not be read safely."""


class TrackingLimitError(ValueError):
    """No further independent event can be followed in this browser."""


def read_follows(key: str) -> list[str]:
    try:
        with closing(_tracking_store()) as client:
            return [
                _parse_uuid(value) for value in client.zrevrange(key, 0, MAX_FOLLOWS - 1)
            ]
    except (RedisError, OSError, EventRadarQueryError) as exc:
        raise TrackingUnavailableError("tracking store read failed") from exc


def _tracking_store():
    client = redis_client()
    if client is None:
        raise TrackingUnavailableError("tracking store unavailable")
    return client


def _available_events(conn: sqlite3.Connection, event_ids: list[str], read_at: int) -> dict:
    if not event_ids:
        return {}
    placeholders = ",".join("?" for _ in event_ids)
    return {
        str(row["event_id"]): row
        for row in conn.execute(
            "SELECT event_id, title, available_at FROM events "
            f"WHERE event_id IN ({placeholders}) AND available_at <= ?",
            (*event_ids, read_at),
        )
    }


def _canonical_entries(
    conn: sqlite3.Connection, event_ids: list[str], read_at: int,
) -> dict[str, str]:
    requested = _available_events(conn, event_ids, read_at)
    roots = {event_id: canonical_event_id(conn, event_id) for event_id in requested}
    available = _available_events(conn, list(dict.fromkeys(roots.values())), read_at)
    visible = {
        root for root in available if _event_group_has_public_evidence(conn, root, read_at)
    }
    return {event_id: root for event_id, root in roots.items() if root in visible}


def followed_event(key: str, event_id: str) -> bool:
    follows = read_follows(key)
    if event_id in follows:
        return True
    if not follows:
        return False
    try:
        with get_read_only_connection() as conn:
            conn.execute("BEGIN")
            return event_id in _canonical_entries(conn, follows, int(time.time())).values()
    except (sqlite3.Error, ValueError, KeyError, EventCoreConflictError) as exc:
        raise TrackingUnavailableError("tracking identity read failed") from exc


def _write_follow(key: str, root: str, roots: dict[str, str], action: str) -> None:
    """Update one browser's set atomically, including capacity and alias removal."""
    try:
        with closing(_tracking_store()) as client:
            for _ in range(MAX_UPDATE_ATTEMPTS):
                try:
                    with client.pipeline() as transaction:
                        transaction.watch(key)
                        members = transaction.zrevrange(key, 0, MAX_FOLLOWS - 1, withscores=True)
                        canonical = {}
                        for member, score in members:
                            identity = roots.get(member, member)
                            canonical[identity] = max(score, canonical.get(identity, score))
                        if action == "follow":
                            if root not in canonical and len(canonical) >= MAX_FOLLOWS:
                                raise TrackingLimitError(f"每个浏览器最多关注 {MAX_FOLLOWS} 件事件")
                            canonical.setdefault(root, time.time())
                        else:
                            canonical.pop(root, None)
                        transaction.multi()
                        if members:
                            transaction.zrem(key, *(member for member, _ in members))
                        if canonical:
                            transaction.zadd(key, canonical)
                        transaction.expire(key, RETENTION_SECONDS)
                        transaction.execute()
                    return
                except WatchError:
                    continue
    except (RedisError, OSError) as exc:
        raise TrackingUnavailableError("tracking store write failed") from exc
    raise TrackingUnavailableError("tracking store update was contended")


def update_follow(key: str, event_id: str, *, action: str) -> str:
    follows = read_follows(key)
    try:
        with get_read_only_connection() as conn:
            conn.execute("BEGIN")
            ids = list(dict.fromkeys([event_id, *follows]))
            roots = _canonical_entries(conn, ids, int(time.time()))
    except (sqlite3.Error, ValueError, KeyError, EventCoreConflictError) as exc:
        raise TrackingUnavailableError("tracking identity read failed") from exc
    if action == "follow" and event_id not in roots:
        raise EventRadarNotFoundError("event was not found")
    root = roots.get(event_id, event_id)
    _write_follow(key, root, roots, action)
    return root


def _recent_evidence(conn: sqlite3.Connection, root: str, read_at: int) -> list:
    return conn.execute(
        _event_group_cte()
        + "SELECT evidence.claim_text, evidence.source_name, evidence.source_uri, "
        "evidence.observed_at, evidence.announcement_at, evidence.stance "
        "FROM event_group CROSS JOIN event_evidence AS evidence "
        "INDEXED BY idx_event_evidence_event_time ON evidence.event_id = event_group.event_id "
        "JOIN events AS member ON member.event_id = event_group.event_id "
        "WHERE evidence.mapping_id IS NULL AND member.available_at <= ? "
        "AND evidence.observed_at <= ? AND " + _public_cache_evidence_predicate("evidence")
        + " ORDER BY evidence.observed_at DESC, evidence.evidence_id DESC LIMIT ?",
        (root, read_at, read_at, *_PUBLIC_SCORE_PATH_VALUES, MAX_RECENT_EVIDENCE + 1),
    ).fetchall()


def _company_links(
    conn: sqlite3.Connection, root: str, read_at: int, claims: list[str],
    known_names: frozenset[str],
) -> tuple[list[dict], int]:
    placeholders = ",".join("?" for _ in _RELATION_SQL_VALUES)
    rows = conn.execute(
        _event_group_cte() + "SELECT security.security_id, security.name, "
        "security.ticker, security.industry, lower(mapping.relation_type) AS relation "
        "FROM event_group CROSS JOIN event_securities AS mapping "
        "INDEXED BY uq_event_securities_current ON mapping.event_id = event_group.event_id "
        "JOIN events AS member ON member.event_id = event_group.event_id "
        "JOIN securities AS security ON security.security_id = mapping.security_id "
        "WHERE mapping.is_current = 1 AND security.is_active = 1 "
        "AND lower(security.asset_type) = 'equity' AND mapping.created_at <= ? "
        "AND member.available_at <= ? AND security.created_at <= ? "
        f"AND lower(mapping.relation_type) IN ({placeholders}) "
        "ORDER BY security.name, security.security_id",
        (root, read_at, read_at, read_at, *_RELATION_SQL_VALUES),
    ).fetchall()
    targets = {
        str(row["name"]): _compact(str(row["name"]))
        for row in rows if row["relation"] in _COMPANY_RELATIONS and row["name"]
    }
    evidence = _AssociationTexts(claims, known_names, targets=targets)
    named = {name for name in targets if _is_named(name, evidence, known_names)}
    companies = {}
    mapped_ids = {str(row["security_id"]) for row in rows}
    for row in rows:
        if row["relation"] in _COMPANY_RELATIONS and row["name"] in named:
            security_id = str(row["security_id"])
            companies[security_id] = {
                "id": security_id, "name": str(row["name"]),
                "ticker": str(row["ticker"]), "industry": str(row["industry"] or "").strip(),
            }
    return list(companies.values()), len(mapped_ids - companies.keys())


def _time_label(timestamp: int | None) -> str:
    if timestamp is None:
        return ""
    try:
        return datetime.fromtimestamp(timestamp, MARKET_TZ).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


def _tracking_card(
    conn: sqlite3.Connection, root: str, row, read_at: int, known_names: frozenset[str],
) -> dict:
    evidence = _recent_evidence(conn, root, read_at)
    claims = [plain_text_from_markup(item["claim_text"]) for item in evidence[:MAX_RECENT_EVIDENCE]]
    companies, rule_count = _company_links(conn, root, read_at, claims, known_names)
    latest = None
    if evidence:
        source = evidence[0]
        latest = {
            "claim": claims[0], "source_name": source["source_name"],
            "url": _safe_external_url(source["source_uri"]),
            "published": _time_label(source["announcement_at"]),
            "observed": _time_label(source["observed_at"]),
            "stance": source["stance"],
        }
    return {
        "event_id": root, "title": plain_text_from_markup(row["title"]),
        "latest": latest, "companies": companies, "rule_count": rule_count,
        "industries": sorted({company["industry"] for company in companies if company["industry"]}),
        "industry_unknown": not companies or any(not company["industry"] for company in companies),
        "evidence_truncated": len(evidence) > MAX_RECENT_EVIDENCE,
    }


def load_tracked_events(key: str) -> list[dict]:
    follows = read_follows(key)
    if not follows:
        return []
    try:
        with get_read_only_connection() as conn:
            conn.execute("BEGIN")
            read_at = int(time.time())
            roots = _canonical_entries(conn, follows, read_at)
            canonical_ids = list(dict.fromkeys(roots.get(item, item) for item in follows))
            rows = _available_events(conn, list(dict.fromkeys(roots.values())), read_at)
            known_names = _load_security_names(conn) if rows else frozenset()
            return [
                _tracking_card(conn, root, rows[root], read_at, known_names)
                if root in rows else {"event_id": root, "unavailable": True}
                for root in canonical_ids
            ]
    except (sqlite3.Error, ValueError, KeyError, EventCoreConflictError) as exc:
        raise TrackingUnavailableError("tracked event read failed") from exc
