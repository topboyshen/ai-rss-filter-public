#!/usr/bin/env python3
"""Verify one or more SZSE disclosure dates with no model or application writes."""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from contextlib import closing, nullcontext
from datetime import date
from functools import partial
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.szse_disclosures import Catalogue, Incomplete, client, frozen_reader
from services.szse_review import known_links, secondary_reasons
from services.szse_store import entries, reconcile, summary, writer


def _parse(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", dest="days", type=date.fromisoformat, action="append", required=True)
    parser.add_argument("--store", type=Path, required=True, help="private sidecar directory")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--offline", type=Path, help="root/YYYY-MM-DD/page-NNNN.json")
    source.add_argument("--live", action="store_true", help="read only the official public JSON endpoint")
    source.add_argument("--saved", action="store_true", help="inspect the saved catalogue, read-only")
    evidence = parser.add_mutually_exclusive_group()
    evidence.add_argument("--handled", type=Path, help="one handled official UUID SHA-256 per line")
    evidence.add_argument("--database", type=Path, help="application database opened read-only")
    parser.add_argument("--list", choices=("review", "secondary", "all"), help="include records in the output")
    args = parser.parse_args(argv)
    if args.saved and (args.handled or args.database):
        parser.error("--saved does not reclassify records")
    if not args.saved and not (args.handled or args.database):
        parser.error("a handled-ID file or a read-only application database is required")
    if len(set(args.days)) != len(args.days):
        parser.error("duplicate date")
    return args


def _lookup(options):
    if options.database:
        return partial(known_links, options.database)
    handled = set(options.handled.read_text(encoding="utf-8").splitlines())
    if not all(re.fullmatch("[0-9a-f]{64}", value) for value in handled):
        raise ValueError("invalid handled ID hash")
    return lambda items: handled


def _saved(root):
    path = root / "catalogue.sqlite3"
    if path.is_symlink() or not path.is_file():
        raise Incomplete("no_saved_catalogue")
    db = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=1.0)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    return closing(db)


def _listed(db, day, mode):
    for row in entries(db, day):
        if mode == "secondary":
            reasons = secondary_reasons(row["title"], row["disposition"])
            if reasons:
                yield dict(row, secondary_reasons=reasons)
        elif mode == "all" or row["disposition"] == "review":
            yield row


def main(argv=None):
    args = _parse(argv)
    lookup = None if args.saved else _lookup(args)
    result = []
    catalogue = _saved(args.store) if args.saved else writer(args.store)
    with catalogue as db, (client() if args.live else nullcontext()) as http:
        read = Catalogue(http, seconds=600) if args.live else frozen_reader(args.offline)
        for day in args.days:
            if args.saved and not db.execute("SELECT 1 FROM days WHERE day=?", (day.isoformat(),)).fetchone():
                raise Incomplete("no_saved_day")
            report = summary(db, day) if args.saved else reconcile(db, day, read, lookup)
            if args.list:
                report["items"] = list(_listed(db, day, args.list))
            result.append(report)
            if report["error"] in ("rate_limited", "time_budget"):
                break
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(any(r["status"] != "complete" or r["dispositions"].get("unknown") for r in result))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Incomplete as error:
        sys.exit(str(error))
