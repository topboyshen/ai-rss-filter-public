"""Completed webhook receipts. Every operation runs under the existing spool lock.

A transaction stores the exact compressed record, its content hash, delivery and
task indices, and the pending hot-file removals. A second connection re-reads
and verifies the entire batch before any unlink. An interrupted removal always
repeats the same manifest. No age-based expiry, re-signing or scoring occurs.
"""
from __future__ import annotations

import hashlib
import math
import os
import sqlite3
import stat
import zlib
from contextlib import closing, contextmanager

from services import webhook_receipts as r

HOT_RECORDS = 2000
HOT_BYTES = 128 * 1024**2
MAX_ARCHIVE_BYTES = 2 * 1024**3
MAX_BATCH = 128
_DIRECTORY = "receipt-archive"
_MARKER = ".receipt-archive-v1"
_MAGIC = b"webhook-receipt-archive-v1\n"
_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE objects (
    sha256 TEXT PRIMARY KEY, payload BLOB NOT NULL,
    delivery_id TEXT UNIQUE NOT NULL, task_digest TEXT NOT NULL
);
CREATE INDEX object_task ON objects(task_digest);
CREATE TABLE tombstones (
    delivery_id TEXT PRIMARY KEY, task_digest TEXT NOT NULL,
    primary_delivery_id TEXT NOT NULL, completed_at REAL NOT NULL,
    archive_ref TEXT NOT NULL REFERENCES objects(sha256)
);
CREATE UNIQUE INDEX primary_task ON tombstones(task_digest)
    WHERE delivery_id=primary_delivery_id;
