"""Synthetic signed HTTP originals, real flocks and Linux authenticated peer credentials."""
import hashlib
import hmac
from pathlib import Path
import subprocess
import sys
import tempfile

import pytest

from scripts import legacy_delivery_custody as custody
from scripts import production_legacy_takeover as legacy
from services import admission_fence as gate
from services import receiver_drain_storage as disk
from services import webhook_receipts as receipts

OP = "e" * 64
KEY = b"fixture"
BODY = b'{"entries":[],"event_type":"new_entries"}'


@pytest.fixture
def storage(tmp_path):
    archive, spool = tmp_path.resolve() / "archive", tmp_path.resolve() / "webhook_spool"
    for path in (archive, spool):
        disk.directory(path, create=True)
        disk.create_lock(path / ".lock")
    for name in ("inflight", "dead-letter", "receipts", "receipts/tasks"):
        disk.directory(spool / name, create=True)
    return archive, spool


def capture(archive, body=BODY):
    return custody.retain(archive, OP, body, hmac.digest(KEY, body, "sha256").hex(), KEY)


def accept(spool, body=BODY, status="completed"):
    store = receipts.ReceiptStore(spool)
    row, _ = store.accept(body, {"entries": []}, strategy="synthetic", revision="fixture", accepted_at=10.0)
    if status != "accepted":
        store.update_status(row["delivery_id"], status=status, completion={"filtered": True})
    return row["delivery_id"]


