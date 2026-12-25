"""Synthetic webhook recovery and accounting regressions."""
import json
import sqlite3
import time

import pytest

from db import database
from services import webhook_tasks as tasks
from webhook_spool_support import _finish, _task

URL = "https://example.com/feed"


@pytest.fixture
def setup(isolated_spool, monkeypatch):
    database.init_db()
    q = isolated_spool
    cfg = {"scoring_strategy_version": "probe", "feeds": [{"url": URL, "name": "Example"}]}
    monkeypatch.setattr(tasks, "_cfg", lambda: cfg)
    monkeypatch.setattr(tasks, "resolve_scoring_contract", lambda cfg, **kw: cfg)
    monkeypatch.setattr(tasks, "resolve_prompt", lambda *_: ("default", "prompt"))
    monkeypatch.setattr(tasks, "_find_notify_threshold", lambda *_: 9.0)
    monkeypatch.setattr(tasks, "Scorer", object)
    monkeypatch.setattr(tasks, "_queue_committed_dashboard_inputs", lambda: None)
    calls = []
    monkeypatch.setattr(tasks, "process_entry", lambda item, **kw: (calls.append(item.link), "filtered"))
    return q, calls


def delivery(q, i, pretty=False):
    raw = json.dumps({"feed": {"feed_url": URL}, "entries": _task(i)["entries"]},
                     indent=2 if pretty else None).encode()
    task = tasks.normalize_webhook_delivery(raw)
    status, _ = q._persist_webhook_delivery(task, raw)
    assert status == ("duplicate" if pretty else "stored")
    return raw


def counts():
    with database.get_connection() as conn:
        row = conn.execute(
            "SELECT success,fail,articles_total,articles_passed FROM feed_health WHERE url=?", (URL,)
        ).fetchone()
        return tuple(row) if row else (0,0,0,0)


def run(q, now=None):
    path, envelope = q._claim_next_spooled_task(now=now)
    result = q._execute_claimed_spooled_task(path, envelope)
    _finish(q, path, envelope, result)
    return envelope, result


def test_finish_marker_failure_then_other_batch_then_retry(setup, monkeypatch):
    q, calls = setup
    a = delivery(q, 1)
    b = delivery(q, 2)
    original = q._atomic_write

    def once(directory, path, payload):
        if json.loads(payload).get("finish_recorded") is True:
            raise OSError("synthetic marker write failure after committed counters")
        return original(directory, path, payload)

    with monkeypatch.context() as fault:
        fault.setattr(q, "_atomic_write", once)
        first, ok = run(q)
    assert ok is False and counts() == (1, 0, 1, 0)
    second, ok = run(q)
    assert ok is True and second["digest"] != first["digest"]
    assert counts() == (2, 0, 2, 0)
    retry, ok = run(q, now=time.time()+60)
    assert ok is True and retry["digest"] == first["digest"] and retry["next_entry_index"] == 1
    assert q.lookup_delivery_receipt(a)["state"] == q.lookup_delivery_receipt(b)["state"] == "completed"
    assert len(calls) == 2
    assert counts() == (2, 0, 2, 0)


def test_health_write_failure_is_not_silently_counted_as_done(setup, monkeypatch):
    q, calls = setup
    raw = delivery(q, 1)
    with monkeypatch.context() as fault:
        def busy(**kw):
            raise sqlite3.OperationalError("database is locked")
        fault.setattr(tasks.DB, "update_feed_health", busy)
        first, ok = run(q)
    assert len(calls) == 1 and counts() == (0, 0, 0, 0)
    assert q.lookup_delivery_receipt(raw)["state"] != "completed"
    run(q, now=time.time()+120)
    assert counts() == (1, 0, 1, 0) and len(calls) == 1


def test_same_normalized_task_alias_still_counts_once(setup):
    q, calls = setup
    a = delivery(q, 1)
    b = delivery(q, 1, pretty=True)
    assert a != b
    assert run(q)[1] is True and q._claim_next_spooled_task() is None
    assert q.lookup_delivery_receipt(a)["state"] == q.lookup_delivery_receipt(b)["state"] == "completed"
    assert len(calls) == 1 and counts() == (1, 0, 1, 0)


