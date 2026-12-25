"""Batch D follow-up guards: cache-selection eligibility and strategy identity."""

import time

import pytest

from db import database


@pytest.mark.parametrize("score_path", [
    "parse_error", "quality_quarantine", "llm_safe_neutral_contract",
    "insufficient_input", "similarity", "unrecognized_path",
])
def test_cache_selection_upgrade_skips_ineligible_latest_row(score_path):
    database.init_db()
    link = f"https://example.invalid/cache-selection/{score_path}"
    now = int(time.time())
    with database.get_connection() as connection:
        connection.execute(
            "INSERT INTO news_cache (link, title, raw_title, score, tag, logic, "
            "created_at, strategy_version, score_path, direction) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (link, "标题", "标题", 8.0, "政策", "逻辑", now, "strategy-d", "llm", "中性"),
        )
        connection.execute(
            "INSERT INTO backtest_signals (signal_key, link, available_at, scored_at, "
            "recorded_at, score, direction, strategy_version, score_path, "
            "aggregation_threshold, selected) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (f"signal-{score_path}", link, now, now, now, 8.0, "中性", "strategy-d",
             score_path, 6.0, 0),
        )
        connection.commit()
    database.update_cached_entry_origin(
        link, feed_url="https://feeds.example.invalid/a",
        backtest_selection={"strategy_version": "strategy-d", "aggregation_threshold": 5.0},
    )
    with database.get_connection() as connection:
        rows = connection.execute(
            "SELECT selected, aggregation_threshold FROM backtest_signals WHERE link=?",
            (link,),
        ).fetchall()
    assert [tuple(row) for row in rows] == [(0, 6.0)]
