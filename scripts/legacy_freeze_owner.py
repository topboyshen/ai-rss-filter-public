"""One-shot, pre-route freeze and withdrawal. Never certifies custody or sends TERM."""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
import secrets
import select
import signal
import socket
import sys
import time

from scripts import legacy_frozen_witness as witness
from scripts import legacy_pid_watch as watch
from scripts import legacy_window_supervisor as supervisor
from scripts import production_legacy_takeover as legacy
from scripts.legacy_producer_control import FREEZE_AND_WITHDRAW_SECONDS, PRODUCER_CHANGE_SECONDS
from services import admission_fence as gate
from services import receiver_drain_storage as disk

ENROLLMENT = Path("/run/ai-rss-legacy-enrollment2")
RUNTIME = Path("/run/ai-rss-legacy-owner")
REVIEW = Path("/etc/ai-rss-filter/legacy-freeze.json")
SCOPE = "pre-route-freeze-and-withdraw-v1"
THAW_AND_RESTORE_SECONDS = 380
need = gate._require


def _boot_ns():
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)


def _registration():
    disk.directory(ENROLLMENT)
    plan = supervisor._sealed(ENROLLMENT / "participants")
    watch.validate(plan)
    doc = supervisor._sealed(ENROLLMENT / "registration")
    reg = doc["registration"]
    source = hashlib.sha256(Path(watch.__file__).read_bytes()).hexdigest()
    need(reg["scope"] == watch.SCOPE and reg["binding"] == watch.digest(plan) and reg["boot"] == plan["boot"]
         and reg["sources"]["source"] == source == plan["source_sha256"]
         and reg["sources"]["producer"] == plan["producer_sha256"] and reg["pidfds"] == len(watch.ROLES)
         and reg["window_authorized"] is reg["switch_authorized"] is False, "watch registration differs")
    return plan, doc


def _threads(pid, *, stopped):
    """Reject traced tasks and pending signals, including shared pending TERM."""
    root = Path("/proc") / str(pid) / "task"
    names = set()
    with os.scandir(root) as tasks:
        for task in tasks:
            need(len(names) < 4096, "sender task budget exceeded")
            names.add(task.name)
            data = watch.read(Path(task.path) / "status", 65536)
            fields = {}
            for line in data.splitlines():
                key, _, value = line.partition(b":")
                need(key not in fields, "duplicate task field")
                fields[key] = value.split()
            need(fields[b"State"][0] in ((b"T",) if stopped else (b"S", b"R"))
                 and fields[b"Tgid"] == [str(pid).encode()] and fields[b"Pid"] == [task.name.encode()]
                 and fields[b"TracerPid"] == [b"0"] and all(len(fields[k]) == 1 and int(fields[k][0], 16) == 0
                 for k in (b"SigPnd", b"ShdPnd")), "sender tasks or pending signals unsafe")
    need(names and names == set(os.listdir(root)), "sender task set changed")


def _budget(plan, producers, seconds):
    _require_budget(plan, producers.p, seconds)


def _require_budget(plan, producer_plan, seconds):
    until = min(row["next_us"] for row in producer_plan["timers"].values()) / 1_000_000
    now = time.time()
    need(plan["not_before"] <= now and now + seconds < min(plan["expires_at"], until),
         "insufficient time for reviewed withdrawal")


def _unchanged(window, expected, approval):
    """No dependency on an idle sender or on an empty new ingress journal."""
    from scripts import legacy_original_ingress as original
    need(set(p.name for p in gate._bounded_paths(window.root, 32)) == expected
         and disk.confirm(window.root / "pause.intent") == {"plan_sha256": window.digest},
         "unconfirmed pause or route preparation already attempted")
    need(window.manual._table() is None and original.verify(window) == approval["original_ingress_sha256"],
         "original barriers changed")


