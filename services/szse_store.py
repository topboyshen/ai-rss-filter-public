"""A separate, resumable SZSE catalogue. Only complete generations reach the reader."""
from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from services.szse_disclosures import Incomplete, decode_page, page_count
from services.szse_review import route

SCHEMA = """
CREATE TABLE IF NOT EXISTS days(
    day TEXT PRIMARY KEY, expected INTEGER, checked INTEGER, verified INTEGER,
    head TEXT, status TEXT NOT NULL, error TEXT, failed_page INTEGER
);
CREATE TABLE IF NOT EXISTS pages(
    day TEXT NOT NULL, page INTEGER NOT NULL, fetched INTEGER NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY(day, page)
);
CREATE TABLE IF NOT EXISTS versions(
    uid TEXT NOT NULL, revision INTEGER NOT NULL, day TEXT NOT NULL,
    observed INTEGER NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY(uid, revision)
);
CREATE TABLE IF NOT EXISTS current_items(
    uid TEXT PRIMARY KEY, day TEXT NOT NULL, revision INTEGER NOT NULL,
    decision TEXT NOT NULL, matched TEXT NOT NULL, bundle TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS current_day ON current_items(day, decision);
CREATE TABLE IF NOT EXISTS incidents(day TEXT, at INTEGER, page INTEGER, issue TEXT);
"""


@contextmanager
def writer(root: Path):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / "writer.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Incomplete("writer_busy") from None
        path = root / "catalogue.sqlite3"
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        db = sqlite3.connect(path, timeout=1.0)
        db.row_factory = sqlite3.Row
        try:
            db.executescript(SCHEMA)
            yield db
        finally:
            db.close()


