"""Link one score validation row to one physical llm_call_logs row.

Same-round fallback and format retry share request_id. These tests use local
completion stubs only. Nothing is sent to a scoring service.
"""

import json
import logging
import sqlite3
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from core.scorer import LLMBackend, Scorer
from db import database
from db.llm_budget import Reservation
from db.score_quality import (
    init_score_quality_storage,
    read_score_call_association,
    record_score_validation,
)


TITLE = "中报窗口期机构密集调研，创新药步入业绩与国际化兑现期"
SUMMARY = "机构关注创新药中报业绩与国际化兑现。"
VALID = json.dumps(
    {"score": 8.5, "tag": "创新药", "logic": "业绩与国际化进入兑现期", "sentiment": "看多"},
    ensure_ascii=False,
)
UNGROUNDED = json.dumps(
    {"score": 8.5, "tag": "AI算力", "logic": "算力需求扩张利好产业链", "sentiment": "看多"},
    ensure_ascii=False,
)


def _backend(name, responses):
    state = {"n": 0}

    def create(**kwargs):
        index = min(state["n"], len(responses) - 1)
        state["n"] += 1
        item = responses[index]
        if isinstance(item, Exception):
            raise item
        if callable(item):
            item = item(kwargs)
            if isinstance(item, Exception):
                raise item
        return SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content=item),
                finish_reason="stop",
            )],
            usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7, total_tokens=18),
            model=f"{name}-model",
        )

    backend = LLMBackend(
        name=name,
        api_key="",
        base_url=f"https://{name}.invalid/v1",
        model=f"{name}-model",
        rate_limit=0,
        max_wait_seconds=0,
    )
    backend.api_key = "test-only"
    backend.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    backend.calls = state
    return backend


def _scorer(backends):
    scorer = object.__new__(Scorer)
    scorer.backends = backends
    scorer.last_backend_name = ""
    scorer._structured_output_modes = {}
    return scorer


def _rows():
    with database.get_connection() as conn:
        calls = [
            dict(row)
            for row in conn.execute("SELECT * FROM llm_call_logs ORDER BY id")
        ]
        validation = [
            dict(row)
            for row in conn.execute("SELECT * FROM score_validation_logs ORDER BY id")
        ]
    return calls, validation


def test_format_retry_and_fallback_keep_separate_call_log_ids():
    def primary(kwargs):
        response_format = kwargs.get("response_format") or {}
        if response_format.get("type") == "json_schema":
            raise RuntimeError("response_format json_schema is not supported")
        return UNGROUNDED

    database.init_db()
    first = _backend("primary", [primary])
    second = _backend("fallback", [VALID])
    scorer = _scorer([first, second])
    result = scorer.score_stage1_with_identity(
        TITLE,
        SUMMARY,
        "跨行业 A 股产业提示词",
        {
            "scoring_strategy_version": "call-log-link",
            "llm_semantic_repair": {"enabled": True},
            "llm_score_cache": {"enabled": False},
            "llm_routing": {"stage1": ["primary", "fallback"]},
            "local_scoring": {"enabled": True, "default_score": 4.0},
        },
    )

    calls, validation = _rows()
    assert result.model_name == "fallback-model"
    assert result.values == (8.5, "创新药", "业绩与国际化进入兑现期", "📈")
    assert result.semantic_resolution == result.neutral_reason == ""
    assert first.fail_count == second.fail_count == 0
    assert first.calls["n"] == 2 and second.calls["n"] == 1
    assert [row["attempt_kind"] for row in calls] == ["initial", "initial", "fallback"]
    assert [row["format_retry"] for row in calls] == [0, 1, 0]
    assert [row["success"] for row in calls] == [0, 1, 1]
    assert len({row["request_id"] for row in calls}) == 1
    assert [row["accepted"] for row in validation] == [0, 1]
    assert [row["attempt"] for row in validation] == ["initial", "initial"]
    assert validation[0]["reason"] == "ungrounded_score_theme"
    assert [row["call_log_id"] for row in validation] == [calls[1]["id"], calls[2]["id"]]
    assert calls[0]["id"] not in {row["call_log_id"] for row in validation}


