"""Only temporary private spools and synthetic deliveries, with no model calls."""
import hashlib
import json
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

import pytest

from services import webhook_receipt_archive as archive
from services import webhook_receipts as r
from webhook_spool_support import _task


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("WEBHOOK_RECEIPT_ARCHIVE", "1")
    monkeypatch.setattr(archive, "HOT_RECORDS", 1)
    root = tmp_path / "spool"
    root.mkdir(mode=0o700)
    return r.ReceiptStore(root)


def accepted(store, n=1, body=None):
    return store.accept(body or str(n).encode(), _task(n), strategy="strategy",
                        revision="revision", accepted_at=1)[0]


def completed(store, n=1, *, body=None):
    primary = accepted(store, n, body)
    return store.update_status(primary["delivery_id"], status="completed", completion={
        "finished_at": 3.0, "task_digest": primary["task_digest"], "entry_count": 1,
        "next_entry_index": 1, "terminal_count": 0,
    })


def test_off_by_default_and_strict_opt_in(isolated_spool, monkeypatch):
    for value in ("", "true", "0"):
        monkeypatch.setenv("WEBHOOK_RECEIPT_ARCHIVE", value)
        assert isolated_spool.archive_completed_receipts() == {"enabled": False, "archived": 0}
        assert not isolated_spool._webhook_spool_dir.exists()


def test_archive_thresholds_and_group_atomicity(store, monkeypatch):
    primary = completed(store)
    alias = accepted(store, body=b"alias")
    monkeypatch.setattr(archive, "HOT_RECORDS", 3)
    assert archive.archive_locked(store, 2)["archived"] == 0
    assert not archive.Archive(store).root.exists()
    monkeypatch.setattr(archive, "HOT_BYTES", alias["_reserved_bytes"] + primary["_reserved_bytes"])
    assert archive.archive_locked(store, 1)["archived"] == 0
    result = archive.archive_locked(store, 2)
    assert result["archived"] == result["tombstones"] == 2
    assert result["hot_records"] == result["reserved_bytes"] == 0
    assert not list(store.directory.glob("*.json")) and not list(store.tasks.iterdir())
    assert not list(store.intents.iterdir())
    db = archive.Archive(store)
    assert result["archive_bytes"] == db.path.stat().st_size
    for path, mode in ((db.path, 0o600), (db.root, 0o700), (db.marker, 0o600)):
        assert stat.S_IMODE(path.stat().st_mode) == mode
    fresh = r.ReceiptStore(store.spool)
    for record in (primary, alias):
        assert fresh.load(record["delivery_id"]) == record
        assert fresh.find_task(record["task_digest"]) == primary
    assert archive.archive_locked(fresh, 32)["archived"] == 0
    new = accepted(fresh, body=b"later alias")
    assert new["primary_delivery_id"] == primary["delivery_id"]
    assert new == fresh.load(new["delivery_id"])
    assert db.stats()[0] == 3
    assert not list(store.directory.glob("*.json"))
    monkeypatch.delenv("WEBHOOK_RECEIPT_ARCHIVE")
    assert accepted(fresh, body=b"alias") == alias
    with pytest.raises(r.ReceiptError):
        accepted(fresh, body=b"disabled alias")


def test_queue_archived_original_and_new_alias_never_enqueue(isolated_spool, monkeypatch):
    webhook = isolated_spool
    monkeypatch.setenv("WEBHOOK_RECEIPT_ARCHIVE", "1")
    monkeypatch.setattr(archive, "HOT_RECORDS", 1)
    payload = {"feed": {"feed_url": _task()["feed_url"]}, "entries": _task()["entries"]}
    original, alias = json.dumps(payload).encode(), json.dumps(payload, indent=2).encode()
    with webhook._locked_spool() as directory:
        store = webhook._receipt_store(directory)
        primary = completed(store, body=original)
    assert webhook.archive_completed_receipts()["archived"] == 1
    for raw in (original, alias, alias):
        status, result = webhook.submit_webhook_delivery(_task(), raw)
        assert status == "duplicate"
        assert result["state"] == "completed" and result["completion"] == primary["completion"]
        assert result["delivery_id"] == hashlib.sha256(raw).hexdigest()
        assert result["primary_delivery_id"] == primary["delivery_id"]
        assert webhook.lookup_delivery_receipt(raw) == result
    assert webhook.submit_webhook_delivery(_task(2), original) == ("full", None)
    assert not list(directory.glob("*.json"))
    assert webhook._claim_next_spooled_task() is None


