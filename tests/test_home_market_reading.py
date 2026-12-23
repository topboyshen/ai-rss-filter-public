import pytest
from flask import Flask

from routes import dashboard_routes as dashboard
from services import market_quotes
from services.reading_market import fold_market_quotes


def test_quotes_fold_is_closed_and_preserves_existing_html():
    cached = '<div class="quotes">Existing quote values</div>'
    result = fold_market_quotes(cached)
    assert cached in result
    assert "open" not in result.partition(">")[0]
    assert "不是新闻评分依据" in result


@pytest.mark.parametrize("shared_available", [True, False])
def test_reading_quotes_only_reads_same_cache(monkeypatch, shared_available):
    app = Flask(__name__)
    shared = {"html": "<div>shared quotes</div>"} if shared_available else None
    local = "<div>local quotes</div>"
    monkeypatch.setitem(market_quotes._quotes_cache, "html", local)
    monkeypatch.setattr("services.shared_cache.get_shared_json", lambda key: shared)
    monkeypatch.setattr(market_quotes, "_refresh_quotes_cache", lambda: pytest.fail("refresh"))
    for path, folded in [("/quotes", False), ("/quotes?view=reading", True)]:
        with app.test_request_context(path):
            response = dashboard.quotes()
            body = response.get_data(as_text=True)
            assert ("<details" in body) == folded
            assert (shared["html"] if shared_available else local) in body
            assert response.headers["Cache-Control"] == "no-cache, no-store, must-revalidate"


def test_missing_quotes_keep_unknown_placeholder(monkeypatch):
    app = Flask(__name__)
    monkeypatch.setattr("services.shared_cache.get_shared_json", lambda key: None)
    monkeypatch.setitem(market_quotes._quotes_cache, "html", None)
    with app.test_request_context("/quotes?view=reading"):
        body = dashboard.quotes().get_data(as_text=True)
    assert "后台刷新中" in body
    assert "<details" in body


def test_latest_public_market_quotes_shapes_and_unavailable(monkeypatch):
    import sqlite3
    from contextlib import contextmanager
    from db import database as database_module
    from services import market_quotes

    class FakeResult:
        def __init__(self, rows):
            self.rows = rows
        def fetchall(self):
            return self.rows

    class FakeConn:
        def __init__(self, rows):
            self.rows = rows
        def execute(self, sql, params):
            assert "market_prices" in sql and len(params) == 4
            return FakeResult(self.rows)

    @contextmanager
    def fake_connection(rows):
        yield FakeConn(rows)

    rows = [
        {"symbol": "sh000001", "name": "", "price": 3600.123, "prev_close": 3590.0,
         "change_pct": 0.28, "ts": 1_766_400_000, "trade_date": "2026-12-23"},
        ("sh000001", "duplicate", 1, 1, 1, 1, "2026-12-23"),
        ("sz399001", "深证成指", "nan", 1, "nan", "bad-ts", ""),
        {"symbol": "sz399006", "name": "创业板指", "price": 2280.0, "prev_close": 2270.0,
         "change_pct": 0.0, "ts": 1_766_400_000, "trade_date": "2026-12-23"},
    ]
    monkeypatch.setattr(database_module, "get_read_only_connection", lambda: fake_connection(rows))
    items = market_quotes.latest_public_market_quotes()
    by_label = {item["label"]: item for item in items}
    assert by_label["上证指数"]["value"] == "3600.12" and by_label["上证指数"]["direction"] == "up"
    assert by_label["深证成指"]["value"] is None and by_label["深证成指"]["note"].startswith("行情缓存（非实时报价）· 采集 时间未知")
    assert by_label["创业板指"]["direction"] == "flat"
    assert by_label["纳指100ETF-Invesco"]["value"] is None and by_label["纳指100ETF-Invesco"]["note"] == "暂无行情缓存"

    monkeypatch.setattr(database_module, "get_read_only_connection", lambda: fake_connection([]))
    empty = market_quotes.latest_public_market_quotes()
    assert len(empty) == 4 and all(item["value"] is None for item in empty)

    @contextmanager
    def broken():
        raise sqlite3.OperationalError("db busy")
        yield
    monkeypatch.setattr(database_module, "get_read_only_connection", broken)
    assert market_quotes.latest_public_market_quotes() is None


def test_home_snapshot_directory_environment_validation(tmp_path, monkeypatch):
    from services import home_snapshots

    monkeypatch.delenv(home_snapshots.HOME_SNAPSHOT_DIR_ENV, raising=False)
    assert home_snapshots.home_snapshot_directory(tmp_path) == tmp_path
    monkeypatch.setenv(home_snapshots.HOME_SNAPSHOT_DIR_ENV, "relative/path")
    try:
        home_snapshots.home_snapshot_directory(tmp_path)
    except Exception as exc:
        assert "absolute" in str(exc)
    else:
        raise AssertionError("relative override must fail")
    monkeypatch.setenv(home_snapshots.HOME_SNAPSHOT_DIR_ENV, str(tmp_path / "bad,path"))
    try:
        home_snapshots.home_snapshot_directory(tmp_path)
    except Exception as exc:
        assert "invalid" in str(exc)
    else:
        raise AssertionError("comma override must fail")
    custom = tmp_path / "custom"
    monkeypatch.setenv(home_snapshots.HOME_SNAPSHOT_DIR_ENV, str(custom))
    assert home_snapshots.home_snapshot_directory(tmp_path) == custom
