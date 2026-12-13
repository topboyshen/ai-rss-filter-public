"""Real Linux group stop/resume on our own disposable child. No Docker or host plans."""
from contextlib import ExitStack, nullcontext
import hashlib
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from scripts import legacy_freeze_owner as owner
from scripts import legacy_original_ingress as original
from scripts import legacy_pid_watch as watch
from scripts import legacy_window_supervisor as windows
from scripts import production_legacy_takeover as legacy
from services import admission_fence as gate
from services import receiver_drain_storage as disk

pytestmark = pytest.mark.skipif(sys.platform != "linux" or not hasattr(os, "pidfd_open"),
                                reason="requires Linux pidfd and procfs")
OP = "a" * 64
TOKEN = "b" * 64


def command(action, **extra):
    message = {"action": action, "challenge": TOKEN, **extra}
    if action != "status":
        message["operation_id"] = OP
    return message


@pytest.fixture
def live(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    source = "import time; print('ready', flush=True); time.sleep(90)"
    with ExitStack() as stack:
        child = stack.enter_context(subprocess.Popen([sys.executable, "-ISB", "-c", source], stdout=subprocess.PIPE))
        stack.callback(child.kill)
        assert child.stdout.readline() == b"ready\n"
        pid = child.pid
        entry = watch.identity(pid)
        parent = watch.identity(os.getpid())
        plan = {"participants": {"sender": entry, "cron": parent}}
        monkeypatch.setattr(owner, "_registration", lambda: (plan, {"registration": "sample"}))
        monkeypatch.setattr(legacy.custody.idle, "BINARY_SHA256", hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest())
        calls = []
        send = signal.pidfd_send_signal

        def record(fd, sig):
            assert fd == unit.fd
            calls.append(sig)
            send(fd, sig)

        def witness(self, epoch):
            self._live()
            if epoch is None:
                owner._threads(pid, stopped=False)
            else:
                assert watch.stopped_epoch(entry) == epoch
            return {"epoch": epoch, "nonce": TOKEN}

        monkeypatch.setattr(owner.Owner, "_witness", witness)
        unit = owner.Owner(stack)
        monkeypatch.setattr(signal, "pidfd_send_signal", record)
        selected = {"operation_id": OP, "manual": {"sender": unit.target}}
        approval = {"scope": owner.SCOPE, "owner": unit.peer, "enrollment": gate._hash(unit.enrollment),
                    "window": gate._hash(selected), "reviewer": "independent", "original_ingress_sha256": TOKEN}
        controls = SimpleNamespace(approval=approval, route=TOKEN, producers="held", term=False, health=True,
                                   manual=None, calls=calls, unit=unit, pid=pid)
        monkeypatch.setattr(windows, "_review", lambda: (selected, {"reviewer": "independent"}))
        monkeypatch.setattr(windows, "_sealed", lambda path: controls.approval)
        monkeypatch.setattr(legacy, "_approved_observer", lambda *args: None)
        monkeypatch.setattr(legacy, "container_identity", lambda row: {"id": "test"})
        monkeypatch.setattr(original, "verify", lambda window: controls.route)
        now = int(time.time())
        bound = {"handover": {"supervisor": unit.peer, "socket": str(owner.RUNTIME / "observer"),
                              "generation": TOKEN}, "containers": {"sender": {"id": "test"}},
                 "docker": {"path": "test"}, "cron": {"daemon": unit.peer}, "operation_id": OP,
                 "not_before": now - 1, "expires_at": now + 880}
        transport = SimpleNamespace(inspect=lambda *args: {"State": {"Pid": pid}},
                                    _sender=lambda plan: {"process": legacy._process(pid), "workers": 16,
                                                          "threads": legacy._frozen_threads(pid)})
        cap = SimpleNamespace(plan=bound, transport=transport, check=lambda **kw: None,
                              _containers=lambda: {"sender": {"running": True, "status": "running"}})
        pp = {"timers": {"test": {"next_us": (now + 3600) * 1_000_000}}}
        producers = SimpleNamespace(query=lambda: controls.producers, withdrawal_preflight=lambda: None, p=pp,
                                    _before_term=lambda: gate._require(not controls.term, "TERM intent"))
        window = SimpleNamespace(p=selected, root=tmp_path, cap=cap, producers=producers, digest=gate._hash(selected),
                                 release=SimpleNamespace(check=lambda: None), _original_binding=lambda **kw: None,
                                 manual=SimpleNamespace(_table=lambda: controls.manual), _db=lambda *a, **kw: "open",
                                 _healthy=lambda **kw: gate._require(controls.health, "unhealthy"))
        controls.window = window
        disk.once(tmp_path / "pause.intent", {"plan_sha256": window.digest})
        monkeypatch.setattr(windows, "original_window", lambda operation: nullcontext(window))
        yield controls


def thaw(unit):
    return command("thaw", freeze_sha256=unit.admin(command("status"))["freeze_sha256"])


def test_disconnected_freeze_and_busy_original_withdrawal(live, monkeypatch):
    unit = live.unit
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with left, right:
        right.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        left.sendall(gate._encoded(command("freeze")))
        left.close()
        if os.geteuid():
            # Non-root CI exercises the same mutation below the root socket boundary.
            owner.serve_one(right, unit.admin)
            assert live.calls == []
            unit.admin(command("freeze"))
        else:
            owner.serve_one(right, unit.admin)
    observed = unit.admin(command("status"))
    assert observed["state"] == "frozen" and observed["switch_authorized"] is False
    assert observed["epoch"] == watch.stopped_epoch(watch.identity(live.pid))
    with pytest.raises(gate.AdmissionError):
        unit.admin(command("freeze"))
    with pytest.raises(gate.AdmissionError):
        unit.admin(command("thaw", freeze_sha256=TOKEN))
    # No waiting for a frozen DB transaction, an idle sender or a new journal on pre-route withdrawal.
    monkeypatch.setattr(live.window, "_db", lambda *args, **kwargs: pytest.fail("idle check on thaw"))
    request = thaw(unit)
    assert unit.admin(request)["state"] == "resumed"
    with pytest.raises(gate.AdmissionError):
        unit.admin(request)
    assert live.calls == [signal.SIGSTOP, signal.SIGCONT]
    assert (live.window.root / "thaw.complete").exists()


@pytest.mark.parametrize("failure", ["term", "pending", "manual", "producers", "route", "stage", "partial",
                                     "timer", "expires", "review", "receipt", "refreeze", "foreign_pid"])
def test_no_blind_resume(live, failure):
    unit = live.unit
    unit.admin(command("freeze"))
    request = thaw(unit)
    if failure == "term":
        live.term = True
    elif failure == "pending":
        os.kill(live.pid, signal.SIGTERM)
    elif failure == "manual":
        live.manual = 1
    elif failure == "producers":
        live.producers = "partial"
    elif failure == "route":
        live.route = OP
    elif failure in ("stage", "partial"):
        (live.window.root / ("stage.intent" if failure == "stage" else "thaw.intent.pending")).touch()
    elif failure == "timer":
        live.window.producers.p["timers"]["test"]["next_us"] = int((time.time() + 20) * 1_000_000)
    elif failure == "expires":
        live.window.cap.plan["expires_at"] = int(time.time()) + 10
    elif failure == "review":
        live.approval = dict(live.approval, reviewer="other")
    elif failure == "receipt":
        (live.window.root / "freeze.complete").write_bytes(b"{}")
    elif failure == "refreeze":
        os.kill(live.pid, signal.SIGCONT)
        time.sleep(0.04)
        os.kill(live.pid, signal.SIGSTOP)
        os.waitpid(live.pid, os.WUNTRACED)
    elif failure == "foreign_pid":
        unit.target = dict(unit.target, start_ticks=1)
    with pytest.raises((gate.AdmissionError, ValueError)):
        unit.admin(request)
    assert live.calls == [signal.SIGSTOP]


@pytest.mark.parametrize("failure", ["prestop", "scope", "reviewer", "target", "timer", "producers", "operation",
                                     "extra", "image", "gone"])
def test_does_not_adopt_or_retarget(live, failure, monkeypatch):
    request = command("freeze")
    if failure == "prestop":
        os.kill(live.pid, signal.SIGSTOP)
        os.waitpid(live.pid, os.WUNTRACED)
    elif failure in ("scope", "reviewer"):
        live.approval[failure] = "unknown"
    elif failure == "target":
        live.unit.plan["participants"]["sender"] = watch.identity(os.getpid())
    elif failure == "timer":
        live.window.producers.p["timers"]["test"]["next_us"] = int((time.time() + 30) * 1_000_000)
    elif failure == "producers":
        live.producers = "partial"
    elif failure == "operation":
        request["operation_id"] = TOKEN
    elif failure == "extra":
        request["pid"] = True
    elif failure == "image":
        monkeypatch.setattr(legacy.custody.idle, "BINARY_SHA256", TOKEN)
    elif failure == "gone":
        os.kill(live.pid, signal.SIGKILL)
        os.waitpid(live.pid, 0)
    with pytest.raises(gate.AdmissionError):
        live.unit.admin(request)
    assert live.calls == []


def test_uncertain_ack_only_rechecks_original_signal(live, monkeypatch):
    unit = live.unit
    read = live.window.cap.transport._sender
    monkeypatch.setattr(live.window.cap.transport, "_sender", lambda plan: gate._require(False, "unknown"))
    with pytest.raises(gate.AdmissionError):
        unit.admin(command("freeze"))
    assert unit.admin(command("status"))["state"] == "stop-sent"
    assert unit.admin(command("status"))["freeze_sha256"] is None
    monkeypatch.setattr(live.window.cap.transport, "_sender", read)
    assert unit.admin(command("confirm"))["state"] == "frozen"
    live.health = False
    with pytest.raises(gate.AdmissionError):
        unit.admin(thaw(unit))
    live.health = True
    assert unit.admin(command("resumed"))["state"] == "resumed"
    assert live.calls == [signal.SIGSTOP, signal.SIGCONT]


def test_frozen_observation_rechecks_approval_and_leaves_withdrawal_intact(live, monkeypatch):
    from scripts import legacy_source_observer as source

    window, unit = live.window, live.unit
    window.wire = SimpleNamespace(key=b"fixture")
    window.cap.transport.receiver_key = lambda plan: window.wire.key
    window._binding = window._original_binding

    def observe():
        return windows.Window.observe_frozen(window)

    with pytest.raises(gate.AdmissionError, match="pause"):
        observe()
    unit.admin(command("freeze"))
    before = {p: p.read_bytes() for p in window.root.iterdir()}
    evidence = {"scope": "frozen_source_and_first_hop", "switch_authorized": False}
    monkeypatch.setattr(source, "observe_receipts", lambda *_: evidence)
    assert observe() == evidence

    def changed(*args):
        live.producers = "partial"
        return evidence

    monkeypatch.setattr(source, "observe_receipts", changed)
    with pytest.raises(gate.AdmissionError, match="producer hold"):
        observe()
    assert {p: p.read_bytes() for p in window.root.iterdir()} == before
    live.producers = "held"
    unit.admin(thaw(unit))
    assert live.calls == [signal.SIGSTOP, signal.SIGCONT]


def test_observation_preserves_thaw_time_and_releases_locks_after_timeout(live, monkeypatch):
    from contextlib import contextmanager

    window, unit = live.window, live.unit
    unit.admin(command("freeze"))
    bound = window.cap.plan
    plan = {"legacy_plan": {}, "producer_plan": window.producers.p}
    events = []

    @contextmanager
    def locked(operation):
        events.append("locked")
        try:
            yield SimpleNamespace(p=plan, observe_frozen=lambda: time.sleep(2))
        finally:
            events.append("released")

    with monkeypatch.context() as m:
        m.setattr(windows, "_review", lambda: (plan, {}))
        m.setattr(windows, "original_window", locked)
        m.setattr(legacy, "_bound", lambda record: gate._encoded(dict(bound, expires_at=int(time.time()) + 381)))
        with pytest.raises(gate.AdmissionError, match="insufficient time"):
            windows._observe_frozen(OP)
        assert not events
        m.setattr(legacy, "_bound", lambda record: gate._encoded(bound))
        m.setattr(windows, "OBSERVATION_SECONDS", 0.05)
        m.setattr(windows.os, "geteuid", lambda: 0)
        m.setattr(windows.watch, "_receive", lambda *_: gate._encoded({"action": "observe-frozen", "operation_id": OP}))
        with pytest.raises(gate.AdmissionUncertain, match="deadline"):
            windows._serve_one(SimpleNamespace(settimeout=lambda seconds: None))
        assert events == ["locked", "released"]
    unit.admin(thaw(unit))
    assert live.calls == [signal.SIGSTOP, signal.SIGCONT]


def test_census_is_not_a_custody_answer(live, monkeypatch):
    unit = live.unit
    unit.admin(command("freeze"))
    live.window.p["legacy_plan"] = {}
    live.window.p["root"] = {}
    live.approval["window"] = gate._hash(live.window.p)
    monkeypatch.setattr(windows, "_existing_root", lambda p: live.window.root)
    monkeypatch.setattr(legacy, "_metadata", lambda *args: None)
    request = {"operation_id": OP, "phase": "prepare", "generation": TOKEN, "challenge": TOKEN,
               "plan_sha256": gate._hash(unit.legacy_plan), "scope": "read-stopped-scheduler"}
    answer = unit.census(request)
    assert answer["state"] == "frozen" and answer["scheduling_epoch_sha256"] == unit.epoch
    for change in ({"scope": "held"}, {"phase": "closed"}, {"generation": OP}, {"challenge": "stale"}):
        with pytest.raises(gate.AdmissionError):
            unit.census(dict(request, **change))
    (live.window.root / "stage.intent").touch()
    with pytest.raises(gate.AdmissionError):
        unit.census(request)


@pytest.mark.parametrize("slow", [False, True])
def test_only_verified_original_owner_can_finish(live, monkeypatch, slow):
    unit, window = live.unit, live.window
    unit.admin(command("freeze"))
    with pytest.raises((gate.AdmissionError, FileNotFoundError)):
        windows.Window.finish_withdrawal(window)
    unit.admin(thaw(unit))
    window._intent = lambda action: windows.Window._intent(window, action)

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def settimeout(self, seconds):
            pass

        def connect(self, address):
            assert address == str(owner.RUNTIME / "control")

    monkeypatch.setattr(socket, "socket", lambda *args: Client())
    monkeypatch.setattr(legacy.custody, "_response", lambda *args: {})
    with pytest.raises(gate.AdmissionError):
        windows.Window.finish_withdrawal(window)
    monkeypatch.setattr(legacy.custody, "_response", lambda client, peer, request: unit.admin(request))
    now = window.cap.plan["expires_at"] - 311
    monkeypatch.setattr(time, "time", lambda: now)

    def withdraw(guard, *, before_withdraw):
        nonlocal now
        guard()
        if slow:
            now += 1
        before_withdraw()
        guard()
        return "withdrawn"

    window.producers.withdraw = withdraw
    if slow:
        with pytest.raises(gate.AdmissionError, match="insufficient time"):
            windows.Window.finish_withdrawal(window)
        assert not (window.root / "finish.intent").exists()
        return
    result = windows.Window.finish_withdrawal(window)
    assert result["producers"] == "withdrawn" and result["switch_authorized"] is False
    with pytest.raises(gate.AdmissionError):
        windows.Window.finish_withdrawal(window)


def test_unsent_stop_is_distinct_from_uncertain_syscall(live, monkeypatch):
    unit = live.unit
    monkeypatch.setattr(unit, "_before_signal", lambda *a, **kw: gate._require(False, "late veto"))
    with pytest.raises(gate.AdmissionError):
        unit.admin(command("freeze"))
    assert unit.admin(command("status"))["state"] == "cancelled"
    assert (live.window.root / "freeze.unsent").exists() and not live.calls
    with pytest.raises(gate.AdmissionError):
        unit.admin(command("freeze"))


def test_last_veto_only_rechecks_unsent_continue(live, monkeypatch):
    unit = live.unit
    unit.admin(command("freeze"))
    request = thaw(unit)
    check = unit._before_signal

    def veto(*args, **kwargs):
        check(*args, **kwargs)
        if (live.window.root / "thaw.intent").exists():
            raise gate.AdmissionError("late veto")

    monkeypatch.setattr(unit, "_before_signal", veto)
    with pytest.raises(gate.AdmissionError):
        unit.admin(request)
    assert live.calls == [signal.SIGSTOP]
    monkeypatch.setattr(unit, "_before_signal", check)
    assert unit.admin(request)["state"] == "resumed"
    assert live.calls == [signal.SIGSTOP, signal.SIGCONT]


def test_uncertain_signal_cannot_be_retried(live, monkeypatch):
    unit = live.unit
    unit.admin(command("freeze"))
    request = thaw(unit)
    send = signal.pidfd_send_signal

    def uncertain(fd, sig):
        send(fd, sig)
        raise OSError("outcome unknown")

    monkeypatch.setattr(signal, "pidfd_send_signal", uncertain)
    with pytest.raises(OSError):
        unit.admin(request)
    assert unit.admin(command("status"))["state"] == "resume-uncertain"
    with pytest.raises(gate.AdmissionError):
        unit.admin(request)
    assert live.calls == [signal.SIGSTOP, signal.SIGCONT]