def test_stalled_worker_replaced_after_b_commits(setup, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    q, calls = setup
    a = delivery(q, 1)
    path, ea = q._claim_next_spooled_task()
    before, release = Event(), Event()

    def hold_first():
        if not before.is_set():
            before.set()
            assert release.wait(15)

    monkeypatch.setattr(tasks, "_queue_committed_dashboard_inputs", hold_first)
    with ThreadPoolExecutor(max_workers=1) as executor:
        suspended = executor.submit(q._execute_claimed_spooled_task, path, ea)
        try:
            assert before.wait(10) and counts() == (1, 0, 1, 0)
            b = delivery(q, 2)
            eb, res = run(q)
            assert eb["digest"] != ea["digest"] and res is True and counts() == (2, 0, 2, 0)
            er, res = run(q, now=ea["lease_until"] + 1)
            assert er["digest"] == ea["digest"] and er["next_entry_index"] == 1 and res is True
        finally:
            release.set()
        assert suspended.result(timeout=10) is False
    assert q.lookup_delivery_receipt(a)["state"] == q.lookup_delivery_receipt(b)["state"] == "completed"
    assert len(calls) == 2
    assert counts() == (2, 0, 2, 0)


def test_sqlite_lock_during_actual_health_write(setup, monkeypatch):
    q, calls = setup
    raw = delivery(q, 1)
    original = tasks.DB.update_feed_health
    with monkeypatch.context() as fault:
        def busy(**kw):
            with sqlite3.connect(database.DB_PATH) as blocker:
                blocker.execute("BEGIN IMMEDIATE")
                return original(**kw)
        fault.setattr(database, "_SQLITE_BUSY_TIMEOUT_PRAGMA", "PRAGMA busy_timeout=1")
        fault.setattr(tasks.DB, "update_feed_health", busy)
        first, ok = run(q)
    assert len(calls) == 1 and counts() == (0, 0, 0, 0)
    assert q.lookup_delivery_receipt(raw)["state"] != "completed"
    run(q, now=time.time()+120)
    assert counts() == (1, 0, 1, 0) and len(calls) == 1


def test_inflight_delivery_accounting_survives_retention_and_other_batch(setup, monkeypatch):
    q, calls = setup
    a = delivery(q, 1)
    b = delivery(q, 2)
    original = q._atomic_write

    def interrupt(directory, path, payload):
        if json.loads(payload).get("finish_recorded") is True:
            raise OSError("synthetic persisted counters, marker interrupted")
        return original(directory, path, payload)

    with monkeypatch.context() as fault:
        fault.setattr(q, "_atomic_write", interrupt)
        first, ok = run(q)
    assert not ok and counts() == (1, 0, 1, 0)
    assert q.lookup_delivery_receipt(a)["state"] == "accepted"
    later = time.time() + 31 * 86400
    monkeypatch.setattr(time, "time", lambda: later)
    second, ok = run(q)
    assert ok is True and second["digest"] != first["digest"]
    assert counts() == (2, 0, 2, 0)
    with database.get_connection() as conn:
        assert conn.execute("SELECT count(*) FROM webhook_delivery_accounting").fetchone()[0] == 2
    retry, ok = run(q)
    assert ok is True and retry["digest"] == first["digest"]
    assert retry["next_entry_index"] == 1
    assert q.lookup_delivery_receipt(a)["state"] == q.lookup_delivery_receipt(b)["state"] == "completed"
    assert len(calls) == 2 and counts() == (2, 0, 2, 0)


def test_terminal_delivery_accounting_expires_only_after_retention(setup, monkeypatch):
    q, calls = setup
    delivery(q, 1)
    assert run(q)[1] is True and counts() == (1, 0, 1, 0)
    later = time.time() + 31 * 86400
    monkeypatch.setattr(time, "time", lambda: later)
    delivery(q, 2)
    assert run(q)[1] is True and counts() == (2, 0, 2, 0)
    with database.get_connection() as conn:
        digests = [row[0] for row in conn.execute("SELECT delivery_digest FROM webhook_delivery_accounting")]
    assert len(digests) == 1
