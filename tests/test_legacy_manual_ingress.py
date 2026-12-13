import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

import pytest

from scripts import legacy_manual_ingress as manual
from scripts import production_legacy_takeover as legacy
from services import admission_fence as gate


def test_foreign_handle_or_rule_never_removed(monkeypatch, tmp_path):
    fence = object.__new__(manual.ManualIngress)
    fence.name = "rss_m_" + "0" * 64
    fence.spec = {"address": "127.0.0.1", "port": 28888}
    row = {"table": {"handle": 4, "name": fence.name, "family": "inet"}}
    docs = iter([[{"metainfo": {}}, row], [{"metainfo": {}}, row, {"chain": {}}, {"rule": {}}, {"rule": {}}]])
    monkeypatch.setattr(fence, "_nft", lambda args: gate._encoded({"nftables": next(docs)}))
    with pytest.raises(gate.AdmissionError, match="foreign manual fence"):
        fence._table()


def _kernel_lab(root, outer):
    assert os.geteuid() == 0 and Path("/proc/self/ns/net").stat().st_ino != outer
    assert socket.if_nameindex() == [(1, "lo")]
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    operation = "7" * 64
    with socket.create_server(("127.0.0.1", 0)) as server:
        address = server.getsockname()
        nft, _ = legacy._record(os.path.realpath(shutil.which("nft")), executable=True)
        spec = {"boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                "netns": Path("/proc/self/ns/net").stat().st_ino, "address": address[0], "port": address[1],
                "sender": legacy._process(os.getpid()), "nft": nft}
        fence = manual.ManualIngress(operation, spec, root)
        with socket.create_connection(address) as previous, server.accept()[0] as old:
            child = os.fork()
            if child == 0:
                try:
                    fence.hold()
                    os.kill(os.getpid(), 9)
                except BaseException:
                    os._exit(17)
            assert os.waitpid(child, 0)[1] == 9
            assert fence.query()["pending"] > 0
            with pytest.raises(gate.AdmissionError, match="still draining"):
                fence.withdraw()
            with pytest.raises(ConnectionRefusedError):
                socket.create_connection(address, timeout=1)
            previous.sendall(b"old")
            assert old.recv(3) == b"old"
            old.shutdown(socket.SHUT_RDWR)
            previous.shutdown(socket.SHUT_RDWR)
        fence.withdraw()
        with socket.create_connection(address, timeout=1), server.accept()[0]:
            fence.opened()


def test_real_kernel_holds_after_installer_death_and_restores(tmp_path):
    if sys.platform != "linux" or os.geteuid() != 0 or not all(shutil.which(x) for x in ("unshare", "nft", "ip")):
        pytest.skip("needs isolated Linux network administration")
    if subprocess.run(["unshare", "--net", "true"], capture_output=True).returncode:
        pytest.skip("cannot create independent network namespace")
    code = ("import runpy,sys; from pathlib import Path; "
            "runpy.run_path(sys.argv[1])['_kernel_lab'](Path(sys.argv[2]), int(sys.argv[3]))")
    subprocess.run(["unshare", "--net", sys.executable, "-c", code, str(Path(__file__).resolve()), str(tmp_path),
                    str(Path("/proc/self/ns/net").stat().st_ino)], timeout=20, check=True,
                   cwd=Path(__file__).resolve().parents[1])


class NftFixture:
    """Model the netlink JSON and atomic batch for a single private rule."""

    def __init__(self, path, name, address):
        self.path, self.name = path, name
        host, port = address
        self.add = (f"create table inet {name}\n"
                    f"add chain inet {name} barrier {{ type filter hook input priority -5; policy accept; }}\n"
                    f"add rule inet {name} barrier ip daddr {host} tcp dport {port} "
                    "tcp flags & (syn | ack) == syn reject with tcp reset\n").encode()
        self.handles = None
        self.writes = []
        common = {"family": "inet", "table": name}
        self.chain = dict(common, name="barrier", type="filter", hook="input", prio=-5, policy="accept")
        flags = {"&": [{"payload": {"protocol": "tcp", "field": "flags"}}, ["syn", "ack"]]}
        predicates = [
            ({"payload": {"protocol": "ip", "field": "daddr"}}, host),
            ({"payload": {"protocol": "tcp", "field": "dport"}}, port),
            (flags, "syn"),
        ]
        expr = [{"match": {"op": "==", "left": left, "right": right}} for left, right in predicates]
        self.rule = dict(common, chain="barrier", expr=expr + [{"reject": {"type": "tcp reset"}}])

    def run(self, argv, *, input, **kwargs):
        assert argv[0] == str(self.path) and kwargs["cwd"] == "/" and kwargs["timeout"] == 2
        args = argv[1:]
        if args == ["-f", "-"]:
            if self.handles is None:
                assert input == self.add
                self.handles = [31, 7, 13]
            else:
                assert input == f"delete table inet handle {self.handles[0]}\n".encode()
                self.handles = None
            self.writes.append(input)
            return subprocess.CompletedProcess(argv, 0, b"")
        assert input is None
        rows = [{"metainfo": {}}]
        if self.handles:
            rows.append({"table": {"name": self.name, "family": "inet", "handle": self.handles[0]}})
        if args == ["-j", "-a", "list", "table", "inet", self.name]:
            rows.extend([{"chain": dict(self.chain, handle=self.handles[1])},
                         {"rule": dict(self.rule, handle=self.handles[2])}])
        else:
            assert args == ["-j", "-a", "list", "tables"]
        return subprocess.CompletedProcess(argv, 0, gate._encoded({"nftables": rows}))


@pytest.mark.skipif(sys.platform != "linux", reason="uses Linux process and socket identities")
def test_reopen_and_withdraw_only_the_original_nft_generation(monkeypatch, tmp_path):
    operation = "4" * 64
    nft = tmp_path / "fixture-nft"
    nft.write_text("#!/bin/false\n")
    nft.chmod(0o700)
    monkeypatch.setattr(legacy, "ROOT_UID", os.geteuid())
    with socket.create_server(("127.0.0.1", 0)) as server:
        host, port = server.getsockname()
        spec = {"boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                "netns": Path("/proc/self/ns/net").stat().st_ino, "address": host, "port": port,
                "sender": legacy._process(os.getpid()), "nft": legacy._record(nft, executable=True)[0]}
        model = NftFixture(nft, "rss_m_" + operation, (host, port))
        monkeypatch.setattr(manual.subprocess, "run", model.run)
        fence = manual.ManualIngress(operation, spec, tmp_path)
        assert fence.hold() == {"handles": [31, 7, 13], "pending": 0}
        reopened = manual.ManualIngress(operation, spec, tmp_path)
        with pytest.raises(gate.AdmissionError, match="already attempted"):
            reopened.hold()
        model.handles[0] = 42
        with pytest.raises(gate.AdmissionError, match="replaced"):
            reopened.withdraw()
        model.handles[0] = 31
        model.chain["prio"] = 0
        with pytest.raises(gate.AdmissionError, match="rule differs"):
            reopened.withdraw()
        model.chain["prio"] = -5
        with socket.create_connection((host, port)), server.accept()[0]:
            with pytest.raises(gate.AdmissionError, match="still draining"):
                reopened.withdraw()
        assert model.writes == [model.add]
        reopened.withdraw()
        assert model.writes == [model.add, b"delete table inet handle 31\n"]
        manual.ManualIngress(operation, spec, tmp_path).opened()
