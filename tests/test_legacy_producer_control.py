"""Offline producer lifecycle. Only synthetic files, systemd state and Docker rows."""
from contextlib import contextmanager
import hashlib
import io
import os
from pathlib import Path
import sys
from xml.etree import ElementTree
import time
from types import SimpleNamespace

import pytest

from scripts import legacy_producer_control as control, legacy_systemd_249_reader as reader
from services.production_release_lock import retained_release_lock
from test_production_legacy_takeover import case as legacy_case, save  # noqa: F401

legacy, gate = control.legacy, control.gate


@pytest.fixture
def open_window(legacy_case, monkeypatch, request):  # noqa: F811 (shared pytest fixture)
    p = legacy_case
    base = p.evidence.parent
    # Give this two-phase operation the full reviewed window, including its writer inventory.
    p.plan["expires_at"] = p.plan["not_before"] + 900
    inventory = Path(p.plan["cron"]["writer_inventory"]["path"])
    p.plan["cron"]["writer_inventory"] = save(inventory, {**gate._read(inventory), "expires_at": p.plan["expires_at"]})
    release_path = base / "release.lock"
    release_path.touch(mode=0o600)
    root = base / "producers"
    root.mkdir(mode=0o700)
    if getattr(request, "param", None) == "health":
        # Copy the reviewed bytes into this synthetic inventory. No job is executed.
        health = save(base / "health_check.sh", (Path(__file__).parents[1] / "deploy/health_check.sh").read_bytes(), 0o700)
        command = b"* * * * * " + os.fsencode(health["path"]) + b"\n"
        digest = hashlib.sha256(command).hexdigest()
        p.plan["cron"]["daemon"]["command_sha256"] = hashlib.sha256(b"/usr/sbin/cron\0-f\0-P\0").hexdigest()
        p.plan["cron"]["entries"] = [{"line": 2, "sha256": digest, "executable": health}]
        meta = b"".join(p.before.splitlines(keepends=True)[:2])
        p.before = meta + command
        p.after = meta + f'# controlled-legacy-stop {p.plan["operation_id"]} {digest}\n'.encode()
    original_line = b"* * * * * /synthetic/refresh\n"
    paused = b"# schedule-guard paused " + hashlib.sha256(original_line).hexdigest().encode() + b"\n"
    original = p.before + original_line
    p.plan["cron"]["before"] = save(base / "staged", p.before + paused)
    p.plan["cron"]["after_sha256"] = hashlib.sha256(p.after + paused).hexdigest()
    save(p.path, p.plan)
    p.state.cron = original
    p.state.timers = {"synthetic-clock.timer": {"enabled": True, "active": True}}
    if getattr(request, "param", None) == "early-timer":
        p.state.timers["earlier.timer"] = {"enabled": True, "active": True}
    p.state.ngeneration = 1
    p.state.actions = []
    p.state.reload_ok = True
    policies = {}
    for role, row in p.state.rows.items():
        policy = {"Name": "unless-stopped", "MaximumRetryCount": 0}
        if role == "worker":
            policy = {"Name": "on-failure", "MaximumRetryCount": 3}
        if role == "api":
            policy = dict(control.NO_RESTART)
        policies[role] = dict(policy)
        row["HostConfig"]["RestartPolicy"] = policy

    original_bound = legacy._bound
    original_metadata = legacy._metadata
    def bound(rec, *, executable=False):
        if rec["path"] in ("/usr/bin/systemctl", "/usr/bin/busctl", "/usr/bin/python3.10"):
            return b""
        return original_bound(rec, executable=executable)
    def metadata(rec):
        if rec["path"] not in ("/usr/bin/systemctl", "/usr/bin/busctl", "/usr/bin/python3.10"):
            original_metadata(rec)
    monkeypatch.setattr(legacy, "_bound", bound)
    monkeypatch.setattr(legacy, "_metadata", metadata)
    monkeypatch.setattr(control.ProducerControl, "_timer", lambda self, name: dict(p.state.timers[name]))

    def run(self, cmd):
        p.state.actions.append(cmd)
        if cmd[1] == "update":
            policy = cmd[2].removeprefix("--restart=").split(":")
            row = next(row for row in p.state.rows.values() if row["Id"] == cmd[-1])
            row["HostConfig"]["RestartPolicy"] = {"Name": policy[0], "MaximumRetryCount": int(policy[1]) if len(policy) > 1 else 0}
        else:
            action, name = cmd[1:]
            assert action in ("enable", "disable", "start", "stop")
            field = "enabled" if action in ("enable", "disable") else "active"
            p.state.timers[name][field] = action in ("enable", "start")
        return b""
    monkeypatch.setattr(legacy.NativeTransport, "_run", run)
    def install(self, binary, path):
        p.install(self, binary, path)
        p.state.ngeneration += 1
    def generation(self, raw):
        assert raw == p.state.cron
        return str(p.state.ngeneration)
    monkeypatch.setattr(legacy.NativeTransport, "cron_install", install)
    monkeypatch.setattr(legacy.NativeTransport, "cron_generation", generation)
    monkeypatch.setattr(legacy.NativeTransport, "cron_reload", lambda *args: {"source": "cron"} if p.state.reload_ok else None)
    p.root, p.release_path = root, release_path
    original_record = save(base / "full", original)
    @contextmanager
    def open_operation(reader_plan=None):
        with retained_release_lock(release_path) as release, legacy.locked_takeover(p.path, p.evidence) as cap:
            plan = {"legacy_sha256": gate._hash(cap.plan), "release_lock": release.identity,
                    "source_sha256": control.source_sha256(), "original_cron": original_record,
                    "systemctl": {"path": "/usr/bin/systemctl"}, "busctl": {"path": "/usr/bin/busctl"},
                    "restart_policies": policies, "state_directory": control.file_identity(root, directory=True),
                    "timers": {name: {"timer_sha256": "a" * 64, "service_sha256": "b" * 64,
                             "next_us": p.state.due, "persistent": False, "stamp_mtime_ns": 0} for name in p.state.timers}}
            if "earlier.timer" in p.state.timers:
                plan["timers"]["earlier.timer"]["next_us"] = (cap.plan["expires_at"] - 30) * 1_000_000
            if reader_plan is not None:
                plan["systemd_249"] = reader_plan
            yield control.ProducerControl(cap, release, plan, root), p
    p.state.due = time.time_ns() // 1000 + 3600 * 1000000
    return open_operation


