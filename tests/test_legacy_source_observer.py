"""Read-only source census with synthetic scheduler data and signed custody stores."""
from copy import deepcopy
import io
from pathlib import Path
import socket
import sys
from types import SimpleNamespace

import pytest

from scripts import legacy_source_observer as source
from scripts import legacy_window_supervisor as window
from services import admission_fence as gate
from services import receiver_drain_storage as disk
from services import webhook_receipts as receipts
from tests.test_legacy_sender_idle import APP, _inventory
from tests.test_legacy_webhook_ingress import BODY, ID, KEY, OP, accept, configured, spool_at


@pytest.fixture
def case(tmp_path, monkeypatch):
    ingress = configured(tmp_path)
    ingress.init()
    monkeypatch.setattr(ingress, "_forward", lambda *args: None)
    spool = spool_at(tmp_path)
    spec = {"archive": str(ingress.archive), "spool": str(spool), "generation": gate._hash(1),
            "identities": {"archive": disk.identity(ingress.archive), "spool": disk.identity(spool)}}
    plan = {"handover": spec, "operation_id": OP, "approved_by": "owner"}
    request = {"phase": "prepare", "operation_id": OP, "generation": spec["generation"],
               "challenge": gate._hash(2), "plan_sha256": gate._hash(plan)}
    snapshot = _inventory()
    sender = {"process": {"pid": 44}, "workers": 2, "threads": snapshot["threads"]}
    frozen = {"sender": sender, "scheduling_epoch_sha256": gate._hash(3)}
    def observe(actual, challenge):
        assert actual == plan
        snapshot["binding_sha256"] = gate._hash([challenge, sender["process"]])
        return frozen, [snapshot, deepcopy(snapshot)]
    monkeypatch.setattr(source.profile, "observe", observe)
    monkeypatch.setattr(source.witness, "_task_epoch", lambda _: gate._hash(3))
    monkeypatch.setattr(source.manual, "_sockets", lambda _: {91})
    monkeypatch.setattr(source.manual, "_read_table", lambda _: [])
    return SimpleNamespace(request=request, plan=plan, ingress=ingress, frozen=frozen, snapshot=snapshot,
                           sample=lambda: source.sample(plan, request, ingress, 2))


@pytest.mark.parametrize("stack,group", [
    ([APP+"integration.PushEntries", APP+"integration/matrixbot.PushEntries"], "pre_signature"),
    ([APP+"integration/webhook.(*Client).makeRequest", "net/http.(*Client).do"], "webhook_http"),
    ([APP+"integration.SendEntry", "net/http.(*Client).do"], "save_entry"),
    ([APP+"integration.PushEntries"], "other_live"), ([], "other_live"),
])
def test_active_source_blocks_despite_an_empty_journal(case, stack, group):
    case.snapshot["rows"][0]["stack"] = stack
    result = case.sample()
    assert result["application_sha256"] is None and result["activity"][group] == 1
    assert not source._idle(result, [])


def test_missing_worker_never_means_idle(case):
    case.snapshot["pool"]["receivers"].pop()
    result = case.sample()
    assert sum(result["activity"].values()) == 0 and not source._idle(result, [])


def test_originals_are_reauthenticated_and_not_replayed(case, monkeypatch):
    ingress = case.ingress
    def lost(*args):
        raise TimeoutError()
    monkeypatch.setattr(ingress, "_forward", lost)
    with pytest.raises(TimeoutError):
        accept(ingress)
    result = case.sample()
    assert result["wire"]["awaiting_receipt"] == 1 and not source._idle(result, [ID])
    path = ingress.originals / (ID + ".json")
    disk.write(path, dict(disk.read(path), signature="0" * 64))
    with pytest.raises(gate.AdmissionError, match="signed original"):
        case.sample()


def test_late_body_or_refreeze_invalidates_source(case, monkeypatch):
    original = source.profile.observe
    def late(*args):
        assert accept(case.ingress) == ID
        return original(*args)
    monkeypatch.setattr(source.profile, "observe", late)
    result = case.sample()
    assert result["wire"]["acknowledged"] == 1 and not source._idle(result, [ID])
    monkeypatch.setattr(source.witness, "_task_epoch", lambda _: gate._hash(4))
    with pytest.raises(gate.AdmissionError, match="sender ran"):
        case.sample()


