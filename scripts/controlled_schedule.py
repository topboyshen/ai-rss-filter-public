"""One durable, fail-closed scheduler per reviewed deployment.

The host adapter uses a separate scheduling lock and verifies the live release,
watchdog, admission lease and disabled legacy triggers. Its probe returns the
reviewed binding digest. No scheduler call can install a unit or resume a sender.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import http.client
from pathlib import Path
import subprocess
import time

from services import admission_fence as gate

# File names and arguments are fixed. The operator supplies only timing and
# the exact release identities. In particular, no legacy health shell is run.
WORKER_JOBS = {
    "enrichment": ("scripts/run_event_enrichment.py", ("--days", "7", "--limit", "5000", "--max-pairs", "10000")),
    "maintenance": ("scripts/run_db_maintenance.py", ("--db", "/app/data/cache.db")),
    "market": ("workers/market_close_collector.py", ()),
    "repair": ("scripts/repair_market_close.py", ("--scope", "same-day")),
    "history": ("scripts/repair_market_close.py", ("--scope", "history")),
}
MONITORS = {"health", "ops"}
JOBS = MONITORS | {"refresh"} | WORKER_JOBS.keys()


def _minute():
    return int(time.time()) // 60


class Schedule:
    """An interrupted dispatch blocks every task until independently reconciled."""

    def __init__(self, root, binding, probe, due, execute):
        self.root = Path(root)
        gate._require(self.root.resolve() == self.root and gate.HEX64.fullmatch(binding),
                      "canonical schedule path and reviewed binding required")
        self.binding, self.probe, self.due, self.execute = binding, probe, due, execute
        self.record = self.root / "state.json"
        self.lock = self.root / "dispatch.lock"

    def _lock_identity(self):
        info = self.lock.lstat()
        return [info.st_dev, info.st_ino]

    def provision(self):
        """Only for an unused, deployment-specific path. Never recreate lost state."""
        gate._directory(self.root.parent)
        self.root.mkdir(mode=0o700)
        gate._sync_directory(self.root.parent)
        self.lock.touch(mode=0o600, exist_ok=False)
        gate._confirm_file(self.lock)
        gate._write(self.record, {
            "binding": self.binding, "lock": self._lock_identity(),
            "clock": {"boot_id": gate._boot_identity(), "wall": time.time(), "elapsed": gate._elapsed()},
            "enabled": False, "first": _minute() + 1, "last": {}, "pending": None,
        })

    def _check(self, state):
        gate._directory(self.root)
        gate._require(self.root.resolve() == self.root
                      and not gate._present(self.record.with_suffix(".json.pending"))
                      and self._lock_identity() == state["lock"]
                      and gate._encoded(gate._read(self.record)) == gate._encoded(state), "schedule changed or write uncertain")
        clock = gate._opening_clock(state["clock"])
        age = time.time() - clock["wall"]
        gate._require(age >= 0 and abs(age - (gate._elapsed() - clock["elapsed"])) <= 5,
                      "scheduler clock changed")

    @contextmanager
    def _locked(self):
        gate._directory(self.root)
        with gate._locked(self.lock, True, 10):
            state = gate._read(self.record)
            self._check(state)
            gate._require(set(state) == {"binding", "lock", "clock", "enabled", "first", "last", "pending"}
                          and state["binding"] == self.binding and type(state["enabled"]) is bool
                          and type(state["first"]) is int and state["first"] > 0
                          and type(state["last"]) is dict and state["last"].keys() <= JOBS
                          and all(type(n) is int and 0 < n <= _minute() for n in state["last"].values())
                          and state["pending"] is None, "wrong schedule or unresolved dispatch")
            yield state

    def _verify(self, state):
        gate._require(self.probe() == self.binding, "live deployment differs")
        self._check(state)

    def set_enabled(self, enabled):
        """Resume from the next full minute. Preserve all slot high-water marks."""
        with self._locked() as state:
            gate._require(type(enabled) is bool and state["enabled"] != enabled,
                          "unexpected scheduler transition")
            if enabled:
                self._verify(state)
            gate._write(self.record, dict(state, enabled=enabled, first=_minute() + 1))

    def dispatch(self, name):
        gate._require(name in JOBS, "unknown scheduled task")
        minute = _minute()
        with self._locked() as state:
            if not state["enabled"] or minute < state["first"]:
                return "paused"
            if minute <= state["last"].get(name, 0):
                return "duplicate"
            try:
                self._verify(state)
                gate._require(_minute() == minute and self.due(name, minute) is True,
                              "late or unexpected trigger")
            except BaseException:
                self._check(state)
                gate._write(self.record, dict(state, enabled=False))
                raise
            intent = {"name": name, "minute": minute, "binding": self.binding}
            running = dict(state, pending=intent)
            gate._write(self.record, running)
            self._verify(running)
            gate._require(_minute() == minute, "dispatch crossed its minute")
            deferred = False
            if name not in MONITORS:
                result = self.execute(name, gate._hash(intent))
                deferred = name == "enrichment" and result == "deferred"
                gate._require(result is True or deferred, "task completion unknown")
            self._verify(running)
            gate._write(self.record, dict(state, last={**state["last"], name: minute}))
            if deferred:
                return "deferred"
            if name in MONITORS:
                return "observed"
            return "acknowledged" if name == "refresh" else "completed"


def worker_payload(name, revision, operation, source_sha256, intent):
    """Return reviewed Python stdin for the exact controlled worker container."""
    gate._require(name in WORKER_JOBS and gate.HEX64.fullmatch(operation) and gate.HEX64.fullmatch(intent)
                  and len(revision) == 40 and all(c in "0123456789abcdef" for c in revision),
                  "invalid scheduled worker target")
    file, args = WORKER_JOBS[name]
    source = (Path(__file__).resolve().parents[1] / file).read_bytes()
    gate._require(hashlib.sha256(source).hexdigest() == source_sha256, "task source changed")
    # repair_market_close.main(None) deliberately ignores sys.argv. Pass the
    # reviewed scope explicitly so the history job cannot run same-day repair.
    call = 'main(sys.argv[1:])' if name in {"repair", "history"} else 'main()'
    return f"""import contextlib, hashlib, os, sys
