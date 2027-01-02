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


@pytest.mark.parametrize("price", [
    {},
    {"input_per_million": 2},
    {"input_per_million": 0, "output_per_million": 0},
    {"input_per_million": 1, "output_per_million": float("nan")},
])
def test_combined_limits_cannot_turn_unknown_prices_into_free_calls(dispatch, price):
    call, hits, backend, _ = dispatch
    cfg = {"cost_control": {"daily_call_limit": 3, "daily_token_limit": 1000, "daily_budget": 1},
           "llm_pricing": {backend.model: price}}
    with pytest.raises(RateLimitTimeoutException):
        call(cfg)
    assert not hits
    with database.get_connection() as conn:
        assert not conn.execute("SELECT 1 FROM llm_daily_budget").fetchone()
        assert not conn.execute("SELECT 1 FROM llm_call_logs").fetchone()


def test_empty_provider_price_does_not_inherit_an_unrelated_short_name(dispatch):
    call, hits, backend, response = dispatch
    backend.model = response.model = "provider/model"
    cfg = {"cost_control": {"daily_budget": 1},
           "llm_pricing": {"model": {"input_per_million": 1, "output_per_million": 2},
                           "provider/model": {}}}
    with pytest.raises(RateLimitTimeoutException):
        call(cfg)
    assert not hits
    del cfg["llm_pricing"]["provider/model"]
    call(cfg)
    assert len(hits) == 1


def test_declared_free_backend_still_requires_both_usage_limits(dispatch):
    call, hits, backend, _ = dispatch
    free = {"input_per_million": 0, "output_per_million": 0, "free": True}
    control = {"daily_call_limit": 1, "daily_budget": 1}
    cfg = {"cost_control": control, "llm_pricing": {backend.model: free}}
    with pytest.raises(RateLimitTimeoutException):
        call(cfg)
    control["daily_token_limit"] = 1000
    call(cfg)
    with pytest.raises(RateLimitTimeoutException):
        call(cfg)
    assert len(hits) == 1
    with database.get_connection() as conn:
        assert tuple(conn.execute("SELECT calls,tokens,cost FROM llm_daily_budget").fetchone()) == (1, 10, 0)


def test_incomplete_response_price_cannot_refund_reserved_money(dispatch):
    call, hits, backend, response = dispatch
    response.model = "unexpected-provider-model"
    cfg = {"cost_control": {"daily_call_limit": 20, "daily_token_limit": 5000, "daily_budget": 1},
           "llm_pricing": {backend.model: {"input_per_million": 1000, "output_per_million": 1000},
                           response.model: {"input_per_million": 1}}}
    call(cfg)
    assert len(hits) == 1
    with database.get_connection() as conn:
        calls, tokens, charged = conn.execute("SELECT calls,tokens,cost FROM llm_daily_budget").fetchone()
        estimate, verified = conn.execute("SELECT estimated_cost,cost_verified FROM llm_call_logs").fetchone()
        assert (calls, tokens, verified) == (1, 10, 0)
        assert 0 < estimate < 0.001
        assert charged >= 0.020  # The original output reservation alone covers 20 tokens.


@pytest.mark.parametrize("legacy", [False, True])
def test_new_money_limit_does_not_bootstrap_unknown_costs_as_zero(dispatch, monkeypatch, legacy):
    call, hits, backend, _ = dispatch
    call({})
    with database.get_connection() as conn:
        if legacy:
            conn.execute("UPDATE llm_call_logs SET cost_verified=NULL, estimated_cost=0, budget_day=timestamp/86400*86400")
            conn.commit()
        assert not conn.execute("SELECT 1 FROM llm_daily_budget").fetchone()
    cfg = {"cost_control": {"daily_budget": 50, "daily_call_limit": 100, "daily_token_limit": 10000},
           "llm_pricing": {backend.model: {"input_per_million": 1, "output_per_million": 2}}}
    with pytest.raises(RateLimitTimeoutException):
        call(cfg)
    assert len(hits) == 1
    next_day = llm_budget.time.time() + 86400
    monkeypatch.setattr(llm_budget.time, "time", lambda: next_day)
    call(cfg)
    assert len(hits) == 2