def test_connection_and_read_intent_checked_independently(case, monkeypatch):
    case.ingress.before_accept()
    def row(inode, port):
        return [b"", b"", b"ip:" + port] + [b""] * 6 + [inode]
    rows = [row(b"91", b"0002"), row(b"91", b"0003"), row(b"92", b"0001")]
    monkeypatch.setattr(source.manual, "_read_table", lambda path: rows if path.name == "tcp6" else [])
    result = case.sample()
    assert result["connections"] == result["wire"]["reading"] == 1 and not source._idle(result, [])
    views = iter([{91}, {91, 92}])
    monkeypatch.setattr(source.manual, "_sockets", lambda _: next(views))
    with pytest.raises(gate.AdmissionError, match="sockets changed"):
        case.sample()


@pytest.mark.parametrize("fault", ["none", "epoch", "owner", "receipt", "new_body", "refusal", "changed_receipt"])
def test_frozen_first_hop_proof_never_clears_old_ingress(case, monkeypatch, fault):
    spec = case.plan["handover"]
    store = receipts.ReceiptStore(spec["spool"])
    if fault != "new_body":
        accept(case.ingress)
        store.accept(BODY, {"entries": []}, strategy="synthetic", revision="fixture", accepted_at=10.0)
        if fault != "receipt":
            store.update_status(ID, status="completed", completion={"filtered": True})
    last = dict(case.frozen, scheduling_epoch_sha256=gate._hash(4)) if fault == "epoch" else case.frozen
    epochs = iter([case.frozen, last])
    calls = []

    def authorize(plan, phase, frozen, process):
        assert plan == case.plan and phase == "prepare" and frozen == case.frozen
        calls.append(phase)
        gate._require(fault != "owner" or len(calls) == 1, "owner changed")

    def challenge(argv, *, input_bytes, **kwargs):
        if fault == "new_body":
            accept(case.ingress)
        if fault == "changed_receipt":
            path = Path(spec["spool"]) / "receipts" / (ID + ".json")
            path.write_bytes(receipts._encode_record(dict(disk.read(path), completion={"filtered": False})))
        report = source.sample(case.plan, gate._parsed(input_bytes), case.ingress, 2)
        return gate._encoded(dict(report, idle=fault != "refusal"))

    monkeypatch.setattr(source.witness, "kernel_observation", lambda *_: next(epochs))
    monkeypatch.setattr(source.custody, "authorize_census", authorize)
    monkeypatch.setattr(source.legacy.bounded, "_capture", challenge)
    if fault == "none":
        result = source.observe_receipts(case.plan, case.ingress)
        assert result["completed"] == 1 and result["ids_sha256"] == gate._hash([ID])
        assert result["switch_authorized"] is result["old_ingress_verified"] is False
        assert calls == ["prepare", "prepare"]
    else:
        with pytest.raises(gate.AdmissionError, match="receipts or scheduling" if fault == "changed_receipt" else None):
            source.observe_receipts(case.plan, case.ingress)


def test_child_uses_sealed_inputs_and_checks_actual_listener_twice(case, monkeypatch):
    bound = {"path": "/test"}
    selected = {"legacy_plan": bound, "capture": {"journal": case.ingress.journal, "receiver_port": 1,
                "listen_port": 2, "python": {}}, "legacy_root": case.ingress.archive, "key": {}, "operation_id": OP}
    approval = {"reviewer": "auditor"}
    monkeypatch.setattr(window, "_review", lambda: (selected, approval))
    monkeypatch.setattr(window, "_existing_root", lambda v: v)
    monkeypatch.setattr(source.legacy, "load_plan", lambda path: (case.plan, None, None))
    monkeypatch.setattr(source.legacy, "_metadata", lambda x: None)
    monkeypatch.setattr(source.legacy, "_bound", lambda *args, **kwargs: KEY)
    checks = []
    monkeypatch.setattr(window, "_capture_listener", lambda p, cap, ingress: checks.append(cap.plan))
    assert source._inspect(None)["idle"] and checks == [case.plan] * 2
    approval["reviewer"] = "owner"
    with pytest.raises(gate.AdmissionError, match="source window"):
        source._inspect(case.request)


