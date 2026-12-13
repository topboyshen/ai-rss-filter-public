"""Systemd-owned preparation/withdrawal service for a single reviewed legacy window."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import http.client
import os
import select
from pathlib import Path
import socket
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import legacy_capture_route as routing
from scripts import legacy_feed_guard as feeds
from scripts import legacy_manual_ingress as manual
from scripts import legacy_pid_watch as watch
from scripts import legacy_producer_control as producers
from scripts import legacy_webhook_ingress as wire
from scripts import production_legacy_takeover as legacy
from services import admission_fence as gate
from services import receiver_drain_storage as disk
from services.production_migration import file_identity
from services.production_release_lock import retained_release_lock

PLAN = Path("/etc/ai-rss-filter/legacy-window.json")
REVIEW = PLAN.with_name("legacy-window-review.json")
SOCKET = "/run/ai-rss-filter-legacy/window.sock"
ACTIONS = ("pause-producers", "observe-frozen", "stage", "query", "withdraw", "finish-withdrawal")
OBSERVATION_SECONDS = 45


def source_sha256():
    paths = [__file__, routing.__file__, feeds.__file__, manual.__file__, producers.__file__, wire.__file__,
             watch.__file__, Path(__file__).with_name("legacy_freeze_owner.py"), Path(__file__).with_name("legacy_original_ingress.py"),
             Path(__file__).with_name("production_gateway_switch.py")]
    return gate._hash([legacy.source_sha256(), *(hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in paths)])


def _sealed(path):
    raw, _ = legacy.private.private_file(path, sealed=True)
    return gate._parsed(raw)


def _review():
    plan, review = _sealed(PLAN), _sealed(REVIEW)
    keys = {"operation_id", "source_sha256", "legacy_plan", "legacy_root", "release_lock", "producer_plan",
            "root", "manual", "feed_binding", "allowed_clients", "dsn", "key", "capture"}
    gate._require(os.geteuid() == 0 and set(plan) == keys and plan["source_sha256"] == source_sha256()
                  and gate.HEX64.fullmatch(plan["operation_id"]) and gate.HEX64.fullmatch(plan["feed_binding"])
                  and set(review) == {"plan_sha256", "reviewer", "scope"} and review["plan_sha256"] == gate._hash(plan)
                  and isinstance(review["reviewer"], str) and 0 < len(review["reviewer"].strip()) <= 128
                  and review["scope"] == "legacy-preparation-and-withdrawal", "independent window review required")
    return plan, review


def _existing_root(identity):
    path = Path(identity["path"])
    gate._require(file_identity(path, directory=True) == identity, "window directory changed")
    return path


def _capture_listener(plan, cap, ingress):
    """Check PID 1 and the reviewed ingress share the one actual systemd TCP listener."""
    cfg = plan["capture"]
    pid = cfg["process"]["pid"]
    proc = Path("/proc") / str(pid)
    port = cfg["listen_port"]
    expected = f"0100007F:{port:04X}".encode()
    rows = [r for r in manual._read_table(proc / "net/tcp") if r[1] == expected and r[3] == b"0A"]
    gate._require(len(rows) == 1 and int(rows[0][4].split(b":")[1], 16) == 0, "capture backlog not empty")
    inode = int(rows[0][9])
    gate._require(inode == cfg["listen_inode"] and inode in manual._sockets(proc)
                  and inode in manual._sockets(Path("/proc/1")) and legacy._process(pid) == cfg["process"]
                  and (proc / "ns/net").stat().st_ino == plan["manual"]["netns"]
                  and (proc / "exe").samefile(cfg["python"]["path"]), "capture listener or process changed")
    legacy._metadata(cfg["python"])
    argv = [cfg["python"]["path"], "-I", "-B", str(Path(wire.__file__).resolve()),
            "--journal", str(ingress.journal), "--archive", str(ingress.archive), "--operation-id", plan["operation_id"],
            "--key-file", plan["key"]["path"], "--receiver-port", str(ingress.receiver_port), "serve",
            "--listen-port", str(port), "--systemd-socket"]
    gate._require((proc / "cmdline").read_bytes() == b"\0".join(map(os.fsencode, argv)) + b"\0",
                  "capture command differs from reviewed ingress")
    api = cap.plan["containers"]["api"]
    row = cap.transport.inspect(cap.plan["docker"]["path"], api["id"])
    env = legacy.private.runtime_environment(row["Config"]["Env"])
    gate._require(legacy.container_identity(row) == api and
                  env.get("MINIFLUX_WEBHOOK_SECRET", "").strip().encode() == ingress.key,
                  "old receiver signing identity differs")


def _running_listener(spec):
    process = spec["sender"]
    manual._listeners(spec)
    task_root = Path("/proc") / str(process["pid"]) / "task"
    tasks = set()
    with os.scandir(task_root) as entries:
        for entry in entries:
            gate._require(len(tasks) < 4096, "sender thread inventory exceeds budget")
            with (task_root / entry.name / "stat").open("rb") as stream:
                raw = stream.read(8193)
            state = raw.rpartition(b") ")[2].split()
            gate._require(len(raw) <= 8192 and state and state[0] in (b"R", b"S"), "sender thread is not running")
            tasks.add(entry.name)
    gate._require(tasks and tasks == set(os.listdir(task_root)) and legacy._process(process["pid"]) == process,
                  "sender threads or process changed")


class Window:
    def __init__(self, plan, cap, release):
        self.p, self.cap, self.release = plan, cap, release
        self.root = _existing_root(plan["root"])
        self.digest = gate._hash(plan)
        self.operation = plan["operation_id"]
        self.manual = manual.ManualIngress(self.operation, plan["manual"], self.root)
        pp = plan["producer_plan"]
        self.producers = producers.ProducerControl(cap, release, pp, _existing_root(pp["state_directory"]))
        cfg, handover = plan["capture"], cap.plan["handover"]
        self.wire = wire.Ingress(_existing_root(cfg["journal"]), handover["archive"], self.operation,
                                 legacy._bound(plan["key"]).strip(), cfg["receiver_port"])
        dirs = [self.root, cap.root, self.producers.root, self.wire.journal, self.wire.archive, Path(handover["spool"])]
        gate._require(len(set(dirs)) == len(dirs) and not any(a in b.parents for a in dirs for b in dirs),
                      "window state directories overlap")
        legacy._bound(cfg["python"], executable=True)

    def _original_binding(self, *, active=False):
        self.release.check()
        self.cap.check(active=active)
        self.producers._before_term()
        gate._require(self.digest == gate._hash(_review()[0]) and self.root == _existing_root(self.p["root"]),
                      "window authorization changed")
        sender = self.cap.plan["containers"]["sender"]
        row = self.cap.transport.inspect(self.cap.plan["docker"]["path"], sender["id"])
        gate._require(legacy.container_identity(row) == sender and row["State"]["Running"] is True
                      and row["HostConfig"]["NetworkMode"] == "host" and
                      legacy._process(row["State"]["Pid"]) == self.p["manual"]["sender"],
                      "manual ingress is not bound to the old host-network sender")

    def _binding(self, *, active=False):
        self._original_binding(active=active)
        _capture_listener(self.p, self.cap, self.wire)

    def _proof(self):
        self._binding(active=True)
        # The original observer independently supplies its census; the local
        # socket and archive cannot attest to work still waiting in the sender.
        inventory, _ = self.cap.transport.handover(self.cap.plan, "prepare")
        ids, matched = self.wire.verified_receipts(self.cap.plan["handover"])
        self._binding(active=True)
        proof = gate._hash([inventory, ids, matched])
        if gate._present(self.root / "stage.intent"):
            gate._require(disk.confirm(self.root / "stage.intent") == {"plan_sha256": self.digest, "preparation": proof},
                          "sender executed or custody changed in the window")
        return proof

    def _db(self, action, *, route=False):
        import psycopg
        dsn = legacy._bound(self.p["dsn"]).decode().strip()
        with psycopg.connect(dsn, connect_timeout=3, autocommit=True) as conn:
            if route:
                return routing.route(conn, action, self.operation, self.p["feed_binding"], self.wire.key,
                                     self.wire.receiver_port, self.p["capture"]["listen_port"])
            call = {"arm": feeds.arm, "query": feeds.verify, "restore": feeds.restore}[action]
            return call(conn, self.operation, self.p["feed_binding"], allowed_clients=self.p["allowed_clients"])["state"]

    def _intent(self, action, **evidence):
        path = self.root / (action + ".intent")
        gate._require(not any(gate._present(p) for p in (path, Path(str(path) + ".pending"))),
                      "original action already attempted")
        disk.once(path, {"plan_sha256": self.digest, **evidence})

    def _healthy(self, *, original_only=False):
        binding = self._original_binding if original_only else self._binding
        binding(active=True)
        spec = self.p["manual"]
        pidfd = os.pidfd_open(spec["sender"]["pid"])
        try:
            watcher = select.poll()
            watcher.register(pidfd, select.POLLIN)
            _running_listener(spec)
            connection = http.client.HTTPConnection(spec["address"], spec["port"], timeout=2)
            try:
                connection.request("GET", "/healthcheck", headers={"Connection": "close"})
                reply = connection.getresponse()
                gate._require(reply.status == 200 and reply.read(3) == b"OK", "original sender is not healthy")
            finally:
                connection.close()
            _running_listener(spec)
            binding(active=True)
            gate._require(not watcher.poll(0), "original sender exited during health check")
        finally:
            os.close(pidfd)

    def pause_producers(self):
        self._healthy()
        gate._require(not any(self.root.iterdir()) and self._db("query") == self._db("inspect", route=True) == "open",
                      "window already active or database uncertain")
        self.producers.require_pause_time()
        self._intent("pause")
        gate._require(self.producers.hold() == "held", "producers not fully paused")
        return self.query()

    def observe_frozen(self):
        """Observe signed first-hop receipts without authorizing a route change."""
        from scripts import legacy_freeze_owner as owner
        from scripts import legacy_source_observer as source

        plan = self.cap.plan
        owner._budget(plan, self.producers, producers.FREEZE_AND_WITHDRAW_SECONDS)
        approval = _sealed(owner.REVIEW)

        def check(seconds):
            self._binding(active=True)
            gate._require(self.cap.transport.receiver_key(plan) == self.wire.key, "receiver key changed")
            gate._require(self.producers.query() == "held" and _sealed(owner.REVIEW) == approval,
                          "producer hold or freeze review changed")
            owner._unchanged(self, {"pause.intent", "freeze.intent", "freeze.complete"}, approval)
            owner._budget(plan, self.producers, seconds)

        check(producers.FREEZE_AND_WITHDRAW_SECONDS)
        evidence = source.observe_receipts(plan, self.wire)
        check(owner.THAW_AND_RESTORE_SECONDS)
        return evidence

    def stage(self):
        current = self.query()
        gate._require(current["producers"] == "held" and current["manual"] == "unattempted"
                      and current["route"] == current["feeds"] == "open"
                      and not gate._present(self.root / "finish.intent"), "fully paused producers required")
        proof = self._proof()
        self._intent("stage", preparation=proof)
        self.manual.hold()
        gate._require(self.manual.query()["pending"] == 0, "manual requests remain")
        self._proof()
        gate._require(self._db("arm", route=True) == "held", "capture route not held")
        self._proof()
        gate._require(self._db("arm") == "held", "feed guard not held")
        self._proof()
        status = self.query()
        gate._require(status["manual"] == "held" and status["producers"] == "held"
                      and status["feeds"] == status["route"] == "held", "incomplete window")
        disk.once(self.root / "stage.complete", {"plan_sha256": self.digest, "state": gate._hash(status)})
        return status

    def require_staged(self):
        self._proof()
        gate._require(not gate._present(self.root / "withdraw.intent")
                      and not gate._present(self.root / "withdraw.intent.pending")
                      and not gate._present(self.root / "finish.intent"), "window withdrawal already attempted")
        state = self.query()
        gate._require(state["manual"] == state["producers"] == state["route"] == state["feeds"] == "held"
                      and disk.confirm(self.root / "stage.complete") == {"plan_sha256": self.digest,
                                                                         "state": gate._hash(state)},
                      "completed live preparation required")

    def query(self):
        self._binding()
        gate._require(disk.confirm(self.root / "pause.intent") == {"plan_sha256": self.digest},
                      "unknown original window")
        for name in ("stage.intent", "withdraw.intent", "withdraw.complete", "finish.intent"):
            gate._require(not gate._present(self.root / (name + ".pending")), "partial window evidence")
        producer_state = (self.producers.query() if self.producers._has("hold") else "unattempted")
        if gate._present(self.root / "manual.withdraw"):
            self.manual.opened()
            barrier = "restored"
        elif gate._present(self.root / "manual.held"):
            barrier = "held" if self.manual.query()["pending"] == 0 else "draining"
        else:
            gate._require(self.manual._table() is None and not gate._present(self.root / "manual.intent")
                          and not gate._present(self.root / "manual.intent.pending"), "manual hold outcome uncertain")
            barrier = "unattempted"
        return {"manual": barrier, "producers": producer_state, "feeds": self._db("query"),
                "route": self._db("query", route=True), "deliveries": len(self.wire.roster()),
                "switch_authorized": False}

    def withdraw(self):
        gate._require(gate._present(self.root / "stage.intent"), "no staged sender barriers")
        self._proof()
        current = self.query()
        gate._require(current["manual"] != "draining", "manual requests remain")
        if current["producers"] != "unattempted":
            self.producers.withdrawal_preflight()
        self._intent("withdraw")
        for name, is_route in (("route", True), ("feeds", False)):
            if current[name] == "held":
                self._proof()
                gate._require(self._db("restore", route=is_route) == "restored", "database restoration uncertain")
        self._proof()
        if current["manual"] == "held":
            self.manual.withdraw()

        self._proof()
        disk.once(self.root / "withdraw.complete", {"plan_sha256": self.digest})
        return self.query()

    def finish_withdrawal(self):
        if any(p.name.startswith(("freeze.", "thaw.")) for p in gate._bounded_paths(self.root, 32)):
            from scripts import legacy_freeze_owner
            return legacy_freeze_owner.finish_original(self)
        current = self.query()
        if gate._present(self.root / "stage.intent"):
            gate._require(disk.confirm(self.root / "withdraw.complete") == {"plan_sha256": self.digest},
                          "frozen withdrawal incomplete")
        gate._require(current["manual"] in ("restored", "unattempted") and current["route"] in ("open", "restored")
                      and current["feeds"] in ("open", "restored"), "original barriers still held")

        def restored():
            gate._require(self._db("query", route=True) in ("open", "restored")
                          and self._db("query") in ("open", "restored") and self.manual._table() is None,
                          "original ingress not restored")
            self._healthy()

        restored()
        if current["producers"] == "unattempted":
            self._intent("finish")
        else:
            self.producers.withdrawal_preflight()
            self.producers.withdraw(restored, before_withdraw=lambda: self._intent("finish"))
        return self.query()


@contextmanager
def original_window(operation):
    plan, review = _review()
    gate._require(plan["operation_id"] == operation, "different window operation")
    lock = plan["release_lock"]
    gate._require(file_identity(lock["path"]) == lock, "release lock changed")
    with retained_release_lock(lock["path"]) as release:
        legacy._metadata(plan["legacy_plan"])
        with legacy.locked_takeover(plan["legacy_plan"]["path"], _existing_root(plan["legacy_root"])) as cap:
            gate._require(legacy._record(plan["legacy_plan"]["path"])[0] == plan["legacy_plan"]
                          and cap.plan["operation_id"] == operation and release.identity == lock
                          and review["reviewer"] != cap.plan["approved_by"], "legacy authorization differs")
            legacy._approved_observer(cap.plan, cap.plan["handover"]["supervisor"])
            yield Window(plan, cap, release)


def _observe_frozen(operation):
    from scripts import legacy_freeze_owner as owner
    from scripts.production_gateway_switch import _hard_deadline

    # Avoid taking either lock when the time is already reserved for thaw.
    # Bound only this read-only action, including lock acquisition and cleanup.
    with _hard_deadline(OBSERVATION_SECONDS):
        plan, _ = _review()
        bound = gate._parsed(legacy._bound(plan["legacy_plan"]))
        owner._require_budget(bound, plan["producer_plan"], producers.FREEZE_AND_WITHDRAW_SECONDS)
        with original_window(operation) as window:
            gate._require(window.p == plan, "window changed before observation")
            return window.observe_frozen()


def _serve_one(client):
    gate._require(os.geteuid() == 0, "local root control required")
    client.settimeout(2)
    packet = watch._receive(client, 0, 1024)
    command = gate._parsed(packet)
    gate._require(set(command) == {"action", "operation_id"} and command["action"] in ACTIONS
                  and gate.HEX64.fullmatch(command["operation_id"]), "invalid window command")
    if command["action"] == "observe-frozen":
        return gate._encoded(_observe_frozen(command["operation_id"]))
    with original_window(command["operation_id"]) as window:
        result = getattr(window, command["action"].replace("-", "_"))()
    return gate._encoded(result)


def serve(listener):
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
    while True:
        client, _ = listener.accept()
        with client:
            try:
                response = _serve_one(client)
            except Exception as error:
                response = gate._encoded({"error": type(error).__name__, "switch_authorized": False})
            try:
                client.sendall(response)
            except OSError:
                pass  # The service already completed or durably recorded the action.


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    direct = {"owner-status": "status", "freeze": "freeze", "confirm-freeze": "confirm",
              "thaw": "thaw", "confirm-resume": "resumed"}
    parser.add_argument("action", choices=("serve", *ACTIONS, *direct))
    parser.add_argument("--freeze-sha256")
    parser.add_argument("--operation-id")
    args = parser.parse_args(argv)
    if args.action in direct:
        from scripts import legacy_freeze_owner
        result = legacy_freeze_owner.control(direct[args.action], args.operation_id, args.freeze_sha256)
        print(gate._encoded(result).decode())
        return 0
    if args.action == "serve":
        gate._require(os.environ.get("LISTEN_PID") == str(os.getpid()) and os.environ.get("LISTEN_FDS") == "1",
                      "systemd control socket required")
        with socket.socket(fileno=3) as listener:
            gate._require(os.geteuid() == 0 and listener.family == socket.AF_UNIX and
                          listener.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) == socket.SOCK_SEQPACKET and
                          listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) and listener.getsockname() == SOCKET,
                          "unexpected legacy supervisor control socket")
            serve(listener)
    else:
        gate._require(args.operation_id and gate.HEX64.fullmatch(args.operation_id), "original operation required")
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
            client.settimeout(300)
            client.connect(SOCKET)
            client.sendall(gate._encoded({"action": args.action, "operation_id": args.operation_id}))
            raw = client.recv(4096)
            result = gate._parsed(raw)
        print(gate._encoded(result).decode())
        return 2 if "error" in result else 0


if __name__ == "__main__":
    raise SystemExit(main())
