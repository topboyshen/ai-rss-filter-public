"""Read price snapshots and frozen signal revisions without reapplying current policy."""

import re
import sqlite3
import time
from contextlib import ExitStack, contextmanager
from typing import Any, Dict, List, Optional, Tuple

from db.event_core import (
    EventCoreConflictError, canonical_event_group, canonical_event_id, normalize_evidence_text,
)
from db.query_support import database_file_missing, locked_read_connection
from db.score_explanation import EXPLANATION_COLUMNS
from scoring_provenance import (
    NON_SUBSTANTIVE_SCORE_PATHS, RECOGNIZED_SCORE_PATHS, normalize_score_path,
    scoring_contract_bucket,
)


def get_future_price(symbol: str, trade_date: str) -> Optional[Dict[str, Any]]:
    """Return the exact date-keyed close snapshot, if present."""
    with locked_read_connection() as conn:
        row = conn.execute(
            "SELECT * FROM future_prices WHERE symbol = ? AND trade_date = ? LIMIT 1",
            (symbol, trade_date),
        ).fetchone()
        return dict(row) if row else None


def get_latest_market_price(symbol: str) -> Optional[Dict[str, Any]]:
    with locked_read_connection() as conn:
        row = conn.execute(
            "SELECT * FROM market_prices WHERE symbol = ? ORDER BY ts DESC LIMIT 1",
            (symbol,),
        ).fetchone()
        return dict(row) if row else None


