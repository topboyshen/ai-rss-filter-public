"""Read-only kernel evidence for the reviewed Miniflux 2.3.2 handover.

The kernel can witness stopped threads and intervening context switches. The
Go work queue, asynchronous integrations and signed deliveries require the
separate application witness checked by legacy_delivery_custody.challenge.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import select
import time

from services import admission_fence as gate


def _task_epoch(sender):
    proc = Path("/proc") / str(sender["process"]["pid"])
    tid_epochs = {}
    required = {b"State", b"Pid", b"Tgid", b"TracerPid", b"Uid", b"voluntary_ctxt_switches",
                b"nonvoluntary_ctxt_switches"}
    for task in (proc / "task").iterdir():
        gate._require(len(tid_epochs) < 4096, "thread inventory exceeds budget")
        with (task / "status").open("rb") as stream:
            raw = stream.read(65537)
        gate._require(len(raw) <= 65536, "thread status exceeds budget")
        fields = {}
        for line in raw.splitlines():
            key, _, value = line.partition(b":")
            if key in required:
                gate._require(key not in fields, "ambiguous kernel thread status")
                fields[key] = value.split()
        gate._require(set(fields) == required and fields[b"State"][:1] == [b"T"]
                      and fields[b"Tgid"] == [proc.name.encode()] and fields[b"Pid"] == [task.name.encode()]
                      and fields[b"TracerPid"] == [b"0"]
                      and fields[b"Uid"] == [str(sender["process"]["uid"]).encode()] * 4,
                      "stopped thread credentials or group changed")
        with (task / "stat").open("rb") as stream:
            raw = stream.read(8193)
        state = raw.rpartition(b") ")[2].split()
        gate._require(len(raw) <= 8192 and len(state) > 19 and state[0] == b"T", "thread no longer stopped")
        slot = gate._hash([task.name, int(state[19])])
        counters = [fields[name] for name in (b"voluntary_ctxt_switches", b"nonvoluntary_ctxt_switches")]
        gate._require(all(len(value) == 1 and value[0].isdigit() for value in counters)
                      and slot not in tid_epochs, "invalid thread scheduling counters")
        tid_epochs[slot] = [int(value[0]) for value in counters]
    gate._require(tid_epochs and sorted([[slot, "T"] for slot in tid_epochs]) == sender["threads"],
                  "stopped thread roster changed")
    return gate._hash(tid_epochs)


def kernel_observation(plan, request):
    """Return a local challenge-bound observation. Never issue a custody held response."""
    from scripts import production_legacy_takeover as legacy

    started = time.monotonic()
    spec = plan["handover"]
    phase = request["phase"]
    gate._require(phase in {"prepare", "preflight", "sender"} and set(plan["containers"]) == set(legacy.ROLES)
                  and all(isinstance(v, str) and gate.HEX64.fullmatch(v) for v in
                          (plan["operation_id"], spec["generation"], request["challenge"]))
                  and request == {"phase": phase, "challenge": request["challenge"], "operation_id": plan["operation_id"],
                                  "generation": spec["generation"], "plan_sha256": gate._hash(plan)},
                  "invalid legacy kernel witness challenge")
    transport = legacy.NativeTransport()
    gate._require(transport.host_boot() == plan["host_boot_id"]
                  and plan["not_before"] <= time.time() < plan["expires_at"]
                  and plan["docker"]["path"] == "/usr/bin/docker", "legacy host or window changed")
    legacy._approved_observer(plan, spec["supervisor"])
    legacy._bound(plan["docker"], executable=True)
    sender = transport._sender(plan)
    identity = sender["process"]
    user = plan["containers"]["sender"]["user"].split(":")[0] or "0"
    gate._require(re.fullmatch(r"(0|[1-9][0-9]{0,9})", user) and int(user) == identity["uid"],
                  "unsupported legacy sender user mapping")
    fd = os.pidfd_open(identity["pid"])
    try:
        monitor = select.poll()
        monitor.register(fd, select.POLLIN)
        gate._require(not monitor.poll(0) and legacy._process(identity["pid"]) == identity, "sender exited or changed")
        first = _task_epoch(sender)
        gate._require(first == _task_epoch(sender) and transport._sender(plan) == sender and not monitor.poll(0),
                      "legacy scheduling epoch changed")
    finally:
        os.close(fd)
    gate._require(time.monotonic() - started < 5 and time.time() < plan["expires_at"], "kernel observation expired")
    return {"scope": "kernel_threads_stopped", "request_sha256": gate._hash(request), "sender": sender,
            "scheduling_epoch_sha256": first}
