"""Storage and transaction contracts for reversible possible-same relations."""

import hashlib
import json
import sqlite3

import pytest

from db import event_possible_same
from db.event_core import (
    EventCoreConflictError,
    EventCoreSchemaError,
    init_event_core_schema,
    merge_events,
    resolve_or_create_event,
    verify_event_core_schema,
)
from db.event_possible_same import (
    DEFAULT_METHOD_VERSION,
    active_possible_same_pairs,
    init_event_possible_same_schema,
    retract_possible_same,
    upsert_possible_same,
)


TABLE = "event_possible_same_relations"
FINGERPRINT = hashlib.sha256(b"synthetic evidence v1").hexdigest()
REVISED_FINGERPRINT = hashlib.sha256(b"synthetic evidence v2").hexdigest()
REASONS = ["shared_anchor:海上风电", "claim_equiv:全球占比"]


def _event(conn, key):
    return resolve_or_create_event(
        conn,
        {"test": key},
        title=f"synthetic event {key}",
        priority=7.5,
        occurred_at=90,
        now=100,
    )


@pytest.fixture
def conn():
    connection = sqlite3.connect(":memory:")
    init_event_core_schema(connection)
    init_event_possible_same_schema(connection)
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture
def pair(conn):
    return tuple(sorted((_event(conn, "left"), _event(conn, "right"))))


def _upsert(conn, pair, **changes):
    kwargs = {
        "reason_codes": REASONS,
        "evidence_fingerprint": FINGERPRINT,
        "actor": "test-builder",
        "now": 200,
    }
    kwargs.update(changes)
    return upsert_possible_same(conn, *pair, **kwargs)


def _retract(conn, pair, **changes):
    kwargs = {"actor": "test-reviewer", "now": 300}
    kwargs.update(changes)
    return retract_possible_same(conn, *pair, **kwargs)


def _rows(conn):
    cursor = conn.execute(
        f"SELECT * FROM {TABLE} ORDER BY event_id_lo, event_id_hi, method_version"
    )
    columns = [column[0] for column in cursor.description]
    return [dict(zip(columns, row)) for row in cursor]


def _schema(conn):
    return conn.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ).fetchall()


def test_initialization_is_additive_idempotent_and_preserves_event_core():
    with sqlite3.connect(":memory:") as connection:
        init_event_core_schema(connection)
        _event(connection, "preexisting")
        original_schema = _schema(connection)
        original_events = connection.execute("SELECT * FROM events").fetchall()

        init_event_possible_same_schema(connection)
        initialized_schema = _schema(connection)
        assert set(original_schema).issubset(initialized_schema)
        additions = set(initialized_schema) - set(original_schema)
        assert additions
        assert all(row[2] == TABLE for row in additions)
        assert connection.execute("SELECT * FROM events").fetchall() == original_events
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        verify_event_core_schema(connection)

        init_event_possible_same_schema(connection)
        assert _schema(connection) == initialized_schema
        assert _rows(connection) == []
        assert not connection.in_transaction


def test_initialization_requires_existing_event_core():
    with sqlite3.connect(":memory:") as connection:
        with pytest.raises(EventCoreSchemaError):
            init_event_possible_same_schema(connection)
        assert _schema(connection) == []
        assert not connection.in_transaction


def test_initialization_rejects_same_named_incompatible_table_without_repair():
    with sqlite3.connect(":memory:") as connection:
        init_event_core_schema(connection)
        connection.execute(f"CREATE TABLE {TABLE} (legacy TEXT)")
        connection.execute(f"INSERT INTO {TABLE} VALUES ('keep this evidence')")
        connection.commit()
        before = list(connection.iterdump())

        with pytest.raises(EventCoreSchemaError):
            init_event_possible_same_schema(connection)

        assert list(connection.iterdump()) == before
        assert not connection.in_transaction


def test_schema_literal_case_mismatch_is_rejected_without_committing_caller_work():
    with sqlite3.connect(":memory:") as connection:
        init_event_core_schema(connection)
        pair = tuple(sorted((_event(connection, "left"), _event(connection, "right"))))
        connection.execute(
            event_possible_same._TABLE_SQL.replace("'active'", "'ACTIVE'")
        )
        connection.execute(event_possible_same._INDEX_SQL)
        connection.execute(
            f"INSERT INTO {TABLE} (event_id_lo, event_id_hi, method_version, status, "
            "reason_codes, evidence_fingerprint, actor, created_at, updated_at, "
            "retracted_at) VALUES (?, ?, ?, 'retracted', '[]', '', 'existing', "
            "200, 200, 200)",
            (*pair, DEFAULT_METHOD_VERSION),
        )
        connection.execute("CREATE TABLE caller_work (value TEXT)")
        connection.commit()
        before_schema = _schema(connection)
        before_rows = _rows(connection)
        connection.execute("INSERT INTO caller_work VALUES ('pending')")

        with pytest.raises(EventCoreSchemaError):
            init_event_possible_same_schema(connection)

        assert connection.in_transaction
        assert _schema(connection) == before_schema
        assert _rows(connection) == before_rows
        assert connection.execute("SELECT * FROM caller_work").fetchall() == [
            ("pending",)
        ]
        connection.rollback()
        assert connection.execute("SELECT * FROM caller_work").fetchall() == []
        assert _rows(connection) == before_rows


