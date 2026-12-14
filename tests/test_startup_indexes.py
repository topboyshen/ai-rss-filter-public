"""Differential tests against SQLite, including the parts outside event core."""
from contextlib import closing, contextmanager
import sqlite3

import pytest

from db import startup_indexes as plan


@contextmanager
def _reading(conn):
    conn.execute("PRAGMA query_only=ON")
    conn.execute("BEGIN")
    try:
        yield
    finally:
        conn.rollback()
        conn.execute("PRAGMA query_only=OFF")


@pytest.fixture
def db():
    # Keep these tables independent of the production DDL. The additional
    # payload columns, business triggers and CHECKs are irrelevant to FKs.
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")  # Deliberately insert orphans.
        conn.executescript("""
            CREATE TABLE events(event_id TEXT COLLATE NOCASE PRIMARY KEY, version INTEGER,
                first_seen_at INTEGER, last_seen_at INTEGER, available_at INTEGER,
                merge_state TEXT, merged_into TEXT REFERENCES events(event_id) ON DELETE RESTRICT);
            CREATE TABLE securities(security_id TEXT PRIMARY KEY);
            CREATE TABLE event_identities(event_id TEXT REFERENCES events(event_id) ON DELETE RESTRICT);
            CREATE TABLE event_securities(mapping_id TEXT PRIMARY KEY,
                event_id TEXT REFERENCES events(event_id) ON DELETE RESTRICT,
                security_id TEXT REFERENCES securities(security_id) ON DELETE RESTRICT,
                revision INTEGER, created_at INTEGER, mapping_version TEXT, confidence REAL,
                relevance REAL, expected_gap REAL, UNIQUE(mapping_id,event_id,security_id,revision));
            CREATE TABLE event_evidence(evidence_id TEXT PRIMARY KEY, mapping_id TEXT,
                event_id TEXT REFERENCES events(event_id) ON DELETE RESTRICT,
                security_id TEXT REFERENCES securities(security_id) ON DELETE RESTRICT,
                mapping_revision INTEGER,
                FOREIGN KEY(mapping_id,event_id,security_id,mapping_revision)
                REFERENCES event_securities(mapping_id,event_id,security_id,revision) ON DELETE RESTRICT);
            CREATE TABLE event_mapping_replay_ledger(
                evidence_id TEXT REFERENCES event_evidence(evidence_id) ON DELETE RESTRICT,
                root_event_id TEXT REFERENCES events(event_id) ON DELETE RESTRICT,
                PRIMARY KEY(evidence_id,root_event_id)) WITHOUT ROWID;
            CREATE TABLE event_similarities(
                event_id TEXT REFERENCES events(event_id) ON DELETE RESTRICT,
                similar_event_id TEXT REFERENCES events(event_id) ON DELETE RESTRICT);
            CREATE TABLE backtest_signals(id INTEGER PRIMARY KEY, event_id TEXT, event_version INTEGER,
                event_mapping_id TEXT, available_at INTEGER, recorded_at INTEGER, mapping_version TEXT);
            CREATE TABLE backtest_signal_securities(
                ledger_signal_id INTEGER REFERENCES backtest_signals(id) ON DELETE RESTRICT,
                mapping_id TEXT, event_id TEXT, security_id TEXT, mapping_revision INTEGER,
                signal_available_at INTEGER, captured_at INTEGER,
                FOREIGN KEY(mapping_id,event_id,security_id,mapping_revision)
                REFERENCES event_securities(mapping_id,event_id,security_id,revision) ON DELETE RESTRICT,
                PRIMARY KEY(ledger_signal_id,mapping_id)) WITHOUT ROWID;
            CREATE TABLE news_cache(event_id TEXT, event_version INTEGER, direction TEXT, title TEXT,
                link TEXT, feed_url TEXT, created_at INTEGER);
            CREATE TABLE integration_signal_outbox(
                seq INTEGER PRIMARY KEY, domain_event_id TEXT, event_version INTEGER,
                event_mapping_id TEXT);
            CREATE TABLE event_mapping_dimension_repairs(
                legacy_mapping_id TEXT REFERENCES event_securities(mapping_id) ON DELETE RESTRICT,
                replacement_mapping_id TEXT REFERENCES event_securities(mapping_id) ON DELETE RESTRICT);
            CREATE TABLE event_merge_history(
                source_event_id TEXT REFERENCES events(event_id) ON DELETE RESTRICT,
                target_event_id TEXT REFERENCES events(event_id) ON DELETE RESTRICT);
            CREATE TABLE event_outcomes(
                mapping_id TEXT, event_id TEXT REFERENCES events(event_id) ON DELETE RESTRICT,
                security_id TEXT REFERENCES securities(security_id) ON DELETE RESTRICT,
                mapping_revision INTEGER, benchmark_security_id TEXT REFERENCES securities(security_id)
                ON DELETE RESTRICT, FOREIGN KEY(mapping_id,event_id,security_id,mapping_revision)
                REFERENCES event_securities(mapping_id,event_id,security_id,revision) ON DELETE RESTRICT);
            INSERT INTO events(event_id) VALUES ('e'), ('other');
            INSERT INTO securities VALUES ('s'), ('alternative');
            INSERT INTO event_securities(mapping_id,event_id,security_id,revision) VALUES ('m','e','s',1);
            INSERT INTO event_evidence VALUES ('ev','m','e','s',1);
            INSERT INTO backtest_signals(id) VALUES (10);
        """)
        for statement in plan.INDEX_SQL:
            conn.execute(statement)
        yield conn


