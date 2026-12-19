"""Synthetic signed messages, one-shot HTTP forwarding and crash recovery on private disks."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
from threading import Event, Thread
from types import SimpleNamespace
import time

import pytest

from scripts import legacy_webhook_ingress as wire
from services import admission_fence as gate
from services import receiver_drain_storage as disk
from services import webhook_receipts as receipts

BODY = b'{ "entries": [], "event_type":"new_entries" }\n'
KEY = b"synthetic-ingress-fixture"
OP = "a" * 64
SIG = hmac.digest(KEY, BODY, "sha256").hex()
ID = hashlib.sha256(BODY).hexdigest()


def configured(root, port=1):
    return wire.Ingress(root / "journal", root / "archive", OP, KEY, port)


@pytest.fixture
def ingress(tmp_path):
    service = configured(tmp_path)
    service.init()
    return service


def accept(service, body=BODY, signature=SIG):
    return service.accept(len(body), signature, lambda _: body)


def test_signature_retention_and_journal_survive_reopen(ingress, tmp_path, monkeypatch):
    calls = []

    def receive(body, signature, delivery):
        saved = disk.read(ingress.archive / (delivery + ".json"))
        assert base64.b64decode(saved["body"]) == body and signature == "sha256=" + saved["signature"]
        assert disk.read(ingress.journal / "state.json")["deliveries"] == {delivery: "dispatched"}
        calls.append(delivery)

    monkeypatch.setattr(ingress, "_forward", receive)
    assert ingress.roster() == []
    assert accept(ingress, signature="sha256=" + SIG) == ID
    reopened = configured(tmp_path)
    assert accept(reopened) == ID and reopened.roster() == calls == [ID]
    with pytest.raises(FileExistsError):
        reopened.init()
    with pytest.raises(gate.AdmissionError, match="binding"):
        wire.Ingress(ingress.journal, ingress.archive, OP, b"wrong", 1).roster()


@pytest.mark.parametrize("signature", ["x", "0" * 64])
def test_unverified_dedicated_request_holds_roster_without_forward(ingress, signature):
    with pytest.raises(wire.InvalidRequest):
        accept(ingress, signature=signature)
    with pytest.raises(gate.AdmissionError, match="unconfirmed"):
        ingress.roster()
    assert not list(ingress.archive.glob("*.json"))


def test_census_does_not_discard_a_concurrent_post(ingress, monkeypatch):
    monkeypatch.setattr(ingress, "_forward", lambda *_: None)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with wire.inventory.existing_lock(ingress.journal / ".lock"):
            pending = pool.submit(accept, ingress)
            # Give the HTTP intake a chance to encounter the held census lock.
            time.sleep(.05)
            assert not pending.done()
        assert pending.result(timeout=2) == ID


def test_archive_failure_refuses_forward_and_preserves_outstanding_witness(ingress, monkeypatch):
    monkeypatch.setattr(ingress, "_forward", lambda *_: pytest.fail("unretained message forwarded"))
    with wire.inventory.existing_lock(ingress.archive / ".lock"), pytest.raises(BlockingIOError):
        accept(ingress)
    with pytest.raises(gate.AdmissionError, match="unconfirmed"):
        ingress.roster()
    # The sender may already have dropped the failed POST. Its authenticated
    # bytes are still on disk despite contention on the target archive.
    independent = disk.read(ingress.originals / (ID + ".json"))
    assert independent["signature"] == SIG and base64.b64decode(independent["body"]) == BODY
    assert not list(ingress.archive.glob("*.json"))
    with pytest.raises(gate.AdmissionError, match="partial"):
        ingress.accept(len(BODY), SIG, lambda _: BODY[:-1])
    with pytest.raises(gate.AdmissionError, match="receipt unconfirmed"):
        accept(ingress)
    assert disk.read(ingress.journal / "state.json") == {"reading": {}, "deliveries": {ID: "held"}}
    assert base64.b64decode(disk.read(ingress.archive / (ID + ".json"))["body"]) == BODY


def test_target_mount_lost_before_accept_still_retains_signed_original(ingress, monkeypatch):
    ingress.archive.rename(ingress.archive.with_name("unmounted"))
    monkeypatch.setattr(ingress, "_forward", lambda *_: pytest.fail("missing target used"))
    token = ingress.before_accept()
    with pytest.raises(FileNotFoundError):
        ingress.accept(len(BODY), SIG, lambda _: BODY, token)
    saved = disk.read(ingress.originals / (ID + ".json"))
    assert saved["signature"] == SIG and base64.b64decode(saved["body"]) == BODY
    with pytest.raises(gate.AdmissionError, match="unconfirmed"):
        ingress.roster()


def test_read_intent_survives_process_death(ingress):
    child = os.fork()
    if child == 0:
        ingress.accept(len(BODY), SIG, lambda _: os._exit(73))
        os._exit(74)
    assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 73
    with pytest.raises(gate.AdmissionError, match="unconfirmed"):
        ingress.roster()
    with pytest.raises(gate.AdmissionError, match="incomplete reads"):
        ingress.reconcile(ingress.journal.parent / "missing")


@contextmanager
def serve(server):
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)


def spool_at(root):
    spool = disk.directory(root / "spool", create=True)
    disk.create_lock(spool / ".lock")
    for directory in ("inflight", "dead-letter", "receipts", "receipts/tasks"):
        disk.directory(spool / directory, create=True)
    return spool


def test_verify_both_originals_and_completed_receipt_under_one_lock_interval(ingress, tmp_path, monkeypatch):
    spool = spool_at(tmp_path)
    spec = {"archive": str(ingress.archive), "spool": str(spool),
            "identities": {"archive": disk.identity(ingress.archive), "spool": disk.identity(spool)}}
    store = receipts.ReceiptStore(spool)
    calls = []
    monkeypatch.setattr(ingress, "_forward", lambda *_: calls.append(ID))
    assert accept(ingress) == ID
    journal = ingress.journal / "state.json"
    original = journal.read_bytes()
    store.accept(BODY, {"entries": []}, strategy="synthetic", revision="fixture", accepted_at=10.0)
    with pytest.raises(gate.AdmissionError, match="incomplete"):
        ingress.verified_receipts(spec)
    store.update_status(ID, status="completed", completion={"filtered": True})
    match = wire.custody._match

    def inspect(*args):
        for folder in (ingress.journal, ingress.originals, ingress.archive, spool):
            with pytest.raises(BlockingIOError), wire.inventory.existing_lock(folder / ".lock"):
                pytest.fail("original or receipt lock missing")
        return match(*args)

    monkeypatch.setattr(wire.custody, "_match", inspect)
    ids, matched = ingress.verified_receipts(spec)
    assert ids == [ID] and gate.HEX64.fullmatch(matched)
    for folder in (ingress.archive, ingress.originals):
        path = folder / (ID + ".json")
        saved = disk.read(path)
        disk.write(path, dict(saved, signature="0" * 64))
        with pytest.raises(gate.AdmissionError, match="signed original"):
            ingress.verified_receipts(spec)
        with pytest.raises(gate.AdmissionError, match="signed original"):
            ingress.reconcile(spool)
        disk.write(path, saved)
    assert journal.read_bytes() == original and calls == [ID]


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        assert self.path == "/webhook" and self.headers["X-Miniflux-Signature"] == SIG
        assert self.headers["X-AI-Filter-Delivery-ID"] == ID and body == BODY
        server = self.server
        server.calls += 1
        assert base64.b64decode(disk.read(server.root / "archive" / (ID + ".json"))["body"]) == BODY
        row, _ = server.store.accept(body, {"entries": []}, strategy="synthetic", revision="fixture", accepted_at=10.0)
        server.store.update_status(ID, status="completed", completion={"filtered": True})
        server.seen.set()
        server.release.wait(8)
        raw = json.dumps(dict(receipts.public_record(row), status="received", state="accepted")).encode()
        if server.fault == "wrong_receipt":
            raw = raw.replace(ID.encode(), b"f" * 64)
        if server.fault == "empty_ack":
            raw = b""
        self.send_response(200 if server.fault == "wrong_status" else 202)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except OSError:
            pass

    def log_message(self, *_):
        pass


def post(port, path="/webhook"):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
    try:
        connection.request("POST", path, BODY, {"X-Miniflux-Signature": SIG})
        return connection.getresponse().status
    finally:
        connection.close()


@pytest.mark.parametrize("fault", ["success", "lost_reply", "wrong_receipt"])
def test_real_signed_http_and_only_completed_receipts_resolve_uncertainty(tmp_path, fault):
    spool = spool_at(tmp_path)
    server = HTTPServer(("127.0.0.1", 0), Receiver)
    server.root, server.store, server.calls = tmp_path, receipts.ReceiptStore(spool), 0
    server.fault, server.seen, server.release = fault, Event(), Event()
    if fault != "lost_reply":
        server.release.set()
    with serve(server) as receiver_port:
        service = configured(tmp_path, receiver_port)
        service.init()
        secret = tmp_path / "key"
        secret.touch(mode=0o600)
        secret.write_bytes(KEY)
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            listen_port = unused.getsockname()[1]
        command = [sys.executable, "-m", "scripts.legacy_webhook_ingress", "--journal", str(service.journal),
                   "--archive", str(service.archive), "--operation-id", OP, "--key-file", str(secret),
                   "--receiver-port", str(receiver_port), "serve", "--listen-port", str(listen_port)]
        with subprocess.Popen(command, cwd=Path(wire.__file__).resolve().parents[1], stdout=subprocess.PIPE) as child:
            try:
                assert select.select([child.stdout], [], [], 5)[0] and child.stdout.readline() == b"ready\n"
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending = pool.submit(post, listen_port)
                    assert server.seen.wait(5)
                    if fault == "lost_reply":
                        child.kill()
                        child.wait(timeout=3)
                        server.release.set()
                        with pytest.raises(http.client.RemoteDisconnected):
                            pending.result(timeout=3)
                    else:
                        assert pending.result(timeout=3) == (202 if fault == "success" else 503)
            finally:
                server.release.set()
                child.terminate()
                child.wait(timeout=4)
        if fault != "success":
            with pytest.raises(gate.AdmissionError, match="unconfirmed"):
                service.roster()
            with pytest.raises(gate.AdmissionError, match="unconfirmed"):
                accept(service)
        assert service.reconcile(spool)["deliveries"] == 1
        assert accept(service) == ID and service.roster() == [ID] and server.calls == 1
        # An independent journal cannot silently drop an archive-only delivery.
        extra = BODY + b" "
        wire.custody.retain(service.archive, OP, extra, hmac.digest(KEY, extra, "sha256").hex(), KEY)
        with pytest.raises(gate.AdmissionError, match="inventory differs"):
            service.reconcile(spool)


def activated_command(service, root, inherited_fd, port, count="1"):
    secret = root / "key"
    if not secret.exists():
        secret.touch(mode=0o600)
        secret.write_bytes(KEY)
    # The test parent retains the listening description, like systemd with
    # Accept=no. Only its child receives the reserved systemd fd number.
    bootstrap = """