def test_initialization_participates_in_caller_rollback():
    with sqlite3.connect(":memory:") as connection:
        init_event_core_schema(connection)
        connection.execute("CREATE TABLE caller_work (value TEXT)")
        before = _schema(connection)
        connection.execute("INSERT INTO caller_work VALUES ('pending')")

        init_event_possible_same_schema(connection)

        assert connection.in_transaction
        assert _rows(connection) == []
        connection.rollback()
        assert _schema(connection) == before
        assert connection.execute("SELECT * FROM caller_work").fetchall() == []


def test_failed_initialization_rolls_back_ddl_and_keeps_caller_work():
    with sqlite3.connect(":memory:") as connection:
        init_event_core_schema(connection)
        connection.execute("CREATE TABLE caller_work (value TEXT)")
        before = _schema(connection)
        connection.execute("INSERT INTO caller_work VALUES ('pending')")

        def deny_index_creation(action, _arg1, _arg2, _database, _trigger):
            return (
                sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_CREATE_INDEX
                else sqlite3.SQLITE_OK
            )

        connection.set_authorizer(deny_index_creation)
        try:
            with pytest.raises(sqlite3.DatabaseError):
                init_event_possible_same_schema(connection)
        finally:
            connection.set_authorizer(None)

        assert connection.in_transaction
        assert _schema(connection) == before
        assert connection.execute("SELECT * FROM caller_work").fetchall() == [
            ("pending",)
        ]
        connection.rollback()


def test_pair_order_and_repeated_upserts_are_complete_noops(conn, pair):
    result = _upsert(conn, tuple(reversed(pair)))
    assert result == (*pair, DEFAULT_METHOD_VERSION)
    before = _rows(conn)
    assert len(before) == 1
    assert before[0]["status"] == "active"
    assert json.loads(before[0]["reason_codes"]) == sorted(REASONS)
    assert before[0]["created_at"] == before[0]["updated_at"] == 200
    assert before[0]["retracted_at"] is None
    changes = conn.total_changes

    assert (
        _upsert(
            conn,
            pair,
            reason_codes=[REASONS[1], REASONS[0], REASONS[0]],
            actor="retry-from-another-worker",
            now=999,
        )
        == result
    )

    assert _rows(conn) == before
    assert conn.total_changes == changes
    assert active_possible_same_pairs(conn) == [pair]
    assert not conn.in_transaction


def test_changed_evidence_updates_only_relation_and_preserves_creation_time(conn, pair):
    _upsert(conn, pair)
    events = conn.execute("SELECT * FROM events ORDER BY event_id").fetchall()
    _upsert(
        conn,
        pair,
        reason_codes=["shared_anchor:new"],
        evidence_fingerprint=REVISED_FINGERPRINT,
        actor="second-builder",
        now=250,
    )

    row = _rows(conn)[0]
    assert row["evidence_fingerprint"] == REVISED_FINGERPRINT
    assert json.loads(row["reason_codes"]) == ["shared_anchor:new"]
    assert row["actor"] == "second-builder"
    assert row["created_at"] == 200
    assert row["updated_at"] == 250
    assert conn.execute("SELECT * FROM events ORDER BY event_id").fetchall() == events


def test_retract_is_idempotent_and_reactivation_reuses_original_pair(conn, pair):
    _upsert(conn, pair)
    _retract(conn, tuple(reversed(pair)))
    retracted = _rows(conn)
    row = retracted[0]
    assert row["status"] == "retracted"
    assert row["evidence_fingerprint"] == FINGERPRINT
    assert json.loads(row["reason_codes"]) == sorted(REASONS)
    assert row["actor"] == "test-reviewer"
    assert row["created_at"] == 200
    assert row["updated_at"] == row["retracted_at"] == 300
    assert active_possible_same_pairs(conn) == []
    changes = conn.total_changes

    _retract(conn, pair, actor="retry-reviewer", now=400)
    assert _rows(conn) == retracted
    assert conn.total_changes == changes

    _upsert(conn, pair, actor="recheck", now=500)
    restored = _rows(conn)
    assert len(restored) == 1
    assert restored[0]["status"] == "active"
    assert restored[0]["created_at"] == 200
    assert restored[0]["updated_at"] == 500
    assert restored[0]["retracted_at"] is None
    assert active_possible_same_pairs(conn) == [pair]


