"""Synthetic scheduler records only. No kernel process or memory interfaces."""
import hashlib
import inspect
import os
import struct
from types import SimpleNamespace

import pytest

from scripts import legacy_stock_profile as profile
from services.admission_fence import AdmissionError


def words(length, values):
    record = bytearray(length)
    for offset, number in values.items():
        struct.pack_into("<Q", record, offset, number)
    return bytes(record)


def test_artificial_symbol_table_is_bound_to_digest_and_abi(monkeypatch):
    # Keep the header's required count but use only two invented labels.
    count, funcs = 21160, 96
    data_start = 8 * (count + 1)
    raw = bytearray(funcs + data_start + count * 8)
    struct.pack_into("<IBBBB8Q", raw, 0, 0xfffffff1, 0, 0, 1, 8, count, 0, 0, 72, 0, 0, 0, funcs)
    raw[72:80] = b"one\0two\0"
    for i in range(count):
        struct.pack_into("<II", raw, funcs + i * 8, i, data_start + i * 8)
        struct.pack_into("<Ii", raw, funcs + data_start + i * 8, i, 4 if i == count - 1 else 0)
    struct.pack_into("<I", raw, funcs + count * 8, count)
    monkeypatch.setattr(profile, "_PCLN", 0)
    monkeypatch.setattr(profile, "_TEXT", 100)
    with pytest.raises(AdmissionError, match="unknown Miniflux runtime"):
        profile._symbols(raw)

    def decode():
        monkeypatch.setattr(profile.idle, "BINARY_SHA256", hashlib.sha256(raw).hexdigest())
        return profile._symbols(raw)

    label = decode()
    assert label(100) == "one" and label(100 + count - 1) == "two"
    for outside in (99, 100 + count):
        with pytest.raises(AdmissionError, match="unknown Miniflux frame"):
            label(outside)
    raw[funcs + data_start] = 1
    with pytest.raises(AdmissionError, match="unexpected function table entry"):
        decode()
    raw[7] = 4
    with pytest.raises(AdmissionError, match="unknown Miniflux function table"):
        decode()


def test_parked_frames_and_syscall_use_only_named_synthetic_fields():
    snapshot = words(128, {0: 16, 8: 80, 56: 32, 64: 3, 96: 40, 104: 32, 112: 3})
    frames = {40: struct.pack("<QQ", 64, 5), 64: struct.pack("<QQ", 0, 0)}

    def read(slot, size):
        assert size == 16
        return frames[slot]

    assert profile._stack(snapshot, 3, 0, str, read) == ["2"]
    assert profile._stack(snapshot, 4, 0, str, read) == ["2", "4"]
    assert profile._stack(snapshot, 2, 0, str, read) == []
    for offset, value, status, reason in ((112, 4, 3, "syscall state"), (8, 32, 4, "parked stack"),
                                          (96, 72, 4, "parked frame")):
        changed = bytearray(snapshot)
        struct.pack_into("<Q", changed, offset, value)
        with pytest.raises(AdmissionError, match=reason):
            profile._stack(changed, status, 0, str, read)
    frames[40] = struct.pack("<QQ", 40, 5)
    with pytest.raises(AdmissionError, match="frame chain"):
        profile._stack(snapshot, 4, 0, str, read)


@pytest.mark.parametrize(("fault", "reason"), [("none", None), ("cycle", "receiver count"),
                         ("foreign", "unknown Miniflux worker"), ("element", "worker wait link"),
                         ("tail", "missing Miniflux receiver")])
def test_channel_inventory(fault, reason):
    wait, channel, slot = 200, 400, 2
    workers = {slot: (7, wait, 16, 80)}
    records = {(wait + 88, 8): struct.pack("<Q", channel),
               (channel, 112): words(112, {0: 3, 8: 4, 24: 32, 64: wait, 72: 0 if fault == "tail" else wait}),
               (wait, 104): words(104, {0: 8 if fault == "foreign" else slot, 8: wait if fault == "cycle" else 0,
                                        24: 79 if fault == "element" else 32, 88: channel})}
    def read(tag, size):
        return records[tag, size]
    assert profile._pool({}, read) is None
    if reason:
        with pytest.raises(AdmissionError, match=reason):
            profile._pool(workers, read)
    else:
        assert profile._pool(workers, read) == {"queued": 3, "capacity": 4, "element_bytes": 32, "closed": False,
                                                "locked": False, "send_waiters": False, "receivers": [7]}


