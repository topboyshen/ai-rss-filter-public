"""Fixed sender readiness contracts; all transports here are synthetic and local."""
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


pytestmark = pytest.mark.usefixtures("private_evidence_mode")


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return readiness_rig(tmp_path, monkeypatch, "sender")


@pytest.mark.parametrize("status,reason,expected", [
    ("ready", "http200", True), ("not_ready", "http200_empty", False),
    ("not_ready", "http200_falsey", False),
    ("not_ready", "http503", False), ("not_ready", "econnrefused", False)])
def test_only_fixed_confirmed_marker_classifies_readiness(rig, status, reason, expected):
    rig.results = [(status, reason)]
    assert rig.harness.sender_ready() is expected
    assert not rig.harness.private_host_context.commands.uncertain_mutation
    actual, = records(rig)
    assert actual["status"] == status and actual["reason"] == reason
    assert actual["transport_returncode"] == 0
    commands = [args for args, _ in rig.calls]
    probes = [(args, kw) for args, kw in rig.calls if args[0] == "exec"]
    assert len(probes) == 1
    args, kwargs = probes[0]
    assert args == ["exec", "-i", rig.rows["fixture"]["Id"], "python", "-B", "-c", native.SENDER_READINESS_PROBE]
    assert 0 < kwargs["timeout"] <= 15
    payload = json.loads(kwargs["input"])
    assert set(payload) == {"nonce", "auth", "sender_ip"} and payload["auth"] == rig.harness.auth
    assert payload["sender_ip"] == "172.20.0.3"
    assert len(payload["nonce"]) == 64 and int(payload["nonce"], 16) >= 0
    for row in rig.rows.values():
        assert commands.count(["inspect", row["Id"]]) == 2
    assert actual["nonce_sha256"] == hashlib.sha256(payload["nonce"].encode()).hexdigest()
    original = rig.harness.output / f"command-{rig.probe_sequence:04d}.json"
    receipt = original.with_suffix(".result.json")
    saved = common.read_command_result(original, rig.probe_sequence, json.loads(receipt.read_bytes()))
    assert saved["returncode"] == 0
    assert actual["command_original_sha256"] == hashlib.sha256(original.read_bytes()).hexdigest()
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in (original, receipt))
    assert rig.harness.sender_readiness_counts == {"ready": int(expected), "not_ready": int(not expected)}
    assert rig.harness.auth not in json.dumps(actual)


def test_known_not_ready_then_ready_keeps_fresh_receipts_without_sticky(rig):
    rig.results = [("not_ready", "econnrefused"), ("ready", "http200")]
    assert rig.harness.sender_ready() is False
    assert rig.harness.sender_ready() is True
    assert [r["status"] for r in records(rig)] == ["not_ready", "ready"]
    assert len({r["nonce_sha256"] for r in records(rig)}) == 2
    assert rig.harness.sender_readiness_counts == {"ready": 1, "not_ready": 1}
    assert not rig.harness.private_host_context.commands.uncertain_mutation


@pytest.mark.parametrize("status,reason", [("ready", "http200"), ("not_ready", "econnrefused")])
def test_classification_never_clears_prior_uncertainty(rig, status, reason):
    rig.harness.private_host_context.commands.uncertain_mutation = True
    rig.results = [(status, reason)]
    assert rig.harness.sender_ready() is (status == "ready")
    assert rig.harness.private_host_context.commands.uncertain_mutation is True


@pytest.mark.parametrize("outcome", [("unknown", "unknown"), ("ready", "econnrefused"),
                                    ("not_ready", "http200"), ("not_ready", "timeout"),
                                    ("not_ready", "dns"), ("not_ready", "permission")])
def test_unknown_or_inconsistent_marker_remains_sticky(rig, outcome):
    rig.results = [outcome]
    with pytest.raises((gate.AdmissionError, ValueError)):
        rig.harness.sender_ready()
    assert rig.harness.private_host_context.commands.uncertain_mutation
    assert not records(rig)


@pytest.mark.parametrize("outer_rc", [1, 2, 124, None, True])
def test_outer_transport_nonzero_cannot_masquerade_as_confirmed_readiness(rig, outer_rc):
    rig.outer_rc = outer_rc
    with pytest.raises((gate.AdmissionError, ValueError)):
        rig.harness.sender_ready()
    assert rig.harness.private_host_context.commands.uncertain_mutation
    assert not records(rig)


