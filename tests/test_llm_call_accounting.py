"""Durable idempotent accounting for physical LLM calls."""
import sqlite3
import time
from types import SimpleNamespace

import pytest

from core import scorer as scorer_module
from db import database, llm_budget
from services import llm_call_accounting as accounting
from tests.test_scorer import _quality_circuit_scorer, _test_backend


@pytest.fixture
def dispatch():
    database.init_db()
    backend = _test_backend("accounting")
    scorer = _quality_circuit_scorer([backend])
    hits = []
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok"), finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=8, completion_tokens=2, total_tokens=10),
        model=backend.model,
    )

    def create(**kwargs):
        hits.append(kwargs)
        return response

    backend.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )

    def call(cfg):
        return scorer._call_llm_result(backend, [{"role": "user", "content": "hello"}], 20, cfg=cfg)

    return call, hits, backend, response


def _ledger():
    with database.get_connection() as conn:
        logs = [dict(row) for row in conn.execute("SELECT * FROM llm_call_logs ORDER BY id")]
        stats = conn.execute("SELECT api_calls_made FROM api_stats WHERE id=1").fetchone()[0]
        budget = [tuple(row) for row in conn.execute(
            "SELECT day, calls, tokens, cost FROM llm_daily_budget ORDER BY day"
        )]
    return logs, stats, budget


def test_failed_log_commit_is_replayed_once_without_another_model_call(
    dispatch, monkeypatch,
):
    call, hits, backend, _response = dispatch
    cfg = {
        "cost_control": {"daily_call_limit": 5, "daily_token_limit": 1000, "daily_budget": 1},
        "llm_pricing": {backend.model: {"input_per_million": 1000, "output_per_million": 2000}},
    }
    real_log = database.log_llm_call
    failures = [True]

    def fail_once(*args, **kwargs):
        if failures[0]:
            failures[0] = False
            raise sqlite3.OperationalError("database is locked")
        return real_log(*args, **kwargs)

    monkeypatch.setattr(database.DB, "log_llm_call", fail_once)
    result = call(cfg)
    assert result.content == "ok" and len(hits) == 1
    logs, stats, budget = _ledger()
    assert logs == [] and stats == 0
    assert budget and budget[0][1] == 1
    assert accounting.overview()["result_pending"] == 1

    monkeypatch.setattr(database.DB, "log_llm_call", real_log)
    recovered = accounting.recover_with_database()
    assert recovered["logged"] == 1
    logs, stats, budget = _ledger()
    assert len(logs) == 1 and logs[0]["call_uid"] and logs[0]["total_tokens"] == 10
    assert stats == 1 and budget[0][1] == 1 and budget[0][2] == 10
    assert accounting.overview()["total"] == 0
    snapshot = (logs, stats, budget)
    assert accounting.recover_with_database()["logged"] == 0
    assert _ledger() == snapshot and len(hits) == 1


def test_commit_ack_loss_does_not_double_count_or_refund(dispatch, monkeypatch):
    call, hits, backend, _response = dispatch
    cfg = {
        "cost_control": {"daily_call_limit": 5, "daily_token_limit": 1000, "daily_budget": 1},
        "llm_pricing": {backend.model: {"input_per_million": 1000, "output_per_million": 2000}},
    }
    real_log = database.log_llm_call
    fail = [True]

    def commit_then_lose_ack(*args, **kwargs):
        row = real_log(*args, **kwargs)
        if fail[0]:
            fail[0] = False
            raise sqlite3.OperationalError("lost acknowledgement after commit")
        return row

    monkeypatch.setattr(database.DB, "log_llm_call", commit_then_lose_ack)
    call(cfg)
    logs, stats, budget = _ledger()
    assert len(logs) == 1 and stats == 1 and budget[0][1] == 1
    before = (logs, stats, budget)
    assert accounting.overview()["result_pending"] == 1

    monkeypatch.setattr(database.DB, "log_llm_call", real_log)
    recovered = accounting.recover_with_database()
    assert recovered["logged"] == 1
    assert _ledger() == before
    assert accounting.overview()["total"] == 0 and len(hits) == 1


def test_budget_reserve_local_busy_retries_then_dispatches(dispatch, monkeypatch):
    call, hits, backend, _response = dispatch
    cfg = {"cost_control": {"daily_call_limit": 2}}
    real_reserve = llm_budget.reserve
    attempts = []

    def busy_then_ok(*args, **kwargs):
        attempts.append(1)
        if len(attempts) <= 2:
            raise sqlite3.OperationalError("database is locked")
        return real_reserve(*args, **kwargs)

    monkeypatch.setattr(llm_budget, "reserve", busy_then_ok)
    monkeypatch.setattr(scorer_module, "_LOCAL_BUSY_RETRY_SECONDS", 0.5)
    monkeypatch.setattr(scorer_module, "_LOCAL_BUSY_INITIAL_DELAY", 0.001)
    result = call(cfg)
    assert result.content == "ok" and len(hits) == 1 and len(attempts) == 3
    logs, stats, budget = _ledger()
    assert len(logs) == 1 and stats == 1 and budget[0][1] == 1