def _check(db, expected, *, indexed=True):
    with _reading(db):
        assert plan.available(db) is indexed
        assert (db.execute("PRAGMA foreign_key_check").fetchone() is None) is expected
        old = db.total_changes
        assert plan.foreign_keys_ok(db) is expected
        assert db.in_transaction and db.total_changes == old


def test_full_known_plan_and_native_writes(db):
    trace = []
    db.set_trace_callback(trace.append)
    _check(db, True)
    for table in plan._CHILD_INDEX:
        assert any(f'FROM main."{table}" AS c' in sql and "NOT EXISTS" in sql for sql in trace)
    trace.clear()
    db.execute("BEGIN IMMEDIATE")
    try:
        assert plan.has_layout(db) and not plan.available(db)
        assert plan.foreign_keys_ok(db)
        assert "PRAGMA foreign_key_check" in trace
        assert not any("NOT EXISTS" in sql for sql in trace)
    finally:
        db.rollback()


@pytest.mark.parametrize("mutation", [
    "UPDATE events SET merged_into='missing' WHERE event_id='e'",
    "INSERT INTO event_identities VALUES ('missing')",
    "INSERT INTO event_securities(mapping_id,event_id,security_id,revision) VALUES ('o','missing','s',1)",
    "INSERT INTO event_securities(mapping_id,event_id,security_id,revision) VALUES ('o','e','missing',1)",
    "INSERT INTO event_evidence VALUES ('x',NULL,'missing',NULL,NULL)",
    "INSERT INTO event_evidence VALUES ('x',NULL,'e','missing',NULL)",
    "UPDATE event_evidence SET mapping_revision=2",
    "UPDATE event_evidence SET security_id='alternative'",
    "UPDATE event_evidence SET event_id='other'",
    "UPDATE event_evidence SET mapping_id='missing'",
    "INSERT INTO event_mapping_replay_ledger VALUES ('missing','e')",
    "INSERT INTO event_mapping_replay_ledger VALUES ('ev','missing')",
    "INSERT INTO event_similarities VALUES ('e','missing')",
    "INSERT INTO event_similarities VALUES ('missing','e')",
    "INSERT INTO backtest_signal_securities VALUES (11,'m','e','s',1,30,20)",
    "INSERT INTO backtest_signal_securities VALUES (10,'m','e','s',2,30,20)",
    "INSERT INTO event_mapping_dimension_repairs VALUES ('missing',NULL)",
    "INSERT INTO event_mapping_dimension_repairs VALUES ('m','missing')",
    "INSERT INTO event_merge_history VALUES ('e','missing')",
    "INSERT INTO event_merge_history VALUES ('missing','e')",
    "INSERT INTO event_outcomes VALUES ('m','e','s',1,'missing')",
    "INSERT INTO event_outcomes VALUES ('m','e','s',2,NULL)",
    "INSERT INTO event_outcomes VALUES (NULL,'missing','s',NULL,NULL)",
    "INSERT INTO event_outcomes VALUES (NULL,'e','missing',NULL,NULL)",
])
def test_every_reference_rejects_orphans(db, mutation):
    db.execute(mutation)
    _check(db, False)


