import gc
import os
import shutil
import tempfile
from pathlib import Path

import pytest

# pytest imports conftest before collecting test modules. Force a unique,
# process-local database path here so even module-level ``import app`` calls
# cannot bind to a developer or production database. Each xdist worker gets a
# distinct directory because it imports this module in its own process.
_TEST_SESSION_DB_DIR = Path(tempfile.mkdtemp(prefix="ai-filter-pytest-"))
_TEST_SESSION_DB_PATH = _TEST_SESSION_DB_DIR / "collection-cache.db"
os.environ["AI_FILTER_DB_PATH"] = str(_TEST_SESSION_DB_PATH)


@pytest.fixture(scope="module")
def collect_before_release_locks():
    """Reclaim unreachable resources from previous modules in this xdist worker.

    The shell only accepts a release FD in 10..199. A transaction context
    manager alone leaves SQLite connections open until cyclic GC runs.
    Do not close live descriptors or change the production range.
    """
    gc.collect()


@pytest.fixture(autouse=True)
def isolate_ai_filter_db(tmp_path, monkeypatch):
    """Keep tests from writing to the production cache database."""
    db_path = tmp_path / "cache.db"
    monkeypatch.setenv("AI_FILTER_DB_PATH", str(db_path))

    import db.database as database

    monkeypatch.setattr(database, "DB_PATH", str(db_path))

    production_db = Path(__file__).resolve().parents[1] / "data" / "cache.db"
    assert Path(database.DB_PATH).resolve() != production_db.resolve()
    yield db_path


@pytest.fixture
def database(isolate_ai_filter_db):
    """Initialize the schema only for tests that request it, in their own SQLite file."""
    import db.database as database_module

    database_module.init_db()
    return database_module


@pytest.fixture(autouse=True)
def isolate_score_evidence_output(tmp_path, monkeypatch):
    """Exercise enabled capture, but redirect production-configured output to the test sandbox."""
    import services.score_evidence_capture as capture
    from utils.score_artifacts import private_directory

    production = Path("/app/data/score_evidence")

    def private_test_directory(path):
        if path.is_relative_to(production):
            path = tmp_path / "score_evidence" / path.relative_to(production)
        return private_directory(path)

    monkeypatch.setattr(capture, "private_directory", private_test_directory)


@pytest.fixture
def isolated_spool(monkeypatch, tmp_path):
    """Give each delivery test a fresh directory and no in-memory claims."""
    from services import webhook_queue
    from webhook_spool_support import _clear_owner_memory

    webhook_queue.stop_webhook_dispatcher(timeout=2.0)
    monkeypatch.setattr(webhook_queue, "_webhook_spool_dir", tmp_path / "webhook-spool")
    monkeypatch.setattr(webhook_queue, "_webhook_spool_max_tasks", 128)
    _clear_owner_memory(webhook_queue)
    yield webhook_queue
    webhook_queue.stop_webhook_dispatcher(timeout=2.0)
    _clear_owner_memory(webhook_queue)


@pytest.hookimpl(tryfirst=True)
def pytest_report_teststatus(report, config):
    """Record the first useful location even if the gate is later interrupted."""
    if not report.failed or os.environ.get("AI_FILTER_RELEASE_GATE_ACTIVE") != "1":
        return
    terminal = config.pluginmanager.get_plugin("terminalreporter")
    if terminal is not None:
        # Parameters may include fixture data. Leave the normal pytest outcome
        # and final traceback untouched and print only the test and phase here.
        node = report.nodeid.partition("[")[0]
        phase = getattr(report, "when", "collect")
        terminal.write_line(f"Release gate failure ({phase}) {node}")
        terminal.flush()


def pytest_unconfigure(config):
    """Remove the collection-safe database only after all fixture teardown."""
    shutil.rmtree(_TEST_SESSION_DB_DIR, ignore_errors=True)


@pytest.fixture(scope="module")
def controller_sandboxes():
    # Some tests replace os.scandir. Clean up after function-scoped patches
    # have been undone, without retaining an entire session's directories.
    with tempfile.TemporaryDirectory(prefix="ai-filter-isolated-paths-") as parent:
        yield parent


@pytest.fixture(autouse=True)
def isolate_restore_and_capacity_paths(monkeypatch, controller_sandboxes):
    """Never let controller or capacity unit tests use host production paths or Docker."""
    try:
        from ops import staged_restore as restore
    except Exception:
        restore = None
    try:
        from ops import handoff_capacity as capacity
    except Exception:
        capacity = None
    root = Path(tempfile.mkdtemp(dir=controller_sandboxes))
    undeclared_host_calls = []
    if restore is not None and hasattr(restore, "run_system"):
        real_subprocess_run = restore.subprocess.run
        real_urlopen = restore.urllib.request.urlopen
        real_run_system = restore.run_system
        real_healthcheck = restore.healthcheck_status
        def guarded_run_system(args, **kwargs):
            current = restore.subprocess.run
            if current is not real_subprocess_run:
                return real_run_system(args, **kwargs)
            undeclared_host_calls.append(("docker", tuple(args), sorted(kwargs)))
            raise AssertionError("undeclared host Docker command in controller unit test")
        def guarded_healthcheck(url, timeout=3):
            current = restore.urllib.request.urlopen
            if current is not real_urlopen:
                return real_healthcheck(url, timeout=timeout)
            undeclared_host_calls.append(("healthcheck", str(url)))
            raise AssertionError("undeclared host healthcheck in controller unit test")
        monkeypatch.setattr(restore, "run_system", guarded_run_system)
        monkeypatch.setattr(restore, "healthcheck_status", guarded_healthcheck)
    if restore is not None:
        state_dir = root / "restore-state"
        state_dir.mkdir(mode=0o700)
        for name, value in {
            "STATE_DIR": state_dir,
            "STATE_PATH": state_dir / "state.json",
            "ALERT_PATH": state_dir / "stopped.json",
            "PLAN_PATH": root / "restore-plan.json",
            "CAP_CONFIG": root / "handoff-capacity-config.json",
            "CAP_STATUS": root / "handoff-capacity-status.json",
            "CAP_LATCH": root / "STOP",
            "CAP_GATE": root / "capacity-gate",
            "MINIFLUX_COMPOSE": root / "miniflux-compose.yml",
            "CACHE_DB": root / "cache.db",
        }.items():
            if hasattr(restore, name):
                monkeypatch.setattr(restore, name, value)
    if capacity is not None:
        capacity_dir = root / "capacity-state"
        capacity_dir.mkdir(mode=0o700)
        capacity_private = capacity_dir / "private"
        capacity_private.mkdir(mode=0o700)
        monkeypatch.setattr(capacity, "STATE", capacity_dir)
        monkeypatch.setattr(capacity, "PRIVATE", capacity_private)
        monkeypatch.setattr(capacity, "CONFIG", root / "handoff-capacity-config.json")
        if hasattr(capacity, "SPOOL"):
            spool = root / "capacity-spool"
            spool.mkdir(mode=0o700)
            monkeypatch.setattr(capacity, "SPOOL", spool)
    yield
    assert undeclared_host_calls == [], (
        "undeclared host calls reached during unit test: " + repr(undeclared_host_calls[:8]))
