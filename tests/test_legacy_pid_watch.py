from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

import pytest

from scripts import legacy_frozen_witness as kernel
from scripts import legacy_pid_watch as watch

pytestmark = pytest.mark.skipif(sys.platform != "linux" or not hasattr(os, "pidfd_open"),
                                reason="requires Linux pidfd and procfs")


@pytest.fixture
def group():
    processes = []
    try:
        for _ in watch.ROLES:
            processes.append(subprocess.Popen([sys.executable, "-ISB", "-c", "import time; time.sleep(60)"]))
        plan = {"scope": watch.SCOPE, "boot": watch.read(watch.BOOT).strip().decode(),
                "generation": "a" * 64, "source_sha256": "b" * 64, "producer_sha256": "c" * 64,
                "participants": {k: watch.identity(p.pid) for k, p in zip(watch.ROLES, processes)}}
        yield plan, processes
    finally:
        for child in processes:
            child.kill()
            child.wait(timeout=5)


def _stop(child):
    child.send_signal(signal.SIGSTOP)
    assert os.WIFSTOPPED(os.waitpid(child.pid, os.WUNTRACED)[1])


def test_same_epoch_as_kernel_read_and_fails_even_if_refrozen_between_requests(group):
    plan, children = group
    sender = children[0]
    with ExitStack() as stack:
        monitor = watch.Watch(plan, stack)
        assert monitor.epoch is None
        _stop(sender)
        monitor.tick()
        info = plan["participants"]["sender"]
        slot = watch.digest([str(sender.pid), info["start_ticks"]])
        expected = kernel._task_epoch({"process": info, "threads": [[slot, "T"]]})
        assert monitor.epoch == expected
        previous = monitor.stopped_since
        monitor.tick()
        assert previous > 0 and monitor.stopped_since == previous
        sender.send_signal(signal.SIGCONT)
        assert os.WIFCONTINUED(os.waitpid(sender.pid, os.WCONTINUED)[1])
        time.sleep(0.04)
        _stop(sender)
        with pytest.raises(ValueError):
            monitor.tick()


def test_does_not_adopt_existing_stop_or_replace_lost_member(group):
    plan, children = group
    with ExitStack() as stack:
        monitor = watch.Watch(plan, stack)
        _stop(children[0])
        with pytest.raises(ValueError):
            watch.Watch(plan, stack)
        children[-1].kill()
        children[-1].wait(timeout=3)
        with pytest.raises(ValueError):
            monitor.tick()


def test_registration_requires_a_live_distinct_match_and_fresh_samples(group, monkeypatch):
    plan, _ = group
    roles = plan["participants"]
    for change in ({"scope": "held"}, {"boot": "unknown"}, {"generation": True}, {"extra": 1},
                   {"participants": dict(roles, cron=roles["worker"])},
                   {"participants": dict(roles, api=dict(roles["api"], start_ticks=0))}):
        with pytest.raises((TypeError, ValueError)):
            watch.validate(dict(plan, **change))
    with ExitStack() as stack:
        monitor = watch.Watch(plan, stack)
        monkeypatch.setattr(watch.time, "clock_gettime_ns", lambda _: monitor.last + watch.MAX_GAP_NS)
        with pytest.raises(ValueError):
            monitor.tick()


def test_real_process_survives_disconnect_and_only_answers_authenticated_nonces(tmp_path, group, monkeypatch):
    plan, children = group
    # Keep sockaddr_un independent of the length of the isolated test root.
    monkeypatch.chdir(tmp_path)
    path = Path("q")
    code = """
import json,os,sys
sys.path.insert(0,sys.argv[1])
from scripts import legacy_pid_watch as watch
watch.serve(json.loads(sys.argv[2]),sys.argv[3],os.geteuid())
"""
    child = subprocess.Popen([sys.executable, "-ISB", "-c", code, str(Path(__file__).resolve().parents[1]),
                              watch.encode(plan), str(path)], stderr=subprocess.PIPE)
    try:
        until = time.monotonic() + 4
        while not path.is_socket():
            assert child.poll() is None and time.monotonic() < until
            time.sleep(0.01)
        peer = watch.identity(child.pid)
        binding = watch.digest(plan)
        first = watch.query(path, peer, binding)
        for data in (b"arm", b"0" * 33, b"1" * 32):
            with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
                client.settimeout(2)
                client.connect(str(path))
                client.sendall(data)
                if len(data) != 32:
                    assert client.recv(1) == b""
        for identity, key in ((dict(peer, pid=os.getpid()), binding), (peer, "d" * 64)):
            with pytest.raises(ValueError):
                watch.query(path, identity, key)
        _stop(children[0])
        time.sleep(0.6)
        second = watch.query(path, peer, binding)
        assert first["challenge"] != second["challenge"] and first["samples"] < second["samples"]
        assert first["started_ns"] == second["started_ns"] and not second["switch_authorized"]
        assert second["scheduling_epoch_sha256"] == watch.stopped_epoch(plan["participants"]["sender"])
        children[0].send_signal(signal.SIGCONT)
        assert child.wait(timeout=5) != 0 and b"invalid or interrupted" in child.stderr.read()
    finally:
        child.kill()
        child.wait(timeout=3)
        child.stderr.close()


