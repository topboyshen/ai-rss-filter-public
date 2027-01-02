#!/usr/bin/env python3
"""Read-only continuation and optional webhook inventory before cutover or rollback.

Run against quiescent directories. A passing sample cannot fence concurrent writers.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import independent_drain_inventory as inventory  # noqa: E402
from services import natural_overflow_staging as staging  # noqa: E402
from services import natural_score_continuations as store  # noqa: E402
from services import webhook_receipts as receipts  # noqa: E402


def _stamp(path: Path) -> tuple[int, int, int]:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("invalid journal directory")
    return info.st_dev, info.st_ino, info.st_mtime_ns


def _check_idle(lock: Path) -> None:
    """Probe an existing lock without creating files or waiting for writers."""
    if not os.path.lexists(lock):
        return
    if not stat.S_ISREG(lock.lstat().st_mode):
        raise ValueError("unexpected lock entry")
    with os.fdopen(os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)


def _count_locks(path: Path) -> int:
    if not os.path.lexists(path):
        return 0
    before = _stamp(path)
    count = 0
    for lock in path.iterdir():
        _check_idle(lock)
        count += 1
        if count > store.MAX_RECORDS:
            raise ValueError("lock limit exceeded")
    if before != _stamp(path):
        raise ValueError("lock inventory changed")
    return count


def inspect_journal(directory: Path, target_limit: int) -> dict:
    if not 1 <= target_limit <= store.MAX_RECORDS:
        raise ValueError("unsupported target limit")
    if directory.absolute() != directory.resolve(strict=True):
        raise ValueError("use the physical journal directory")
    before = _stamp(directory)
    _check_idle(directory / ".lock")
    states = dict.fromkeys(sorted(store.ACTIVE_STATES | store.TERMINAL_STATES), 0)
    manual_review = 0
    for path in store._paths(directory):
        data = store._read(path)
        states[data["state"]] += 1
        manual_review += bool(data.get("manual_review"))
    quarantined = sum(1 for _ in _inventory_files(directory / ".quarantine", limit=store.MAX_RECORDS))
    for path in directory.iterdir():
        if path.name not in {".lock", ".locks", ".quarantine"} and path.suffix != ".json":
            raise ValueError("unexpected journal entry")
    locks = _count_locks(directory / ".locks")
    total = sum(states.values()) + quarantined
    active = sum(states[name] for name in store.ACTIVE_STATES)
    blockers = []
    if active:
        blockers.append("drain_active_before_strategy_change")
    if manual_review:
        blockers.append("review_frozen_results")
    if quarantined:
        blockers.append("review_quarantine")
    if max(total, locks) >= target_limit:
        blockers.append("target_capacity")
    descriptors = inventory.lock_descriptor_budget(locks, roots_held=False)
    if descriptors["shortfall"]:
        blockers.append("insufficient_lock_descriptors")
    # Lower bound only. Count discovery + recheck for each lock and a directory
    # entry, open and at least one chunk per record. Spool and larger files add work.
    minimum = 2 * locks + 3 * sum(states.values())
    limit = inventory.journal_file_limit(records=sum(states.values()), locks=locks)
    if minimum >= limit:
        blockers.append("inventory_file_budget")
    staging_directory = directory.parent / "overflow_staging"
    try:
        if os.path.lexists(staging_directory):
            _stamp(staging_directory)
            _check_idle(staging_directory / ".lock")
        staging_view = staging.overview(None, directory=staging_directory)
    except (OSError, ValueError, TypeError):
        staging_view = {"unreadable": 1}
    if staging_view.get("unreadable"):
        blockers.append("staging_inventory_unavailable")
    if staging_view.get("staged", 0):
        blockers.append("drain_staged_before_strategy_change")
    if staging_view.get("manual_review"):
        blockers.append("review_staging_frozen_results")
    if staging_view.get("quarantined"):
        blockers.append("review_staging_quarantine")
    if sum(staging_view.get(key, 0) for key in ("expired", "contract_changed", "invalid")):
        blockers.append("review_staging_tombstones")
    if before != _stamp(directory):
        blockers.append("inventory_changed")
    return {
        "ok": not blockers, "target_limit": target_limit, "active": active, "total": total,
        "lock_descriptors": descriptors,
        "journal_scan": {"minimum_units": minimum, "shared_limit": limit},
        "quarantined": quarantined, "manual_review": manual_review, "locks": locks, "states": states,
        "staging": staging_view, "blockers": blockers,
    }


def _inventory_files(directory: Path, children=(), *, limit=2 * receipts.MAX_RECORDS + 2,
                     allow_archive=False):
    if not os.path.lexists(directory):
        return
    before = _stamp(directory)
    archive_names = {inventory.ARCHIVE_DIRECTORY, inventory.ARCHIVE_MARKER}
    for count, path in enumerate(directory.iterdir(), 1):
        if count > limit + len(children):
            raise ValueError("unexpected inventory size")
        if path.name in children:
            _stamp(path)
            continue
        if allow_archive and path.name in archive_names:
            yield path
            continue
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("unexpected inventory entry")
        yield path
    if before != _stamp(directory):
        raise ValueError("inventory changed")


def _receipt_files(directory, children, counts):
    for path in _inventory_files(directory, children):
        if path.name.endswith(".json.pending"):
            counts["unconfirmed"] += 1
            continue
        if path.suffix != ".json" or not store._is_key(path.stem):
            raise ValueError("unknown receipt file")
        counts["receipt_bytes"] += path.lstat().st_size
        if counts["receipt_bytes"] > receipts.MAX_BYTES:
            raise ValueError("receipt byte limit exceeded")
        yield path.stem, receipts._read(path)


def _inspect_receipts(directory: Path, counts: dict):
    """Read immutable files directly. ReceiptStore.load can recover pending writes."""
    primary_by_task, aliases, intents = {}, [], {}
    delivery_ids, task_digests = set(), set()
    for delivery, raw in _receipt_files(directory, ("tasks", "alias-intents"), counts):
        record = receipts._validate(receipts._decode(raw), delivery)
        counts["receipts"] += 1
        if counts["receipts"] > receipts.MAX_RECORDS or "_reserved_bytes" not in record:
            raise ValueError("invalid receipt inventory")
        task, primary = record["task_digest"], record["primary_delivery_id"]
        delivery_ids.add(delivery)
        task_digests.add(task)
        if primary == delivery:
            if task in primary_by_task:
                raise ValueError("multiple primary receipts")
            primary_by_task[task] = primary
            counts["accepted"] += record["status"] == "accepted"
        else:
            # An alias stays accepted even after its primary has completed.
            aliases.append((task, primary))
            if record.get("alias_intent_schema") == 1:
                intents[delivery] = hashlib.sha256(raw).digest()
    if any(primary_by_task.get(task) != primary for task, primary in aliases):
        raise ValueError("unresolved receipt alias")
    for delivery, raw in _receipt_files(directory / "alias-intents", (), counts):
        if intents.pop(delivery, None) != hashlib.sha256(raw).digest():
            raise ValueError("unresolved receipt intent")
    for task, raw in _receipt_files(directory / "tasks", (), counts):
        primary = primary_by_task.pop(task, None)
        if primary is None or raw != receipts._json({
            "schema": 1, "durable": True, "task_digest": task, "primary_delivery_id": primary,
        }):
            raise ValueError("invalid receipt index")
    if intents or primary_by_task:
        raise ValueError("incomplete receipt inventory")
    return delivery_ids, task_digests


def inspect_spool(directory: Path, *, archive_watermark=None) -> dict:
    """Block all work, including old envelopes with no receipt or strategy."""
    if directory.absolute() != directory.resolve(strict=True):
        raise ValueError("use the physical spool directory")
    before = _stamp(directory)
    _check_idle(directory / ".lock")
    counts = dict.fromkeys(("pending", "inflight", "dead_letter", "quarantined", "unconfirmed",
                            "receipts", "receipt_bytes", "accepted"), 0)
    queues = {"inflight": "inflight", "dead-letter": "dead_letter",
              ".quarantine": "quarantined", "quarantine": "quarantined"}
    archive_names = {inventory.ARCHIVE_DIRECTORY, inventory.ARCHIVE_MARKER}
    pending_digests = set()
    for path in _inventory_files(directory, (*queues, "receipts"), allow_archive=True):
        if path.name in archive_names:
            continue
        if path.name not in {".lock", ".completed-digests"}:
            counts["pending" if path.suffix == ".json" else "unconfirmed"] += 1
            if path.suffix == ".json":
                pending_digests.add(path.stem)
    for name, key in queues.items():
        counts[key] += sum(1 for _ in _inventory_files(directory / name))
    delivery_ids, task_digests = _inspect_receipts(directory / "receipts", counts)
    reader = inventory.Reader(5)
    try:
        archive = inventory._archive(reader, directory, watermark=archive_watermark)
        reader.verify_unchanged()
    except inventory.InventoryError as exc:
        raise ValueError("receipt archive inventory invalid") from exc
    archive_ids = getattr(reader, "archive_ids", {})
    if archive_ids and (
        archive_ids.get("delivery_ids", set()) & delivery_ids
        or archive_ids.get("task_digests", set()) & (task_digests | pending_digests)
    ):
        raise ValueError("receipt archive conflicts with hot storage")
    blockers = [f"spool_{key}" for key in (
        "pending", "inflight", "dead_letter", "quarantined", "unconfirmed", "accepted",
    ) if counts[key]]
    if archive.get("cleanup_pending"):
        blockers.append("archive_cleanup_pending")
    if _stamp(directory) != before:
        blockers.append("spool_inventory_changed")
    return {"ok": not blockers, "blockers": blockers, **counts}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--spool-directory", type=Path, help="also require an idle physical WEBHOOK_SPOOL_DIR")
    parser.add_argument("--target-limit", type=int, default=store.MAX_RECORDS)
    parser.add_argument("--archive-watermark", type=Path)
    args = parser.parse_args(argv)
    try:
        result = inspect_journal(args.directory, args.target_limit)
        if args.spool_directory is not None:
            if args.directory.samefile(args.spool_directory):
                raise ValueError("journal and spool must be distinct")
            watermark = None
            if args.archive_watermark is not None:
                watermark = json.loads(args.archive_watermark.read_bytes())
            result["spool"] = inspect_spool(args.spool_directory, archive_watermark=watermark)
            result["blockers"].extend(result["spool"]["blockers"])
            result["ok"] = not result["blockers"]
    except (OSError, ValueError, RuntimeError, TypeError, OverflowError, receipts.ReceiptError) as exc:
        # Do not expose private links, identities, filenames, configuration or input text.
        result = {"ok": False, "blockers": ["inventory_unavailable"], "error": type(exc).__name__}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
