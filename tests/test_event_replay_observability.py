import hashlib

import pytest

from core.source_contract import ARTICLE_CLAIM_PREFIX


@pytest.fixture
def database():
    from db import database as database_module

    database_module.init_db()
    return database_module


def _claim(key):
    return ARTICLE_CLAIM_PREFIX + hashlib.sha256(key.encode()).hexdigest()


def _seed_base_evidence(conn, key: str, *, occurred_at: int = 100, legacy=False):
    from db.event_core import resolve_or_create_event, upsert_event_evidence

    event_id = resolve_or_create_event(
        conn,
        {"quality-test": key},
        title=f"事件质量 {key}",
        event_type="测试事件",
        direction="中性",
        priority=7.0,
        occurred_at=occurred_at,
        available_at=occurred_at + 10,
        strategy_version="quality-test-v1",
        model_version="quality-test-v1",
        now=occurred_at + 10,
    )
    evidence_id = upsert_event_evidence(
        conn,
        event_id,
        source_uri=f"https://example.com/{key}",
        claim_key=f"claim:{key}" if legacy else _claim(key),
        claim_text=f"事件质量 {key}",
        excerpt="冻结证据",
        snapshot_text=f"事件质量 {key}\n冻结证据",
        stance="supports",
        reliability=0.9,
        observed_at=occurred_at + 10,
        now=occurred_at + 10,
    )
    return event_id, evidence_id


def _versions(conn, event_id: str, evidence_id: str) -> tuple[int, int]:
    event_version = int(
        conn.execute(
            "SELECT version FROM events WHERE event_id = ?", (event_id,)
        ).fetchone()[0]
    )
    evidence_version = int(
        conn.execute(
            "SELECT version FROM event_evidence WHERE evidence_id = ?",
            (evidence_id,),
        ).fetchone()[0]
    )
    return event_version, evidence_version


def test_empty_snapshot_is_clear_without_claiming_effectiveness(
    database, monkeypatch
):
    import services.event_replay_observability as observability

    monkeypatch.setattr(
        observability,
        "_mapping_contract_version",
        lambda _conn: ("asset-map:quality-test", 0),
    )
    with database.get_connection() as conn:
        conn.execute("BEGIN")
        snapshot = observability.collect_event_replay_observability(
            conn, sampled_at=1_000
        )
        conn.rollback()

    assert snapshot["state"] == "clear"
    assert snapshot["mapping_dirty_roots"] == 0
    assert snapshot["mapping_queue_membership_token"] == 0
    assert snapshot["graph_dirty_roots"] == 0
    assert snapshot["graph_queue_membership_token"] == 0
    assert snapshot["eligible_evidence"] == 0
    assert snapshot["coverage_ratio"] == 1.0
    assert "有效" not in snapshot["state_label"]


def test_child_markers_are_counted_once_at_the_canonical_root(
    database, monkeypatch
):
    import services.event_replay_observability as observability
    from db.event_core import merge_events

    monkeypatch.setattr(
        observability,
        "_mapping_contract_version",
        lambda _conn: ("asset-map:quality-test", 0),
    )
    with database.get_connection() as conn:
        root, _root_evidence = _seed_base_evidence(
            conn, "root", occurred_at=100
        )
        child, _child_evidence = _seed_base_evidence(
            conn, "child", occurred_at=200
        )
        merge_events(conn, child, root, reason="quality-test", now=300)
        conn.execute("DELETE FROM event_mapping_replay_dirty_roots")
        conn.execute("DELETE FROM event_similarity_replay_dirty_roots")
        conn.execute(
            "INSERT INTO event_mapping_replay_dirty_roots "
            "(root_event_id, reason, dirty_at) VALUES (?, 'test', 400)",
            (child,),
        )
        conn.execute(
            "INSERT INTO event_mapping_replay_dirty_roots "
            "(root_event_id, reason, dirty_at) VALUES (?, 'test', 450)",
            (root,),
        )
        conn.execute(
            "INSERT INTO event_similarity_replay_dirty_roots "
            "(root_event_id, generation, dirty_at) VALUES (?, 1, 500)",
            (child,),
        )
        snapshot = observability.collect_event_replay_observability(
            conn, sampled_at=1_000
        )
        mapping_token = snapshot["mapping_queue_membership_token"]
        graph_token = snapshot["graph_queue_membership_token"]
        conn.execute(
            "UPDATE event_mapping_replay_dirty_roots SET dirty_at = 900"
        )
        conn.execute(
            "UPDATE event_similarity_replay_dirty_roots "
            "SET dirty_at = 900, generation = generation + 1"
        )
        refreshed = observability.collect_event_replay_observability(
            conn, sampled_at=1_000
        )

    assert snapshot["state"] == "pending"
    assert snapshot["mapping_dirty_roots"] == 1
    assert snapshot["mapping_dirty_oldest_age_seconds"] == 600
    assert mapping_token > 0
    assert refreshed["mapping_queue_membership_token"] == mapping_token
    assert snapshot["graph_dirty_roots"] == 1
    assert snapshot["graph_dirty_oldest_age_seconds"] == 500
    assert graph_token > 0
    assert refreshed["graph_queue_membership_token"] == graph_token


