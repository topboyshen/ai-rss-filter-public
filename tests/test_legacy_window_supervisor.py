"""Exercise the window state machine with disk-backed synthetic controls."""
from contextlib import ExitStack, contextmanager
import errno
import multiprocessing
import os
import signal
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import legacy_window_supervisor as supervisor
from services import admission_fence as gate
from services import receiver_drain_storage as disk


OPERATION = "a" * 64
HELD = {"manual": "held", "producers": "held", "route": "held", "feeds": "held",
        "deliveries": 0, "switch_authorized": False}
PAUSED = dict(HELD, manual="unattempted", route="open", feeds="open")
OPEN = dict(HELD, manual="restored", route="restored", feeds="restored")
RESTORED = dict(OPEN, producers="withdrawn")


class WindowFixture:
    """Only the OS, DB and independent observer adapters are replaced."""

    def __init__(self, tmp_path, monkeypatch):
        window = object.__new__(supervisor.Window)
        self.window = window
        self.state_root = disk.directory(tmp_path / "simulated_host", create=True)
        self.root = window.root = disk.directory(tmp_path / "window", create=True)
        self.legacy_root = disk.directory(tmp_path / "takeover", create=True)
        self.effects = []
        self.custody = "synthetic custody"
        self.proved = True
        self.pending = 0
        self.uncertain_body = False
        self.drop_after = None
        self.at_proof = lambda: None
        self.healthy = True
        window.operation = OPERATION
        window.digest = gate._hash(["synthetic", OPERATION])
        window.p = {"manual": {}}
        window.cap = SimpleNamespace(root=self.legacy_root, plan={"handover": {"spool": "", "archive": ""}},
                                     transport=SimpleNamespace(handover=self.observe))
        window.producers = SimpleNamespace(hold=self.hold_producers, query=lambda: self.state("producers"),
                                          withdraw=self.restore_producers, withdrawal_preflight=lambda: None,
                                          _has=lambda name: self.state("producers") != "open")
        window.manual = SimpleNamespace(hold=self.hold_manual, withdraw=self.restore_manual, opened=self.manual_open,
                                        query=lambda: {"pending": self.pending}, _table=self.table)
        window.wire = SimpleNamespace(roster=self.roster, key=b"synthetic")
        window._db = self.database
        window._healthy = self.check_healthy
        window._binding = lambda **_: supervisor.producers.ProducerControl._before_term(window)
        monkeypatch.setattr(supervisor.manual, "_listeners", lambda _: 0)
        monkeypatch.setattr(supervisor.legacy.custody, "_roster", lambda _: [])
        monkeypatch.setattr(supervisor.legacy.custody, "reconcile", lambda *_: None)

    def state(self, name):
        path = self.state_root / name
        return disk.confirm(path) if path.exists() else "open"

    def change(self, name, value):
        disk.write(self.state_root / name, value)
        self.effects.append((name, value))
        if self.drop_after == (name, value):
            raise ConnectionError("synthetic control lost its acknowledgment")

    def observe(self, _plan, phase):
        self.at_proof()
        assert phase == "prepare"
        gate._require(self.proved, "independent proof unavailable")
        return gate._hash([self.custody, OPERATION]), gate._hash(["synthetic observation", os.urandom(16).hex()])

    def roster(self):
        gate._require(not self.uncertain_body, "original incomplete")
        return []

    def database(self, action, *, route=False):
        name = "route" if route else "feeds"
        if action in ("arm", "restore"):
            self.change(name, "held" if action == "arm" else "restored")
        return self.state(name)

    def hold_manual(self):
        disk.once(self.root / "manual.intent", OPERATION)
        self.change("manual", "held")
        disk.once(self.root / "manual.held", OPERATION)

    def restore_manual(self):
        disk.once(self.root / "manual.withdraw", OPERATION)
        self.change("manual", "restored")

    def table(self):
        return 1 if self.state("manual") == "held" else None

    def manual_open(self):
        gate._require(self.table() is None, "manual ingress restoration unconfirmed")

    def check_healthy(self):
        gate._require(self.healthy, "original sender not healthy")

    def hold_producers(self):
        self.check_healthy()
        self.change("producers", "held")
        return "held"

    def restore_producers(self, restored):
        restored()
        self.check_healthy()
        assert all(self.state(name) in ("open", "restored") for name in ("manual", "route", "feeds"))
        self.change("producers", "withdrawn")

    def pause(self):
        assert self.window.pause_producers() == PAUSED

    def freeze_and_stage(self):
        self.pause()
        self.healthy = False
        assert self.window.stage() == HELD