class Owner:
    def __init__(self, stack):
        self.plan, self.enrollment = _registration()
        self.peer = legacy._process(os.getpid())
        self.pid = self.plan["participants"]["sender"]["pid"]
        self.fd = os.pidfd_open(self.pid)
        stack.callback(os.close, self.fd)
        self.poll = select.poll()
        self.poll.register(self.fd, select.POLLIN)
        self.target = legacy._process(self.pid)
        self.state = "standby"
        self.intent = self.freeze_record = self.epoch = self.active = self.unsent_thaw = None
        self._live()
        self._witness(None)
        _threads(self.pid, stopped=False)

    def _live(self):
        need(not self.poll.poll(0) and legacy._process(self.pid) == self.target
             and legacy._process(os.getpid()) == self.peer and _registration() == (self.plan, self.enrollment),
             "owner, watch or enrolled participants changed")

    def _witness(self, epoch):
        self._live()
        reg = self.enrollment["registration"]
        peer = reg["supervisor"]
        need(peer["uid"] != 0 and legacy._process(peer["pid"]) == peer and watch.ADDRESS2.is_socket()
             and watch.ADDRESS2.lstat().st_ino == reg["socket"], "watch replaced")
        report = watch.query(watch.ADDRESS2, peer, reg["binding"])
        initial = self.enrollment["status"]
        need(report["started_ns"] == initial["started_ns"] and report["samples"] > initial["samples"]
             and report["scheduling_epoch_sha256"] == epoch, "watch epoch differs")
        if epoch is not None:
            need(report["stopped_since_ns"] >= self.intent["at_ns"], "stop predates owner intent")
        self._live()
        return report

    def _permit(self):
        # Absence or replacement must fail before even acquiring production locks.
        approval = supervisor._sealed(REVIEW)
        plan, review = supervisor._review()
        original = approval["original_ingress_sha256"]
        need(gate.HEX64.fullmatch(original) and approval == {"original_ingress_sha256": original, "scope": SCOPE, "owner": self.peer, "enrollment": gate._hash(self.enrollment),
                          "window": gate._hash(plan), "reviewer": review["reviewer"]}
             and (self.active is None or self.active == approval), "independent freeze review required")
        return approval, plan

    def _authorized(self, window, approval):
        plan = window.cap.plan
        spec = plan["handover"]
        need(self._permit() == (approval, window.p) and spec["supervisor"] == self.peer
             and spec["socket"] == str(RUNTIME / "observer") and window.p["manual"]["sender"] == self.target,
             "different window, owner or sender")
        legacy._approved_observer(plan, self.peer)
        window._original_binding(active=True)
        need(window.producers.query() == "held", "producers not held")
        window.producers.withdrawal_preflight()
        states = window.cap._containers()
        need(all(row["running"] is True and row["status"] == "running" for row in states.values()),
             "original participants must still be running")
        enrolled = self.plan["participants"]
        for role, expected in plan["containers"].items():
            row = window.cap.transport.inspect(plan["docker"]["path"], expected["id"])
            need(legacy.container_identity(row) == expected and row["State"]["Pid"] == enrolled[role]["pid"],
                 "unregistered participant")
        need(plan["cron"]["daemon"] == legacy._process(enrolled["cron"]["pid"]), "cron changed")
        self._live()

    def _before_signal(self, window, approval, *, stopped):
        window.release.check()
        window.cap.check(active=True)
        window.producers._before_term()
        need(self._permit()[0] == approval, "freeze permission changed")
        _budget(window.cap.plan, window.producers, 350 if stopped else 470)
        self._live()
        _threads(self.pid, stopped=stopped)
        if stopped:
            need(witness._task_epoch(self.sender) == self.epoch, "freeze interrupted")
        need(not self.poll.poll(0), "original process exited")

    def _held(self):
        need(self.epoch is not None and self.state == "frozen", "no live owned freeze")
        need(witness._task_epoch(self.sender) == self.epoch, "sender resumed")
        report = self._witness(self.epoch)
        _threads(self.pid, stopped=True)
        need(witness._task_epoch(self.sender) == self.epoch, "sender executed during observation")
        return report

    def _freeze(self, window, approval):
        need(self.state == "standby", "cannot repeat freeze")
        _budget(window.cap.plan, window.producers, FREEZE_AND_WITHDRAW_SECONDS)
        self._authorized(window, approval)
        window._healthy()
        need(window._db("query") == window._db("inspect", route=True) == "open", "original database not open")
        _unchanged(window, {"pause.intent"}, approval)
        with Path(f"/proc/{self.pid}/exe").open("rb") as stream:
            need(0 < os.fstat(stream.fileno()).st_size <= 128 * 1024**2
                 and hashlib.file_digest(stream, "sha256").hexdigest() == legacy.custody.idle.BINARY_SHA256,
                 "unknown Miniflux binary")
        self._witness(None)
        _threads(self.pid, stopped=False)
        self.active = approval
        self.legacy_plan = window.cap.plan
        self.state = "freeze-intent"
        self.intent = {"plan_sha256": window.digest, "approval": gate._hash(approval), "at_ns": _boot_ns()}
        disk.once(window.root / "freeze.intent", self.intent)
        try:
            self._before_signal(window, approval, stopped=False)
        except Exception:
            # No syscall was attempted. Only this still-live owner may attest to that.
            self._witness(None)
            _threads(self.pid, stopped=False)
            disk.once(window.root / "freeze.unsent", {"intent": gate._hash(self.intent)})
            self.state = "cancelled"
            raise
        self.state = "stop-uncertain"
        signal.pidfd_send_signal(self.fd, signal.SIGSTOP)
        self.state = "stop-sent"
        deadline = time.monotonic() + 2
        while True:
            try:
                _threads(self.pid, stopped=True)
                break
            except gate.AdmissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        self._confirm(window, approval)

    def _confirm(self, window, approval):
        # Read back a sent STOP in this same live owner. Never emit a second STOP.
        need(self.state == "stop-sent" and window.cap.plan == self.legacy_plan and self.active == approval
             and disk.confirm(window.root / "freeze.intent") == self.intent, "no owned stop to confirm")
        sender = window.cap.transport._sender(window.cap.plan)
        epoch = witness._task_epoch(sender)
        need(sender["process"] == self.target and self.epoch in (None, epoch), "different frozen sender")
        self.sender, self.epoch = sender, epoch
        observed = self._witness(epoch)
        _threads(self.pid, stopped=True)
        need(witness._task_epoch(sender) == epoch, "sender executed during confirmation")
        if self.freeze_record is None:
            self.freeze_record = {"intent": gate._hash(self.intent), "sender": gate._hash(sender),
                                  "epoch": epoch, "watch": observed, "at_ns": _boot_ns()}
        disk.once(window.root / "freeze.complete", self.freeze_record)
        self.state = "frozen"

    def _thaw(self, window, approval):
        self._held()
        need(window.cap.plan == self.legacy_plan and self.active == approval, "different freeze")
        self._authorized(window, approval)
        need(window.cap.transport._sender(window.cap.plan) == self.sender, "original executable or tasks changed")
        names = {"pause.intent", "freeze.intent", "freeze.complete"}
        if self.unsent_thaw is not None:
            names.add("thaw.intent")
            need(disk.confirm(window.root / "thaw.intent") == self.unsent_thaw, "changed unsent intent")
        _unchanged(window, names, approval)
        need(disk.confirm(window.root / "freeze.complete") == self.freeze_record
             and disk.confirm(window.root / "freeze.intent") == self.intent, "withdrawal evidence changed")
        _budget(window.cap.plan, window.producers, THAW_AND_RESTORE_SECONDS)
        self._held()
        self._before_signal(window, approval, stopped=True)
        if self.unsent_thaw is None:
            pending = {"freeze": gate._hash(self.freeze_record), "at_ns": _boot_ns()}
            disk.once(window.root / "thaw.intent", pending)
            self.unsent_thaw = pending
        self._before_signal(window, approval, stopped=True)
        self.thaw_intent, self.unsent_thaw = self.unsent_thaw, None
        self.state = "resume-uncertain"
        signal.pidfd_send_signal(self.fd, signal.SIGCONT)
        self.state = "resume-sent"
        self._resumed(window, approval)

    def _resumed(self, window, approval):
        need(self.state == "resume-sent" and window.cap.plan == self.legacy_plan and self.active == approval
             and disk.confirm(window.root / "thaw.intent") == self.thaw_intent, "no owned resume to confirm")
        window._healthy(original_only=True)
        _threads(self.pid, stopped=False)
        self._live()
        disk.once(window.root / "thaw.complete", {"intent": gate._hash(self.thaw_intent)})
        self.state = "resumed"

    def admin(self, request):
        action = request["action"]
        fields = {"action", "challenge"}
        if action != "status":
            fields.add("operation_id")
        if action == "thaw":
            fields.add("freeze_sha256")
            need(self.state == "frozen" and self.freeze_record is not None
                 and request["freeze_sha256"] == gate._hash(self.freeze_record), "confirmed freeze required")
        need(action in ("status", "freeze", "confirm", "thaw", "resumed")
             and gate.HEX64.fullmatch(request["challenge"]) and set(request) == fields, "invalid owner request")
        if action != "status":
            approval, plan = self._permit()
            need(request["operation_id"] == plan["operation_id"], "different operation")
            with supervisor.original_window(plan["operation_id"]) as window:
                getattr(self, "_" + action)(window, approval)
        if self.state in ("standby", "cancelled"):
            self._witness(None)
            _threads(self.pid, stopped=False)
        if self.state == "frozen":
            self._held()
        if self.state == "resumed":
            self._live()
            _threads(self.pid, stopped=False)
        return dict(request, state=self.state, owner=self.peer, enrollment=gate._hash(self.enrollment),
                    epoch=self.epoch, switch_authorized=False, approval=gate._hash(self.active),
                    freeze_sha256=gate._hash(self.freeze_record) if self.state in ("frozen", "resumed") else None,
                    thaw_sha256=gate._hash(self.thaw_intent) if self.state == "resumed" else None)

    def census(self, request):
        # Caller already holds both locks. No nested lock or self-challenge.
        need(self.state == "frozen" and self.freeze_record is not None, "no confirmed freeze")
        approval, selected = self._permit()
        plan = self.legacy_plan
        spec = plan["handover"]
        need(approval == self.active and request["phase"] in ("prepare", "preflight", "sender")
             and gate.HEX64.fullmatch(request["challenge"]) and request == {
                 "scope": "read-stopped-scheduler", "operation_id": plan["operation_id"],
                 "plan_sha256": gate._hash(plan), "generation": spec["generation"],
                 "challenge": request["challenge"], "phase": request["phase"]}, "invalid census request")
        legacy._approved_observer(plan, self.peer)
        legacy._metadata(selected["legacy_plan"])
        root = supervisor._existing_root(selected["root"])
        need(set(p.name for p in gate._bounded_paths(root, 32)) == {"pause.intent", "freeze.intent", "freeze.complete"}
             and disk.confirm(root / "freeze.complete") == self.freeze_record
             and disk.confirm(root / "freeze.intent") == self.intent, "freeze no longer available")
        self._held()
        need(plan["not_before"] <= time.time() < plan["expires_at"], "freeze review expired")
        return dict(request, state="frozen", sender_sha256=gate._hash(self.sender), scheduling_epoch_sha256=self.epoch)


