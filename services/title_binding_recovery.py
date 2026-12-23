"""Audited read-only preflight and opt-in recovery for legacy title bindings.

New base decisions store the exact evidence claim key in
``backtest_signal_title_bindings``.  Legacy rows may still have one uniquely
qualifying evidence snapshot, or may remain ambiguous.  This module never
guesses a title: it binds only an already existing, self-consistent unique
snapshot, keeps unresolved rows unresolved, and clears a missing-verdict
journal isolation only after that durable binding verifies.
"""

from __future__ import annotations

import copy
import hashlib
import os
import sqlite3
import tempfile
import time
from collections import Counter
from pathlib import Path

from core.source_contract import (
    ARTICLE_CLAIM_PREFIX,
    valid_article_snapshot,
)
from services import natural_score_continuations as store

BINDING_SOURCES = frozenset({"decision", "recovery"})
_CLASSIFICATION = (
    "bound_valid", "bound_invalid", "unique", "ambiguous_title",
    "missing_title", "future_title_only", "invalid_title_snapshot",
)
_UNRESOLVED = frozenset({
    "ambiguous_title", "missing_title", "future_title_only",
    "invalid_title_snapshot", "bound_invalid",
})


def _now(value=None) -> float:
    value = time.time() if value is None else value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValueError("invalid recovery time")
    return float(value)


def _bindings_table_exists(conn) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' "
        "AND name = 'backtest_signal_title_bindings'"
    ).fetchone() is not None


def _binding_maps(conn, table_exists: bool):
    if not table_exists:
        return {}, {}
    rows = conn.execute(
        "SELECT ledger_signal_id, strategy_version, link, event_id, "
        "claim_key, snapshot_hash, binding_source "
        "FROM backtest_signal_title_bindings"
    ).fetchall()
    return {
        int(row[0]): tuple(row)
        for row in rows
    }, {
        (str(row[1]), str(row[2])): tuple(row)
        for row in rows
    }


def _validate_evidence_row(row) -> bool:
    if row is None:
        return False
    values = tuple(row)
    if len(values) == 4:
        key, claim, title, digest = values
    elif len(values) >= 6:
        key, claim, title, digest, source_type, mapping_id = values[:6]
        if source_type != "article" or mapping_id is not None:
            return False
    else:
        return False
    return valid_article_snapshot(key, claim, title, digest)


def _verify_bound(conn, base, binding, *, available_at=None):
    """Return (classification, claim_key, snapshot_hash)."""
    strategy, link, event_id, available_at = (
        str(base[1]), str(base[2]), str(base[3]), int(base[4]),
    )
    _, b_strategy, b_link, b_event, claim_key, snapshot_hash, source = binding
    if (
        str(b_strategy) != strategy or str(b_link) != link
        or str(b_event) != event_id or str(source) not in BINDING_SOURCES
    ):
        return "bound_invalid", "", ""
    evidence = conn.execute(
        "SELECT claim_key, claim_text, snapshot_text, snapshot_hash, "
        "source_type, mapping_id, observed_at, created_at "
        "FROM event_evidence WHERE event_id = ? AND source_uri = ? "
        "AND claim_key = ? LIMIT 1",
        (event_id, link, claim_key),
    ).fetchone()
    if evidence is None:
        return "bound_invalid", "", ""
    if not _validate_evidence_row(evidence):
        return "bound_invalid", "", ""
    if str(evidence[0]) != str(claim_key) or str(evidence[3]) != str(snapshot_hash):
        return "bound_invalid", "", ""
    if str(claim_key)[len(ARTICLE_CLAIM_PREFIX):] != str(snapshot_hash):
        return "bound_invalid", "", ""
    observed, created = evidence[6], evidence[7]
    if type(observed) is not int or type(created) is not int:
        return "bound_invalid", "", ""
    if observed > available_at or created > available_at:
        return "bound_invalid", "", ""
    return "bound_valid", str(claim_key), str(snapshot_hash)