@pytest.fixture
def guard(tmp_path, monkeypatch):
    return WindowFixture(tmp_path, monkeypatch)


def test_stage_and_withdraw_order_and_read_only_query(guard):
    window = guard.window
    guard.freeze_and_stage()
    assert window.query() == HELD
    assert guard.effects == [("producers", "held"), ("manual", "held"), ("route", "held"), ("feeds", "held")]
    assert window.withdraw() == OPEN
    assert window.query() == OPEN and (guard.root / "withdraw.complete").exists()
    assert guard.effects[4:] == [("route", "restored"), ("feeds", "restored"), ("manual", "restored")]
    with pytest.raises(gate.AdmissionError, match="not healthy"):
        window.finish_withdrawal()
    assert window.query() == OPEN
    guard.healthy = True
    assert window.finish_withdrawal() == RESTORED
    assert guard.effects[7:] == [("producers", "withdrawn")]


def test_pause_only_can_withdraw_while_original_healthy(guard):
    guard.healthy = False
    with pytest.raises(gate.AdmissionError, match="not healthy"):
        guard.window.pause_producers()
    assert not list(guard.root.iterdir()) and not guard.effects
    guard.healthy = True
    guard.pause()
    assert guard.window.finish_withdrawal() == dict(PAUSED, producers="withdrawn")
    assert guard.effects == [("producers", "held"), ("producers", "withdrawn")]


def test_stage_requires_prior_producer_pause(guard):
    with pytest.raises((gate.AdmissionError, FileNotFoundError)):
        guard.window.stage()
    assert not list(guard.root.iterdir()) and not guard.effects


@pytest.mark.parametrize(("problem", "error"), [("proof", "independent proof"), ("body", "original incomplete")])
def test_proof_and_originals_precede_any_change(guard, problem, error):
    guard.pause()
    guard.proved = problem != "proof"
    guard.uncertain_body = problem == "body"
    with pytest.raises(gate.AdmissionError, match=error):
        guard.window.stage()
    assert not (guard.root / "stage.intent").exists() and guard.effects == [("producers", "held")]


def test_active_connection_blocks_other_controls_and_withdrawal(guard):
    guard.pause()
    guard.pending = 1
    with pytest.raises(gate.AdmissionError, match="manual requests remain"):
        guard.window.stage()
    assert guard.window.query()["manual"] == "draining"
    with pytest.raises(gate.AdmissionError, match="manual requests remain"):
        guard.window.withdraw()
    assert not (guard.root / "withdraw.intent").exists()
    assert guard.effects == [("producers", "held"), ("manual", "held")]
    guard.pending = 0
    assert guard.window.withdraw() == dict(OPEN, route="open", feeds="open")


def test_partial_manual_install_requires_query_and_cannot_reopen(guard):
    guard.pause()
    guard.drop_after = ("manual", "held")
    with pytest.raises(ConnectionError):
        guard.window.stage()
    for action in (guard.window.query, guard.window.withdraw):
        with pytest.raises(gate.AdmissionError, match="manual hold outcome uncertain"):
            action()
    with pytest.raises(gate.AdmissionError):
        guard.window.stage()
    assert guard.effects == [("producers", "held"), ("manual", "held")]


