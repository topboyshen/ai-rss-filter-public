"""Unprivileged, boot-local witness for the original Linux processes.

The only wire request is a random nonce. No commands, target selection,
signals, sender memory, Docker, signing keys, storage or switch authority.
A pidfd witnesses lifetime, not an exec or the contents of a queue.
"""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import select
import socket
import struct
import sys
import time

ROLES = ("sender", "gateway", "api", "worker", "cron")
SCOPE = "legacy-process-continuity-v1"
ADDRESS = Path("/run/ai-rss-legacy-watch/status")
BOOT = Path("/proc/sys/kernel/random/boot_id")
CREDENTIALS = Path("/run/credentials/ai-rss-legacy-watch.service")
CREDS = struct.Struct("3i")
MAX_GAP_NS = 5_000_000_000


def require(value):
    if not value:
        raise ValueError("invalid or interrupted process watch")


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def read(path, limit=8192):
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    require(0 < len(data) <= limit)
    return data


def fields(path):
    data = read(path / "stat").rpartition(b") ")[2].split()
    require(len(data) > 19 and data[0] not in (b"X", b"Z"))
    return data


def identity(pid):
    require(type(pid) is int and pid > 1)
    proc = Path("/proc") / str(pid)
    data = fields(proc)
    return {"pid": pid, "start_ticks": int(data[19]), "ppid": int(data[1]), "uid": proc.stat().st_uid,
            "cgroup_sha256": hashlib.sha256(read(proc / "cgroup")).hexdigest()}


def _thread(task, sender):
    data = fields(task)
    require(data[0] == b"T")
    values = {}
    for line in read(task / "status", 65536).splitlines():
        key, _, value = line.partition(b":")
        require(key not in values)
        values[key] = value.split()
    require(values[b"State"][:1] == [b"T"] and values[b"TracerPid"] == [b"0"]
            and values[b"Pid"] == [task.name.encode()] and values[b"Tgid"] == [str(sender["pid"]).encode()]
            and values[b"Uid"] == [str(sender["uid"]).encode()] * 4)
    counts = [values[key] for key in (b"voluntary_ctxt_switches", b"nonvoluntary_ctxt_switches")]
    require(all(len(row) == 1 and row[0].isdigit() for row in counts))
    return digest([task.name, int(data[19])]), [int(row[0]) for row in counts]


def stopped_epoch(sender):
    """Independent implementation of the scheduling digest in legacy_frozen_witness."""
    slots = {}
    with os.scandir(Path("/proc") / str(sender["pid"]) / "task") as entries:
        for entry in entries:
            require(len(slots) < 4096)
            key, counts = _thread(Path(entry.path), sender)
            require(key not in slots)
            slots[key] = counts
    require(slots)
    return digest(slots)


def validate(plan):
    require(set(plan) == {"scope", "boot", "generation", "participants", "producer_sha256", "source_sha256"}
            and plan["scope"] == SCOPE and plan["boot"] == read(BOOT).strip().decode()
            and all(re.fullmatch("[0-9a-f]{64}", plan[k]) for k in ("generation", "producer_sha256", "source_sha256")))
    rows = plan["participants"]
    require(set(rows) == set(ROLES) and len({row["pid"] for row in rows.values()}) == len(ROLES))
    require(encode(rows) == encode({key: identity(rows[key]["pid"]) for key in ROLES}))


