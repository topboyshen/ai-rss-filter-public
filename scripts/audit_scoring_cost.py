#!/usr/bin/env python3
"""Read a 24h SQLite snapshot. Emit a private, deterministic reviewer packet to stdout."""
import argparse
import hashlib
import json
import random
import re
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path


def _rows(conn, sql, window):
    rows = conn.execute(sql + " LIMIT 25001", window).fetchall()
    if len(rows) > 25000:
        raise ValueError("audit window exceeds the 25,000-row limit")
    return rows


def _reason(previous, validations, matches):
    if previous is None:
        return "unattributed", "missing_predecessor"
    if previous["error_type"] in {"finish_length", "finish_content_filter"}:
        return "incomplete", "physical_attempt"
    if previous["success"] == 0:
        error = previous["error_type"]
        if error in {"APITimeoutError", "APIConnectionError", "APIError", "APIStatusError",
                     "InternalServerError", "RateLimitError", "AuthenticationError", "PermissionDeniedError"}:
            return "transport", "physical_attempt"
        return "unattributed", "sdk_or_response_error"
    # Older validation rows carry no call ID. Only report unique same-second
    # matches separately as inferred. Ambiguity must stay unattributed.
    key = _key(previous)
    if not all(value is not None and value != "" for value in key) or matches[key] != 1 or len(validations[key]) != 1:
        return "unattributed", "no_unique_validation"
    reason = validations[key][0]
    if reason.startswith("ungrounded_"):
        return "grounding", "inferred_unique_validation"
    if reason.startswith("invalid_score_contract"):
        detail = reason.partition(":")[2]
        if detail in {"invalid_json", "legacy_format_invalid", "named_format_invalid"}:
            return "format", "inferred_unique_validation"
        return "contract", "inferred_unique_validation"
    return "unattributed", "validation_does_not_explain_fallback"


def _key(row):
    return tuple(row[k] for k in ("timestamp", "backend_name", "model_name", "purpose", "strategy_version"))


def _summarize(calls, validation):
    counts, fallback = Counter(), Counter()
    validations = defaultdict(list)
    for row in validation:
        validations[_key(row)].append(row["reason"])
    matches = Counter(_key(row) for row in calls if row["success"])
    last, fallback_articles = {}, set()
    for call in calls:
        purpose, kind = call["purpose"], call["attempt_kind"]
        backend = call["backend_name"] or "unknown"
        counts[purpose or "unknown", backend, kind or "unknown"] += 1
        request = (call["request_id"], purpose, call["strategy_version"])
        if kind == "fallback":
            if call["format_retry"]:
                cause, certainty = "format", "explicit_format_retry"
            else:
                previous = last.get(request) if call["request_id"] else None
                cause, certainty = _reason(previous, validations, matches)
            fallback[purpose or "unknown", backend, cause, certainty] += 1
            if call["article_key"] and purpose in {"score", "stage1", "stage2"}:
                fallback_articles.add(call["article_key"])
        last[request] = call
    return ([_group(k, n, ("purpose", "backend", "attempt")) for k, n in sorted(counts.items())],
            [_group(k, n, ("purpose", "backend", "cause", "evidence")) for k, n in sorted(fallback.items())],
            fallback_articles)


def _group(key, count, fields):
    return dict(zip(fields, key), count=count)


def _redact(value, limit=300):
    text = re.sub(r"https?://\S+|[\w.+-]+@[\w.-]+\.[\w-]+|(?<!\d)1[3-9]\d{9}(?!\d)", "[redacted]", value or "")
    return " ".join(text.split())[:limit]


def _review_input(conn, row, end):
    # The event excerpt may differ from the exact input used by the scorer.
    excerpt = conn.execute(
        "SELECT excerpt FROM event_evidence WHERE source_uri=? AND observed_at<=? AND excerpt<>'' "
        "ORDER BY observed_at,evidence_id LIMIT 1", (row["link"], end),
    ).fetchone()
    return dict(id=hashlib.sha256(row["signal_key"].encode()).hexdigest()[:20],
                title=_redact(row["raw_title"]), event_excerpt=_redact(excerpt[0], 600) if excerpt else None,
                human_score=None, human_decision=None, human_note=None)