@pytest.mark.parametrize("folder", ["", "inflight", "dead-letter"])
def test_never_migrate_unfinished_terminal_or_queued_group(store, folder):
    waiting = accepted(store, 1)
    terminal = accepted(store, 2)
    store.update_status(terminal["delivery_id"], status="terminal")
    orphan = completed(store, 3)
    parent = store.spool / folder
    parent.mkdir(mode=0o700, exist_ok=True)
    (parent / (orphan["task_digest"] + ".json")).write_text("synthetic")
    assert archive.archive_locked(store, 4)["archived"] == 0
    assert store.load(waiting["delivery_id"])["status"] == "accepted"
    assert store.load(terminal["delivery_id"])["status"] == "terminal"
    assert store.load(orphan["delivery_id"]) == orphan


@pytest.mark.parametrize("artifact", ["partial.json.pending", "junk", "broken.json"])
def test_unknown_hot_evidence_is_retained(store, artifact):
    primary = completed(store)
    pending = store.directory / artifact
    pending.write_bytes(b"evidence")
    with pytest.raises(r.ReceiptError):
        archive.archive_locked(store, 32)
    assert pending.read_bytes() == b"evidence"
    assert store.load(primary["delivery_id"]) == primary


def test_archive_cap_and_bad_batch_retain_hot(store, monkeypatch):
    original = completed(store)
    for size in (0, 129, True):
        with pytest.raises(ValueError):
            archive.archive_locked(store, size)
    monkeypatch.setattr(archive, "MAX_ARCHIVE_BYTES", 4096)
    with pytest.raises(r.ReceiptError):
        archive.archive_locked(store, 1)
    assert (store.directory / (original["delivery_id"] + ".json")).read_bytes() == r._encode_record(original)
    monkeypatch.setattr(archive, "MAX_ARCHIVE_BYTES", 2 * 1024**3)
    assert archive.archive_locked(store, 1)["archived"] == 1


@pytest.mark.parametrize("at", [1, 2, 3, 4])
def test_partial_unlink_recovers_original_manifest(store, monkeypatch, at):
    primary = completed(store)
    alias = accepted(store, body=b"alias")
    orig = Path.unlink
    calls = []

    def fail(path, **kwargs):
        calls.append(path)
        if len(calls) == at:
            raise OSError("synthetic interruption")
        return orig(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail)
        with pytest.raises(OSError, match="synthetic interruption"):
            archive.archive_locked(store, 32)
    fresh = r.ReceiptStore(store.spool)
    assert fresh.load(alias["delivery_id"]) == alias
    assert fresh.find_task(primary["task_digest"]) == primary
    assert not list(store.directory.glob("*.json"))
    assert not list(store.tasks.iterdir()) and not list(store.intents.iterdir())
    assert archive.archive_locked(fresh, 32)["tombstones"] == 2


def test_corrupt_archive_never_releases_hot_or_admits_replay(store, monkeypatch):
    original = completed(store)
    db = archive.Archive(store)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", lambda *_a, **_kw: pytest.fail("unlink after failed sync"))
        real = archive.Archive._sync

        def fail_after_commit(self):
            if self.marker.exists():
                raise OSError("synthetic barrier")
            return real(self)

        patch.setattr(archive.Archive, "_sync", fail_after_commit)
        with pytest.raises(OSError, match="synthetic barrier"):
            archive.archive_locked(store, 1)
    path = store.directory / (original["delivery_id"] + ".json")
    assert path.read_bytes() == r._encode_record(original)
    with closing(sqlite3.connect(db.path)) as conn, conn:
        conn.execute("UPDATE objects SET payload=x'00'")
    with pytest.raises(r.ReceiptError):
        accepted(r.ReceiptStore(store.spool))
    assert path.read_bytes() == r._encode_record(original)


@pytest.mark.parametrize("damage", ["lost", "unsafe", "directory", "payload", "marker", "symlink"])
def test_lost_or_corrupt_archive_cannot_be_forgotten(store, damage):
    original = completed(store)
    archive.archive_locked(store, 1)
    db = archive.Archive(store)
    if damage == "lost":
        db.path.unlink()
    elif damage == "unsafe":
        db.path.chmod(0o644)
    elif damage == "directory":
        db.root.rename(store.spool / "missing")
    elif damage == "payload":
        with closing(sqlite3.connect(db.path)) as conn, conn:
            conn.execute("UPDATE objects SET payload=x'00'")
    elif damage == "marker":
        db.marker.write_bytes(b"wrong")
    else:
        db.path.rename(store.spool / "elsewhere")
        os.symlink(store.spool / "elsewhere", db.path)
    fresh = r.ReceiptStore(store.spool)
    with pytest.raises((r.ReceiptError, OSError)):
        fresh.load(original["delivery_id"])
    with pytest.raises((r.ReceiptError, OSError)):
        accepted(fresh)
    assert not list(store.directory.glob("*.json"))