CREATE TABLE cleanup (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    manifest BLOB NOT NULL, sha256 TEXT NOT NULL
);
PRAGMA user_version=1;
COMMIT;
"""


def enabled():
    return os.environ.get("WEBHOOK_RECEIPT_ARCHIVE") == "1"


def _require(condition, message):
    if not condition:
        raise r.ReceiptCorrupt(message)


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _present(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _completed(record):
    completion = record.get("completion")
    _require(record["status"] == "completed" and isinstance(completion, dict)
             and completion.get("task_digest") == record["task_digest"]
             and completion.get("terminal_count") == 0
             and completion.get("entry_count") == completion.get("next_entry_index")
             == len(record["task"].get("entries", [])), "unproven archive completion")
    finished = completion.get("finished_at")
    _require(type(finished) in (float, int) and math.isfinite(finished) and finished >= 0,
             "invalid archive completion time")
    return finished


def _index(primary):
    return r._json({"schema": 1, "durable": True, "task_digest": primary["task_digest"],
                    "primary_delivery_id": primary["delivery_id"]})


class Archive:
    def __init__(self, store):
        self.store = store
        self.root = store.spool / _DIRECTORY
        self.marker = store.spool / _MARKER
        self.path = self.root / "receipts.sqlite3"

    def _sync(self):
        # The DB is much larger than a hot record. Never read it as one file.
        fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                     and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
                     and 0 < info.st_size <= MAX_ARCHIVE_BYTES, "unsafe archive database")
            os.fsync(fd)
        finally:
            os.close(fd)
        r._fsync_directory(self.root)
        r._fsync_directory(self.store.spool)

    def initialize(self):
        """Publish the marker before the first transaction that can retire evidence."""
        if not _present(self.root):
            _require(not _present(self.marker), "receipt archive lost")
            self.root.mkdir(mode=0o700)
        r._private_directory(self.root)
        if not _present(self.marker):
            if not _present(self.path):
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                os.close(fd)
            with self._connection(initializing=True) as db:
                if db.execute("PRAGMA user_version").fetchone()[0] == 0:
                    db.executescript(_SCHEMA)
                _require(db.execute("PRAGMA user_version").fetchone()[0] == 1
                         and db.execute("SELECT 1 FROM tombstones LIMIT 1").fetchone() is None,
                         "unexpected nonempty unmarked archive")
            self._sync()
            self.store._write(self.marker, _MAGIC)

    @contextmanager
    def _connection(self, *, initializing=False):
        r._private_directory(self.root)
        if not initializing:
            _require(r._read(self.marker) == _MAGIC, "invalid archive marker")
        for file in self.root.iterdir():
            info = file.lstat()
            _require(file.name in {self.path.name, self.path.name + "-journal"}
                     and stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
                     and info.st_nlink == 1 and info.st_uid == os.getuid(),
                     "unsafe archive file")
        _require(_present(self.path) and self.path.lstat().st_size <= MAX_ARCHIVE_BYTES,
                 "missing or oversized archive database")
        try:
            with closing(sqlite3.connect(self.path.absolute().as_uri() + "?mode=rw",
                                         uri=True, timeout=1)) as db:
                db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, r.MAX_RECORD_BYTES + 65536)
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA synchronous=EXTRA")
                _require(db.execute("PRAGMA journal_mode").fetchone()[0] == "delete",
                         "unexpected archive journal mode")
                size = db.execute("PRAGMA page_size").fetchone()[0]
                pages = MAX_ARCHIVE_BYTES // size
                _require(pages > 0 and db.execute(f"PRAGMA max_page_count={pages}").fetchone()[0] <= pages,
                         "archive capacity exceeded")
                if not initializing:
                    _require(db.execute("PRAGMA user_version").fetchone()[0] == 1,
                             "unknown archive schema")
                with db:
                    yield db
        except sqlite3.Error as exc:
            if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
                raise r.ReceiptCapacityError("receipt archive full") from exc
            raise r.ReceiptCorrupt("archive database unavailable") from exc

    @staticmethod
    def _lookup(db, *, delivery=None, digest=None):
        condition = "delivery_id=?" if delivery else "task_digest=? AND delivery_id=primary_delivery_id"
        row = db.execute(
            "SELECT delivery_id,task_digest,primary_delivery_id,completed_at,archive_ref,"
            "(SELECT payload FROM objects o WHERE o.sha256=t.archive_ref "
            "AND o.delivery_id=t.delivery_id AND o.task_digest=t.task_digest) "
            "FROM tombstones t WHERE " + condition,
            (r._identifier(delivery or digest),)).fetchone()
        if row is None:
            # A damaged tombstone must not turn an existing object into new work.
            column = "delivery_id" if delivery else "task_digest"
            _require(db.execute("SELECT 1 FROM objects WHERE " + column + "=? LIMIT 1",
                                (delivery or digest,)).fetchone() is None, "missing tombstone")
            return None
        identity, task, primary, finished, ref, compressed = row
        _require(isinstance(compressed, bytes), "archive object missing")
        decoder = zlib.decompressobj()
        try:
            raw = decoder.decompress(compressed, r.MAX_RECORD_BYTES + 1)
        except zlib.error as exc:
            raise r.ReceiptCorrupt("archive decompression failed") from exc
        _require(decoder.eof and not decoder.unused_data and len(raw) <= r.MAX_RECORD_BYTES
                 and _sha(raw) == ref, "archive hash mismatch")
        record = r._validate(r._decode(raw), identity)
        _require(record["task_digest"] == task and record["primary_delivery_id"] == primary
                 and r._encode_record(record) == raw, "archive tombstone conflict")
        if primary == identity:
            _require(_completed(record) == finished, "archive completion conflict")
        else:
            original = Archive._lookup(db, digest=task)
            _require(original is not None and original["delivery_id"] == primary
                     and record["status"] == "accepted" and "completion" not in record
                     and _completed(original) == finished
                     and all(record[key] == original[key] for key in
                             ("task", "accepted_strategy", "accepted_revision")),
                     "archive alias conflict")
        return record

    def lookup(self, **keys):
        with self._connection() as db:
            record = self._lookup(db, **keys)
        if record is not None:
            self._sync()
        return record

    @staticmethod
    def _insert(db, record, finished):
        raw = r._encode_record(record)
        ref = _sha(raw)
        db.execute("INSERT INTO objects VALUES(?,?,?,?)",
                   (ref, zlib.compress(raw, 3), record["delivery_id"], record["task_digest"]))
        db.execute("INSERT INTO tombstones VALUES(?,?,?,?,?)",
                   (record["delivery_id"], record["task_digest"], record["primary_delivery_id"], finished, ref))

    def add_alias(self, record, primary):
        # The intent and immutable alias are the same canonical bytes. They
        # become durable together with the independent delivery index.
        _require(enabled(), "new archived aliases require archive admission")
        with self._connection() as db:
            self._insert(db, record, _completed(primary))
        confirmed = self.lookup(delivery=record["delivery_id"])
        _require(confirmed == record, "archive alias confirmation failed")
        return confirmed

    def migrate(self, groups):
        ids = [identity for group in groups for identity in group]
        manifest = r._json(ids)
        with self._connection() as db:
            db.execute("INSERT INTO cleanup VALUES(1,?,?)", (manifest, _sha(manifest)))
            for group in groups:
                finished = _completed(self.store._record(group[0]))
                for identity in group:
                    self._insert(db, self.store._record(identity), finished)
            # Reject malformed source evidence before publishing a cleanup intent.
            for identity in ids:
                for path, expected in self._files(db, identity):
                    _require(r._read(path) == expected, "noncanonical archive source")
        self.recover()

    def _files(self, db, identity):
        record = self._lookup(db, delivery=identity)
        _require(record is not None, "missing archived receipt")
        name = identity + ".json"
        raw = r._encode_record(record)
        if record.get("alias_intent_schema") == 1:
            yield self.store.intents / name, raw
        yield self.store.directory / name, raw
        if identity == record["primary_delivery_id"]:
            digest = record["task_digest"]
            _require(not _queued(self.store.spool, digest), "archived task still queued")
            yield self.store.tasks / (digest + ".json"), _index(record)

    def recover(self):
        """Finish only a fully committed batch. Missing files may already be retired."""
        with self._connection() as db:
            row = db.execute("SELECT manifest,sha256 FROM cleanup").fetchone()
            if row is None:
                return 0
            _require(enabled(), "archive cleanup requires explicit enablement")
            raw, digest = row
            _require(_sha(raw) == digest, "archive manifest hash mismatch")
            ids = r._decode(raw)
            _require(isinstance(ids, list) and 1 <= len(ids) <= MAX_BATCH
                     and len(set(ids)) == len(ids), "invalid archive manifest")
            self._sync()
            self.store._barrier(self.marker)
            paths = []
            for identity in ids:
                for path, expected in self._files(db, identity):
                    r._private_directory(path.parent)
                    _require(not _present(path.with_name(path.name + ".pending")),
                             "pending hot write during recovery")
                    if _present(path):
                        _require(r._read(path) == expected, "hot file differs from archive")
                    paths.append(path)
            for path in paths:
                path.unlink(missing_ok=True)
            for directory in {path.parent for path in paths}:
                r._fsync_directory(directory)
            db.execute("DELETE FROM cleanup")
            return len(ids)

    def stats(self):
        with self._connection() as db:
            count = db.execute("SELECT count(*) FROM tombstones").fetchone()[0]
        return count, self.path.lstat().st_size


def existing(store):
    archive = Archive(store)
    if _present(archive.marker) or _present(archive.root):
        archive.recover()
        return archive
    return None


def _queued(spool, digest):
    for parent in (spool, spool / "inflight", spool / "dead-letter"):
        if _present(parent):
            r._private_directory(parent)
            if any(parent.glob(digest + ".*")):
                return True
    return False


def _inventory(store):
    # Do not invoke the normal .pending or alias recovery paths in an archive pass.
    for directory in (store.directory, store.tasks, store.intents):
        if directory == store.intents and not _present(directory):
            continue
        r._private_directory(directory)
        for path in directory.iterdir():
            if path in (store.tasks, store.intents):
                continue
            _require(path.suffix == ".json" and stat.S_ISREG(path.lstat().st_mode),
                     "pending or unknown hot artifact")
            r._identifier(path.stem)
    headers = store._headers()
    groups = {}
    for identity, head in headers.items():
        _require(_present(store.directory / (identity + ".json")), "intent without receipt")
        groups.setdefault(head["task_digest"], []).append(identity)
    _require({path.stem for path in store.tasks.iterdir()} == set(groups), "hot index set mismatch")
    for digest, group in groups.items():
        primary = headers[group[0]]["primary_delivery_id"]
        _require(primary in group and all(headers[i]["primary_delivery_id"] == primary for i in group)
                 and r._read(store.tasks / (digest + ".json")) ==
                 _index({"task_digest": digest, "delivery_id": primary}), "invalid hot task group")
        group.remove(primary)
        group.insert(0, primary)
    return headers, groups


def archive_locked(store, batch_size):
    """Run a bounded migration. The caller owns admission and the spool flock."""
    _require(enabled(), "archive disabled")
    if type(batch_size) is not int or not 1 <= batch_size <= MAX_BATCH:
        raise ValueError("invalid receipt archive batch size")
    r._private_directory(store.spool)
    archive = Archive(store)
    if _present(archive.root) or _present(archive.marker):
        archive.initialize()
        archive.recover()
    headers, groups = _inventory(store) if store._directories() else ({}, {})
    reserved = sum(head["_reserved_bytes"] for head in headers.values())
    selected, count = [], 0
    if len(headers) >= HOT_RECORDS or reserved >= HOT_BYTES:
        # Retire whole alias groups first. They consume the costliest intent
        # reservations and cannot fit once only a single batch slot remains.
        for digest, group in sorted(groups.items(), key=lambda item: -len(item[1])):
            if len(group) + count > batch_size or _queued(store.spool, digest):
                continue
            primary = store._record(group[0])
            if primary["status"] != "completed":
                continue
            _completed(primary)
            selected.append(group)
            count += len(group)
            if count == batch_size:
                break
        if selected:
            archive.initialize()
            archive.migrate(selected)
            reserved -= sum(headers[i]["_reserved_bytes"] for group in selected for i in group)
    tombstones, size = archive.stats() if _present(archive.root) else (0, 0)
    return {"enabled": True, "archived": count, "hot_records": len(headers) - count,
            "reserved_bytes": reserved, "tombstones": tombstones, "archive_bytes": size}


def import_validated_completed(spool, record):
    """Import one historical primary. Caller holds the same exclusive spool lock."""
    return bool(import_validated_batch(spool, [record]))


def import_validated_batch(spool, records):
    """Install verified historical primaries together. Never modify the source.

    The caller owns the spool lock and verifies the source manifest. Check hot
    delivery and task identity once for the whole batch while that lock is held.
    """
    _require(enabled(), "archive disabled")
    _require(isinstance(records, (list, tuple)) and 1 <= len(records) <= MAX_BATCH,
             "invalid historical batch")
    store = r.ReceiptStore(spool)
    r._private_directory(store.spool)
    archive = Archive(store)
    archive.initialize()
    store._directories(create=True)
    headers, groups = _inventory(store)
    count = 0
    with archive._connection() as db:
        for record in records:
            _require(isinstance(record, dict), "expected historical receipt")
            identity = r._identifier(record.get("delivery_id"))
            r._validate(record, identity)
            finished = _completed(record)
            digest = record["task_digest"]
            _require(identity == record["primary_delivery_id"] and "_reserved_bytes" in record
                     and len(r._encode_record(record)) <= r.MAX_RECORD_BYTES, "invalid historical primary")
            _require(identity not in headers and digest not in groups and not _queued(store.spool, digest),
                     "historical task conflicts with active evidence")
            previous = archive._lookup(db, delivery=identity)
            if previous is not None:
                _require(previous == record, "historical archive mismatch")
                continue
            _require(archive._lookup(db, digest=digest) is None, "historical task conflict")
            archive._insert(db, record, finished)
            count += 1
    archive._sync()
    with archive._connection() as db:
        for record in records:
            _require(archive._lookup(db, delivery=record["delivery_id"]) == record
                     and archive._lookup(db, digest=record["task_digest"]) == record,
                     "historical receipt confirmation failed")
    return count