def test_budget_reserve_local_busy_exhausted_does_not_dispatch(dispatch, monkeypatch):
    call, hits, _backend, _response = dispatch
    cfg = {"cost_control": {"daily_call_limit": 2}}

    def always_busy(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(llm_budget, "reserve", always_busy)
    monkeypatch.setattr(scorer_module, "_LOCAL_BUSY_RETRY_SECONDS", 0.02)
    monkeypatch.setattr(scorer_module, "_LOCAL_BUSY_INITIAL_DELAY", 0.001)
    with pytest.raises(scorer_module.LocalBusyDeferred) as caught:
        call(cfg)
    assert caught.value.retry_at >= time.time()
    assert hits == []
    logs, stats, budget = _ledger()
    assert logs == [] and stats == 0 and budget == []


def test_pre_dispatch_accounting_failure_cancels_reservation_without_call(
    dispatch, monkeypatch,
):
    call, hits, _backend, _response = dispatch
    cfg = {"cost_control": {"daily_call_limit": 2}}

    def unavailable(*_args, **_kwargs):
        raise accounting.AccountingUnavailable("synthetic unavailable")

    monkeypatch.setattr(accounting, "begin_call", unavailable)
    with pytest.raises(scorer_module.DailyBudgetBlocked):
        call(cfg)
    assert hits == []
    logs, stats, budget = _ledger()
    assert logs == [] and stats == 0
    assert budget and budget[0][1:] == (0, 0, 0.0)


def test_dispatched_marker_of_dead_process_is_retained_unknown(monkeypatch):
    database.init_db()
    hold = llm_budget.reserve(
        {"cost_control": {"daily_call_limit": 1}}, {}, None, None,
    )
    uid = accounting.begin_call(
        {"purpose": "stage1", "backend_name": "b", "model_name": "m", "request_id": "r"},
        hold,
    )
    path = accounting.directory() / f"{uid}.json"
    record = accounting._read(path)
    record["pid"] = 999999
    accounting._write(path, record)
    summary = accounting.recover_pending(now=time.time() + 1)
    assert summary["unknown"] == 1
    saved = accounting._read(path)
    assert saved["state"] == "unknown" and saved["reason"] == "dispatched_result_unknown"
    assert accounting.overview()["unknown"] == 1
    logs, stats, budget = _ledger()
    assert logs == [] and stats == 0 and budget[0][1] == 1


def test_call_uid_is_unique_and_idempotent_in_log_ledger():
    database.init_db()
    uid = "a" * 32
    first = database.log_llm_call(
        "stage1", "primary", "model", prompt_tokens=2, completion_tokens=1,
        total_tokens=3, call_uid=uid,
    )
    again = database.log_llm_call(
        "stage1", "primary", "model", prompt_tokens=2, completion_tokens=1,
        total_tokens=3, call_uid=uid,
    )
    other = database.log_llm_call(
        "stage1", "primary", "model", prompt_tokens=2, completion_tokens=1,
        total_tokens=3, call_uid="b" * 32,
    )
    assert first == again and other != first
    logs, stats, _budget = _ledger()
    assert len(logs) == 2 and stats == 2
    assert [row["call_uid"] for row in logs] == [uid, "b" * 32]


def test_replay_preserves_provider_total_and_settles_known_usage_once(dispatch, monkeypatch):
    call, hits, _, response = dispatch
    response.usage = SimpleNamespace(prompt_tokens=None, completion_tokens=300, total_tokens=42)
    response.model = "provider-resolved"
    with monkeypatch.context() as patch:
        def busy(**kwargs):
            raise sqlite3.OperationalError("database is locked")

        patch.setattr(database.DB, "log_llm_call", busy)
        call({"cost_control": {"daily_token_limit": 320}})
    assert accounting.recover_with_database()["logged"] == 1
    assert accounting.recover_with_database()["logged"] == 0
    logs, stats, budget = _ledger()
    assert len(hits) == len(logs) == stats == 1
    assert logs[0]["model_name"] == response.model
    assert logs[0]["reported_total_tokens"] == 42
    assert logs[0]["total_tokens"] == budget[0][2] == 300