def _classify_base_row(conn, base, binding):
    if binding is not None:
        status, claim_key, snapshot_hash = _verify_bound(conn, base, binding)
        return {
            "status": status,
            "detail": "" if status == "bound_valid" else "binding_unverifiable",
            "claim_key": claim_key,
            "snapshot_hash": snapshot_hash,
            "ledger_signal_id": int(base[0]),
        }
    signal_id, link, event_id, available_at = (
        int(base[0]), str(base[2]), str(base[3]), int(base[4]),
    )
    prefix = ARTICLE_CLAIM_PREFIX + "*"
    rows = conn.execute(
        "SELECT e.claim_key, e.claim_text, e.snapshot_text, e.snapshot_hash "
        "FROM event_evidence AS e WHERE e.event_id = ? AND e.source_uri = ? "
        "AND e.observed_at <= ? AND e.created_at <= ? "
        "AND e.source_type = 'article' AND e.mapping_id IS NULL "
        "AND e.claim_key GLOB ? ORDER BY e.observed_at, e.claim_key LIMIT 2",
        (event_id, link, available_at, available_at, prefix),
    ).fetchall()
    result = {
        "status": "", "detail": "", "claim_key": "", "snapshot_hash": "",
        "ledger_signal_id": signal_id,
    }
    if len(rows) > 1:
        result["status"] = "ambiguous_title"
        return result
    if not rows:
        later = conn.execute(
            "SELECT 1 FROM event_evidence WHERE event_id = ? AND source_uri = ? "
            "AND source_type = 'article' AND mapping_id IS NULL "
            "AND claim_key GLOB ? LIMIT 1",
            (event_id, link, prefix),
        ).fetchone()
        result["status"] = "future_title_only" if later else "missing_title"
        return result
    row = rows[0]
    if not _validate_evidence_row(row):
        result["status"] = "invalid_title_snapshot"
        return result
    result.update({
        "status": "unique",
        "claim_key": str(row[0]),
        "snapshot_hash": str(row[3]),
    })
    return result


def _base_rows(conn, strategy):
    sql = (
        "SELECT id, strategy_version, link, event_id, available_at, available_at "
        "FROM backtest_signals WHERE revision_key = 'base'"
    )
    params = ()
    if strategy:
        sql += " AND strategy_version = ?"
        params = (strategy,)
    sql += " ORDER BY id"
    return conn.execute(sql, params).fetchall()


def _identity(strategy: str, link: str) -> str:
    return hashlib.sha256(
        f"{str(link).strip()}\0{str(strategy).strip()}".encode("utf-8")
    ).hexdigest()


def _verified_bound_in_conn(conn, strategy: str, link: str) -> bool:
    base = conn.execute(
        "SELECT id, strategy_version, link, event_id, available_at "
        "FROM backtest_signals WHERE link = ? AND strategy_version = ? "
        "AND revision_key = 'base' "
        "ORDER BY available_at DESC, id DESC LIMIT 1",
        (link, strategy),
    ).fetchone()
    if base is None or not _bindings_table_exists(conn):
        return False
    binding = conn.execute(
        "SELECT ledger_signal_id, strategy_version, link, event_id, "
        "claim_key, snapshot_hash, binding_source "
        "FROM backtest_signal_title_bindings WHERE ledger_signal_id = ?",
        (int(base[0]),),
    ).fetchone()
    if binding is None or int(binding[0]) != int(base[0]):
        return False
    status, _, _ = _verify_bound(conn, base, binding)
    return status == "bound_valid"


def _scan_journal(strategy: str | None):
    directory = store.journal_directory()
    report = {
        "directory_present": directory.exists(),
        "records": 0, "malformed": 0, "read_errors": 0,
        "missing_verdict": 0, "isolated": [], "other_states": Counter(),
    }
    if not directory.exists():
        return report
    for path in sorted(directory.glob("*.json")):
        report["records"] += 1
        try:
            data = store._read(path)
        except store.ContinuationInvalid:
            report["malformed"] += 1
            continue
        except OSError:
            report["read_errors"] += 1
            continue
        report["other_states"][str(data.get("state") or "")] += 1
        if not store.is_missing_verdict(data):
            continue
        if strategy and str(data.get("strategy_version") or "") != strategy:
            continue
        report["missing_verdict"] += 1
        report["isolated"].append({
            "article_key": str(data["article_key"]),
            "strategy_version": str(data["strategy_version"]),
            "link": str(data["link"]),
            "state": str(data["state"]),
            "stop_detail": str(data.get("stop_detail") or ""),
            "attempts": int(data.get("attempts") or 0),
            "manual_review": bool(data.get("manual_review")),
            "has_frozen_result": "frozen_result" in data,
        })
    return report


def _clear_precondition(record: dict) -> str:
    if record.get("manual_review") or record.get("has_frozen_result"):
        return "manual_review_required"
    if record.get("state") != store.MISSING_VERDICT_STATE:
        return "not_isolated_invalid_state"
    if record.get("attempts") != 0:
        return "attempts_present"
    if record.get("stop_detail") not in store.MISSING_VERDICT_DETAILS:
        return "unknown_stop_detail"
    return ""