@pytest.mark.parametrize("key,address", [("CREDENTIALS", watch.ADDRESS), ("CREDENTIALS2", watch.ADDRESS2)])
def test_service_requires_immutable_launch_and_matching_code(monkeypatch, tmp_path, group, key, address):
    plan, _ = group
    with pytest.raises(ValueError):
        watch.main()
    source = tmp_path / "watch.py"
    source.write_bytes(watch.read(Path(watch.__file__), 65536))
    monkeypatch.setattr(watch, key, tmp_path)
    monkeypatch.setattr(watch, "__file__", str(source))
    from types import SimpleNamespace
    monkeypatch.setattr(watch, "sys", SimpleNamespace(argv=[str(source)], flags=SimpleNamespace(
        isolated=True, no_site=True), dont_write_bytecode=True))
    monkeypatch.setattr(watch.os, "geteuid", lambda: 12345)
    monkeypatch.setattr(watch.os, "umask", lambda mask: None)
    observed = []
    monkeypatch.setattr(watch, "serve", lambda *args: observed.append(args))
    (tmp_path / "participants").write_bytes(watch.encode(plan))
    with pytest.raises(ValueError):
        watch.main()
    plan.update(source_sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    (tmp_path / "participants").write_bytes(watch.encode(plan))
    watch.main()
    assert observed == [(plan, address, 0)]
    monkeypatch.setattr(watch, "__file__", str(tmp_path / "elsewhere/watch.py"))
    watch.sys.argv[0] = watch.__file__
    with pytest.raises(ValueError):
        watch.main()


def test_service_profile_cannot_acquire_control():
    unit = Path("ops/systemd/legacy-window/ai-rss-legacy-watch.service").read_text()
    assert "DynamicUser=yes" in unit and "CapabilityBoundingSet=\n" in unit and "PrivateNetwork=yes" in unit
    assert "ExecStart=/usr/bin/python3.11 -ISB " + str(watch.CREDENTIALS / "watch.py") in unit
    assert "pidfd_send_signal" in unit and "RestrictAddressFamilies=AF_UNIX" in unit and "Restart=no" in unit
    # Allow the systemd 249 credentials helper during setup, before the application filter takes effect.
    assert "TasksMax=2\n" in unit
    denied = next(line for line in unit.splitlines() if line.startswith("SystemCallFilter=~"))
    assert {"clone", "clone3", "fork", "vfork"} <= set(denied.split())


def test_second_standby_is_separate_with_identical_restrictions():
    root = Path("ops/systemd/legacy-window")
    unit = (root / "ai-rss-legacy-watch.service").read_text()
    other = (root / "ai-rss-legacy-watch2.service").read_text()
    assert other == unit.replace("ai-rss-legacy-watch", "ai-rss-legacy-watch2").replace(
        "ai-rss-legacy-enrollment", "ai-rss-legacy-enrollment2")
    assert watch.ADDRESS2 == Path("/run/ai-rss-legacy-watch2/status")
    assert watch.CREDENTIALS2 == Path("/run/credentials/ai-rss-legacy-watch2.service")


def test_only_initial_group_stop_waits_for_remaining_threads(monkeypatch, group):
    plan, children = group
    with ExitStack() as stack:
        monitor = watch.Watch(plan, stack)
        _stop(children[0])
        calls = []
        real = watch._slots

        def remaining(sender, *, joining=False):
            calls.append(joining)
            slots = real(sender, joining=joining)
            slots["peer"] = None if len(calls) == 1 else [1, 2]
            assert monitor.epoch is None and not monitor.stopped_since
            return slots

        monkeypatch.setattr(watch, "_slots", remaining)
        monitor.tick()
        assert calls == [True, True, False]
        assert monitor.stopped_since and monitor.epoch
        monkeypatch.setattr(watch, "_slots", real)
        monkeypatch.setattr(watch, "_first_stop", lambda *_: pytest.fail("second join attempted"))
        with pytest.raises(ValueError):
            monitor.tick()


@pytest.mark.parametrize("fault", ["expired", "changed", "new_thread", "resumed", "last_read"])
def test_partial_stop_never_masks_loss_of_continuity(monkeypatch, group, fault):
    plan, children = group
    with ExitStack() as stack:
        monitor = watch.Watch(plan, stack)
        _stop(children[0])
        first = {"leader": [1, 2], "peer": None}
        final = dict(first, peer=[2, 3])
        second = {"expired": final, "changed": dict(final, leader=[2, 2]),
                  "new_thread": dict(final, other=[0, 0]), "resumed": dict(final, leader=None),
                  "last_read": final}[fault]
        samples = iter([first, second, dict(final, peer=[3, 3]) if fault == "last_read" else second])
        monkeypatch.setattr(watch, "_slots", lambda *_, **__: next(samples))
        if fault == "expired":
            times = iter([monitor.last, monitor.last + 1, monitor.last + watch.JOIN_NS])
            monkeypatch.setattr(watch.time, "clock_gettime_ns", lambda _: next(times))
        with pytest.raises(ValueError):
            monitor.tick()
        assert monitor.epoch is None and not monitor.stopped_since


@pytest.mark.parametrize("tid,state,tracer", [(2, "R", 0), (2, "S", 0), (1, "S", 0), (2, "S", 1), (2, "D", 0)])
def test_only_untraced_runnable_or_sleeping_nonleaders_can_join(tmp_path, tid, state, tracer):
    task = tmp_path / str(tid)
    task.mkdir()
    (task / "stat").write_text(f"{tid} (test) {state}" + " 1" * 19)
    (task / "status").write_text(
        f"State: {state}\nTracerPid: {tracer}\nPid: {tid}\nTgid: 1\nUid: 0 0 0 0\n"
        "voluntary_ctxt_switches: 3\nnonvoluntary_ctxt_switches: 2\n")
    sender = {"pid": 1, "uid": 0}
    if tid != 1 and not tracer and state in ("R", "S"):
        assert watch._thread(task, sender, joining=True)[1] is None
    else:
        with pytest.raises(ValueError):
            watch._thread(task, sender, joining=True)
    with pytest.raises(ValueError):
        watch._thread(task, sender, joining=False)
