"""Read the stopped, approved linux/amd64 Miniflux 2.3.2 scheduler profile.

Only Go scheduler metadata, parked return PCs and worker wait links are
decoded. Never capture arguments, locals, request buffers or process dumps.
The executable digest is part of the ABI. No PID or offset is a CLI option.
"""
from bisect import bisect_right
import hashlib
import os
from pathlib import Path
import select
import struct
import time

from scripts import legacy_frozen_witness as witness
from scripts import legacy_delivery_custody as custody
from scripts import legacy_sender_idle as idle
from scripts import production_legacy_takeover as legacy
from services import admission_fence as gate

need = gate._require
# The upstream 2.3.2 release is stripped. These are the reviewed image's
# Go 1.26.4 pclntab, text address and runtime.allgs publication fields.
_PCLN = 0xABC620
_TEXT = 0x401000
_ALLGS, _LENGTH, _BASE, _LOCK = 0x1AF25C0, 0x1B16940, 0x1AF10D8, 0x1B16938
MAX_SECONDS = 5
MAX_READ = 8 * 1024**2
MAX_PACKET = 256 * 1024


def _symbols(binary):
    need(hashlib.sha256(binary).hexdigest() == idle.BINARY_SHA256, "unknown Miniflux runtime")
    table = binary[_PCLN:]
    magic, _, _, quantum, ptr, count, _, text, names, _, _, _, funcs = struct.unpack_from("<IBBBB8Q", table)
    need((magic, quantum, ptr, count, text) == (0xFFFFFFF1, 1, 8, 21160, 0), "unknown Miniflux function table")
    starts, labels = [], []
    for i in range(count):
        entry, offset = struct.unpack_from("<II", table, funcs + 8 * i)
        address, name = struct.unpack_from("<Ii", table, funcs + offset)
        need(address == entry, "unexpected function table entry")
        starts.append(_TEXT + entry)
        labels.append(table[names + name:table.index(b"\0", names + name)].decode())
    starts.append(_TEXT + struct.unpack_from("<I", table, funcs + 8 * count)[0])

    def lookup(pc):
        index = bisect_right(starts, pc) - 1
        need(0 <= index < count, "unknown Miniflux frame")
        return labels[index]
    return lookup


def _word(raw, offset=0):
    return struct.unpack_from("<Q", raw, offset)[0]


def _stack(g, status, base, label, read):
    pc, sp = _word(g, 64), _word(g, 56)
    if status == 3:  # _Gsyscall
        need(pc == _word(g, 112) and sp == _word(g, 104), "syscall state changed")
        return [label(pc - base - 1)]
    if status != 4:  # Running, runnable and GC transition states always block.
        return []
    low, high = struct.unpack_from("<QQ", g)
    need(0 < low <= sp < high and high - low <= 128 * 1024**2, "invalid parked stack")
    frames = [label(pc - base - 1)]
    frame = _word(g, 96)
    while frame:
        need(sp <= frame <= high - 16 and len(frames) < 140, "invalid parked frame")
        parent, ret = struct.unpack("<QQ", read(frame, 16))
        if ret:
            frames.append(label(ret - base - 1))
        need(not parent or parent > frame, "invalid parked frame chain")
        frame = parent
    return frames


def _pool(workers, read):
    if not workers:
        return None
    wait = next(iter(workers.values()))[1]
    channel = _word(read(wait + 88, 8))
    header = read(channel, 112)
    current, previous, receivers = _word(header, 64), 0, set()
    while current:
        need(len(receivers) < len(workers), "unexpected Miniflux receiver count")
        link = read(current, 104)
        need(_word(link) in workers, "unknown Miniflux worker")
        number, waiting, low, high = workers[_word(link)]
        need(waiting == current and _word(link, 16) == previous and low <= _word(link, 24) <= high - 32
             and not link[60] and not _word(link, 72) and _word(link, 88) == channel and number not in receivers,
             "inconsistent Miniflux worker wait link")
        receivers.add(number)
        previous, current = current, _word(link, 8)
    need(previous == _word(header, 72) and len(receivers) == len(workers), "missing Miniflux receiver")
    return {"queued": _word(header), "capacity": _word(header, 8), "element_bytes": struct.unpack_from("<H", header, 24)[0],
            "closed": any(header[28:32]), "locked": bool(_word(header, 104)),
            "send_waiters": bool(_word(header, 80) or _word(header, 88)), "receivers": sorted(receivers)}