def test_verified_midday_costs_and_held_uncertain_responses_remain_accounted(dispatch):
    call, hits, backend, response = dispatch
    prices = {backend.model: {"input_per_million": 3, "output_per_million": 6}}
    call({"llm_pricing": prices})
    cfg = {"cost_control": {"daily_budget": 2, "daily_token_limit": 10000}, "llm_pricing": prices}
    response.usage = None
    call(cfg)
    call(cfg)
    with database.get_connection() as conn:
        calls, tokens, cost = conn.execute("SELECT calls,tokens,cost FROM llm_daily_budget").fetchone()
        assert len(hits) == calls == 3
        assert tokens > 10 + 2 * 20
        assert cost > (8 * 3 + 2 * 6 + 2 * 20 * 6) / 1_000_000


@pytest.mark.parametrize(("first", "second"), [
    ("daily_call_limit", "daily_token_limit"),
    ("daily_call_limit", "daily_budget"),
    ("daily_token_limit", "daily_budget"),
    ("daily_budget", "daily_call_limit"),
])
def test_unsettled_reservation_cannot_change_limit_types_before_rollover(first, second, monkeypatch):
    database.init_db()
    monkeypatch.setattr(llm_budget.time, "time", lambda: 172800)
    request = {"model": "sample"}

    def reserve(key, value=1000):
        return llm_budget.reserve({"cost_control": {key: value}}, request, 10, lambda *_: 1.0)

    assert reserve(first).day == 172800
    assert reserve(first, 1200).day == 172800
    with pytest.raises(llm_budget.BudgetUnavailable, match="dimensions changed") as caught:
        reserve(second)
    assert caught.value.retry_at == 259200
    with database.get_connection() as conn:
        assert not conn.execute("SELECT 1 FROM llm_call_logs").fetchone()
        assert conn.execute("SELECT calls FROM llm_daily_budget").fetchone()[0] == 2
    monkeypatch.setattr(llm_budget.time, "time", lambda: 259200)
    assert reserve(second).day == 259200


def test_old_daily_ledger_migration_preserves_balances_and_only_proves_call_count(dispatch):
    call, hits, backend, _ = dispatch
    day = int(llm_budget.time.time()) // 86400 * 86400
    with database.get_connection() as conn:
        conn.execute("DROP TABLE llm_daily_budget")
        conn.execute("CREATE TABLE llm_daily_budget (day INTEGER PRIMARY KEY, calls INTEGER NOT NULL, "
                     "tokens INTEGER NOT NULL, cost REAL NOT NULL)")
        conn.execute("INSERT INTO llm_daily_budget VALUES(?,2,42,0.5)", (day,))
        conn.commit()
    database.init_db()
    cfg = {"llm_pricing": {backend.model: {"input_per_million": 1, "output_per_million": 2}}}
    for key in ("daily_token_limit", "daily_budget"):
        with pytest.raises(RateLimitTimeoutException):
            call({**cfg, "cost_control": {key: 10000}})
    assert not hits
    with database.get_connection() as conn:
        assert tuple(conn.execute("SELECT * FROM llm_daily_budget").fetchone()) == (day, 2, 42, 0.5, None)
    call({"cost_control": {"daily_call_limit": 3}})
    assert len(hits) == 1
    with database.get_connection() as conn:
        row = conn.execute("SELECT calls,limit_dimensions FROM llm_daily_budget").fetchone()
        assert tuple(row) == (3, "calls")


def test_unknown_unreserved_call_after_limit_activation_cannot_bypass_the_ledger(dispatch):
    call, hits, backend, _ = dispatch
    cfg = {"cost_control": {"daily_budget": 100},
           "llm_pricing": {backend.model: {"input_per_million": 1, "output_per_million": 2}}}
    call(cfg)
    call({})
    with pytest.raises(RateLimitTimeoutException):
        call(cfg)
    assert len(hits) == 2