def test_historical_import_rechecks_task_hash_and_conflicts(store, tmp_path):
    original = completed(store)
    dest = tmp_path / "destination"
    dest.mkdir(mode=0o700)
    assert archive.import_validated_completed(dest, original)
    assert not archive.import_validated_completed(dest, original)
    fresh = r.ReceiptStore(dest)
    assert fresh.load(original["delivery_id"]) == original
    assert fresh.find_task(original["task_digest"]) == original
    assert store.load(original["delivery_id"]) == original
    for conflict in (dict(original, accepted_at=2), dict(original, task={}),
                     dict(original, status="terminal"), dict(original, completion={})):
        with pytest.raises(r.ReceiptError):
            archive.import_validated_completed(dest, conflict)
    with pytest.raises(r.ReceiptError):
        archive.import_validated_completed(store.spool, original)


def test_historical_batch_rolls_back_and_retries_idempotently(store, tmp_path):
    first, second = completed(store), completed(store, 2)
    dest = tmp_path / "destination"
    dest.mkdir(mode=0o700)
    with pytest.raises(r.ReceiptError):
        archive.import_validated_batch(dest, [first, dict(second, completion={})])
    assert r.ReceiptStore(dest).load(first["delivery_id"]) is None
    assert archive.import_validated_batch(dest, [first, second]) == 2
    assert archive.import_validated_batch(dest, [first, second]) == 0
    assert archive.Archive(r.ReceiptStore(dest)).stats()[0] == 2


def test_lost_tombstone_fails_closed_on_both_indices(store):
    primary = completed(store)
    archive.archive_locked(store, 1)
    with closing(sqlite3.connect(archive.Archive(store).path)) as db, db:
        db.execute("DELETE FROM tombstones")
    fresh = r.ReceiptStore(store.spool)
    with pytest.raises(r.ReceiptError, match="missing tombstone"):
        fresh.load(primary["delivery_id"])
    with pytest.raises(r.ReceiptError, match="missing tombstone"):
        fresh.find_task(primary["task_digest"])
    with pytest.raises(r.ReceiptError, match="missing tombstone"):
        accepted(fresh, body=b"alias")


def test_archived_completion_protects_restored_queue(isolated_spool, monkeypatch):
    webhook = isolated_spool
    monkeypatch.setenv("WEBHOOK_RECEIPT_ARCHIVE", "1")
    monkeypatch.setattr(archive, "HOT_RECORDS", 1)
    with webhook._locked_spool() as directory:
        primary = completed(webhook._receipt_store(directory))
    assert webhook.archive_completed_receipts()["archived"] == 1
    with webhook._locked_spool() as directory:
        digest = primary["task_digest"]
        envelope = webhook._new_spool_envelope(_task(), digest, created_at=1)
        envelope["receipt_context"] = {"raw_body_b64": primary["raw_body_b64"],
                                       "strategy": "strategy", "revision": "revision", "accepted_at": 1}
        path = directory / (digest + ".json")
        webhook._atomic_write(directory, path, webhook._canonical_json(envelope))
    assert webhook._claim_next_spooled_task() is None
    assert not path.exists()
    assert webhook.lookup_delivery_receipt(b"1")["state"] == "completed"

def test_legacy_normalization_exact_duplicate_returns_durable_duplicate(isolated_spool, monkeypatch):
    """Old stored tasks may lack fields current normalization derives from the raw body."""
    from services import webhook_tasks, webhook_queue

    webhook = isolated_spool
    monkeypatch.setenv("WEBHOOK_RECEIPT_ARCHIVE", "1")
    monkeypatch.setattr(archive, "HOT_RECORDS", 1)
    body = json.dumps({
        "feed": {"feed_url": "https://example.com/feed"},
        "entries": [{"title": "entry-1", "url": "https://example.com/1",
                     "content": "content", "published_at": 1700000000}],
    }).encode()
    old_task = {"feed_url": "https://example.com/feed",
                "entries": [{"title": "entry-1", "url": "https://example.com/1",
                             "content": "content"}]}
    with webhook._locked_spool() as directory:
        store = webhook._receipt_store(directory)
        record = r.accepted_record(body, old_task, strategy="strategy", revision="revision", accepted_at=1)
        store.accept(body, old_task, strategy="strategy", revision="revision", accepted_at=1)
        completed_record = store.update_status(record["delivery_id"], status="completed", completion={
            "finished_at": 3.0, "task_digest": record["task_digest"], "entry_count": 1,
            "next_entry_index": 1, "terminal_count": 0,
        })
    assert webhook.archive_completed_receipts()["archived"] == 1
    new_task = webhook_tasks.normalize_webhook_delivery(body)
    assert webhook_queue._task_digest(new_task) != record["task_digest"]
    status, result = webhook.submit_webhook_delivery(new_task, body)
    assert status == "duplicate"
    assert result["delivery_id"] == record["delivery_id"]
    assert result["state"] == "completed" and result["completion"] == completed_record["completion"]
    assert webhook.lookup_delivery_receipt(body) == result
    assert not list(webhook._webhook_spool_dir.glob("*.json"))
    assert webhook._claim_next_spooled_task() is None
