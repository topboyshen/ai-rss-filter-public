"""Kernel-held admission barrier for the single reviewed IPv4 Miniflux listener."""
from __future__ import annotations

import ipaddress
import os
from pathlib import Path
import socket
import subprocess

from scripts import production_legacy_takeover as legacy
from services import admission_fence as gate
from services import receiver_drain_storage as disk


def _read_table(path):
    with path.open("rb") as stream:
        raw = stream.read(2 * 1024**2 + 1)
    gate._require(len(raw) <= 2 * 1024**2, "TCP inventory exceeds budget")
    return [line.split() for line in raw.splitlines()[1:]]


def _sockets(proc):
    sockets = set()
    with os.scandir(proc / "fd") as entries:
        for i, entry in enumerate(entries):
            gate._require(i < 4096, "sender descriptor budget exceeded")
            target = os.readlink(entry.path)
            if target.startswith("socket:["):
                sockets.add(int(target[8:-1]))
    return sockets


def _listeners(spec):
    process = spec["sender"]
    pid = process["pid"]
    proc = Path("/proc") / str(pid)
    gate._require(legacy._process(pid) == process and
                  (proc / "ns/net").stat().st_ino == spec["netns"], "sender identity changed")
    sockets = _sockets(proc)
    port = "%04X" % spec["port"]
    expected = socket.inet_aton(spec["address"])[::-1].hex().upper() + ":" + port
    listeners, pending = [], 0
    for table in ("tcp", "tcp6"):
        for fields in _read_table(proc / "net" / table):
            address, state = fields[1].decode("ascii"), fields[3]
            if state == b"0A":
                if int(fields[9]) in sockets:
                    listeners.append((table, address))
                elif address.rpartition(":")[2] == port:
                    # A second listener can answer a probe or serve a manual request.
                    # Treat IPv6 as ambiguous even when this sample looks IPv6-only.
                    gate._require(table == "tcp" and address not in
                                  (expected, "00000000:" + port),
                                  "competing listener on the reviewed sender port")
            if table == "tcp" and address == expected and state != b"06":
                # Includes sockets still on the accept queue and half-closed requests.
                pending += (int(fields[4].split(b":")[1], 16) if state == b"0A" else 1)
    gate._require(listeners == [("tcp", expected)] and _sockets(proc) == sockets
                  and legacy._process(pid) == process, "old listener or socket set changed")
    return pending


def _match(proto, field, value):
    return {"match": {"op": "==", "left": {"payload": {"protocol": proto, "field": field}}, "right": value}}


class ManualIngress:
    """Use inside the retained release/cron writer locks. Does not touch webhook egress."""

    def __init__(self, operation, spec, root):
        gate._require(isinstance(operation, str) and gate.HEX64.fullmatch(operation)
                      and set(spec) == {"boot", "netns", "address", "port", "sender", "nft"}
                      and str(ipaddress.IPv4Address(spec["address"])) == spec["address"]
                      and not ipaddress.IPv4Address(spec["address"]).is_unspecified
                      and type(spec["port"]) is int and 0 < spec["port"] < 65536, "invalid listener binding")
        self.spec = spec
        self.name = "rss_m_" + operation
        self.root = disk.directory(root)
        self.binding = gate._hash([operation, spec, disk.identity(root)])
        legacy._bound(spec["nft"], executable=True)
        self._check()

    def _check(self):
        gate._require(Path("/proc/sys/kernel/random/boot_id").read_text().strip() == self.spec["boot"]
                      and Path("/proc/self/ns/net").stat().st_ino == self.spec["netns"],
                      "manual ingress boot or namespace changed")
        legacy._metadata(self.spec["nft"])

    def _nft(self, args, script=None):
        self._check()
        result = subprocess.run([self.spec["nft"]["path"], *args], input=script, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env={"LC_ALL": "C"}, cwd="/", timeout=2)
        gate._require(result.returncode == 0 and len(result.stdout) <= 1024**2, "nft transaction unconfirmed")
        return result.stdout

    def _table(self):
        tables = gate._parsed(self._nft(["-j", "-a", "list", "tables"]))["nftables"]
        handles = [r["table"]["handle"] for r in tables if r.get("table", {}).get("family") == "inet"
                   and r["table"]["name"] == self.name]
        if not handles:
            return None
        data = gate._parsed(self._nft(["-j", "-a", "list", "table", "inet", self.name]))["nftables"]
        gate._require(len(data) == 4 and [set(r) for r in data] == [{"metainfo"}, {"table"}, {"chain"}, {"rule"}],
                      "foreign manual fence contents")
        table, chain, rule = [dict(row[k]) for row, k in zip(data[1:], ("table", "chain", "rule"), strict=True)]
        actual = [v.pop("handle") for v in (table, chain, rule)]
        gate._require(handles == actual[:1] and all(type(v) is int and v > 0 for v in actual),
                      "manual fence handles changed")
        common = {"family": "inet", "table": self.name}
        flags = _match("tcp", "flags", "syn")
        flags["match"]["left"] = {"&": [flags["match"]["left"], ["syn", "ack"]]}
        expr = [_match("ip", "daddr", self.spec["address"]), _match("tcp", "dport", self.spec["port"]),
                flags, {"reject": {"type": "tcp reset"}}]
        gate._require(table == {"family": "inet", "name": self.name} and
                      chain == dict(common, name="barrier", type="filter", hook="input", prio=-5, policy="accept")
                      and rule == dict(common, chain="barrier", expr=expr), "manual fence rule differs")
        return actual

    def hold(self):
        intent = self.root / "manual.intent"
        gate._require(not gate._present(intent) and not gate._present(intent.with_suffix(".intent.pending"))
                      and self._table() is None, "manual fence already attempted")
        _listeners(self.spec)
        disk.once(intent, {"binding": self.binding})
        name = self.name
        self._nft(["-f", "-"], (f"create table inet {name}\n"
                  f"add chain inet {name} barrier {{ type filter hook input priority -5; policy accept; }}\n"
                  f"add rule inet {name} barrier ip daddr {self.spec['address']} tcp dport {self.spec['port']} "
                  "tcp flags & (syn | ack) == syn reject with tcp reset\n").encode("ascii"))
        handles = self._table()
        gate._require(handles is not None, "manual fence creation uncertain")
        disk.once(self.root / "manual.held", {"binding": self.binding, "handles": handles})
        return self.query()

    def query(self):
        self._check()
        held = disk.confirm(self.root / "manual.held")
        handles = self._table()
        gate._require(handles is not None and held == {"binding": self.binding, "handles": handles},
                      "manual fence replaced or absent")
        return {"handles": handles, "pending": _listeners(self.spec)}

    def withdraw(self):
        value = self.query()
        gate._require(value["pending"] == 0, "old manual connection still draining")
        path = self.root / "manual.withdraw"
        gate._require(not gate._present(path) and not gate._present(path.with_suffix(".withdraw.pending")),
                      "manual withdrawal already attempted")
        disk.once(path, {"binding": self.binding, **value})
        self._nft(["-f", "-"], f"delete table inet handle {value['handles'][0]}\n".encode("ascii"))
        self.opened()

    def opened(self):
        gate._require(disk.confirm(self.root / "manual.withdraw")["binding"] == self.binding
                      and self._table() is None, "manual ingress restoration unconfirmed")
        _listeners(self.spec)
