import sqlite3
from contextlib import closing

import pytest

from db import database


def _rows():
    with database.get_connection() as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute("SELECT * FROM llm_call_logs ORDER BY id")]


def test_fresh_llm_call_log_schema_has_attribution_defaults():
    database.init_db()
    with database.get_connection() as conn:
        columns = {
            row[1]: row for row in conn.execute("PRAGMA table_info(llm_call_logs)")
        }
    assert columns["request_id"][4] == "''"
    assert columns["attempt_kind"][4] == "''"
    assert columns["response_mode"][4] == "''"
    assert columns["format_retry"][4] == "0"
    assert columns["usage_status"][4] == "'legacy'"


def test_llm_call_log_migration_preserves_historical_usage(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy.db"
    monkeypatch.setattr(database, "DB_PATH", str(db_path))
    historical = (
        1234, "stage1", "legacy-backend", "legacy-model", 101, 23, 124,
        0.0124, 987, 0, "TimeoutError", "legacy-strategy",
    )
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "CREATE TABLE llm_call_logs ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp INTEGER NOT NULL, "
            "purpose TEXT DEFAULT '', backend_name TEXT DEFAULT '', model_name TEXT DEFAULT '', "
            "prompt_tokens INTEGER DEFAULT 0, completion_tokens INTEGER DEFAULT 0, "
            "total_tokens INTEGER DEFAULT 0, estimated_cost REAL DEFAULT 0, "
            "latency_ms INTEGER DEFAULT 0, success INTEGER DEFAULT 1, "
            "error_type TEXT DEFAULT '', strategy_version TEXT DEFAULT '')"
        )
        conn.execute(
            "INSERT INTO llm_call_logs (timestamp, purpose, backend_name, model_name, "
            "prompt_tokens, completion_tokens, total_tokens, estimated_cost, latency_ms, "
            "success, error_type, strategy_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            historical,
        )

    database.init_db()
    database.init_db()

    rows = _rows()
    assert len(rows) == 1
    row = rows[0]
    historical_columns = (
        "timestamp", "purpose", "backend_name", "model_name", "prompt_tokens",
        "completion_tokens", "total_tokens", "estimated_cost", "latency_ms",
        "success", "error_type", "strategy_version",
    )
    assert tuple(row[column] for column in historical_columns) == historical
    assert row["id"] == 1
    assert row["request_id"] == row["attempt_kind"] == row["response_mode"] == ""
    assert row["format_retry"] == 0
    assert row["usage_status"] == "legacy"
    assert database.get_stats()[1] == 0


