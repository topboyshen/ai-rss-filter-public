#!/usr/bin/env python3
"""Run the bounded possible-same shadow scan.

Dry-run is the default.  Persisting edges requires both ``--write`` and an
explicit ``--db`` path, so the command cannot silently mutate the default
production database.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.event_possible_same_shadow import (  # noqa: E402
    DEFAULT_LOOKBACK_SECONDS,
    DEFAULT_MAX_EVENTS,
    scan_possible_same_shadow,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, help="SQLite path; required with --write")
    parser.add_argument("--now", type=int)
    parser.add_argument(
        "--lookback-hours",
        type=int,
        default=DEFAULT_LOOKBACK_SECONDS // 3600,
    )
    parser.add_argument("--max-events", type=int, default=DEFAULT_MAX_EVENTS)
    parser.add_argument("--actor", default="possible-same-shadow")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    if args.write and args.db is None:
        parser.error("--write requires --db; dry-run is the default")

    if args.db is not None:
        conn = sqlite3.connect(str(args.db))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
    else:
        from db import database

        conn = sqlite3.connect(database.DB_PATH)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
    try:
        result = scan_possible_same_shadow(
            conn,
            now=args.now,
            lookback_seconds=args.lookback_hours * 3600,
            max_events=args.max_events,
            actor=args.actor,
            write=args.write,
        )
    finally:
        conn.close()
    print(json.dumps(result.as_dict(), ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if result.errors == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