def _sample(conn, window, articles):
    rows = _rows(conn, """SELECT s.signal_key,s.link,s.score,s.selected,s.score_path,s.aggregation_threshold,
        n.raw_title,n.stage1_score,n.stage2_score,n.review_reason,n.source_tier
        FROM backtest_signals s LEFT JOIN news_cache n ON n.link=s.link AND n.strategy_version=s.strategy_version
        WHERE s.scored_at>? AND s.scored_at<=? AND s.signal_stage='base' AND s.is_similarity_copy=0
        ORDER BY s.signal_key""", window)
    pools = defaultdict(list)
    high = Counter()
    high_cases = []
    for row in rows:
        s1, s2 = row["stage1_score"], row["stage2_score"]
        if "high_value_source" in (row["review_reason"] or "").split(",") and s1 is not None and s1 >= 8.5:
            high["reviewed_or_attempted"] += 1
            high_cases.append(row)
            if s2 is not None:
                high["with_two_scores"] += 1
                high["score_changed"] += s1 != s2
                th = row["aggregation_threshold"]
                high["crossed_aggregation_threshold"] += (s1 >= th) != (s2 >= th)
        if row["signal_key"] in articles and row["raw_title"]:
            stratum = ("safe_neutral" if "safe_neutral" in (row["score_path"] or "") else
                       "selected" if row["selected"] else "rejected")
            pools[stratum].append(row)
    rng = random.Random(window[1])
    inventory = {k: len(v) for k, v in pools.items()}
    for pool in pools.values():
        rng.shuffle(pool)
    chosen = []
    while len(chosen) < 50 and any(pools.values()):
        for name in ("selected", "rejected", "safe_neutral"):
            if pools[name] and len(chosen) < 50:
                chosen.append((name, pools[name].pop()))
    blind, diagnostic = [], []
    rng.shuffle(chosen)
    for name, row in chosen:
        blind.append(_review_input(conn, row, window[1]))
        diagnostic.append(dict(id=blind[-1]["id"], stratum=name, score=row["score"], stage1=row["stage1_score"],
                               stage2=row["stage2_score"], path=row["score_path"]))
    high_inputs = [_review_input(conn, row, window[1]) for row in high_cases[:50]]
    high_scores = [dict(id=item["id"], stage1=row["stage1_score"], stage2=row["stage2_score"],
                        threshold=row["aggregation_threshold"]) for item, row in zip(high_inputs, high_cases)]
    return dict(inventory=inventory, target=50, actual=len(chosen), blind=blind, diagnostic=diagnostic,
                high_value_stage2=dict(high), high_value_inputs=high_inputs, high_value_scores=high_scores,
                high_score_cutoff=8.5)


def audit(db_path, end):
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        deadline = time.monotonic() + 15
        conn.set_progress_handler(lambda: time.monotonic() > deadline, 5000)
        window = (end - 86400, end)
        calls = _rows(conn, """SELECT id,timestamp,request_id,purpose,strategy_version,article_key,backend_name,
            model_name,attempt_kind,format_retry,error_type,success,total_tokens,estimated_cost,usage_status
            FROM llm_call_logs WHERE timestamp>? AND timestamp<=? ORDER BY id""", window)
        validation = _rows(conn, """SELECT timestamp,backend_name,model_name,stage AS purpose,strategy_version,reason
            FROM score_validation_logs WHERE timestamp>? AND timestamp<=?""", window)
        attempts, causes, articles = _summarize(calls, validation)
        batch = _sample(conn, window, articles)
        return dict(window_start_utc=datetime.fromtimestamp(window[0], timezone.utc).isoformat(),
                    window_end_utc=datetime.fromtimestamp(end, timezone.utc).isoformat(),
                    seed=end, physical_calls=len(calls), recorded_tokens=sum(r["total_tokens"] or 0 for r in calls),
                    missing_token_totals=sum(r["total_tokens"] is None for r in calls),
                    estimated_cost=sum(r["estimated_cost"] or 0 for r in calls),
                    missing_cost_estimates=sum(r["estimated_cost"] is None for r in calls),
                    usage_status=dict(Counter(r["usage_status"] for r in calls)), attempts=attempts,
                    fallbacks=causes, sample=batch)
    finally:
        conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--end", type=int, default=None, help="exclusive start, inclusive end (epoch seconds)")
    args = parser.parse_args()
    print(json.dumps(audit(args.db, args.end if args.end is not None else int(time.time())), ensure_ascii=False, indent=2))