def test_new_token_limit_requires_prior_unreserved_usage_to_be_complete(dispatch):
    call, hits, _, response = dispatch
    response.usage = None
    call({})
    with pytest.raises(RateLimitTimeoutException):
        call({"cost_control": {"daily_token_limit": 10000}})
    # Counting calls alone needs no token inference.
    call({"cost_control": {"daily_call_limit": 2}})
    assert len(hits) == 2


@pytest.mark.parametrize("output", [None, True, 0, -1, 1.5])
def test_nonpositive_or_noninteger_output_caps_are_not_enforceable(output):
    database.init_db()
    with pytest.raises(llm_budget.BudgetUnavailable, match="output cap"):
        llm_budget.reserve({"cost_control": {"daily_token_limit": 1000}},
                           {"model": "sample"}, output, lambda *_: 0.0)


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


def test_warn_threshold_logs_once_when_daily_limit_crossed(dispatch, caplog):
    call, hits, *_ = dispatch
    cfg = {"cost_control": {"daily_call_limit": 5, "warn_threshold": 0.8}}
    with caplog.at_level("WARNING", logger="db.llm_budget"):
        for _ in range(3):
            call(cfg)
        assert not [r for r in caplog.records if "budget warning" in r.getMessage()]
        call(cfg)
        assert len([r for r in caplog.records if "budget warning" in r.getMessage()]) == 1
        call(cfg)
        assert len([r for r in caplog.records if "budget warning" in r.getMessage()]) == 1
    assert len(hits) == 5


def test_warn_threshold_warns_when_enabled_midday_above_threshold(dispatch, caplog):
    call, hits, *_ = dispatch
    for _ in range(4):
        call({})
    cfg = {"cost_control": {"daily_call_limit": 5, "warn_threshold": 0.8}}
    with caplog.at_level("WARNING", logger="db.llm_budget"):
        call(cfg)
    assert len(hits) == 5
    assert len([r for r in caplog.records if "budget warning" in r.getMessage()]) == 1


def test_invalid_warn_threshold_is_rejected():
    with pytest.raises(llm_budget.BudgetUnavailable):
        llm_budget.limits({"cost_control": {"daily_call_limit": 5, "warn_threshold": 1.5}})
    assert llm_budget.status(
        {"cost_control": {"daily_call_limit": 5, "warn_threshold": "0.8"}}
    ) == "invalid"


@pytest.mark.parametrize("legacy_budget_day", [True, False])
def test_contradictory_same_day_history_pauses_admission(dispatch, legacy_budget_day):
    call, hits, backend, _ = dispatch
    now = int(llm_budget.time.time())
    day = now // 86400 * 86400
    with database.get_connection() as conn:
        conn.execute(
            "INSERT INTO llm_call_logs(timestamp,purpose,backend_name,model_name,"
            "prompt_tokens,completion_tokens,total_tokens,budget_day,usage_status) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (now, "score", backend.name, backend.model, 100, 200, 0,
             day if legacy_budget_day else None, "complete"),
        )
        conn.commit()
    cfg = {"cost_control": {"daily_token_limit": 320, "daily_call_limit": 10}}
    with pytest.raises(RateLimitTimeoutException):
        call(cfg)
    assert hits == []


@pytest.mark.parametrize(("prompt", "completion", "total"), [(300, 0, 0), (0, 300, 42)])
def test_legacy_partial_usage_above_settled_reservation_blocks_dispatch(
    dispatch, prompt, completion, total, monkeypatch,
):
    call, hits, backend, _ = dispatch
    day = 10 * 86400
    monkeypatch.setattr(llm_budget.time, "time", lambda: day + 1)
    cfg = {"cost_control": {"daily_token_limit": 320, "daily_call_limit": 10}}
    with database.get_connection() as conn:
        conn.execute(
            "INSERT INTO llm_daily_budget(day,calls,tokens,cost,limit_dimensions) VALUES(?,1,151,0,'calls,tokens')",
            (day,),
        )
        conn.execute(
            "INSERT INTO llm_call_logs(timestamp,purpose,backend_name,model_name,"
            "prompt_tokens,completion_tokens,total_tokens,budget_day,usage_status,cost_verified) "
            "VALUES(?,?,?,?,?,?,?,?,'partial',0)",
            (day, "score", backend.name, backend.model, prompt, completion, total, day),
        )
        conn.commit()
    with pytest.raises(RateLimitTimeoutException):
        call(cfg)
    assert not hits
    day += 86400
    call(cfg)
    assert len(hits) == 1


