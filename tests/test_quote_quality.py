"""Zero bars must not become evidence of a tradable opening price."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from core.quote_quality import checked_tradability, tradable_open
from services.event_radar_query import _tradability_for_symbol


SYMBOL = "sz002202"
DAY = "2026-07-10"
CLOSE_AT = int(datetime(2026, 7, 10, 15, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())


def _placeholder():
    return {
        "symbol": SYMBOL, "trade_date": DAY, "ts": CLOSE_AT,
        "open_price": 0, "high_price": 0, "low_price": 0, "volume": 0, "amount": 0,
        "prev_close": 10, "close_price": 10, "change_amt": 0, "change_pct": 0,
        "tradability_state": "trading_ohlc", "suspension_state": "trading",
        "limit_state": "not_at_limit",
    }


def _radar(database, read_at):
    with database.get_connection() as conn:
        return _tradability_for_symbol(
            conn, symbol=SYMBOL, signal_available_at=CLOSE_AT - 23 * 3600, read_at=read_at,
        )


@pytest.mark.parametrize("opening", [0, "0.00", -1, None, True, "nan", "inf", "not-a-price"])
def test_open_requires_positive_finite_price(opening):
    quote = {**_placeholder(), "open_price": opening, "tradability_state": "limit_price_close"}
    checked = checked_tradability(quote)
    assert checked["tradability_state"] == "missing_open"
    assert checked["suspension_state"] == checked["limit_state"] == "unknown"
    assert checked["open_price"] == opening
    assert tradable_open(checked) is None


def test_suspension_blocks_even_a_populated_open():
    checked = checked_tradability({**_placeholder(), "open_price": 10, "suspension_state": "suspended"})
    assert checked["tradability_state"] == "suspended"
    assert checked["limit_state"] == "not_applicable"
    assert tradable_open(checked) is None


def test_repair_appends_once_and_historical_reads_do_not_look_ahead(database, monkeypatch):
    clock = [CLOSE_AT + 5]
    monkeypatch.setattr(database.time, "time", lambda: clock[0])
    quote = _placeholder()
    with monkeypatch.context() as old:
        # Reproduce a pre-fix immutable revision via the normal writer.
        old.setattr(database, "checked_tradability", lambda row: row)
        database.store_future_prices([quote])
    original = database.get_future_price(SYMBOL, DAY)
    assert original["tradability_state"] == "trading_ohlc"
    clock[0] += 60
    database.store_future_prices([quote])
    repaired = database.get_future_price(SYMBOL, DAY)
    assert repaired["revision_id"] != original["revision_id"]
    assert repaired["ts"] == original["ts"] == CLOSE_AT
    assert repaired["close_price"] == repaired["prev_close"] == 10
    assert repaired["open_price"] == 0
    assert repaired["tradability_state"] == "missing_open"
    assert repaired["suspension_state"] == repaired["limit_state"] == "unknown"
    assert quote == _placeholder()
    clock[0] += 60
    database.store_future_prices([quote])
    assert database.get_future_price(SYMBOL, DAY) == repaired
    with database.get_connection() as conn:
        rows = conn.execute(
            "SELECT revision_id, tradability_state FROM future_price_revisions ORDER BY recorded_at"
        ).fetchall()
        assert [tuple(row) for row in rows] == [
            (original["revision_id"], "trading_ohlc"), (repaired["revision_id"], "missing_open"),
        ]
    clock[0] += 60
    confirmed = {
        **quote, "suspension_state": "suspended", "tradability_state": "suspended",
        "limit_state": "not_applicable",
    }
    database.store_future_prices([confirmed])
    for at in (CLOSE_AT + 5, CLOSE_AT + 65):
        result = _radar(database, at)
        assert result["tradable_baseline_price"] is None
        assert result["tradability_status"] == "missing_open"
        assert result["suspension_status"] == result["limit_status"] == "unknown"
    assert _radar(database, clock[0])["tradability_status"] == "suspended"


@pytest.mark.parametrize("confirmed", ["trading_ohlc", "suspended"])
def test_old_zero_bar_cannot_undo_verified_same_time_correction(database, monkeypatch, confirmed):
    quote = _placeholder()
    if confirmed == "suspended":
        facts = {"suspension_state": "suspended", "tradability_state": confirmed, "limit_state": "not_applicable"}
    else:
        facts = {"open_price": 10.0, "high_price": 10.0, "low_price": 10.0, "volume": 500, "amount": 5000}
    clock = [CLOSE_AT + 5]
    monkeypatch.setattr(database.time, "time", lambda: clock[0])
    database.store_future_prices([{**quote, **facts}])
    original = database.get_future_price(SYMBOL, DAY)
    clock[0] += 60
    database.store_future_prices([quote])
    assert database.get_future_price(SYMBOL, DAY) == original
    assert _radar(database, clock[0])["tradability_status"] == confirmed
    # A later source observation can still supersede it. A stale delayed
    # delivery must not win merely because it was recorded most recently.
    database.store_future_prices([{**quote, "ts": CLOSE_AT + 180}])
    assert _radar(database, clock[0])["tradability_status"] == confirmed
    clock[0] += 180
    database.store_future_prices([{**quote, **facts, "ts": CLOSE_AT + 30}])
    assert _radar(database, clock[0])["tradability_status"] == "missing_open"
    assert database.get_future_price(SYMBOL, DAY)["tradability_state"] == "missing_open"


def test_changed_close_is_not_discarded_as_a_replay(database, monkeypatch):
    quote = _placeholder()
    clock = [CLOSE_AT + 5]
    monkeypatch.setattr(database.time, "time", lambda: clock[0])
    database.store_future_prices([{
        **quote, "suspension_state": "suspended", "tradability_state": "suspended",
        "limit_state": "not_applicable",
    }])
    clock[0] += 60
    database.store_future_prices([{**quote, "close_price": 11, "prev_close": 11}])
    current = database.get_future_price(SYMBOL, DAY)
    assert current["close_price"] == 11
    assert current["tradability_state"] == "missing_open"