sys.path.insert(0, '/app')
from services import admission_fence as gate
expected = {{'AI_FILTER_ROLE': 'worker', 'AI_FILTER_EVENT_WORKBENCH': 'off',
            'AI_FILTER_ADMISSION_MODE': 'enforced', 'AI_FILTER_REVISION': {revision!r},
            'AI_FILTER_PRODUCTION_STARTUP_OPERATION': {operation!r},
            'AI_FILTER_PRODUCTION_STARTUP_ROOT': '/app/data/startup_contract',
            'AI_FILTER_ADMISSION_ROOT': '/app/data/admission_fence', 'AI_FILTER_DB_PATH': '/app/data/cache.db'}}
gate._require(all(os.environ.get(k) == v for k,v in expected.items()), 'wrong controlled worker')
source = {source!r}
gate._require(hashlib.sha256(source).hexdigest() == {source_sha256!r}, 'wrong task source')
__file__ = {'/app/' + file!r}
__name__ = '__scheduled__'
sys.argv = [__file__, *{args!r}]
with contextlib.redirect_stdout(sys.stderr), gate.admission({'scheduled_' + name!r}, kind='intake'):
    lane = contextlib.nullcontext(True)
    if {name!r} == 'enrichment':
        from services.refresh import refresh_execution_lock
        lane = refresh_execution_lock()
    with lane as acquired:
        if acquired:
            exec(compile(source, __file__, 'exec'))
            status = {call}
            if status is not None and (type(status) is not int or status != 0):
                raise RuntimeError('task did not confirm success')
print(('' if acquired else 'deferred:') + {intent!r})
""".encode()


def _refresh(key):
    gate._require(isinstance(key, str) and key and key.isascii() and key.isprintable()
                  and key == key.strip(), "invalid refresh credential")
    conn = http.client.HTTPConnection("127.0.0.1", 5000, timeout=30)
    try:
        conn.request("POST", "/refresh", headers={"X-API-Key": key, "Connection": "close"})
        response = conn.getresponse()
        body = response.read(4097)
        gate._require(response.status == 200 and len(body) <= 4096, "refresh rejected")
        result = gate._parsed(body)
        return (result["status"] in {"queued", "duplicate"}
                and type(result.get("feeds_count")) is int and result["feeds_count"] > 0)
    finally:
        conn.close()


def execute_job(name, intent, *, worker_id, operation, revision, hashes, refresh_key):
    """Use only with a verified live deployment under the scheduling lock."""
    gate._require(gate.HEX64.fullmatch(intent), "missing dispatch intent")
    if name == "refresh":
        return _refresh(refresh_key())
    gate._require(name in WORKER_JOBS and gate.HEX64.fullmatch(worker_id), "invalid worker target")
    source = worker_payload(name, revision, operation, hashes[name], intent)
    result = subprocess.run(
        ["/usr/bin/docker", "--host=unix:///var/run/docker.sock", "exec", "-i", worker_id,
         "python", "-I", "-B", "-"],
        input=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=900,
        env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "DOCKER_CONFIG": "/nonexistent"},
        check=False,
    )
    if name == "enrichment" and result.returncode == 0 and result.stdout == f"deferred:{intent}\n".encode():
        return "deferred"
    return result.returncode == 0 and result.stdout == (intent + "\n").encode()
