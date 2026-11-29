from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from core.scorer import IncompleteCompletion, RateLimitTimeoutException
from db import database, llm_budget
from tests.test_scorer import _quality_circuit_scorer, _test_backend


@pytest.fixture
def dispatch():
    database.init_db()
    backend = _test_backend("budget")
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

    backend.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    def call(cfg):
        return scorer._call_llm_result(backend, [{"role": "user", "content": "hello"}], 20, cfg=cfg)

    return call, hits, backend, response


def test_parallel_workers_share_atomic_call_limit(dispatch):
    call, hits, *_ = dispatch
    cfg = {"cost_control": {"daily_call_limit": 2}}

    def invoke(_):
        try:
            call(cfg)
            return True
        except RateLimitTimeoutException:
            return False

    with ThreadPoolExecutor(max_workers=6) as pool:
        assert sum(pool.map(invoke, range(6))) == 2
    assert len(hits) == 2
    assert database.get_llm_cost_stats(cfg=cfg, all_strategies=True)["calls"] == 2


def test_unknown_usage_keeps_charge_and_complete_usage_settles(dispatch):
    call, hits, _, response = dispatch
    cfg = {"cost_control": {"daily_call_limit": 5, "daily_token_limit": 1000}}
    call(cfg)
    with database.get_connection() as conn:
        assert tuple(conn.execute("SELECT calls,tokens FROM llm_daily_budget").fetchone()) == (1, 10)
    response.usage = None
    call(cfg)
    with database.get_connection() as conn:
        calls, charged = conn.execute("SELECT calls,tokens FROM llm_daily_budget").fetchone()
    assert calls == 2 and charged > 30
    cfg["cost_control"]["daily_token_limit"] = charged + 1
    with pytest.raises(RateLimitTimeoutException):
        call(cfg)
    assert len(hits) == 2


def test_midday_enable_reads_existing_attempts_and_day_rolls_over(dispatch, monkeypatch):
    call, hits, *_ = dispatch
    call({})
    cfg = {"cost_control": {"daily_call_limit": 1}}
    with pytest.raises(RateLimitTimeoutException):
        call(cfg)
    next_day = llm_budget.time.time() + 86400
    monkeypatch.setattr(llm_budget.time, "time", lambda: next_day)
    call(cfg)
    assert len(hits) == 2


def test_price_and_backend_output_cap_are_checked_before_dispatch(dispatch):
    call, hits, backend, _ = dispatch
    cfg = {"cost_control": {"daily_budget": 0.001}, "llm_pricing": {
        backend.model: {"input_per_million": 1_000_000, "output_per_million": 10},
    }}
    with pytest.raises(RateLimitTimeoutException):
        call(cfg)
    cfg["llm_pricing"] = {}
    with pytest.raises(RateLimitTimeoutException):
        call(cfg)
    cfg["cost_control"].update(daily_token_limit=1000, daily_call_limit=5)
    backend.supports_max_tokens = False
    with pytest.raises(RateLimitTimeoutException):
        call(cfg)
    assert hits == []


@pytest.mark.parametrize("finish", ["length", "content_filter"])
def test_incomplete_completion_records_usage_and_bounded_error_label(dispatch, finish):
    call, hits, _, response = dispatch
    response.choices = [SimpleNamespace(message=None, finish_reason=finish)]
    with pytest.raises(IncompleteCompletion):
        call({"cost_control": {"daily_call_limit": 1}})
    with database.get_connection() as conn:
        row = conn.execute("SELECT error_type,total_tokens,success FROM llm_call_logs").fetchone()
    assert tuple(row) == ("finish_" + finish, 10, 1)
    assert len(hits) == 1


def test_prior_day_completion_is_not_counted_twice_in_next_day_budget(monkeypatch):
    database.init_db()
    now = [10 * 86400 - 1]
    monkeypatch.setattr(llm_budget.time, "time", lambda: now[0])
    cfg = {"cost_control": {"daily_call_limit": 1}}
    hold = llm_budget.reserve(cfg, {}, None, None)
    now[0] += 2
    database.log_llm_call("stage1", "b", "m", usage_status="complete", budget_reservation=hold)
    today = llm_budget.reserve(cfg, {}, None, None)
    assert today.day - hold.day == 86400
    with pytest.raises(llm_budget.BudgetUnavailable):
        llm_budget.reserve(cfg, {}, None, None)


def test_invalid_limit_blocks_only_dispatch_and_preserves_dashboard(dispatch):
    from tests.test_llm_usage_dashboard_note import _render_cost_card

    call, hits, *_ = dispatch
    call({})
    bad = {"cost_control": {"daily_token_limit": "1000"}}
    with pytest.raises(RateLimitTimeoutException):
        call(bad)
    stats = database.get_llm_cost_stats(cfg=bad, all_strategies=True)
    assert len(hits) == stats["calls"] == 1 and stats["budget_status"] == "invalid"
    assert "配置无效，已暂停派发" in _render_cost_card(stats)
