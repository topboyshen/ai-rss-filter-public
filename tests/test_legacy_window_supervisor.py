"""Exercise the window state machine with disk-backed synthetic controls."""
from contextlib import ExitStack, contextmanager
import errno
import multiprocessing
import os
import signal
import socket
import subprocess
import sys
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
                                          require_pause_time=lambda: None,
                                          withdraw=self.restore_producers, withdrawal_preflight=lambda: None,
                                          _has=lambda name: self.state("producers") != "open")
        window.manual = SimpleNamespace(hold=self.hold_manual, withdraw=self.restore_manual, opened=self.manual_open,
                                        query=lambda: {"pending": self.pending}, _table=self.table)
        window.wire = SimpleNamespace(roster=self.roster, key=b"synthetic",
                                      verified_receipts=lambda spec: (self.roster(), gate._hash(spec)))
        window._db = self.database
        window._healthy = self.check_healthy
        window._binding = lambda **_: supervisor.producers.ProducerControl._before_term(window)
        monkeypatch.setattr(supervisor.manual, "_listeners", lambda _: 0)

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

    def restore_producers(self, restored, *, before_withdraw):
        restored()
        self.check_healthy()
        assert all(self.state(name) in ("open", "restored") for name in ("manual", "route", "feeds"))
        self.window.producers.withdrawal_preflight()
        before_withdraw()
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


def test_late_restoration_veto_leaves_no_finish_intent(guard):
    guard.pause()
    checks = iter([True, False])
    guard.window.producers.withdrawal_preflight = lambda: gate._require(next(checks), "late veto")
    with pytest.raises(gate.AdmissionError, match="late veto"):
        guard.window.finish_withdrawal()
    assert not (guard.root / "finish.intent").exists()
    assert guard.effects == [("producers", "held")]


def test_cancel_pause_before_producer_changes_does_not_install_anything(guard):
    guard.window._intent("pause")
    assert guard.window.finish_withdrawal() == dict(PAUSED, producers="unattempted")
    assert not guard.effects
    with pytest.raises(gate.AdmissionError, match="already attempted"):
        guard.window.finish_withdrawal()


def test_short_pause_window_leaves_no_intent_or_effect(guard):
    def expired():
        raise gate.AdmissionError("withdrawal time")

    guard.window.producers.require_pause_time = expired
    with pytest.raises(gate.AdmissionError, match="withdrawal time"):
        guard.window.pause_producers()
    assert not guard.effects and not list(guard.root.iterdir())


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


@pytest.fixture
def control_socket(tmp_path, monkeypatch):
    # sun_path also has to fit inside deeply nested release-test directories.
    monkeypatch.chdir(tmp_path)
    return "control.sock"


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
def test_disconnect_restart_and_invalid_commands(guard, monkeypatch, control_socket):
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
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        address = control_socket
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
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


def test_new_transport_cannot_replace_the_persisted_preparation_epoch(guard):
    guard.freeze_and_stage()
    prior = (guard.root / "stage.intent").read_bytes()
    guard.window.cap.transport = SimpleNamespace(handover=guard.observe)
    guard.window.require_staged()
    guard.custody = "same process resumed and frozen again"
    with pytest.raises(gate.AdmissionError, match="executed or custody changed"):
        guard.window.require_staged()
    assert prior == (guard.root / "stage.intent").read_bytes()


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


def test_review_rejects_changed_plan_and_wrong_scope(tmp_path, monkeypatch):
    keys = ("legacy_plan", "legacy_root", "release_lock", "producer_plan", "root", "manual",
            "allowed_clients", "dsn", "key", "capture")
    plan = dict.fromkeys(keys)
    plan.update(operation_id=OPERATION, feed_binding="f" * 64, source_sha256=supervisor.source_sha256())
    decision = dict(scope="legacy-preparation-and-withdrawal", reviewer="independent", plan_sha256=gate._hash(plan))
    for name, data in (("PLAN", plan), ("REVIEW", decision)):
        path = tmp_path / name
        path.write_bytes(gate._encoded(data))
        path.chmod(0o400)
        monkeypatch.setattr(supervisor, name, path)
    # Keep the OS checks on both sealed files under the real test user.
    monkeypatch.setattr(supervisor, "os", SimpleNamespace(geteuid=lambda: 0))
    assert supervisor._review() == (plan, decision)
    for path, data in ((supervisor.REVIEW, dict(decision, scope="deploy")),
                       (supervisor.PLAN, dict(plan, operation_id="c" * 64))):
        path.chmod(0o600)
        path.write_bytes(gate._encoded(data))
        path.chmod(0o400)
        with pytest.raises(gate.AdmissionError, match="independent window review"):
            supervisor._review()
        path.chmod(0o600)
        path.write_bytes(gate._encoded(decision if path == supervisor.REVIEW else plan))
        path.chmod(0o400)