@pytest.fixture
def window(open_window):
    with open_window() as pair:
        yield pair


@pytest.mark.parametrize("open_window", ["approval", "early-timer"], indirect=True)
@pytest.mark.parametrize("remaining_us", [60_000_000, 799_999_999, 800_000_000, 800_000_001])
def test_pause_reserves_full_window_before_any_write(window, monkeypatch, remaining_us):
    guard, p = window
    timer = guard.p["timers"].get("earlier.timer")
    now_us = (timer["next_us"] if timer else p.plan["expires_at"] * 1_000_000) - remaining_us
    monkeypatch.setattr(time, "time", lambda: now_us / 1_000_000)
    monkeypatch.setattr(time, "time_ns", lambda: now_us * 1000)
    if remaining_us > 800_000_000:
        assert guard.hold() == "held"
        assert guard.withdraw(lambda: None) == "withdrawn"
    else:
        with pytest.raises(gate.AdmissionError, match="insufficient time|timer could catch up"):
            guard.hold()
        assert not any(p.root.iterdir()) and not any(p.evidence.iterdir())
        assert not p.state.calls and not p.state.actions and p.state.cron == guard.original


@pytest.mark.parametrize("delay", ["snapshot", "before-install", "after-install"])
def test_pause_rechecks_after_slow_reads_but_never_blocks_undo(window, monkeypatch, delay):
    guard, p = window
    generation = guard.cap.transport.cron_generation
    now = p.plan["expires_at"] - 850
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(time, "time_ns", lambda: now * 1_000_000_000)

    def slow_generation(raw):
        nonlocal now
        if (delay == "snapshot" or (delay == "before-install" and guard._has("hold"))
                or (delay == "after-install" and raw == guard.cap.after)):
            now = p.plan["expires_at"] - 790
        return generation(raw)

    monkeypatch.setattr(guard.cap.transport, "cron_generation", slow_generation)
    if delay == "after-install":
        assert guard.hold() == "held"
        assert guard.withdraw(lambda: None) == "withdrawn"
        assert p.state.cron == guard.original
    else:
        with pytest.raises(gate.AdmissionError, match="insufficient time"):
            guard.hold()
        assert not p.state.calls and not p.state.actions and p.state.cron == guard.original
        if delay == "snapshot":
            assert not any(p.root.iterdir())
        else:
            assert guard.query() == "partial" and not guard._has("hold.cron")
            monkeypatch.setattr(guard.cap.transport, "cron_generation", generation)
            now = p.plan["expires_at"] - 200
            assert guard.withdraw(lambda: None) == "withdrawn"
            assert not p.state.calls and not p.state.actions and p.state.cron == guard.original