@pytest.mark.parametrize("failure_time", [200, 400])
def test_live_generation_terminal_survives_an_isolated_failure(
    database, monkeypatch, failure_time
):
    import services.event_replay_observability as observability
    from db.event_core import record_event_mapping_replay

    contract = "asset-map:quality-test"
    monkeypatch.setattr(
        observability,
        "_mapping_contract_version",
        lambda _conn: (contract, 0),
    )
    with database.get_connection() as conn:
        event_id, evidence_id = _seed_base_evidence(conn, "superseded")
        event_version, evidence_version = _versions(
            conn, event_id, evidence_id
        )
        record_event_mapping_replay(
            conn,
            evidence_id,
            contract,
            evidence_version=evidence_version,
            root_event_id=event_id,
            root_event_version=event_version,
            input_fingerprint="a" * 64,
            output_fingerprint="0" * 64,
            status="failed",
            failure_code="deterministic_error",
            now=failure_time,
        )
        record_event_mapping_replay(
            conn,
            evidence_id,
            contract,
            evidence_version=evidence_version,
            root_event_id=event_id,
            root_event_version=event_version,
            input_fingerprint="b" * 64,
            output_fingerprint="1" * 64,
            status="no_match",
            now=300,
        )
        conn.execute("DELETE FROM event_mapping_replay_dirty_roots")
        snapshot = observability.collect_event_replay_observability(
            conn, sampled_at=1_000
        )

    assert snapshot["terminal_evidence"] == 1
    assert snapshot["settled_evidence"] == 1
    assert snapshot["unsettled_evidence"] == 0
    assert snapshot["failed_evidence"] == 0
    assert snapshot["state"] == "clear"


def test_current_version_and_dirty_state_gate_settled_coverage(
    database, monkeypatch
):
    import services.event_replay_observability as observability
    from db.event_core import record_event_mapping_replay, upsert_event_evidence

    contract = "asset-map:quality-test"
    monkeypatch.setattr(
        observability,
        "_mapping_contract_version",
        lambda _conn: (contract, 0),
    )
    with database.get_connection() as conn:
        event_id, evidence_id = _seed_base_evidence(conn, "versioned")
        event_version, evidence_version = _versions(
            conn, event_id, evidence_id
        )
        record_event_mapping_replay(
            conn,
            evidence_id,
            contract,
            evidence_version=evidence_version,
            root_event_id=event_id,
            root_event_version=event_version,
            input_fingerprint="c" * 64,
            output_fingerprint="2" * 64,
            status="no_match",
            now=200,
        )
        conn.execute("DELETE FROM event_mapping_replay_dirty_roots")
        settled = observability.collect_event_replay_observability(
            conn, sampled_at=1_000
        )
        upsert_event_evidence(
            conn,
            event_id,
            source_uri="https://example.com/versioned",
            claim_key=_claim("versioned"),
            claim_text="事件质量 versioned 更新",
            excerpt="冻结证据更新",
            snapshot_text="事件质量 versioned\n冻结证据",
            stance="supports",
            reliability=0.9,
            observed_at=110,
            now=400,
        )
        conn.execute(
            "UPDATE event_mapping_replay_dirty_roots SET dirty_at = 500 "
            "WHERE root_event_id = ?",
            (event_id,),
        )
        pending = observability.collect_event_replay_observability(
            conn, sampled_at=1_000
        )

    assert settled["settled_evidence"] == 1
    assert pending["terminal_evidence"] == 0
    assert pending["settled_evidence"] == 0
    assert pending["unsettled_evidence"] == 1
    assert pending["mapping_dirty_roots"] == 1
    assert pending["state"] == "pending"