def test_window_runtime_is_separate_and_does_not_inherit_host_packages(tmp_path):
    import runpy

    build = runpy.run_path("ops/systemd/legacy-window/build-owner.py")
    prefix, site, stage = (tmp_path / part for part in ("prefix", "site", "window"))
    (prefix / "bin").mkdir(parents=True)
    (prefix / "bin/python3.11").write_bytes(b"fixture")
    (prefix / "lib/python3.11").mkdir(parents=True)
    (prefix / "lib/python3.11/sitecustomize.py").touch()
    for package in ("psycopg", "psycopg_binary", "psycopg_binary.libs", "packaging"):
        (site / package).mkdir(parents=True)
    (site / "typing_extensions.py").touch()
    (site / "rogue.pth").touch()
    for group in ("ops", "prod"):
        for line in Path(f"requirements-{group}.txt").read_text().splitlines():
            name, _, version = line.partition("==")
            if name in ("psycopg", "psycopg-binary", "packaging", "typing_extensions"):
                info = site / f"{name.replace('-', '_')}-{version}.dist-info"
                info.mkdir()
                (info / "METADATA").write_text(f"Name: {name}\nVersion: {version}\n")
    result = subprocess.run([sys.executable, "-IB", "ops/systemd/legacy-window/build-owner.py", "--window-runtime",
                             stage, prefix, site], capture_output=True, check=True, text=True)
    digest = result.stdout.strip()
    assert digest == build["manifest"](stage, window=True)
    repeat = tmp_path / "second-stage"
    repeat.mkdir(mode=0o700)
    previous = os.umask(0o077)
    try:
        assert build["window_runtime"](repeat, prefix, site) == digest
        metadata, = site.glob("psycopg-*.dist-info/METADATA")
        metadata.write_text("Name: psycopg\nVersion: 0.0.0\n")
        invalid = tmp_path / "bad-stage"
        invalid.mkdir()
        with pytest.raises(ValueError, match="unexpected runtime distribution"):
            build["window_runtime"](invalid, prefix, site)
    finally:
        os.umask(previous)
    exe = stage / "bin/python3.11"
    assert not exe.is_symlink() and exe.read_bytes() == b"fixture" and exe.stat().st_mode & 0o777 == 0o500
    assert (stage / "bin/python3.11._pth").read_text().splitlines() == [
        "../lib/python3.11", "../lib/python3.11/lib-dynload", "../deps"]
    assert not list(stage.rglob("*.pth")) and not list(stage.rglob("sitecustomize.py"))
    (stage / "deps/typing_extensions.py").write_bytes(b"change")
    assert build["manifest"](stage, window=True) != digest
    (stage / "deps/link").symlink_to(exe)
    with pytest.raises(ValueError, match="unsafe path"):
        build["manifest"](stage, window=True)


def test_builder_requires_disabled_bytecode_before_creating_files(tmp_path, monkeypatch, capsys):
    import runpy

    script = "ops/systemd/legacy-window/build-owner.py"
    stage = tmp_path / "untouched"
    monkeypatch.setattr(sys, "argv", [script, str(stage), str(tmp_path), str(tmp_path), "--window-runtime"])
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    with pytest.raises(SystemExit) as error:
        runpy.run_path(script, run_name="__main__")
    assert error.value.code == 2 and "use isolated CPython" in capsys.readouterr().err
    assert not stage.exists()