@pytest.mark.parametrize("fault", ["none", "request_sha256", "kernel_sha256", "switch_authorized", "connections",
                                   "wire_stable", "application_sha256", "extra", "wire", "activity", "idle"])
def test_parent_binds_independent_report(case, monkeypatch, fault):
    accept(case.ingress)
    report = dict(case.sample(), idle=True)
    def challenge(argv, *, input_bytes, deadline, max_bytes):
        assert argv == [sys.executable, "-I", "-B", str(Path(source.__file__).resolve()), "--challenge"]
        assert gate._parsed(input_bytes) == case.request and max_bytes <= 4096
        return gate._encoded(report)
    monkeypatch.setattr(source.legacy.bounded, "_capture", challenge)
    def check():
        return source.require_idle(case.plan, case.request, case.frozen)
    if fault == "none":
        assert check() == source.idle.profile_digest(case.snapshot)
        return
    if fault in {"wire", "activity"}:
        report[fault]["reading" if fault == "wire" else "other_live"] = False
    else:
        report[fault] = True if fault == "switch_authorized" else False
    with pytest.raises(gate.AdmissionError):
        check()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux packet socket")
def test_peer_must_agree_with_independent_process_even_if_both_idle(case, tmp_path, monkeypatch):
    sender = case.frozen["sender"]
    sender["application_sha256"] = source.idle.profile_digest(case.snapshot)
    spec = case.plan["handover"]
    spec.update(supervisor={"pid": 54}, socket=str(tmp_path / "s"))
    def respond(sock, peer, request):
        if request.get("scope") == "read-stopped-scheduler":
            assert not {"scheduling_epoch_sha256", "sender_sha256"}.intersection(request)
            return dict(request, state="frozen", sender_sha256=gate._hash(case.frozen["sender"]),
                        scheduling_epoch_sha256=gate._hash(3))
        snapshot = deepcopy(case.snapshot)
        snapshot["binding_sha256"] = gate._hash([request, sender["process"]])
        snapshot["rows"].reverse()
        return dict(request, state="held", counters={"untracked": 0, "unconfirmed_deliveries": 0},
                    custody={}, snapshots=[snapshot, deepcopy(snapshot)])
    monkeypatch.setattr(source.custody, "_response", respond)
    monkeypatch.setattr(socket.socket, "connect", lambda *_: None)
    monkeypatch.setattr(Path, "is_socket", lambda *_: True)
    def authorize(frozen):
        source.custody.authorize_census(case.plan, "prepare", frozen, lambda pid: spec["supervisor"])
    authorize(case.frozen)
    with pytest.raises(gate.AdmissionError, match="not authorized"):
        authorize(dict(case.frozen, scheduling_epoch_sha256=gate._hash(4)))
    def check():
        return source.custody.challenge(case.plan, "prepare", {}, lambda pid: spec["supervisor"], sender)
    assert gate.HEX64.fullmatch(check())
    case.snapshot["rows"][0]["id"] += 500
    with pytest.raises(gate.AdmissionError, match="observations differ"):
        check()


@pytest.mark.parametrize("args,raw,status", [
    ([], b"", 1), (["--challenge"], b"{}", 0), (["--challenge"], b"[]", 2),
    (["--challenge"], b"{}" + b" " * 1023, 2), (["--pid", "123"], b"", 2),
])
def test_cli_reports_only_the_census_or_a_generic_error(args, raw, status, monkeypatch, capsys):
    monkeypatch.setattr(source.os, "geteuid", lambda: 0)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw)))
    monkeypatch.setattr(source, "_inspect", lambda request: {"idle": False, "switch_authorized": False})
    assert source.main(args) == status
    output = gate._parsed(capsys.readouterr().out)
    assert output["switch_authorized"] is False
    if status == 2:
        assert output["state"] == "observation_unavailable"
