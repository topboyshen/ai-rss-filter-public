"""Additive, observation-only scoring diagnostics; never rewrite score contracts."""
from __future__ import annotations

import logging
import re
import time

from scoring_provenance import scoring_contract_bucket

logger = logging.getLogger(__name__)


def _exact_clause(column: str, strategy_version: str) -> tuple[str, tuple]:
    """Formal statistics read one exact rule identity, not the contract bucket."""
    return f" AND {column} = ? ", (str(strategy_version or ""),)


def _bucket_clause(column: str, strategy_version: str) -> tuple[str, tuple]:
    """Cross-version trend keeps patch-only changes in one comparable series."""
    bucket = scoring_contract_bucket(strategy_version)
    if not bucket:
        return f" AND {column} = ? ", (str(strategy_version or ""),)
    return (
        f" AND ({column} = ? OR {column} LIKE ?) ",
        (bucket, f"{bucket}:%"),
    )


def init_score_quality_storage(cursor) -> None:
    cursor.execute("""CREATE TABLE IF NOT EXISTS score_validation_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp INTEGER NOT NULL,
        strategy_version TEXT NOT NULL,
        backend_name TEXT NOT NULL,
        model_name TEXT NOT NULL,
        stage TEXT NOT NULL CHECK(stage IN ('score','stage1','stage2')),
        attempt TEXT NOT NULL CHECK(attempt IN ('initial','repair')),
        contract_valid INTEGER NOT NULL CHECK(contract_valid IN (0,1)),
        source_grounded INTEGER CHECK(source_grounded IN (0,1)),
        accepted INTEGER NOT NULL CHECK(accepted IN (0,1)),
        reason TEXT NOT NULL,
        call_log_id INTEGER
    )""")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_score_validation_window "
                   "ON score_validation_logs(timestamp, strategy_version)")
    # Existing databases keep the table created above without this column.
    from db.database import _add_column
    _add_column(cursor, "score_validation_logs", "call_log_id", "INTEGER")
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_score_validation_call_log "
        "ON score_validation_logs(call_log_id) WHERE call_log_id IS NOT NULL"
    )


def record_score_validation(*, strategy_version, backend_name, model_name, stage,
                            attempt, contract_valid, source_grounded, accepted, reason,
                            call_log_id=None):
    """Best-effort telemetry failure must not change the scoring decision.

    Store bounded labels only: no source text, raw model response, links or secrets.
    Use NULL when grounding did not run, including invalid and insufficient input.
    ``call_log_id`` is ``llm_call_logs.id`` for the physical call that produced
    this observation. ``request_id`` is reused by same-round fallback and format
    retry, so it is not the physical-call key. An unknown id is stored as NULL.
    """
    if (stage not in {'score', 'stage1', 'stage2'} or attempt not in {'initial', 'repair'}
            or len(str(strategy_version)) > 255):
        return
    row_id = call_log_id if type(call_log_id) is int and call_log_id > 0 else None
    try:
        from db.database import db_lock, get_connection
        with db_lock, get_connection() as conn:
            conn.execute(
                "INSERT INTO score_validation_logs (timestamp,strategy_version,backend_name,"
                "model_name,stage,attempt,contract_valid,source_grounded,accepted,reason,"
                "call_log_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (int(time.time()), str(strategy_version), str(backend_name)[:80],
                 str(model_name)[:120], stage, attempt, int(bool(contract_valid)),
                 int(bool(source_grounded)) if contract_valid and source_grounded is not None else None,
                 int(bool(accepted)), re.sub(r'[^a-z0-9_:]', '', reason)[:100], row_id),
            )
            conn.commit()
    except Exception:
        logger.warning("[ScoreQuality] validation observation unavailable", exc_info=False)


