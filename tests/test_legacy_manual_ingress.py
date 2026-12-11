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
