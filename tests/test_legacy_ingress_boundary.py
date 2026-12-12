"""Exercise the old receiver boundary on a synthetic proc/cgroup tree."""
import os
from pathlib import Path
import socket
import struct
import sys
import time

import pytest

from scripts import legacy_ingress_boundary as path
from services import admission_fence as gate


EPOCH = "f" * 64


def _row(address, inode, state="0A", queue="0:0"):
    return f"0: {address}:1388 00000000:0000 {state} {queue} 0 0 0 0 {inode}\n"


@pytest.fixture
def roles(tmp_path, monkeypatch):
    root = tmp_path / "proc"
    cg = tmp_path / "cgroup"
    proxy = tmp_path / "docker-proxy"
    proxy.touch()
    monkeypatch.setattr(path, "_PROC", root)
    monkeypatch.setattr(path, "_CGROUP", cg)
    monkeypatch.setattr(path, "_PROXY", proxy)
    spec = {"gateway": {"pid": 20, "id": "b" * 64}, "api": {"pid": 30, "id": "c" * 64},
            "proxies": {"127.0.0.1": 10, "192.0.2.1": 11}, "gateway_ipv4": "192.0.2.2"}

    def namespace(owner, listeners):
        proc = root / str(owner)
        (proc / "ns").mkdir(parents=True)
        (proc / "ns/net").touch()
        (proc / "net").mkdir()
        for family in ("tcp", "tcp6", "udp", "unix"):
            (proc / "net" / family).write_text("Header\n" + (listeners if family == "tcp" else ""))

    def process(pid, parent, namespace, listener, name):
        proc = root / str(pid)
        (proc / "fd").mkdir(parents=True)
        (proc / "fd/3").symlink_to(f"socket:[{listener}]")
        (proc / "stat").write_text(f"{pid} ({name}) S {parent}" + " 1" * 17 + " 4123")
        (proc / "comm").write_text(name + "\n")
        if namespace != pid:
            (proc / "ns").symlink_to(root / str(namespace) / "ns")
        (proc / "task").mkdir()
        (proc / "task" / str(pid)).symlink_to(proc)

    namespace("self", _row("0100007F", 101) + _row("010200C0", 102))
    for address, pid in spec["proxies"].items():
        process(pid, 1, "self", pid + 91, "docker-proxy")
        (root / str(pid) / "exe").symlink_to(proxy)
        argv = [str(proxy), "-proto", "tcp", "-host-ip", address, "-host-port", "5000",
                "-container-ip", spec["gateway_ipv4"], "-container-port", "5000", "-use-listen-fd", ""]
        (root / str(pid) / "cmdline").write_bytes("\0".join(argv).encode())

    for role, name in (("gateway", "nginx"), ("api", "gunicorn")):
        pid = spec[role]["pid"]
        namespace(pid, _row("00000000", pid + 100) + _row("0100007F", 0, "06"))
        group = "system.slice/docker-" + spec[role]["id"] + ".scope"
        (cg / group).mkdir(parents=True)
        (cg / group / "cgroup.procs").write_text(f"{pid}\n{pid + 1}\n")
        for actor in (pid, pid + 1):
            process(actor, 1 if actor == pid else pid, pid, pid + 100, name)
            (root / str(actor) / "cgroup").write_text("1:rdma:/\n0::/" + group + "\n")
    (root / "20/net/udp").write_text("Header\n0: 0 0B00007F:0035 01 0 0 0 0 0 141\n")
    (root / "21/fd/4").symlink_to("socket:[141]")
    (root / "30/net/unix").write_text("Header\n0: 0 0 00000000 0001 03 142\n")
    (root / "30/fd/4").symlink_to("socket:[142]")
    return spec


def test_inspects_all_hops_twice_without_authorizing(roles):
    epochs = iter([EPOCH] * 3)
    report = path.inspect_path(roles, checkpoint=lambda: next(epochs))
    assert not list(epochs)
    assert report == {"scope": "legacy_synchronous_path", "epoch_sha256": EPOCH,
                      "switch_authorized": False, "sample_sha256": path._sample(roles)}