def test_exhausted_latest_generation_is_visible_and_blocked(
    database, monkeypatch
):
    import services.event_replay_observability as observability
    from db.event_core import record_event_mapping_replay

    contract = "asset-map:quality-test"
    monkeypatch.setattr(
        observability,
        "_mapping_contract_version",
        lambda _conn: (contract, 0),
    )
    with database.get_connection() as conn:
        event_id, evidence_id = _seed_base_evidence(conn, "exhausted")
        event_version, evidence_version = _versions(
            conn, event_id, evidence_id
        )
        for attempt in range(3):
            assert record_event_mapping_replay(
                conn,
                evidence_id,
                contract,
                evidence_version=evidence_version,
                root_event_id=event_id,
                root_event_version=event_version,
                input_fingerprint="d" * 64,
                output_fingerprint="0" * 64,
                status="failed",
                failure_code="deterministic_error",
                now=200 + attempt,
            ) == attempt + 1
        conn.execute("DELETE FROM event_mapping_replay_dirty_roots")
        snapshot = observability.collect_event_replay_observability(
            conn, sampled_at=1_000
        )
        record_event_mapping_replay(
            conn, evidence_id, contract,
            evidence_version=evidence_version, root_event_id=event_id,
            root_event_version=event_version, input_fingerprint="e" * 64,
            output_fingerprint="1" * 64, status="no_match", now=300,
        )
        mixed = observability.collect_event_replay_observability(conn, sampled_at=1_000)

    assert snapshot["failed_evidence"] == 1
    assert snapshot["exhausted_groups"] == 1
    assert snapshot["state"] == "blocked"
    assert mixed["terminal_evidence"] == 1
    assert mixed["settled_evidence"] == 0
    assert mixed["state"] == "blocked"


def test_missing_schema_fails_soft_and_prometheus_never_reports_zero_green(
    database,
):
    import services.event_replay_observability as observability

    with database.get_connection() as conn:
        conn.execute("DROP TABLE event_similarity_replay_dirty_roots")
        snapshot = observability.safe_collect_event_replay_observability(
            conn, sampled_at=1_000
        )

    metrics = observability.prometheus_event_replay_metrics(snapshot)
    assert snapshot["state"] == "unknown"
    assert metrics["observability_ok"] == 0
    assert metrics["mapping_dirty_roots"] == -1
    assert metrics["coverage_ratio"] == -1


def test_observer_does_not_create_database(tmp_path, monkeypatch):
    from db import database
    from services.event_replay_observability import load_event_replay_observability

    missing = tmp_path / "missing.sqlite"
    monkeypatch.setattr(database, "DB_PATH", str(missing))
    assert load_event_replay_observability()["state"] == "unknown"
    assert not missing.exists()


def test_snapshot_uses_read_only_transaction(database, monkeypatch):
    import services.event_replay_observability as observability

    def check_contract(conn):
        assert conn.in_transaction
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 250
        return "asset-map:quality-test", 0

    monkeypatch.setattr(observability, "_mapping_contract_version", check_contract)
    assert observability.load_event_replay_observability()["state"] == "clear"


def test_legacy_markers_are_excluded_and_live_reads_never_reuse_a_snapshot(database):
    from services.event_replay_observability import load_event_replay_observability

    with database.get_connection() as conn:
        _seed_base_evidence(conn, "old", legacy=True)
        conn.execute("DELETE FROM event_similarity_replay_dirty_roots")
        conn.commit()
    first = load_event_replay_observability()
    assert first["eligible_evidence"] == first["mapping_dirty_roots"] == 0
    with database.get_connection() as conn:
        _seed_base_evidence(conn, "new")
        conn.commit()
    second = load_event_replay_observability()
    assert second["eligible_evidence"] == second["mapping_dirty_roots"] == 1


@pytest.mark.parametrize("change, settled", [
    ("rules", 1), ("no-rules", 1), ("master", 0), ("writer", 0),
])
def test_ledger_uses_live_generation_rules(database, change, settled):
    from db.event_core import record_event_mapping_replay
    from services import event_enrichment, event_replay_observability

    with database.get_connection() as conn:
        root, evidence = _seed_base_evidence(conn, "rules")
        version, evidence_version = _versions(conn, root, evidence)
        live, _ = event_enrichment._mapping_contract_version(conn)
        prefix, master = live.rsplit(":master-", 1)
        writer = prefix.rsplit(":rules-", 1)[0]
        contract = {
            "rules": f"{writer}:rules-other:master-{master}",
            "no-rules": f"{writer}:master-{master}",
            "master": f"{prefix}:master-changed",
            "writer": f"{writer.split(':writer-')[0]}:master-{master}",
        }[change]
        record_event_mapping_replay(
            conn, evidence, contract,
            evidence_version=evidence_version, root_event_id=root,
            root_event_version=version, input_fingerprint="a" * 64,
            output_fingerprint="0" * 64, status="no_match", now=300,
        )
        conn.execute("DELETE FROM event_mapping_replay_dirty_roots")
        snapshot = event_replay_observability.collect_event_replay_observability(conn)
        assert snapshot["eligible_evidence"] == 1
        assert snapshot["settled_evidence"] == settled
