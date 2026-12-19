"""Independent drain inventory archive, dedup watermark and source-binding tests."""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import zlib

import pytest

from services import receiver_drain_transfer as transfer
from services import webhook_receipt_archive as archive_module
from services import webhook_receipts as receipt_module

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
    store.update_status(record["delivery_id"], status="completed", completion={
        "task_digest": record["task_digest"], "terminal_count": 0,
        "entry_count": 0, "next_entry_index": 0, "finished_at": 100.0})
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE app_meta (k TEXT PRIMARY KEY,v TEXT NOT NULL)")
        connection.executemany("INSERT INTO app_meta VALUES (?,?)", zip(drain.META_KEYS, ("5", "5", "100")))
    os.chmod(db, 0o600)
    ids = {"spool": drain.directory_identity(spool), "journal": drain.directory_identity(journal),
           "database": drain._identity(db.lstat())}
    spec = {"spool": str(spool), "journal": str(journal), "database": str(db), "identities": ids}
    return {"spool": spool, "journal": journal, "db": db, "spec": spec, "store": store}


def _real_archive(storage, *, aliases=0, cleanup=False, mutate=None, tag=b""):
    spool = storage["spool"]
    store = receipt_module.ReceiptStore(spool)
    task = {"feed_url": "https://example.invalid/archive", "entries": [{"id": 7}]}
    primary, _ = store.accept(tag + b"archive-primary-body", task, strategy="archive", revision="r1",
                              accepted_at=100.0)
    alias_records = []
    for index in range(aliases):
        alias, _ = store.accept(f"archive-alias-{index}".encode() + tag, task,
                                strategy="archive", revision="r1", accepted_at=100.0)
        alias_records.append(alias)
    store.update_status(primary["delivery_id"], status="completed", completion={
        "task_digest": primary["task_digest"], "terminal_count": 0, "entry_count": 1,
        "next_entry_index": 1, "finished_at": 100.0})
    archive = archive_module.Archive(store)
    previous_env = os.environ.get("WEBHOOK_RECEIPT_ARCHIVE")
    os.environ["WEBHOOK_RECEIPT_ARCHIVE"] = "1"
    try:
        archive.initialize()
        archive.migrate([[primary["delivery_id"], *[a["delivery_id"] for a in alias_records]]])
    finally:
        if previous_env is None:
            os.environ.pop("WEBHOOK_RECEIPT_ARCHIVE", None)
        else:
            os.environ["WEBHOOK_RECEIPT_ARCHIVE"] = previous_env
    database = archive.path
    if cleanup:
        manifest = json.dumps([primary["delivery_id"]]).encode()
        with contextlib.closing(sqlite3.connect(database)) as connection:
            with connection:
                connection.execute("INSERT INTO cleanup VALUES (1,?,?)",
                                   (manifest, hashlib.sha256(manifest).hexdigest()))
        os.chmod(database, 0o600)
    if mutate:
        with contextlib.closing(sqlite3.connect(database)) as connection:
            with connection:
                mutate(connection)
        os.chmod(database, 0o600)
    return archive.root, archive.marker, database


def _archive(storage, *, aliases=0, cleanup=False, mutate=None):
    return _real_archive(storage, aliases=aliases, cleanup=cleanup, mutate=mutate)


