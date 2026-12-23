#!/usr/bin/env python3
"""Read-only preflight or opt-in recovery for legacy missing-verdict titles.

Default mode is a read-only SQLite preflight.  ``--apply`` first persists an
exact evidence binding, then converts only verified missing-verdict isolation
records into completed tombstones.  Output is privacy-bounded JSON: counts,
hashed identities and reason codes, never raw links or titles.
"""
from __future__ import annotations

import argparse
import json
import os
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strategy", default="", help="exact strategy_version filter")
    parser.add_argument("--database", default="", help="explicit SQLite database path")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="persist unique bindings and clear verified isolation tombstones",
    )
    args = parser.parse_args(argv)
    if args.database:
        os.environ["AI_FILTER_DB_PATH"] = os.path.abspath(args.database)
        from db import database
        database.DB_PATH = os.path.abspath(args.database)
    from services import title_binding_recovery as recovery
    report = (
        recovery.apply(args.strategy or None)
        if args.apply
        else recovery.preflight(args.strategy or None)
    )
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if report.get("ok", False) else 1


if __name__ == "__main__":
    sys.exit(main())