def test_capture_process_command_and_original_receiver_must_match(tmp_path, monkeypatch):
    from string import Template
    from test_production_legacy_takeover import container

    procfs = tmp_path / "proc"
    process = procfs / "21"
    (process / "ns").mkdir(parents=True)
    (process / "ns/net").touch()
    binary = tmp_path / "interpreter"
    binary.write_bytes(b"synthetic executable")
    binary.chmod(0o700)
    (process / "exe").symlink_to(binary)
    monkeypatch.setattr(supervisor.legacy, "ROOT_UID", os.getuid())
    python = supervisor.legacy._record(binary, executable=True)[0]
    cfg = dict(process=dict(pid=21), listen_port=31245, listen_inode=72, python=python)
    plan = dict(operation_id=OPERATION, key=dict(path=str(tmp_path / "key")), capture=cfg,
                manual=dict(netns=(process / "ns/net").stat().st_ino))
    ingress = SimpleNamespace(journal=tmp_path / "journal", archive=tmp_path / "archive",
                              receiver_port=31246, key=b"example")
    row = container(1, "api")
    row["Config"]["Env"] = ["MINIFLUX_WEBHOOK_SECRET=example"]
    cap = SimpleNamespace(plan={"docker": {"path": "fixture"}, "containers": {"api": supervisor.legacy.container_identity(row)}},
                          transport=SimpleNamespace(inspect=lambda *_: row))
    def service(role):
        unit = Path(f"ops/systemd/legacy-window/rss-legacy-{role}.service").read_text()
        command, = [line.removeprefix("ExecStart=") for line in unit.splitlines() if line.startswith("ExecStart=")]
        return command.split()

    cli = ["/opt/ai-rss-legacy-runtime/bin/python3.11", "-I", "-B"]
    assert service("window") == cli + ["/opt/ai-rss-filter/source/scripts/legacy_window_supervisor.py", "serve"]
    args = service("capture@")
    assert args[:4] == cli + ["/opt/ai-rss-filter/source/scripts/legacy_webhook_ingress.py"]
    values = dict(JOURNAL=ingress.journal, ARCHIVE=ingress.archive, OPERATION_ID=OPERATION,
                  KEY_FILE=plan["key"]["path"], RECEIVER_PORT=ingress.receiver_port)
    args[0], args[3] = str(binary), supervisor.wire.__file__
    args = [Template(arg.replace("%i", str(cfg["listen_port"]))).substitute(values) for arg in args]
    cmd = b"\0".join(map(os.fsencode, args)) + b"\0"
    (process / "cmdline").write_bytes(cmd)
    monkeypatch.setattr(supervisor, "Path", lambda p: procfs / str(p)[6:] if str(p).startswith("/proc") else Path(p))
    sockets = {procfs / "1": {72}, process: {72}}
    monkeypatch.setattr(supervisor.manual, "_sockets", sockets.__getitem__)
    tcp = b"0: 0100007F:7A0D 00000000:0000 0A 00000000:00000000 00:0 0 0 0 72".split()
    monkeypatch.setattr(supervisor.manual, "_read_table", lambda _: [tcp])
    monkeypatch.setattr(supervisor.legacy, "_process", lambda _: {"pid": 21})
    supervisor._capture_listener(plan, cap, ingress)
    sockets[procfs / "1"].clear()
    with pytest.raises(gate.AdmissionError, match="listener or process"):
        supervisor._capture_listener(plan, cap, ingress)
    sockets[procfs / "1"].add(72)
    (process / "cmdline").write_bytes(cmd.replace(b"31246", b"31247"))
    with pytest.raises(gate.AdmissionError, match="capture command"):
        supervisor._capture_listener(plan, cap, ingress)
    (process / "cmdline").write_bytes(cmd)
    (process / "exe").unlink()
    (process / "exe").touch()
    with pytest.raises(gate.AdmissionError, match="listener or process"):
        supervisor._capture_listener(plan, cap, ingress)
    (process / "exe").unlink()
    (process / "exe").symlink_to(binary)
    ingress.key = b"rotated"
    with pytest.raises(gate.AdmissionError, match="signing identity"):
        supervisor._capture_listener(plan, cap, ingress)