def finish_original(window):
    """Only the existing privileged window supervisor may restore the producers."""
    root = window.root
    intent, approval = disk.confirm(root / "freeze.intent"), supervisor._sealed(REVIEW)
    peer = window.cap.plan["handover"]["supervisor"]
    need(approval["scope"] == SCOPE and approval["window"] == window.digest and approval["owner"] == peer
         and intent["approval"] == gate._hash(approval) and intent["plan_sha256"] == window.digest,
         "different withdrawal")
    if gate._present(root / "freeze.unsent"):
        need(disk.confirm(root / "freeze.unsent") == {"intent": gate._hash(intent)}, "unknown cancelled stop")
        names = {"pause.intent", "freeze.intent", "freeze.unsent"}
        expected = dict(state="cancelled", epoch=None, freeze_sha256=None, thaw_sha256=None)
    else:
        names = {"pause.intent", "freeze.intent", "freeze.complete", "thaw.intent", "thaw.complete"}
        frozen = disk.confirm(root / "freeze.complete")
        thaw = disk.confirm(root / "thaw.intent")
        need(frozen["intent"] == gate._hash(intent) and thaw["freeze"] == gate._hash(frozen)
             and disk.confirm(root / "thaw.complete") == {"intent": gate._hash(thaw)}, "unknown thaw")
        expected = dict(state="resumed", epoch=frozen["epoch"], freeze_sha256=gate._hash(frozen),
                        thaw_sha256=gate._hash(thaw))

    def restored():
        need(supervisor._sealed(REVIEW) == approval, "changed withdrawal review")
        _unchanged(window, names, approval)
        window._healthy(original_only=True)
        request = {"action": "status", "challenge": secrets.token_hex(32)}
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
            client.settimeout(2)
            client.connect(str(RUNTIME / "control"))
            report = legacy.custody._response(client, peer, request)
        need(report == dict(request, owner=peer, switch_authorized=False, enrollment=approval["enrollment"],
                            approval=gate._hash(approval), **expected), "owner did not confirm withdrawal")

    def record_finish():
        _budget(window.cap.plan, window.producers, PRODUCER_CHANGE_SECONDS)
        window._intent("finish")
        names.add("finish.intent")

    restored()
    window.producers.withdrawal_preflight()
    need(window.producers.withdraw(restored, before_withdraw=record_finish) == "withdrawn",
         "producer restoration unconfirmed")
    restored()
    disk.once(root / "finish.complete", {"plan_sha256": window.digest})
    return {"producers": "withdrawn", "manual": "unattempted", "feeds": "open", "route": "open",
            "switch_authorized": False}