def test_withdraw_ack_loss_is_not_retried(guard):
    guard.freeze_and_stage()
    guard.drop_after = ("route", "restored")
    with pytest.raises(ConnectionError):
        guard.window.withdraw()
    assert guard.window.query() == dict(HELD, route="restored")
    with pytest.raises(gate.AdmissionError, match="already attempted"):
        guard.window.withdraw()
    assert guard.effects[4:] == [("route", "restored")]
    guard.healthy = True
    with pytest.raises((gate.AdmissionError, FileNotFoundError)):
        guard.window.finish_withdrawal()
    assert guard.window.query()["producers"] == "held"


@pytest.mark.parametrize(("obstacle", "error"), [("incomplete", "original incomplete"), ("term", "termination")])
def test_unresolved_original_or_term_intent_prevents_withdrawal(guard, obstacle, error):
    guard.freeze_and_stage()
    if obstacle == "incomplete":
        guard.uncertain_body = True
    else:
        disk.once(guard.legacy_root / "sender.term.intent.json", {"operation_id": OPERATION})
    with pytest.raises(gate.AdmissionError, match=error):
        guard.window.withdraw()
    assert not (guard.root / "withdraw.intent").exists() and len(guard.effects) == 4


def _request(path, packet, *, wait=True):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
        client.settimeout(5)
        client.connect(path)
        client.sendall(packet)
        return gate._parsed(client.recv(4096)) if wait else None


def _stop(process):
    process.terminate()
    process.join(timeout=5)
    assert not process.is_alive()


@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0, reason="real root SO_PEERCRED required")
def test_disconnect_restart_and_invalid_commands(guard, monkeypatch):
    ctx = multiprocessing.get_context("fork")
    entered, proceed = ctx.Event(), ctx.Event()

    def wait_at_proof():
        entered.set()
        assert proceed.wait(5)

    guard.at_proof = wait_at_proof

    @contextmanager
    def original(operation):
        gate._require(operation == OPERATION, "different operation")
        yield guard.window

    monkeypatch.setattr(supervisor, "original_window", original)
    with tempfile.TemporaryDirectory(prefix="rss-socket-") as short, socket.socket(
            socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        address = short + "/window"
        listener.bind(address)
        listener.listen(4)
        stage = gate._encoded({"action": "stage", "operation_id": OPERATION})
        query = gate._encoded({"action": "query", "operation_id": OPERATION})
        child = ctx.Process(target=supervisor.serve, args=(listener,))
        child.start()
        try:
            assert _request(address, gate._encoded({"action": "pause-producers", "operation_id": OPERATION})) == PAUSED
            _request(address, stage, wait=False)
            assert entered.wait(5)
            assert not (guard.root / "stage.intent").exists()
            proceed.set()
            assert _request(address, query) == HELD
        finally:
            _stop(child)
        original_files = {path: (path.read_bytes(), path.stat().st_mtime_ns)
                          for root in (guard.root, guard.state_root) for path in root.iterdir()}
        # The parent owns the socket across service restarts, as systemd does.
        restarted = ctx.Process(target=supervisor.serve, args=(listener,))
        restarted.start()
        try:
            assert _request(address, query) == HELD
            for packet in (stage, gate._encoded({"action": "finish-withdrawal", "operation_id": OPERATION}),
                           b"{}", query + b" " * 1024,
                           gate._encoded({"action": "switch", "operation_id": OPERATION}),
                           gate._encoded({"action": "withdraw", "operation_id": "b" * 64})):
                result = _request(address, packet)
                assert result.get("error") and result["switch_authorized"] is False
            assert _request(address, query) == HELD
            assert original_files == {path: (path.read_bytes(), path.stat().st_mtime_ns)
                                      for root in (guard.root, guard.state_root) for path in root.iterdir()}
        finally:
            _stop(restarted)


def test_execution_or_custody_change_blocks_withdrawal(guard):
    guard.freeze_and_stage()
    guard.custody = "different frozen sender generation"
    with pytest.raises(gate.AdmissionError, match="executed or custody changed"):
        guard.window.withdraw()
    assert not (guard.root / "withdraw.intent").exists()


def test_overdue_timer_prevents_reopening_ingress(guard):
    guard.freeze_and_stage()
    def overdue():
        raise gate.AdmissionError("original timer overdue")
    guard.window.producers.withdrawal_preflight = overdue
    with pytest.raises(gate.AdmissionError, match="overdue"):
        guard.window.withdraw()
    assert guard.window.query() == HELD
    assert not (guard.root / "withdraw.intent").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="original sender binding uses Linux procfs")