def test_parent_collation_null_components_and_integer_affinity(db):
    db.executescript("""
        INSERT INTO event_identities VALUES ('E');
        INSERT INTO event_mapping_dimension_repairs VALUES (NULL,NULL);
        INSERT INTO event_evidence VALUES ('extra','absent','e',NULL,1);
        INSERT INTO event_evidence VALUES ('partial','absent','e','s',NULL);
        INSERT INTO event_evidence VALUES ('unbound',NULL,NULL,NULL,NULL);
        INSERT INTO backtest_signal_securities VALUES ('010','m','e','s','01',30,20);
        INSERT INTO event_mapping_replay_ledger VALUES ('ev','E');
    """)
    _check(db, True)
    # The mapping's event_id uses BINARY although the events PK uses NOCASE.
    db.execute("UPDATE event_evidence SET event_id='E' WHERE evidence_id='ev'")
    _check(db, False)


def test_text_parent_never_inherits_numeric_child_affinity(db):
    db.executescript("""
        DROP TABLE event_identities;
        CREATE TABLE event_identities(
            event_id INTEGER REFERENCES events(event_id) ON DELETE RESTRICT);
        INSERT INTO event_identities VALUES (1);
        INSERT INTO events(event_id) VALUES ('01');
    """)
    db.execute(next(sql for sql in plan.INDEX_SQL if " ON event_identities(" in sql))
    # A plain SQL comparison coerces the parent to a number and finds a
    # false match. Foreign keys apply the TEXT affinity of the parent.
    assert db.execute("SELECT count(*) FROM events p JOIN event_identities c ON p.event_id=c.event_id").fetchone()[0] == 1
    _check(db, False)
    db.execute("INSERT INTO events(event_id) VALUES ('1')")
    _check(db, True)


def test_indexed_check_uses_fresh_snapshot_after_equal_count_change(db):
    _check(db, True)
    db.execute("UPDATE event_evidence SET mapping_revision=9")
    _check(db, False)
    db.execute("UPDATE event_evidence SET mapping_revision=1")
    _check(db, True)


@pytest.mark.parametrize("ddl", [
    "CREATE TABLE extra(k INTEGER REFERENCES backtest_signals)",
    "CREATE TABLE extension(k TEXT REFERENCES events(event_id))",
    "CREATE TABLE [child with spaces](k INTEGER REFERENCES backtest_signals)",
])
def test_additional_tables_are_still_checked(db, ddl):
    db.execute(ddl)
    table = ddl.split("TABLE ")[1].split("(")[0]
    db.execute(f"INSERT INTO {table} VALUES(42)")
    _check(db, False)


def test_unexpected_reference_on_known_table_gets_native_scan(db):
    db.execute("ALTER TABLE event_evidence ADD COLUMN extra INTEGER REFERENCES backtest_signals")
    db.execute("UPDATE event_evidence SET extra=9")
    _check(db, False)


def test_mismatched_parent_definition_fails_even_for_empty_table(db):
    db.execute("CREATE TABLE ext(x REFERENCES events(version))")
    with _reading(db), pytest.raises(sqlite3.OperationalError, match="foreign key mismatch"):
        plan.foreign_keys_ok(db)