def test_unknown_call_log_id_stays_null_and_old_rows_remain():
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
                stage TEXT NOT NULL CHECK(stage IN ('score','stage1','stage2')),
                attempt TEXT NOT NULL CHECK(attempt IN ('initial','repair')),
                contract_valid INTEGER NOT NULL CHECK(contract_valid IN (0,1)),
                source_grounded INTEGER CHECK(source_grounded IN (0,1)),
                accepted INTEGER NOT NULL CHECK(accepted IN (0,1)),
                reason TEXT NOT NULL
            )"""
        )
        conn.execute(
            "INSERT INTO score_validation_logs (timestamp,strategy_version,backend_name,"
            "model_name,stage,attempt,contract_valid,source_grounded,accepted,reason) "
            "VALUES (1,'legacy','backend','model','stage1','repair',1,1,1,'')"
        )
        init_score_quality_storage(conn.cursor())
        conn.commit()
        legacy = conn.execute(
            "SELECT accepted, attempt, call_log_id FROM score_validation_logs"
        ).fetchone()
    assert tuple(legacy) == (1, "repair", None)

    record_score_validation(
        strategy_version="legacy", backend_name="backend", model_name="model",
        stage="stage1", attempt="initial", contract_valid=True,
        source_grounded=False, accepted=False, reason="ungrounded_score_theme",
        call_log_id=True,
    )
    record_score_validation(
        strategy_version="legacy", backend_name="backend", model_name="model",
        stage="stage1", attempt="initial", contract_valid=True,
        source_grounded=True, accepted=True, reason="",
        call_log_id=9,
    )
    _, validation = _rows()
    assert [(row["accepted"], row["call_log_id"]) for row in validation] == [
        (1, None),
        (0, None),
        (1, 9),
    ]


PROBE_TOKEN = "probe-token"
UNIT_COST = (11 * 1000 + 7 * 2000) / 1_000_000


def _diag_cfg():
    return {
        "scoring_strategy_version": "call-log-diag",
        "llm_semantic_repair": {"enabled": False},
        "llm_score_cache": {"enabled": False},
        "llm_routing": {"stage1": ["primary"]},
        "local_scoring": {"enabled": True, "default_score": 4.0},
        "generate_summary": False,
    }


def _budget_day():
    return int(time.time()) // 86400 * 86400


def _ledger():
    with database.get_connection() as conn:
        calls = conn.execute("SELECT COUNT(*) AS n FROM llm_call_logs").fetchone()["n"]
        stats = conn.execute(
            "SELECT api_calls_made FROM api_stats WHERE id=1"
        ).fetchone()["api_calls_made"]
        budget = [
            (row["day"], row["calls"], row["tokens"], row["cost"])
            for row in conn.execute(
                "SELECT day, calls, tokens, cost FROM llm_daily_budget ORDER BY day"
            )
        ]
    return calls, stats, budget


def _seed_budget(day):
    with database.get_connection() as conn:
        conn.execute(
            "INSERT INTO llm_daily_budget(day, calls, tokens, cost) VALUES(?, ?, ?, ?)",
            (day, 3, 10, 1.5),
        )
        conn.commit()


def _install_abort(event_sql):
    with database.get_connection() as conn:
        conn.execute(
            f"CREATE TRIGGER probe_guard {event_sql} "
            f"BEGIN SELECT RAISE(ABORT, '{PROBE_TOKEN}'); END"
        )
        conn.commit()


def _persist_warning(caplog):
    rows = [
        record for record in caplog.records
        if record.levelno == logging.WARNING
        and record.getMessage().startswith("[LLM] call logging failed ")
    ]
    assert len(rows) == 1
    message = rows[0].getMessage()
    assert PROBE_TOKEN not in message
    for sql_word in ("INSERT", "UPDATE", "SELECT"):
        assert sql_word not in message
    fields = dict(part.split("=", 1) for part in message.split() if "=" in part)
    assert set(fields) == {"stage", "error_type", "sqlite_primary", "sqlite_extended"}
    assert fields["error_type"] == "IntegrityError"
    assert fields["sqlite_primary"] == "19"
    assert fields["sqlite_extended"] == "1811"
    return fields


def _score_one_accepted():
    backend = _backend("primary", [VALID])
    result = _scorer([backend]).score_stage1_with_identity(
        TITLE, SUMMARY, "offline-probe", _diag_cfg(),
    )
    return backend, result


def test_insert_failure_rolls_back_and_score_still_returns(caplog):
    database.init_db()
    day = _budget_day()
    _seed_budget(day)
    before = _ledger()
    _install_abort("BEFORE INSERT ON llm_call_logs")
    backend, result = _score_one_accepted()
    assert backend.calls["n"] == 1
    assert result.model_name == "primary-model"
    assert result.values[0] == 8.5
    assert _ledger() == before
    _, validation = _rows()
    assert [(row["accepted"], row["call_log_id"]) for row in validation] == [(1, None)]
    assert _persist_warning(caplog)["stage"] == "insert"


def test_precommit_stats_failure_rolls_back_budget_counter_and_score(caplog):
    database.init_db()
    day = _budget_day()
    _seed_budget(day)
    before = _ledger()
    _install_abort(
        "BEFORE UPDATE ON api_stats WHEN NEW.api_calls_made <> OLD.api_calls_made"
    )
    backend, result = _score_one_accepted()
    assert backend.calls["n"] == 1
    assert result.model_name == "primary-model"
    assert result.values[0] == 8.5
    assert _ledger() == before
    _, validation = _rows()
    assert [(row["accepted"], row["call_log_id"]) for row in validation] == [(1, None)]
    assert _persist_warning(caplog)["stage"] == "stats"

    with pytest.raises(sqlite3.IntegrityError) as caught:
        database.log_llm_call(
            "stage1", "primary", "primary-model",
            total_tokens=18, estimated_cost=UNIT_COST, success=True,
            usage_status="complete", strategy_version="call-log-diag",
            budget_reservation=Reservation(day, 4, 0.01),
        )
    assert type(caught.value).__name__ == "IntegrityError"
    assert caught.value.llm_call_log_stage == "stats"
    assert _ledger() == before


def test_successful_log_commits_call_budget_and_counter_together():
    database.init_db()
    day = _budget_day()
    _seed_budget(day)
    row_id = database.log_llm_call(
        "stage1", "primary", "primary-model",
        prompt_tokens=11, completion_tokens=7, total_tokens=18,
        estimated_cost=UNIT_COST, success=True, usage_status="complete",
        strategy_version="call-log-diag", attempt_kind="initial",
        budget_reservation=Reservation(day, 4, 0.01),
    )
    calls, stats, budget = _ledger()
    assert row_id == 1
    assert calls == 1
    assert stats == 1
    assert len(budget) == 1
    assert budget[0][:3] == (day, 3, 24)
    assert budget[0][3] == pytest.approx(1.515)


def test_close_failure_reports_post_commit_without_removing_accounted_call(monkeypatch):
    database.init_db()
    get_connection = database.get_connection

    @contextmanager
    def close_fails():
        with get_connection() as conn:
            yield conn
        raise sqlite3.OperationalError(PROBE_TOKEN)

    with monkeypatch.context() as patch:
        patch.setattr(database, "get_connection", close_fails)
        with pytest.raises(sqlite3.OperationalError) as caught:
            database.log_llm_call("stage1", "primary", "primary-model")

    assert caught.value.llm_call_log_stage == "post_commit"
    calls, stats, _ = _ledger()
    assert (calls, stats) == (1, 1)


def test_format_retry_and_fallback_count_nonzero_cost_once(caplog):
    def primary(kwargs):
        response_format = kwargs.get("response_format") or {}
        if response_format.get("type") == "json_schema":
            raise RuntimeError("response_format json_schema is not supported")
        return UNGROUNDED

    database.init_db()
    first = _backend("primary", [primary])
    second = _backend("fallback", [VALID])
    price = {"input_per_million": 1000, "output_per_million": 2000}
    result = _scorer([first, second]).score_stage1_with_identity(
        TITLE, SUMMARY, "offline-probe",
        {
            "scoring_strategy_version": "call-log-diag",
            "llm_semantic_repair": {"enabled": True},
            "llm_score_cache": {"enabled": False},
            "llm_routing": {"stage1": ["primary", "fallback"]},
            "local_scoring": {"enabled": True, "default_score": 4.0},
            "llm_pricing": {"primary-model": price, "fallback-model": price},
        },
    )
    calls, validation = _rows()
    assert result.model_name == "fallback-model"
    assert first.calls["n"] == 2 and second.calls["n"] == 1
    assert [row["id"] for row in calls] == [1, 2, 3]
    assert [row["attempt_kind"] for row in calls] == ["initial", "initial", "fallback"]
    assert [row["format_retry"] for row in calls] == [0, 1, 0]
    assert [row["success"] for row in calls] == [0, 1, 1]
    assert calls[0]["estimated_cost"] == 0
    assert calls[1]["estimated_cost"] == pytest.approx(UNIT_COST)
    assert calls[2]["estimated_cost"] == pytest.approx(UNIT_COST)
    assert [row["call_log_id"] for row in validation] == [2, 3]
    assert calls[0]["id"] not in {row["call_log_id"] for row in validation}
    record_score_validation(
        strategy_version="call-log-diag", backend_name="primary", model_name="primary-model",
        stage="stage1", attempt="repair", contract_valid=True, source_grounded=False,
        accepted=False, reason="ungrounded_score_facts", call_log_id=calls[1]["id"],
    )
    with database.get_connection() as conn:
        naive = conn.execute(
            "SELECT COUNT(v.id) AS n, SUM(c.estimated_cost) AS cost "
            "FROM score_validation_logs v JOIN llm_call_logs c ON c.id = v.call_log_id"
        ).fetchone()
        once = conn.execute(
            "SELECT COUNT(*) AS n, SUM(cost) AS cost FROM ("
            "SELECT c.id, c.estimated_cost AS cost FROM llm_call_logs c "
            "JOIN score_validation_logs v ON v.call_log_id = c.id GROUP BY c.id)"
        ).fetchone()
    assert naive["n"] == 3
    assert naive["cost"] == pytest.approx(UNIT_COST * 3)
    assert once["n"] == 2
    assert once["cost"] == pytest.approx(UNIT_COST * 2)
    association = read_score_call_association(24, "call-log-diag")
    assert association["physical_calls"] == 3
    assert association["physical_estimated_cost"] == pytest.approx(UNIT_COST * 2)
    assert association["calls_with_multiple_validations"] == 1
    assert association["linked_validation_rows"] == 3
    assert association["linked_calls"] == 2
    assert association["unvalidated_calls"] == 1
    assert association["unvalidated_estimated_cost"] == 0
    assert association["cost_rule"] == "estimated_cost_once_per_physical_call"
    assert not [
        record for record in caplog.records
        if "call logging failed" in record.getMessage()
    ]
