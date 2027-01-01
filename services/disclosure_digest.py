"""Public SZSE titles for the first radar page. No database access by the reader."""
import json
import logging
import time
from datetime import date, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from services import dashboard_snapshots as store, home_snapshots as home

FILE = "szse-review-v1.json"
LIMIT = 200
TZ = ZoneInfo("Asia/Shanghai")


def _digest(db, now):
    today = datetime.fromtimestamp(now, TZ).date()
    start, end = (today - timedelta(days=6)).isoformat(), (today + timedelta(days=1)).isoformat()
    query = """SELECT c.day,c.uid,v.body FROM current_items c
               JOIN versions v ON v.uid=c.uid AND v.revision=c.revision
               WHERE c.day BETWEEN ? AND ? AND c.decision='review'
               ORDER BY c.day DESC,v.observed DESC,c.bundle,c.uid LIMIT ?"""
    rows = db.execute(query, (start, end, LIMIT + 1)).fetchall()
    items = [{"day": day, "id": uid, "title": json.loads(body)["title"]} for day, uid, body in rows[:LIMIT]]
    incomplete = db.execute("""SELECT 1 FROM days WHERE day BETWEEN ? AND ? AND status!='complete'
                               UNION ALL SELECT 1 FROM current_items WHERE day BETWEEN ? AND ?
                               AND decision='unknown' LIMIT 1""", (start, end, start, end)).fetchone()
    return dict(checked=now, partial=bool(incomplete), truncated=len(rows) > LIMIT, items=items)


def publish(db, *, clock=time.time):
    if not home.home_projections_enabled():
        return
    try:
        directory = home.home_snapshot_directory()
        store._ensure_directory(directory)
        target = directory / FILE
        home._validate_existing_target(target)
        payload = json.dumps(_digest(db, int(clock())), ensure_ascii=False).encode()
        home._atomic_write_bytes(directory, target, payload)
    except Exception as exc:
        logging.getLogger(__name__).warning("SZSE reading list unavailable (%s)", type(exc).__name__)


def _validated(data, now):
    if not isinstance(data, dict) or set(data) != {"checked", "partial", "truncated", "items"}:
        return False
    checked, rows = data["checked"], data["items"]
    if (type(checked) is not int or not 0 < checked <= now or now - checked > 86400
            or not isinstance(rows, list) or len(rows) > LIMIT
            or any(type(data[k]) is not bool for k in ("partial", "truncated"))):
        return False
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"day", "id", "title"}
                or not all(isinstance(field, str) for field in row.values())
                or not 0 < len(row["title"].strip()) <= 2048 or str(UUID(row["id"])) != row["id"]
                or date.fromisoformat(row["day"]).isoformat() != row["day"]):
            return False
    return True


def attach(body, *, clock=time.time):
    """A missing, stale or damaged optional projection cannot break the radar."""
    try:
        directory = home.home_snapshot_directory()
        store._validate_directory(directory)
        data = json.loads(store._read_bounded_file(directory / FILE))
        if _validated(data, clock()):
            payload = json.loads(body)
            payload["disclosure_review"] = data
            return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    except Exception:
        pass
    return body
