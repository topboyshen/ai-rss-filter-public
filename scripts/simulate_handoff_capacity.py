"""Offline minute-bucket capacity model. No live I/O, database or model calls.

Each arriving row is ACKed and completed in the same minute. One cleanup pass
and one archive pass are available per minute. Held rows never expire. Archived
records are retained indefinitely. This estimates storage pressure, not I/O
throughput, delivery latency, admission leases, or recovery correctness.
"""
from __future__ import annotations

import argparse
from collections import deque
import json
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import sender_capacity as limits, webhook_receipt_archive as archive, webhook_receipts as hot

DAY = 24 * 60
HOURS = (72, 168, 744)


def simulate(*, daily_rows=4000, held=1000, max_rows=limits.MAX_CONFIGURED_ROWS,
             charged_bytes=3584, reserved_bytes=32768, archive_bytes=8192,
             cleanup_batch=20, archive_batch=32):
    """Return projected peaks and the first 90% stop, without clearing any holds."""
    if not (limits.DEFAULT_ROWS <= max_rows <= limits.MAX_CONFIGURED_ROWS
            and daily_rows > 0 and held >= 0 and min(charged_bytes, reserved_bytes, archive_bytes) > 0
            and 0 <= cleanup_batch <= 20 and 0 <= archive_batch <= archive.MAX_BATCH):
        raise ValueError("invalid capacity model inputs")
    bounds = {"sender_rows": max_rows, "sender_bytes": limits.CAPACITY_BYTES,
              "hot_records": hot.MAX_RECORDS, "hot_bytes": hot.MAX_BYTES,
              "archive_bytes": archive.MAX_ARCHIVE_BYTES}
    peak = dict.fromkeys(bounds, 0)
    expires = deque()
    snapshots = {}
    report = {"checkpoints": snapshots, "stop": None}
    created = cleaned = archived = 0
    for minute in range(1, HOURS[-1] * 60 + 1):
        remaining = cleanup_batch
        while expires and expires[0][0] <= minute and remaining:
            expiry, count = expires.popleft()
            removed = min(count, remaining)
            remaining -= removed
            cleaned += removed
            if removed < count:
                expires.appendleft((expiry, count - removed))

        incoming = daily_rows * minute // DAY - created
        if incoming:
            expires.append((minute + 7 * DAY, incoming))
            created += incoming
        sender = held + created - cleaned
        before_archive = created - archived
        if before_archive >= archive.HOT_RECORDS or before_archive * reserved_bytes >= archive.HOT_BYTES:
            archived += min(archive_batch, before_archive)
        current = {"sender_rows": sender, "sender_bytes": sender * charged_bytes,
                   "hot_records": before_archive, "hot_bytes": before_archive * reserved_bytes,
                   "archive_bytes": archived * archive_bytes}
        for name, value in current.items():
            peak[name] = max(peak[name], value)
            if value * 10 >= bounds[name] * 9:
                report["stop"] = {"minute": minute, "resource": name, "value": value, "limit": bounds[name]}
                return report
        if minute in (hour * 60 for hour in HOURS):
            snapshots[str(minute // 60)] = {
                "created": created, "cleaned": cleaned, "held": held, "retained": sender,
                "hot": created - archived, "archived": archived, "peak": peak.copy(),
                "peak_percent": {k: round(100 * n / bounds[k], 2) for k, n in peak.items()}}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--daily-rows", type=int, default=4000)
    parser.add_argument("--held", type=int, default=1000)
    parser.add_argument("--max-rows", type=int, default=limits.MAX_CONFIGURED_ROWS)
    parser.add_argument("--charged-bytes", type=int, default=3584)
    parser.add_argument("--reserved-bytes", type=int, default=32768)
    parser.add_argument("--archive-bytes", type=int, default=8192)
    inputs = vars(parser.parse_args())
    try:
        report = simulate(**inputs)
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps({"scope": "synthetic_capacity_projection_only", "inputs": inputs,
                      "cleanup_rows_per_minute": 20, "archive_rows_per_minute": 32,
                      "controlled_admission_simulated": False, **report}, sort_keys=True))
    return int(report["stop"] is not None)


if __name__ == "__main__":
    raise SystemExit(main())
