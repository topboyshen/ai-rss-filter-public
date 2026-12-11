"""Independent reads and rendering must not enter the scoring write path."""

from contextlib import contextmanager
from copy import deepcopy
import sqlite3

import pytest

import db
from db import database


def test_existing_query_apis_open_read_only_handles(monkeypatch):
    database.init_db()
    database.set_app_meta("last_full_refresh", "123")
    original_read = database.get_read_only_connection
    reads = []

    @contextmanager
    def observed_read():
        with original_read() as conn:
            assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
            reads.append(conn)
            yield conn

    def unexpected_writer(*args, **kwargs):
        pytest.fail("independent query opened the writer")

    monkeypatch.setattr(database, "get_connection", unexpected_writer)
    monkeypatch.setattr(database, "get_read_only_connection", observed_read)
    assert db.get_cached_entry("missing") is None
    assert db.DB.get_entries_for_cached_rss({}) == []
    assert database.get_events() == []
    assert db.get_backtest_signals(cutoff=0) == []
    assert database.get_latest_market_price("sh000001") is None
    assert db.DB.get_last_full_refresh_ts() == 123
    assert db.DB.get_request_logs() == []
    assert db.DB.get_feedback_contract_profile(1, 1) == {"positive": [], "negative": []}
    # The two feedback buckets must still share a single SQLite snapshot.
    assert len(reads) == 8


def test_missing_database_is_left_for_the_first_writer(isolate_ai_filter_db):
    from workers.market_close_collector import _quote_requirements

    with pytest.raises(sqlite3.OperationalError):
        database.get_cached_entry("missing")
    assert db.get_backtest_signals(cutoff=0) == []
    assert db.DB.get_backtest_signal_stats()["count"] == 0
    assert _quote_requirements("2026-07-10", 1) == (
        [], {"pairs": [], "total": 0, "truncated": False},
    )
    assert not isolate_ai_filter_db.exists()
    isolate_ai_filter_db.write_bytes(b"not a database")
    with pytest.raises(sqlite3.DatabaseError):
        _quote_requirements("2026-07-10", 1)


def test_public_renderers_only_consume_the_supplied_result(monkeypatch):
    from core.digest_engine import render_themes_html
    from services.backtest import render_backtest_compact_html, render_backtest_html
    from services.briefing_reading import render_briefing_reading_html
    from services.mapping_validation import (
        render_mapping_validation_compact_html, render_mapping_validation_html,
    )

    def unexpected_database(*args, **kwargs):
        pytest.fail("rendering a completed report opened SQLite")

    monkeypatch.setattr(sqlite3, "connect", unexpected_database)
    briefing = {
        "themes": [{"theme": "测试", "articles": [{"title": "<标题>", "score": 8}]}],
        "generated_at": "2026-12-10T18:00:00",
    }
    score = {
        "strategy_version": "<分数>",
        "buckets": [{"bucket": "8–9", "samples": 1, "avg_score": 8, "mapping_coverage": 0}],
    }
    mapping = {"enabled": True, "formal_pairs": 1}
    before = deepcopy((briefing, score, mapping))
    full = render_themes_html(briefing, 24)
    assert "&lt;标题&gt;" in full
    assert full in render_briefing_reading_html(briefing, 24)
    assert render_mapping_validation_compact_html(mapping)
    assert render_mapping_validation_html(mapping)
    assert render_backtest_compact_html(score, mapping)
    assert "&lt;分数&gt;" in render_backtest_html(score, mapping)
    assert (briefing, score, mapping) == before
