"""Keep the public-only Flask module and its rendering hooks out of the main app."""
import subprocess
import sys
from pathlib import Path


def test_cold_week_does_not_block_short_queries_and_duplicate_builds_are_coalesced():
    root = Path(__file__).resolve().parents[1]
    # This module installs render-time hooks, so load it in a fresh process.
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", """
import sys
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Event
sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "ops/public_events")]
import public_events as reader

for template in reader.overrides.values():
    assert 'href="/dashboard"' not in template and 'href="/dashboard/events/today"' not in template
assert 'href="/dashboard/events/daily">今日' in reader.overrides["event_radar_daily.html"]

started, release = Event(), Event()
calls = []
def build(path, args, now):
    calls.append(path)
    if path == reader.WEEK:
        started.set()
        if not release.wait(6):
            raise AssertionError("weekly release timed out")
    reader.local.checked = True
    return "ready"

reader.page_for = build
reader.app.testing = True
def get(path):
    with reader.app.test_client() as client:
        return client.get(path).status_code

with ThreadPoolExecutor(max_workers=4) as pool:
    first = pool.submit(get, reader.WEEK)
    assert started.wait(4)
    second = pool.submit(get, reader.WEEK)
    try:
        assert pool.submit(get, reader.ROOT).result(timeout=3) == 200
        assert pool.submit(get, reader.DAY).result(timeout=3) == 200
        assert not first.done()
    finally:
        release.set()
    assert first.result() == second.result() == 200
    assert calls.count(reader.WEEK) == 1
    assert get(reader.ROOT) == 200 and calls.count(reader.ROOT) == 1
    assert get(reader.WEEK + "?invalid=1") == 400
    reader.page_for = lambda *args: "unexpected"
    assert get(reader.WEEK + "?week=2026-01-05") == 503
    weekly = reader.path_slots[reader.WEEK]
    assert weekly.acquire(False) and weekly.acquire(False)
    assert get(reader.WEEK + "?week=2026-01-12") == 503
    assert get(reader.DAY + "?date=2026-01-11") == 503
    reader.page_for = build
    assert get(reader.DAY + "?date=2026-01-11") == 200
"""],
        cwd=root, check=True, timeout=45,
    )


def test_blocked_daily_and_radar_leave_room_for_readiness_and_warm_pages():
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", """
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from threading import Event, Lock
sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "ops/public_events")]
import public_events as reader

reader.app.testing = True
reader.readonly = nullcontext

def get(path):
    with reader.app.test_client() as client:
        return client.get(path).status_code

class NotifyWaiter:
    def __init__(self):
        self.lock = Lock()
        self.waiting = Event()
        self.release = self.lock.release

    def acquire(self, timeout):
        if self.lock.locked():
            self.waiting.set()
        return self.lock.acquire(timeout=timeout)

for busy, other in [(reader.DAY, reader.ROOT), (reader.ROOT, reader.DAY)]:
    reader.cache.clear()
    gate = reader.gates[busy] = NotifyWaiter()
    started = {busy: Event(), other: Event()}
    release = Event()
    calls = []

    def build(path, args, now):
        calls.append(path)
        if path in started and not args:
            started[path].set()
            assert release.wait(10)
        reader.local.checked = True
        return "ready"

    reader.page_for = build
    warm = busy + ("?limit=10" if busy == reader.ROOT else "?date=2026-01-05")
    assert get(warm) == 200
    with ThreadPoolExecutor(max_workers=4) as pool:
        first = pool.submit(get, busy)
        try:
            assert started[busy].wait(3)
            duplicate = pool.submit(get, busy)
            assert gate.waiting.wait(3)
            assert pool.submit(get, busy).result(timeout=2) == 503
            third = pool.submit(get, other)
            assert started[other].wait(3)
            assert pool.submit(get, reader.WEEK).result(timeout=2) == 503
            assert pool.submit(get, warm).result(timeout=2) == 200
            assert pool.submit(get, "/_ready").result(timeout=2) == 204
        finally:
            release.set()
        assert first.result() == duplicate.result() == third.result() == 200
    assert calls.count(busy) == 2  # warm-up plus one coalesced cold build
    assert get(reader.WEEK) == 200
"""],
        cwd=root, check=True, timeout=45,
    )


def test_real_templates_and_readers_on_isolated_database():
    """Exercise the real report signatures and template navigation together."""
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", """
import os
import sys
import tempfile
from pathlib import Path
sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "ops/public_events")]
with tempfile.TemporaryDirectory() as directory:
    db = Path(directory) / "reader.db"
    os.environ.update(
        AI_FILTER_DB_PATH=str(db),
        AI_FILTER_CONFIG_PATH=str(Path("ops/public_events/empty.yaml").resolve()),
    )
    from db import database
    assert Path(database.DB_PATH).resolve() == db
    database.init_db()
    import public_events as reader
    reader.DB = db
    reader.app.testing = True
    with reader.app.test_client() as client:
        assert client.get("/_ready").status_code == 204
        for path in (reader.ROOT, reader.DAY, reader.WEEK):
            response = client.get(path)
            assert response.status_code == 200, path
            assert response.headers["X-Event-Reader"] == "public-events-v1"
            assert "Set-Cookie" not in response.headers
            assert b'href="/dashboard"' not in response.data
            assert b'href="/dashboard/events/today"' not in response.data
            assert b'href="/dashboard/events/tracking"' not in response.data
            assert b'href="/briefing' not in response.data
        assert client.get(reader.WEEK + "?view=workbench").status_code == 400
    assert not reader.public_link("https://example.com/a?token=placeholder")
    assert reader.public_link("https://example.com/safe") == "https://example.com/safe"
"""],
        cwd=root, check=True, timeout=45,
    )
