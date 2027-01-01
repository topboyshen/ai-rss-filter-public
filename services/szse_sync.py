"""Opt-in sidecar after natural refreshes. No scheduler and no feed or cache writes."""
from __future__ import annotations

import logging
import os
import shutil
import threading
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path

from services.admission_fence import guarded
from services.disclosure_digest import publish
from services.szse_disclosures import BEIJING, Catalogue, Incomplete, client
from services.szse_review import known_links
from services.szse_store import reconcile, writer

logger = logging.getLogger(__name__)
_running = threading.Lock()
MIN_FREE = 2 * 1024 ** 3
MAX_STORE = 512 * 1024 ** 2


def window(db, today):
    # Include early releases filed under tomorrow. Keep checking the latest
    # non-empty days even when the intervening days were holidays.
    dates = [today, today + timedelta(days=1), today - timedelta(days=1)]
    previous = db.execute("""SELECT day FROM days WHERE day<=? AND expected>0 AND verified IS NOT NULL
                              ORDER BY day DESC LIMIT 2""", (today.isoformat(),))
    pending = db.execute("""SELECT day FROM days WHERE day<? AND status!='complete'
                             ORDER BY checked ASC LIMIT 2""", ((today - timedelta(days=1)).isoformat(),))
    return list(dict.fromkeys([*dates, *(date.fromisoformat(r[0]) for r in previous),
                              *(date.fromisoformat(r[0]) for r in pending)]))


def _space(root):
    if shutil.disk_usage(root.parent).free < MIN_FREE:
        raise Incomplete("space_floor")
    path = root / "catalogue.sqlite3"
    if path.exists() and path.stat().st_size >= MAX_STORE:
        raise Incomplete("catalogue_limit")


@guarded("szse_catalogue")
def sync(path):
    root = path.parent / "szse_catalogue"
    _space(root)
    with writer(root) as db, client() as http:
        read = Catalogue(http)
        for day in window(db, datetime.now(BEIJING).date()):
            _space(root)
            note = reconcile(db, day, read, partial(known_links, path), full_interval=3600)
            failed = note["status"] != "complete" or note["dispositions"].get("unknown")
            (logger.warning if failed else logger.info)("[SZSE] %s", note)
            if note["error"] in {"rate_limited", "time_budget", "network", "http_403"}:
                break
        publish(db)


def _run(path):
    try:
        sync(path)
    except Incomplete as exc:
        logger.warning("[SZSE] catalogue paused (%s)", exc)
    except Exception as exc:
        logger.warning("[SZSE] catalogue unavailable (%s)", type(exc).__name__)
    finally:
        _running.release()


def start_if_enabled():
    if os.environ.get("AI_FILTER_SZSE_CATALOGUE") != "1" or os.environ.get("AI_FILTER_ROLE") != "worker":
        return False
    path = os.environ.get("AI_FILTER_DB_PATH")
    if not path or not _running.acquire(blocking=False):
        return False
    try:
        threading.Thread(name="szse-catalogue", target=_run, args=(Path(path),), daemon=True).start()
        return True
    except Exception:
        _running.release()
        logger.warning("[SZSE] could not start catalogue")
        return False