def _sample(read, base, label, binding, threads):
    start, size, capacity = struct.unpack("<QQQ", read(base + _ALLGS, 24))
    # Even a dead slot carries a 64-character digest. Two larger inventories
    # cannot fit in the authenticated packet, including the caller's envelope.
    need(2 < size <= capacity < 8192 and size <= 1536 and not _word(read(base + _LOCK, 8))
         and _word(read(base + _LENGTH, 8)) == size and _word(read(base + _BASE, 8)) == start,
         "Go scheduler is updating its inventory")
    slots = struct.unpack(f"<{size}Q", read(start, size * 8))
    need(len(set(slots)) == size and all(slot and not slot % 8 for slot in slots), "invalid Go scheduler inventory")
    rows, workers = [], {}
    for slot in slots:
        g = read(slot, 328)
        status = struct.unpack_from("<I", g, 144)[0]
        row = {"status": status, "slot": gate._hash(slot)}
        rows.append(row)
        if status == 6:  # _Gdead
            continue
        if status == 11:  # _Gdeadextra
            need(not _word(g, 304), "unknown extra goroutine")
            row.update(start=None, syscall_matches=_word(g, 64) == _word(g, 112), stack=[label(_word(g, 64) - base - 1)])
            continue
        stack = _stack(g, status, base, label, read)
        row.update(id=_word(g, 152), start=label(_word(g, 304) - base), stack=stack, reason=g[176],
                   param=bool(_word(g, 136)), waiting=bool(_word(g, 320)))
        if row["start"] == idle._WORKER and stack == idle._IDLE[idle._WORKER]["stack"] and row["waiting"]:
            workers[slot] = (row["id"], _word(g, 320), _word(g), _word(g, 8))
    return {"binding_sha256": binding, "threads": threads, "binary_sha256": idle.BINARY_SHA256,
            "allgs": {"count": size, "published_count": _word(read(base + _LENGTH, 8)),
                      "same_base": start == _word(read(base + _BASE, 8)), "unlocked": not _word(read(base + _LOCK, 8))},
            "rows": rows, "pool": _pool(workers, read)}


def _image_base(proc, executable):
    with (proc / "maps").open("rb") as stream:
        raw = stream.read(1024**2 + 1)
    need(len(raw) <= 1024**2, "Miniflux mapping budget exceeded")
    matches = []
    for line in raw.splitlines():
        address, permissions, offset, device, inode, *_ = line.split()
        major, minor = device.split(b":")
        if (permissions == b"r-xp" and int(offset, 16) == 0 and int(inode) == executable.st_ino
                and os.makedev(int(major, 16), int(minor, 16)) == executable.st_dev):
            matches.append(int(address.split(b"-")[0], 16))
    need(len(matches) == 1, "unrecognized Miniflux image mapping")
    return matches[0] - 0x400000


def observe(plan, request):
    """Sample only the pinned sender behind an approved, live, stopped challenge."""
    deadline = time.monotonic() + MAX_SECONDS
    remaining = MAX_READ
    before = witness.kernel_observation(plan, request)
    custody.authorize_census(plan, request["phase"], before, legacy._process)
    sender = before["sender"]
    identity = sender["process"]
    pid = identity["pid"]
    proc = Path("/proc") / str(pid)
    binding = gate._hash([request, identity])
    handle = os.pidfd_open(pid)
    try:
        poll = select.poll()
        poll.register(handle, select.POLLIN)

        def check():
            need(time.monotonic() < deadline, "Miniflux observation expired")
            need(not poll.poll(0) and legacy._process(pid) == identity
                 and witness._task_epoch(sender) == before["scheduling_epoch_sha256"], "sender resumed or changed")

        check()
        with (proc / "exe").open("rb") as source:
            label = _symbols(source.read(128 * 1024**2 + 1))
            base = _image_base(proc, os.fstat(source.fileno()))
        check()
        with (proc / "mem").open("rb", buffering=0) as stopped:
            def read(address, size):
                nonlocal remaining
                remaining -= size
                need(time.monotonic() < deadline and remaining >= 0, "Miniflux observation budget exceeded")
                need(address >= 4096 and 0 < size <= 65536, "invalid scheduler field")
                data = os.pread(stopped.fileno(), size, address)
                need(len(data) == size, "short scheduler read")
                return data

            snapshots = []
            for _ in range(2):
                check()
                snapshots.append(_sample(read, base, label, binding, sender["threads"]))
                need(2 * len(gate._encoded(snapshots[-1])) + 3 <= MAX_PACKET, "Miniflux snapshots exceed packet budget")
                check()
        need(witness.kernel_observation(plan, request) == before and snapshots[0] == snapshots[1],
             "inconsistent frozen Miniflux observations")
        check()
        return before, snapshots
    finally:
        os.close(handle)
