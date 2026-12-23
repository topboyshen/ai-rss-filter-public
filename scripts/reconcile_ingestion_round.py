#!/usr/bin/env python3
"""Read-only round/source reconciliation for natural ingestion work.

Reads SQLite in query-only mode plus the private continuation, staging and
reconciliation journals. It never creates files, requests feeds, calls a model
or returns links, titles, raw feed URLs or secrets.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services import ingestion_status  # noqa: E402
from services import natural_overflow_staging as staging  # noqa: E402
from services import natural_score_continuations as journal  # noqa: E402
from services import overflow_reconciliation  # noqa: E402


def _source_label(value):
    name = ingestion_status._public_source_name(str(value or ""))
    if name:
        return name
    return "source:" + hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()[:12]


def _read_json_rows(conn, sql, params=()):
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def reconcile(refresh_id: str) -> dict:
    from db.database import get_read_only_connection

    refresh_id = str(refresh_id or "").strip()
    if not re.fullmatch(r"[0-9a-f]{32}", refresh_id):
        raise ValueError("refresh_id must be 32 lowercase hex characters")
    with get_read_only_connection() as conn:
        conn.execute("PRAGMA busy_timeout=100")
        attempt_row = conn.execute(
            "SELECT v FROM app_meta WHERE k=?", ("last_refresh_result",),
        ).fetchone()
        attempt = None
        if attempt_row and isinstance(attempt_row[0], str):
            try:
                candidate = json.loads(attempt_row[0])
                if isinstance(candidate, dict) and candidate.get("refresh_id") == refresh_id:
                    attempt = candidate
            except (TypeError, ValueError):
                attempt = None
        logs = _read_json_rows(
            conn,
            "SELECT trigger_source, state, outcome, error_type, "
            "COUNT(*) AS rows, COUNT(DISTINCT article_key) AS unique_identities, "
            "COALESCE(SUM(model_attempts),0) AS model_attempts "
            "FROM news_processing_logs WHERE refresh_id=? "
            "GROUP BY trigger_source, state, outcome, error_type "
            "ORDER BY trigger_source, state, outcome, error_type",
            (refresh_id,),
        )
        continuation_logs = _read_json_rows(
            conn,
            "SELECT trigger_source, state, outcome, COUNT(*) AS rows, "
            "COUNT(DISTINCT article_key) AS unique_identities "
            "FROM news_processing_logs "
            "WHERE trigger_source='natural_continuation' AND continuation_key<>'' "
            "GROUP BY trigger_source, state, outcome ORDER BY state, outcome",
        )
        error_rows = conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT article_key) FROM news_processing_logs "
            "WHERE refresh_id=? AND state='error'", (refresh_id,),
        ).fetchone()
        missing_rows = conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT article_key) FROM news_processing_logs "
            "WHERE refresh_id=? AND error_type='CommittedVerdictUnavailable'", (refresh_id,),
        ).fetchone()
    sources = []
    if isinstance(attempt, dict):
        for item in attempt.get("source_results") or []:
            if not isinstance(item, dict):
                continue
            sources.append({
                "source": _source_label(item.get("source")),
                "status": str(item.get("status") or "unknown"),
                **{
                    key: int(item.get(key) or 0) for key in (
                        "source_entries", "usable_entries", "head_entries",
                        "rss_overflow_seen", "rss_overflow_unique_entries",
                        "rss_overflow_duplicate_entries", "rss_overflow_pending",
                        "rss_overflow_unadmitted", "rss_overflow_admitted_pending",
                        "rss_overflow_staged", "rss_overflow_errors",
                        "score_deferred", "score_deferred_unadmitted",
                        "score_terminal_unscored", "entry_errors",
                        "missing_cached_verdict", "passed",
                    )
                },
            })
    public_attempt = ingestion_status.public_refresh_attempt(attempt) if attempt else None
    return {
        "schema": 1,
        "refresh_id": refresh_id,
        "round_snapshot_available": attempt is not None,
        "round": public_attempt,
        "sources": sorted(sources, key=lambda item: item["source"]),
        "source_count": len(sources),
        "processing_logs": logs,
        "processing_error_rows": {"rows": int(error_rows[0]), "unique_identities": int(error_rows[1])},
        "missing_verdict_rows": {"rows": int(missing_rows[0]), "unique_identities": int(missing_rows[1])},
        "continuation_logs": continuation_logs,
        "continuation_journal": _safe_journal_overview(),
        "overflow_staging": staging.overview(),
        "overflow_reconciliation": _safe_reconciliation_overview(),
        "read_only": True,
    }


def _safe_journal_overview():
    try:
        return journal.overview("__all__")
    except (OSError, ValueError, TypeError):
        return {"unreadable": 1}


def _safe_reconciliation_overview():
    try:
        return overflow_reconciliation.overview(None)
    except (OSError, ValueError, TypeError):
        return {"unreadable": 1}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh-id", required=True)
    args = parser.parse_args(argv)
    try:
        print(json.dumps(reconcile(args.refresh_id), ensure_ascii=False, sort_keys=True))
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error_type": type(exc).__name__, "read_only": True},
                         ensure_ascii=False, sort_keys=True))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