def test_uncertain_install_with_original_table_keeps_blocking_withdrawal(window, monkeypatch):
    guard, p = window
    def uncertain(binary, path):
        assert guard._has("hold.cron")
        raise TimeoutError
    monkeypatch.setattr(guard.cap.transport, "cron_install", uncertain)
    with pytest.raises(TimeoutError):
        guard.hold()
    assert guard.query() == "partial" and p.state.cron == guard.original
    with pytest.raises(gate.AdmissionError, match="outcome of cron install unknown"):
        guard.withdraw(lambda: None)
    assert not guard._has("withdraw") and not p.state.actions


@pytest.mark.parametrize("open_window", ["approval", "early-timer"], indirect=True)
@pytest.mark.parametrize("remaining_us", [309_999_999, 310_000_000, 310_000_001])
def test_pause_only_withdrawal_reserves_restore_time_before_mutation(window, monkeypatch, remaining_us):
    guard, p = window
    assert guard.hold() == "held"
    timer = guard.p["timers"].get("earlier.timer")
    now_us = (timer["next_us"] if timer else p.plan["expires_at"] * 1_000_000) - remaining_us
    monkeypatch.setattr(time, "time", lambda: now_us / 1_000_000)
    monkeypatch.setattr(time, "time_ns", lambda: now_us * 1000)
    if remaining_us > 310_000_000:
        assert guard.withdraw(lambda: None) == "withdrawn"
    else:
        changes = len(p.state.actions), len(p.state.calls)
        with pytest.raises(gate.AdmissionError, match="insufficient time to restore"):
            guard.withdraw(lambda: None)
        assert not guard._has("withdraw") and guard.query() == "held"
        assert changes == (len(p.state.actions), len(p.state.calls))


def test_slow_ingress_check_exhausts_restore_budget_before_either_intent(window, monkeypatch):
    guard, p = window
    assert guard.hold() == "held"
    now = p.plan["expires_at"] - 311
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(time, "time_ns", lambda: now * 1_000_000_000)
    guard.withdrawal_preflight()
    changes = len(p.state.actions), len(p.state.calls)

    def slow_ingress():
        nonlocal now
        now += 1

    with pytest.raises(gate.AdmissionError, match="insufficient time to restore"):
        guard.withdraw(slow_ingress, before_withdraw=lambda: pytest.fail("premature finish intent"))
    assert not guard._has("withdraw") and guard.query() == "held"
    assert changes == (len(p.state.actions), len(p.state.calls))


def test_restart_reacquires_both_locks_and_only_queries_original_operation(open_window):
    with open_window() as (first, state):
        assert first.hold() == "held"
        mutations = len(state.state.actions), len(state.state.calls)
    with pytest.raises(gate.AdmissionError, match="not live"):
        first.query()
    with open_window() as (second, state):
        assert second.query() == "held"
        assert mutations == (len(state.state.actions), len(state.state.calls))
        with pytest.raises(gate.AdmissionError, match="already attempted"):
            second.hold()
        assert second.withdraw(lambda: None) == "withdrawn"


def test_hold_reconnect_cold_and_never_reopen_after_term(window):
    guard, p = window
    assert guard.hold() == "held"
    assert all(row["HostConfig"]["RestartPolicy"] == control.NO_RESTART for row in p.state.rows.values())
    assert list(p.state.timers.values()) == [{"active": False, "enabled": False}]
    reconnect = control.ProducerControl(guard.cap, guard.release, guard.p, p.root)
    assert reconnect.query() == "held"
    assert reconnect.cap.stop()["status"] == "registered_legacy_runtime_stopped"
    assert reconnect.query() == "held"
    assert len([call for call in p.state.calls if call[0] == "cron_install"]) == 1
    mutations = len(p.state.actions), len(p.state.calls)
    with pytest.raises(gate.AdmissionError, match="termination"):
        reconnect.withdraw(lambda: None)
    assert mutations == (len(p.state.actions), len(p.state.calls))


def test_withdraw_confirms_original_table_reload_and_exact_retry_count(window):
    guard, p = window
    assert guard.hold() == "held"
    assert guard.withdraw(lambda: None) == "withdrawn"
    assert len(p.state.calls) == 2
    assert p.state.cron == guard.original
    assert guard._has("withdraw.cron.confirmed")
    assert p.state.rows["worker"]["HostConfig"]["RestartPolicy"] == {"Name": "on-failure", "MaximumRetryCount": 3}
    assert list(p.state.timers.values()) == [{"active": True, "enabled": True}]
    assert guard.query() == "withdrawn"
    with pytest.raises(gate.AdmissionError, match="already attempted"):
        guard.withdraw(lambda: None)
    p.state.ngeneration += 1
    with pytest.raises(gate.AdmissionError, match="generation changed"):
        guard.query()