@pytest.mark.parametrize("alter", [
    "DROP INDEX idx_startup_key",
    "DROP INDEX idx_startup_key; CREATE INDEX idx_startup_key ON event_evidence(evidence_id) WHERE 0",
    "CREATE TEMP TABLE event_identities(k TEXT)",
    "ATTACH DATABASE ':memory:' AS other",
])
def test_unsupported_shapes_revert_to_full_native_scan(db, alter):
    db.execute("INSERT INTO event_identities VALUES('missing')")
    db.executescript(alter)
    _check(db, False, indexed=False)


def test_interrupted_scan_cannot_pass(db):
    with _reading(db):
        db.set_progress_handler(lambda: 1, 1)
        with pytest.raises(sqlite3.OperationalError, match="interrupted"):
            plan.foreign_keys_ok(db)
        db.set_progress_handler(None, 0)


@pytest.mark.parametrize("events", [
    [("a", "merged", "b"), ("b", "active", None)],
    [("a", "merged", "b"), ("b", "merged", "c"), ("c", "active", None)],
    [("a", "merged", "B"), ("b", "active", None)],
    [("a", "merged", "a")],
    [("a", "merged", "b"), ("b", "merged", "a")],
    [("a", "merged", "x"), ("b", "invalid", None)],
    [("a", "merged", "b"), ("b", "active", "x")],
    [(" a ", "merged", "b"), ("b", "active", None)],
    [("a", "merged", ""), ("", "active", None)],
    [(str(n), "merged", str(n + 1)) for n in range(64)] + [("64", "active", None)],
])
def test_covering_merge_checks_preserve_the_original_result_and_error_order(db, events):
    from db import event_core

    db.execute("DELETE FROM events")
    db.executemany("INSERT INTO events(event_id,merge_state,merged_into) VALUES(?,?,?)", events)
    with _reading(db):
        before = db.total_changes
        try:
            event_core.verify_event_merge_chains(db)
        except (KeyError, ValueError, event_core.EventCoreConflictError) as original:
            with pytest.raises(type(original)) as observed:
                event_core.verify_event_merge_chains(db, indexed=True)
            assert original.args == observed.value.args
        else:
            trace = []
            db.set_trace_callback(trace.append)
            event_core.verify_event_merge_chains(db, indexed=True)
            assert "INDEXED BY idx_startup_events" in trace[0]
            if len(events) == 2 and events[0][2] == "b":
                assert len(trace) == 1
        assert db.in_transaction and db.total_changes == before


@pytest.mark.parametrize("change", [
    "UPDATE backtest_signal_securities SET mapping_revision = 2",
    "UPDATE backtest_signal_securities SET signal_available_at = 31",
    "UPDATE backtest_signal_securities SET captured_at = 19",
    "UPDATE backtest_signals SET event_id = 'other'",
    "UPDATE backtest_signals SET mapping_version = 'v2'",
    "UPDATE event_securities SET created_at = 25",
    "DELETE FROM backtest_signals",
    "DELETE FROM event_securities",
])
def test_ordered_frozen_scan_still_checks_every_snapshot_field(db, change):
    from db import event_migration as migration

    db.executescript("""
        UPDATE backtest_signals SET event_id='e', available_at=30, recorded_at=20, mapping_version='v1';
        UPDATE event_securities SET created_at=10, mapping_version='v1';
        INSERT INTO backtest_signal_securities VALUES (10, 'm', 'e', 's', 1, 30, 20);
    """)
    triggers = {f"trg_backtest_signal_securities_{action}" for action in ("insert", "update", "delete")}
    with _reading(db):
        assert plan.available(db)
        trace = []
        db.set_trace_callback(trace.append)
        assert migration._validate_stable_frozen_mappings(db, 1, triggers, indexed=True) == 1
        assert any("AS frozen INDEXED BY idx_startup_signal" in sql and
                   "AS signal INDEXED BY idx_startup_capture" in sql for sql in trace)
    db.execute(change)
    with _reading(db):
        before = db.total_changes
        for indexed in (False, True):
            with pytest.raises(RuntimeError, match="invalid snapshot"):
                migration._validate_stable_frozen_mappings(db, 1, triggers, indexed=indexed)
        assert db.in_transaction and db.total_changes == before


