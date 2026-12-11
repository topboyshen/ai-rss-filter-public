"""Synthetic inventories only. Never inspect, connect to or signal any process."""
from copy import deepcopy

import pytest

from scripts import legacy_sender_idle as idle
from services import admission_fence as gate

BINDING = "a" * 64
APP = "miniflux.app/v2/internal/"
WORKER = APP + "worker.NewPool.gowrap1"
SCHEDULER = APP + "cli.runScheduler.gowrap1"


def _inventory():
    rows = [dict(deepcopy(shape), id=i, start=name) for i, (name, shape) in enumerate(idle._IDLE.items(), 1)]
    rows += [dict(deepcopy(idle._IDLE[WORKER]), id=101, start=WORKER), {"status": 6},
             {"status": 11, "start": None, "syscall_matches": True, "stack": ["runtime.goexit"]}]
    for index, row in enumerate(rows):
        row["slot"] = f"{index:064x}"
    return {"binding_sha256": BINDING, "binary_sha256": idle.BINARY_SHA256,
            "threads": [["b" * 64, "T"], ["c" * 64, "T"]],
            "allgs": {"count": len(rows), "published_count": len(rows), "same_base": True, "unlocked": True},
            "rows": rows, "pool": {"closed": False, "locked": False, "queued": 0, "capacity": 0,
                "element_bytes": 32, "send_waiters": False, "receivers": [r["id"] for r in rows if r.get("start") == WORKER]}}


def _verify(first, **options):
    return idle.verify_frozen(first, deepcopy(first), binding_sha256=BINDING, worker_count=2, **options)


def _row(sample, entry):
    return next(r for r in sample["rows"] if r.get("start") == entry)


def test_idle_snapshot_is_only_a_digest_and_is_bound_to_the_same_stop():
    first = _inventory()
    second = deepcopy(first)
    assert _verify(first) == gate._hash(second)
    assert first == second
    for key in ("binary_sha256", "binding_sha256", "threads", "allgs", "rows", "pool"):
        incomplete = deepcopy(second)
        del incomplete[key]
        with pytest.raises(gate.AdmissionError):
            _verify(incomplete)
    second["threads"][0][0] = "d" * 64
    with pytest.raises(gate.AdmissionError):
        idle.verify_frozen(first, second, binding_sha256=BINDING, worker_count=2)


@pytest.mark.parametrize("entry", [
    "api.(*handler).refreshAllFeedsHandler.gowrap1", "api.(*handler).refreshCategoryHandler.gowrap1",
    "api.(*handler).saveEntryHandler.gowrap1", "reader/handler.RefreshFeed.gowrap2", "unreviewed.gowrap1",
])
def test_no_extra_goroutine_even_while_all_workers_are_parked(entry):
    sample = _inventory()
    sample["rows"][-2] = dict(deepcopy(_row(sample, WORKER)), id=500, slot="d" * 64, start=APP + entry)
    with pytest.raises(gate.AdmissionError):
        _verify(sample)


@pytest.mark.parametrize("entry,field,value", [
    (SCHEDULER, "stack", ["runtime.gopark", "database/sql.(*DB).QueryContext",
                          APP + "storage.(*BatchBuilder).FetchJobs", APP + "cli.feedScheduler",
                          SCHEDULER, "runtime.goexit"]),
    (WORKER, "stack", ["runtime.gopark", "runtime.chanrecv", "runtime.chanrecv2"]),
    (WORKER, "status", 2), (WORKER, "status", 0x1004), (WORKER, "param", True),
    (WORKER, "waiting", False), (WORKER, "reason", 18), (WORKER, "id", 101),
    ("os/signal.loop", "stack", []), ("runtime.main", "param", 0),
])
def test_in_progress_query_or_inexact_runtime_state(entry, field, value):
    sample = _inventory()
    _row(sample, entry)[field] = value
    with pytest.raises(gate.AdmissionError):
        _verify(sample)


@pytest.mark.parametrize("group,key,value", [
    ("allgs", "published_count", 0), ("allgs", "unlocked", False), ("allgs", "same_base", False),
    ("pool", "queued", False), ("pool", "send_waiters", True), ("pool", "locked", True),
    ("pool", "receivers", [101, 101]), ("pool", "capacity", 1), ("pool", "closed", True),
    ("pool", "element_bytes", 8),
])
def test_partial_inventory_or_channel_in_transition(group, key, value):
    sample = _inventory()
    sample[group][key] = value
    with pytest.raises(gate.AdmissionError):
        _verify(sample)


def test_reject_substituted_process_missing_worker_and_unverified_dead_slots():
    for mutate in (
        lambda s: s.update(binary_sha256="f" * 64), lambda s: s.update(binding_sha256="e" * 64),
        lambda s: s["threads"][0].__setitem__(1, "R"), lambda s: s["threads"].append(s["threads"][0]),
        lambda s: s["rows"].pop(), lambda s: s["rows"][-1].update(syscall_matches=False),
        lambda s: s["rows"][-2].update(id=200), lambda s: s["rows"][-2].update(slot=s["rows"][0]["slot"]),
        lambda s: s["rows"].__setitem__(-3, {"slot": "e" * 64, "status": 6}),
    ):
        sample = _inventory()
        mutate(sample)
        with pytest.raises(gate.AdmissionError):
            _verify(sample)
    for workers in (1, 3, True, 0, None):
        with pytest.raises(gate.AdmissionError):
            idle.verify_frozen(_inventory(), _inventory(), binding_sha256=BINDING, worker_count=workers)