def read_score_quality(hours: int, strategy_version: str) -> dict:
    """One read transaction, explicit distinct units; old unobserved validations stay unknown."""
    from db.database import get_read_only_connection
    cutoff = int(time.time()) - max(1, min(168, hours)) * 3600
    clause, contract_params = _exact_clause("strategy_version", strategy_version)
    params = (cutoff, *contract_params)
    with get_read_only_connection() as conn:
        conn.execute('BEGIN')
        transport = conn.execute(
            "SELECT backend_name,model_name,purpose,COUNT(*),SUM(success) "
            "FROM llm_call_logs WHERE timestamp>=?" + clause +
            "AND purpose IN ('score','stage1','stage2') GROUP BY backend_name,model_name,purpose",
            params,
        ).fetchall()
        validation = conn.execute(
            "SELECT backend_name,model_name,stage,attempt,reason,COUNT(*),"
            "SUM(contract_valid),COUNT(source_grounded),SUM(source_grounded),SUM(accepted) "
            "FROM score_validation_logs WHERE timestamp>=?" + clause +
            "GROUP BY backend_name,model_name,stage,attempt,reason", params,
        ).fetchall()
        final = conn.execute(
            "SELECT score_path,COUNT(*) FROM backtest_signals "
            "WHERE scored_at>=?" + clause + "AND signal_stage='base' "
            "AND is_similarity_copy=0 GROUP BY score_path", params,
        ).fetchall()
    return {
        'available': True, 'hours': hours, 'strategy_version': strategy_version,
        'contract_version': scoring_contract_bucket(strategy_version),
        'transport': [dict(zip(('backend','model','stage','attempts','succeeded'), row)) for row in transport],
        'validation': [dict(zip(('backend','model','stage','attempt','reason','observed',
                                'contract_valid','grounding_observed','source_grounded','accepted'), row))
                       for row in validation],
        'final_paths': dict(final),
    }


def _add_call_cost(total, value):
    """Add one physical call's cost. A missing number makes the sum unknown."""
    if total is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return total + float(value)


def read_score_call_association(hours: int, strategy_version: str) -> dict:
    """Aggregate one scoring window by llm_call_logs.id.

    Uses the same cutoff, exact strategy version and score/stage1/stage2
    purpose filter as ``read_score_quality``. Estimated cost is added once per
    physical call. A call is accepted only when every linked validation row is
    accepted, rejected only when every row is rejected, and mixed otherwise.
    Rows with a null id, an id outside this filtered call set, or a database
    that has no call_log_id column stay unknown and do not contribute cost.
    Calls with no linked validation also stay unknown; their own cost is kept
    once in the unvalidated bucket.
    """
    from db.database import get_read_only_connection
    cutoff = int(time.time()) - max(1, min(168, hours)) * 3600
    clause, contract_params = _exact_clause("strategy_version", strategy_version)
    params = (cutoff, *contract_params)
    with get_read_only_connection() as conn:
        conn.execute('BEGIN')
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(score_validation_logs)")
        }
        column_present = "call_log_id" in columns
        calls = conn.execute(
            "SELECT id, estimated_cost FROM llm_call_logs WHERE timestamp>=?"
            + clause
            + "AND purpose IN ('score','stage1','stage2')",
            params,
        ).fetchall()
        if column_present:
            validations = conn.execute(
                "SELECT call_log_id, accepted FROM score_validation_logs "
                "WHERE timestamp>=?" + clause,
                params,
            ).fetchall()
        else:
            validations = conn.execute(
                "SELECT accepted FROM score_validation_logs WHERE timestamp>=?"
                + clause,
                params,
            ).fetchall()

    call_costs = {}
    physical_cost = 0.0
    for row in calls:
        call_costs[int(row["id"])] = row["estimated_cost"]
        physical_cost = _add_call_cost(physical_cost, row["estimated_cost"])

    linked = {}
    legacy_rows = 0
    dangling_rows = 0
    if column_present:
        for row in validations:
            raw_id = row["call_log_id"]
            if raw_id is None:
                legacy_rows += 1
                continue
            if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id not in call_costs:
                dangling_rows += 1
                continue
            linked.setdefault(raw_id, []).append(int(row["accepted"]))
    unknown_rows = len(validations) if not column_present else legacy_rows + dangling_rows

    buckets = {
        name: {"calls": 0, "rows": 0, "cost": 0.0}
        for name in ("accepted", "rejected", "mixed")
    }
    multiple = 0
    linked_rows = 0
    for call_id, flags in linked.items():
        linked_rows += len(flags)
        if len(flags) > 1:
            multiple += 1
        if flags and all(flag == 1 for flag in flags):
            name = "accepted"
        elif flags and all(flag == 0 for flag in flags):
            name = "rejected"
        else:
            name = "mixed"
        buckets[name]["calls"] += 1
        buckets[name]["rows"] += len(flags)
        buckets[name]["cost"] = _add_call_cost(buckets[name]["cost"], call_costs[call_id])

    unvalidated_cost = 0.0
    unvalidated_calls = 0
    for call_id, cost in call_costs.items():
        if call_id in linked:
            continue
        unvalidated_calls += 1
        unvalidated_cost = _add_call_cost(unvalidated_cost, cost)

    return {
        'available': True,
        'hours': hours,
        'strategy_version': strategy_version,
        'unit': 'llm_call_logs.id',
        'cost_rule': 'estimated_cost_once_per_physical_call',
        'outcome_rule': 'all_accepted_or_all_rejected_or_mixed',
        'column_present': column_present,
        'physical_calls': len(call_costs),
        'physical_estimated_cost': physical_cost,
        'validation_rows': len(validations),
        'linked_calls': len(linked),
        'linked_validation_rows': linked_rows,
        'calls_with_multiple_validations': multiple,
        'accepted_calls': buckets['accepted']['calls'],
        'rejected_calls': buckets['rejected']['calls'],
        'mixed_calls': buckets['mixed']['calls'],
        'accepted_estimated_cost': buckets['accepted']['cost'],
        'rejected_estimated_cost': buckets['rejected']['cost'],
        'mixed_estimated_cost': buckets['mixed']['cost'],
        'unvalidated_calls': unvalidated_calls,
        'unvalidated_outcome': 'unknown',
        'unvalidated_estimated_cost': unvalidated_cost,
        'legacy_validation_rows': legacy_rows if column_present else 0,
        'dangling_validation_rows': dangling_rows if column_present else 0,
        'unknown_validation_rows': unknown_rows,
        'unknown_validation_estimated_cost': None,
    }