class Watch:
    def __init__(self, plan, stack):
        validate(plan)
        self.binding = digest(plan)
        self.rows = plan["participants"]
        self.poll = select.poll()
        for row in self.rows.values():
            fd = os.pidfd_open(row["pid"])
            stack.callback(os.close, fd)
            self.poll.register(fd, select.POLLIN)
        validate(plan)
        self.last = self.start = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
        self.samples = self.max_gap = self.stopped_since = 0
        self.epoch = None
        require(fields(Path("/proc") / str(self.rows["sender"]["pid"]))[0] in (b"R", b"S"))
        self.tick()

    def tick(self):
        require(not self.poll.poll(0))
        for row in self.rows.values():
            require(identity(row["pid"]) == row)
        sender = self.rows["sender"]
        if self.epoch is not None or fields(Path("/proc") / str(sender["pid"]))[0] == b"T":
            epoch = stopped_epoch(sender)
            require(epoch == stopped_epoch(sender) and self.epoch in (None, epoch))
            self.epoch = epoch
        now = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
        self.max_gap = max(self.max_gap, now - self.last)
        require(self.max_gap < MAX_GAP_NS and not self.poll.poll(0))
        if self.epoch and not self.stopped_since:
            self.stopped_since = now
        self.last = now
        self.samples += 1

    def status(self, nonce):
        return {"scope": SCOPE, "challenge": nonce.hex(), "binding": self.binding, "started_ns": self.start,
                "observed_ns": self.last, "samples": self.samples, "max_gap_ns": self.max_gap,
                "stopped_since_ns": self.stopped_since, "scheduling_epoch_sha256": self.epoch,
                "switch_authorized": False}


def _receive(client, uid, size, pid=None):
    peer = CREDS.unpack(client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, CREDS.size))
    client.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
    data, ancillary, flags, _ = client.recvmsg(size, socket.CMSG_SPACE(CREDS.size))
    require(peer[1] == uid and (pid is None or pid == peer[0]) and not flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)
            and len(ancillary) == 1 and ancillary[0][:2] == (socket.SOL_SOCKET, socket.SCM_CREDENTIALS)
            and CREDS.unpack(ancillary[0][2]) == peer)
    return data


def serve(plan, address, client_uid):
    with ExitStack() as stack:
        watch = Watch(plan, stack)
        listener = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET))
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        listener.bind(str(address))
        listener.listen(4)
        listener.settimeout(0.5)
        while True:
            watch.tick()
            try:
                client, _ = listener.accept()
            except TimeoutError:
                continue
            with client:
                client.settimeout(0.25)
                try:
                    nonce = _receive(client, client_uid, 32)
                except (ValueError, OSError):
                    continue
                if len(nonce) == 32:
                    watch.tick()
                    try:
                        client.sendall(encode(watch.status(nonce)))
                    except OSError:
                        pass  # The client may already have left.


def query(address, peer, binding):
    nonce = secrets.token_bytes(32)
    before = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
        client.settimeout(1)
        client.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        client.connect(str(address))
        client.sendall(nonce)
        raw = _receive(client, peer["uid"], 4096, peer["pid"])
    after = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    row = json.loads(raw)
    require(encode(row) == raw and set(row) == {"scope", "challenge", "binding", "started_ns", "observed_ns",
            "samples", "max_gap_ns", "stopped_since_ns", "scheduling_epoch_sha256", "switch_authorized"}
            and row["challenge"] == nonce.hex() and row["scope"] == SCOPE and row["binding"] == binding
            and row["switch_authorized"] is False and after - before < 1_000_000_000)
    require(all(type(row[k]) is int for k in ("started_ns", "observed_ns", "samples", "max_gap_ns", "stopped_since_ns"))
            and 0 < row["started_ns"] <= row["observed_ns"] and before <= row["observed_ns"] <= after
            and row["samples"] > 0 and 0 <= row["max_gap_ns"] < MAX_GAP_NS)
    epoch = row["scheduling_epoch_sha256"]
    require((epoch is None and row["stopped_since_ns"] == 0)
            or (isinstance(epoch, str) and re.fullmatch("[0-9a-f]{64}", epoch)
                and row["started_ns"] <= row["stopped_since_ns"] <= row["observed_ns"]))
    return row


def main():
    require(len(sys.argv) == 1 and sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
            and os.geteuid() != 0 and Path(__file__) == CREDENTIALS / "watch.py")
    os.umask(0o077)
    raw = read(CREDENTIALS / "participants", 16384)
    plan = json.loads(raw)
    require(encode(plan) == raw and plan["source_sha256"] == hashlib.sha256(read(Path(__file__), 65536)).hexdigest())
    serve(plan, ADDRESS, 0)


if __name__ == "__main__":
    main()