def get_event_quote_universe(
    *,
    since: Optional[int] = None,
    limit: int = 500,
) -> List[Dict[str, str]]:
    """Return the bounded real-equity universe referenced by recent events."""
    cutoff = int(since or (time.time() - 120 * 86400))
    bounded_limit = max(1, min(5_000, int(limit)))
    with locked_read_connection() as conn:
        try:
            rows = conn.execute(
                "SELECT security.security_id, security.exchange, security.ticker, "
                "security.name, security.asset_type, MAX(mapping.relevance) relevance, "
                "MAX(mapping.created_at) mapped_at, "
                "MAX(event.available_at) latest_event_available_at "
                "FROM event_securities AS mapping "
                "JOIN securities AS security ON security.security_id = mapping.security_id "
                "JOIN events AS event ON event.event_id = mapping.event_id "
                "WHERE mapping.is_current = 1 AND event.available_at >= ? "
                "AND lower(mapping.relation_type) <> 'benchmark_proxy' "
                "AND security.is_active = 1 AND lower(security.asset_type) = 'equity' "
                "GROUP BY security.security_id, security.exchange, security.ticker, "
                "security.name, security.asset_type "
                "ORDER BY latest_event_available_at DESC, relevance DESC, mapped_at DESC, "
                "security.security_id LIMIT ?",
                (cutoff, bounded_limit),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            # Standalone collector/unit-test databases can predate the
            # stable event core.  The four mandatory indices remain a
            # complete fallback universe in that case.
            if "no such table" not in str(exc).casefold():
                raise
            rows = []
    prefixes = {"SSE": "sh", "SZSE": "sz", "BSE": "bj"}
    result = []
    for row in rows:
        prefix = prefixes.get(str(row["exchange"]).upper())
        ticker = str(row["ticker"] or "")
        if prefix and re.fullmatch(r"[0-9]{6}", ticker):
            result.append(
                {
                    "security_id": str(row["security_id"]),
                    "symbol": prefix + ticker,
                    "ticker": ticker,
                    "exchange": str(row["exchange"]),
                    "name": str(row["name"]),
                    "asset_type": str(row["asset_type"]),
                }
            )
    return result


@contextmanager
def _optional_ledger_connection():
    """A missing ledger means no history, just like a pre-ledger database."""
    with ExitStack() as stack:
        try:
            conn = stack.enter_context(locked_read_connection())
        except sqlite3.OperationalError as exc:
            if not database_file_missing(exc):
                raise
            conn = None
        yield conn


def _strategy_scope_clause(
    strategy_version: Optional[str],
    strategy_contract: Optional[str],
) -> tuple[str, List[Any]]:
    """Exact identity by default; an explicit contract bucket for posteriors."""
    if strategy_contract is not None:
        bucket = scoring_contract_bucket(strategy_contract)
        if bucket:
            return (
                "(strategy_version = ? OR strategy_version LIKE ?)",
                [bucket, f"{bucket}:%"],
            )
        return "strategy_version = ?", [""]
    if strategy_version is not None:
        return "strategy_version = ?", [str(strategy_version)]
    return "", []


def get_backtest_signals(
    *,
    cutoff: int,
    strategy_version: Optional[str] = None,
    strategy_contract: Optional[str] = None,
    mapping_version: Optional[str] = None,
    min_score: Optional[float] = None,
    selected_only: bool = True,
    include_similarity: bool = False,
) -> List[Dict[str, Any]]:
    """Return the final immutable revision without applying current feed policy."""
    where = ["available_at >= ?"]
    params: List[Any] = [int(cutoff)]
    strategy_clause, strategy_params = _strategy_scope_clause(
        strategy_version, strategy_contract
    )
    if strategy_clause:
        where.append(strategy_clause)
        params.extend(strategy_params)
    if mapping_version is not None:
        where.append("mapping_version = ?")
        params.append(str(mapping_version))
    with _optional_ledger_connection() as conn:
        if conn is None:
            return []
        try:
            rows = conn.execute(
                "SELECT * FROM backtest_signals WHERE "
                + " AND ".join(where)
                + " ORDER BY available_at ASC, id ASC",
                tuple(params),
            ).fetchall()
            rows = _canonicalize_backtest_rows(conn, rows)
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return []
            raise
    # Multiple immutable rows can describe one signal as post-score production
    # stages (currently Radar) revise it.  Resolve the latest effective revision
    # before applying selection; filtering first could incorrectly resurrect an
    # older selected revision after a later policy decision.
    latest: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for row in rows:
        latest[(str(row.get("link") or ""), str(row.get("strategy_version") or ""))] = row
    effective = list(latest.values())
    if not include_similarity:
        # Independence is revision state.  A later Radar decision may mark a
        # previously independent base row as a non-canonical cluster member, so
        # filtering before resolving the latest revision would resurrect it.
        effective = [row for row in effective if not bool(row.get("is_similarity_copy"))]
    if min_score is not None:
        threshold = float(min_score)
        effective = [row for row in effective if float(row.get("score") or 0) >= threshold]
    elif selected_only:
        # The selection bit and threshold were captured when the final revision
        # became available; never reinterpret it using today's feed policy.
        effective = [row for row in effective if bool(row.get("selected"))]
    return sorted(
        effective,
        key=lambda row: (int(row.get("available_at") or 0), int(row.get("id") or 0)),
    )


def _event_roots_with_versions(
    conn: sqlite3.Connection, stored_ids: set[str],
) -> dict[str, tuple[str, int]]:
    """Read only referenced events and their parents, including each root's current version."""
    if not stored_ids:
        return {}
    # Leave malformed IDs and broken chains to canonical_event_id for its
    # exact validation and diagnostics. Its 64-node bound includes the source.
    current = {}
    for stored in stored_ids:
        key = normalize_evidence_text(stored)
        if 0 < len(key) <= 36 and "\x00" not in key:
            current[stored] = key
    chunk_size = max(1, min(800, conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)))
    nodes, roots = {}, {}
    for _ in range(64):
        # Cache nodes, not resolved paths. Sharing a parent cannot shorten
        # another source's chain and accidentally bypass the depth bound.
        needed = list({key for key in current.values() if key not in nodes})
        for offset in range(0, len(needed), chunk_size):
            chunk = needed[offset:offset + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                "SELECT event_id, merge_state, merged_into, version "
                "FROM events WHERE event_id IN (" + placeholders + ")",
                chunk,
            )
            for key, state, target, version in rows:
                nodes[key] = (state, target, version)
        parents = {}
        for stored, key in current.items():
            if key not in nodes:
                continue
            state, target, version = nodes[key]
            if state == "active" and target is None:
                roots[stored] = (key, int(version))
            elif state == "merged" and target:
                parents[stored] = str(target)
        if not parents:
            break
        current = parents
    return roots


def _canonicalize_backtest_rows(
    conn: sqlite3.Connection,
    rows: List[Any],
) -> List[Dict[str, Any]]:
    """Resolve stored event UUIDs through audited merges for consumers.

    The immutable ledger keeps the point-in-time source UUID.  Read models use
    the current canonical root so Briefing/Radar/backtest cannot each invent a
    separate post-merge cluster.  The original UUID remains available as
    ``recorded_event_id`` in the returned in-memory row.
    """
    resolved = [dict(raw) for raw in rows]
    stored_ids = {str(row.get("event_id") or "").strip() for row in resolved}
    canonical_cache = _event_roots_with_versions(conn, stored_ids - {""})
    for row in resolved:
        stored = str(row.get("event_id") or "").strip()
        if not stored:
            continue
        if stored not in canonical_cache:
            # Reuse the scalar checks for missing, invalid, cyclic or too-deep chains.
            root = canonical_event_id(conn, stored)
            version_row = conn.execute(
                "SELECT version FROM events WHERE event_id = ?", (root,)
            ).fetchone()
            if version_row is None:
                raise RuntimeError("backtest signal references a missing canonical event")
            canonical_cache[stored] = (root, int(version_row[0]))
        root, version = canonical_cache[stored]
        row["recorded_event_id"] = stored
        row["recorded_event_version"] = int(row.get("event_version") or 0)
        row["event_id"] = root
        row["event_version"] = version
        row["independence_key"] = root
    return resolved