@pytest.mark.parametrize("filename,content", [
    ("self/net/tcp", _row("0100007F", 101, queue="0:1")),
    ("20/net/tcp", _row("00000000", 120) + _row("0100007F", 201, "01")),
    ("30/net/tcp6", _row("0" * 32, 221)),
    ("30/net/tcp", _row("00000000", 130) + _row("0100007F", 202, "08")),
    ("10/cmdline", "changed"),
    ("31/comm", "unknown"),
    ("21/cgroup", "0::/different"),
])
def test_busy_or_unverified_path_never_returns_evidence(roles, filename, content):
    (path._PROC / filename).write_text(("Header\n" if "/net/" in filename else "") + content)
    with pytest.raises(gate.AdmissionError):
        path.inspect_path(roles, checkpoint=lambda: EPOCH)


@pytest.mark.parametrize("actor", ["11", "20", "21", "30", "31"])
def test_orphaned_socket_missing_from_tcp_table_still_blocks(roles, actor):
    (path._PROC / actor / "fd/9").symlink_to("socket:[9001]")
    with pytest.raises(gate.AdmissionError, match="descriptor"):
        path.inspect_path(roles, checkpoint=lambda: EPOCH)


def test_worker_replacement_between_samples_is_not_a_drain(roles):
    calls = []

    def recheck():
        calls.append(True)
        if len(calls) == 2:
            stat = path._PROC / "31/stat"
            stat.write_text(stat.read_text().replace("4123", "4124"))
        return EPOCH

    with pytest.raises(gate.AdmissionError, match="changed"):
        path.inspect_path(roles, checkpoint=recheck)


def test_unlisted_host_publication_and_lost_epoch_block(roles):
    epochs = iter([EPOCH, EPOCH, "e" * 64])
    with pytest.raises(gate.AdmissionError, match="changed"):
        path.inspect_path(roles, checkpoint=lambda: next(epochs))
    del roles["proxies"]["192.0.2.1"]
    with pytest.raises(gate.AdmissionError, match="competing listener"):
        path.inspect_path(roles, checkpoint=lambda: EPOCH)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux TCP reset and descriptor accounting")
def test_real_reset_hides_request_from_tcp_but_not_application(roles):
    # Simulate a synchronous handler blocked after reading the request body.
    with socket.create_server(("127.0.0.1", 0)) as server:
        with socket.create_connection(server.getsockname(), timeout=2) as client, server.accept()[0] as handler:
            handler.settimeout(2)
            client.sendall(b"body")
            assert handler.recv(4, socket.MSG_WAITALL) == b"body"
            inode = os.fstat(handler.fileno()).st_ino
            client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            client.close()
            with pytest.raises(ConnectionResetError):
                handler.recv(1)
            proc = Path("/proc/self")
            until = time.monotonic() + 2
            while any(int(r[9]) == inode for r in path.manual._read_table(proc / "net/tcp")):
                assert time.monotonic() < until
                time.sleep(.01)
            assert inode in path.manual._sockets(proc)
            (path._PROC / "31/fd/5").symlink_to(os.readlink(proc / "fd" / str(handler.fileno())))
            with pytest.raises(gate.AdmissionError, match="application descriptor"):
                path.inspect_path(roles, checkpoint=lambda: EPOCH)


def test_worker_cannot_hide_extra_descriptor_as_local_control_socket(roles):
    (path._PROC / "31/fd/4").symlink_to("socket:[142]")
    with pytest.raises(gate.AdmissionError, match="application descriptor"):
        path.inspect_path(roles, checkpoint=lambda: EPOCH)


def test_divergent_thread_descriptor_table_is_unverifiable(roles):
    actor = path._PROC / "31"
    thread = actor / "task/32"
    (thread / "fd").mkdir(parents=True)
    (thread / "ns").symlink_to(actor / "ns")
    (thread / "fd/3").symlink_to("socket:[130]")
    (thread / "fd/4").symlink_to("socket:[997]")
    with pytest.raises(gate.AdmissionError, match="thread descriptors"):
        path.inspect_path(roles, checkpoint=lambda: EPOCH)
