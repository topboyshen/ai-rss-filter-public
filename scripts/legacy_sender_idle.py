"""Validate two inventories from one held Miniflux 2.3.2 stop (linux/amd64).

Only a trusted observer can establish completeness, freshness and continuous
suspension. It must bind both reads to the challenge, process incarnation and
freeze, and derive the expected worker count independently. This module never
reads a process or signals it. A matching inventory describes one instant. It
does not establish an ingress fence, PG lock, delivery history or switch permit.
"""
from collections import Counter

from services import admission_fence as gate

# Unmodified upstream executable, Go 1.26.4. Its pool has one unbuffered
# chan model.Job. Accept only the reviewed HTTP + scheduler daemon profile.
BINARY_SHA256 = "9c815b7b6fbda94cdab8b1394ef6530be80a3003707ccfe95df25c41dbbe3ac7"
_APP = "miniflux.app/v2/internal/"
_WORKER = _APP + "worker.NewPool.gowrap1"
_MARKER = "runtime.gcBgMarkStartWorkers.gowrap1"


def _parked(reason, *frames):
    return {"status": 4, "reason": reason, "param": False, "waiting": reason in (18, 19),
            "stack": ["runtime.gopark", *frames, "runtime.goexit"]}


def _receive(frame, entry):
    return _parked(19, "runtime.chanrecv", "runtime.chanrecv2", _APP + frame, _APP + entry)


# Compare full stacks. In particular, feedScheduler waiting inside FetchJobs
# (even on our own PG relation lock) is not waiting on its timer.
_IDLE = {
    "runtime.main": _parked(19, "runtime.chanrecv", "runtime.chanrecv1", _APP + "cli.startDaemon",
                            _APP + "cli.Parse", "main.main", "runtime.main"),
    "runtime.forcegchelper": _parked(11, "runtime.forcegchelper"),
    "runtime.gcenable.gowrap1": _parked(8, "runtime.bgsweep", "runtime.gcenable.gowrap1"),
    "runtime.gcenable.gowrap2": _parked(9, "runtime.(*scavengerState).park", "runtime.bgscavenge",
                                      "runtime.gcenable.gowrap2"),
    "runtime.updateMaxProcsGoroutine": _parked(12, "runtime.updateMaxProcsGoroutine"),
    "runtime.runFinalizers": _parked(10, "runtime.runFinalizers"),
    "runtime.runCleanups": _parked(46, "runtime.(*cleanupQueue).dequeue", "runtime.runCleanups"),
    _MARKER: _parked(28, "runtime.gcBgMarkWorker", _MARKER),
    "database/sql.OpenDB.gowrap1": _parked(18, "runtime.selectgo", "database/sql.(*DB).connectionOpener",
                                           "database/sql.OpenDB.gowrap1"),
    "database/sql.(*DB).startCleanerLocked.gowrap1": _parked(
        18, "runtime.selectgo", "database/sql.(*DB).connectionCleaner", "database/sql.(*DB).startCleanerLocked.gowrap1"),
    "runtime.ensureSigM.func1": _parked(18, "runtime.selectgo", "runtime.ensureSigM.func1"),
    "os/signal.loop": {"status": 3, "reason": 0, "param": False, "waiting": False, "stack": ["runtime.notetsleepg"]},
    _WORKER: _receive("worker.(*worker).Run", "worker.NewPool.gowrap1"),
    _APP + "cli.runScheduler.gowrap1": _receive("cli.feedScheduler", "cli.runScheduler.gowrap1"),
    _APP + "cli.runScheduler.gowrap2": _receive("cli.cleanupScheduler", "cli.runScheduler.gowrap2"),
    _APP + "http/server.startHTTPServer.func1": _parked(
        2, "runtime.netpollblock", "internal/poll.runtime_pollWait", "internal/poll.(*pollDesc).wait",
        "internal/poll.(*FD).Accept", "net.(*netFD).accept", "net.(*TCPListener).accept", "net.(*TCPListener).Accept",
        "net/http.(*onceCloseListener).Accept", "net/http.(*Server).Serve", "net/http.(*Server).ListenAndServe",
        _APP + "http/server.startHTTPServer.func1"),
}


def _digest(value):
    return type(value) is str and gate.HEX64.fullmatch(value)


def _exact(actual, expected):
    # JSON booleans and integers compare equal under Python's ordinary ==.
    gate._require(gate._encoded(actual) == gate._encoded(expected), "unexpected frozen sender state")


def _workers(rows, count):
    seen, ids, workers, starts = set(), set(), [], Counter()
    for row in rows:
        gate._require(type(row) is dict and _digest(row.get("slot")) and row["slot"] not in seen,
                      "duplicate or missing goroutine slot")
        slot = row["slot"]
        seen.add(slot)
        if row.get("status") == 6:  # _Gdead
            _exact(row, {"slot": slot, "status": 6})
            continue
        if row.get("status") == 11:  # _Gdeadextra, unused cgo placeholder
            _exact(row, {"slot": slot, "status": 11, "start": None,
                         "syscall_matches": True, "stack": ["runtime.goexit"]})
            continue
        goid, start = row.get("id"), row.get("start")
        gate._require(type(goid) is int and 0 < goid < 2**64 and goid not in ids
                      and type(start) is str and start in _IDLE, "unknown or active legacy goroutine")
        _exact(row, dict(_IDLE[start], slot=slot, id=goid, start=start))
        ids.add(goid)
        starts[start] += 1
        if start == _WORKER:
            workers.append(goid)
    expected = dict.fromkeys(_IDLE, 1)
    expected[_WORKER] = count
    expected[_MARKER] = max(1, starts[_MARKER])  # Go creates a marker per logical processor.
    gate._require(dict(starts) == expected, "incomplete idle goroutine inventory")
    return sorted(workers)


def profile_digest(snapshot):
    """Compare verified inventories across independent, fresh challenges."""
    stable = dict(snapshot, threads=sorted(snapshot["threads"]), rows=sorted(snapshot["rows"], key=lambda r: r["slot"]))
    del stable["binding_sha256"]
    return gate._hash(stable)


def verify_frozen(first, second, *, binding_sha256, worker_count):
    """Return an evidence hash only. Match two complete reads under the same stop."""
    gate._require(_digest(binding_sha256) and type(worker_count) is int and 0 < worker_count < 8192,
                  "independent legacy sender binding and worker count required")
    gate._require(type(first) is dict and set(first) == {
        "binary_sha256", "binding_sha256", "threads", "allgs", "rows", "pool"}
        and first["binary_sha256"] == BINARY_SHA256 and first["binding_sha256"] == binding_sha256,
        "wrong legacy executable or freeze binding")
    threads, rows = first["threads"], first["rows"]
    gate._require(type(threads) is list and 0 < len(threads) <= 4096
                  and all(type(t) is list and len(t) == 2 and _digest(t[0]) and t[1] == "T" for t in threads)
                  and len({t[0] for t in threads}) == len(threads), "incomplete stopped thread inventory")
    gate._require(type(rows) is list and 0 < len(rows) < 8192, "invalid allgs inventory size")
    _exact(first["allgs"], {"count": len(rows), "published_count": len(rows), "same_base": True, "unlocked": True})
    workers = _workers(rows, worker_count)
    # Observed by walking the receiving wait list in both directions and
    # matching each still-pending receiver to its goroutine and stack slot.
    _exact(first["pool"], {"queued": 0, "capacity": 0, "element_bytes": 32, "closed": False, "locked": False,
                           "send_waiters": False, "receivers": workers})
    _exact(first, second)
    return gate._hash(first)