@pytest.mark.parametrize("open_window", ["health"], indirect=True)
@pytest.mark.parametrize("fault", [None, "unknown", "second-job", "another-manager", "new-generation",
                                  "final-child", "continuous", "ingress", "changed-health"])
def test_reload_waits_for_reviewed_health_only_and_rechecks_before_receipt(window, monkeypatch, fault):
    guard, p = window
    guard.hold()
    cron = guard.cap.plan["cron"]
    path = cron["entries"][0]["executable"]["path"]
    manager = dict(pid=78, parent=cron["daemon"]["pid"], uid=legacy.ROOT_UID,
                   command_sha256=hashlib.sha256(b"/usr/sbin/CRON\0-f\0-P\0").hexdigest())
    job = dict(pid=79, parent=78, uid=legacy.ROOT_UID,
               command_sha256=hashlib.sha256(b"bash\0" + os.fsencode(path) + b"\0").hexdigest())
    children = [manager, job, dict(pid=80, parent=79)]
    if fault == "unknown":
        job["command_sha256"] = "f" * 64
    elif fault == "second-job":
        children.append(dict(job, pid=81))
    elif fault == "another-manager":
        children.append(dict(manager, pid=81))

    installed = guard.cap.transport.cron_install
    def install(*args):
        installed(*args)
        p.state.children = children
        if fault == "changed-health":
            Path(path).write_bytes(b"changed")

    polls = 0
    def reload(*args):
        nonlocal polls
        polls += 1
        if polls == 2:
            p.state.children = []
            if fault == "new-generation":
                p.state.ngeneration += 1
        return {"source": "cron"}

    def ingress():
        if p.state.cron == guard.original and fault == "ingress":
            raise gate.AdmissionError("ingress lost")
        if polls == 2 and fault == "final-child":
            p.state.children = children

    if fault == "continuous":
        monkeypatch.setattr(control.time, "monotonic", lambda: time.monotonic_ns() / 1e9 + 100 * polls)
    monkeypatch.setattr(guard.cap.transport, "cron_install", install)
    monkeypatch.setattr(guard.cap.transport, "cron_reload", reload)
    if fault is None:
        assert guard.withdraw(ingress) == "withdrawn"
        assert polls == 2 and not p.state.children and guard._has("withdraw.cron.confirmed")
    else:
        with pytest.raises((gate.AdmissionError, gate.AdmissionUncertain)):
            guard.withdraw(ingress)
        assert not guard._has("withdraw.cron.confirmed") and not guard._has("withdrawn")
    assert len(p.state.calls) == 2


def test_withdraw_after_cold_cron_adoption_before_first_term(window, monkeypatch):
    guard, p = window
    guard.hold()
    original = guard.cap._observe
    def interrupt(phase):
        if phase == "sender":
            raise InterruptedError
        return original(phase)
    monkeypatch.setattr(guard.cap, "_observe", interrupt)
    with pytest.raises(InterruptedError):
        guard.cap.stop()
    assert len(p.state.calls) == 1
    assert guard.query() == "held"
    assert guard.withdraw(lambda: None) == "withdrawn"
    assert p.state.cron == guard.original


def test_lost_ack_after_timer_disable_allows_only_exact_undo(window, monkeypatch):
    guard, p = window
    run = guard.cap.transport._run
    def disconnect(command):
        run(command)
        raise ConnectionError("lost acknowledgement")
    monkeypatch.setattr(guard.cap.transport, "_run", disconnect)
    with pytest.raises(ConnectionError):
        guard.hold()
    monkeypatch.setattr(guard.cap.transport, "_run", run)
    assert guard.query() == "partial"
    assert guard.withdraw(lambda: None) == "withdrawn"
    assert [command[1] for command in p.state.actions] == ["disable", "enable"]
    assert len(p.state.calls) == 2 and p.state.cron == guard.original


def test_unresolved_intent_cannot_reopen(window, monkeypatch):
    guard, p = window
    def uncertain(command):
        raise TimeoutError
    monkeypatch.setattr(guard.cap.transport, "_run", uncertain)
    with pytest.raises(TimeoutError):
        guard.hold()
    with pytest.raises(gate.AdmissionError, match="unresolved"):
        guard.withdraw(lambda: None)
    assert len(p.state.calls) == 1 and p.state.cron == guard.cap.after and not guard._has("withdraw")


