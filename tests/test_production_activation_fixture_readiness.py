"""Only completed, identity-bound fixture startup probes may be classified."""
from copy import deepcopy
import hashlib
import json
import stat
import time

import pytest

from scripts import production_host_ingress_native as host
from scripts import verify_production_activation_native as native
from scripts import verify_miniflux_pause_native as common
from services import admission_fence as gate
from production_readiness_support import (
    changed_row,
    check_http_probe,
    damage_evidence,
    fail_sync_at,
    malformed_marker,
    private_evidence_mode as private_evidence_mode,
    readiness_rig,
    records,
)


@pytest.fixture(params=["activation", "host_loopback"])
def rig(tmp_path, monkeypatch, request, private_evidence_mode):
    from scripts.production_sender_bootstrap_native import HostLoopbackHarness
    cls = native.ActivationHarness if request.param == "activation" else HostLoopbackHarness
    return readiness_rig(tmp_path, monkeypatch, "fixture", cls)


@pytest.mark.parametrize("status,reason,expected", [
    ("ready", "http200", True), ("not_ready", "http503", False), ("not_ready", "econnrefused", False)])
def test_fixed_fixture_probe_classifies_only_after_identity_and_durable_receipt(rig, status, reason, expected):
    rig.results = [(status, reason)]
    assert rig.harness.fixture_ready() is expected
    assert not rig.harness.private_host_context.commands.uncertain_mutation
    actual, = records(rig)
    assert actual["status"] == status and actual["reason"] == reason
    assert actual["transport_returncode"] == 0
    probes = [(args, kw) for args, kw in rig.calls if args[0] == "exec"]
    assert len(probes) == 1
    args, kwargs = probes[0]
    assert args == ["exec", "-i", rig.rows["fixture"]["Id"], "python", "-B", "-c", native.FIXTURE_READINESS_PROBE]
    assert 0 < kwargs["timeout"] <= 15
    payload = json.loads(kwargs["input"])
    assert set(payload) == {"nonce", "fixture_ip"} and payload["fixture_ip"] == "172.20.0.2"
    assert len(payload["nonce"]) == 64 and int(payload["nonce"], 16) >= 0
    assert [a for a, _ in rig.calls].count(["inspect", rig.rows["fixture"]["Id"]]) == 2
    original = rig.harness.output / f"command-{rig.probe_sequence:04d}.json"
    receipt = original.with_suffix(".result.json")
    saved = common.read_command_result(original, rig.probe_sequence, json.loads(receipt.read_bytes()))
    assert saved["returncode"] == 0
    assert actual["command_original_sha256"] == hashlib.sha256(original.read_bytes()).hexdigest()
    assert actual["nonce_sha256"] == hashlib.sha256(payload["nonce"].encode()).hexdigest()
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in (original, receipt))
    assert rig.harness.fixture_readiness_counts == {"ready": int(expected), "not_ready": int(not expected)}


def test_not_ready_then_ready_does_not_pollute_sticky_uncertainty(rig):
    rig.results = [("not_ready", "econnrefused"), ("ready", "http200")]
    assert rig.harness.wait(rig.harness.fixture_ready, readiness=True) is True
    assert [r["status"] for r in records(rig)] == ["not_ready", "ready"]
    assert len({r["nonce_sha256"] for r in records(rig)}) == 2
    assert not rig.harness.private_host_context.commands.uncertain_mutation


@pytest.mark.parametrize("outcome", [("ready", "http200"), ("not_ready", "econnrefused")])
def test_confirmed_probe_never_clears_existing_sticky_uncertainty(rig, outcome):
    rig.harness.private_host_context.commands.uncertain_mutation = True
    rig.results = [outcome]
    assert rig.harness.fixture_ready() is (outcome[0] == "ready")
    assert rig.harness.private_host_context.commands.uncertain_mutation is True


@pytest.mark.parametrize("outcome", [("unknown", "unknown"), ("ready", "econnrefused"),
    ("not_ready", "http200"), ("not_ready", "http200_empty"), ("not_ready", "timeout"),
    ("not_ready", "dns"), ("not_ready", "permission")])
def test_unknown_or_inconsistent_completion_still_blocks(rig, outcome):
    rig.results = [outcome]
    with pytest.raises((gate.AdmissionError, ValueError)):
        rig.harness.fixture_ready()
    assert rig.harness.private_host_context.commands.uncertain_mutation
    assert not records(rig)