@pytest.mark.parametrize("outcome", ["timeout", OSError("synthetic transport denied")])
def test_outer_transport_failure_preserves_unknown_and_never_retries(rig, outcome):
    rig.results = [outcome]
    with pytest.raises((gate.AdmissionError, ValueError, OSError)) as caught:
        rig.harness.sender_ready()
    if isinstance(outcome, BaseException):
        assert caught.value is outcome
    assert rig.harness.private_host_context.commands.uncertain_mutation
    assert len([args for args, _ in rig.calls if args[0] == "exec"]) == 1
    assert not records(rig)


@pytest.mark.parametrize("fault", ["nonce", "schema", "probe", "extra", "missing", "not_json", "too_large",
                                    "list", "duplicate", "whitespace", "trailing"])
def test_marker_must_be_fresh_canonical_complete_and_bounded(rig, fault):
    rig.marker_change = lambda marker: malformed_marker(rig.role, fault, marker)
    with pytest.raises((gate.AdmissionError, ValueError)):
        rig.harness.sender_ready()
    assert rig.harness.private_host_context.commands.uncertain_mutation
    assert not records(rig)


@pytest.mark.parametrize("role", ["fixture", "sender"])
@pytest.mark.parametrize("path,value", [
    ("Id", "d" * 64), ("Name", "/wrong-owned-role"), ("Image", "sha256:" + "d" * 64),
    ("Created", "2026-10-30T00:00:02Z"), ("owner", "wrong-owner"),
    ("HostConfig.NetworkMode", "host"), ("HostConfig.Memory", 384 * 1024**2),
    ("HostConfig.MemorySwap", -1), ("HostConfig.PidsLimit", 512),
    ("HostConfig.PortBindings", {"8080/tcp": [{"HostPort": "8080"}]}),
    ("HostConfig.Privileged", True), ("State.Running", False), ("State.Pid", 0),
    ("State.Pid", True), ("State.StartedAt", ""), ("State.Dead", True),
    ("State.Restarting", True), ("State.OOMKilled", True), ("RestartCount", True)])
def test_both_probe_client_and_sender_must_have_bound_owned_identity(rig, role, path, value):
    changed = changed_row(rig.rows[role], path, value)
    rig.inspect_rows[role] = [changed]
    with pytest.raises((gate.AdmissionError, ValueError)):
        rig.harness.sender_ready()
    assert rig.harness.private_host_context.commands.uncertain_mutation
    assert not any(args[0] == "exec" for args, _ in rig.calls)
    assert not records(rig)


@pytest.mark.parametrize("role", ["fixture", "sender"])
@pytest.mark.parametrize("path,value", [("Id", "e" * 64), ("RestartCount", 1),
                                       ("State.Pid", 12347), ("State.StartedAt", "2026-10-30T00:00:03Z")])
def test_post_probe_restart_or_identity_drift_is_not_ready_confirmation(rig, role, path, value):
    changed = changed_row(rig.rows[role], path, value)
    rig.inspect_rows[role] = [deepcopy(rig.rows[role]), changed]
    with pytest.raises((gate.AdmissionError, ValueError)):
        rig.harness.sender_ready()
    assert rig.harness.private_host_context.commands.uncertain_mutation
    assert len([args for args, _ in rig.calls if args[0] == "exec"]) == 1
    assert not records(rig)


@pytest.mark.parametrize("role", ["fixture", "sender"])
@pytest.mark.parametrize("fault", ["extra_network", "network_id", "loopback", "unspecified", "multicast", "hostname", "ipv6"])
def test_network_identity_never_broadens_fixed_sender_target(rig, role, fault):
    changed = deepcopy(rig.rows[role])
    networks = changed["NetworkSettings"]["Networks"]
    if fault == "extra_network":
        networks["other-network"] = deepcopy(networks[rig.harness.network])
    elif fault == "network_id":
        networks[rig.harness.network]["NetworkID"] = "f" * 64
    else:
        networks[rig.harness.network]["IPAddress"] = {
            "loopback": "127.0.0.1", "unspecified": "0.0.0.0", "multicast": "224.0.0.1",
            "hostname": "sender", "ipv6": "::1"}[fault]
    rig.inspect_rows[role] = [changed]
    with pytest.raises((gate.AdmissionError, ValueError)):
        rig.harness.sender_ready()
    assert rig.harness.private_host_context.commands.uncertain_mutation
    assert not any(args[0] == "exec" for args, _ in rig.calls)
    assert not records(rig)


