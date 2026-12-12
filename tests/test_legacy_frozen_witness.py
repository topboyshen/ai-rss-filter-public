import contextlib
import hashlib
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from scripts import legacy_frozen_witness as witness
from scripts import production_legacy_takeover as legacy
from services import admission_fence as gate

pytestmark = pytest.mark.skipif(sys.platform != "linux" or not hasattr(os, "pidfd_open"),
                                reason="requires Linux pidfd and procfs")


@contextlib.contextmanager
def _stopped_child():
    code = "import os,signal; os.kill(os.getpid(),signal.SIGSTOP); os.kill(os.getpid(),signal.SIGSTOP)"
    child = subprocess.Popen([sys.executable, "-I", "-c", code], stdin=subprocess.DEVNULL)
    try:
        assert os.WIFSTOPPED(os.waitpid(child.pid, os.WUNTRACED)[1])
        yield child
    finally:
        child.kill()
        child.wait(timeout=3)


def _binding():
    plan = {"operation_id": "a" * 64, "handover": {"generation": "b" * 64, "supervisor": {}},
            "host_boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "not_before": int(time.time()) - 30, "expires_at": int(time.time()) + 30,
            "containers": {role: {"user": str(os.geteuid())} for role in legacy.ROLES},
            "docker": {"path": "/usr/bin/docker"}}
    request = {"plan_sha256": gate._hash(plan), "operation_id": plan["operation_id"], "phase": "prepare",
               "generation": plan["handover"]["generation"], "challenge": "c" * 64}
    return plan, request


def test_kernel_freeze_witness_detects_resume_and_refreeze(monkeypatch):
    plan, request = _binding()
    monkeypatch.setattr(legacy, "ROOT_UID", os.geteuid())
    monkeypatch.setattr(legacy, "_approved_observer", lambda *args: None)
    monkeypatch.setattr(legacy, "_bound", lambda *args, **kwargs: None)
    with _stopped_child() as child:
        proc = Path("/proc") / str(child.pid)
        with (proc / "exe").open("rb") as exe:
            monkeypatch.setattr(legacy.custody.idle, "BINARY_SHA256", hashlib.file_digest(exe, "sha256").hexdigest())

        def sender(self, bound_plan):
            assert bound_plan is plan
            return {"process": legacy._process(child.pid), "threads": legacy._frozen_threads(child.pid), "workers": 16}

        monkeypatch.setattr(legacy.NativeTransport, "_sender", sender)
        first = witness.kernel_observation(plan, request)
        assert witness.kernel_observation(plan, request) == first
        assert first["scope"] == "kernel_threads_stopped" and "snapshots" not in first and "counters" not in first
        assert first["request_sha256"] == gate._hash(request)
        child.send_signal(signal.SIGCONT)
        assert os.WIFSTOPPED(os.waitpid(child.pid, os.WUNTRACED)[1])
        second = witness.kernel_observation(plan, request)
        assert second["sender"] == first["sender"]
        assert second["scheduling_epoch_sha256"] != first["scheduling_epoch_sha256"]


@pytest.mark.parametrize("alter", ["phase", "operation_id", "generation", "plan_sha256", "challenge", "unknown"])
def test_wrong_challenge_never_reads_a_process(alter, monkeypatch):
    plan, request = _binding()
    request[alter] = "different"
    monkeypatch.setattr(legacy.NativeTransport, "host_boot", lambda _: pytest.fail("unbound request"))
    with pytest.raises(gate.AdmissionError, match="challenge"):
        witness.kernel_observation(plan, request)


def test_unreviewed_operation_is_denied_before_docker(monkeypatch):
    plan, request = _binding()
    monkeypatch.setattr(legacy, "ROOT_UID", os.geteuid())
    def deny(*args):
        raise gate.AdmissionError("independent approval missing")
    monkeypatch.setattr(legacy, "_approved_observer", deny)
    monkeypatch.setattr(legacy.NativeTransport, "_sender", lambda *args: pytest.fail("unreviewed target"))
    with pytest.raises(gate.AdmissionError, match="approval"):
        witness.kernel_observation(plan, request)


@pytest.mark.parametrize("fault", ["stable", "refrozen", "unconfirmed", "between", "active", "changed"])
def test_handover_requires_both_witnesses_and_binds_local_evidence(tmp_path, monkeypatch, fault):
    from scripts import legacy_source_observer as source
    from tests.test_production_legacy_takeover import container

    plan, _ = _binding()
    rows = [container(i, role) for i, role in enumerate(("api", "worker"), 1)]
    for row in rows:
        row["Mounts"] = [{"Type": "bind", "Source": str(tmp_path), "RW": True, "Destination": "/app/data"}]
        row["Config"]["Env"] = ["MINIFLUX_WEBHOOK_SECRET=fixture"]
    plan["containers"].update({role: legacy.container_identity(row)
                               for role, row in zip(("api", "worker"), rows, strict=True)})
    plan["handover"]["spool"] = str(tmp_path / "webhook_spool")
    native = legacy.NativeTransport()
    monkeypatch.setattr(legacy, "_approved_observer", lambda *args: None)
    monkeypatch.setattr(native, "inspect", lambda _, identifier: next(row for row in rows if row["Id"] == identifier))
    seen = []
    def kernel(bound, request):
        assert bound is plan and request["plan_sha256"] == gate._hash(plan)
        ran = (fault == "refrozen" and bool(seen)) or (fault == "between" and request["phase"] == "preflight")
        record = {"scope": "kernel_threads_stopped", "sender": {"threads": []}, "request_sha256": gate._hash(request),
                  "scheduling_epoch_sha256": gate._hash(2 if ran else 1)}
        seen.append(record)
        return record
    monkeypatch.setattr(witness, "kernel_observation", kernel)
    def observe(actual, request, frozen):
        assert actual is plan and frozen is seen[-1]
        gate._require(fault != "active", "source active")
        return gate._hash(4 if fault == "changed" and request["phase"] == "sender" else 3)
    monkeypatch.setattr(source, "require_idle", observe)
    expected = {"threads": [], "application_sha256": gate._hash(3)}
    def confirm(bound, phase, _process, key, sender):
        assert (bound, key, sender) == (plan, b"fixture", expected)
        gate._require(fault != "unconfirmed", "source custody incomplete")
        return "inventory", "app-evidence"
    monkeypatch.setattr(legacy.custody, "confirm", confirm)
    if fault in {"stable", "between", "changed"}:
        result = native.handover(plan, "prepare")
        stamp = seen[0]
        assert result == (gate._hash(["inventory", expected, stamp["scheduling_epoch_sha256"]]),
                          gate._hash(["app-evidence", stamp]))
        assert len(seen) == 2 and seen[0] == seen[1]
        for phase in ("preflight", "sender"):
            if (fault, phase) in {("between", "preflight"), ("changed", "sender")}:
                with pytest.raises(gate.AdmissionError, match="since preparation"):
                    native.handover(plan, phase)
                break
            assert native.handover(plan, phase)[0] == "inventory"
    else:
        with pytest.raises(gate.AdmissionError, match="scheduled|source custody|source active"):
            native.handover(plan, "prepare")