def _synthetic_archive(storage, *, payload=b"primary-payload"):
    spool = storage["spool"]
    root = spool / "receipt-archive"
    root.mkdir(mode=0o700, exist_ok=True)
    marker = spool / ".receipt-archive-v1"
    _write(marker, b"webhook-receipt-archive-v1\n")
    database = root / "receipts.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript("""
            CREATE TABLE objects (sha256 TEXT PRIMARY KEY, payload BLOB NOT NULL,
                delivery_id TEXT UNIQUE NOT NULL, task_digest TEXT NOT NULL);
            CREATE TABLE tombstones (delivery_id TEXT PRIMARY KEY, task_digest TEXT NOT NULL,
                primary_delivery_id TEXT NOT NULL, completed_at REAL NOT NULL,
                archive_ref TEXT NOT NULL);
            CREATE TABLE cleanup (singleton INTEGER PRIMARY KEY, manifest BLOB NOT NULL, sha256 TEXT NOT NULL);
            PRAGMA user_version=1;
        """)
        ref = hashlib.sha256(payload).hexdigest()
        connection.execute("INSERT INTO objects VALUES (?,?,?,?)", (ref, payload, "a" * 64, "b" * 64))
        connection.execute("INSERT INTO tombstones VALUES (?,?,?,?,?)",
                           ("a" * 64, "b" * 64, "a" * 64, 100.0, ref))
    os.chmod(database, 0o600)
    return root, marker, database


def _sample(storage, postgres=None, **kwargs):
    with drain.locked_inventory(storage["spec"], postgres=postgres or _sender, **kwargs) as value:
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
            task = connection.execute("SELECT task_digest FROM tombstones WHERE delivery_id=primary_delivery_id LIMIT 1").fetchone()[0]
            payload = b"second-primary"
            ref = hashlib.sha256(payload).hexdigest()
            connection.execute("INSERT INTO objects VALUES (?,?,?,?)", (ref, payload, "2" * 64, task))
            connection.execute("INSERT INTO tombstones VALUES (?,?,?,?,?)",
                               ("2" * 64, task, "2" * 64, 100.0, ref))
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


def test_uncompressed_or_damaged_archive_payload_fails_closed(storage):
    _synthetic_archive(storage)
    with pytest.raises(drain.InventoryError):
        _sample(storage)
    # Rebuild a real archive with a damaged compressed byte.
    import shutil
    shutil.rmtree(storage["spool"] / "receipt-archive")
    (storage["spool"] / ".receipt-archive-v1").unlink()
    _real_archive(storage)
    database = storage["spool"] / "receipt-archive" / "receipts.sqlite3"
    with contextlib.closing(sqlite3.connect(database)) as connection:
        with connection:
            identity, payload = connection.execute(
                "SELECT delivery_id,payload FROM objects LIMIT 1").fetchone()
            connection.execute("UPDATE objects SET payload=? WHERE delivery_id=?",
                               (payload[:-1] + bytes([payload[-1] ^ 1]), identity))
    os.chmod(database, 0o600)
    with contextlib.closing(sqlite3.connect(database)) as connection:
        with pytest.raises(receipt_module.ReceiptCorrupt):
            archive_module.Archive._lookup(connection, delivery=identity)
    with pytest.raises(drain.InventoryError):
        _sample(storage)


def test_hot_copy_conflicting_with_archive_fails_closed(storage):
    spool = storage["spool"]
    store = receipt_module.ReceiptStore(spool)
    task = {"feed_url": "https://example.invalid/conflict", "entries": [{"id": 8}]}
    primary, _ = store.accept(b"hot-conflict-body", task, strategy="hot", revision="r1", accepted_at=100.0)
    primary = store.update_status(primary["delivery_id"], status="completed", completion={
        "task_digest": primary["task_digest"], "terminal_count": 0, "entry_count": 1,
        "next_entry_index": 1, "finished_at": 100.0})
    identity = primary["delivery_id"]
    hot = [store.directory / (identity + ".json"), store.tasks / (primary["task_digest"] + ".json")]
    saved = {path: path.read_bytes() for path in hot}
    archive = archive_module.Archive(store)
    previous_env = os.environ.get("WEBHOOK_RECEIPT_ARCHIVE")
    os.environ["WEBHOOK_RECEIPT_ARCHIVE"] = "1"
    try:
        archive.initialize()
        archive.migrate([[identity]])
    finally:
        if previous_env is None:
            os.environ.pop("WEBHOOK_RECEIPT_ARCHIVE", None)
        else:
            os.environ["WEBHOOK_RECEIPT_ARCHIVE"] = previous_env
    assert not any(path.exists() for path in hot)
    assert receipt_module.ReceiptStore(spool).load(identity) == primary
    for path, raw in saved.items():
        path.write_bytes(raw)
        path.chmod(0o600)
    with pytest.raises(receipt_module.ReceiptError):
        receipt_module.ReceiptStore(spool).load(identity)
    with pytest.raises(drain.InventoryError, match="conflicts"):
        _sample(storage)


def test_archive_does_not_bypass_retained_held_refusal(storage):
    _archive(storage)
    held = drain.capacity._postgres_counts([("outbox", "held", 1, 1024, 0, 0, 0, 0)])
    result = _sample(storage, postgres=lambda: held)
    assert result["storage_drained"] is False
    assert "sender_held_retained" in result["blockers"]
    assert result["switch_authorized"] is False


def test_continuation_checker_and_independent_inventory_agree_on_real_and_corrupt_archive(storage):
    from scripts import check_continuation_cutover as cutover
    _archive(storage)
    assert cutover.inspect_spool(storage["spool"])["ok"] is True
    assert _sample(storage)["storage_drained"] is True
    database = storage["spool"] / "receipt-archive" / "receipts.sqlite3"
    with contextlib.closing(sqlite3.connect(database)) as connection:
        with connection:
            identity, payload = connection.execute(
                "SELECT delivery_id,payload FROM objects LIMIT 1").fetchone()
            connection.execute("UPDATE objects SET payload=? WHERE delivery_id=?",
                               (payload[:-1] + bytes([payload[-1] ^ 1]), identity))
    os.chmod(database, 0o600)
    with pytest.raises(ValueError, match="archive"):
        cutover.inspect_spool(storage["spool"])
    with pytest.raises(drain.InventoryError):
        _sample(storage)


def test_completed_primary_with_accepted_alias_consistent_before_and_after_archive(storage):
    from scripts import check_continuation_cutover as cutover
    spool = storage["spool"]
    store = receipt_module.ReceiptStore(spool)
    task = {"feed_url": "https://example.invalid/alias", "entries": [{"id": 21}]}
    primary, _ = store.accept(b"alias-primary-body", task, strategy="alias", revision="r1", accepted_at=100.0)
    alias, _ = store.accept(b"alias-secondary-body", task, strategy="alias", revision="r1", accepted_at=100.0)
    store.update_status(primary["delivery_id"], status="completed", completion={
        "task_digest": primary["task_digest"], "terminal_count": 0, "entry_count": 1,
        "next_entry_index": 1, "finished_at": 100.0})
    before_inv = cutover.inspect_spool(spool)
    before_sample = _sample(storage)
    assert before_sample["storage_drained"] is True
    assert "uncompleted_receipts" not in before_sample["blockers"]
    assert before_inv["ok"] is True and before_inv["accepted"] == 0
    archive = archive_module.Archive(store)
    previous = os.environ.get("WEBHOOK_RECEIPT_ARCHIVE")
    os.environ["WEBHOOK_RECEIPT_ARCHIVE"] = "1"
    try:
        archive.initialize()
        archive.migrate([[primary["delivery_id"], alias["delivery_id"]]])
    finally:
        if previous is None:
            os.environ.pop("WEBHOOK_RECEIPT_ARCHIVE", None)
        else:
            os.environ["WEBHOOK_RECEIPT_ARCHIVE"] = previous
    after_inv = cutover.inspect_spool(spool)
    assert after_inv["ok"] is True
    with drain.locked_inventory(storage["spec"], postgres=_sender) as sampled:
        assert sampled["storage_drained"] is True
        assert sampled["archive"]["aliases"] == 1


def test_archive_watermark_detects_dual_loss_old_snapshot_and_same_count_replacement(storage):
    root, marker, database = _archive(storage, aliases=1)
    archive = _sample(storage)["archive"]
    watermark = {"present": True, "objects": 2, "tombstones": 2,
                 "database_sha256": archive["database_sha256"],
                 "database_identity": archive["database_identity"]}
    assert _sample(storage, archive_watermark=watermark)["storage_drained"] is True
    with pytest.raises(drain.InventoryError, match="watermark"):
        _sample(storage, archive_watermark={**watermark, "tombstones": 3})
    with pytest.raises(drain.InventoryError, match="same-count replacement"):
        with contextlib.closing(sqlite3.connect(database)) as connection:
            raw = connection.execute("SELECT payload FROM objects ORDER BY delivery_id LIMIT 1").fetchone()[0]
            # Recompress the identical canonical record with another valid zlib stream.
            decoded = zlib.decompress(raw)
            replacement = zlib.compress(decoded, 1)
            assert replacement != raw
            connection.execute("UPDATE objects SET payload=? WHERE payload=?", (replacement, raw))
            connection.commit()
        os.chmod(database, 0o600)
        _sample(storage, archive_watermark=watermark)
    with pytest.raises(drain.InventoryError, match="missing"):
        import shutil
        shutil.rmtree(root)
        marker.unlink()
        _sample(storage, archive_watermark={"present": True, "tombstones": 2})


def test_archive_missing_unique_index_and_wal_abnormal_database_are_zero_write(storage):
    root, marker, database = _archive(storage)
    before = {p.name: (p.stat().st_ino, hashlib.sha256(p.read_bytes()).hexdigest()) for p in root.iterdir()}
    with contextlib.closing(sqlite3.connect(database)) as connection:
        connection.execute("DROP INDEX object_task")
        connection.commit()
    os.chmod(database, 0o600)
    before = {p.name: (p.stat().st_ino, hashlib.sha256(p.read_bytes()).hexdigest()) for p in root.iterdir()}
    with pytest.raises(drain.InventoryError, match="unique index"):
        _sample(storage)
    after = {p.name: (p.stat().st_ino, hashlib.sha256(p.read_bytes()).hexdigest()) for p in root.iterdir()}
    assert after == before
    # Rebuild the real archive, then set WAL mode and verify no SQLite open/writes occur.
    storage2 = storage
    import shutil
    shutil.rmtree(root)
    marker.unlink()
    _real_archive(storage2)
    database = root / "receipts.sqlite3"
    with contextlib.closing(sqlite3.connect(database)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.commit()
    os.chmod(database, 0o600)
    before = {p.name: (p.stat().st_ino, hashlib.sha256(p.read_bytes()).hexdigest()) for p in root.iterdir()}
    with pytest.raises(drain.InventoryError):
        _sample(storage)
    after = {p.name: (p.stat().st_ino, hashlib.sha256(p.read_bytes()).hexdigest()) for p in root.iterdir()}
    assert after == before


def test_archive_decompression_budget_is_cumulative_and_bounded(storage, monkeypatch):
    _archive(storage, aliases=2)
    monkeypatch.setattr(drain, "MAX_ARCHIVE_DECOMPRESSED_BYTES", 8)
    with pytest.raises(drain.InventoryError, match="decompression budget"):
        _sample(storage)


def test_archive_watermark_rejects_growth_that_loses_required_old_records(storage):
    root, marker, database = _archive(storage, aliases=1)
    with contextlib.closing(sqlite3.connect(database)) as connection:
        rows = connection.execute(
            "SELECT delivery_id,task_digest FROM tombstones ORDER BY delivery_id").fetchall()
    assert len(rows) == 2
    required = {"present": True, "objects": 1, "tombstones": 1,
                "required_delivery_ids": [rows[0][0]]}
    # Rebuild an archive whose counts grew but the required old record identity vanished.
    import shutil
    shutil.rmtree(root)
    marker.unlink()
    _real_archive(storage, aliases=2, tag=b"new-")
    database = root / "receipts.sqlite3"
    assert _sample(storage, archive_watermark={"present": True, "objects": 3})
    with pytest.raises(drain.InventoryError, match="lost records"):
        _sample(storage, archive_watermark=required)
    with pytest.raises(drain.InventoryError, match="lost records"):
        _sample(storage, archive_watermark={**required,
                                            "required_task_digests": [hashlib.sha256(b"absent").hexdigest()]})
