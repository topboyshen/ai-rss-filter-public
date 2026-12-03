"""Read-only score-quality association by physical call id.

Rows are inserted locally. No scoring service is called.
"""

import time

import pytest

from db import database
from services import score_quality


VERSION = "call-association"


def _insert_call(conn, **overrides):
    row = {
        "timestamp": int(time.time()),
        "purpose": "stage1",
        "backend_name": "primary",
        "model_name": "fixture",
        "estimated_cost": 0.0,
        "success": 1,
        "error_type": "",
        "strategy_version": VERSION,
        "request_id": "shared-round",
        "attempt_kind": "initial",
        "format_retry": 0,
    }
    row.update(overrides)
    cursor = conn.execute(
        "INSERT INTO llm_call_logs (timestamp,purpose,backend_name,model_name,"
        "estimated_cost,success,error_type,strategy_version,request_id,"
        "attempt_kind,format_retry) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            row["timestamp"], row["purpose"], row["backend_name"], row["model_name"],
            row["estimated_cost"], row["success"], row["error_type"],
            row["strategy_version"], row["request_id"], row["attempt_kind"],
            row["format_retry"],
        ),
    )
    return cursor.lastrowid


def _insert_validation(conn, call_log_id, accepted, **overrides):
    row = {
        "timestamp": int(time.time()),
        "strategy_version": VERSION,
        "backend_name": "primary",
        "model_name": "fixture",
        "stage": "stage1",
        "attempt": "initial",
        "contract_valid": 1,
        "source_grounded": 0 if not accepted else 1,
        "accepted": int(accepted),
        "reason": "" if accepted else "ungrounded_score_theme",
        "call_log_id": call_log_id,
    }
    row.update(overrides)
    conn.execute(
        "INSERT INTO score_validation_logs (timestamp,strategy_version,backend_name,"
        "model_name,stage,attempt,contract_valid,source_grounded,accepted,reason,"
        "call_log_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            row["timestamp"], row["strategy_version"], row["backend_name"],
            row["model_name"], row["stage"], row["attempt"], row["contract_valid"],
            row["source_grounded"], row["accepted"], row["reason"], row["call_log_id"],
        ),
    )


def test_physical_call_cost_is_counted_once_across_retry_fallback_and_timeout():
    database.init_db()
    with database.get_connection() as conn:
        format_failure = _insert_call(
            conn, estimated_cost=0.25, success=0, error_type="APIStatusError",
            format_retry=0, attempt_kind="initial",
        )
        format_success = _insert_call(
            conn, estimated_cost=0.5, success=1, format_retry=1, attempt_kind="initial",
        )
        fallback = _insert_call(
            conn, estimated_cost=1.0, success=1, format_retry=0, attempt_kind="fallback",
            backend_name="backup",
        )
        timeout = _insert_call(
            conn, estimated_cost=2.0, success=0, error_type="APITimeoutError",
            request_id="timeout-only", attempt_kind="initial",
        )
        mixed = _insert_call(
            conn, estimated_cost=4.0, success=1, request_id="mixed-only",
            purpose="score",
        )
        _insert_call(
            conn, estimated_cost=8.0, purpose="digest", request_id="not-scored",
        )
        other = _insert_call(
            conn, estimated_cost=16.0, strategy_version="other-contract",
            request_id="other",
        )
        stale = _insert_call(
            conn, estimated_cost=32.0, timestamp=1, request_id="stale",
        )
        _insert_validation(conn, format_success, False, attempt="initial")
        _insert_validation(conn, format_success, False, attempt="repair")
        _insert_validation(conn, fallback, True)
        _insert_validation(conn, mixed, True, stage="score")
        _insert_validation(conn, mixed, False, stage="score", attempt="repair")
        _insert_validation(conn, None, False)
        _insert_validation(conn, 999999, False)
        _insert_validation(conn, other, False)
        _insert_validation(conn, stale, False)
        conn.commit()

    data = score_quality.score_quality_snapshot(VERSION, 24, include_call_association=True)
    association = data["call_association"]
    assert data["available"] is True
    assert data["validation_status"] == "observed"
    assert sum(row["attempts"] for row in data["transport"]) == 5
    assert sum(row["observed"] for row in data["validation"]) == 9
    assert {format_failure, timeout}.isdisjoint(
        {format_success, fallback, mixed}
    )

    assert association["column_present"] is True
    assert association["unit"] == "llm_call_logs.id"
    assert association["cost_rule"] == "estimated_cost_once_per_physical_call"
    assert association["outcome_rule"] == "all_accepted_or_all_rejected_or_mixed"
    assert association["physical_calls"] == 5
    assert association["physical_estimated_cost"] == pytest.approx(7.75)
    assert association["linked_calls"] == 3
    assert association["linked_validation_rows"] == 5
    assert association["calls_with_multiple_validations"] == 2
    assert association["rejected_calls"] == 1
    assert association["rejected_estimated_cost"] == pytest.approx(0.5)
    assert association["accepted_calls"] == 1
    assert association["accepted_estimated_cost"] == pytest.approx(1.0)
    assert association["mixed_calls"] == 1
    assert association["mixed_estimated_cost"] == pytest.approx(4.0)
    assert association["unvalidated_calls"] == 2
    assert association["unvalidated_outcome"] == "unknown"
    assert association["unvalidated_estimated_cost"] == pytest.approx(2.25)
    assert association["legacy_validation_rows"] == 1
    assert association["dangling_validation_rows"] == 3
    assert association["unknown_validation_rows"] == 4
    assert association["unknown_validation_estimated_cost"] is None
    counted = (
        association["accepted_estimated_cost"]
        + association["rejected_estimated_cost"]
        + association["mixed_estimated_cost"]
        + association["unvalidated_estimated_cost"]
    )
    assert counted == pytest.approx(association["physical_estimated_cost"])
    assert (
        association["accepted_calls"]
        + association["rejected_calls"]
        + association["mixed_calls"]
        + association["unvalidated_calls"]
    ) == association["physical_calls"]

    text = "\n".join(score_quality.score_quality_prometheus(VERSION))
    assert "ai_filter_score_transport_attempts" in text
    assert "call_association" not in text
    assert 'ai_filter_score_safe_neutral_warning{window="24h",strategy_version="call-association"} 0' in text