@pytest.mark.parametrize(("status", "body", "fault"), [
    (200, "OK", ""), (503, "OK", ""), (200, "OKextra", ""),
    (200, "OK", "replaced"), (200, "OK", "stopped"),
    (200, "OK", "127.0.0.1"), (200, "OK", "0.0.0.0"), (200, "OK", "::1"),
])
def test_health_checks_only_exact_bound_listener_and_read_only_path(tmp_path, status, body, fault):
    # A fresh interpreter owns exactly one listening socket in this fixture.
    program = """
import socket, sys
server = socket.create_server(("127.0.0.1", 0), reuse_port=True)
print(server.getsockname()[1], flush=True)
conn, _ = server.accept()
stream = conn.makefile("rb")
request = stream.readline().strip()
while stream.readline().strip():
    pass
open(sys.argv[3], "wb").write(request)
body = sys.argv[2].encode()
conn.sendall(b"HTTP/1.1 " + sys.argv[1].encode() + b" Synthetic\\r\\nContent-Length: " +
             str(len(body)).encode() + b"\\r\\nConnection: close\\r\\n\\r\\n" + body)
sys.stdin.buffer.read()
"""
    recorded = tmp_path / "request"
    with ExitStack() as stack:
        child = stack.enter_context(subprocess.Popen(
            [sys.executable, "-I", "-u", "-c", program, str(status), body, str(recorded)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE))
        try:
            port = int(child.stdout.readline())
            if fault in ("127.0.0.1", "0.0.0.0", "::1"):
                family = socket.AF_INET6 if fault == "::1" else socket.AF_INET
                try:
                    stack.enter_context(socket.create_server((fault, port), family=family, reuse_port=True))
                except OSError as error:
                    if family == socket.AF_INET6 and error.errno in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
                        pytest.skip("IPv6 unavailable")
                    raise
            if fault == "stopped":
                os.kill(child.pid, signal.SIGSTOP)
                assert os.WIFSTOPPED(os.waitpid(child.pid, os.WUNTRACED)[1])
            process = supervisor.legacy._process(child.pid)
            process["start_ticks"] += int(fault == "replaced")
            window = object.__new__(supervisor.Window)
            window.p = {"manual": {"sender": process, "address": "127.0.0.1", "port": port,
                                   "netns": Path("/proc/self/ns/net").stat().st_ino}}
            checked = []
            window._binding = lambda *, active: checked.append(active)
            if status == 200 and body == "OK" and not fault:
                window._healthy()
                assert checked == [True, True]
            else:
                with pytest.raises(gate.AdmissionError):
                    window._healthy()
            if fault:
                assert not recorded.exists()
            else:
                assert recorded.read_bytes() == b"GET /healthcheck HTTP/1.1"
        finally:
            child.kill()


def test_live_takeover_needs_completed_original_window(guard):
    from scripts import production_legacy_takeover as takeover

    fake = SimpleNamespace(plan={"handover": {}}, check=lambda **_: None)
    with pytest.raises(gate.AdmissionError, match="reviewed live preparation"):
        takeover.LegacyTakeover.stop(fake)
    guard.window.pause_producers()
    guard.window.stage()
    guard.window.require_staged()
    guard.window.withdraw()
    with pytest.raises(gate.AdmissionError, match="withdrawal already attempted"):
        guard.window.require_staged()