def test_retract_before_first_upsert_records_one_tombstone(conn, pair):
    assert _retract(conn, pair) == (*pair, DEFAULT_METHOD_VERSION)
    before = _rows(conn)
    assert len(before) == 1
    row = before[0]
    assert row["status"] == "retracted"
    assert row["reason_codes"] == "[]"
    assert row["evidence_fingerprint"] == ""
    assert row["created_at"] == row["updated_at"] == row["retracted_at"] == 300
    assert active_possible_same_pairs(conn) == []
    _retract(conn, tuple(reversed(pair)), now=400)
    assert _rows(conn) == before
    _upsert(conn, pair, now=500)
    assert _rows(conn)[0]["created_at"] == 300
    assert active_possible_same_pairs(conn) == [pair]


def test_method_versions_are_independent_and_active_read_deduplicates_pairs(conn, pair):
    _upsert(conn, pair)
    _upsert(conn, tuple(reversed(pair)), method_version="possible-same-v2")
    assert len(_rows(conn)) == 2
    assert active_possible_same_pairs(conn) == [pair]
    _retract(conn, pair)

    assert active_possible_same_pairs(conn) == [pair]
    assert active_possible_same_pairs(conn, method_version=DEFAULT_METHOD_VERSION) == []
    assert active_possible_same_pairs(conn, method_version="possible-same-v2") == [pair]
    _retract(conn, pair, method_version="possible-same-v2")
    assert active_possible_same_pairs(conn) == []


def test_backdated_state_changes_do_not_move_audit_time_backwards(conn, pair):
    _upsert(conn, pair)
    _retract(conn, pair, now=150)
    assert _rows(conn)[0]["updated_at"] == _rows(conn)[0]["retracted_at"] == 200
    _upsert(conn, pair, now=100)
    assert _rows(conn)[0]["updated_at"] == 200
    assert _rows(conn)[0]["created_at"] == 200


@pytest.mark.parametrize("operation", [_upsert, _retract])
def test_missing_endpoints_and_self_pairs_fail_without_side_effects(
    conn, pair, operation
):
    with pytest.raises(KeyError):
        operation(conn, (pair[0], "00000000-0000-0000-0000-000000000000"))
    with pytest.raises(EventCoreConflictError):
        operation(conn, (pair[0], pair[0]))
    assert _rows(conn) == []
    assert not conn.in_transaction


def test_merged_endpoint_is_not_redirected_and_original_relation_can_be_retracted(
    conn, pair
):
    target = _event(conn, "merge-target")
    _upsert(conn, pair)
    merge_events(conn, pair[0], target, reason="unrelated hard merge", now=250)
    events = conn.execute("SELECT * FROM events ORDER BY event_id").fetchall()
    history = conn.execute("SELECT * FROM event_merge_history").fetchall()
    assert active_possible_same_pairs(conn) == []

    with pytest.raises(EventCoreConflictError):
        _upsert(conn, pair, now=260)
    assert len(_rows(conn)) == 1
    _retract(conn, pair)

    row = _rows(conn)[0]
    assert (row["event_id_lo"], row["event_id_hi"]) == pair
    assert row["status"] == "retracted"
    assert conn.execute("SELECT * FROM events ORDER BY event_id").fetchall() == events
    assert conn.execute("SELECT * FROM event_merge_history").fetchall() == history


def test_active_pair_query_is_pure_read_and_supports_sqlite_row_factory(conn, pair):
    _upsert(conn, pair)
    statements = []
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    conn.set_trace_callback(statements.append)
    try:
        assert active_possible_same_pairs(conn) == [pair]
    finally:
        conn.set_trace_callback(None)
        conn.execute("PRAGMA query_only = OFF")
    assert not conn.in_transaction
    assert not any(
        sql.lstrip().upper().startswith(("BEGIN", "SAVEPOINT", "CREATE", "UPDATE"))
        for sql in statements
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"reason_codes": []},
        {"reason_codes": [" "]},
        {"reason_codes": ["anchor", None]},
        {"reason_codes": "anchor"},
        {"evidence_fingerprint": ""},
        {"evidence_fingerprint": "g" * 64},
        {"actor": ""},
        {"method_version": ""},
        {"now": -1},
        {"now": True},
    ],
)
def test_invalid_inputs_fail_closed(conn, pair, changes):
    with pytest.raises((TypeError, ValueError)):
        _upsert(conn, pair, **changes)
    assert _rows(conn) == []
    assert not conn.in_transaction