def test_regular_snapshot_and_prometheus_skip_call_association(monkeypatch):
    database.init_db()

    def unexpected_read(*args):
        pytest.fail("Routine metrics must skip the call association query")

    monkeypatch.setattr(score_quality, "read_score_call_association", unexpected_read)
    assert "call_association" not in score_quality.score_quality_snapshot(VERSION, 24)
    score_quality.score_quality_prometheus(VERSION)


def test_empty_score_quality_association_is_zero_and_unknown():
    database.init_db()
    data = score_quality.score_quality_snapshot(VERSION, 24, include_call_association=True)
    association = data["call_association"]
    assert data["transport"] == []
    assert data["validation"] == []
    assert data["validation_status"] == "unknown"
    assert data["final"]["usable_ratio"] is None
    assert association["available"] is True
    assert association["column_present"] is True
    assert association["physical_calls"] == 0
    assert association["physical_estimated_cost"] == 0.0
    assert association["validation_rows"] == 0
    assert association["linked_calls"] == 0
    assert association["accepted_calls"] == association["rejected_calls"] == association["mixed_calls"] == 0
    assert association["accepted_estimated_cost"] == 0.0
    assert association["rejected_estimated_cost"] == 0.0
    assert association["mixed_estimated_cost"] == 0.0
    assert association["unvalidated_calls"] == 0
    assert association["unvalidated_outcome"] == "unknown"
    assert association["unvalidated_estimated_cost"] == 0.0
    assert association["legacy_validation_rows"] == 0
    assert association["dangling_validation_rows"] == 0
    assert association["unknown_validation_rows"] == 0
    assert association["unknown_validation_estimated_cost"] is None


def test_missing_call_log_column_keeps_cost_and_validation_unknown():
    database.init_db()
    with database.get_connection() as conn:
        conn.execute("DROP TABLE score_validation_logs")
        conn.execute(
            """CREATE TABLE score_validation_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp INTEGER NOT NULL,
                strategy_version TEXT NOT NULL,
                backend_name TEXT NOT NULL,
                model_name TEXT NOT NULL,
                stage TEXT NOT NULL,
                attempt TEXT NOT NULL,
                contract_valid INTEGER NOT NULL,
                source_grounded INTEGER,
                accepted INTEGER NOT NULL,
                reason TEXT NOT NULL
            )"""
        )
        call_id = _insert_call(conn, estimated_cost=3.0, success=1)
        conn.execute(
            "INSERT INTO score_validation_logs (timestamp,strategy_version,backend_name,"
            "model_name,stage,attempt,contract_valid,source_grounded,accepted,reason) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                int(time.time()), VERSION, "primary", "fixture", "stage1", "initial",
                1, 1, 1, "",
            ),
        )
        conn.commit()

    data = score_quality.score_quality_snapshot(VERSION, 24, include_call_association=True)
    association = data["call_association"]
    assert sum(row["observed"] for row in data["validation"]) == 1
    assert association["column_present"] is False
    assert association["physical_calls"] == 1
    assert association["physical_estimated_cost"] == pytest.approx(3.0)
    assert association["linked_calls"] == 0
    assert association["linked_validation_rows"] == 0
    assert association["accepted_calls"] == 0
    assert association["accepted_estimated_cost"] == 0.0
    assert association["unvalidated_calls"] == 1
    assert association["unvalidated_outcome"] == "unknown"
    assert association["unvalidated_estimated_cost"] == pytest.approx(3.0)
    assert association["legacy_validation_rows"] == 0
    assert association["dangling_validation_rows"] == 0
    assert association["unknown_validation_rows"] == 1
    assert association["unknown_validation_estimated_cost"] is None
    assert call_id > 0