@pytest.mark.parametrize("readonly", [False, True])
@pytest.mark.parametrize("action", ["clean", "interrupted", "changed", "escaped", "ddl", "transaction"])
def test_guarded_validation_never_changes_the_callers_mode(db, readonly, action):
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("BEGIN IMMEDIATE")
    db.execute(f"PRAGMA query_only={int(readonly)}")
    try:
        def validate():
            with plan.validation_only(db, enabled=True):
                assert plan.available(db) and plan.foreign_keys_ok(db)
                if action == "interrupted":
                    raise sqlite3.OperationalError("interrupted")
                if action == "transaction":
                    db.execute("ROLLBACK")
                if action in ("changed", "escaped", "ddl"):
                    db.execute("PRAGMA query_only=OFF")
                    if action == "escaped":
                        return
                    if action == "changed":
                        db.execute("INSERT INTO event_identities VALUES ('e')")
                    else:
                        db.execute("CREATE TABLE unexpected_object (n)")
                    db.execute("PRAGMA query_only=ON")

        if action == "clean":
            validate()
        elif action == "interrupted":
            with pytest.raises(sqlite3.OperationalError, match="interrupted"):
                validate()
        else:
            with pytest.raises(RuntimeError, match="escaped"):
                validate()
        assert db.execute("PRAGMA query_only").fetchone()[0] == int(readonly)
        assert db.in_transaction == (action != "transaction")
    finally:
        db.rollback()
        db.execute("PRAGMA query_only=OFF")
    assert db.execute("SELECT COUNT(*) FROM event_identities").fetchone()[0] == 0


def test_guard_refuses_missing_enforcement_or_failed_query_only_transition(db):
    db.execute("BEGIN IMMEDIATE")
    with pytest.raises(RuntimeError, match="enforcement"):
        with plan.validation_only(db, enabled=True):
            pytest.fail("foreign keys disabled")
    db.rollback()
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("BEGIN IMMEDIATE")

    def ignore_mode_change(action, key, value, *_):
        if action == sqlite3.SQLITE_PRAGMA and key == "query_only" and value == "ON":
            return sqlite3.SQLITE_IGNORE
        return sqlite3.SQLITE_OK

    db.set_authorizer(ignore_mode_change)
    with pytest.raises(RuntimeError, match="cannot establish"):
        with plan.validation_only(db, enabled=True):
            pytest.fail("query_only did not change")
    db.set_authorizer(None)
    assert db.in_transaction and not plan.available(db)
    db.rollback()


def _mapping_data(db):
    db.executescript("""
        ALTER TABLE backtest_signals ADD COLUMN backtest_symbol TEXT;
        ALTER TABLE backtest_signals ADD COLUMN mapping_confidence REAL;
        ALTER TABLE backtest_signals ADD COLUMN mapping_relevance REAL;
        ALTER TABLE backtest_signals ADD COLUMN expected_gap REAL;
        CREATE INDEX IF NOT EXISTS idx_backtest_signals_mapping ON backtest_signals(event_mapping_id);
        UPDATE event_securities SET confidence=0.9,relevance=2.0;
        UPDATE backtest_signals SET event_id='e',event_mapping_id='m',backtest_symbol='S',
            mapping_confidence=0.9,mapping_relevance=2.0;
        INSERT INTO backtest_signals(id) VALUES (20);
        INSERT INTO backtest_signals(id,event_id,event_mapping_id,backtest_symbol,mapping_confidence,mapping_relevance)
            VALUES (30,'e','m','s',0.0,0.0);
    """)


