"""Independent, read-only census for the original frozen Miniflux source.

A fresh process reads the sealed plan itself. The only input from the caller
is a challenge, never a PID, expected count, receipt list or source state.
It does not own the freeze or certify history, downstream exit or a switch.
"""
from __future__ import annotations

import collections
import os
from pathlib import Path
import secrets
import sys
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import legacy_delivery_custody as custody
from scripts import legacy_frozen_witness as witness
from scripts import legacy_manual_ingress as manual
from scripts import legacy_sender_idle as idle
from scripts import legacy_stock_profile as profile
from scripts import legacy_webhook_ingress as wire
from scripts import production_legacy_takeover as legacy
from services import admission_fence as gate


def _activity(snapshot):
    """Counts are positive observations, not a partition of all possible work."""
    counts = dict.fromkeys(("pre_signature", "webhook_http", "save_entry", "other_live"), 0)
    app = idle._APP
    for row in snapshot["rows"]:
        if row["status"] in (6, 11):
            continue
        frames = row["stack"]
        if app + "integration.SendEntry" in frames:
            counts["save_entry"] += 1
        elif (app + "integration.PushEntries" in frames
              and app + "integration/matrixbot.PushEntries" in frames):
            # In the pinned release, Matrix runs strictly before signing.
            counts["pre_signature"] += 1
        elif (app + "integration/webhook.(*Client).makeRequest" in frames
              and "net/http.(*Client).do" in frames):
            # The sender stack cannot tell a queued write from an ACK in transit.
            counts["webhook_http"] += 1
        elif row.get("start") not in idle._IDLE or any(
                row.get(k) != v for k, v in idle._IDLE[row["start"]].items()):
            counts["other_live"] += 1
    return counts


def _source_connections(sender, ports):
    proc = Path("/proc") / str(sender["process"]["pid"])
    sockets = manual._sockets(proc)
    active = 0
    for name in ("tcp", "tcp6"):
        for fields in manual._read_table(proc / "net" / name):
            if int(fields[9]) in sockets and int(fields[2].rsplit(b":", 1)[1], 16) in ports:
                active += 1
    gate._require(manual._sockets(proc) == sockets, "sender sockets changed during census")
    return active


def _wire_census(ingress):
    """Use the dedicated first-hop journal and reauthenticate the original bytes."""
    with custody.inventory.existing_lock(ingress.journal / ".lock"), custody.inventory.existing_lock(ingress.originals / ".lock"):
        return _locked_census(ingress)


def _locked_census(ingress):
    state = ingress._load()
    ingress._check_archive()
    copies = ingress._verified_copies()
    counts = collections.Counter(state["deliveries"].values())
    return {"reading": len(state["reading"]), "retained": counts["held"],
            "awaiting_receipt": counts["dispatched"], "acknowledged": counts["acknowledged"],
            "unmatched": len(set(copies) ^ set(state["deliveries"])),
            "ids_sha256": gate._hash(sorted(copies)), "journal_sha256": gate._hash(state)}


def sample(plan, request, ingress, listen_port):
    first = _wire_census(ingress)
    frozen, snapshots = profile.observe(plan, request)
    sender = frozen["sender"]
    connections = _source_connections(sender, {ingress.receiver_port, listen_port})
    last = _wire_census(ingress)
    binding = gate._hash([request, sender["process"]])
    try:
        idle.verify_frozen(*snapshots, binding_sha256=binding, worker_count=sender["workers"])
        application = idle.profile_digest(snapshots[0])
    except gate.AdmissionError:
        application = None
    gate._require(witness._task_epoch(sender) == frozen["scheduling_epoch_sha256"],
                  "sender ran before the final custody read")
    return {"request_sha256": gate._hash(request), "kernel_sha256": gate._hash(frozen),
            "application_sha256": application, "activity": _activity(snapshots[0]),
            "connections": connections, "wire": last, "wire_stable": first == last,
            "switch_authorized": False}


def _prepare_request(plan):
    return {"phase": "prepare", "challenge": secrets.token_hex(32), "operation_id": plan["operation_id"],
            "generation": plan["handover"]["generation"], "plan_sha256": gate._hash(plan)}