def _signal_history_rows(where: str, params: tuple) -> tuple[list[sqlite3.Row], sqlite3.Row | None]:
    with _optional_ledger_connection() as conn:
        if conn is None:
            return [], None
        try:
            rows = conn.execute(
                "SELECT link, strategy_version, available_at, id, "
                "is_similarity_copy, score_path FROM backtest_signals" + where
                + " ORDER BY available_at ASC, id ASC",
                params,
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                rows = []
            else:
                raise
        try:
            started_row = conn.execute(
                "SELECT v FROM app_meta WHERE k = 'backtest_signals_started_at'"
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                started_row = None
            else:
                raise
    return rows, started_row


def get_backtest_signal_stats(
    strategy_version: Optional[str] = None,
    mapping_version: Optional[str] = None,
    strategy_contract: Optional[str] = None,
) -> Dict[str, Any]:
    """Return independently scored ledger coverage and collection start.

    Similarity copies are retained for auditability but are not new model
    observations, so neither the history switch nor the displayed scored-sample
    count may treat them as independent signals.
    """
    clauses: List[str] = []
    params_list: List[Any] = []
    strategy_clause, strategy_params = _strategy_scope_clause(
        strategy_version, strategy_contract
    )
    if strategy_clause:
        clauses.append(strategy_clause)
        params_list.extend(strategy_params)
    if mapping_version is not None:
        clauses.append("mapping_version = ?")
        params_list.append(str(mapping_version))
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    params = tuple(params_list)
    rows, started_row = _signal_history_rows(where, params)
    substantive_rows = [
        dict(raw_row)
        for raw_row in rows
        if (
            normalize_score_path(raw_row["score_path"])
            in RECOGNIZED_SCORE_PATHS
            and normalize_score_path(raw_row["score_path"])
            not in NON_SUBSTANTIVE_SCORE_PATHS
        )
    ]
    latest: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for raw_row in rows:
        signal_row = dict(raw_row)
        latest[(str(signal_row.get("link") or ""), str(signal_row.get("strategy_version") or ""))] = signal_row
    independent = [
        signal_row
        for signal_row in latest.values()
        if (
            not bool(signal_row.get("is_similarity_copy"))
            and normalize_score_path(signal_row.get("score_path"))
            in RECOGNIZED_SCORE_PATHS
            and normalize_score_path(signal_row.get("score_path"))
            not in NON_SUBSTANTIVE_SCORE_PATHS
        )
    ]
    return {
        "count": len(independent),
        "revision_count": len(substantive_rows),
        "first_available_at": min(
            (int(signal_row.get("available_at") or 0) for signal_row in independent),
            default=0,
        ),
        "last_available_at": max(
            (int(signal_row.get("available_at") or 0) for signal_row in independent),
            default=0,
        ),
        "collection_started_at": int(started_row[0] or 0) if started_row else 0,
    }


def get_backtest_base_scores(
    links: List[str],
    strategy_version: str,
) -> Dict[str, float]:
    """Return frozen pre-revision scores for Radar without per-link queries."""
    unique_links = [str(item).strip() for item in dict.fromkeys(links) if str(item).strip()]
    if not unique_links:
        return {}
    # Stay below SQLite's common 999-variable limit.  Refresh already caps feed
    # output, but chunking keeps this helper safe for future callers.
    result: Dict[str, float] = {}
    with _optional_ledger_connection() as conn:
        if conn is None:
            return {}
        for offset in range(0, len(unique_links), 800):
            chunk = unique_links[offset:offset + 800]
            placeholders = ",".join("?" for _ in chunk)
            try:
                rows = conn.execute(
                    "SELECT link, score FROM backtest_signals "
                    "WHERE strategy_version = ? AND revision_key = 'base' "
                    "AND is_similarity_copy = 0 AND link IN (" + placeholders + ")",
                    (str(strategy_version), *chunk),
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return {}
                raise
            for row in rows:
                result[str(row["link"])] = float(row["score"])
    return result


def _merge_signal_states(
    states: Dict[str, Dict[str, Dict[str, Any]]], rows: List[Dict[str, Any]],
) -> None:
    """Rows are canonicalized and ordered by availability, oldest first."""
    for row in rows:
        state = states.setdefault(str(row.get("link") or ""), {})
        if str(row.get("revision_key") or "base") == "base":
            state.setdefault("base", row)
        state["latest"] = row


def get_backtest_signal_states(
    links: List[str],
    strategy_version: str,
) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """Return frozen base and latest revisions for each requested link."""
    unique_links = [str(item).strip() for item in dict.fromkeys(links) if str(item).strip()]
    if not unique_links:
        return {}
    result: Dict[str, Dict[str, Dict[str, Any]]] = {}
    with _optional_ledger_connection() as conn:
        if conn is None:
            return {}
        for offset in range(0, len(unique_links), 800):
            chunk = unique_links[offset:offset + 800]
            placeholders = ",".join("?" for _ in chunk)
            try:
                rows = conn.execute(
                    "SELECT * FROM backtest_signals "
                    "WHERE strategy_version = ? AND link IN (" + placeholders + ") "
                    "ORDER BY available_at ASC, id ASC",
                    (str(strategy_version), *chunk),
                ).fetchall()
                rows = _canonicalize_backtest_rows(conn, rows)
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return {}
                raise
            _merge_signal_states(result, rows)
    return result


def get_backtest_cluster_signal_states(
    independence_keys: List[str],
    strategy_version: str,
) -> Dict[str, Dict[str, Dict[str, Dict[str, Any]]]]:
    """Return effective member states for durable Radar cluster identities.

    Current refresh entries are not the complete cluster population: an older
    canonical may already have fallen out of every source feed while a retained
    copy is still present.  Resolve every link that has used one of the requested
    identities, then keep only links whose *latest* revision still belongs to
    that identity.
    """
    keys = [str(item).strip() for item in dict.fromkeys(independence_keys) if str(item).strip()]
    if not keys:
        return {}
    states_by_link: Dict[str, Dict[str, Dict[str, Any]]] = {}
    with _optional_ledger_connection() as conn:
        if conn is None:
            return {}
        expanded_keys: List[str] = []
        for key in keys:
            try:
                expanded_keys.extend(canonical_event_group(conn, key))
            except (KeyError, EventCoreConflictError, ValueError):
                # A broken persisted reference is not a title-clustering
                # fallback.  Leave it absent so Radar fails closed.
                continue
        expanded_keys = list(dict.fromkeys(expanded_keys))
        for offset in range(0, len(expanded_keys), 700):
            chunk = expanded_keys[offset:offset + 700]
            placeholders = ",".join("?" for _ in chunk)
            try:
                rows = conn.execute(
                    "SELECT * FROM backtest_signals "
                    "WHERE strategy_version = ? AND link IN ("
                    "SELECT DISTINCT link FROM backtest_signals "
                    "WHERE strategy_version = ? AND independence_key IN ("
                    + placeholders
                    + ")) ORDER BY available_at ASC, id ASC",
                    (str(strategy_version), str(strategy_version), *chunk),
                ).fetchall()
                rows = _canonicalize_backtest_rows(conn, rows)
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return {}
                raise
            _merge_signal_states(states_by_link, rows)

    requested = set(keys)
    result: Dict[str, Dict[str, Dict[str, Dict[str, Any]]]] = {}
    for link, state in states_by_link.items():
        latest = state.get("latest") or {}
        identity = str(latest.get("independence_key") or "")
        if identity in requested:
            result.setdefault(identity, {})[link] = state
    return result


def get_backtest_article_rows(cutoff: int) -> list[sqlite3.Row]:
    """Read the legacy short-retention fallback before applying feed thresholds."""
    with locked_read_connection() as conn:
        return conn.execute(
            "SELECT link, title, raw_title, score, tag, logic, summary, created_at, "
            "score_confidence, feed_url, direction, score_path, strategy_version, "
            f"event_id, event_version, {EXPLANATION_COLUMNS} "
            "FROM news_cache WHERE created_at >= ? "
            "ORDER BY created_at DESC, score DESC",
            (cutoff,),
        ).fetchall()


def get_signal_cohort_rows(
    exact_version: str, family: str, mapping_version: str, cutoff: int, upper_bound: int,
) -> list[sqlite3.Row]:
    """Include historical fingerprints for family coverage, bounded by the evaluation time."""
    if ":" in exact_version:
        clause = (
            "(strategy_version IN (?, ?) OR (instr(strategy_version, ':') > 0 "
            "AND substr(strategy_version, 1, instr(strategy_version, ':') - 1) = ?))"
        )
        params = (exact_version, family, family)
    else:
        clause = "substr(strategy_version, 1, 14) = ?"  # Match 2026-05-19-v2 family
        params = (exact_version,)
    with _optional_ledger_connection() as conn:
        if conn is None:
            return []
        return conn.execute(
            "SELECT id, link, strategy_version, available_at, selected, "
            "is_similarity_copy, score_path FROM backtest_signals WHERE "
            + clause
            + " AND mapping_version = ? "
            + "AND available_at >= ? AND available_at <= ? "
            "ORDER BY available_at, id",
            (*params, str(mapping_version), cutoff, upper_bound),
        ).fetchall()