@pytest.mark.parametrize("index", ["ordinary", "absent", "unrelated", "partial"])
def test_signal_scan_streams_and_keeps_repaired_dimensions(db, index):
    from db.event_migration import _validate_stable_ledger_mappings

    _mapping_data(db)
    if index != "ordinary":
        db.execute("DROP INDEX idx_backtest_signals_mapping")
    if index == "unrelated":
        db.execute("CREATE INDEX idx_backtest_signals_mapping ON backtest_signals(event_id)")
    if index == "partial":
        db.execute("CREATE INDEX idx_backtest_signals_mapping ON backtest_signals(event_mapping_id) WHERE id=10")
    with _reading(db):
        before = db.total_changes
        trace = []
        db.set_trace_callback(trace.append)
        assert _validate_stable_ledger_mappings(db, {"m"}, indexed=True) == 2
        assert any("AS b INDEXED BY idx_backtest_signals_mapping" in sql and
                   "ORDER BY b.event_mapping_id, b.id" in sql for sql in trace) == (index == "ordinary")
        for indexed in (False, True):
            with pytest.raises(RuntimeError, match="frozen revision"):
                _validate_stable_ledger_mappings(db, set(), indexed=indexed)
        assert db.in_transaction and db.total_changes == before


@pytest.mark.parametrize(("mutation", "error"), [
    ("event_id='other'", "mismatched event mapping"),
    ("mapping_confidence=0.4", "frozen revision"),
])
def test_mapping_key_order_reports_the_first_invalid_signal_by_id(db, mutation, error):
    from db.event_migration import _validate_stable_ledger_mappings

    _mapping_data(db)
    db.execute(f"UPDATE backtest_signals SET {mutation} WHERE id=10")
    # This missing mapping sorts first by key and last by signal ID.
    db.execute("UPDATE backtest_signals SET event_mapping_id='a' WHERE id=30")
    with _reading(db):
        trace = []
        db.set_trace_callback(trace.append)
        for indexed in (False, True):
            with pytest.raises(RuntimeError, match=error):
                _validate_stable_ledger_mappings(db, set(), indexed=indexed)
        scans = [sql for sql in trace if sql.startswith("SELECT b.id, b.event_id, b.event_mapping_id")]
        assert [sql.split("ORDER BY ")[1] for sql in scans] == ["b.id", "b.event_mapping_id, b.id", "b.id"]


@pytest.mark.parametrize(("scalar", "tag", "payload"), [
    (None, b"N", b""),
    ("", b"T", b""),
    (b"", b"B", b""),
    ("A\0中文", b"T", "A\0中文".encode("utf-8")),
    ("\ud83d", b"T", b"\xed\xa0\xbd"),
    (b"A\0B", b"B", b"A\0B"),
    (0, b"I", b"0"),
    (-(2**63), b"I", b"-9223372036854775808"),
    (0.0, b"F", b"0x0.0p+0"),
    (-0.0, b"F", b"-0x0.0p+0"),
])
def test_legacy_digest_encoding_preserves_scalar_type_and_byte_length(scalar, tag, payload):
    from db.event_migration import _digest_value

    assert _digest_value(scalar) == tag + len(payload).to_bytes(8, "big") + payload


def test_init_db_reuses_indexed_validation_when_layout_present(database, monkeypatch):
    """Startup must use the reviewed index plan when it is installed."""
    import sqlite3

    from db import startup_indexes

    with sqlite3.connect(database.DB_PATH, isolation_level=None) as conn:
        for statement in startup_indexes.INDEX_SQL:
            conn.execute(statement)

    seen = []
    original_preflight = database._event_core_startup_preflight
    original_verify = database.verify_event_core_backfill_state

    def preflight(conn, *, indexed=False):
        seen.append(("preflight", indexed))
        return original_preflight(conn, indexed=indexed)

    def verify(conn, *, indexed=False):
        seen.append(("verify", indexed))
        return original_verify(conn, indexed=indexed)

    monkeypatch.setattr(database, "_event_core_startup_preflight", preflight)
    monkeypatch.setattr(database, "verify_event_core_backfill_state", verify)
    database.init_db()
    assert ("preflight", True) in seen
    assert ("verify", True) in seen