def test_scheduler_inventory_and_generation(monkeypatch):
    for name, value in {"_ALLGS": 8, "_LENGTH": 32, "_BASE": 40, "_LOCK": 48}.items():
        monkeypatch.setattr(profile, name, value)
    slots = (104, 112, 120)
    table = {8: struct.pack("<QQQ", 64, 3, 3), 32: words(8, {0: 3}), 40: words(8, {0: 64}), 48: bytes(8),
             64: struct.pack("<3Q", *slots), 104: words(328, {144: 6}), 112: words(328, {144: 11, 64: 8, 112: 8}),
             120: words(328, {0: 16, 8: 80, 144: 4, 152: 7, 304: 11, 320: 200})}
    def read(tag, size):
        assert len(table[tag]) == size
        return table[tag]
    worker = profile.idle._WORKER
    monkeypatch.setattr(profile, "_stack", lambda *args: profile.idle._IDLE[worker]["stack"])
    monkeypatch.setattr(profile, "_pool", lambda workers, _: sorted(workers.values()))
    def sample():
        return profile._sample(read, 0, {7: "end", 11: worker}.__getitem__, "binding", ["thread"])
    result = sample()
    assert result["allgs"] == {"count": 3, "published_count": 3, "unlocked": True, "same_base": True}
    assert [row["status"] for row in result["rows"]] == [6, 11, 4]
    assert result["rows"][1]["syscall_matches"] and result["rows"][1]["stack"] == ["end"]
    assert result["pool"] == [(7, 200, 16, 80)]
    with monkeypatch.context() as patch:
        patch.setitem(table, 120, words(328, {144: 4, 152: 7, 304: 11}))
        assert sample()["pool"] == []
    for tag, changed, reason in ((32, words(8, {0: 4}), "updating"), (48, words(8, {0: 1}), "updating"),
                                 (64, struct.pack("<3Q", 104, 104, 112), "invalid Go scheduler inventory"),
                                 (112, words(328, {144: 11, 304: 5}), "extra goroutine")):
        with monkeypatch.context() as patch:
            patch.setitem(table, tag, changed)
            with pytest.raises(AdmissionError, match=reason):
                sample()


def test_maps_require_one_matching_image_and_bounded_size(tmp_path):
    binary = SimpleNamespace(st_dev=os.makedev(1, 2), st_ino=33)
    maps = tmp_path / "maps"
    match = b"500000-600000 r-xp 0 1:2 33 synthetic\n"
    maps.write_bytes(b"1000-2000 r--p 0 1:2 33 ignore\n" + match)
    assert profile._image_base(tmp_path, binary) == 0x100000
    for raw, reason in ((match * 2, "mapping"), (match.replace(b"1:2", b"1:3"), "mapping"),
                        (b"x" * (1024**2 + 1), "budget")):
        maps.write_bytes(raw)
        with pytest.raises(AdmissionError, match=reason):
            profile._image_base(tmp_path, binary)


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    # The PID is fictional. All three files are ordinary fixture files. A
    # second guard validates the file identity on every permitted positional read.
    pid = 99_000_000
    identity = {"pid": pid, "start_ticks": 5}
    sender = {"process": identity, "threads": ["synthetic"]}
    frozen = {"sender": sender, "scheduling_epoch_sha256": "first"}
    proc = tmp_path / str(pid)
    proc.mkdir()
    (proc / "exe").write_bytes(b"fixture")
    (proc / "handle").touch()
    info = (proc / "exe").stat()
    maps = f"0-100 r-xp 0 {os.major(info.st_dev):x}:{os.minor(info.st_dev):x} {info.st_ino} fixture\n"
    (proc / "maps").write_text(maps)
    memory = proc / "mem"
    memory.write_bytes(bytes(4096) + b"ab")
    state = SimpleNamespace(fault="none", time=0, samples=0, witnesses=0, closed=[], handle=None, reads=[])
    def root(value):
        assert value == "/proc"
        return tmp_path

    def open_handle(value):
        assert value == pid
        state.handle = os.open(proc / "handle", os.O_RDONLY)
        return state.handle

    def close_handle(fd):
        assert fd == state.handle
        state.closed.append(fd)
        os.close(fd)

    def pread(fd, size, offset):
        assert os.path.samestat(os.fstat(fd), memory.stat())
        state.reads.append((size, offset))
        return os.pread(fd, size, offset)

    def witness(plan, request):
        assert plan == {"test": True} and request == {"challenge": "fixture", "phase": "prepare"}
        state.witnesses += 1
        if state.witnesses == 2:
            if state.fault == "late":
                state.time = profile.MAX_SECONDS
            if state.fault == "changed_witness":
                return {**frozen, "scheduling_epoch_sha256": "second"}
        return frozen

    def sample(read, base, label, binding, threads):
        state.samples += 1
        assert binding == profile.gate._hash([{"challenge": "fixture", "phase": "prepare"}, identity])
        assert threads == sender["threads"]
        if state.fault == "elapsed_read" and state.samples == 2:
            state.time = profile.MAX_SECONDS
        offset = 4096 + int(state.fault == "changed_sample" and state.samples == 2)
        if state.fault == "invalid_field":
            offset = 0
        if state.fault == "short":
            offset = 4098
        return {"byte": read(offset, 1)[0]}

    poll = SimpleNamespace(register=lambda fd, flags: None, poll=lambda _: [1] if state.fault == "exited" else [])
    monkeypatch.setattr(profile, "Path", root)
    monkeypatch.setattr(profile, "os", SimpleNamespace(pidfd_open=open_handle, close=close_handle, pread=pread,
                                                       fstat=os.fstat, makedev=os.makedev))
    monkeypatch.setattr(profile, "select", SimpleNamespace(POLLIN=1, poll=lambda: poll))
    monkeypatch.setattr(profile, "time", SimpleNamespace(monotonic=lambda: state.time))
    monkeypatch.setattr(profile, "witness", SimpleNamespace(kernel_observation=witness, _task_epoch=lambda _: (
        "resumed" if state.fault == "resumed" and state.samples else "first")))
    monkeypatch.setattr(profile, "legacy", SimpleNamespace(_process=lambda n: identity if n == pid else None))
    def authorize(plan, phase, frozen, process):
        assert phase == "prepare" and process(pid) == frozen["sender"]["process"]
        profile.need(state.fault != "not_owner", "source census not authorized")
    monkeypatch.setattr(profile.custody, "authorize_census", authorize)
    def symbols(data):
        assert data == b"fixture"
        return str
    monkeypatch.setattr(profile, "_symbols", symbols)
    monkeypatch.setattr(profile, "_sample", sample)
    return state


