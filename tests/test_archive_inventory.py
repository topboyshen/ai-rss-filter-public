"""Independent drain inventory archive, dedup watermark and source-binding tests."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3

import pytest

from services import receiver_drain_transfer as transfer

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("drain_archive_test", ROOT / "scripts/independent_drain_inventory.py")
drain = importlib.util.module_from_spec(spec)
spec.loader.exec_module(drain)


def _write(path, raw, mode=0o600):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)


def _sender():
    return drain.capacity._postgres_counts([("outbox", "acked", 1, 1024, 1, 0, 1, 0)])


@pytest.fixture
def storage(tmp_path):
    spool, journal, db = tmp_path / "spool", tmp_path / "journal", tmp_path / "cache.db"
    for folder in (spool, journal, spool / "inflight", spool / "dead-letter"):
        folder.mkdir(mode=0o700)
    for path in (spool / ".lock", journal / ".lock"):
        _write(path, b"")
    store = drain.capacity.receipt.ReceiptStore(spool)
    record, _ = store.accept(b"synthetic exact bytes", {"entries": []},
                             strategy="synthetic", revision="synthetic", accepted_at=100.0)
    store.update_status(record["delivery_id"], status="completed", completion={"synthetic": True})
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE app_meta (k TEXT PRIMARY KEY,v TEXT NOT NULL)")
        connection.executemany("INSERT INTO app_meta VALUES (?,?)", zip(drain.META_KEYS, ("5", "5", "100")))
    os.chmod(db, 0o600)
    ids = {"spool": drain.directory_identity(spool), "journal": drain.directory_identity(journal),
           "database": drain._identity(db.lstat())}
    spec = {"spool": str(spool), "journal": str(journal), "database": str(db), "identities": ids}
    return {"spool": spool, "journal": journal, "db": db, "spec": spec}


def _archive(storage, *, aliases=0, cleanup=False, mutate=None):
    spool = storage["spool"]
    root = spool / "receipt-archive"
    root.mkdir(mode=0o700, exist_ok=True)
    marker = spool / ".receipt-archive-v1"
    _write(marker, b"webhook-receipt-archive-v1\n")
    database = root / "receipts.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript("""
            CREATE TABLE objects (
                sha256 TEXT PRIMARY KEY, payload BLOB NOT NULL,
                delivery_id TEXT UNIQUE NOT NULL, task_digest TEXT NOT NULL);
            CREATE INDEX object_task ON objects(task_digest);
            CREATE TABLE tombstones (
                delivery_id TEXT PRIMARY KEY, task_digest TEXT NOT NULL,
                primary_delivery_id TEXT NOT NULL, completed_at REAL NOT NULL,
                archive_ref TEXT NOT NULL REFERENCES objects(sha256));
            CREATE UNIQUE INDEX primary_task ON tombstones(task_digest)
                WHERE delivery_id=primary_delivery_id;
            CREATE TABLE cleanup (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                manifest BLOB NOT NULL, sha256 TEXT NOT NULL);
            PRAGMA user_version=1;
        """)
        primary = "a" * 64
        task = "b" * 64
        rows = [(primary, primary, 100.0, b"primary-payload")]
        rows += [(f"{index + 1:064x}", primary, 100.0, f"alias-{index}".encode())
                 for index in range(aliases)]
        for delivery, primary_id, finished, payload in rows:
            ref = hashlib.sha256(payload).hexdigest()
            connection.execute("INSERT INTO objects VALUES (?,?,?,?)", (ref, payload, delivery, task))
            connection.execute("INSERT INTO tombstones VALUES (?,?,?,?,?)",
                               (delivery, task, primary_id, finished, ref))
        if cleanup:
            manifest = json.dumps([primary]).encode()
            connection.execute("INSERT INTO cleanup VALUES (1,?,?)",
                               (manifest, hashlib.sha256(manifest).hexdigest()))
        if mutate:
            mutate(connection)
        connection.commit()
    os.chmod(database, 0o600)
    return root, marker, database


def _sample(storage, postgres=None):
    with drain.locked_inventory(storage["spec"], postgres=postgres or _sender) as value:
        return value


def test_valid_archive_and_alias_are_verified_with_source_binding(storage):
    _archive(storage, aliases=2)
    result = _sample(storage)
    assert result["storage_drained"] is True
    assert result["counts"]["archive_cleanup_pending"] == 0
    archive = result["archive"]
    assert archive["present"] is True and archive["schema_version"] == 1
    assert archive["tombstones"] == archive["objects"] == 3
    assert archive["aliases"] == 2 and archive["cleanup_pending"] == 0
    assert archive["marker_sha256"] == hashlib.sha256(b"webhook-receipt-archive-v1\n").hexdigest()
    assert len(archive["database_sha256"]) == 64
    binding = result["source_binding"]
    assert binding["files"]["services/webhook_receipt_archive.py"] == hashlib.sha256(
        (ROOT / "services/webhook_receipt_archive.py").read_bytes()).hexdigest()
    assert len(binding["sha256"]) == 64
    assert archive["source_binding"]["sha256"] == binding["sha256"]
    assert "services/webhook_receipt_archive.py" in transfer.SOURCE_FILES
    assert transfer.sources()["services/webhook_receipt_archive.py"] == binding["files"]["services/webhook_receipt_archive.py"]


@pytest.mark.parametrize("case", ["marker_only", "directory_only", "bad_marker", "extra_file", "sidecar"])
def test_incomplete_or_unknown_archive_storage_fails_closed(storage, case):
    if case == "marker_only":
        _write(storage["spool"] / ".receipt-archive-v1", b"webhook-receipt-archive-v1\n")
    else:
        root, marker, database = _archive(storage)
        if case == "directory_only":
            marker.unlink()
        elif case == "bad_marker":
            marker.write_bytes(b"wrong-marker\n")
        elif case == "extra_file":
            _write(root / "unknown", b"x")
        elif case == "sidecar":
            _write(Path(str(database) + "-journal"), b"x")
    with pytest.raises(drain.InventoryError):
        _sample(storage)


@pytest.mark.parametrize("case", ["orphan_object", "alias_missing_primary", "duplicate_primary", "bad_ref", "bad_hex"])
def test_archive_dedup_and_reference_invariants_fail_closed(storage, case):
    def mutate(connection):
        if case == "orphan_object":
            connection.execute("INSERT INTO objects VALUES (?,?,?,?)",
                               ("c" * 64, b"orphan", "d" * 64, "b" * 64))
        elif case == "alias_missing_primary":
            payload = b"orphan-alias"
            ref = hashlib.sha256(payload).hexdigest()
            connection.execute("INSERT INTO objects VALUES (?,?,?,?)", (ref, payload, "e" * 64, "f" * 64))
            connection.execute("INSERT INTO tombstones VALUES (?,?,?,?,?)",
                               ("e" * 64, "f" * 64, "1" * 64, 100.0, ref))
        elif case == "duplicate_primary":
            connection.execute("DROP INDEX primary_task")
            payload = b"second-primary"
            ref = hashlib.sha256(payload).hexdigest()
            connection.execute("INSERT INTO objects VALUES (?,?,?,?)", (ref, payload, "2" * 64, "b" * 64))
            connection.execute("INSERT INTO tombstones VALUES (?,?,?,?,?)",
                               ("2" * 64, "b" * 64, "2" * 64, 100.0, ref))
        elif case == "bad_ref":
            connection.execute("UPDATE tombstones SET archive_ref=?", ("0" * 64,))
        else:
            connection.execute("UPDATE tombstones SET delivery_id=?", ("not-hex",))
    _archive(storage, mutate=mutate)
    with pytest.raises(drain.InventoryError):
        _sample(storage)


def test_archive_cleanup_watermark_blocks_without_ignoring_it(storage):
    _archive(storage, cleanup=True)
    result = _sample(storage)
    assert result["storage_drained"] is False
    assert "archive_cleanup_pending" in result["blockers"]
    assert result["archive"]["cleanup_pending"] == 1


def test_corrupt_cleanup_watermark_fails_closed(storage):
    _archive(storage, cleanup=True, mutate=lambda c: c.execute("UPDATE cleanup SET sha256=?", ("0" * 64,)))
    with pytest.raises(drain.InventoryError, match="cleanup watermark"):
        _sample(storage)


def test_archive_does_not_bypass_retained_held_refusal(storage):
    _archive(storage)
    held = drain.capacity._postgres_counts([("outbox", "held", 1, 1024, 0, 0, 0, 0)])
    result = _sample(storage, postgres=lambda: held)
    assert result["storage_drained"] is False
    assert "sender_held_retained" in result["blockers"]
    assert result["switch_authorized"] is False