def test_window_client_and_service_dispatch_share_one_command(control_socket, monkeypatch, capsys):
    from threading import Thread
    monkeypatch.setattr(supervisor, "SOCKET", control_socket)
    calls = []

    @contextmanager
    def open_window(operation):
        calls.append(operation)
        yield SimpleNamespace(finish_withdrawal=lambda: {"switch_authorized": False})

    monkeypatch.setattr(supervisor, "original_window", open_window)
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        listener.bind(control_socket)
        listener.listen(2)

        def handle():
            client, _ = listener.accept()
            with client:
                # Delegate peer credentials only. All packet framing and dispatch run here.
                class RootPeer:
                    def getsockopt(self, *_):
                        return supervisor.watch.CREDS.pack(os.getpid(), 0, 0)

                    def recvmsg(self, *args):
                        packet, controls, flags, address = client.recvmsg(*args)
                        assert len(controls) == 1 and controls[0][:2] == (socket.SOL_SOCKET, socket.SCM_CREDENTIALS)
                        assert supervisor.watch.CREDS.unpack(controls[0][2])[0] == os.getpid()
                        return packet, [(*controls[0][:2], self.getsockopt())], flags, address

                    def __getattr__(self, name):
                        return getattr(client, name)
                client.sendall(supervisor._serve_one(RootPeer()))

        monkeypatch.setattr(supervisor, "os", SimpleNamespace(geteuid=lambda: 0))
        thread = Thread(target=handle, daemon=True)
        thread.start()
        assert supervisor.main(["finish-withdrawal", "--operation-id", OPERATION]) == 0
        thread.join(3)
        assert not thread.is_alive() and calls == [OPERATION]
        assert gate._parsed(capsys.readouterr().out) == {"switch_authorized": False}


def test_reviewed_operation_binds_both_locks_and_distinct_custody_directories(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from test_production_legacy_takeover import container, save

    legacy = supervisor.legacy
    monkeypatch.setattr(legacy, "ROOT_UID", os.geteuid())
    roots = {name: disk.directory(tmp_path / name, create=True)
             for name in ("window", "old", "producer", "journal", "originals", "spool")}

    def identity(name):
        return supervisor.file_identity(roots[name], directory=True)

    lock = tmp_path / "release.lock"
    disk.create_lock(lock)
    binary = save(tmp_path / "tool", b"fixture", 0o700)
    sender = legacy._process(os.getpid())
    network = Path("/proc/self/ns/net").stat().st_ino
    plan = {"operation_id": OPERATION, "root": identity("window"), "legacy_root": identity("old"),
            "legacy_plan": save(tmp_path / "old-plan", b"original"), "key": save(tmp_path / "key", b"example"),
            "producer_plan": {"state_directory": identity("producer")}, "release_lock": supervisor.file_identity(lock),
            "manual": {"boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(), "netns": network,
                       "port": 18505, "sender": sender, "address": "127.0.0.1", "nft": binary},
            "capture": {"python": binary, "journal": identity("journal"), "receiver_port": 18506}}
    old = SimpleNamespace(root=roots["old"], plan={"operation_id": OPERATION, "approved_by": "requester",
                          "handover": {"archive": str(roots["originals"]), "spool": str(roots["spool"]), "supervisor": {}}})
    approvals = []
    monkeypatch.setattr(supervisor, "_review", lambda: (plan, {"reviewer": "independent"}))
    monkeypatch.setattr(legacy, "locked_takeover", lambda path, root: nullcontext(old))
    monkeypatch.setattr(legacy, "_approved_observer", lambda bound, peer: approvals.append((bound, peer)))
    monkeypatch.setattr(supervisor.producers, "ProducerControl",
                        lambda cap, release, pp, root: SimpleNamespace(root=root, _before_term=lambda: None))
    row = container(1, "sender")
    row["State"].update(Pid=os.getpid(), Running=True)
    row["HostConfig"]["NetworkMode"] = "host"
    old.plan.update(containers={"sender": legacy.container_identity(row)}, docker={"path": "fixture"})
    old.transport = SimpleNamespace(inspect=lambda *_: row)
    old.check = lambda **kw: None
    checked = []
    monkeypatch.setattr(supervisor, "_capture_listener", lambda *args: checked.append(args))
    with supervisor.original_window(OPERATION) as window:
        window._binding(active=True)
        assert checked == [(plan, old, window.wire)]
        row["State"]["Running"] = False
        with pytest.raises(gate.AdmissionError, match="manual ingress"):
            window._binding(active=True)
        assert len(checked) == 1
        assert window.cap is old and window.root == roots["window"] and window.wire.archive == roots["originals"]
        assert window.wire.key == b"example" and window.wire.journal == roots["journal"]
    assert approvals == [(old.plan, {})]
    old.plan["handover"]["spool"] = str(roots["originals"])
    with pytest.raises(gate.AdmissionError, match="overlap"), supervisor.original_window(OPERATION):
        pass
    with pytest.raises(gate.AdmissionError, match="different window operation"), supervisor.original_window("3" * 64):
        pass
    old.plan["approved_by"] = "independent"
    with pytest.raises(gate.AdmissionError, match="legacy authorization differs"), supervisor.original_window(OPERATION):
        pass