@pytest.mark.parametrize("fault", ["ingress", "cron", "children", "boot", "deadline", "restart"])
def test_unknown_or_unsuitable_state_does_not_reopen(window, fault, monkeypatch):
    guard, p = window
    guard.hold()
    def ingress():
        if fault == "ingress":
            raise gate.AdmissionError("ingress unverified")
    if fault == "cron":
        p.state.cron += b"# external change\n"
    elif fault == "children":
        p.state.children = [{"pid": 10}]
    elif fault == "boot":
        monkeypatch.setattr(guard.cap.transport, "host_boot", lambda: "another-boot")
    elif fault == "deadline":
        monkeypatch.setattr(time, "time_ns", lambda: next(iter(guard.p["timers"].values()))["next_us"] * 1000)
    elif fault == "restart":
        p.state.rows["sender"]["RestartCount"] += 1
    count = len(p.state.actions), len(p.state.calls)
    with pytest.raises(gate.AdmissionError):
        guard.withdraw(ingress)
    assert count == (len(p.state.actions), len(p.state.calls))
    if fault == "boot":
        monkeypatch.setattr(guard.cap.transport, "host_boot", lambda: guard.cap.plan["host_boot_id"])


def test_written_original_without_reload_has_no_success_receipt(window, monkeypatch):
    guard, p = window
    guard.hold()
    p.state.reload_ok = False
    monkeypatch.setattr(legacy, "CRON_RELOAD_SECONDS", 0)
    with pytest.raises(gate.AdmissionUncertain, match="reload unconfirmed"):
        guard.withdraw(lambda: None)
    assert p.state.cron == guard.original
    assert not guard._has("withdrawn") and guard.query() == "partial"


def test_original_restart_policies_and_cron_inventory_strict():
    with pytest.raises(gate.AdmissionError):
        control._policy({"Name": "always", "MaximumRetryCount": True})
    with pytest.raises(gate.AdmissionError):
        control._table(b"@reboot /unreviewed\n", b"@reboot /unreviewed\n", b"@reboot /unreviewed\n")
    with pytest.raises(gate.AdmissionError):
        control._table(b"PATH=/bin\n", b"# replaced\n", b"# replaced\n")


def test_native_timer_fingerprint_and_install_targets(tmp_path, monkeypatch):
    monkeypatch.setattr(legacy, "ROOT_UID", os.geteuid())
    unit = tmp_path / "test.timer"
    for body, ok in [(b"[Install]\nWantedBy=timers.target\n", True),
                     (b"[Install]\nWantedBy=timers.target\nAlso=other.timer\n", False)]:
        unit.write_bytes(body)
        if ok:
            control._unit_file(unit, hashlib.sha256(body).hexdigest(), timer=True)
        else:
            with pytest.raises(gate.AdmissionError, match="installation targets"):
                control._unit_file(unit, hashlib.sha256(body).hexdigest(), timer=True)


@pytest.mark.parametrize("drift", ["", "unexpected-activation", "overdue", "service-busy", "boot-timer",
                                  "249-clear", "249-idle", "249-refused", "unreviewed-reader", "missing-other-property", "service-source", "timer-success", "mixed-interface"])