def test_current_partial_usage_with_covered_components_allows_funded_call(dispatch):
    call, hits, _, response = dispatch
    cfg = {"cost_control": {"daily_token_limit": 600, "daily_call_limit": 10}}
    response.usage = SimpleNamespace(prompt_tokens=300, completion_tokens=None, total_tokens=None)
    call(cfg)
    call(cfg)
    assert len(hits) == 2


@pytest.mark.parametrize("summary,review", [
    (True, 1), (0, .8), (.7, .6), (.5, 1.1), ("0.4", 1), (.4, float("nan")),
])
def test_invalid_reserves_fail_closed(summary, review):
    cfg = {"cost_control": {"daily_call_limit": 10, "summary_until_ratio": summary,
                            "review_until_ratio": review}}
    assert llm_budget.status(cfg) == "invalid"


def test_primary_capacity_released_over_last_eight_hours(dispatch, monkeypatch):
    call, hits, backend, _ = dispatch
    start = int(llm_budget.time.time()) // 86400 * 86400
    monkeypatch.setattr(llm_budget.time, "time", lambda: start + 15 * 3600)
    cfg = {"cost_control": {"daily_call_limit": 10, "summary_until_ratio": .6,
                            "review_until_ratio": .8}, "generate_summary": True}
    scorer = _quality_circuit_scorer([backend])
    for _ in range(6):
        call(cfg)
    assert scorer.summarize("Title", "content " * 32, cfg) == ""
    assert len(hits) == 6 and backend.fail_count == 0
    # Optional review still has two calls. A second stage without a
    # usable first decision must be treated as primary.
    from core.scorer import review_budget_scope

    def review():
        scorer._call_llm_result(backend, [], 20, cfg=cfg, purpose="stage2")

    with review_budget_scope(True):
        review()
        review()
        with pytest.raises(llm_budget.OptionalBudgetHeld):
            review()
    assert len(hits) == 8
    monkeypatch.setattr(llm_budget.time, "time", lambda: start + 20 * 3600)
    with review_budget_scope(True):
        review()
        with pytest.raises(llm_budget.OptionalBudgetHeld):
            review()
    review()
    assert len(hits) == 10
    with pytest.raises(RateLimitTimeoutException):
        call(cfg)
    monkeypatch.setattr(llm_budget.time, "time", lambda: start + 86400)
    with review_budget_scope(True):
        review()
    assert len(hits) == 11


def test_review_reserve_is_atomic_and_does_not_charge_skipped_calls(dispatch, monkeypatch):
    start = int(llm_budget.time.time()) // 86400 * 86400
    monkeypatch.setattr(llm_budget.time, "time", lambda: start + 60)
    cfg = {"cost_control": {"daily_token_limit": 1000, "summary_until_ratio": .5,
                            "review_until_ratio": .8}}
    request = {"model": "a"}

    def reserve(_):
        try:
            return llm_budget.reserve(cfg, request, 200, lambda *_: 1, optional="review")
        except llm_budget.OptionalBudgetHeld:
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        allowed = [hold for hold in pool.map(reserve, range(7)) if hold]
    assert len(allowed) == 3
    with database.get_connection() as conn:
        assert tuple(conn.execute("SELECT calls,tokens FROM llm_daily_budget").fetchone()) == (
            3, sum(r.tokens for r in allowed),
        )
    assert llm_budget.reserve(cfg, request, 200, lambda *_: 1)
    with pytest.raises(llm_budget.BudgetUnavailable, match="exhausted"):
        llm_budget.reserve(cfg, request, 200, lambda *_: 1)


def test_review_policy_changes_strategy_identity():
    from core.config import _strategy_fingerprint

    base = _strategy_fingerprint({})
    assert _strategy_fingerprint({"cost_control": {"review_until_ratio": 1}}) == base
    assert _strategy_fingerprint({"cost_control": {"review_until_ratio": .8}}) != base