def test_observe_owns_identity_and_rechecks_two_complete_samples(sandbox):
    assert tuple(inspect.signature(profile.observe).parameters) == ("plan", "request")
    frozen, result = profile.observe({"test": True}, {"challenge": "fixture", "phase": "prepare"})
    assert frozen["sender"]["process"]["pid"] == 99_000_000
    assert result == [{"byte": ord("a")}, {"byte": ord("a")}]
    assert sandbox.witnesses == sandbox.samples == 2 and sandbox.closed == [sandbox.handle]
    assert sandbox.reads == [(1, 4096), (1, 4096)]


@pytest.mark.parametrize(("fault", "reason"), [
    ("resumed", "resumed or changed"), ("exited", "resumed or changed"),
    ("changed_witness", "inconsistent frozen"), ("changed_sample", "inconsistent frozen"),
    ("short", "short scheduler read"), ("invalid_field", "invalid scheduler field"),
    ("elapsed_read", "observation budget exceeded"), ("late", "observation expired"),
    ("shared_read_budget", "observation budget exceeded"), ("packet_budget", "packet budget"),
])
def test_observe_rejects_changes_and_total_budgets(sandbox, monkeypatch, fault, reason):
    sandbox.fault = fault
    if fault == "shared_read_budget":
        monkeypatch.setattr(profile, "MAX_READ", 1)  # Exactly one snapshot fits.
    if fault == "packet_budget":
        monkeypatch.setattr(profile, "MAX_PACKET", len(profile.gate._encoded({"byte": ord("a")})) * 2)
    with pytest.raises(AdmissionError, match=reason):
        profile.observe({"test": True}, {"challenge": "fixture", "phase": "prepare"})
    assert sandbox.closed == [sandbox.handle]
    if fault in {"shared_read_budget", "elapsed_read"}:
        assert sandbox.samples == 2 and len(sandbox.reads) == 1
    if fault == "packet_budget":
        assert sandbox.samples == 1


def test_unapproved_freeze_never_opens_process(sandbox):
    sandbox.fault = "not_owner"
    with pytest.raises(AdmissionError, match="not authorized"):
        profile.observe({"test": True}, {"challenge": "fixture", "phase": "prepare"})
    assert sandbox.reads == [] and sandbox.handle is None
