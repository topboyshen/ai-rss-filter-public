"""Synthetic state and dispatch only. No service manager, daemon or network."""
from contextlib import contextmanager
import hashlib
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

from scripts import controlled_schedule as schedule
from services import admission_fence as gate


BINDING = "b" * 64
OP = "a" * 64
REV = "c" * 40


@pytest.fixture
def lab(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    box = SimpleNamespace(minute=100, calls=[], due=True, binding=BINDING)
    monkeypatch.setattr(schedule, "_minute", lambda: box.minute)

    def execute(name, operation):
        with pytest.raises(gate.AdmissionBusy):
            gate._lock(box.jobs.lock, True, 0)
        box.calls.append((name, operation))
        return True

    box.jobs = schedule.Schedule(tmp_path / "state", BINDING, lambda: box.binding,
                                 lambda task, minute: box.due, execute)
    box.jobs.provision()
    assert box.jobs.dispatch("health") == "paused"
    box.jobs.set_enabled(True)
    assert box.jobs.dispatch("refresh") == "paused"
    box.minute += 1
    return box


def test_pause_resume_and_restart_do_not_replay_or_duplicate(lab):
    jobs = lab.jobs
    assert jobs.dispatch("refresh") == "acknowledged"
    again = schedule.Schedule(jobs.root, BINDING, jobs.probe, jobs.due, jobs.execute)
    assert again.dispatch("refresh") == "duplicate"
    with pytest.raises(FileExistsError):
        again.provision()
    again.set_enabled(False)
    lab.minute += 6
    assert jobs.dispatch("refresh") == "paused"
    jobs.set_enabled(True)
    assert again.dispatch("refresh") == "paused"
    lab.minute += 1
    assert jobs.dispatch("refresh") == "acknowledged"
    assert len(lab.calls) == 2 and len(set(lab.calls)) == 2


def test_health_and_ops_only_check_live_binding(lab):
    for name in schedule.MONITORS:
        assert lab.jobs.dispatch(name) == "observed"
    with pytest.raises(gate.AdmissionError, match="unknown scheduled task"):
        lab.jobs.dispatch("restart")
    assert not lab.calls
    for name in schedule.WORKER_JOBS:
        assert lab.jobs.dispatch(name) == "completed"
    assert len(lab.calls) == 5


@pytest.mark.parametrize("fault", ["expired", "off-calendar", "crossed-minute"])
def test_missed_or_invalid_trigger_disables_dispatch(lab, fault):
    if fault == "expired":
        lab.binding = "a" * 64
    elif fault == "off-calendar":
        lab.due = False
    else:
        def changed():
            lab.minute += 1
            return BINDING
        lab.jobs.probe = changed
    with pytest.raises(gate.AdmissionError):
        lab.jobs.dispatch("refresh")
    assert not gate._read(lab.jobs.record)["enabled"] and not lab.calls
    assert lab.jobs.dispatch("refresh") == "paused"


@pytest.mark.parametrize("fault", ["unknown", "exception", "lease-changed"])
def test_unconfirmed_task_cannot_be_cleared_by_restart_or_resume(lab, fault):
    def execute(name, intent):
        lab.calls.append((name, intent))
        if fault == "exception":
            raise TimeoutError
        if fault == "lease-changed":
            lab.binding = "c" * 64
            return True
        return False

    lab.jobs.execute = execute
    with pytest.raises((gate.AdmissionError, TimeoutError)):
        lab.jobs.dispatch("market")
    record = gate._read(lab.jobs.record)
    assert gate._hash(record["pending"]) == lab.calls[0][1]
    lab.binding = BINDING
    lab.minute += 1
    again = schedule.Schedule(lab.jobs.root, BINDING, lab.jobs.probe, lab.jobs.due, execute)
    with pytest.raises(gate.AdmissionError, match="unresolved"):
        again.dispatch("history")
    with pytest.raises(gate.AdmissionError, match="unresolved"):
        again.set_enabled(False)
    assert len(lab.calls) == 1


@pytest.mark.parametrize("fault", ["replaced-lock", "pending", "clock", "unsafe-permissions", "mismatch"])
def test_state_tampering_or_restart_refused(lab, fault):
    jobs = lab.jobs
    if fault == "replaced-lock":
        jobs.lock.rename(jobs.root / "previous")
        jobs.lock.touch(mode=0o600)
    elif fault == "pending":
        jobs.record.with_suffix(".json.pending").touch()
    elif fault == "clock":
        row = gate._read(jobs.record)
        row["clock"]["wall"] -= 60
        gate._write(jobs.record, row)
    elif fault == "unsafe-permissions":
        jobs.record.chmod(0o644)
    else:
        jobs.binding = "d" * 64
    with pytest.raises(gate.AdmissionError):
        jobs.dispatch("health")
    assert not lab.calls


def options():
    return dict(worker_id="1" * 64, operation=OP, revision=REV, hashes={}, refresh_key=lambda: "lab-key")


@pytest.mark.parametrize("status,body,expected", [
    (200, b'{"status":"queued","feeds_count":2}', True),
    (200, b'{"status":"duplicate","feeds_count":1}', True),
    (200, b'{"status":"ok","results":[]}', False),
    (200, b'{"status":"queued"}', False),
    (200, b'{"status":"duplicate","feeds_count":0}', False),
    (200, b'{"status":"queued","feeds_count":true}', False),
    (200, b'{"status":"unknown","feeds_count":1}', False),
    (302, b'{}', None), (503, b'{}', None), (200, b"x" * 4097, None),
])
def test_refresh_is_one_authenticated_local_post(monkeypatch, status, body, expected):
    seen = []

    class Client:
        def __init__(self, host, port, timeout):
            assert (host, port, timeout) == ("127.0.0.1", 5000, 30)

        def request(self, method, path, headers):
            assert headers == {"X-API-Key": "lab-key", "Connection": "close"}
            seen.append((method, path))

        def getresponse(self):
            return SimpleNamespace(status=status, read=lambda n: body[:n])

        def close(self):
            seen.append("closed")

    monkeypatch.setattr(schedule.http.client, "HTTPConnection", Client)
    if expected is None:
        with pytest.raises(gate.AdmissionError, match="refresh rejected"):
            schedule.execute_job("refresh", OP, **options())
    else:
        assert schedule.execute_job("refresh", OP, **options()) is expected
    assert seen == [("POST", "/refresh"), "closed"]
    with pytest.raises(gate.AdmissionError, match="credential"):
        schedule._refresh("x\r\nX-API-Key: wrong")


@pytest.mark.parametrize("name", schedule.WORKER_JOBS)
def test_worker_dispatch_binds_script_scope_and_actual_ack(monkeypatch, name, tmp_path, capsys):
    file, args = schedule.WORKER_JOBS[name]
    reviewed = Path(schedule.__file__).resolve().parents[1] / file
    original = reviewed.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    actual = schedule.worker_payload(name, REV, OP, digest, BINDING)
    assert repr(original).encode() in actual
    compile(actual, "<reviewed payload>", "exec")
    with pytest.raises(gate.AdmissionError, match="source changed"):
        schedule.worker_payload(name, REV, OP, BINDING, BINDING)

    scope = "argv" if name in ("repair", "history") else "sys.argv[1:]"
    source = f"def main(argv=None):\n    assert {scope} == {list(args)!r}\n    return 0\n".encode()
    fake = tmp_path / file
    fake.parent.mkdir(exist_ok=True)
    fake.write_bytes(source)
    monkeypatch.setattr(schedule, "__file__", str(tmp_path / "scripts/controlled_schedule.py"))
    opts = options()
    opts["hashes"][name] = hashlib.sha256(source).hexdigest()
    calls = []

    def run(argv, **kwargs):
        assert argv[-5:] == ["1" * 64, "python", "-I", "-B", "-"]
        assert argv[:4] == ["/usr/bin/docker", "--host=unix:///var/run/docker.sock", "exec", "-i"]
        assert "lab-key" not in str(kwargs)
        calls.append(kwargs["input"])
        return SimpleNamespace(returncode=0, stdout=b"" if len(calls) == 1 else (BINDING + "\n").encode())

    monkeypatch.setattr(schedule.subprocess, "run", run)
    assert not schedule.execute_job(name, BINDING, **opts)
    assert schedule.execute_job(name, BINDING, **opts)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "argv", ["synthetic"])
    for key, value in {
        "ROLE": "worker", "EVENT_WORKBENCH": "off", "ADMISSION_MODE": "enforced",
        "REVISION": REV, "PRODUCTION_STARTUP_OPERATION": OP,
        "PRODUCTION_STARTUP_ROOT": "/app/data/startup_contract",
        "ADMISSION_ROOT": "/app/data/admission_fence", "DB_PATH": "/app/data/cache.db",
    }.items():
        monkeypatch.setenv("AI_FILTER_" + key, value)

    @contextmanager
    def admitted(entrance, kind):
        assert (entrance, kind) == ("scheduled_" + name, "intake")
        yield

    monkeypatch.setattr(gate, "admission", admitted)
    lane = SimpleNamespace(acquired=True, used=0)

    @contextmanager
    def refresh_lock():
        lane.used += 1
        yield lane.acquired

    monkeypatch.setitem(sys.modules, "services.refresh", SimpleNamespace(refresh_execution_lock=refresh_lock))
    exec(calls[0], {})
    assert capsys.readouterr().out == BINDING + "\n"
    assert lane.used == int(name == "enrichment")
    if name == "enrichment":
        lane.acquired = False
        exec(calls[0], {})
        deferred = capsys.readouterr().out
        assert deferred == "deferred:" + BINDING + "\n"
        reply = SimpleNamespace(returncode=0, stdout=deferred.encode())
        monkeypatch.setattr(schedule.subprocess, "run", lambda *args, **kwargs: reply)
        assert schedule.execute_job(name, BINDING, **opts) == "deferred"
    if name in ("repair", "history"):
        # Execute the reviewed script, including its maintenance check. A
        # refused repair must not acknowledge or write a completion receipt.
        marker = tmp_path / "maintenance"
        marker.touch()
        monkeypatch.setenv("AI_FILTER_MAINTENANCE_FILE", str(marker))
        monkeypatch.setenv("MARKET_CLOSE_RESULT_DIR", str(tmp_path / "receipts"))
        with pytest.raises(RuntimeError, match="task did not confirm success"):
            exec(actual, {})
        assert capsys.readouterr().out == ""
        assert not (tmp_path / "receipts").exists()
    monkeypatch.setenv("AI_FILTER_EVENT_WORKBENCH", "preview")
    with pytest.raises(gate.AdmissionError, match="wrong controlled worker"):
        exec(calls[0], {})


def test_busy_enrichment_waits_for_the_next_natural_slot(lab):
    lab.jobs.execute = lambda *args: "deferred"
    assert lab.jobs.dispatch("enrichment") == "deferred"
    assert lab.jobs.dispatch("enrichment") == "duplicate"
    lab.minute += 30
    lab.jobs.execute = lambda *args: True
    assert lab.jobs.dispatch("enrichment") == "completed"
    lab.jobs.execute = lambda *args: "deferred"
    with pytest.raises(gate.AdmissionError, match="unknown"):
        lab.jobs.dispatch("refresh")