import os, sys
os.dup2(int(sys.argv[1]), 3, inheritable=True)
os.environ.update(LISTEN_PID=str(os.getpid()), LISTEN_FDS=sys.argv[2])
os.execv(sys.executable, [sys.executable, "-m", "scripts.legacy_webhook_ingress", *sys.argv[3:]])
"""
    return [sys.executable, "-c", bootstrap, str(inherited_fd), count,
            "--journal", str(service.journal), "--archive", str(service.archive), "--operation-id", OP,
            "--key-file", str(secret), "--receiver-port", str(service.receiver_port), "serve",
            "--listen-port", str(port), "--systemd-socket"]


@pytest.mark.skipif(sys.platform != "linux", reason="systemd socket activation on Linux")
def test_socket_activation_keeps_independent_backlog_and_holds_accepted_partial_request(tmp_path):
    server = HTTPServer(("127.0.0.1", 0), Receiver)
    server.root, server.store, server.calls = tmp_path, receipts.ReceiptStore(spool_at(tmp_path)), 0
    server.fault, server.seen, server.release = "none", Event(), Event()
    server.release.set()
    with serve(server) as upstream_port, socket.socket() as activation:
        service = configured(tmp_path, upstream_port)
        service.init()
        activation.bind(("127.0.0.1", 0))
        activation.listen()
        port, fd = activation.getsockname()[1], activation.fileno()
        cwd = Path(wire.__file__).resolve().parents[1]
        for wrong_port, count in ((port + 1 if port < 65535 else port - 1, "1"), (port, "2")):
            wrong = activated_command(service, tmp_path, fd, wrong_port, count)
            bad = subprocess.run(wrong, cwd=cwd, pass_fds=(fd,), capture_output=True, timeout=5)
            assert bad.returncode != 0 and b"ready" not in bad.stdout and b"listener" in bad.stderr
        command = activated_command(service, tmp_path, fd, port)
        for attempt in range(2):
            # Queue the complete POST while no ingress process is running.
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request("POST", "/webhook", BODY, {"X-Miniflux-Signature": SIG})
            with subprocess.Popen(command, cwd=cwd, pass_fds=(fd,), stdout=subprocess.PIPE) as child:
                try:
                    assert select.select([child.stdout], [], [], 5)[0] and child.stdout.readline() == b"ready\n"
                    assert connection.getresponse().status == 202
                    assert service.roster() == [ID]
                    if attempt == 1:
                        with socket.create_connection(("127.0.0.1", port), timeout=3) as partial:
                            partial.sendall(b"POST /webhook HTTP/1.1\r\n")
                            until = time.monotonic() + 3
                            while "connection" not in disk.read(service.journal / "state.json")["reading"].values():
                                assert time.monotonic() < until
                                time.sleep(.01)
                            child.kill()
                            child.wait(timeout=3)
                finally:
                    connection.close()
                    child.terminate()
                    child.wait(timeout=3)
        assert server.calls == 1
        with pytest.raises(gate.AdmissionError, match="unconfirmed"):
            service.roster()
        with pytest.raises(gate.AdmissionError, match="incomplete reads"):
            service.reconcile(tmp_path / "spool")


@pytest.mark.parametrize(("fault", "status"), [("success", 202), ("wrong_receipt", 503), ("wrong_status", 503),
                                               ("empty_ack", 503), ("wrong_path", 400)])
def test_cli_forwards_once_and_reconciles_exact_bytes(tmp_path, monkeypatch, capsys, fault, status):
    spool = spool_at(tmp_path)
    upstream = HTTPServer(("127.0.0.1", 0), Receiver)
    upstream.root, upstream.store, upstream.calls = tmp_path, receipts.ReceiptStore(spool), 0
    upstream.fault, upstream.seen, upstream.release = fault, Event(), Event()
    upstream.release.set()
    key = tmp_path / "secret"
    key.touch(mode=0o600)
    key.write_bytes(KEY)
    with serve(upstream) as receiver, socket.create_server(("127.0.0.1", 0)) as listener:
        service = configured(tmp_path, receiver)
        cli = ["--receiver-port", str(receiver), "--journal", str(service.journal), "--archive", str(service.archive),
               "--operation-id", OP, "--key-file", str(key)]
        wire.main([*cli, "init"])
        port = listener.getsockname()[1]

        # Model systemd's fd allocation without displacing pytest's fd 3. The
        # duplicate is a real listening TCP socket and all validation runs on it.
        def inherited(fileno):
            assert fileno == 3
            return listener.dup()

        monkeypatch.setattr(wire, "socket", SimpleNamespace(**dict(vars(socket), socket=inherited)))
        monkeypatch.setenv("LISTEN_PID", str(os.getpid()))
        monkeypatch.setenv("LISTEN_FDS", "1")
        serve_cli = [*cli, "serve", "--listen-port", str(port), "--systemd-socket"]
        with pytest.raises(gate.AdmissionError, match="wrong systemd listener"):
            wire._activated_socket(0)

        def handle_one(server):
            server.timeout = 3
            server.handle_request()

        monkeypatch.setattr(wire.IngressServer, "serve_forever", handle_one)
        with ThreadPoolExecutor(max_workers=1) as pool:
            path = "/other" if fault == "wrong_path" else "/webhook"
            request = pool.submit(post, port, path)
            wire.main(serve_cli)
            assert request.result(timeout=4) == status
            assert capsys.readouterr().out.strip() == "ready"

            if fault == "wrong_path":
                assert upstream.calls == 0
                with pytest.raises(gate.AdmissionError, match="incomplete reads"):
                    wire.main([*cli, "reconcile", "--spool", str(spool)])
                return

            for directory in (service.originals, service.archive):
                saved = disk.confirm(directory / (ID + ".json"))
                assert saved["signature"] == SIG and base64.b64decode(saved["body"], validate=True) == BODY
            if fault != "success":
                with pytest.raises(gate.AdmissionError, match="unconfirmed"):
                    wire.main([*cli, "inventory"])
            wire.main([*cli, "reconcile", "--spool", str(spool)])
            assert json.loads(capsys.readouterr().out)["deliveries"] == 1
            wire.main([*cli, "inventory"])
            assert json.loads(capsys.readouterr().out) == {"deliveries": 1, "ids_sha256": gate._hash([ID])}
            repeat = pool.submit(post, port)
            wire.main(serve_cli)
            assert repeat.result(timeout=4) == 202
            assert upstream.calls == 1
