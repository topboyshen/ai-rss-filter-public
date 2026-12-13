"""Signed wire originals held across a single legacy sender handover.

Capture runs before forwarding. Verification only reads the existing receiver
store. Neither a retained request nor an empty directory proves producer stop.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
from pathlib import Path
import secrets
import socket
import struct
import time

from scripts import independent_drain_inventory as inventory
from scripts import legacy_sender_idle as idle
from services import admission_fence as gate
from services import receiver_drain_storage as disk
from services import sender_drain_contract as limits
from services import webhook_receipts as receipts


def _original(operation, body, signature, key):
    gate._require(isinstance(operation, str) and gate.HEX64.fullmatch(operation)
                  and isinstance(body, bytes) and 0 < len(body) <= limits.MAX_BODY_BYTES
                  and isinstance(key, bytes) and key and isinstance(signature, str)
                  and gate.HEX64.fullmatch(signature)
                  and hmac.compare_digest(hmac.digest(key, body, 'sha256').hex(), signature),
                  "invalid legacy signed original")
    return {"operation_id": operation, "delivery_id": hashlib.sha256(body).hexdigest(),
            "body": base64.b64encode(body).decode("ascii"), "signature": signature}


def _entries(root):
    items = {}
    size = 0
    for path in gate._bounded_paths(root, receipts.MAX_RECORDS + 1):
        if path.name == ".lock":
            continue
        gate._require(path.suffix == ".json" and gate.HEX64.fullmatch(path.stem),
                      "pending or unknown legacy original")
        size += path.lstat().st_size
        gate._require(size <= limits.MAX_BYTES, "legacy archive byte budget")
        items[path.stem] = path
    return items, size


def retain(root, operation, body, signature, key):
    """Durably retain an observed request once. Never generate a signature or send."""
    row = _original(operation, body, signature, key)
    root = disk.directory(root)
    with inventory.existing_lock(root / ".lock"):
        entries, size = _entries(root)
        delivery = row["delivery_id"]
        if delivery not in entries:
            gate._require(len(entries) < receipts.MAX_RECORDS
                          and size + len(gate._encoded(row)) <= limits.MAX_BYTES, "legacy archive full")
        disk.once(root / (delivery + ".json"), row)
    return delivery


def _completed(spool, delivery):
    path = spool / "receipts" / (delivery + ".json")
    row = receipts._validate(gate._parsed(receipts._read(path)), delivery)
    gate._require(row["status"] == "completed", "legacy receipt incomplete")
    return row


def verify_original(saved, operation, key, delivery):
    """Reauthenticate either immutable copy, including canonical body encoding."""
    body = base64.b64decode(saved["body"], validate=True)
    row = _original(operation, body, saved["signature"], key)
    gate._require(row == saved and row["delivery_id"] == delivery, "legacy original changed")
    return body


def _match(spool, delivery, path, operation, key):
    row = disk.read(path)
    body = verify_original(row, operation, key, delivery)
    payload = gate._parsed(body)
    gate._require(isinstance(payload, dict) and payload.get("event_type") == "new_entries"
                  and isinstance(payload.get("entries"), list),
                  "legacy delivery is not an entries batch")
    receipt = _completed(spool, delivery)
    primary = _completed(spool, receipt["primary_delivery_id"])
    gate._require(row["body"] == receipt["raw_body_b64"]
                  and all(receipt[k] == primary[k] for k in
                          ("task_digest", "accepted_revision", "accepted_strategy", "primary_delivery_id")),
                  "legacy receipt does not match original")
    return gate._hash({"original": row, "receipt": receipt, "primary": primary})


def reconcile(root, spool, operation, key, expected_ids):
    """Match a frozen observer inventory to signed bytes and durable receipt indexes."""
    root, spool = disk.directory(root), disk.directory(spool)
    gate._require(isinstance(expected_ids, list) and len(expected_ids) <= receipts.MAX_RECORDS
                  and all(isinstance(i, str) and gate.HEX64.fullmatch(i) for i in expected_ids)
                  and expected_ids == sorted(set(expected_ids)), "invalid legacy delivery inventory")
    reader = inventory.Reader(5)
    deadline = reader.deadline
    with inventory.existing_lock(root / ".lock"), inventory.existing_lock(spool / ".lock"):
        entries, _ = _entries(root)
        gate._require(sorted(entries) == expected_ids, "legacy signed original inventory differs")
        queue = inventory._queue(reader, spool)
        gate._require(not any(value for name, value in queue.items() if name != "retained_dead_letters"),
                      "legacy queue not drained")
        capacity = inventory.capacity
        sample = capacity._receiver_locked(spool, capacity.spool_identity(spool), deadline, [0], [0], audit=reader)
        gate._require(sample["states"]["accepted"] == sample["states"]["terminal"] == 0,
                      "legacy receipt incomplete")
        result = _matches(spool, entries, operation, key, deadline)
        reader.verify_unchanged()
        return result


def _matches(spool, entries, operation, key, deadline):
    matches = []
    for delivery, path in sorted(entries.items()):
        gate._require(time.monotonic() < deadline, "legacy reconciliation expired")
        matches.append(_match(spool, delivery, path, operation, key))
    gate._require(time.monotonic() < deadline, "legacy reconciliation expired")
    return {"deliveries": len(matches), "matched_sha256": gate._hash(matches)}


def _response(sock, supervisor, challenge):
    """A peer must hold the barriers until an explicit, separate release operation."""
    credentials = struct.Struct("3i")
    pid, uid, _gid = credentials.unpack(sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size))
    gate._require(pid == supervisor["pid"] and uid == supervisor["uid"] == os.geteuid(),
                  "unexpected legacy observer")
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
    raw = gate._encoded(challenge)
    gate._require(sock.send(raw) == len(raw), "incomplete handover challenge")
    data, ancillary, flags, _ = sock.recvmsg(256 * 1024, socket.CMSG_SPACE(credentials.size))
    gate._require(not flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) and len(ancillary) == 1
                  and ancillary[0][:2] == (socket.SOL_SOCKET, socket.SCM_CREDENTIALS)
                  and credentials.unpack(ancillary[0][2])[:2] == (pid, uid), "legacy observer changed")
    return gate._parsed(data)


def _exchange(plan, phase, process, *, census=False):
    spec = plan.get("handover")
    gate._require(type(spec) is dict and set(spec) == {
        "socket", "supervisor", "generation", "archive", "spool", "identities"
    } and isinstance(spec["generation"], str) and gate.HEX64.fullmatch(spec["generation"]),
        "live legacy handover observer required")
    peer = spec["supervisor"]
    gate._require(type(peer["pid"]) is int and peer["pid"] > 1 and peer["pid"] != os.getpid()
                  and process(peer["pid"]) == peer,
                  "legacy observer process changed")
    address = Path(spec["socket"])
    disk.directory(address.parent)
    gate._require(address.is_socket() and not address.is_symlink(), "legacy observer socket required")
    request = {"operation_id": plan["operation_id"], "plan_sha256": gate._hash(plan),
               "phase": phase, "generation": spec["generation"], "challenge": secrets.token_hex(32)}
    if census:
        request["scope"] = "read-stopped-scheduler"
    start = time.monotonic()
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as sock:
        sock.settimeout(2)
        sock.connect(str(address))
        response = _response(sock, peer, request)
    gate._require(time.monotonic() - start < 2 and process(peer["pid"]) == peer,
                  "legacy observer expired or replaced")
    return request, response


def authorize_census(plan, phase, frozen, process):
    """Require the freeze owner's independent epoch before any scheduler read."""
    request, response = _exchange(plan, phase, process, census=True)
    expected = dict(request, state="frozen", sender_sha256=gate._hash(frozen["sender"]),
                    scheduling_epoch_sha256=frozen["scheduling_epoch_sha256"])
    gate._require(gate._encoded(response) == gate._encoded(expected), "source census not authorized for this freeze")


