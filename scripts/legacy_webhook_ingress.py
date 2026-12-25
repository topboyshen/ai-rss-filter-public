"""Signed legacy Miniflux ingress, run with python -m scripts.legacy_webhook_ingress.

The supervisor owns the upstream traffic barrier. This process only witnesses
requests addressed to its dedicated loopback listener. It never retries a send.
The journal and archive must be persistent private directories on local disk.
The journal's originals/ keeps exact signed bytes even if the target archive is
busy or unavailable. Each copy has the same bounded custody record format.
With systemd ListenStream=127.0.0.1:PORT and Accept=no, --systemd-socket takes
the one inherited listener. The kernel keeps unaccepted connections across
service restarts. After accept, process death can lose unread bytes. A synced
connection intent makes that uncertainty visible; only a producer-side witness
can establish that the sender has no other in-flight or undelivered messages.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import socket
import sys
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import independent_drain_inventory as inventory
from scripts import legacy_delivery_custody as custody
from services import admission_fence as gate
from services import receiver_drain_storage as disk
from services import sender_drain_contract as limits
from services import webhook_receipts as receipts


class InvalidRequest(ValueError):
    pass


def _signature(header):
    if header.lower().startswith("sha256="):
        header = header.split("=", 1)[1].strip()
    if not gate.HEX64.fullmatch(header):
        raise InvalidRequest("invalid signature")
    return header


class Ingress:
    def __init__(self, journal, archive, operation, key, receiver_port):
        self.journal, self.archive = Path(journal), Path(archive)
        self.originals = self.journal / "originals"
        gate._require(gate.HEX64.fullmatch(operation) and key and 0 < receiver_port < 65536,
                      "invalid ingress configuration")
        self.operation, self.key, self.receiver_port = operation, key, receiver_port

    def _binding(self):
        return {"schema": 1, "operation_id": self.operation, "receiver_port": self.receiver_port,
                "key_proof": hmac.digest(self.key, self.operation.encode(), "sha256").hex(),
                "journal": disk.identity(self.journal), "originals": disk.identity(self.originals),
                "archive_path": str(self.archive)}

    def init(self):
        # Refuse to reset or adopt an existing journal, including failed initializations.
        disk.directory(self.journal.parent)
        self.journal.mkdir(mode=0o700)
        disk.directory(self.journal, create=True)
        disk.directory(self.archive, create=True)
        gate._require(not self.archive.is_relative_to(self.journal)
                      and not self.journal.is_relative_to(self.archive), "distinct custody roots required")
        disk.directory(self.originals, create=True)
        disk.create_lock(self.originals / ".lock")
        disk.create_lock(self.archive / ".lock")
        disk.create_lock(self.journal / ".lock")
        with inventory.existing_lock(self.journal / ".lock"), inventory.existing_lock(self.archive / ".lock"):
            gate._require(not custody._entries(self.archive)[0], "archive already in use")
            disk.once(self.journal / "binding.json", dict(self._binding(), archive=disk.identity(self.archive)))
            self._save({"reading": {}, "deliveries": {}})

    def _load(self):
        gate._require({p.name for p in gate._bounded_paths(self.journal, 4)} ==
                      {".lock", "binding.json", "state.json", "originals"}, "incomplete ingress persistence")
        binding = disk.confirm(self.journal / "binding.json")
        # Keep taking custody locally while the target mount is unavailable.
        archive = binding.pop("archive")
        gate._require(binding == self._binding() and set(archive) == {"device", "inode", "uid"},
                      "ingress binding changed")
        state = disk.confirm(self.journal / "state.json")
        gate._require(isinstance(state, dict) and set(state) == {"reading", "deliveries"}
                      and all(isinstance(table, dict) and len(table) <= receipts.MAX_RECORDS
                              for table in state.values())
                      and all(gate.HEX64.fullmatch(k) and v in ("held", "dispatched", "acknowledged")
                              for k, v in state["deliveries"].items())
                      and all(gate.HEX64.fullmatch(k) and (v == "connection" or gate.HEX64.fullmatch(v))
                              for k, v in state["reading"].items()), "invalid ingress journal")
        return state

    @contextmanager
    def _intake_lock(self):
        # A concurrent read-only census must not bounce a legacy POST. The
        # single listener will still consume buffered bytes if its client exits.
        with ExitStack() as stack:
            while True:
                try:
                    stack.enter_context(inventory.existing_lock(self.journal / ".lock"))
                    break
                except BlockingIOError:
                    time.sleep(.02)
            yield

    def _begin(self, state, witness, token=None):
        reading = state["reading"]
        if token is None:
            gate._require(len(reading) < receipts.MAX_RECORDS, "ingress observation capacity")
            token = secrets.token_hex(32)
        else:
            gate._require(reading.get(token) == "connection", "unknown ingress connection")
        reading[token] = witness
        self._save(state)
        return token

    def before_accept(self):
        with self._intake_lock():
            return self._begin(self._load(), "connection")

    def reject_framing(self, token=None):
        # A dedicated listener which saw an uninterpretable POST cannot attest
        # that every delivery was accounted for, even if its archive is empty.
        with self._intake_lock():
            self._begin(self._load(), gate._hash(["unverified webhook framing"]), token)

    def _check_archive(self):
        gate._require(disk.identity(self.archive) == disk.confirm(self.journal / "binding.json")["archive"],
                      "legacy archive identity changed")

    def _save(self, state):
        disk.write(self.journal / "state.json", state)

    def accept(self, length, signature_header, read, token=None):
        """Write a read-intent before consuming the body, even across process death."""
        try:
            signature = _signature(signature_header)
            if not 0 < length <= limits.MAX_BODY_BYTES:
                raise InvalidRequest("invalid body length")
        except InvalidRequest:
            self.reject_framing(token)
            raise
        with self._intake_lock():
            state = self._load()
            reading, deliveries = state["reading"], state["deliveries"]
            witness = gate._hash([signature, length])
            self._begin(state, witness, token)
            body = read(length)
            gate._require(len(body) == length, "partial signed body")
            if not hmac.compare_digest(hmac.digest(self.key, body, "sha256").hex(), signature):
                raise InvalidRequest("invalid signature")
            # The legacy sender may discard the message even on a 503. Keep
            # its exact signed bytes on the witness side first, independently
            # of contention, capacity or a storage error in the target archive.
            delivery = custody.retain(self.originals, self.operation, body, signature, self.key)
            previous = deliveries.get(delivery)
            gate._require(previous or len(deliveries) < receipts.MAX_RECORDS, "ingress delivery capacity")
            if previous is None:
                deliveries[delivery] = "held"
                self._save(state)
            self._check_archive()
            custody.retain(self.archive, self.operation, body, signature, self.key)
            self._check_archive()
            # A complete, authenticated body also resolves partial reads with
            # exactly its length and HMAC. Never resend an earlier attempt.
            state["reading"] = {slot: tag for slot, tag in reading.items() if tag != witness}
            if previous is None:
                deliveries[delivery] = "dispatched"
            self._save(state)
            if previous is None:
                self._forward(body, signature_header, delivery)
                deliveries[delivery] = "acknowledged"
                self._save(state)
            gate._require(deliveries[delivery] == "acknowledged", "receipt unconfirmed")
            return delivery

    def _forward(self, body, signature_header, delivery):
        connection = http.client.HTTPConnection("127.0.0.1", self.receiver_port, timeout=4)
        try:
            connection.request("POST", "/webhook", body, {"Content-Type": "application/json",
                               "X-Miniflux-Signature": signature_header, "X-AI-Filter-Delivery-ID": delivery})
            reply = connection.getresponse()
            gate._require(reply.status == 202, "receiver did not acknowledge")
            raw = reply.read(65537)
            gate._require(0 < len(raw) <= 65536, "invalid receipt size")
            receipt = gate._parsed(raw)
            gate._require(isinstance(receipt, dict) and type(receipt.get("schema")) is int
                          and receipt["schema"] == 1 and receipt.get("durable") is True
                          and receipt.get("delivery_id") == receipt.get("body_sha256") == delivery
                          and receipt.get("state") in ("accepted", "completed")
                          and receipt.get("status") in ("received", "duplicate"), "receipt unconfirmed")
        finally:
            connection.close()

    @contextmanager
    def _confirmed_roster(self):
        """Independent inventory for a fresh observer challenge, never derived from archive names."""
        with inventory.existing_lock(self.journal / ".lock"), inventory.existing_lock(self.originals / ".lock"):
            state = self._load()
            gate._require(not state["reading"] and all(v == "acknowledged" for v in state["deliveries"].values()),
                          "legacy ingress has unconfirmed requests")
            yield self._witness_ids(state)

    def roster(self):
        with self._confirmed_roster() as ids:
            return ids

    def verified_receipts(self, handover):
        with self._confirmed_roster() as ids:
            self._check_archive()
            gate._require(Path(handover["archive"]) == self.archive and ids == custody._roster(handover),
                          "capture and archive inventories differ")
            result = custody.reconcile(self.archive, handover["spool"], self.operation, self.key, ids)
            self._check_archive()
            return ids, result["matched_sha256"]

    def _verified_copies(self):
        """Caller holds the journal and originals locks, in that order."""
        copies, _ = custody._entries(self.originals)
        for delivery, path in copies.items():
            custody.verify_original(disk.read(path), self.operation, self.key, delivery)
        return copies

    def _witness_ids(self, state):
        ids = sorted(state["deliveries"])
        gate._require(sorted(self._verified_copies()) == ids, "ingress witness inventory differs")
        return ids

    def reconcile(self, spool):
        """Resolve an uncertain ACK only against the drained receiver's completed receipt."""
        with inventory.existing_lock(self.journal / ".lock"), inventory.existing_lock(self.originals / ".lock"):
            state = self._load()
            gate._require(not state["reading"], "legacy ingress has incomplete reads")
            ids = self._witness_ids(state)
            self._check_archive()
            result = custody.reconcile(self.archive, spool, self.operation, self.key, ids)
            self._check_archive()
            if any(value != "acknowledged" for value in state["deliveries"].values()):
                state["deliveries"] = dict.fromkeys(ids, "acknowledged")
                self._save(state)
            return result