def _pack(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _record(db, day, now, page, issue):
    with db:
        db.execute("INSERT INTO incidents VALUES(?,?,?,?)", (day, now, page, issue))
        db.execute("DELETE FROM incidents WHERE rowid <= (SELECT MAX(rowid)-1000 FROM incidents)")


def _read(db, read, day, page, expected, now, retries):
    for attempt in range(retries + 1):
        try:
            return decode_page(read(day, page), day, page, expected)
        except Incomplete as exc:
            if attempt == retries or str(exc) in {"rate_limited", "time_budget", "total_changed"}:
                raise
            _record(db, day.isoformat(), now(), page, str(exc))


def _begin(db, key, total, head, now, full_interval):
    old = db.execute("SELECT * FROM days WHERE day=?", (key,)).fetchone()
    same = old and old["expected"] == total and old["head"] == head
    if old and old["expected"] is not None and old["expected"] != total:
        _record(db, key, now, 1, "total_changed")
    if same and old["status"] == "complete" and 0 <= now - old["verified"] < full_interval:
        with db:
            db.execute("UPDATE days SET checked=? WHERE day=?", (now, key))
        return False
    with db:
        if not same:
            db.execute("DELETE FROM pages WHERE day=?", (key,))
        db.execute("""INSERT INTO days(day,expected,checked,head,status) VALUES(?,?,?,?,'pending')
                      ON CONFLICT(day) DO UPDATE SET expected=excluded.expected,checked=excluded.checked,
                      head=excluded.head,status='pending',error=NULL,failed_page=NULL""", (key, total, now, head))
        db.execute("INSERT OR IGNORE INTO pages VALUES(?,1,?,?)", (key, now, head))
    return True


def _cache(db, key, page, items, seen, now):
    ids = {row["id"] for row in items}
    if seen.intersection(ids):
        raise Incomplete("duplicate_page")
    with db:
        db.execute("INSERT OR REPLACE INTO pages VALUES(?,?,?,?)", (key, page, now, _pack(items)))
    seen.update(ids)


def _saved(db, key):
    rows = db.execute("SELECT page,body,fetched FROM pages WHERE day=? ORDER BY page", (key,))
    return {r[0]: (json.loads(r[1]), r[2]) for r in rows}


def _version(db, key, item, fetched):
    body, uid = _pack(item), item["id"]
    # A moved filing might still be in the last verified set of a different
    # date. Keep both date reports honest until that date is reconciled.
    if db.execute("SELECT 1 FROM current_items WHERE uid=? AND day<>?", (uid, key)).fetchone():
        raise Incomplete("id_day_conflict")
    prev = db.execute("SELECT revision,body FROM versions WHERE uid=? ORDER BY revision DESC LIMIT 1",
                      (uid,)).fetchone()
    if prev and prev[1] == body:
        return prev[0], False
    revision = prev[0] + 1 if prev else 1
    db.execute("INSERT INTO versions VALUES(?,?,?,?,?)", (uid, revision, key, fetched, body))
    return revision, True


def _evidence(db, key, items, lookup, now):
    try:
        return lookup(items)
    except (sqlite3.Error, OSError):
        _record(db, key, now, None, "evidence_unavailable")
        return None


def _decide(db, key, items, known):
    rows = (route(item, known) for item in items)
    db.executemany("UPDATE current_items SET decision=?,matched=?,bundle=? WHERE day=? AND uid=?",
                   ((r["disposition"], r["matched"], r["group"], key, r["id"]) for r in rows))


def _publish(db, key, lookup, now):
    pages = _saved(db, key)
    items = [item for rows, _ in pages.values() for item in rows]
    expected = db.execute("SELECT expected FROM days WHERE day=?", (key,)).fetchone()[0]
    if len(items) != expected or len({row["id"] for row in items}) != expected:
        raise Incomplete("invalid_set")
    known = _evidence(db, key, items, lookup, now)
    added = revised = 0
    with db:
        db.execute("DELETE FROM current_items WHERE day=?", (key,))
        for rows, fetched in pages.values():
            for item in rows:
                revision, changed = _version(db, key, item, fetched)
                added += int(changed and revision == 1)
                revised += int(changed and revision > 1)
                db.execute("INSERT OR REPLACE INTO current_items VALUES(?,?,?,'unknown','','')",
                           (item["id"], key, revision))
        _decide(db, key, items, known)
        db.execute("UPDATE days SET status='complete',checked=?,verified=?,error=NULL,failed_page=NULL WHERE day=?",
                   (now, now, key))
        db.execute("DELETE FROM pages WHERE day=?", (key,))
    return added, revised


def entries(db, day):
    query = """SELECT v.body,v.revision,v.observed,f.observed,c.decision,c.matched,c.bundle
               FROM current_items c JOIN versions v ON v.uid=c.uid AND v.revision=c.revision
               JOIN versions f ON f.uid=c.uid AND f.revision=1
               WHERE c.day=? ORDER BY c.bundle,c.uid"""
    for row in db.execute(query, (day.isoformat(),)):
        data = route(json.loads(row[0]), None)
        yield dict(data, revision=row[1], observed_at=row[2], first_seen_at=row[3],
                   disposition=row[4], matched=row[5], group=row[6])


def _refresh_evidence(db, day, lookup, now):
    key = day.isoformat()
    items = list(entries(db, day))
    known = _evidence(db, key, items, lookup, now)
    with db:
        _decide(db, key, items, known)


def _failed(db, key, page, issue, now):
    _record(db, key, now, page, issue)
    with db:
        if issue in {"total_changed", "head_changed", "invalid_set", "duplicate_page", "id_day_conflict"}:
            db.execute("DELETE FROM pages WHERE day=?", (key,))
        db.execute("""INSERT INTO days(day,status,error,failed_page,checked) VALUES(?,'partial',?,?,?)
                      ON CONFLICT(day) DO UPDATE SET status='partial',error=excluded.error,
                      failed_page=excluded.failed_page,checked=excluded.checked""", (key, issue, page, now))


def summary(db, day, added=0, revised=0):
    key = day.isoformat()
    state = dict(db.execute("SELECT day,expected,status,checked,verified,error,failed_page FROM days WHERE day=?",
                            (key,)).fetchone())
    counts = db.execute("""SELECT decision,COUNT(*),COUNT(DISTINCT bundle),SUM(matched<>'')
                           FROM current_items WHERE day=? GROUP BY decision""", (key,)).fetchall()
    saved = {r[0] for r in db.execute("SELECT page FROM pages WHERE day=?", (key,))}
    pages = set(range(1, page_count(state["expected"] or 0) + 1))
    return dict(state, added=added, revised=revised, stored=sum(r[1] for r in counts),
                dispositions={r[0]: r[1] for r in counts}, matched=sum(r[3] for r in counts),
                review_groups=sum(r[2] for r in counts if r[0] == "review"),
                missing_pages=sorted(pages - saved) if state["status"] == "partial" else [])


def reconcile(db, day, read, lookup, *, retries=1, full_interval=0, clock=time.time):
    """Recheck the head before resuming and before publishing a multi-page day."""
    def now():
        return int(clock())

    key, page = day.isoformat(), 1
    added = revised = 0
    try:
        total, first = _read(db, read, day, page, None, now, retries)
        if not _begin(db, key, total, _pack(first), now(), full_interval):
            _refresh_evidence(db, day, lookup, now())
            return summary(db, day)
        saved = _saved(db, key)
        seen = {row["id"] for rows, _ in saved.values() for row in rows}
        failed = []
        for page in range(2, page_count(total) + 1):
            if page in saved:
                continue
            try:
                _, rows = _read(db, read, day, page, total, now, retries)
                _cache(db, key, page, rows, seen, now())
            except Incomplete as exc:
                # A broken page should not cause successful neighbours to be
                # downloaded again. A changing generation or outage stops us.
                if str(exc) not in {"missing_page", "short_page", "duplicate_id", "invalid_json"}:
                    raise
                failed.append((page, exc))
                if len(failed) == 2:
                    break
        if failed:
            for other, error in failed[1:]:
                _record(db, key, now(), other, str(error))
            page, error = failed[0]
            raise error
        if page_count(total) > 1:
            page = 1
            _, last = _read(db, read, day, page, total, now, retries)
            if first != last:
                raise Incomplete("head_changed")
        added, revised = _publish(db, key, lookup, now())
    except Incomplete as exc:
        _failed(db, key, page, str(exc), now())
    return summary(db, day, added, revised)