def test_exact_duplicate_retained_once_across_reopen_and_match_is_read_only(storage):
    archive, spool = storage
    digest = capture(archive)
    path = archive / (digest + ".json")
    inode = path.stat().st_ino
    assert digest == hashlib.sha256(BODY).hexdigest() == capture(Path(str(archive))) == accept(spool)
    assert inode == path.stat().st_ino
    before = {p: p.read_bytes() for p in spool.rglob("*") if p.is_file()}
    result = custody.reconcile(archive, spool, OP, KEY, [digest])
    assert result["deliveries"] == 1 and gate.HEX64.fullmatch(result["matched_sha256"])
    assert {p: p.read_bytes() for p in spool.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("signature", [None, "f" * 64, "invalid", True])
def test_invalid_signature_never_acknowledged(storage, signature):
    with pytest.raises(gate.AdmissionError, match="invalid legacy signed"):
        custody.retain(storage[0], OP, BODY, signature, KEY)
    assert not list(storage[0].glob("*.json"))


@pytest.mark.parametrize("damage", ["missing", "wrong_key", "another_operation", "orphan", "unrecorded", "duplicate",
                                    "accepted", "terminal", "partial", "changed", "busy", "single_entry", "queue", "alias",
                                    "unknown_event", "missing_event"])
def test_unconfirmed_delivery_blocks_without_replay(storage, damage):
    archive, spool = storage
    body = b'{"entry":{"id":1}}' if damage == "single_entry" else BODY
    if damage == "unknown_event":
        body = BODY.replace(b"new_entries", b"save_entry")
    if damage == "missing_event":
        body = b'{"entries":[]}'
    ids = [capture(archive, body)]
    if damage != "missing":
        accept(spool, body, damage if damage in {"accepted", "terminal"} else "completed")
    if damage == "alias":
        ids.append(capture(archive, BODY + b" "))
        accept(spool, BODY + b" ", "accepted")
        ids.sort()
    if damage == "orphan":
        ids = []
    if damage == "unrecorded":
        ids = sorted(ids + ["a" * 64])
    if damage == "duplicate":
        ids *= 2
    if damage == "partial":
        (archive / "incomplete.json.pending").touch(mode=0o600)
    if damage == "changed":
        path = archive / (ids[0] + ".json")
        disk.write(path, dict(disk.read(path), signature="c" * 64))
    if damage == "queue":
        task = {"entries": []}
        digest = gate._hash(task)
        disk.write(spool / (digest + ".json"), {"task": task, "version": 1, "digest": digest, "attempts": 0})
    def check():
        custody.reconcile(archive, spool, "f" * 64 if damage == "another_operation" else OP,
                          b"bad" if damage == "wrong_key" else KEY, ids)
    if damage == "busy":
        with custody.inventory.existing_lock(spool / ".lock"), pytest.raises(BlockingIOError):
            check()
    else:
        with pytest.raises((gate.AdmissionError, FileNotFoundError)):
            check()
    assert len(list(archive.glob("*.json"))) == (2 if damage == "alias" else 1)


def test_no_transport_fallback_for_missing_observer():
    with pytest.raises(gate.AdmissionError, match="observer required"):
        legacy.NativeTransport().handover({}, "preflight")


PEER = """
import socket, json, sys
server = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
server.bind(sys.argv[1])
server.listen(1)
print('ready', flush=True)
checks = 0
while True:
    checks += 1
    with server.accept()[0] as client:
        msg = json.loads(client.recv(4096))
        assert 'custody' not in msg
        msg['custody'] = {'deliveries': 1, 'ids_sha256': sys.argv[3]}
        fields = 'manual scheduled not_queued worker_jobs async_integrations untracked unconfirmed_deliveries legacy_restarts'
        if msg['phase'] in ('gateway','api','worker','closed','retained'):
            fields += ' old_pg_sessions old_pg_waiters proxy_connections gateway_requests api_requests pending_writes'
        counts = dict.fromkeys(fields.split(), 0)
        fault = sys.argv[2]
        if fault == 'stale':
            msg['challenge'] = 'stale'
        elif fault == 'incomplete':
            counts.pop('manual')
        elif fault == 'boolean':
            counts['manual'] = False
        elif fault == 'roster':
            msg['custody']['deliveries'] += 1
        elif fault == 'late' and checks == 2:
            counts['async_integrations'] = 1
        elif fault in counts:
            counts[fault] = 1
        client.send(json.dumps(dict(msg, state='held', counters=counts)).encode())
"""


@pytest.mark.skipif(sys.platform != "linux", reason="Linux credentials")
@pytest.mark.parametrize("fault", ["none", "stale", "incomplete", "boolean", "roster", "manual", "scheduled",
                                    "not_queued", "async_integrations", "legacy_restarts", "late", "proxy_connections",
                                    "gateway_requests", "api_requests", "pending_writes", "old_pg_sessions", "old_pg_waiters", "replaced"])
def test_real_peer_requires_fresh_zero_observations_on_both_sides(storage, fault):
    archive, spool = storage
    assert capture(archive) == accept(spool)
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        address = str(Path(name) / "peer")
        with subprocess.Popen([sys.executable, "-IB", "-c", PEER, address, fault,
                               gate._hash([hashlib.sha256(BODY).hexdigest()])], stdout=subprocess.PIPE) as child:
            try:
                assert child.stdout.readline() == b"ready\n"
                peer = legacy._process(child.pid)
                if fault == "replaced":
                    peer["start_ticks"] += 1
                plan = {"operation_id": OP, "handover": {"archive": str(archive), "spool": str(spool),
                        "identities": {"archive": disk.identity(archive), "spool": disk.identity(spool)},
                        "supervisor": peer, "generation": "a" * 64, "socket": address}}
                if fault == "none":
                    first = custody.confirm(plan, "gateway", legacy._process, KEY)
                    again = custody.confirm(plan, "gateway", legacy._process, KEY)
                    assert first[0] == again[0] and first[1] != again[1]
                else:
                    with pytest.raises(gate.AdmissionError):
                        custody.confirm(plan, "gateway", legacy._process, KEY)
            finally:
                child.terminate()
                child.wait(timeout=5)


def test_retained_check_uses_only_old_immutable_records_under_joint_lock(storage, monkeypatch):
    archive, spool = storage
    assert capture(archive) == accept(spool)
    plan = {"operation_id": OP, "handover": {"archive": str(archive), "spool": str(spool),
            "identities": {"archive": disk.identity(archive), "spool": disk.identity(spool)}}}
    calls = []
    monkeypatch.setattr(custody, "challenge", lambda _, phase, *args: calls.append(phase))
    sealed = custody.confirm(plan, "closed", None, KEY)
    # A new-generation, unrelated task must neither deadlock nor affect the old seal.
    store = receipts.ReceiptStore(spool)
    store.accept(b'{"entries":[{}]}', {"entries": [{}]}, strategy="other", revision="other")
    with custody.inventory.existing_lock(spool / ".lock"):
        assert custody.confirm(plan, "retained", None, KEY)[0] == sealed[0]
        with pytest.raises(BlockingIOError):
            custody.confirm(plan, "closed", None, KEY)
        assert calls[:4] == ["closed", "closed", "retained", "retained"]
        path = next(archive.glob("*.json"))
        disk.write(path, dict(disk.read(path), signature="f" * 64))
        with pytest.raises(gate.AdmissionError, match="invalid legacy signed"):
            custody.confirm(plan, "retained", None, KEY)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux process metadata")
def test_sender_requires_reviewed_binary_and_real_stopped_threads(monkeypatch):
    import os
    with pytest.raises(gate.AdmissionError, match="unreviewed"):
        legacy._frozen_threads(os.getpid())
    with open("/proc/self/exe", "rb") as binary:
        monkeypatch.setattr(custody.idle, "BINARY_SHA256", hashlib.file_digest(binary, "sha256").hexdigest())
    with pytest.raises(gate.AdmissionError, match="not continuously stopped"):
        legacy._frozen_threads(os.getpid())


def test_separate_review_cannot_approve_a_python_echo_program(tmp_path, monkeypatch):
    import os
    monkeypatch.setattr(legacy, "ROOT_UID", os.geteuid())
    path = tmp_path / "review"
    monkeypatch.setattr(legacy, "OBSERVER_REVIEW", path)
    plan = {"approved_by": "one"}
    peer = {"pid": os.getpid(), "command_sha256": hashlib.sha256(b"echo program").hexdigest()}
    with pytest.raises(FileNotFoundError):
        legacy._approved_observer(plan, peer)
    binary = tmp_path / "observer"
    binary.write_bytes(b"isolated fixture")
    binary.chmod(0o500)
    record, _ = legacy._record(binary, executable=True)
    for reviewer, message in [("one", "independent"), ("two", "executable changed")]:
        path.unlink(missing_ok=True)
        path.write_bytes(gate._encoded({"reviewer": reviewer, "plan_sha256": gate._hash(plan), "binary": record}))
        path.chmod(0o400)
        with pytest.raises(gate.AdmissionError, match=message):
            legacy._approved_observer(plan, peer)