@pytest.mark.parametrize("outer_rc", [1, 2, 124, None, True])
def test_outer_transport_status_is_not_the_probe_status(rig, outer_rc):
    rig.outer_rc = outer_rc
    with pytest.raises((gate.AdmissionError, ValueError)):
        rig.harness.fixture_ready()
    assert rig.harness.private_host_context.commands.uncertain_mutation and not records(rig)


@pytest.mark.parametrize("outcome", ["timeout", OSError("synthetic transport denied")])
def test_transport_failure_is_unknown_and_not_retried(rig, outcome):
    rig.results = [outcome]
    with pytest.raises((gate.AdmissionError, ValueError, OSError)):
        rig.harness.fixture_ready()
    assert rig.harness.private_host_context.commands.uncertain_mutation
    assert len([a for a, _ in rig.calls if a[0] == "exec"]) == 1 and not records(rig)


@pytest.mark.parametrize("fault", ["nonce", "schema", "probe", "extra", "missing", "not_json", "too_large",
                                    "duplicate", "whitespace", "trailing"])
def test_marker_requires_exact_fresh_bounded_encoding(rig, fault):
    rig.marker_change = lambda marker: malformed_marker(rig.role, fault, marker)
    with pytest.raises((gate.AdmissionError, ValueError)):
        rig.harness.fixture_ready()
    assert rig.harness.private_host_context.commands.uncertain_mutation and not records(rig)


@pytest.mark.parametrize("path,value", [
    ("Id", "d" * 64), ("Name", "/wrong-owned-role"), ("Image", "sha256:" + "d" * 64),
    ("Created", "2026-10-30T00:00:02Z"), ("HostConfig.NetworkMode", "host"),
    ("HostConfig.Memory", 384 * 1024**2), ("HostConfig.MemorySwap", -1), ("HostConfig.PidsLimit", 512),
    ("HostConfig.PortBindings", {"8080/tcp": [{"HostPort": "8080"}]}), ("HostConfig.Privileged", True),
    ("State.Running", False), ("State.Pid", 0), ("State.Pid", True), ("State.StartedAt", ""),
    ("State.Dead", True), ("State.Restarting", True), ("State.OOMKilled", True), ("RestartCount", True)])
def test_owned_identity_and_unchanged_resource_limits_are_required(rig, path, value):
    rig.inspect_rows["fixture"] = [changed_row(rig.rows["fixture"], path, value)]
    with pytest.raises((gate.AdmissionError, ValueError)):
        rig.harness.fixture_ready()
    assert rig.harness.private_host_context.commands.uncertain_mutation
    assert not any(a[0] == "exec" for a, _ in rig.calls) and not records(rig)


@pytest.mark.parametrize("path,value", [("Id", "e" * 64), ("RestartCount", 1),
    ("State.Pid", 12347), ("State.StartedAt", "2026-10-30T00:00:03Z"),
    ("NetworkSettings.Networks.synthetic-network.IPAddress", "172.20.0.7")])
def test_restart_or_identity_change_during_probe_still_blocks(rig, path, value):
    rig.inspect_rows["fixture"] = [deepcopy(rig.rows["fixture"]), changed_row(rig.rows["fixture"], path, value)]
    with pytest.raises((gate.AdmissionError, ValueError)):
        rig.harness.fixture_ready()
    assert rig.harness.private_host_context.commands.uncertain_mutation
    assert len([a for a, _ in rig.calls if a[0] == "exec"]) == 1 and not records(rig)


@pytest.mark.parametrize("fault", ["owner", "extra_network", "network_id", "loopback", "unspecified", "multicast", "hostname", "ipv6"])
def test_fixed_owned_network_and_address_cannot_be_broadened(rig, fault):
    row = deepcopy(rig.rows["fixture"])
    networks = row["NetworkSettings"]["Networks"]
    if fault == "owner":
        row["Config"]["Labels"][common.LABEL] = "wrong-owner"
    elif fault == "extra_network":
        networks["other-network"] = deepcopy(networks[rig.harness.network])
    elif fault == "network_id":
        networks[rig.harness.network]["NetworkID"] = "f" * 64
    else:
        networks[rig.harness.network]["IPAddress"] = {"loopback": "127.0.0.1", "unspecified": "0.0.0.0",
            "multicast": "224.0.0.1", "hostname": "fixture", "ipv6": "::1"}[fault]
    rig.inspect_rows["fixture"] = [row]
    with pytest.raises((gate.AdmissionError, ValueError)):
        rig.harness.fixture_ready()
    assert rig.harness.private_host_context.commands.uncertain_mutation
    assert not any(a[0] == "exec" for a, _ in rig.calls) and not records(rig)


