"""Regression checks for resolving frozen ledger identities through audited merges."""
import sqlite3
from contextlib import closing, nullcontext

import pytest

from db import backtest_queries as queries
from db.event_core import EventCoreConflictError, canonical_event_id


@pytest.fixture
def ledger(monkeypatch):
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE events (event_id TEXT PRIMARY KEY, merge_state TEXT, "
            "merged_into TEXT, version INTEGER)"
        )
        monkeypatch.setattr(queries, "locked_read_connection", lambda: nullcontext(conn))
        yield conn


@pytest.mark.parametrize("merged", [False, True])
def test_get_backtest_signals_batches_5000_event_roots_and_versions(ledger, merged):
    ledger.execute(
        "CREATE TABLE backtest_signals (id INTEGER PRIMARY KEY, available_at INTEGER, "
        "link TEXT, selected INTEGER, event_id TEXT, event_version INTEGER)"
    )
    ids = [f"source-{i}" for i in range(5000)]
    ledger.executemany(
        "INSERT INTO backtest_signals VALUES (?, 1, ?, 1, ?, 2)",
        ((i, key, key) for i, key in enumerate(ids)),
    )
    ledger.executemany(
        "INSERT INTO events VALUES (?, ?, ?, ?)",
        ((key, "merged", "mid", 4) if merged else (key, "active", None, i + 3)
         for i, key in enumerate(ids)),
    )
    if merged:
        ledger.execute("INSERT INTO events VALUES ('mid', 'merged', 'root', 5), ('root', 'active', NULL, 7)")
    statements = []
    ledger.set_trace_callback(statements.append)
    result = queries.get_backtest_signals(cutoff=0)
    ledger.set_trace_callback(None)
    assert 0 < len(statements) < 50
    assert [row["recorded_event_id"] for row in result] == ids
    for i, row in enumerate(result):
        assert row["recorded_event_version"] == 2
        assert row["event_id"] == row["independence_key"] == ("root" if merged else ids[i])
        assert row["event_version"] == (7 if merged else i + 3)


def test_batch_preserves_missing_ids_original_rows_and_normalized_lookup(ledger):
    ledger.executemany(
        "INSERT INTO events VALUES (?, 'active', NULL, 5)", [("é",), ("b",), ("c",)]
    )
    ledger.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 2)
    rows = [{"event_id": key, "event_version": 1} for key in (" e\u0301 ", "c", "c", "b", None, " ")]
    result = queries._canonicalize_backtest_rows(ledger, rows)
    assert [row["event_id"] for row in result] == ["é", "c", "c", "b", None, " "]
    assert result[0]["recorded_event_id"] == "e\u0301"
    assert result[-2:] == rows[-2:]
    assert rows[0] == {"event_id": " e\u0301 ", "event_version": 1}


def test_batch_includes_source_in_canonical_depth_limit(ledger):
    ledger.executemany(
        "INSERT INTO events VALUES (?, 'merged', ?, 1)",
        ((str(i), str(i + 1)) for i in range(64)),
    )
    ledger.execute("INSERT INTO events VALUES ('64', 'active', NULL, 6)")
    valid = queries._canonicalize_backtest_rows(ledger, [{"event_id": "1"}])
    assert valid[0]["event_id"] == canonical_event_id(ledger, "1") == "64"
    assert valid[0]["event_version"] == 6
    with pytest.raises(EventCoreConflictError, match="maximum depth"):
        queries._canonicalize_backtest_rows(ledger, [{"event_id": "1"}, {"event_id": "0"}])


@pytest.mark.parametrize("source,state,target", [
    ("a", "merged", "missing"),
    ("a", "merged", "b"),
    ("a", "merged", None),
    ("a", "active", "b"),
    ("a", "invalid", None),
    ("x" * 37, "active", None),
    ("a\x00b", "active", None),
])
def test_corrupt_batch_fails_like_canonical_event_id(ledger, source, state, target):
    ledger.execute("INSERT INTO events VALUES (?, ?, ?, 1)", (source, state, target))
    ledger.execute("INSERT INTO events VALUES ('b', 'merged', 'a', 2)")
    with pytest.raises((KeyError, ValueError, EventCoreConflictError)) as expected:
        canonical_event_id(ledger, source)
    with pytest.raises(type(expected.value)) as actual:
        queries._canonicalize_backtest_rows(ledger, [{"event_id": source}])
    assert actual.value.args == expected.value.args