def read_score_quality_history(
    hours: int,
    strategy_version: str,
    limit: int = 8,
) -> dict:
    """Cross-version trend inside one contract bucket; never feeds formal gates.

    Each patch is reported separately.  The formal read above stays exact, so a
    fresh patch starts with empty statistics while this history keeps the
    previous patches visible for comparison.
    """
    from db.database import get_read_only_connection
    cutoff = int(time.time()) - max(1, min(168, hours)) * 3600
    clause, bucket_params = _bucket_clause("strategy_version", strategy_version)
    params = (cutoff, *bucket_params)
    with get_read_only_connection() as conn:
        conn.execute('BEGIN')
        transport = conn.execute(
            "SELECT strategy_version,backend_name,model_name,purpose,COUNT(*),"
            "SUM(success),MAX(timestamp) "
            "FROM llm_call_logs WHERE timestamp>=?" + clause +
            "AND purpose IN ('score','stage1','stage2') "
            "GROUP BY strategy_version,backend_name,model_name,purpose",
            params,
        ).fetchall()
        validation = conn.execute(
            "SELECT strategy_version,COUNT(*),SUM(contract_valid),SUM(accepted),"
            "MAX(timestamp) FROM score_validation_logs "
            "WHERE timestamp>=?" + clause +
            "GROUP BY strategy_version",
            params,
        ).fetchall()
        final = conn.execute(
            "SELECT strategy_version,score_path,COUNT(*),MAX(scored_at) "
            "FROM backtest_signals WHERE scored_at>=?" + clause +
            "AND signal_stage='base' AND is_similarity_copy=0 "
            "GROUP BY strategy_version,score_path",
            params,
        ).fetchall()

    versions: dict[str, dict] = {}

    def bucket(version: str) -> dict:
        return versions.setdefault(version, {
            'strategy_version': version,
            'last_seen': 0,
            'transport_attempts': 0,
            'transport_succeeded': 0,
            'validation_observed': 0,
            'validation_accepted': 0,
            'final_usable': 0,
            'final_total': 0,
        })

    for version, _backend, _model, _purpose, attempts, succeeded, last_seen in transport:
        row = bucket(str(version or ''))
        row['transport_attempts'] += int(attempts or 0)
        row['transport_succeeded'] += int(succeeded or 0)
        row['last_seen'] = max(row['last_seen'], int(last_seen or 0))
    for version, observed, _contract_valid, accepted, last_seen in validation:
        row = bucket(str(version or ''))
        row['validation_observed'] += int(observed or 0)
        row['validation_accepted'] += int(accepted or 0)
        row['last_seen'] = max(row['last_seen'], int(last_seen or 0))
    for version, score_path, count, last_seen in final:
        row = bucket(str(version or ''))
        if score_path in ('llm', 'stage2'):
            row['final_usable'] += int(count or 0)
        row['final_total'] += int(count or 0)
        row['last_seen'] = max(row['last_seen'], int(last_seen or 0))

    ordered = sorted(
        (row for row in versions.values() if row['strategy_version']),
        key=lambda row: (row['last_seen'], row['strategy_version']),
        reverse=True,
    )[:max(1, min(50, int(limit)))]
    for row in ordered:
        row['usable_ratio'] = (
            row['final_usable'] / row['final_total'] if row['final_total'] else None
        )
    return {
        'hours': hours,
        'contract_version': scoring_contract_bucket(strategy_version),
        'versions': ordered,
    }