def _inspect(request):
    from scripts import legacy_window_supervisor as window
    selected, approval = window._review()
    bound = selected["legacy_plan"]
    legacy._bound(bound)
    plan, before, after = legacy.load_plan(bound["path"])
    legacy._metadata(bound)
    gate._require(plan["operation_id"] == selected["operation_id"] and approval["reviewer"] != plan["approved_by"],
                  "source window differs")
    capture = selected["capture"]
    cap = legacy.LegacyTakeover(plan, before, after, window._existing_root(selected["legacy_root"]), legacy.NativeTransport())
    legacy._bound(capture["python"], executable=True)
    ingress = wire.Ingress(window._existing_root(capture["journal"]), plan["handover"]["archive"],
                           plan["operation_id"], legacy._bound(selected["key"]).strip(), capture["receiver_port"])
    if request is None:
        request = _prepare_request(plan)
    window._capture_listener(selected, cap, ingress)
    report = sample(plan, request, ingress, capture["listen_port"])
    window._capture_listener(selected, cap, ingress)
    gate._require(window._review() == (selected, approval), "source authorization changed")
    return dict(report, idle=_idle(report, custody._roster(plan["handover"])))


def _acknowledged(ids):
    journal = {"reading": {}, "deliveries": dict.fromkeys(ids, "acknowledged")}
    return {"reading": 0, "retained": 0, "awaiting_receipt": 0, "unmatched": 0,
            "acknowledged": len(ids), "ids_sha256": gate._hash(ids), "journal_sha256": gate._hash(journal)}


def _idle(report, ids):
    evidence = report["application_sha256"]
    return (report["switch_authorized"] is False and report["wire_stable"] is True
            and type(evidence) is str and gate.HEX64.fullmatch(evidence) is not None
            and type(report["connections"]) is int and report["connections"] == 0
            and gate._encoded(report["activity"]) == gate._encoded(_activity({"rows": []}))
            and gate._encoded(report["wire"]) == gate._encoded(_acknowledged(ids)))


def require_idle(plan, request, frozen, *, expected_ids=None):
    """Bind the child result to this kernel sample and the independently locked archive."""
    raw = legacy.bounded._capture(
        [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--challenge"],
        input_bytes=gate._encoded(request), deadline=time.monotonic() + 8, max_bytes=4096)
    report = gate._parsed(raw)
    ids = custody._roster(plan["handover"])
    gate._require(expected_ids is None or ids == expected_ids, "first-hop inventory changed")
    gate._require(set(report) == {"request_sha256", "kernel_sha256", "application_sha256", "wire", "wire_stable",
                                  "switch_authorized", "connections", "activity", "idle"}
                  and report["request_sha256"] == gate._hash(request) and report["kernel_sha256"] == gate._hash(frozen)
                  and report["idle"] is True and _idle(report, ids),
                  "legacy source is active, incomplete or changed")
    return report["application_sha256"]


def observe_receipts(plan, ingress):
    """Under the window locks, bind both signed copies and completed receipts to a stopped sender."""
    spec = plan["handover"]
    request = _prepare_request(plan)
    frozen = witness.kernel_observation(plan, request)
    custody.authorize_census(plan, "prepare", frozen, legacy._process)
    ids, matched = ingress.verified_receipts(spec)
    application = require_idle(plan, request, frozen, expected_ids=ids)
    gate._require(ingress.verified_receipts(spec) == (ids, matched) and witness.kernel_observation(plan, request) == frozen,
                  "first-hop receipts or scheduling epoch changed")
    custody.authorize_census(plan, "prepare", frozen, legacy._process)
    return {"scope": "frozen_source_and_first_hop", "generation": spec["generation"],
            "epoch_sha256": frozen["scheduling_epoch_sha256"], "application_sha256": application,
            "completed": len(ids), "ids_sha256": gate._hash(ids), "matched_sha256": matched,
            "request_sha256": gate._hash(request),
            "old_ingress_verified": False, "switch_authorized": False}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        gate._require(os.geteuid() == 0 and argv in ([], ["--challenge"]), "reviewed source observer required")
        raw = sys.stdin.buffer.read(1025) if argv else b""
        gate._require(len(raw) <= 1024, "oversized observation challenge")
        request = gate._parsed(raw) if argv else None
        gate._require(not argv or type(request) is dict, "missing observation challenge")
        result = _inspect(request)
    except Exception:
        result = {"state": "observation_unavailable", "switch_authorized": False}
        print(gate._encoded(result).decode())
        return 2
    print(gate._encoded(result).decode())
    return 0 if argv or result["idle"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
