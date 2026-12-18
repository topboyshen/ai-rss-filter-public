#!/usr/bin/env python3
"""Offline 90/180/365-day capacity model for separated tombstones and body shards.

Default parameters are an illustrative receipt profile for offline modeling:
4,953 B compressed body per record and 6,727 B per record in a monolithic
archive including indexes. They are not live measurements or configuration.
No production I/O, deletion, or deployment occurs here.
"""
from __future__ import annotations

import argparse
import json
import math

EXAMPLE_COMPRESSED_BODY_BYTES = 4953
EXAMPLE_MONOLITHIC_DB_BYTES = 6727
COMPACT_TOMBSTONE_BYTES = 512
BODY_SHARD_OVERHEAD_BYTES = 128
MONOLITHIC_CAP_BYTES = 2 * 1024**3
TOMBSTONE_CATALOG_CAP_BYTES = 2 * 1024**3
DEFAULT_BODY_CAP_BYTES = 12 * 1024**3


def simulate(*, daily_rows=4000, compressed_body_bytes=EXAMPLE_COMPRESSED_BODY_BYTES,
             monolithic_db_bytes=EXAMPLE_MONOLITHIC_DB_BYTES,
             compact_tombstone_bytes=COMPACT_TOMBSTONE_BYTES,
             body_overhead_bytes=BODY_SHARD_OVERHEAD_BYTES,
             monolithic_cap_bytes=MONOLITHIC_CAP_BYTES,
             tombstone_cap_bytes=TOMBSTONE_CATALOG_CAP_BYTES,
             body_cap_bytes=DEFAULT_BODY_CAP_BYTES):
    if not (daily_rows > 0 and min(compressed_body_bytes, monolithic_db_bytes,
                                   compact_tombstone_bytes, body_overhead_bytes,
                                   monolithic_cap_bytes, tombstone_cap_bytes, body_cap_bytes) > 0):
        raise ValueError("invalid capacity simulation input")
    per_day_monolithic = daily_rows * monolithic_db_bytes
    per_day_tombstones = daily_rows * compact_tombstone_bytes
    per_day_bodies = daily_rows * (compressed_body_bytes + body_overhead_bytes)
    per_day_separated = per_day_tombstones + per_day_bodies
    out = {
        "scope": "synthetic_archive_separation_projection_only",
        "inputs": {
            "daily_rows": daily_rows,
            "compressed_body_bytes": compressed_body_bytes,
            "monolithic_db_bytes_per_record": monolithic_db_bytes,
            "compact_tombstone_bytes_per_record": compact_tombstone_bytes,
            "body_shard_overhead_bytes_per_record": body_overhead_bytes,
            "monolithic_cap_bytes": monolithic_cap_bytes,
            "tombstone_catalog_cap_bytes": tombstone_cap_bytes,
            "body_shard_cap_bytes": body_cap_bytes,
        },
        "monolithic_days_to_2gib": round(monolithic_cap_bytes / per_day_monolithic, 1),
        "per_day_separated_bytes": {"tombstones": per_day_tombstones, "bodies": per_day_bodies,
                                    "total": per_day_separated},
        "days_to_tombstone_catalog_2gib": round(tombstone_cap_bytes / per_day_tombstones, 1),
        "days_to_body_cap": round(body_cap_bytes / per_day_bodies, 1),
        "horizons": {},
    }
    for days in (90, 180, 365):
        rows = daily_rows * days
        tombstones = rows * compact_tombstone_bytes
        bodies = rows * (compressed_body_bytes + body_overhead_bytes)
        out["horizons"][str(days)] = {
            "days": days,
            "rows": rows,
            "tombstone_catalog_bytes": tombstones,
            "body_shard_bytes": bodies,
            "total_separated_bytes": tombstones + bodies,
            "tombstone_pct_of_2gib": round(tombstones / tombstone_cap_bytes * 100, 2),
            "tombstone_fits_2gib": tombstones < tombstone_cap_bytes,
            "body_pct_of_cap": round(bodies / body_cap_bytes * 100, 2),
            "monolithic_bytes_if_unchanged": rows * monolithic_db_bytes,
            "monolithic_fits_2gib": rows * monolithic_db_bytes < monolithic_cap_bytes,
        }
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--daily-rows", type=int, default=4000)
    parser.add_argument("--body-cap-bytes", type=int, default=DEFAULT_BODY_CAP_BYTES)
    args = parser.parse_args()
    print(json.dumps(simulate(daily_rows=args.daily_rows, body_cap_bytes=args.body_cap_bytes),
                     indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