class Handler(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, *_):
        pass  # Request paths and headers are not operational evidence.

    def do_POST(self):
        status = 503
        try:
            lengths = self.headers.get_all("Content-Length", [])
            signatures = self.headers.get_all("X-Miniflux-Signature", [])
            if (self.path != "/webhook" or self.headers.get_all("Transfer-Encoding") or
                    len(lengths) != 1 or len(lengths[0]) > 8 or not lengths[0].isascii()
                    or not lengths[0].isdecimal() or len(signatures) != 1):
                self.server.ingress.reject_framing(self.server.read_token)
                raise InvalidRequest("invalid webhook framing")
            self.server.ingress.accept(int(lengths[0]), signatures[0].strip(), self.rfile.read, self.server.read_token)
            status = 202
        except InvalidRequest:
            status = 400
        except (RuntimeError, OSError, ValueError, http.client.HTTPException):
            pass
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()


class IngressServer(HTTPServer):
    def get_request(self):
        # Called by the single-threaded HTTPServer after the listener becomes
        # readable. Pin the unknown observation before accept removes it from
        # the kernel queue. A crash leaves a blocker even before HTTP parsing.
        try:
            self.read_token = self.ingress.before_accept()
        except OSError as exc:
            raise RuntimeError("cannot persist ingress connection") from exc
        return super().get_request()