@pytest.mark.parametrize(
    "attempt_kind,response_mode,format_retry,usage_status,success,tokens",
    [
        ("initial", "json_schema", False, "unavailable", False, (0, 0, 0)),
        ("fallback", "json_object", True, "partial", True, (100, 0, 0)),
        ("repair", "prompt_only", False, "complete", True, (100, 20, 120)),
        ("direct", "json_object", False, "partial", False, (0, 20, 0)),
    ],
)
def test_llm_call_log_stores_success_and_failure_metadata_once(
    attempt_kind, response_mode, format_retry, usage_status, success, tokens,
):
    database.init_db()
    before = database.get_stats()[1]

    database.log_llm_call(
        "stage1", "backend", "model", *tokens, 0.0, 42, success,
        "" if success else "TimeoutError", "strategy",
        request_id="request-1", attempt_kind=attempt_kind,
        response_mode=response_mode, format_retry=format_retry,
        usage_status=usage_status,
    )

    rows = _rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["request_id"] == "request-1"
    assert row["attempt_kind"] == attempt_kind
    assert row["response_mode"] == response_mode
    assert row["format_retry"] == int(format_retry)
    assert row["usage_status"] == usage_status
    assert row["success"] == int(success)
    assert row["error_type"] == ("" if success else "TimeoutError")
    assert tuple(row[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")) == tokens
    assert database.get_stats()[1] == before + 1
    assert database.get_llm_cost_stats(hours=1)["calls"] == 1


def test_same_request_keeps_each_physical_attempt_and_counter():
    database.init_db()
    before = database.get_stats()[1]
    for attempt_kind, response_mode, format_retry in (
        ("initial", "json_schema", False),
        ("initial", "json_object", True),
        ("repair", "prompt_only", False),
    ):
        database.log_llm_call(
            "stage1", "backend", "model", request_id="one-logical-request",
            attempt_kind=attempt_kind, response_mode=response_mode,
            format_retry=format_retry, usage_status="unavailable",
        )

    assert len(_rows()) == 3
    assert database.get_stats()[1] == before + 3
    assert database.get_llm_cost_stats(hours=1)["calls"] == 3


def test_existing_positional_callers_keep_legacy_attribution():
    database.init_db()
    database.log_llm_call(
        "summary", "backend", "model", 11, 4, 15, 0.25, 50, False,
        "RuntimeError", "old-strategy",
    )
    database.log_llm_call("digest", "backend", "model")

    rows = _rows()
    assert len(rows) == 2
    assert tuple(rows[0][key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")) == (11, 4, 15)
    assert rows[0]["estimated_cost"] == 0.25
    for row in rows:
        assert row["request_id"] == row["attempt_kind"] == row["response_mode"] == ""
        assert row["format_retry"] == 0
        assert row["usage_status"] == "legacy"
    assert database.get_stats()[1] == 2


def test_attribution_values_are_bounded_and_new_arguments_are_keyword_only():
    database.init_db()
    database.log_llm_call(
        "stage1", "backend", "model", request_id="x" * 200,
        attempt_kind="source text", response_mode="api key",
        usage_status="estimated from source",
    )
    row = _rows()[0]
    assert row["request_id"] == "x" * 128
    assert row["attempt_kind"] == row["response_mode"] == ""
    assert row["usage_status"] == "legacy"
    with pytest.raises(TypeError):
        database.log_llm_call(
            "stage1", "backend", "model", 0, 0, 0, 0.0, 0, True, "", "", "request",
        )
    assert len(_rows()) == 1
    assert database.get_stats()[1] == 1


def test_cost_stats_expose_unknown_and_partial_usage_without_inference():
    database.init_db()
    assert database.get_llm_cost_stats(hours=1)["unknown_usage_calls"] == 0
    assert database.get_llm_cost_stats(hours=1)["partial_usage_calls"] == 0
    for usage_status, tokens, cost, success in (
        ("legacy", (7, 3, 10), 0.1, True),
        ("unavailable", (0, 0, 0), 0.0, False),
        ("partial", (20, 0, 0), 0.0, True),
        ("complete", (30, 10, 40), 0.4, True),
    ):
        database.log_llm_call(
            "stage1", "backend", "model", *tokens, cost, 50, success,
            strategy_version="current", usage_status=usage_status,
        )
    database.log_llm_call(
        "summary", "other-backend", "other-model", total_tokens=99,
        strategy_version="other", usage_status="legacy",
    )

    stats = database.get_llm_cost_stats(
        hours=1, cfg={"scoring_strategy_version": "current"},
    )
    assert stats["calls"] == 4
    assert stats["unknown_usage_calls"] == 2
    assert stats["partial_usage_calls"] == 1
    assert stats["total_tokens"] == 50
    assert stats["estimated_cost"] == 0.5
    assert stats["failures"] == 1
    assert stats["avg_latency_ms"] == 50.0
    assert stats["by_model"] == [("model", 4, 50, 0.5)]
    assert stats["by_purpose"] == [("stage1", 4, 50, 0.5)]

    all_stats = database.get_llm_cost_stats(hours=1)
    assert all_stats["unknown_usage_calls"] == 3
    assert all_stats["partial_usage_calls"] == 1
    assert all_stats["total_tokens"] == 149


def test_cost_window_is_rolling_bounded_and_can_include_all_contracts(monkeypatch):
    database.init_db()
    now = 1_791_600_000
    monkeypatch.setattr(database.time, "time", lambda: now)
    rows = [
        (now - 86401, "old", 999),
        (now - 86400, "old", 999),
        (now - 86399, "old", 20),
        (now, "current", 30),
        (now + 1, "current", 999),
    ]
    with database.get_connection() as conn:
        conn.executemany(
            "INSERT INTO llm_call_logs (timestamp,strategy_version,total_tokens,usage_status) "
            "VALUES (?,?,?,'complete')", rows,
        )
        conn.commit()
    stats = database.get_llm_cost_stats(
        hours=24, cfg={"scoring_strategy_version": "current"}, all_strategies=True,
    )
    assert stats["calls"] == 2
    assert stats["total_tokens"] == 50
    assert stats["all_strategies"] is True
    assert stats["window_hours"] == 24
    assert stats["window_start_utc"] == "2026-10-09T02:40:00Z"
    assert stats["window_end_utc"] == "2026-10-10T02:40:00Z"
    assert stats["budget_enforced"] is False
    filtered = database.get_llm_cost_stats(
        hours=24, cfg={"scoring_strategy_version": "current"},
    )
    assert filtered["calls"] == 1
    assert filtered["total_tokens"] == 30


@pytest.mark.parametrize("with_usage_status", [False, True])
def test_read_only_cost_query_handles_unmigrated_database(tmp_path, monkeypatch, with_usage_status):
    path = tmp_path / "unmigrated.db"
    monkeypatch.setattr(database, "DB_PATH", str(path))
    usage = ", usage_status TEXT DEFAULT 'complete'" if with_usage_status else ""
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE TABLE llm_call_logs (timestamp INTEGER, purpose TEXT, backend_name TEXT, "
            "model_name TEXT, prompt_tokens INTEGER, completion_tokens INTEGER, total_tokens INTEGER, "
            f"estimated_cost REAL, latency_ms INTEGER, success INTEGER, strategy_version TEXT{usage})"
        )
        conn.execute(
            "INSERT INTO llm_call_logs (timestamp, purpose, model_name, prompt_tokens, completion_tokens, "
            "total_tokens, estimated_cost, latency_ms, success, strategy_version) VALUES "
            "(strftime('%s','now'), 'score', 'legacy', 2, 3, 5, 0.25, 20, 1, 'old')"
        )
    before = path.read_bytes()
    stats = database.get_llm_cost_stats(hours=24, all_strategies=True)
    assert stats["calls"] == stats["unknown_cost_calls"] == 1
    assert stats["total_tokens"] == 5 and stats["estimated_cost"] == 0.25
    assert stats["known_cost_calls"] == stats["known_estimated_cost"] == 0
    assert stats["unknown_usage_calls"] == int(not with_usage_status)
    assert path.read_bytes() == before


def test_call_efficiency_uses_latest_revision_and_frozen_independent_identity(monkeypatch):
    from db import quality_queries

    with closing(sqlite3.connect(":memory:")) as conn, conn:
        conn.execute("CREATE TABLE backtest_signals (id INTEGER PRIMARY KEY, available_at INTEGER, "
                     "link TEXT, strategy_version TEXT, selected INTEGER, is_similarity_copy INTEGER, "
                     "independence_key TEXT)")
        conn.executemany("INSERT INTO backtest_signals VALUES (NULL, ?, ?, ?, ?, ?, ?)", [
            (100, "a", "s1", 1, 0, "e0"),  # open lower boundary
            (101, "b", "s1", 1, 0, "e1"),
            (103, "c", "s1", 1, 0, "e1"),
            (103, "d", "s1", 1, 0, "e2"),
            (103, "d", "s1", 0, 0, "e2"),  # superseded within the window
            (105, "f", "s1", 1, 1, "e3"),
            (110, "g", "s1", 1, 0, ""),
            (111, "g", "s1", 0, 0, ""),  # later change cannot rewrite this window
            (110, "c", "s2", 1, 0, "e1"),
        ])
        count = quality_queries._selected_window_identities
        assert count(conn, [100, 110], "") == 3
        assert count(conn, [100, 110, "s1"], " AND strategy_version = ?") == 2
        assert count(conn, [120, 130], "") == 0

    database.init_db()
    database.log_llm_call("score", "test", "model")
    assert database.get_llm_cost_stats()["calls_per_100_selected"] is None
    monkeypatch.setattr(quality_queries, "_selected_window_identities", lambda *_: 4)
    assert database.get_llm_cost_stats()["calls_per_100_selected"] == 25.0


def test_legacy_costs_stay_estimates_across_upgrade_and_rollback():
    """Old inserts can coexist with verified estimates without recertifying old rates."""
    database.init_db()
    with database.get_connection() as conn:
        conn.execute("ALTER TABLE llm_call_logs DROP COLUMN cost_verified")
        legacy = (
            "INSERT INTO llm_call_logs (timestamp, total_tokens, estimated_cost, usage_status, "
            "cost_known, budget_day) VALUES (strftime('%s','now'), 10, 0.75, 'complete', 1, NULL)"
        )
        conn.execute(legacy)
        conn.commit()
    before = database.get_llm_cost_stats(all_strategies=True)
    assert before["estimated_cost"] == 0.75 and before["known_cost_calls"] == 0
    database.init_db()
    database.log_llm_call("score", "fixture", "priced", estimated_cost=0.5,
                          usage_status="complete", cost_known=True)
    with database.get_connection() as conn:
        conn.execute(legacy)  # Old named-column writer after a rollback.
        conn.commit()
        assert [row[0] for row in conn.execute(
            "SELECT cost_verified FROM llm_call_logs ORDER BY id"
        )] == [None, 1, None]
    stats = database.get_llm_cost_stats(all_strategies=True)
    assert stats["estimated_cost"] == 2.0 and stats["priced_calls"] == 3
    assert stats["known_estimated_cost"] == 0.5 and stats["known_cost_calls"] == 1
    assert stats["unknown_cost_calls"] == 2


def test_partial_price_cannot_bypass_a_money_only_budget():
    from types import SimpleNamespace

    from core.scorer import DailyBudgetBlocked, LLMBackend, Scorer

    database.init_db()
    backend = LLMBackend(name="test", api_key="", base_url="", model="unit", rate_limit=0)
    attempts = []

    def create(**kwargs):
        attempts.append(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok"), finish_reason="stop")],
            model="unit", usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )

    backend.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    scorer = object.__new__(Scorer)
    price = {"input_per_million": 2}
    cfg = {"cost_control": {"daily_budget": 1.0}, "llm_pricing": {"unit": price}}
    with pytest.raises(DailyBudgetBlocked):
        scorer._call_llm_result(backend, [], 100, cfg=cfg)
    assert not attempts and not _rows()
    price["output_per_million"] = 4
    scorer._call_llm_result(backend, [], 100, cfg=cfg)
    assert len(attempts) == 1
    row, = _rows()
    assert row["budget_day"] is not None and row["cost_verified"] == 1
    with database.get_connection() as conn:
        budget = conn.execute("SELECT calls, tokens, cost FROM llm_daily_budget").fetchone()
        assert tuple(budget) == pytest.approx((1, 15, 0.00004))