def test_native_systemd_readback_constrains_activation_and_clock(drift, monkeypatch):
    name, svc = "sample-clock.timer", "sample-clock.service"
    rows = {}
    for unit in (name, svc):
        rows[unit] = dict(Id=unit, LoadState="loaded", ActiveState="inactive", SubState="dead",
                          UnitFileState="static", Job="", Transient="no", NeedDaemonReload="no",
                          FragmentPath="/etc/systemd/system/" + unit, DropInPaths="", OnSuccessOf="", OnFailureOf="",
                          RequiredBy="", RequisiteOf="", BoundBy="", WantedBy="", UpheldBy="")
    rows[name].update(ActiveState="active", SubState="waiting", UnitFileState="enabled", Triggers=svc,
                      Persistent="no", Unit=svc, WantedBy="timers.target", RequiredBy="", UpheldBy="",
                      BoundBy="", RequisiteOf="", TriggeredBy="")
    rows[svc].update(TriggeredBy=name, MainPID="0", ControlPID="0", Type="oneshot")
    if drift == "unexpected-activation":
        rows[name]["RequiredBy"] = "some-other.target"
    if drift == "service-busy":
        rows[svc]["MainPID"] = "7"
    if drift in {"249-clear", "249-idle", "249-refused", "unreviewed-reader", "missing-other-property"}:
        rows[name].pop("UpheldBy")
    if drift in {"249-clear", "249-idle", "249-refused", "unreviewed-reader", "missing-other-property", "mixed-interface"}:
        rows[svc].pop("UpheldBy")
    if drift == "249-idle":
        rows[name].update(ActiveState="inactive", SubState="dead", UnitFileState="disabled", WantedBy="")
        rows[svc]["TriggeredBy"] = ""
    if drift == "service-source":
        rows[svc]["OnFailureOf"] = "another.service"
    if drift == "timer-success":
        rows[name]["OnSuccessOf"] = "another.service"
    if drift == "missing-other-property":
        rows[name].pop("BoundBy")
    def run(argv):
        if argv[0] == "/usr/bin/busctl":
            assert argv[:6] == ["/usr/bin/busctl", "--system", "get-property", "org.freedesktop.systemd1",
                               "/org/freedesktop/systemd1/unit/sample_2dclock_2etimer", "org.freedesktop.systemd1.Timer"]
            if argv[-1] == "NextElapseUSecRealtime":
                return b"t 12\n" if drift != "overdue" else b"t 8\n"
            assert argv[-1] == "NextElapseUSecMonotonic"
            return b"t 0\n" if drift != "boot-timer" else b"t 10\n"
        assert argv[:4] == ["/usr/bin/systemctl", "--no-pager", "--all", "show"]
        values = rows[argv[4]]
        return "".join(f"{key}={values[key]}\n" for key in argv[5].removeprefix("--property=").split(",") if key in values).encode()
    obj = control.ProducerControl.__new__(control.ProducerControl)
    obj.cap = SimpleNamespace(transport=SimpleNamespace(_run=run))
    obj.p = {"systemctl": {"path": "/usr/bin/systemctl"}, "busctl": {"path": "/usr/bin/busctl"},
             "timers": {name: {"timer_sha256": "a" * 64, "service_sha256": "b" * 64, "persistent": False,
                               "next_us": 12}}}
    monkeypatch.setattr(control, "_unit_file", lambda *a, **k: None)
    if drift in {"249-clear", "249-idle", "249-refused", "missing-other-property"}:
        raw = control.Path(reader.__file__).read_bytes()
        obj.p["systemd_249"] = {"python": {"path": "/usr/bin/python3.10"}, "source_sha256": hashlib.sha256(raw).hexdigest()}
        monkeypatch.setattr(legacy, "_metadata", lambda binary: None)
        def capture(argv, *, input_bytes, deadline, max_bytes):
            assert argv == ["/usr/bin/python3.10", "-I", "-B", "-", "--timer-249", name,
                            rows[name]["ActiveState"], rows[name]["SubState"], rows[name]["WantedBy"]]
            assert input_bytes == raw and max_bytes == 64 and time.monotonic() < deadline <= time.monotonic() + 3
            return b"verified\n" if drift in {"249-clear", "249-idle"} else b""
        monkeypatch.setattr(legacy.bounded, "_capture", capture)
    if drift and drift not in {"249-clear", "249-idle"}:
        with pytest.raises(gate.AdmissionError):
            obj._timer(name)
    else:
        assert obj._timer(name) == {"active": drift != "249-idle", "enabled": drift != "249-idle"}


def test_same_bytes_installed_by_a_different_writer_cannot_be_overwritten(window):
    guard, state = window
    guard.hold()
    state.state.ngeneration += 1
    with pytest.raises(gate.AdmissionError, match="generation"):
        guard.withdraw(lambda: None)
    assert not guard._has("withdraw")


def test_health_and_every_other_job_are_removed_before_any_policy_or_timer_change(window, monkeypatch):
    guard, p = window
    original = guard.cap.transport._run
    def verify_cold(command):
        assert p.state.cron == guard.cap.after
        assert all(not line.strip() or line.lstrip().startswith((b"#", b"MAILTO="))
                   for line in p.state.cron.splitlines())
        assert guard._has("hold.cron.confirmed")
        return original(command)
    monkeypatch.setattr(guard.cap.transport, "_run", verify_cold)
    assert guard.hold() == "held"
    assert len(p.state.calls) == 1