def challenge(plan, phase, roster, process, sender=None):
    """Ask the independently supervised Linux observer for the current held generation."""
    request, response = _exchange(plan, phase, process)
    # Zero must be measured for each source. Missing, stale, unknown and bool
    # observations cannot stand for zero. No unsolicited release is supported.
    counters = ["manual", "scheduled", "not_queued", "worker_jobs", "async_integrations",
                "untracked", "unconfirmed_deliveries", "legacy_restarts"]
    if phase == "prepare":
        counters = ["untracked", "unconfirmed_deliveries"]
    if phase in {"prepare", "preflight", "sender"}:
        gate._require(sender is not None and isinstance(response, dict) and "snapshots" in response,
                      "missing frozen legacy sender evidence")
        snapshots = response.pop("snapshots")
        gate._require(isinstance(snapshots, list) and len(snapshots) == 2, "two complete freezes required")
        frozen = idle.verify_frozen(*snapshots, binding_sha256=gate._hash([request, sender["process"]]),
                                    worker_count=sender["workers"])
        gate._require(sorted(snapshots[0]["threads"]) == sender["threads"], "legacy thread set changed")
        gate._require(idle.profile_digest(snapshots[0]) == sender.get("application_sha256"),
                      "independent legacy source observations differ")
    else:
        gate._require(phase in {"gateway", "api", "worker", "closed", "retained"}, "invalid legacy phase")
        frozen = None
        counters += ["old_pg_sessions", "old_pg_waiters"]
        counters += ["proxy_connections", "gateway_requests", "api_requests", "pending_writes"]
    expected = dict(request, state="held", counters=dict.fromkeys(counters, 0), custody=roster)
    gate._require(gate._encoded(response) == gate._encoded(expected), "legacy handover not confirmed")
    return gate._hash([response, frozen])


def _roster(spec):
    observed = {name: disk.identity(spec[name]) for name in ("archive", "spool")}
    gate._require(observed == spec["identities"] and observed["archive"] != observed["spool"],
                  "legacy custody directories changed")
    archive = disk.directory(spec["archive"])
    with inventory.existing_lock(archive / ".lock"):
        return sorted(_entries(archive)[0])


def confirm(plan, phase, process, key, sender=None):
    """Reconcile exact signed requests and check both sides of each observation."""
    spec = plan["handover"]
    ids = _roster(spec)
    roster = {"deliveries": len(ids), "ids_sha256": gate._hash(ids)}
    first = challenge(plan, phase, roster, process, sender)
    if phase == "retained":
        # Migration already holds the spool lock. Compare only immutable
        # originals and their completed receipts with the sealed close proof.
        # New deliveries belong to the independent joint drain, never here.
        archive = disk.directory(spec["archive"])
        with inventory.existing_lock(archive / ".lock"):
            entries, _ = _entries(archive)
            gate._require(sorted(entries) == ids, "legacy sealed roster changed")
            matched = _matches(Path(spec["spool"]), entries, plan["operation_id"], key, time.monotonic() + 5)
    else:
        matched = reconcile(spec["archive"], spec["spool"], plan["operation_id"], key, ids)
    gate._require(_roster(spec) == ids, "legacy custody roster changed")
    last = challenge(plan, phase, roster, process, sender)
    # Do not send the expected inventory to the observer. Its independent
    # digest must remain stable across both challenges and every later query.
    return gate._hash([gate._hash(plan), roster, matched]), gate._hash([phase, first, last])
