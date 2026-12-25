"""Exercise the worker path in a fresh interpreter, before Flask can register routes."""

import os
from pathlib import Path
import subprocess
import sys


def test_worker_builds_all_cards_without_web_application(tmp_path):
    program = """
import sys
from pathlib import Path
from threading import current_thread

sys.path.insert(0, str(Path.cwd()))
for name in ("app", "routes.dashboard_routes", "routes.webhook_routes"):
    sys.modules[name] = None
network = []

def offline(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
        network.append(event)
        raise AssertionError(event)

sys.addaudithook(offline)
import worker_main
from db import database
from services import dashboard_snapshots as snapshots, webhook_queue

database.init_db()
live = current_thread()
threads = {"quotes": live, "dispatcher": live, "quant_context": None}
assert worker_main._worker_subsystems(threads, None) == {"quotes": True, "dispatcher": True}
# Old queued commands still resolve the briefing handler and exit before model I/O.
assert webhook_queue._execute_spooled_task({"task_type": "briefing_refresh", "cache_version": 0}) is True
result = snapshots.build_all_dashboard_snapshots()
cards = ["briefing", "realtime", "event_radar", "model_quality"]
assert result["ok"] == cards, result
from services.home_snapshots import read_home_module_snapshot
assert read_home_module_snapshot("news")["module_payload"]["data"]["items"] == []
for card in snapshots.CARD_PATHS:
    envelope = snapshots.read_dashboard_snapshot(card)
    assert envelope and envelope["card"] == card and envelope["html"], card
assert not network, network
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", program],
        cwd=Path(__file__).resolve().parents[1],
        env={
            "PATH": os.defpath,
            "HOME": str(tmp_path),
            "AI_FILTER_ROLE": "worker",
            "AI_FILTER_HOME_PROJECTION": "1",
            "AI_FILTER_VERSION": "worker-test",
            "AI_FILTER_DB_PATH": str(tmp_path / "empty.db"),
            "AI_FILTER_DASHBOARD_SNAPSHOTS": "1",
            "AI_FILTER_DASHBOARD_SNAPSHOT_DIR": str(tmp_path / "snapshots"),
            "WEBHOOK_SPOOL_DIR": str(tmp_path / "spool"),
        },
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