@pytest.mark.parametrize("change", ["receipt", "generation", "staged", "withdrawal", "operation", "directory"])
def test_takeover_rejects_unowned_cold_evidence_before_any_mutation(window, change):
    guard, p = window
    guard.hold()
    ref = guard.cap.root / legacy.PRODUCER_HOLD
    if change == "receipt":
        data = gate._read(ref)
        gate._write(ref, {**data, "receipt_sha256": "0" * 64})
    elif change == "operation":
        gate._write(ref, {**gate._read(ref), "operation_id": "0" * 64})
    elif change == "directory":
        gate._write(ref, {**gate._read(ref), "legacy_directory": guard.directory})
    elif change == "generation":
        p.state.ngeneration += 1
    elif change == "staged":
        p.state.cron = guard.cap.before
    else:
        guard._mark("withdraw")
    with pytest.raises(gate.AdmissionError):
        guard.cap.stop()
    assert len(p.state.calls) == 1
    assert {path.name for path in guard.cap.root.iterdir()} == {legacy.PRODUCER_HOLD}


def test_uncertain_cold_reload_cannot_arm_health_or_issue_term(window, monkeypatch):
    guard, p = window
    p.state.reload_ok = False
    monkeypatch.setattr(legacy, "CRON_RELOAD_SECONDS", 0)
    with pytest.raises(gate.AdmissionUncertain):
        guard.hold()
    assert p.state.cron == guard.cap.after and len(p.state.calls) == 1
    assert guard.query() == "partial"
    with pytest.raises(gate.AdmissionUncertain):
        guard.withdraw(lambda: None)
    assert len(p.state.calls) == 1 and not p.state.actions

@pytest.mark.parametrize("drift", ["", "inactive", "inverse", "forward", "missing-section", "duplicate-section",
                                  "missing-trigger", "wrong-state", "long-line", "truncated", "future-manager", "service-failure-source",
                                  "unknown-bytes"])
def test_legacy_manager_dump_requires_complete_matching_graph(drift):
    name = "synthetic-clock.timer"
    active, substate, wanted = ("inactive", "dead", "") if drift == "inactive" else ("active", "waiting", "timers.target")
    header = "-> Unit " + name + ":\n"
    source = ("Manager: systemd 249 (249.11-0ubuntu3.21)\n" + header + "\tUnit Load State: loaded\n" +
              f"\tUnit Active State: {active}\n\tTimer State: {substate}\n\tNeed Daemon Reload: no\n\tTransient: no\n" +
              f"\tFragment Path: /etc/systemd/system/{name}\n\tUnit: synthetic-clock.service\n" +
              "\tTriggers: synthetic-clock.service (origin-implicit)\n")
    if wanted:
        source += "\tWantedBy: timers.target (destination-file)\n"
    source += ("-> Unit synthetic-clock.service:\n\tUnit Load State: loaded\n\tUnit Active State: inactive\n"
               f"\tNeed Daemon Reload: no\n\tTransient: no\n\tTriggeredBy: {name} (destination-implicit)\n"
               "\tFragment Path: /etc/systemd/system/synthetic-clock.service\n")
    if drift == "inverse":
        source += "\tUpheldBy: keeper.service (destination-file)\n"
    if drift == "forward":
        source += "-> Unit keeper.service:\n\tUpholds: synthetic-clock.timer (origin-file)\n"
    if drift == "missing-section":
        source = source.replace(header, "-> Unit other.timer:\n")
    if drift == "duplicate-section":
        source += header
    if drift == "missing-trigger":
        source = source.replace("\tTriggers:", "\tDescription:")
    if drift == "wrong-state":
        source = source.replace("Timer State: waiting", "Timer State: dead")
    if drift == "long-line":
        source += "a" * 65536 + "\n"
    if drift == "truncated":
        source = source.rstrip("\n")
    if drift == "service-failure-source":
        source += "\tOnFailureOf: other.service (destination-file)\n"
    if drift == "future-manager":
        source = source.replace("systemd 249 ", "systemd 250 ")
    raw = source.encode()
    size = len(raw) + (drift == "unknown-bytes")
    if drift in {"", "inactive"}:
        reader._verify_dump(io.BytesIO(raw), size, name, active, substate, wanted)
    else:
        with pytest.raises(ValueError):
            reader._verify_dump(io.BytesIO(raw), size, name, active, substate, wanted)

@pytest.mark.parametrize("drift", ["", "peer", "unavailable", "denied-ref", "too-big", "absent-interface",
                                  "published-property", "duplicate-property", "alias", "mutable", "unlinked",
                                  "owner", "raced", "wrong-input"])
