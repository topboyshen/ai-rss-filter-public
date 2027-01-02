#!/usr/bin/env python3
"""Reduce local replay/diagnostic CSVs and optional finalized Gold to public counts."""

import argparse
import csv
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services.quality_review import FILENAME, MAX_SIZE, project  # noqa: E402
from services.score_gold import validate_finalized  # noqa: E402


def _rows(path, link):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        names = reader.fieldnames or []
        if not names or len(names) != len(set(names)):
            raise ValueError("invalid CSV columns")
        rows = list(reader)
    if not rows or any(None in row or None in row.values() for row in rows):
        raise ValueError("empty or incomplete CSV")
    for key in ("编号", link):
        values = {row[key].strip() for row in rows}
        if not all(values) or len(values) != len(rows):
            raise ValueError("blank or duplicated sample")
    return rows


def _period(rows, field):
    days = [datetime.strptime(row[field], "%Y-%m-%d %H:%M:%S").date() for row in rows]
    return dict(start=min(days).isoformat(), end=max(days).isoformat())


def blind_counts(path):
    rows = _rows(path, "原链接")
    for row in rows:
        if row["盲标"] not in {"重要", "一般", "信息不足"} or any(
            row[key] not in {"可见", "未见"} for key in ("原版30分钟内", "新版30分钟内")
        ):
            raise ValueError("unknown or incomplete blind labels")
        for variant in ("原版", "新版"):
            hits = int(row[f"{variant}可见检查数"])
            if not 0 <= hits <= 8 or (hits > 0) != (row[f"{variant}30分钟内"] == "可见"):
                raise ValueError("inconsistent visibility checks")
    subset = [row for row in rows if row["盲标"] == "重要"]
    return dict(**_period(rows, "首次收录"), events=len(rows), important=len(subset),
                missed_before=sum(row["原版30分钟内"] == "未见" for row in subset),
                missed_after=sum(row["新版30分钟内"] == "未见" for row in subset))


def audit_counts(path):
    rows = _rows(path, "原始链接")
    for row in rows:
        if (row["原题绑定"] != "bound" or row["原答复留存"] not in {"有", "无"}
                or any(row[key] not in {"通过", "数字", "事件"} for key in ("原题照抄", "错误断言"))):
            raise ValueError("unknown or unbound checks")
    return dict(**_period(rows, "收录北京时间"), cases=len(rows),
                titles_accepted=sum(row["原题照抄"] == "通过" for row in rows),
                false_claims_accepted=sum(row["错误断言"] == "通过" for row in rows),
                originals_missing=sum(row["原答复留存"] == "无" for row in rows))


def human_counts(path):
    pack = json.loads(path.read_bytes())
    validate_finalized(pack)
    return dict(strategy_version=pack["manifest"]["strategy_version"], reviewed=len(pack["items"]),
                supported=sum(item["labels"]["reason_is_supported"] == 1 for item in pack["items"]))


def publish(directory, day, *, blind=None, audit=None, gold=None):
    """Publish a complete batch; never merge stale data from the previous release."""
    if day > datetime.now(timezone(timedelta(hours=8))).date():
        raise ValueError("review date is in the future")
    payload = dict(schema=1, reviewed_on=day.isoformat(), blind=blind_counts(blind) if blind else None,
                   audit=audit_counts(audit) if audit else None, human=human_counts(gold) if gold else None)
    projected = project(payload, (payload["human"] or {}).get("strategy_version"))
    content = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    if projected["status"] == "unavailable" or len(content) > MAX_SIZE:
        raise ValueError("invalid review batch")
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as file:
        tmp = Path(file.name)
        try:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
            os.replace(tmp, directory / FILENAME)
        finally:
            tmp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reviewed-on", type=date.fromisoformat, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--blind", type=Path)
    parser.add_argument("--audit", type=Path)
    parser.add_argument("--gold", type=Path)
    args = parser.parse_args()
    try:
        publish(args.directory, args.reviewed_on, blind=args.blind, audit=args.audit, gold=args.gold)
    except (ValueError, KeyError, TypeError, OSError, csv.Error, AttributeError):
        parser.error("Invalid review input or target; no batch was published.")


if __name__ == "__main__":
    main()