@pytest.mark.parametrize("fault", ["raw", "same_length", "receipt", "receipt_missing"])
def test_real_original_and_receipt_must_remain_bound(rig, monkeypatch, fault):
    damage_evidence(rig, monkeypatch, fault)
    with pytest.raises((gate.AdmissionError, host.ProofError, OSError)):
        rig.harness.fixture_ready()
    assert rig.harness.private_host_context.commands.uncertain_mutation and not records(rig)


@pytest.mark.parametrize("point", ["raw_sync", "receipt_sync", "readiness_sync"])
def test_no_classification_before_all_evidence_is_durable(rig, monkeypatch, point):
    fail_sync_at(rig, monkeypatch, point)
    with pytest.raises(OSError, match="sync refused"):
        rig.harness.fixture_ready()
    assert rig.harness.private_host_context.commands.uncertain_mutation
    assert not hasattr(rig.harness, "fixture_readiness_counts")


def test_existing_phase_and_active_deadlines_still_bound_every_command(rig):
    rig.harness.phase_deadline = time.monotonic() + 0.75
    rig.results = [("not_ready", "econnrefused")]
    assert rig.harness.fixture_ready() is False
    assert all(0 < kw["timeout"] <= 0.75 for _, kw in rig.calls)


def test_default_fixture_ready_keeps_generic_http_contract(rig, monkeypatch):
    rig.harness.private_host_context = None
    calls = []
    monkeypatch.setattr(rig.harness, "http", lambda *args, **kwargs: calls.append((args, kwargs)) or {"status": "ready"})
    assert rig.harness.fixture_ready() == {"status": "ready"}
    assert calls == [(("fixture", "/health"), {})] and not rig.calls and not records(rig)


def test_generic_http_failure_stays_blocking_instead_of_clearing_old_evidence(rig):
    with pytest.raises(RuntimeError, match="failed rc=1"):
        rig.harness.http("fixture", "/health")
    assert rig.harness.private_host_context.commands.uncertain_mutation
    assert not records(rig)


def test_prepare_dispatches_through_fixed_fixture_readiness_hook(rig, monkeypatch):
    h = rig.harness
    h.repo, h.image_id = h.output, "sha256:" + "c" * 64
    image = {"Id": h.image_id, "Architecture": "amd64", "Os": "linux", "RepoDigests": []}
    def command(args, **kwargs):
        if args[0] == "info":
            return json.dumps({"Architecture": "x86_64"})
        if args[:2] == ["image", "inspect"]:
            return json.dumps([image])
        assert args[:2] == ["volume", "create"]
        return "synthetic-owned-volume"
    monkeypatch.setattr(h, "command", command)
    monkeypatch.setattr(h, "prepare_network", lambda: None)
    monkeypatch.setattr(h, "launch", lambda *a, **k: None)
    monkeypatch.setattr(h, "postgres_ready", lambda: True)
    monkeypatch.setattr(common, "native_host", lambda info: None)
    monkeypatch.setattr(common, "image_checks", lambda *a: None)
    outcomes, calls = iter([False, True]), []
    def ready():
        calls.append("fixed-fixture")
        return next(outcomes)
    monkeypatch.setattr(h, "fixture_ready", ready)
    monkeypatch.setattr(h, "http", lambda *a, **k: pytest.fail("generic HTTP cannot classify fixture readiness"))
    h.prepare()
    assert calls == ["fixed-fixture", "fixed-fixture"]


def test_real_probe_program_with_isolated_mock_transport_and_no_raw_leaks():
    known = {"ready": ("ready", "http200"), "503": ("not_ready", "http503"),
             "refused": ("not_ready", "econnrefused"), "refused_oserror": ("not_ready", "econnrefused")}
    unknown = ["empty", "false", "wrong", "extra", "whitespace", "duplicate", "oversize", "invalid_utf8",
               "body_timeout", "float_errno", "refused_text", "dns", "permission", "reset", "timeout",
               "timeout_direct", "401", "302"]
    cases = known | {name: ("unknown", "unknown") for name in unknown}
    check_http_probe("fixture", native.FIXTURE_READINESS_PROBE, cases)