def test_old_manager_uses_private_connection_and_valid_snapshot(drift, monkeypatch):
    unit = "sample.timer"
    props = ("Names", "WantedBy", "RequiredBy", "RequisiteOf", "BoundBy", "Triggers", "TriggeredBy", "OnSuccessOf", "OnFailureOf")
    refs, closed, reads = [], [], []
    fd = os.memfd_create("synthetic", os.MFD_ALLOW_SEALING)
    try:
        os.write(fd, b"synthetic")
        os.lseek(fd, 0, os.SEEK_SET)
        if drift != "mutable":
            seals = reader.fcntl.F_SEAL_WRITE | reader.fcntl.F_SEAL_GROW | reader.fcntl.F_SEAL_SHRINK
            reader.fcntl.fcntl(fd, reader.fcntl.F_ADD_SEALS, seals)
        def stat_fd(stream):
            reads.append(stream)
            return SimpleNamespace(st_mode=0o100600, st_uid=int(drift == "owner"), st_nlink=int(drift == "unlinked"),
                                   st_size=9, st_mtime_ns=int(drift == "raced" and len(reads) > 1), st_ctime_ns=10)
        def call(owner, path, interface, method, signature, arguments, timeout):
            assert timeout == 1
            if method in {"GetNameOwner", "GetConnectionUnixProcessID"}:
                assert owner == interface == "org.freedesktop.DBus"
                return ":1.12" if method == "GetNameOwner" else (99 if drift == "peer" else 1)
            assert owner == ":1.12"
            if method == "RefUnit":
                if drift == "denied-ref":
                    raise PermissionError()
                refs.append(arguments[0])
            elif method == "GetUnit":
                assert arguments[0] in refs
                return "/sample/" + arguments[0].split(".")[1]
            elif method == "Get":
                return [unit, "alias.timer"] if drift == "alias" else [unit if path.endswith("/timer") else "sample.service"]
            elif method == "Introspect":
                xml = ElementTree.Element("node")
                root = ElementTree.SubElement(xml, "interface", name="omitted" if drift == "absent-interface"
                                              else "org.freedesktop.systemd1.Unit")
                extra = {"published-property": ["UpheldBy"], "duplicate-property": ["Names"]}.get(drift, [])
                for prop in [*props, *extra]:
                    ElementTree.SubElement(root, "property", name=prop, type="as", access="read")
                return " " * 131073 if drift == "too-big" else ElementTree.tostring(xml, encoding="unicode")
            else:
                assert method == "DumpByFileDescriptor" and refs == ["sample.timer", "sample.service"]
                return SimpleNamespace(take=lambda: os.dup(fd))
        def connect(address):
            assert address == "unix:path=/run/dbus/system_bus_socket"
            if drift == "unavailable":
                raise ConnectionError()
            return SimpleNamespace(call_blocking=call, close=lambda: closed.append(True))
        def verify(stream, size, name, active, substate, wanted):
            assert (stream.read(), size, name, active, substate, wanted) == (b"synthetic", 9, unit,
                                                                          "active", "waiting", "timers.target")
        monkeypatch.setitem(sys.modules, "dbus", SimpleNamespace(bus=SimpleNamespace(BusConnection=connect)))
        monkeypatch.setattr(reader, "_verify_dump", verify)
        monkeypatch.setattr(reader.os, "fstat", stat_fd)
        args = (unit, "active", "waiting", "unknown" if drift == "wrong-input" else "timers.target")
        if drift:
            with pytest.raises((ValueError, OSError)):
                reader._verify_249_timer(*args)
        else:
            reader._verify_249_timer(*args)
        assert bool(closed) == (drift not in {"wrong-input", "unavailable"})
    finally:
        os.close(fd)


@pytest.mark.parametrize("drift", ["", "wrong-runtime", "changed-source"])
def test_legacy_reader_plan_binds_interpreter_and_exact_stdin(open_window, drift):
    source = control.Path(reader.__file__).read_bytes()
    plan = {"python": {"path": "/usr/bin/python3.10" if drift != "wrong-runtime" else "/tmp/python"},
            "source_sha256": hashlib.sha256(source).hexdigest() if drift != "changed-source" else "0" * 64}
    if drift:
        with pytest.raises(gate.AdmissionError), open_window(plan):
            pass
    else:
        with open_window(plan) as (guard, _):
            guard._check()
            assert control._reader_source(plan) == source


@pytest.mark.parametrize("mode", ["clear", "failed", "invalid"])
def test_reader_reports_only_the_verdict(mode, monkeypatch, capsys):
    def verify(*_args):
        if mode == "failed":
            raise ValueError("private unit content")
    monkeypatch.setattr(reader, "_verify_249_timer", verify)
    args = ["--timer-249", "sample.timer", "active", "waiting", "timers.target"] if mode != "invalid" else []
    assert reader.main(args) == (0 if mode == "clear" else 1)
    capture = capsys.readouterr()
    assert capture.err == "" and capture.out == ("verified\n" if mode == "clear" else "")