@pytest.mark.parametrize(
    "assignments",
    [
        "event_id_lo = event_id_hi",
        "event_id_lo = event_id_hi, event_id_hi = event_id_lo",
        "event_id_lo = '00000000-0000-0000-0000-000000000000'",
        "status = 'unknown'",
        "status = 'retracted', retracted_at = NULL",
        "evidence_fingerprint = ''",
    ],
)
def test_database_constraints_reject_invalid_relations(conn, pair, assignments):
    _upsert(conn, pair)
    before = _rows(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(f"UPDATE {TABLE} SET {assignments}")
    conn.rollback()
    assert _rows(conn) == before
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("operation", ["insert", "update", "retract", "tombstone"])
@pytest.mark.parametrize("nested", [False, True])
def test_after_write_failure_rolls_back_relation_and_trigger_side_effects(
    conn, pair, operation, nested
):
    if operation in ("update", "retract"):
        _upsert(conn, pair)
    before = _rows(conn)
    conn.execute("CREATE TABLE probe (value TEXT)")
    conn.execute("CREATE TABLE caller_work (value TEXT)")
    sql_operation = "UPDATE" if operation in ("update", "retract") else "INSERT"
    conn.execute(
        f"CREATE TRIGGER fail_relation AFTER {sql_operation} ON {TABLE} "
        "BEGIN INSERT INTO probe VALUES ('partial side effect'); "
        "SELECT RAISE(FAIL, 'injected after-write failure'); END"
    )
    conn.commit()
    if nested:
        conn.execute("INSERT INTO caller_work VALUES ('keep pending caller work')")

    with pytest.raises(sqlite3.IntegrityError, match="injected after-write failure"):
        if operation in ("retract", "tombstone"):
            _retract(conn, pair)
        else:
            _upsert(conn, pair, evidence_fingerprint=REVISED_FINGERPRINT, now=250)

    assert _rows(conn) == before
    assert conn.execute("SELECT * FROM probe").fetchall() == []
    assert conn.in_transaction is nested
    expected = [("keep pending caller work",)] if nested else []
    assert conn.execute("SELECT * FROM caller_work").fetchall() == expected
    conn.execute("DROP TRIGGER fail_relation")
    _upsert(conn, pair, evidence_fingerprint=REVISED_FINGERPRINT, now=400)
    assert active_possible_same_pairs(conn) == [pair]
    if nested:
        assert conn.in_transaction
        conn.rollback()
        assert _rows(conn) == before
        assert conn.execute("SELECT * FROM caller_work").fetchall() == []


@pytest.mark.parametrize("operation", ["insert", "update", "retract", "reactivate"])
def test_successful_operation_remains_subject_to_caller_rollback(conn, pair, operation):
    if operation != "insert":
        _upsert(conn, pair)
    if operation == "reactivate":
        _retract(conn, pair)
    before = _rows(conn)
    conn.execute("BEGIN")
    if operation == "retract":
        _retract(conn, pair)
    else:
        _upsert(conn, pair, evidence_fingerprint=REVISED_FINGERPRINT, now=400)
    assert conn.in_transaction
    assert _rows(conn) != before
    conn.rollback()
    assert _rows(conn) == before


class _FailingCommitConnection(sqlite3.Connection):
    fail_commit = False

    def commit(self):
        if self.fail_commit:
            raise sqlite3.OperationalError("injected commit failure")
        return super().commit()


@pytest.mark.parametrize("operation", ["insert", "retract", "initialize"])
def test_commit_failure_rolls_back_owned_transaction(operation):
    connection = sqlite3.connect(":memory:", factory=_FailingCommitConnection)
    try:
        init_event_core_schema(connection)
        pair = tuple(sorted((_event(connection, "left"), _event(connection, "right"))))
        if operation != "initialize":
            init_event_possible_same_schema(connection)
        if operation == "retract":
            _upsert(connection, pair)
        before = list(connection.iterdump())
        connection.fail_commit = True

        with pytest.raises(sqlite3.OperationalError, match="injected commit failure"):
            if operation == "initialize":
                init_event_possible_same_schema(connection)
            elif operation == "retract":
                _retract(connection, pair)
            else:
                _upsert(connection, pair)

        assert not connection.in_transaction
        assert list(connection.iterdump()) == before
    finally:
        connection.close()


def test_owned_transaction_persists_across_connection_reopen(tmp_path):
    path = tmp_path / "possible-same.db"
    with sqlite3.connect(path) as connection:
        init_event_core_schema(connection)
        init_event_possible_same_schema(connection)
        pair = tuple(sorted((_event(connection, "left"), _event(connection, "right"))))
        _upsert(connection, pair)
        assert not connection.in_transaction
    with sqlite3.connect(path) as connection:
        assert active_possible_same_pairs(connection) == [pair]
        _retract(connection, pair)
        assert not connection.in_transaction
    with sqlite3.connect(path) as connection:
        assert active_possible_same_pairs(connection) == []
        assert _rows(connection)[0]["status"] == "retracted"