def control(action, operation, receipt):
    """Use the approved running peer. Never take its locks from this client."""
    selected, review = supervisor._review()
    spec = selected["legacy_plan"]
    legacy._bound(spec)
    plan, _, _ = legacy.load_plan(spec["path"])
    legacy._metadata(spec)
    peer = plan["handover"]["supervisor"]
    need(review["reviewer"] != plan["approved_by"] and selected["operation_id"] == operation == plan["operation_id"]
         and plan["handover"]["socket"] == str(RUNTIME / "observer"), "wrong owner operation")
    legacy._approved_observer(plan, peer)
    request = {"action": action, "challenge": secrets.token_hex(32)}
    if action != "status":
        request["operation_id"] = operation
    if action == "thaw":
        need(isinstance(receipt, str) and gate.HEX64.fullmatch(receipt), "freeze receipt required")
        request["freeze_sha256"] = receipt
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
        client.settimeout(60)
        client.connect(str(RUNTIME / "control"))
        answer = legacy.custody._response(client, peer, request)
    legacy._approved_observer(plan, peer)
    need(all(answer.get(k) == v for k, v in request.items()) and answer.get("owner") == peer
         and answer.get("switch_authorized") is False, "owner outcome uncertain, query status")
    return answer


def serve_one(client, handler):
    client.settimeout(0.5)
    try:
        packet = watch._receive(client, 0, 2048)
        request = gate._parsed(packet)
        need(gate._encoded(request) == packet, "noncanonical command")
        answer = handler(request)
    except Exception as error:
        answer = {"error": type(error).__name__, "switch_authorized": False}
    try:
        client.sendall(gate._encoded(answer))
    except OSError:
        pass  # Never release a freeze or repeat a mutation when the operator disconnects.


def main():
    need(os.geteuid() == 0 and os.getppid() == 1 and len(sys.argv) == 1 and sys.flags.isolated
         and sys.flags.no_site and sys.dont_write_bytecode, "dedicated isolated service required")
    os.umask(0o077)
    disk.directory(RUNTIME)
    with ExitStack() as stack:
        owner = Owner(stack)
        handlers = {}
        for name, handler in (("control", owner.admin), ("observer", owner.census)):
            listener = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET))
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
            listener.bind(str(RUNTIME / name))
            listener.listen(4)
            handlers[listener] = handler
        while True:
            ready, _, _ = select.select(list(handlers), [], [], 0.5)
            if owner.state == "frozen":
                try:
                    owner._held()
                except Exception:
                    # The next challenge must independently validate the same
                    # watch, pidfd and epoch. A timeout cannot authorize release.
                    pass
            for listener in ready:
                client, _ = listener.accept()
                with client:
                    serve_one(client, handlers[listener])