def _preflight_from_connection(conn, strategy: str | None):
    table_exists = _bindings_table_exists(conn)
    by_id, _ = _binding_maps(conn, table_exists)
    base = _base_rows(conn, strategy)
    summary = Counter()
    signals = {}
    entries = []
    for row in base:
        classification = _classify_base_row(conn, row, by_id.get(int(row[0])))
        key = (str(row[1]), str(row[2]))
        signals[key] = classification
        status = classification["status"]
        if status in _UNRESOLVED:
            summary[status] += 1
        elif status == "bound_valid":
            summary["bound_valid"] += 1
        elif status == "unique":
            summary["recoverable_unique"] += 1
        else:
            summary["other"] += 1
        if status != "bound_valid":
            entries.append({
                "identity": _identity(str(row[1]), str(row[2])),
                "strategy_version": str(row[1]),
                "status": status,
                "detail": str(classification["detail"] or ""),
                "has_binding": int(row[0]) in by_id,
                "needs_binding": status == "unique",
            })
    journal = _scan_journal(strategy)
    isolated_summary = Counter()
    journal_entries = []
    for record in journal["isolated"]:
        classification = signals.get(
            (record["strategy_version"], record["link"]),
            {"status": "missing_base_signal", "claim_key": "", "snapshot_hash": ""},
        )
        status = classification["status"]
        blocked = _clear_precondition(record)
        if blocked:
            disposition = blocked
        elif status == "bound_valid":
            disposition = "ready_to_clear"
        elif status == "unique":
            disposition = "ready_to_bind_and_clear"
        else:
            disposition = "blocked_" + status
        isolated_summary[disposition] += 1
        journal_entries.append({
            "identity": record["article_key"],
            "strategy_version": record["strategy_version"],
            "stop_detail": record["stop_detail"],
            "state": record["state"],
            "disposition": disposition,
            "signal_status": status,
        })
    return {
        "schema": 1,
        "mode": "preflight",
        "ok": True,
        "bindings_table_present": table_exists,
        "signals": {
            "total": len(base),
            "bound_valid": summary["bound_valid"],
            "recoverable_unique": summary["recoverable_unique"],
            **{name: summary[name] for name in _UNRESOLVED},
        },
        "unresolved_signals": [
            entry for entry in entries if entry["status"] in _UNRESOLVED
        ][:2000],
        "unresolved_signal_entries_truncated": len(entries) > 2000,
        "journal": {
            "directory_present": journal["directory_present"],
            "records": journal["records"],
            "malformed": journal["malformed"],
            "read_errors": journal["read_errors"],
            "missing_verdict_total": journal["missing_verdict"],
            "dispositions": dict(sorted(isolated_summary.items())),
            "isolated": journal_entries[:2000],
            "isolated_entries_truncated": len(journal_entries) > 2000,
        },
    }


def preflight(strategy: str | None = None) -> dict:
    """Read-only classification; never creates, updates or removes any file."""
    from db import database

    strategy = str(strategy).strip() if strategy else None
    with database.get_read_only_connection() as conn:
        return _preflight_from_connection(conn, strategy)


def _ensure_schema(conn) -> None:
    from db import database

    database._init_signal_title_bindings(conn.cursor())


def _apply_bindings(strategy: str | None, now: float) -> dict:
    from db import database

    result = {
        "bound_new": 0, "already_bound": 0, "binding_conflict": 0,
        "unresolved": Counter(), "errors": 0,
    }
    with database.db_lock:
        with database.get_connection() as conn:
            _ensure_schema(conn)
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            try:
                table_exists = _bindings_table_exists(conn)
                by_id, _ = _binding_maps(conn, table_exists)
                for row in _base_rows(conn, strategy):
                    signal_id = int(row[0])
                    classification = _classify_base_row(
                        conn, row, by_id.get(signal_id),
                    )
                    status = classification["status"]
                    if status == "bound_valid":
                        result["already_bound"] += 1
                        continue
                    if status in _UNRESOLVED:
                        result["unresolved"][status] += 1
                        continue
                    if status != "unique":
                        result["unresolved"]["other"] += 1
                        continue
                    existing = conn.execute(
                        "SELECT claim_key, snapshot_hash, binding_source "
                        "FROM backtest_signal_title_bindings "
                        "WHERE ledger_signal_id = ?",
                        (signal_id,),
                    ).fetchone()
                    if existing is not None:
                        if (
                            str(existing[0]) == classification["claim_key"]
                            and str(existing[1]) == classification["snapshot_hash"]
                            and str(existing[2]) in BINDING_SOURCES
                        ):
                            result["already_bound"] += 1
                        else:
                            result["binding_conflict"] += 1
                        continue
                    cursor = conn.execute(
                        "INSERT INTO backtest_signal_title_bindings ("
                        "ledger_signal_id, strategy_version, link, event_id, "
                        "claim_key, snapshot_hash, bound_at, binding_source"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, 'recovery')",
                        (
                            signal_id, str(row[1]), str(row[2]), str(row[3]),
                            classification["claim_key"],
                            classification["snapshot_hash"], int(now),
                        ),
                    )
                    if cursor.rowcount == 1:
                        result["bound_new"] += 1
                    else:
                        result["binding_conflict"] += 1
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
    return result


