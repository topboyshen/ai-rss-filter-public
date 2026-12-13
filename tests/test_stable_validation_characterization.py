"""Lock validation output, read-only behavior and first-failure precedence."""

from contextlib import closing
import sqlite3

import pytest

from db import database, event_core
from db import event_migration as migration


def test_active_roots_need_one_ordered_read_and_no_per_event_queries():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE events(event_id TEXT PRIMARY KEY, merge_state TEXT, merged_into TEXT)")
        conn.executemany("INSERT INTO events VALUES(?, 'active', NULL)", [(str(n),) for n in range(1024)])
        statements = []
        conn.set_trace_callback(statements.append)
        before = conn.total_changes
        event_core.verify_event_merge_chains(conn)
        assert conn.total_changes == before
        assert len(statements) == 1


@pytest.mark.parametrize("records", [
    [("a", "merged", "b"), ("b", "active", None)],
    [("a", "merged", "b"), ("b", "merged", "a")],
    [("a", "merged", "absent")],
    [("a", "active", "unexpected")],
    [("a", "invalid", None)],
    [("c" * 37, "active", None)],
    [("a\x00b", "active", None)],
    [(" a ", "active", None)],
    [("", "active", None)],
    [(str(n), "merged", str(n + 1)) for n in range(64)] + [("64", "active", None)],
])
def test_streaming_validation_matches_the_per_event_resolver(records):
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE events(event_id TEXT PRIMARY KEY, merge_state TEXT, merged_into TEXT)")
        conn.executemany("INSERT INTO events VALUES (?, ?, ?)", records)
        try:
            for row in conn.execute("SELECT event_id FROM events ORDER BY event_id"):
                event_core.canonical_event_id(conn, row[0])
        except (KeyError, ValueError, event_core.EventCoreConflictError) as error:
            with pytest.raises(type(error)) as caught:
                event_core.verify_event_merge_chains(conn)
            assert caught.value.args == error.args
        else:
            event_core.verify_event_merge_chains(conn)


def test_streamed_mapping_validation_checks_the_last_row_and_preserves_count():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE backtest_signals(id INTEGER PRIMARY KEY, event_id, event_mapping_id, "
                     "backtest_symbol, mapping_confidence, mapping_relevance, expected_gap)")
        conn.execute("CREATE TABLE event_securities(mapping_id PRIMARY KEY, event_id, security_id, "
                     "confidence, relevance, expected_gap)")
        conn.execute("INSERT INTO event_securities VALUES ('m', 'e', 'stock', 0.8, 0.9, 1.0)")
        conn.executemany("INSERT INTO backtest_signals VALUES (?, 'e', 'm', 'STOCK', 0.8, 0.9, 1.0)",
                         [(n,) for n in range(128)])
        assert migration._validate_stable_ledger_mappings(conn, set()) == 128
        conn.execute("UPDATE backtest_signals SET mapping_confidence=0.7 WHERE id=127")
        with pytest.raises(RuntimeError, match="frozen revision"):
            migration._validate_stable_ledger_mappings(conn, set())


def test_empty_validation_output_and_stage_order_are_stable():
    database.init_db()
    with database.get_connection() as conn:
        statements = []
        conn.set_trace_callback(statements.append)
        before = conn.total_changes
        result = migration.validate_stable_event_core(conn)
        conn.set_trace_callback(None)
        assert result == {
            "validated_news_rows": 0,
            "validated_ledger_rows": 0,
            "validated_signal_mapping_rows": 0,
            "validated_mapping_rows": 0,
            "validated_outbox_rows": 0,
            "validated_future_price_rows": 0,
            "validated_outcome_price_references": 0,
            "outbox_floor_seq": 1,
            "outbox_last_seq": 0,
            "foreign_key_violations": 0,
        }
        assert conn.total_changes == before
        assert not conn.in_transaction
    normalized = [" ".join(sql.split()) for sql in statements]
    phases = [
        "PRAGMA foreign_keys",
        "SELECT 1 FROM integration_signal_outbox WHERE",
        "SELECT COUNT(*) FROM news_cache",
        "SELECT COUNT(*) FROM future_prices",
        "SELECT outcome.*",
        "SELECT event_id, merge_state, merged_into FROM events ORDER BY event_id",
        "PRAGMA foreign_key_check",
        "SELECT COUNT(*) FROM integration_signal_outbox",
    ]
    positions = [
        next(i for i, sql in enumerate(normalized) if sql.startswith(phase))
        for phase in phases
    ]
    assert positions == sorted(positions)
    assert all(sql.upper().startswith(("SELECT ", "PRAGMA ")) for sql in normalized)


@pytest.mark.parametrize("value", ["not-a-time", "-1"])
def test_score_marker_error_precedes_other_schema_failures(value):
    database.init_db()
    with database.get_connection() as conn:
        conn.execute(
            "INSERT INTO app_meta (k,v) VALUES (?,?)",
            (migration.SCORE_DIMENSIONS_META_KEY, value),
        )
        conn.commit()
        before = conn.total_changes
        with pytest.raises(RuntimeError, match="^score dimensions marker is invalid$"):
            migration.validate_stable_event_core(conn)
        assert conn.total_changes == before


def test_outbox_marker_error_precedes_missing_compatibility_trigger():
    database.init_db()
    with database.get_connection() as conn:
        conn.execute(
            "UPDATE app_meta SET v='invalid' WHERE k=?",
            (migration.MAPPING_DIMENSIONS_BACKFILL_META,),
        )
        conn.execute("DROP TRIGGER trg_news_cache_event_insert")
        conn.commit()
        before = conn.total_changes
        with pytest.raises(
            RuntimeError, match="^integration outbox mapping dimensions marker is invalid$"
        ):
            migration.validate_stable_event_core(conn)
        assert conn.total_changes == before


def test_missing_snapshot_trigger_error_precedes_invalid_news_reference():
    database.init_db()
    with database.get_connection() as conn:
        assert conn.execute(
            "SELECT v FROM app_meta WHERE k='mapping_validation_started_at'"
        ).fetchone() is not None
        conn.execute("DROP TRIGGER trg_backtest_signal_securities_delete")
        conn.execute("INSERT INTO news_cache(link,title) VALUES ('fixture:invalid','title')")
        conn.commit()
        before = conn.total_changes
        with pytest.raises(
            RuntimeError,
            match="^mapping validation missing trigger\\(s\\): trg_backtest_signal_securities_delete$",
        ):
            migration.validate_stable_event_core(conn)
        assert conn.total_changes == before


def test_disabled_foreign_keys_stops_before_other_reads():
    database.init_db()
    with database.get_connection() as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        statements = []
        conn.set_trace_callback(statements.append)
        with pytest.raises(
            RuntimeError, match="^foreign-key enforcement is required for validation$"
        ):
            migration.validate_stable_event_core(conn)
        conn.set_trace_callback(None)
        assert statements == ["PRAGMA foreign_keys"]
