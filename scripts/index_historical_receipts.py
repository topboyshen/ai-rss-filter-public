"""Validate a local v1 archive and optionally add exact primaries to its original spool.

Read-only by default. No network client, webhook producer, scoring, overwrite or
hot-file removal is needed for normal import. Conflicts require operator review.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import webhook_receipt_archive as archive, webhook_receipts as receipt


def require(ok):
    if not ok:
        raise ValueError("historical receipt archive does not match reviewed evidence")


def verified(path, meta):
    data = receipt._read(path)
    require(len(data) == meta["size"] and hashlib.sha256(data).hexdigest() == meta["source_sha256"])
    return data


def inventory(root, spool, expected):
    for path in (root, root / "receipts", root / "tasks", spool):
        require(path.is_absolute() and path.resolve(strict=True) == path)
        receipt._private_directory(path)
    raw = receipt._read(root / "manifest.json")
    require(hashlib.sha256(raw).hexdigest() == expected)
    data = json.loads(raw)
    require(data["schema"] == "jd-receipt-archive-v1" and data["source_spool"] == str(spool)
            and data["archive_root"] == str(root))
    n = len(data["receipts"])
    require(0 < n <= receipt.MAX_RECORDS and n == len(data["tasks"]))
    tasks = {receipt._identifier(row["task_digest"]): row for row in data["tasks"]}
    entries = {receipt._identifier(row["delivery_id"]): row for row in data["receipts"]}
    require(len(tasks) == n == len(entries))
    require({row["task_digest"] for row in entries.values()} == set(tasks))
    for folder, keys in (("tasks", tasks), ("receipts", entries)):
        require({f.name for f in (root / folder).iterdir()} == {key + ".json" for key in keys})
    return tasks, entries


def read_records(root, tasks, entries):
    for identity, meta in entries.items():
        raw = verified(root / "receipts" / (identity + ".json"), meta)
        record = receipt._validate(receipt._decode(raw), identity)
        digest = record["task_digest"]
        require(record["primary_delivery_id"] == identity and meta["task_digest"] == digest
                and meta["status"] == record["status"] == "completed" and "_reserved_bytes" in record
                and record["accepted_at"] == meta["accepted_at"] and raw == receipt._encode_record(record))
        archive._completed(record)
        require(verified(root / "tasks" / (digest + ".json"), tasks[digest]) == archive._index(record))
        yield record, len(raw)


def add(spool, records):
    with os.fdopen(receipt._open_private(spool / ".lock"), "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return archive.import_validated_batch(spool, records)


def process(root, spool, expected, apply=False):
    tasks, entries = inventory(root, spool, expected)
    total = 0
    for _, size in read_records(root, tasks, entries):
        total += size
        require(total <= receipt.MAX_BYTES)
    added = 0
    if apply:
        require(archive.enabled())
        batch, used = [], 0
        for record, size in read_records(root, tasks, entries):
            if batch and (len(batch) >= 64 or used + size > receipt.MAX_RECORD_BYTES):
                added += add(spool, batch)
                batch, used = [], 0
            batch.append(record)
            used += size
        if batch:
            added += add(spool, batch)
    return dict(verified=len(entries), bytes=total, added=added, applied=apply)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--spool", type=Path, required=True)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(json.dumps(process(args.root, args.spool, args.manifest_sha256, args.apply)))
