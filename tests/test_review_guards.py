"""Release regression checks using synthetic calendar, model and ledger data."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from core.config import _strategy_fingerprint
from core.scorer import LLMCallResult, Scorer
from db import database
from db.integration_outbox import is_exportable_score_path
from ops.ai_filter_ops_check import check_trading_calendar
from scoring_provenance import NON_SUBSTANTIVE_SCORE_PATHS, is_recognized_score_path


def test_default_irrelevance_policy_changes_the_scoring_contract():
    assert _strategy_fingerprint({"irrelevance_policy": {"default_floor": 4.0}}) != (
        _strategy_fingerprint({"irrelevance_policy": {"default_floor": 6.5}})
    )


@pytest.mark.parametrize("path", ["insufficient_input", "stage2_insufficient_input",
                                  "market_flash_rule", "stage2_market_flash_rule"])
def test_historical_verdicts_stay_visible_without_quant_export(path):
    assert is_recognized_score_path(path)
    assert not is_exportable_score_path(path)
    assert (path in NON_SUBSTANTIVE_SCORE_PATHS) == path.endswith("insufficient_input")


def test_input_sentinel_cannot_be_used_as_a_real_score():
    fields = dict(score_path="insufficient_input", tag="信息不足", logic="缺少可核对的内容",
                  direction="中性", score_confidence=0, field_prefix="fixture")
    database._validate_safe_neutral_fields(score=0, **fields)
    with pytest.raises(ValueError, match="insufficient-input"):
        database._validate_safe_neutral_fields(score=7, **fields)


def test_provisional_calendar_has_an_explicit_warning_and_preserves_year_boundary():
    now = datetime(2026, 12, 12, 8, tzinfo=ZoneInfo("Asia/Shanghai"))
    check = check_trading_calendar(None, int(now.timestamp()))
    assert check.ok and check.warning and "provisional" in check.detail
    assert [database._trading_day_after("2026-12-31", n) for n in (1, 3, 5, 20)] == [
        "2027-01-04", "2027-01-06", "2027-01-08", "2027-01-29",
    ]
    with pytest.raises(ValueError):
        database._is_trading_day_local("2028-01-03")


@pytest.mark.parametrize("rates,known", [
    ({}, False),
    ({"input_per_million": 1}, False),
    ({"input_per_million": 0, "output_per_million": 0}, False),
    ({"input_per_million": 0, "output_per_million": 0, "free": True}, True),
    ({"input_per_million": 0, "output_per_million": 2}, True),
    ({"input_per_million": "NaN", "output_per_million": 2}, False),
])
def test_prices_are_distinct_from_placeholder_zeroes(rates, known):
    scorer = Scorer()
    cfg = {"llm_pricing": {"id": rates}}
    usage = {"prompt_tokens": 2, "completion_tokens": 1}
    result = LLMCallResult("", usage, "test/id", 0, "test", usage_status="complete")
    scorer._record_cost(result, cfg)
    assert result.estimated_cost == scorer._estimate_cost(result.model, usage, cfg)
    assert result.estimated_cost >= 0
    assert result.cost_known is known
    result.usage_status = "partial"
    scorer._record_cost(result, cfg)
    assert not result.cost_known


def test_priced_costs_exclude_legacy_unknown_and_partial_usage():
    database.init_db()
    database.log_llm_call("score", "test", "model", estimated_cost=9.5)
    database.log_llm_call("score", "test", "model", estimated_cost=2, usage_status="partial", cost_known=True)
    database.log_llm_call("score", "test", "model", estimated_cost=0.25, usage_status="complete", cost_known=True)
    stats = database.get_llm_cost_stats(all_strategies=True)
    assert stats["known_cost_calls"] == 1
    assert stats["unknown_cost_calls"] == 2
    assert stats["known_estimated_cost"] == 0.25
    assert stats["estimated_cost"] == 11.75
