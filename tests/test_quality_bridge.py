import hashlib
import json
import sqlite3

import pytest

from db import database
from services.quality_bridge import (
    QualityBridgeError,
    _canonical_json,
    _classify,
    _digest,
    _hash_file,
    _model_is_gpt,
    _same_number,
    build_score_bridge_preview,
)


SOURCE_STRATEGY = "2026-05-19-v2:e924-test:fb-test"
SOURCE_MAPPING = "asset-map:test"
TARGET_STRATEGY = "2026-05-19-v2:e7b-test:fb-test"
TARGET_MAPPING = "asset-map:test"


def _signal(ledger_id, path="llm", *, selected=1):
    return {
        "ledger_signal_id": ledger_id,
        "signal_key": f"signal-{ledger_id}",
        "link": f"https://example.test/{ledger_id}",
        "event_id": None,
        "event_version": 0,
        "available_at": 1_700_000_000 + ledger_id,
        "scored_at": 1_700_000_000 + ledger_id,
        "recorded_at": 1_700_000_000 + ledger_id,
        "score": 8.0 if selected else 4.0,
        "direction": "看多",
        "score_confidence": 0.8,
        "strategy_version": SOURCE_STRATEGY,
        "mapping_version": SOURCE_MAPPING,
        "mapped_theme": "test",
        "backtest_symbol": "sh000300",
        "score_path": path,
        "revision_key": "base",
        "revision_seq": 0,
        "revision_state_key": f"state-{ledger_id}",
        "aggregation_threshold": 7.0,
        "selected": selected,
        "is_similarity_copy": 0,
    }


def _install_live_database(tmp_path, monkeypatch, signals):
    db_path = tmp_path / "cache.db"
    monkeypatch.setattr(database, "DB_PATH", str(db_path))
    database.init_db()
    with database.get_connection() as connection:
        for signal in signals:
            values = dict(signal)
            values["id"] = values.pop("ledger_signal_id")
            names = list(values)
            connection.execute(
                "INSERT INTO backtest_signals (" + ",".join(names) + ") VALUES ("
                + ",".join("?" for _ in names) + ")",
                tuple(values[name] for name in names),
            )
        connection.commit()
    return db_path