@pytest.mark.parametrize("role", ["fixture", "sender"])
def test_probe_window_ip_change_is_rejected(rig, role):
    changed = deepcopy(rig.rows[role])
    changed["NetworkSettings"]["Networks"][rig.harness.network]["IPAddress"] = "172.20.0.7"
    rig.inspect_rows[role] = [deepcopy(rig.rows[role]), changed]
    with pytest.raises(gate.AdmissionError, match="identity changed"):
        rig.harness.sender_ready()
    assert rig.harness.private_host_context.commands.uncertain_mutation
    assert not records(rig)


@pytest.mark.parametrize("fault", ["raw", "same_length", "receipt", "receipt_missing"])
def test_probe_requires_real_original_and_exact_durable_receipt(rig, monkeypatch, fault):
    damage_evidence(rig, monkeypatch, fault)
    with pytest.raises((gate.AdmissionError, host.ProofError, OSError)):
        rig.harness.sender_ready()
    assert rig.harness.private_host_context.commands.uncertain_mutation
    assert not records(rig)


@pytest.mark.parametrize("point", ["raw_sync", "receipt_sync", "readiness_sync"])
def test_no_readiness_classification_before_all_durable_evidence(rig, monkeypatch, point):
    fail_sync_at(rig, monkeypatch, point)
    with pytest.raises(OSError, match="sync refused"):
        rig.harness.sender_ready()
    assert rig.harness.private_host_context.commands.uncertain_mutation
    assert not hasattr(rig.harness, "sender_readiness_counts")


def test_same_phase_and_active_deadlines_bound_the_single_probe(rig):
    rig.harness.phase_deadline = time.monotonic() + 0.75
    rig.results = [("not_ready", "econnrefused")]
    assert rig.harness.sender_ready() is False
    assert len([args for args, _ in rig.calls if args[0] == "exec"]) == 1
    assert all(0 < kw["timeout"] <= 0.75 for _, kw in rig.calls)


def test_default_sender_ready_keeps_existing_generic_http(rig, monkeypatch):
    rig.harness.private_host_context = None
    calls = []
    monkeypatch.setattr(rig.harness, "http", lambda *args, **kwargs: calls.append((args, kwargs)) or "OK")
    assert rig.harness.sender_ready() == "OK"
    assert calls == [(("sender", "/healthcheck"), {})]
    assert not rig.calls and not records(rig)


def test_generic_client_and_arbitrary_exec_failure_are_unchanged(rig):
    assert hashlib.sha256(common.CLIENT.encode()).hexdigest() == "e3c4ec053fa9d4949a8af374d35d06d1ba44d18e6baa9115b7410d75be0ca324"
    with pytest.raises(RuntimeError, match="failed rc=1"):
        rig.harness.command(["exec", rig.rows["fixture"]["Id"], "python", "-B", "-c", common.CLIENT])
    assert rig.harness.private_host_context.commands.uncertain_mutation
    assert not records(rig)


def test_fixed_probe_in_local_python_has_no_network_and_no_raw_leaks():
    cases = {"ready": ("ready", "http200"), "truthy_json": ("ready", "http200"),
             "false_string": ("ready", "http200"),
             "empty": ("not_ready", "http200_empty"),
             "false": ("not_ready", "http200_falsey"), "null": ("not_ready", "http200_falsey"),
             "zero": ("not_ready", "http200_falsey"), "empty_object": ("not_ready", "http200_falsey"),
             "empty_list": ("not_ready", "http200_falsey"), "empty_string": ("not_ready", "http200_falsey"),
             "invalid_utf8": ("unknown", "unknown"), "body_timeout": ("unknown", "unknown"),
             "503": ("not_ready", "http503"), "refused": ("not_ready", "econnrefused"),
             "refused_oserror": ("not_ready", "econnrefused"), "float_errno": ("unknown", "unknown"),
             "refused_text": ("unknown", "unknown"), "dns": ("unknown", "unknown"),
             "permission": ("unknown", "unknown"), "permission_direct": ("unknown", "unknown"),
             "reset": ("unknown", "unknown"), "timeout": ("unknown", "unknown"),
             "timeout_direct": ("unknown", "unknown"),
             "401": ("unknown", "unknown"), "302": ("unknown", "unknown")}
    check_http_probe("sender", native.SENDER_READINESS_PROBE, cases)
