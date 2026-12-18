"""Exercise the receipt archive in two private, synthetic temporary spools.

Run with Python 3.11 -I -B. There is no option to supply a spool or a database.
The child exits immediately after the first committed hot-file removal. The
parent opens a fresh store, reconciles that batch, migrates to low water, then
restores and checks every original. This is not a hardware power-loss test.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import fcntl
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import webhook_receipt_archive as archive, webhook_receipts as receipts

BATCH = 32
INTERRUPTED = 73
HISTORY = 8
IDENTITY = {"strategy": "synthetic-contract", "revision": "a" * 40}


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


@contextmanager
def locked(spool):
    with os.fdopen(os.open(spool / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield receipts.ReceiptStore(spool)


def fixture(number, *, alias_of=None, spaces=0):
    task = {"entries": [{"id": number, "title": f"Fixture {number}",
                         "url": f"https://synthetic.invalid/{number}"}]}
    body = b" " * spaces + receipts._json({"event_type": "new_entries", **task})
    row = receipts.accepted_record(body, task, accepted_at=1700000000 + number,
                                   primary=alias_of, **IDENTITY)
    if alias_of is None and number != 1:
        terminal = number == 2
        row.update(status="terminal" if terminal else "completed",
                   completion={"task_digest": row["task_digest"], "entry_count": 1,
                               "next_entry_index": 1, "terminal_count": int(terminal),
                               "finished_at": 1700000010 + number})
    return receipts._validate(row, row["delivery_id"])


def seed(spool, size):
    # Seed valid on-disk snapshots directly, avoiding a quadratic ingress benchmark.
    expected, protected, aliases = {}, set(), set()
    with locked(spool) as store:
        store._directories(create=True)
        store._intent_directory(create=True)
        for number in range(1, size - 12 + 1):
            primary = fixture(number)
            group = [primary]
            if number <= 6:
                group.extend(fixture(number, alias_of=primary, spaces=n) for n in (1, 2))
            for row in group:
                key = row["delivery_id"]
                expected[key] = row
                data = receipts._encode_record(row)
                store._write(store.directory / (key + ".json"), data)
                if row is primary:
                    store._index(row)
                else:
                    store._write(store.intents / (key + ".json"), data)
                    aliases.add(key)
                if number <= 3:
                    protected.add(key)
            if number == 3:
                # A completed receipt still referenced by a queue file cannot retire.
                store._write(spool / (primary["task_digest"] + ".json"), receipts._json(primary["task"]))
        headers = store._headers()
        require(len(expected) == len(headers) == size and store._usage(headers)[1] < store.max_bytes,
                "seed exceeds the hot budget")
        for number in range(1, HISTORY + 1):
            row = fixture(-number)
            require(archive.import_validated_completed(spool, row), "history import failed")
            require(not archive.import_validated_completed(spool, row), "history import was not idempotent")
            expected[row["delivery_id"]] = row
    return expected, protected, aliases


def interrupt_first_unlink(spool):
    with locked(spool) as store:
        unlink = Path.unlink

        def crash(path, *args, **kwargs):
            unlink(path, *args, **kwargs)
            if path.parent in (store.directory, store.intents, store.tasks):
                os._exit(INTERRUPTED)

        Path.unlink = crash
        archive.archive_locked(store, BATCH)


def migrate(spool, size):
    child = multiprocessing.get_context("fork").Process(target=interrupt_first_unlink, args=(spool,))
    child.start()
    child.join(90)
    if child.is_alive():
        child.terminate()
        child.join()
    require(child.exitcode == INTERRUPTED, "first committed batch was not interrupted")
    with locked(spool) as store:
        database = archive.Archive(store)
        recovered = database.recover()
        require(0 < recovered <= BATCH and database.recover() == 0, "interrupted batch recovery failed")
        count = recovered
        passes = 0
        while True:
            result = archive.archive_locked(store, BATCH)
            passes += 1
            count += result["archived"]
            require(result["hot_records"] + count == size and result["tombstones"] == count + HISTORY,
                    "ledger totals disagree")
            if result["archived"] == 0:
                break
        require(result["hot_records"] < archive.HOT_RECORDS and result["reserved_bytes"] < archive.HOT_BYTES,
                "archive did not reach low water")
        return dict(recovered=recovered, migrated=count, hot_remaining=size-count, subsequent_passes=passes)


def add_new_alias(spool, expected, protected, aliases):
    with locked(spool) as store:
        hot = set(store._headers())
        require(protected <= hot and aliases - protected and not ((aliases - protected) & hot),
                "unfinished, queued or alias group retention failed")
        primary = expected[expected[next(iter(aliases - protected))]["primary_delivery_id"]]
        original = base64.b64decode(primary["raw_body_b64"], validate=True)
        body = b"   " + original
        alias, created = store.accept(body, primary["task"], accepted_at=1800000000, **IDENTITY)
        require(created and alias["primary_delivery_id"] == primary["delivery_id"]
                and not (store.directory / (alias["delivery_id"] + ".json")).exists(),
                "new alias did not bind to archived primary")
        for data, row in ((original, primary), (body, alias)):
            require(store.accept(data, primary["task"], **IDENTITY) == (row, False),
                    "repeat delivery created new work")
        expected[alias["delivery_id"]] = alias


def fingerprint(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


def restore(source, destination, expected, protected):
    with locked(source):
        before = fingerprint(source)
        shutil.copytree(source, destination)
    require(before == fingerprint(destination), "restored file hashes differ")
    with locked(destination) as store:
        database = archive.Archive(store)
        with database._connection() as db:
            require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
                    and not db.execute("PRAGMA foreign_key_check").fetchall()
                    and not db.execute("SELECT 1 FROM cleanup").fetchall(), "archive consistency failed")
            archived = dict(db.execute("SELECT delivery_id,archive_ref FROM tombstones"))
        hot = set(store._headers())
        require(protected <= hot and not hot.intersection(archived) and hot.union(archived) == set(expected),
                "restore lost or duplicated a delivery")
        queue_files = list(destination.glob("*.json"))
        require(len(queue_files) == 1 and queue_files[0].stem == fixture(3)["task_digest"],
                "queued original lost or duplicated")
        digest = hashlib.sha256()
        for key in sorted(expected):
            row = store.load(key)
            require(row == expected[key], "restored delivery differs")
            require(store.find_task(row["task_digest"]) == expected[row["primary_delivery_id"]],
                    "restored task identity differs")
            raw = receipts._encode_record(row)
            checksum = hashlib.sha256(raw).hexdigest()
            require(archived[key] == checksum if key in archived else before["receipts/" + key + ".json"] == checksum,
                    "restored receipt SHA mismatch")
            digest.update(bytes.fromhex(checksum))
        return dict(checked=len(expected), archive_rows=len(archived), files_verified=len(before),
                    receipt_set_sha256=digest.hexdigest(), archive_sha256=before[str(database.path.relative_to(destination))])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--small", action="store_true", help="2016 receipts, one genuine threshold crossing")
    args = parser.parse_args()
    size = 2016 if args.small else 3200
    os.umask(0o077)
    os.environ["WEBHOOK_RECEIPT_ARCHIVE"] = "1"
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="synthetic-receipt-drill-", dir="/tmp") as root:
        source, destination = Path(root) / "source", Path(root) / "restored"
        source.mkdir(mode=0o700)
        expected, protected, aliases = seed(source, size)
        observed = migrate(source, size)
        add_new_alias(source, expected, protected, aliases)
        verification = restore(source, destination, expected, protected)
    print(json.dumps({"scope": "synthetic_receipts_only", "initial_hot": size, "history": HISTORY,
                      "initial_aliases": len(aliases), "new_aliases": 1, "protected": len(protected),
                      **observed, **verification, "elapsed_seconds": round(time.monotonic() - start, 2)},
                     sort_keys=True))


if __name__ == "__main__":
    main()