def _artifact(tmp_path, signals, provenance):
    path = tmp_path / "e924.sqlite3"
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys=ON")
    connection.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
        CREATE TABLE signals (
            ledger_signal_id INTEGER PRIMARY KEY, signal_key TEXT NOT NULL, link TEXT NOT NULL,
            event_id TEXT, event_version INTEGER NOT NULL, available_at INTEGER NOT NULL,
            scored_at INTEGER NOT NULL, recorded_at INTEGER NOT NULL, score REAL NOT NULL,
            direction TEXT NOT NULL, score_confidence REAL NOT NULL, strategy_version TEXT NOT NULL,
            mapping_version TEXT NOT NULL, mapped_theme TEXT NOT NULL, backtest_symbol TEXT,
            score_path TEXT NOT NULL, revision_key TEXT NOT NULL, revision_seq INTEGER NOT NULL,
            revision_state_key TEXT NOT NULL, aggregation_threshold REAL NOT NULL,
            selected INTEGER NOT NULL, is_similarity_copy INTEGER NOT NULL);
        CREATE TABLE cache_provenance (
            ledger_signal_id INTEGER PRIMARY KEY REFERENCES signals(ledger_signal_id),
            raw_title TEXT, summary TEXT, feed_url TEXT, score_path TEXT, prompt_key TEXT,
            model_name TEXT, stage1_score REAL, stage1_model TEXT, stage2_score REAL,
            stage2_model TEXT, score_confidence REAL, review_reason TEXT, direction TEXT,
            cache_score REAL, cache_strategy_version TEXT);
        CREATE TABLE evidence (
            evidence_id TEXT PRIMARY KEY, ledger_signal_id INTEGER NOT NULL REFERENCES signals(ledger_signal_id),
            event_id TEXT, source_uri TEXT, claim_key TEXT, claim_text TEXT, excerpt TEXT,
            snapshot_hash TEXT, snapshot_text TEXT, observed_at INTEGER, created_at INTEGER, updated_at INTEGER);
        CREATE TABLE frozen_mappings (
            ledger_signal_id INTEGER NOT NULL REFERENCES signals(ledger_signal_id), mapping_id TEXT NOT NULL,
            event_id TEXT NOT NULL, security_id TEXT NOT NULL, mapping_revision INTEGER NOT NULL,
            signal_available_at INTEGER NOT NULL, captured_at INTEGER NOT NULL,
            PRIMARY KEY (ledger_signal_id, mapping_id)) WITHOUT ROWID;
        CREATE TABLE contract_snapshot (
            strategy_version TEXT PRIMARY KEY, base_strategy_version TEXT NOT NULL,
            feedback_profile_hash TEXT NOT NULL, feedback_profile_json TEXT NOT NULL,
            feedback_sample_ids_json TEXT NOT NULL, feedback_snapshot_json TEXT NOT NULL,
            feedback_context TEXT NOT NULL, feedback_context_hash TEXT NOT NULL, created_at INTEGER NOT NULL);
        """
    )
    signal_columns = list(signals[0])
    connection.executemany(
        "INSERT INTO signals (" + ",".join(signal_columns) + ") VALUES ("
        + ",".join("?" for _ in signal_columns) + ")",
        [tuple(signal[column] for column in signal_columns) for signal in signals],
    )
    provenance_columns = ["ledger_signal_id"] + list(next(iter(provenance.values())))
    connection.executemany(
        "INSERT INTO cache_provenance (" + ",".join(provenance_columns) + ") VALUES ("
        + ",".join("?" for _ in provenance_columns) + ")",
        [
            (ledger_id,) + tuple(values[column] for column in provenance_columns[1:])
            for ledger_id, values in provenance.items()
        ],
    )
    metadata = {
        "artifact_schema": "quality-salvage-provenance-v1",
        "counts": {
            "signals": len(signals),
            "cache_provenance": len(provenance),
            "explicit_gpt": sum(
                1
                for values in provenance.values()
                if any(
                    "gpt" in str(values.get(field) or "").casefold()
                    for field in ("model_name", "stage1_model", "stage2_model")
                )
            ),
        },
        "formal_gate_effect": False,
        "population_rule": "latest link×strategy×mapping; non-similarity",
        "preview_only": True,
        "source_mapping_version": SOURCE_MAPPING,
        "source_strategy_version": SOURCE_STRATEGY,
    }
    connection.executemany(
        "INSERT INTO meta (key, value) VALUES (?, ?)",
        [(key, json.dumps(value, ensure_ascii=False)) for key, value in metadata.items()],
    )
    connection.commit()
    connection.close()
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


def _provenance(signal, *, model="kimi-for-coding", strategy=SOURCE_STRATEGY):
    return {
        "raw_title": "title",
        "summary": "summary",
        "feed_url": "https://feed.test",
        "score_path": signal["score_path"],
        "prompt_key": "prompt",
        "model_name": model,
        "stage1_score": signal["score"],
        "stage1_model": model,
        "stage2_score": None,
        "stage2_model": "",
        "score_confidence": signal["score_confidence"],
        "review_reason": "",
        "direction": signal["direction"],
        "cache_score": signal["score"],
        "cache_strategy_version": strategy,
    }


@pytest.mark.parametrize(
    "score_path",
    [
        "llm_safe_neutral_contract",
        "stage2_safe_neutral_contract",
        "llm_safe_neutral_grounding",
        "stage2_safe_neutral_grounding",
    ],
)
def test_quality_bridge_rejects_safe_neutral_resolution(score_path):
    signal = _signal(1, path=score_path, selected=0)

    assert _classify(
        signal,
        _provenance(signal),
        SOURCE_STRATEGY,
    ) == ("unknown", "non_substantive_semantic_resolution")


def test_bridge_import_is_pending_immutable_and_idempotent(tmp_path, monkeypatch):
    signals = [_signal(index) for index in range(1, 5)]
    _install_live_database(tmp_path, monkeypatch, signals)
    provenance = {
        1: _provenance(signals[0]),
        2: {
            **_provenance(signals[1], model="kimi-for-coding"),
            "stage1_model": "gpt-5.6-sol",
            "stage2_model": "kimi-for-coding",
            "score_path": "stage2",
            "model_name": "kimi-for-coding",
            "stage2_score": signals[1]["score"],
        },
        4: _provenance(signals[3], strategy="different-contract"),
    }
    signals[1]["score_path"] = "stage2"
    with database.get_connection() as connection:
        connection.execute(
            "UPDATE backtest_signals SET score_path = 'stage2' WHERE id = 2"
        )
        connection.commit()
    path, sha256 = _artifact(tmp_path, signals, provenance)
    before = path.read_bytes()

    result = build_score_bridge_preview(
        artifact_path=path,
        artifact_sha256=sha256,
        target_strategy_version=TARGET_STRATEGY,
        target_mapping_version=TARGET_MAPPING,
        snapshot_dir=tmp_path / "snapshots",
        created_at=1_800_000_000,
    )

    assert result["created"] is True
    assert result["eligible_count"] == 1
    assert result["ineligible_count"] == 1
    assert result["unknown_count"] == 2
    assert result["explicit_gpt_count"] == 1
    assert result["selected_candidate_count"] == 1
    assert result["approval_status"] == "pending"
    assert result["mode"] == "preview_only"
    assert len(result["invalidation_token"]) == 64
    assert path.read_bytes() == before

    with database.get_connection() as connection:
        reasons = dict(
            connection.execute(
                "SELECT ledger_signal_id, reason_code FROM score_bridge_members "
                "WHERE run_id = ? ORDER BY ledger_signal_id",
                (result["run_id"],),
            ).fetchall()
        )
        assert reasons == {
            1: "verified_non_gpt_provenance",
            2: "explicit_gpt_participation",
            3: "missing_cache_provenance",
            4: "provenance_strategy_mismatch",
        }
        evidence = connection.execute(
            "SELECT stage_metadata_json, evidence_hash FROM score_bridge_members "
            "WHERE run_id = ? AND ledger_signal_id = 2",
            (result["run_id"],),
        ).fetchone()
        assert "gpt-5.6-sol" in evidence[0]
        assert hashlib.sha256(evidence[0].encode()).hexdigest() == evidence[1]
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute(
                "UPDATE score_bridge_runs SET approval_status = 'approved' WHERE run_id = ?",
                (result["run_id"],),
            )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute(
                "DELETE FROM score_bridge_members WHERE run_id = ?",
                (result["run_id"],),
            )
        member_indexes = {
            str(row[1])
            for row in connection.execute("PRAGMA index_list(score_bridge_members)")
        }
        assert "idx_score_bridge_members_signal" in member_indexes
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("PRAGMA quick_check").fetchone()[0] == "ok"

    replay = build_score_bridge_preview(
        artifact_path=path,
        artifact_sha256=sha256,
        target_strategy_version=TARGET_STRATEGY,
        target_mapping_version=TARGET_MAPPING,
        snapshot_dir=tmp_path / "snapshots",
        created_at=1_800_000_100,
    )
    assert replay["created"] is False
    assert replay["run_id"] == result["run_id"]
    assert replay["invalidation_token"] == ""


def test_bridge_rejects_wrong_artifact_hash_without_members(tmp_path, monkeypatch):
    signals = [_signal(1)]
    _install_live_database(tmp_path, monkeypatch, signals)
    path, valid_sha256 = _artifact(tmp_path, signals, {1: _provenance(signals[0])})

    with pytest.raises(QualityBridgeError, match="SHA-256"):
        build_score_bridge_preview(
            artifact_path=path,
            artifact_sha256="0" * 64,
            target_strategy_version=TARGET_STRATEGY,
            target_mapping_version=TARGET_MAPPING,
            snapshot_dir=tmp_path / "snapshots",
        )

    with pytest.raises(QualityBridgeError, match="mapping versions must match"):
        build_score_bridge_preview(
            artifact_path=path,
            artifact_sha256=valid_sha256,
            target_strategy_version=TARGET_STRATEGY,
            target_mapping_version="asset-map:different",
            snapshot_dir=tmp_path / "snapshots",
        )

    with database.get_connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM score_bridge_runs").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM backtest_signals").fetchone()[0] == 1


@pytest.mark.parametrize("value,expected", [
    (None, "null"), ({}, "{}"), ({"test": "测试中文 🎉"}, '{"test":"测试中文 🎉"}'),
])
def test_canonical_json(value, expected):
    assert _canonical_json(value) == expected


@pytest.mark.parametrize("value", [{}, None, {"test": "value"}])
def test_digest_matches_canonical_sha256_and_is_stable(value):
    expected = hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()
    assert _digest(value) == _digest(value) == expected


@pytest.mark.parametrize("model,expected", [(None, False), ("gpt-4", True), ("claude-3", False)])
def test_model_is_gpt(model, expected):
    assert _model_is_gpt(model) is expected


@pytest.mark.parametrize("left,right,expected", [
    (9.0, 9.0, True), (9.0, 8.0, False), (None, None, True), ("9.0", 9.0, True),
    ("not-a-number", 9.0, False),
])
def test_same_number(left, right, expected):
    assert _same_number(left, right) is expected


@pytest.mark.parametrize("digest,error,message", [
    ("test-hash", ValueError, "expected artifact SHA-256"),
    (hashlib.sha256(b"").hexdigest(), QualityBridgeError, "schema is incomplete"),
])
def test_build_score_bridge_preview_with_empty_artifact(tmp_path, digest, error, message):
    artifact = tmp_path / "empty.db"
    artifact.touch()
    with pytest.raises(error, match=message):
        build_score_bridge_preview(
            artifact_path=artifact, artifact_sha256=digest,
            target_strategy_version="v1", target_mapping_version="v1",
        )


def test_hash_file_with_nonexistent_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        _hash_file(tmp_path / "missing.txt")
