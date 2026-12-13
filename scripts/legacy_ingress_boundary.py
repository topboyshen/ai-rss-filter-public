"""Local observation of the *old*, synchronous Docker/nginx/Gunicorn path.

Only for a reviewed Linux host with the legacy port 5000 topology. The owner
must already exclude new work (including direct access and keep-alive reuse),
hold the original sender idle and verify the running image/configuration.
The old request handlers in this profile retain their connection descriptor
through synchronous persistence. The check therefore includes descriptors
even after a client reset removed its TCP row. It must not be reused for an
asynchronous handler, after worker replacement or as an ACK/receipt census.

No connections, signals, memory inspection or mutation. A failure means the
boundary is unknown. No result from this module authorizes a switch.
"""
from __future__ import annotations

import ipaddress
from pathlib import Path
import sys
import time

from scripts import legacy_manual_ingress as manual
from services import admission_fence as gate

_PROC = Path("/proc")
_CGROUP = Path("/sys/fs/cgroup")
_PROXY = Path("/usr/bin/docker-proxy")
_PORT = b":1388"  # 5000
_NAMES = {"gateway": b"nginx", "api": b"gunicorn"}


def _ipv4(value):
    ip = ipaddress.IPv4Address(value)
    gate._require(str(ip) == value and not ip.is_unspecified, "exact IPv4 binding required")
    return ip.packed[::-1].hex().upper().encode() + _PORT


def _validate(roles):
    gate._require(sys.byteorder == "little" and set(roles) == {"gateway", "api", "proxies", "gateway_ipv4"},
                  "unsupported old ingress topology")
    _ipv4(roles["gateway_ipv4"])
    proxies = roles["proxies"]
    gate._require(isinstance(proxies, dict) and "127.0.0.1" in proxies and 1 <= len(proxies) <= 4,
                  "original loopback listener required")
    for address in proxies:
        _ipv4(address)
    pids = list(proxies.values())
    for name in _NAMES:
        role = roles[name]
        gate._require(set(role) == {"pid", "id"} and gate.HEX64.fullmatch(role["id"]),
                      "original receiver binding required")
        pids.append(role["pid"])
    gate._require(roles["gateway"]["id"] != roles["api"]["id"] and len(set(pids)) == len(pids)
                  and all(type(pid) is int and pid > 1 for pid in pids), "ambiguous ingress process")


def _members(role):
    """Use the entire container cgroup, including non-child processes."""
    group = "system.slice/docker-" + role["id"] + ".scope"
    root = _CGROUP / group
    with (root / "cgroup.procs").open("rb") as stream:
        data = stream.read(8193)
    gate._require(len(data) <= 8192 and not any(path.is_dir() for path in root.iterdir()),
                  "unsupported receiver cgroup")
    pids = sorted(map(int, data.split()))
    gate._require(role["pid"] in pids and 2 <= len(pids) <= 128 and len(set(pids)) == len(pids),
                  "incomplete receiver processes")
    for pid in pids:
        lines = (_PROC / str(pid) / "cgroup").read_text().splitlines()
        gate._require([s for s in lines if s.startswith("0::")] == ["0::/" + group],
                      "receiver process migrated")
    return pids


def _process(pid, net):
    proc = _PROC / str(pid)
    fields = (proc / "stat").read_bytes().rpartition(b") ")[2].split()
    gate._require(fields[0] in (b"R", b"S") and (proc / "ns/net").stat().st_ino == net,
                  "old ingress process unavailable")
    sockets = manual._sockets(proc)
    threads = []
    for task in (proc / "task").iterdir():
        gate._require(len(threads) < 256 and (task / "ns/net").stat().st_ino == net
                      and manual._sockets(task) == sockets, "unverified ingress thread descriptors")
        threads.append(int(task.name))
    gate._require(pid in threads and manual._sockets(proc) == sockets, "ingress sockets changed")
    return [pid, int(fields[1]), int(fields[19]), sorted(threads), sorted(sockets)]


