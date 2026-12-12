"""Whole-result checks, including the fixed cutoff and exact-close admission.

The generic theme label is deliberately unmapped. Result-day adjustment
changes uncertainty for repeated observations, preserving the call sequence.
"""

from copy import deepcopy
from datetime import date, datetime, timedelta
import hashlib
import json
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest

from services import backtest


_TZ = ZoneInfo("Asia/Shanghai")
_NOW = int(datetime(2026, 9, 10, 8, tzinfo=_TZ).timestamp())
_GOLDEN = {
    "snapshot": "e73a8ccaf64710c25f770f803949a1967172a59d4546979e59893e384fcaf85e",
    "two_tuple": "fc09dc238d2f9b919f5f606d8b3ca38740124a0b72abd25d60d3933a9f7172ae",
    "exploratory_zero": "b9bfb7aad9f7631dc93206a64262eeafc1b2a5bb86e4589bf6686aaa8ba390da",
    "exploratory_threshold": "6040bd8423211e48aa215bb6d8cdd47d03f2e6b79cf5d09f41de927f8e1aeb23",
    "legacy": "06a8ad6bd4b00b8060aba546121a6bc306a75b6fce4a46dd2c76b8559848c16a",
    "empty": "a8d6bdfb489206fb773e1f6d02feacae455b5bec0b10d7a99a835c9f2f767326",
}


def _article(number, score, day, *, symbol="sz399006", direction="看多"):
    timestamp = int(datetime(2026, 9, day, 10, tzinfo=_TZ).timestamp())
    return {
        "link": f"fixture:{number}", "title": f"frozen news {number}",
        "event_id": str(UUID(int=number)), "score": score,
        "created_at": timestamp, "available_at": timestamp,
        "direction": direction, "tag": "主题", "mapped_theme": "主题",
        "backtest_symbol": symbol, "strategy_version": "strategy:exact",
        "mapping_version": "mapping:exact", "score_confidence": 0.6,
        "_signal_snapshot": True, "selected": True,
    }


def _fixture_inputs(case):
    articles = [
        _article(1, 9.2, 1),
        _article(2, 8.2, 2, symbol=None),
        _article(3, 7.2, 3, direction="中性"),
        _article(4, 11.0, 3),
        _article(5, -1.0, 3),
    ]
    articles.append({**articles[0], "link": "fixture:duplicate",
                     "available_at": articles[0]["available_at"] + 30})
    if case == "empty":
        articles = []
    history = {
        "data_source": "legacy_news_cache" if case == "legacy" else "signal_snapshots",
        "count": len(articles), "ledger_revision_count": 23, "ledger_count": 20,
        "collection_started_at": _NOW - 120 * 86400,
        "first_available_at": _NOW - 10 * 86400,
        "cohort_history": {
            "current_scored_signals": 8, "current_selected_signals": 6,
            "current_unselected_signals": 2, "current_selected_signal_days": 3,
            "archived_selected_signals": 12, "version_count": 2,
            "current_strategy_version": "strategy:exact",
            "current_mapping_version": "mapping:exact",
        },
    }
    return articles, [_article(6, 4.2, 4)], history