def _activated_socket(port):
    gate._require(os.environ.get("LISTEN_PID") == str(os.getpid())
                  and os.environ.get("LISTEN_FDS") == "1", "one systemd listener required")
    listener = socket.socket(fileno=3)
    try:
        gate._require(listener.family == socket.AF_INET
                      and listener.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) == socket.SOCK_STREAM
                      and listener.getsockopt(socket.SOL_SOCKET, socket.SO_PROTOCOL) == socket.IPPROTO_TCP
                      and listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) == 1
                      and listener.getsockname() == ("127.0.0.1", port), "wrong systemd listener")
        listener.set_inheritable(False)
        return listener
    except BaseException:
        listener.close()
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("journal", "archive", "operation-id", "key-file"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--receiver-port", required=True, type=int)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "inventory"):
        commands.add_parser(name)
    serve = commands.add_parser("serve")
    serve.add_argument("--listen-port", type=int, required=True)
    serve.add_argument("--systemd-socket", action="store_true")
    commands.add_parser("reconcile").add_argument("--spool", required=True)
    args = parser.parse_args(argv)
    secret_path = Path(args.key_file)
    disk.directory(secret_path.parent)
    key = limits.read_blob(secret_path, 4096).strip()
    ingress = Ingress(args.journal, args.archive, args.operation_id, key, args.receiver_port)
    if args.command == "init":
        ingress.init()
    elif args.command == "inventory":
        ids = ingress.roster()
        print(json.dumps({"deliveries": len(ids), "ids_sha256": gate._hash(ids)}))
    elif args.command == "reconcile":
        print(json.dumps(ingress.reconcile(args.spool)))
    else:
        gate._require(0 < args.listen_port < 65536 and args.listen_port != args.receiver_port, "invalid listen port")
        with inventory.existing_lock(ingress.journal / ".lock"):
            ingress._load()
        with IngressServer(("127.0.0.1", args.listen_port), Handler,
                           bind_and_activate=not args.systemd_socket) as server:
            if args.systemd_socket:
                server.socket.close()
                server.socket = _activated_socket(args.listen_port)
            server.ingress = ingress
            print("ready", flush=True)
            server.serve_forever()


if __name__ == "__main__":
    main()