def _archive_record(journal_dir: Path, key: str, raw: bytes, now: float) -> Path:
    archive_dir = journal_dir.parent / "title_binding_recovery" / "archive"
    store._private_directory(archive_dir.parent)
    store._private_directory(archive_dir)
    stem = f"{key}-{int(now)}"
    for suffix in ("", "-2", "-3", "-4", "-5"):
        target = archive_dir / f"{stem}{suffix}.json"
        if target.exists():
            if target.read_bytes() == raw:
                return target
            continue
        fd, name = tempfile.mkstemp(prefix=".tmp-", dir=archive_dir)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as output:
                fd = -1
                output.write(raw)
                output.flush()
                os.fsync(output.fileno())
            os.replace(name, target)
            store._sync_directory(archive_dir)
            return target
        finally:
            if fd >= 0:
                os.close(fd)
            if os.path.exists(name):
                os.unlink(name)
    raise OSError("title binding recovery archive capacity exhausted")


def _completed_tombstone(data: dict, now: float) -> dict:
    updated = {
        name: copy.deepcopy(data[name])
        for name in (
            "schema", "article_key", "strategy_version", "link", "created_at",
            "next_attempt_at", "attempts",
        )
        if name in data
    }
    updated["state"] = "completed"
    updated["updated_at"] = max(float(now), float(data.get("updated_at", now)))
    return store._validate(updated, key=str(data["article_key"]))


def _clear_journal_record(record: dict, now: float) -> tuple[str, str]:
    """Return (outcome, detail). The binding must already be durable."""
    from db import database

    strategy, link = record["strategy_version"], record["link"]
    directory = store.journal_directory()
    path = directory / f"{record['article_key']}.json"
    try:
        store._private_directory(directory / ".locks")
        with store._lock(directory / ".lock"):
            with store._lock(directory / ".locks" / f"{record['article_key']}.lock"):
                try:
                    data = store._read(path)
                except FileNotFoundError:
                    return "already_resolved", "record_absent"
                except store.ContinuationInvalid:
                    return "error", "record_invalid"
                if not store.is_missing_verdict(data):
                    return "already_resolved", "not_isolated"
                current = {
                    "state": str(data.get("state") or ""),
                    "stop_detail": str(data.get("stop_detail") or ""),
                    "attempts": int(data.get("attempts") or 0),
                    "manual_review": bool(data.get("manual_review")),
                    "has_frozen_result": "frozen_result" in data,
                }
                blocked = _clear_precondition(current)
                if blocked:
                    return "blocked", blocked
                try:
                    with database.get_read_only_connection() as conn:
                        valid = _verified_bound_in_conn(conn, strategy, link)
                except (OSError, sqlite3.Error):
                    return "blocked", "binding_recheck_failed"
                if not valid:
                    return "blocked", "binding_not_verified"
                raw = path.read_bytes()
                try:
                    _archive_record(directory, str(data["article_key"]), raw, now)
                except OSError:
                    return "error", "archive_failed"
                tombstone = _completed_tombstone(data, now)
                try:
                    store._write(path, tombstone)
                except OSError:
                    try:
                        still = store._read(path)
                    except (OSError, ValueError, TypeError):
                        return "unconfirmed", "write_failed_after_replace_possible"
                    if store.is_missing_verdict(still):
                        return "error", "journal_write_failed"
                    if str(still.get("state") or "") == "completed":
                        return "unconfirmed", "write_failed_after_replace_possible"
                    return "error", "journal_write_unverified"
                return "cleared", "completed_tombstone"
    except store.ContinuationBusy:
        return "busy", "journal_busy"
    except (OSError, ValueError, TypeError):
        return "error", "journal_clear_failed"


def apply_recovery(strategy: str | None = None, *, now=None) -> dict:
    """Bind unique legacy decisions, then clear verified isolation records."""
    strategy = str(strategy).strip() if strategy else None
    now = _now(now)
    db_result = _apply_bindings(strategy, now)
    journal = _scan_journal(strategy)
    outcomes = Counter()
    details = []
    for record in journal["isolated"]:
        outcome, detail = _clear_journal_record(record, now)
        outcomes[outcome] += 1
        if outcome != "cleared":
            details.append({
                "identity": record["article_key"],
                "outcome": outcome,
                "detail": detail,
            })
    return {
        "schema": 1,
        "mode": "apply",
        "ok": True,
        "bound_new": db_result["bound_new"],
        "already_bound": db_result["already_bound"],
        "binding_conflict": db_result["binding_conflict"],
        "unresolved_signals": dict(sorted(db_result["unresolved"].items())),
        "journal_outcomes": dict(sorted(outcomes.items())),
        "journal_non_cleared": details[:2000],
        "journal_non_cleared_truncated": len(details) > 2000,
    }


def apply(strategy: str | None = None, *, now=None) -> dict:
    """Public opt-in recovery entry point; preflight remains the default."""
    return apply_recovery(strategy, now=now)