def _listeners(proc, addresses):
    """Require no queued accept, half-close, upstream or competing listener."""
    listeners = {}
    for family in ("tcp", "tcp6"):
        for row in manual._read_table(proc / "net" / family):
            if not (row[1].endswith(_PORT) or row[2].endswith(_PORT)):
                continue
            if row[3] == b"06" and row[9] == b"0":  # TIME_WAIT has no application owner
                continue
            gate._require(family == "tcp" and row[3] == b"0A" and row[1] in addresses
                          and row[1] not in listeners and int(row[9]) > 0
                          and all(int(q, 16) == 0 for q in row[4].split(b":")),
                          "old ingress connection, backlog or competing listener")
            listeners[row[1]] = int(row[9])
    gate._require(listeners.keys() == addresses and len(set(listeners.values())) == len(addresses),
                  "old ingress listener missing")
    return listeners


def _proxy(roles):
    net = (_PROC / "self/ns/net").stat().st_ino
    sockets = _listeners(_PROC / "self", {_ipv4(a) for a in roles["proxies"]})
    rows = []
    for address, pid in sorted(roles["proxies"].items()):
        proc = _PROC / str(pid)
        gate._require((proc / "exe").samefile(_PROXY), "unverified ingress proxy")
        with (proc / "cmdline").open("rb") as stream:
            argv = stream.read(2049)
        expected = [_PROXY.as_posix(), "-proto", "tcp", "-host-ip", address, "-host-port", "5000",
                    "-container-ip", roles["gateway_ipv4"], "-container-port", "5000", "-use-listen-fd", ""]
        gate._require(argv == "\0".join(expected).encode(), "old forwarding route changed")
        row = _process(pid, net)
        gate._require(row[-1] == [sockets[_ipv4(address)]], "unresolved forwarding descriptor")
        rows.append(row)
    return net, rows


def _application(name, role):
    pids = _members(role)
    master = role["pid"]
    proc = _PROC / str(master)
    net = (proc / "ns/net").stat().st_ino
    bind = b"00000000" + _PORT
    listener = _listeners(proc, {bind})[bind]
    # The legacy daemons keep local control socketpairs. nginx also holds
    # the Docker DNS socket. Never exempt a descriptor merely absent in tcp.
    local = manual._read_table(proc / "net/unix")
    channels = {int(r[6]) for r in local if len(r) == 7 and r[3:6] == [b"00000000", b"0001", b"03"]}
    control = {int(r[6]) for r in local if len(r) == 8 and r[3:6] == [b"00010000", b"0001", b"01"]
               and r[7].endswith(b"/gunicorn.ctl")}
    master_fds = channels | (control if name == "api" else set())
    worker_fds = set()
    if name == "gateway":
        worker_fds = channels | {int(r[9]) for r in manual._read_table(proc / "net/udp")
                                 if r[2] == b"0B00007F:0035" and r[3] == b"01"}
    owners = []
    rows = []
    for pid in pids:
        row = _process(pid, net)
        allowed = set()
        if listener in row[-1]:
            gate._require((_PROC / str(pid) / "comm").read_bytes().strip() == _NAMES[name]
                          and (pid == master or row[1] == master), "unexpected listener owner")
            owners.append(pid)
            allowed = master_fds if pid == master else worker_fds
        gate._require(set(row[-1]) - {listener} <= allowed, "unresolved application descriptor")
        rows.append(row)
    gate._require(len(owners) == 2 and master in owners and _members(role) == pids,
                  "original ingress worker unavailable")
    return net, rows


def _sample(roles):
    chain = [_proxy(roles), *(_application(name, roles[name]) for name in _NAMES)]
    gate._require(len({item[0] for item in chain}) == 3, "ambiguous old network namespaces")
    return gate._hash([roles, chain])


def inspect_path(roles, *, checkpoint):
    """Inspect a reviewed binding under a continuous externally owned freeze.

    roles has gateway and api {id, pid}, gateway_ipv4 and proxies {host_ip: pid}.
    checkpoint() must independently revalidate the live barriers, sender epoch,
    actor identities, route and synchronous profile at every call and return a
    challenge-bound SHA-256 of that same held interval. Never pass a saved token.
    """
    start = time.monotonic()
    _validate(roles)
    binding = gate._hash(roles)
    epoch = checkpoint()
    gate._require(type(epoch) is str and gate.HEX64.fullmatch(epoch), "missing ingress freeze epoch")
    first = _sample(roles)
    gate._require(checkpoint() == epoch and _sample(roles) == first and checkpoint() == epoch
                  and gate._hash(roles) == binding and time.monotonic() - start < 5,
                  "old ingress identity or held interval changed")
    return {"scope": "legacy_synchronous_path", "epoch_sha256": epoch, "sample_sha256": first,
            "switch_authorized": False}
