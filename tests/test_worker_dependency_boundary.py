"""Worker startup paths must not pull in routes.shared or Flask."""
import ast
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from core import config as config_module
from routes import shared
from services import refresh, refresh_state

ROOT = Path(__file__).resolve().parents[1]


def _imported_modules(relative):
    tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


@pytest.mark.parametrize("relative", [
    "worker_main.py",
    "services/refresh.py",
    "services/score_continuation_worker.py",
])
def test_worker_modules_have_no_direct_route_or_flask_imports(relative):
    modules = _imported_modules(relative)
    forbidden = sorted(
        name for name in modules
        if name in {"routes", "flask"}
        or name.startswith(("routes.", "flask."))
    )
    assert forbidden == []


def test_isolated_worker_imports_do_not_load_routes_or_flask(tmp_path):
    program = """
import sys
sys.path.insert(0, sys.argv[1])
for name in ("services.refresh", "services.score_continuation_worker", "worker_main"):
    __import__(name)
loaded = sorted(m for m in sys.modules if m.startswith("routes") or m == "flask")
assert not loaded, loaded
print("OK")
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", program, str(ROOT)],
        cwd=ROOT,
        env={**os.environ, "AI_FILTER_DB_PATH": str(tmp_path / "import-probe.db")},
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK" in result.stdout


def test_routes_shared_reexports_config_and_refresh_helpers():
    assert shared._cfg is config_module.cfg
    assert shared._security_cfg is config_module.security_cfg
    assert shared.is_refresh_job_running is refresh_state.is_refresh_job_running
    assert shared.set_refresh_running is refresh_state.set_refresh_running
    assert shared.try_acquire_refresh_lock is refresh_state.try_acquire_refresh_lock
    assert refresh._cfg is config_module.cfg


def test_core_config_helpers_read_current_holder(monkeypatch):
    holder = config_module.config
    value = {"security": {"api_key": "synthetic"}}
    monkeypatch.setattr(holder, "_cfg", value)
    assert config_module.cfg() is value
    assert config_module.security_cfg() == {"api_key": "synthetic"}
    monkeypatch.setattr(holder, "_cfg", {})
    assert config_module.security_cfg() == {}


def test_refresh_state_local_mutex_and_shared_ttl(monkeypatch):
    import services.shared_cache as shared_cache

    written = []
    monkeypatch.setattr(refresh_state, "_refresh_running", False)
    monkeypatch.setattr(
        shared_cache,
        "set_shared_json",
        lambda name, value, ttl: written.append((name, value, ttl)),
    )
    assert refresh_state.try_acquire_refresh_lock() is True
    assert refresh_state._refresh_running is True
    assert written[-1][0] == "refresh-status"
    assert written[-1][1]["running"] is True
    assert written[-1][2] == 3600
    assert refresh_state.try_acquire_refresh_lock() is False
    assert len(written) == 1
    refresh_state.set_refresh_running(False)
    assert refresh_state._refresh_running is False
    assert written[-1][0] == "refresh-status"
    assert written[-1][1]["running"] is False
    assert written[-1][2] == 3600


def test_try_acquire_refresh_lock_is_atomic_across_threads(monkeypatch):
    import services.shared_cache as shared_cache

    monkeypatch.setattr(refresh_state, "_refresh_running", False)
    writes = []
    monkeypatch.setattr(
        shared_cache, "set_shared_json", lambda *args: writes.append(args),
    )
    barrier = threading.Barrier(8)
    results = []
    results_lock = threading.Lock()

    def contender():
        barrier.wait()
        acquired = refresh_state.try_acquire_refresh_lock()
        with results_lock:
            results.append(acquired)

    threads = [threading.Thread(target=contender) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(True) == 1
    assert results.count(False) == 7
    assert len(writes) == 1


def test_refresh_state_cache_failures_keep_local_semantics(monkeypatch, caplog):
    import services.shared_cache as shared_cache

    monkeypatch.setattr(refresh_state, "_refresh_running", False)
    monkeypatch.setattr(
        shared_cache,
        "set_shared_json",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("redis down")),
    )
    assert refresh_state.try_acquire_refresh_lock() is True
    assert refresh_state._refresh_running is True
    refresh_state.set_refresh_running(False)
    assert refresh_state._refresh_running is False

    monkeypatch.setattr(refresh_state, "_refresh_running", True)
    monkeypatch.setattr(
        shared_cache,
        "get_shared_json",
        lambda _name: pytest.fail("local ownership must avoid shared reads"),
    )
    assert refresh_state.is_refresh_job_running() is True

    monkeypatch.setattr(refresh_state, "_refresh_running", False)
    monkeypatch.setattr(
        shared_cache,
        "get_shared_json",
        lambda _name: (_ for _ in ()).throw(RuntimeError("redis down")),
    )
    with caplog.at_level("WARNING", logger="services.refresh_state"):
        assert refresh_state.is_refresh_job_running() is False
    assert "redis down" in caplog.text


def test_is_refresh_job_running_reads_cross_process_status(monkeypatch):
    import services.shared_cache as shared_cache

    monkeypatch.setattr(refresh_state, "_refresh_running", False)
    monkeypatch.setattr(
        shared_cache, "get_shared_json",
        lambda name: {"running": True} if name == "refresh-status" else None,
    )
    assert refresh_state.is_refresh_job_running() is True
    monkeypatch.setattr(shared_cache, "get_shared_json", lambda _name: {"running": False})
    assert refresh_state.is_refresh_job_running() is False
    monkeypatch.setattr(shared_cache, "get_shared_json", lambda _name: None)
    assert refresh_state.is_refresh_job_running() is False


def test_refresh_command_releases_local_lock_when_execution_raises(monkeypatch, tmp_path):
    released = []
    monkeypatch.setattr(refresh, "try_acquire_refresh_lock", lambda: True)
    monkeypatch.setattr(refresh, "set_refresh_running", lambda value: released.append(value))
    monkeypatch.setenv("AI_FILTER_REFRESH_LOCK", str(tmp_path / "refresh.lock"))
    monkeypatch.setattr(
        refresh, "_execute_feed_refresh",
        lambda: (_ for _ in ()).throw(RuntimeError("refresh failed")),
    )
    with pytest.raises(RuntimeError, match="refresh failed"):
        refresh.run_refresh_command()
    assert released == [False]


def test_score_worker_helpers_read_core_config_and_refresh_state(monkeypatch):
    from core import user_feedback
    from services import score_continuation_worker as worker

    sentinel = {"telegram": {"enabled": True}}
    monkeypatch.setattr(config_module, "cfg", lambda: sentinel)
    monkeypatch.setattr(refresh_state, "is_refresh_job_running", lambda: True)
    assert worker._refresh_running() is True
    seen = []
    monkeypatch.setattr(
        user_feedback, "resolve_scoring_contract",
        lambda value, register_snapshot=False: seen.append((value, register_snapshot)) or {"resolved": True},
    )
    assert worker._resolve_cfg() == {"resolved": True}
    assert seen == [(sentinel, False)]
    drained = []
    monkeypatch.setattr(worker, "_drain_article_notifications", lambda value: drained.append(value))
    worker._retry_article_notifications()
    assert drained == [sentinel]