def _install_fixture(monkeypatch, case, inputs, calls):
    def record(name, result):
        def callback(*args, **kwargs):
            calls.append([name, deepcopy(args), deepcopy(kwargs)])
            return result
        return callback

    def clock():
        calls.append(["clock"])
        return _NOW

    def price(symbol, from_date, horizon=0):
        calls.append(["price", symbol, from_date, horizon])
        if from_date == "2026-09-02" and horizon == 1:
            return None
        target = date.fromisoformat(from_date) + timedelta(days=horizon)
        if horizon == 2 and symbol == "sz399006":
            target += timedelta(days=1)
        change = 0.5 if symbol == "sh000001" else -2.0 - horizon
        return {"trade_date": target.isoformat(), "change_amt": change,
                "close_price": 100.0,
                "ts": int(datetime.combine(target, datetime.min.time(), _TZ)
                          .replace(hour=15).timestamp()),
                "change_pct": change, "revision_id": "frozen-price"}

    def fail_database(*_args, **_kwargs):
        raise AssertionError("orchestration must not open a new database connection")

    cfg = {"scoring_strategy_version": "strategy:exact"}
    loaded = (inputs[0], inputs[2]) if case == "two_tuple" else inputs
    monkeypatch.setattr(backtest.time, "time", clock)
    monkeypatch.setattr(backtest, "load_config", record("config", cfg))
    monkeypatch.setattr(backtest, "resolve_scoring_contract", record("contract", cfg))
    monkeypatch.setattr(backtest, "get_mapping_version", record("mapping", "mapping:exact"))
    monkeypatch.setattr(backtest, "_load_backtest_samples", record("samples", loaded))
    monkeypatch.setattr(backtest, "dedupe_articles", lambda rows: list(rows))
    monkeypatch.setattr(backtest, "_same_day_snapshot", price)
    monkeypatch.setattr(backtest, "_future_snapshot", price)
    price.cache_clear = lambda: calls.append(["cache_clear"])
    monkeypatch.setattr(backtest, "_trading_day_after", lambda day, n: (
        date.fromisoformat(day) + timedelta(days=n)).isoformat())
    monkeypatch.setattr(backtest, "_is_t0_evaluable", lambda _timestamp: True)
    control = {"ready_for_tuning": False, "status": "settling",
               "unselected": {"recorded_signals": 2, "deduped_signals": 1,
                              "t1_settled_event_results": 0}}
    monkeypatch.setattr(backtest, "_settle_score_control_cohort", record("control", control))
    monkeypatch.setattr(backtest, "_theme_future_win_rate", record(
        "themes", {"主题": {"gross_return": -3.0, "missing": None}}))
    preview = None if case == "empty" else {"status": "preview", "count": 3}
    monkeypatch.setattr(backtest, "load_bridge_preview", record("bridge", preview))
    monkeypatch.setattr("db.database.get_connection", fail_database)
    monkeypatch.setattr("db.database.get_read_only_connection", fail_database)


@pytest.mark.parametrize("case", tuple(_GOLDEN))
def test_run_score_backtest_complete_result_and_side_effect_order(monkeypatch, case):
    inputs = _fixture_inputs(case)
    before = deepcopy(inputs)
    calls = []
    _install_fixture(monkeypatch, case, inputs, calls)
    min_score = {"exploratory_zero": 0.0, "exploratory_threshold": 8.0}.get(case)

    result = backtest.run_score_backtest(days=90, min_score=min_score)

    payload = json.dumps({"result": result, "calls": calls}, sort_keys=True,
                         ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    assert hashlib.sha256(payload.encode()).hexdigest() == _GOLDEN[case]
    assert inputs == before
    assert result["strategy_version"] == "strategy:exact"
    assert result["mapping_version"] == "mapping:exact"
    assert result["cohort_history"]["archived_selected_signals"] == 12
    assert result["optimization"]["auto_apply"] is False
    assert result["theme_unknown_samples"] == result["deduped_samples"]
    assert result["theme_mapping_coverage"] == 0
    for call in calls:
        if call[0] in {"control", "themes"}:
            assert call[2]["evaluation_at"] == _NOW
    if case != "empty":
        loss_bucket = result["buckets"][0]
        assert loss_bucket["t1_avg_signal_return_pct"] == -3.0
        assert loss_bucket["clustered_t2_signal_return_samples"] == 0
        assert loss_bucket["clustered_t2_avg_signal_return_pct"] is None
        assert loss_bucket["asset_t2_direction_samples"] == 0
        assert loss_bucket["t2_signal_return_samples"] == 0
        assert loss_bucket["t2_excess_return_samples"] == 0
        assert loss_bucket["t2_avg_signal_return_pct"] is None
        assert result["buckets"][1]["asset_t1_direction_samples"] == 0
        assert result["invalid_score_samples"] == 2


def test_missing_mapping_contract_stops_before_loading_samples(monkeypatch):
    calls = []
    _install_fixture(monkeypatch, "empty", _fixture_inputs("empty"), calls)
    monkeypatch.setattr(backtest, "get_mapping_version", lambda: "  ")
    with pytest.raises(RuntimeError, match="mapping contract unavailable"):
        backtest.run_score_backtest()
    assert not any(call[0] == "samples" for call in calls)
    assert [call[0] for call in calls] == [
        "clock", "cache_clear", "cache_clear", "config", "contract",
    ]
