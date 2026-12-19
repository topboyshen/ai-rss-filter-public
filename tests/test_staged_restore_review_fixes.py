"""Synthetic regression tests for R2-R4 staged restore review findings."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from ops import staged_restore as restore
from test_staged_restore import metric, plan, state


def _private_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    restore.atomic_json(path, value, 0o600)


def _gate(path, mode, stamp=1):
    restore.atomic(path, f"v1 {stamp} {mode}\n".encode(), 0o644)


SENDER_ID = "a" * 64
SENDER_LABELS = {
    "com.docker.compose.project": "miniflux",
    "com.docker.compose.service": "miniflux",
    "com.docker.compose.container-number": "1",
    "com.docker.compose.oneoff": "False",
}


def _sender_payload(cap_gate, *, cid=SENDER_ID, running=True, env=None, mounts=None):
    if env is None:
        env = ["WEBHOOK_OUTBOX_CAPACITY_GATE=/run/ai-filter-capacity/gate"]
    if mounts is None:
        mounts = [{"Type": "bind", "Source": str(Path(cap_gate).parent),
                   "Destination": "/run/ai-filter-capacity", "RW": False}]
    return {
        "Id": cid, "Name": "/miniflux-miniflux-1",
        "State": {"Running": running, "Status": "running" if running else "created"},
        "Config": {"Env": env, "Labels": dict(SENDER_LABELS)},
        "Mounts": mounts,
    }


def _sender_inspect(cap_gate):
    def fake(args, **kwargs):
        if args and args[0] == "ps":
            return SENDER_ID + "\n"
        assert args[:2] == ["inspect", restore.SENDER]
        return json.dumps([_sender_payload(cap_gate)])
    return fake


def _controls(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    paths = {
        "STATE_DIR": state_dir,
        "STATE_PATH": state_dir / "state.json",
        "ALERT_PATH": state_dir / "stopped.json",
        "CAP_CONFIG": tmp_path / "cap-config.json",
        "CAP_LATCH": tmp_path / "STOP",
        "CAP_GATE": tmp_path / "gate",
        "CAP_STATUS": tmp_path / "status.json",
    }
    for name, value in paths.items():
        monkeypatch.setattr(restore, name, value)
    _private_json(paths["CAP_CONFIG"], {"mode": "open"})
    _gate(paths["CAP_GATE"], "open")
    _private_json(paths["CAP_STATUS"], {
        "sampled_at": 200, "level": "STOP", "gate": "closed",
        "reasons": ["operator_review"], "latched": True, "active": 0,
        "held": 7, "held_approved": 7, "held_new": 0,
        "held_quarantine_ok": True, "held_quarantine_sha256": "a" * 64,
        "archive_failures": 0,
    })
    delivery = {"enabled_feeds": [101, 102], "states": {"acked": 2}, "held": 7,
                "pending_inflight": 0, "max_active_attempts": 0}
    calls = []

    def observe_feeds():
        return {"enabled_feeds": list(delivery["enabled_feeds"]),
                "states": dict(delivery["states"]), "held": delivery["held"],
                "pending_inflight": delivery["pending_inflight"],
                "max_active_attempts": delivery["max_active_attempts"]}

    def set_feeds(ids, allowed):
        calls.append(("feeds", list(ids)))
        delivery["enabled_feeds"] = sorted(ids)
        return sorted(ids)

    monkeypatch.setattr(restore, "collect_outbox_observation", observe_feeds)
    monkeypatch.setattr(restore, "set_feeds", set_feeds)
    monkeypatch.setattr(restore, "docker_output", _sender_inspect(paths["CAP_GATE"]))
    heartbeat = {"session": "test-session", "pid": os.getpid(), "boot_id": restore._boot_id(),
                 "proc_start": restore._proc_start(os.getpid()), "monotonic": time.monotonic()}
    _private_json(state_dir / ".watch-heartbeat.json", heartbeat)
    return {**paths, "delivery": delivery, "calls": calls}


def test_abort_confirms_actual_controls_and_records_delivery(tmp_path, monkeypatch):
    c = _controls(tmp_path, monkeypatch)
    s = state()
    assert restore.abort(s, "synthetic_stop", 200, metric()) is True
    assert s["status"] == "stopped" and s["stop"]["confirmed"] is True
    assert s["stop"]["states"] == {"config": "confirmed", "latch": "confirmed",
                                   "gate": "confirmed", "feeds": "confirmed",
                                   "status": "confirmed", "sender": "confirmed"}
    assert json.loads(c["CAP_CONFIG"].read_text())["mode"] == "closed"
    assert json.loads(c["CAP_LATCH"].read_text())["reasons"] == ["synthetic_stop"]
    gate_text = c["CAP_GATE"].read_text()
    assert gate_text.startswith("v1 ") and gate_text.endswith(" closed\n")
    assert c["delivery"]["enabled_feeds"] == []
    alert = json.loads(c["ALERT_PATH"].read_text())
    assert alert["confirmed"] is True and alert["status"] == "stopped"
    assert alert["action"] == "gate closed, STOP latch set, all feeds disabled; no auto-resume"
    assert s["stop"]["delivery"]["states"] == {"acked": 2}
    assert s["stop"]["sender_runtime"]["valid"] is True
    assert s["stop"]["sender"]["produce_allowed"] is False


@pytest.mark.parametrize("failure", [
    "config_write", "latch_write", "gate_write", "feeds_write",
    "gate_read", "config_read", "outbox_read", "combined",
])
def test_abort_failure_is_unconfirmed_and_keeps_alarm(tmp_path, monkeypatch, failure):
    c = _controls(tmp_path, monkeypatch)
    real_atomic, real_atomic_json = restore.atomic, restore.atomic_json
    config_write_fails = failure in {"config_write", "combined"}
    latch_write_fails = failure in {"latch_write", "combined"}
    gate_write_fails = failure in {"gate_write", "combined"}
    feeds_write_fails = failure in {"feeds_write", "combined"}

    def atomic(path, content, mode=0o600):
        if latch_write_fails and Path(path) == c["CAP_LATCH"]:
            raise OSError("synthetic latch write failure")
        if gate_write_fails and Path(path) == c["CAP_GATE"]:
            raise OSError("synthetic gate write failure")
        return real_atomic(path, content, mode)

    def atomic_json(path, value, mode=0o600):
        if config_write_fails and Path(path) == c["CAP_CONFIG"]:
            raise OSError("synthetic config write failure")
        return real_atomic_json(path, value, mode)

    monkeypatch.setattr(restore, "atomic", atomic)
    monkeypatch.setattr(restore, "atomic_json", atomic_json)
    real_feeds = restore.set_feeds

    def set_feeds(ids, allowed):
        if feeds_write_fails:
            raise RuntimeError("synthetic feed disable failure")
        return real_feeds(ids, allowed)

    monkeypatch.setattr(restore, "set_feeds", set_feeds)
    if failure == "gate_read":
        monkeypatch.setattr(restore, "_read_gate_record", lambda now: {
            "read": False, "valid": False, "mode": "unknown", "confirmed_closed": False,
            "confirmed_open": False, "sender_claim": False, "sender_produce": False,
            "fresh": False, "error": "OSError"})
    if failure == "config_read":
        monkeypatch.setattr(restore, "_safe_read_config_mode", lambda: {
            "read": False, "valid": False, "mode": "unknown", "confirmed": False,
            "open": False, "error": "OSError"})
    if failure in {"outbox_read", "combined"}:
        def broken_outbox():
            raise RuntimeError("synthetic outbox read failure")
        monkeypatch.setattr(restore, "collect_outbox_observation", broken_outbox)

    s = state()
    assert restore.abort(s, "synthetic_failure", 200, metric()) is False
    assert s["status"] == restore.STOP_UNCONFIRMED
    assert s["stopped_at"] is None and s["stop"]["confirmed"] is False
    assert s["stop"]["confirmed_at"] is None
    alert = json.loads(c["ALERT_PATH"].read_text())
    assert alert["confirmed"] is False and alert["status"] == restore.STOP_UNCONFIRMED
    assert "STOP_UNCONFIRMED" in alert["action"]
    if failure in {"config_write", "combined"}:
        assert s["stop"]["states"]["config"] == "failed"
    if failure in {"latch_write", "combined"}:
        assert s["stop"]["states"]["latch"] == "failed"
    if failure in {"gate_write", "combined"}:
        assert s["stop"]["states"]["gate"] == "failed"
    if failure == "feeds_write":
        assert s["stop"]["states"]["feeds"] == "failed"
    if failure == "combined":
        assert s["stop"]["states"]["feeds"] == "unknown"
    if failure == "gate_read":
        assert s["stop"]["states"]["gate"] == "unknown"
    if failure == "config_read":
        assert s["stop"]["states"]["config"] == "unknown"
    if failure in {"outbox_read", "combined"}:
        assert s["stop"]["states"]["feeds"] == "unknown"
    # The unconfirmed alarm remains and repeated attempts are counted.
    assert restore.abort(s, "synthetic_failure", 215, metric()) is False
    assert s["stop"]["attempts"] == 2
    assert json.loads(c["ALERT_PATH"].read_text())["attempts"] == 2


def test_watch_does_not_exit_zero_while_stop_is_unconfirmed(tmp_path, monkeypatch):
    c = _controls(tmp_path, monkeypatch)
    s = state()
    _private_json(c["STATE_PATH"], s)
    calls = []

    def fake_abort(st, reason, now, m=None):
        calls.append((reason, now))
        if len(calls) == 1:
            st["status"] = restore.STOP_UNCONFIRMED
            return False
        st["status"] = "stopped"
        return True

    times = iter([100, 115])
    monkeypatch.setattr(restore, "collect_metrics",
                        lambda st, now: (_ for _ in ()).throw(restore.ObservationError("budget_invalid")))
    monkeypatch.setattr(restore, "abort", fake_abort)
    monkeypatch.setattr(restore.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(restore, "log", lambda message: None)
    with pytest.raises(StopIteration):
        restore.watch(plan(), poll_seconds=0, now_fn=lambda: next(times))
    assert calls == [("budget_anomaly", 100), ("budget_anomaly", 115)]


def test_stop_intent_persists_and_reconcile_avoids_duplicate_mutations(tmp_path, monkeypatch):
    root = tmp_path
    state_dir = root / "state"
    state_dir.mkdir(mode=0o700)
    plan_path = root / "plan.json"
    restore.atomic(plan_path, json.dumps(plan()).encode(), 0o600)
    plan_sha = hashlib.sha256(plan_path.read_bytes()).hexdigest()
    state_path = state_dir / "state.json"
    cap_status = root / "cap-status.json"
    cap_config = root / "cap-config.json"
    gate = root / "gate"
    latch = root / "STOP"
    s = state()
    s.update({"status": "stopped", "stage": 2, "enabled_feeds": [101, 102, 103],
              "history": [{"stage": 1}], "stop_reason": "held_quarantine_anomaly",
              "stopped_at": 990, "stage_started_at": 900, "stage_samples": 61,
              "samples": 535, "approved_plan_sha256": plan_sha,
              "approved_held": 7, "approved_held_count": 7,
              "quarantine_sha256": "a" * 64, "stages_plan": plan()["stages"]})
    _private_json(state_path, s)
    cap = {"level": "STOP", "gate": "closed", "reasons": ["operator_review"],
           "latched": True, "sampled_at": 1000, "held": 7, "held_approved": 7,
           "held_new": 0, "held_quarantine_ok": True, "archive_failures": 0,
           "held_quarantine_sha256": "a" * 64}
    _private_json(cap_status, cap)
    _private_json(cap_config, {"mode": "closed"})
    restore.atomic(latch, b'{"time": 1}', 0o600)
    for name, value in {
        "STATE_DIR": state_dir, "STATE_PATH": state_path, "ALERT_PATH": state_dir / "stopped.json",
        "CAP_STATUS": cap_status, "CAP_CONFIG": cap_config, "CAP_LATCH": latch, "CAP_GATE": gate,
    }.items():
        monkeypatch.setattr(restore, name, value)
    monkeypatch.setattr(restore, "docker_output", _sender_inspect(gate))
    enabled = {"ids": []}

    def observe():
        return {"held": 7, "enabled_feeds": list(enabled["ids"]),
                "states": {"acked": 1}, "pending_inflight": 0, "max_active_attempts": 0,
                "total_feeds": 6}
    def set_feeds(ids, allowed):
        enabled["ids"] = sorted(ids)
        if ids and ids[0] in {101, 102, 103}:
            # Simulate process death immediately after feeds were enabled.
            raise SystemExit("simulated crash after enable")
        return enabled["ids"]

    open_calls, schedule_calls = [], []
    def activate(st):
        schedule_calls.append(("scheduler", st["stage"]))
        return None
    def wait_gate(now):
        _write_cap = {**cap, "gate": "open", "level": "OK", "latched": False,
                      "reasons": [], "sampled_at": 1100}
        _private_json(cap_status, _write_cap)
        _gate(gate, "open", 1100)
        return _write_cap
    monkeypatch.setattr(restore, "collect_outbox_observation", observe)
    monkeypatch.setattr(restore, "set_feeds", set_feeds)
    monkeypatch.setattr(restore, "activate_scheduler", activate)
    monkeypatch.setattr(restore, "wait_gate_open", wait_gate)
    monkeypatch.setattr(restore, "read_budget", lambda now, limits: {"ok": True, "ratio": 0.1})
    monkeypatch.setattr(restore, "log", lambda message: None)
    monkeypatch.setattr(restore.time, "time", lambda: 1000)
    restore._write_watch_heartbeat("test-session")
    real_atomic_json = restore.atomic_json
    def tracking_atomic_json(path, value, mode=0o600):
        if Path(path) == cap_config:
            open_calls.append(value.get("mode"))
        return real_atomic_json(path, value, mode)
    monkeypatch.setattr(restore, "atomic_json", tracking_atomic_json)

    with pytest.raises(SystemExit):
        restore.resume_restore(plan(), now=1000, plan_path=plan_path)
    persisted = json.loads(state_path.read_text())
    assert persisted["status"] == restore.RESUMING
    intent = persisted["resume_intent"]
    assert intent["operation_id"] and len(intent["operation_id"]) == 64
    assert intent["target_feeds"] == [101, 102, 103]
    assert not latch.exists() and json.loads(cap_config.read_text())["mode"] == "open"
    assert enabled["ids"] == [101, 102, 103]
    assert open_calls == ["closed", "open"] and schedule_calls == [("scheduler", 2)]

    # On restart, reconcile the actual state without opening/enabling again.
    enabled_before = list(enabled["ids"])
    def forbidden(*args, **kwargs):
        raise AssertionError("reconcile repeated a mutating step")
    monkeypatch.setattr(restore, "set_feeds", forbidden)
    monkeypatch.setattr(restore, "activate_scheduler", forbidden)
    reconciled = restore.reconcile_resume(plan(), persisted, 1100)
    assert reconciled["status"] == "observing" and reconciled["stage"] == 2
    assert reconciled["enabled_feeds"] == enabled_before == [101, 102, 103]
    assert reconciled["last_resume_operation_id"] == intent["operation_id"]
    assert "resume_intent" not in reconciled and len(reconciled["resumes"]) == 1
    assert reconciled["stage_started_at"] == 1100 and reconciled["stage_observed_seconds"] == 0
    assert open_calls == ["closed", "open"]  # reconcile made no config open write


@pytest.mark.parametrize("boundary", [
    "before_any_mutation", "latch_removed", "config_open", "partial_feeds", "gate_closed_after_feeds",
])
def test_resume_reconcile_fails_closed_on_partial_or_unknown_state(tmp_path, monkeypatch, boundary):
    root = tmp_path
    state_dir = root / "state"
    state_dir.mkdir(mode=0o700)
    state_path = state_dir / "state.json"
    cap_status = root / "cap-status.json"
    cap_config = root / "cap-config.json"
    gate = root / "gate"
    latch = root / "STOP"
    plan_sha = "b" * 64
    s = state()
    s.update({
        "status": restore.RESUMING, "stage": 2, "stage_started_at": 900, "stopped_at": 990,
        "stop_reason": "capacity_stop", "approved_plan_sha256": plan_sha,
        "approved_held": 7, "approved_held_count": 7, "quarantine_sha256": "a" * 64,
        "resume_intent": {
            "operation_id": "c" * 64, "stage": 2, "plan_sha256": plan_sha,
            "target_feeds": [101, 102, 103], "requested_at": 1000,
            "phase": "intent_persisted",
            "prior": {"stage": 2, "stop_reason": "capacity_stop", "stopped_at": 990},
        },
    })
    _private_json(state_path, s)
    cap = {"level": "OK", "gate": "open", "reasons": [], "latched": False,
           "sampled_at": 1100, "held": 7, "held_approved": 7, "held_new": 0,
           "held_quarantine_ok": True, "archive_failures": 0,
           "held_quarantine_sha256": "a" * 64}
    _private_json(cap_status, cap)
    enabled = []
    if boundary != "before_any_mutation":
        pass
    else:
        restore.atomic(latch, b'{"time": 1}', 0o600)
    _private_json(cap_config, {"mode": "open" if boundary in {"config_open", "partial_feeds", "gate_closed_after_feeds"} else "closed"})
    _gate(gate, "open" if boundary == "partial_feeds" else "closed")
    if boundary == "partial_feeds":
        enabled = [101]
    elif boundary == "gate_closed_after_feeds":
        enabled = [101, 102, 103]
    for name, value in {
        "STATE_DIR": state_dir, "STATE_PATH": state_path, "ALERT_PATH": state_dir / "stopped.json",
        "CAP_STATUS": cap_status, "CAP_CONFIG": cap_config, "CAP_LATCH": latch, "CAP_GATE": gate,
    }.items():
        monkeypatch.setattr(restore, name, value)
    monkeypatch.setattr(restore, "docker_output", _sender_inspect(gate))
    calls = []
    def observe():
        return {"held": 7, "enabled_feeds": list(enabled),
                "states": {"acked": 1}, "pending_inflight": 0, "max_active_attempts": 0,
                "total_feeds": 6}
    def set_feeds(ids, allowed):
        calls.append(list(ids))
        enabled[:] = sorted(ids)
        return enabled[:]
    def forbidden(*args, **kwargs):
        raise AssertionError("partial reconcile repeated a mutating resume step")
    monkeypatch.setattr(restore, "collect_outbox_observation", observe)
    monkeypatch.setattr(restore, "set_feeds", set_feeds)
    monkeypatch.setattr(restore, "activate_scheduler", forbidden)
    monkeypatch.setattr(restore, "read_budget", lambda now, limits: {"ok": True, "ratio": 0.1})
    monkeypatch.setattr(restore, "log", lambda message: None)
    reconciled = restore.reconcile_resume(plan(), s, 1100)
    assert reconciled["status"] in {"stopped", restore.STOP_UNCONFIRMED}
    assert reconciled["status"] != "observing"
    assert reconciled["stop"]["reason"] == "resume_interrupted"
    # Only the fail-closed empty feed set can be written; never the resume target.
    assert all(item == [] for item in calls)
    assert enabled == []
    assert json.loads(cap_config.read_text())["mode"] == "closed"


def _timing_state(stage=1, feeds=None, observe_seconds=259200):
    s = state()
    s["stage"] = stage
    s["enabled_feeds"] = list(feeds if feeds is not None else plan()["stages"][stage - 1]["feeds"])
    s["stage_started_at"] = 100
    s["stage_wall_started_at"] = 100
    s["stage_observed_seconds"] = 0
    s["last_observation_at"] = 100
    s["stage_total_gap_seconds"] = 0
    s["stage_max_gap_seconds"] = 0
    s["stage_gaps"] = []
    s["stage_clock_anomalies"] = 0
    s["watch_restarts"] = 0
    s["stage_samples"] = 0
    s["last_check_at"] = 100
    return s


def test_two_samples_seventy_two_hours_apart_cannot_complete(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    state_path = state_dir / "state.json"
    big_plan = plan()
    big_plan["stages"] = [{"stage": 1, "feeds": [101], "observe_seconds": 259200}]
    s = _timing_state(stage=1, feeds=[101])
    _private_json(state_path, s)
    monkeypatch.setattr(restore, "STATE_DIR", state_dir)
    monkeypatch.setattr(restore, "STATE_PATH", state_path)
    monkeypatch.setattr(restore, "log", lambda message: None)
    monkeypatch.setattr(restore.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(restore, "collect_metrics", lambda st, now: metric(outbox={"enabled_feeds": [101]}))
    times = iter([100, 100 + 259200])
    with pytest.raises(StopIteration):
        restore.watch(big_plan, poll_seconds=15, now_fn=lambda: next(times))
    saved = json.loads(state_path.read_text())
    assert saved["status"] == "observing" and saved["stage"] == 1
    assert saved["stage_observed_seconds"] == 0
    assert saved["stage_max_gap_seconds"] == 259200
    assert saved["stage_total_gap_seconds"] == 259200
    assert saved["history"] == []


def test_continuous_observation_completes_with_bounded_samples(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    state_path = state_dir / "state.json"
    small_plan = plan()
    small_plan["stages"] = [{"stage": 1, "feeds": [101], "observe_seconds": 30}]
    s = _timing_state(stage=1, feeds=[101])
    _private_json(state_path, s)
    monkeypatch.setattr(restore, "STATE_DIR", state_dir)
    monkeypatch.setattr(restore, "STATE_PATH", state_path)
    monkeypatch.setattr(restore, "log", lambda message: None)
    monkeypatch.setattr(restore.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(restore, "collect_metrics", lambda st, now: metric(outbox={"enabled_feeds": [101]}))
    times = iter([100, 110, 120, 130])
    with pytest.raises(StopIteration):
        restore.watch(small_plan, poll_seconds=15, now_fn=lambda: next(times))
    saved = json.loads(state_path.read_text())
    assert saved["status"] == "complete"
    assert saved["stage_observed_seconds"] == 30
    assert saved["history"][0]["observed_seconds"] == 30
    assert saved["history"][0]["max_gap_seconds"] == 0


def test_watch_restart_deducts_downtime_and_clock_jumps_do_not_credit():
    s = _timing_state(stage=1, feeds=[101])
    restore._bind_watch_session(s, 100, "session-1")
    restore._account_valid_sample(s, 115)
    assert s["stage_observed_seconds"] == 15 and s["last_observation_at"] == 115
    # New process/session at 200: the 85s downtime is a gap, not observation time.
    restore._bind_watch_session(s, 200, "session-2")
    assert s["watch_restarts"] == 1
    assert s["stage_max_gap_seconds"] == 85 and s["stage_observed_seconds"] == 15
    restore._account_valid_sample(s, 215)
    assert s["stage_observed_seconds"] == 30
    # Clock moves backwards and re-presents an already credited timestamp.
    restore._account_valid_sample(s, 50)
    assert s["stage_clock_anomalies"] == 1
    assert s["stage_observed_seconds"] == 30
    restore._account_valid_sample(s, 60)
    assert s["stage_clock_anomalies"] == 2
    assert s["stage_observed_seconds"] == 30
    # Large forward jump is a recorded gap, never observation time.
    restore._account_valid_sample(s, 600)
    assert s["stage_observed_seconds"] == 30
    assert s["stage_total_gap_seconds"] == 85 + 385
    summary = restore.stage_summary(s, 610)
    assert summary["observed_seconds"] == 30
    assert summary["max_gap_seconds"] == 385
    assert summary["deducted_seconds"] == 470
    assert summary["wall_seconds"] == 510
    assert summary["unverified_seconds"] == 0


def test_sampling_error_pause_excludes_gap_and_stage_advance_resets_clock():
    s = _timing_state(stage=1, feeds=[101])
    restore._ensure_observation_timing(s, 100)
    restore._pause_observation(s, 115)
    assert s["stage_gap_started_at"] == 115 and s["stage_observed_seconds"] == 15
    info = restore._account_valid_sample(s, 235)
    assert info["gap"] == 120 and info["credited"] == 0
    assert s["stage_observed_seconds"] == 15
    assert s["stage_total_gap_seconds"] == 120
    assert "stage_gap_started_at" not in s


def test_legacy_state_never_derives_credit_from_wall_clock(tmp_path, monkeypatch):
    c = _controls(tmp_path, monkeypatch)
    p = plan()
    p["stages"] = [{"stage": 1, "feeds": [101, 102], "observe_seconds": 259200}]
    s = state()
    s.update(samples=2, stage_samples=2, last_check_at=259285, stage_started_at=100)
    _private_json(c["STATE_PATH"], s)
    monkeypatch.setattr(restore, "log", lambda *a: None)
    monkeypatch.setattr(restore.time, "sleep", lambda *a: None)
    monkeypatch.setattr(restore, "collect_metrics", lambda st, now: metric(cap={"sampled_at": now}))
    monkeypatch.setattr(restore.time, "time", lambda: 259300)
    times = iter([259300])
    with pytest.raises(StopIteration):
        restore.watch(p, now_fn=lambda: next(times))
    out = json.loads(c["STATE_PATH"].read_text())
    assert out["status"] == "observing"
    assert out["stage_observed_seconds"] < 259200
    assert out["stage_unverified_seconds"] == 259185
    assert out["stage_timing_evidence"] == "legacy_unverified"


def test_clock_rollback_replay_never_double_credits():
    s = state()
    restore._reset_observation_timing(s, 100)
    for now in (115, 100, 115):
        restore._account_valid_sample(s, now)
    assert s["stage_observed_seconds"] <= 15
    assert s["stage_clock_anomalies"] >= 1


def test_abort_rejects_concurrent_stale_capacity_gate_publication(tmp_path, monkeypatch):
    from ops import handoff_capacity as capacity
    c = _controls(tmp_path, monkeypatch)
    monkeypatch.setattr(restore, "log", lambda *a: None)
    monkeypatch.setattr(restore.time, "time", lambda: 200)
    monkeypatch.setattr(capacity, "STATE", tmp_path)
    monkeypatch.setattr(capacity, "PRIVATE", tmp_path)
    monkeypatch.setattr(capacity, "CONFIG", c["CAP_CONFIG"])
    report = metric()["capacity"]
    report.update(requested="open", proposed="open", level="OK", sampled_at=200, reasons=[])
    seen = []
    def disable(*args):
        c["delivery"].update(enabled_feeds=[], states={"inflight": 1}, pending_inflight=1)
        capacity.publish(report)
        status = json.loads(c["CAP_STATUS"].read_text())
        seen.append((c["CAP_GATE"].read_bytes(), status["gate"], status["level"], status["latched"]))
    monkeypatch.setattr(restore, "set_feeds", disable)
    s = state()
    result = restore.abort(s, "synthetic_stop", 200, metric())
    assert seen and seen[0] == (b"v1 200 closed\n", "closed", "STOP", True)
    assert c["CAP_GATE"].read_bytes() == b"v1 200 closed\n"
    assert result is True and s["status"] == "stopped"
    assert s["stop"]["blocking"]["inflight"] == {
        "pending": 0, "inflight": 1, "max_active_attempts": 0, "tracked": True}
    assert s["stop"]["blocking"]["new_intake_blocked"] is True
    assert s["stop"]["blocking"]["claims_blocked"] is True


@pytest.mark.parametrize("case", [
    "stale_gate", "future_gate", "leading_zero", "bad_format", "other_quarantine",
])
def test_reconcile_rejects_stale_unverified_gate_and_quarantine_identity(tmp_path, monkeypatch, case):
    c = _controls(tmp_path, monkeypatch)
    s = state()
    p = plan()
    sha = hashlib.sha256(json.dumps(p).encode()).hexdigest()
    s.update(
        status=restore.RESUMING, stage=1, approved_plan_sha256=sha,
        approved_held=7, approved_held_count=7, quarantine_sha256="a" * 64,
        stages_plan=p["stages"], limits=p["limits"],
        resume_intent={
            "stage": 1, "operation_id": "c" * 64, "plan_sha256": sha,
            "target_feeds": [101, 102], "requested_at": 1000,
            "prior": {"stage": 1, "stop_reason": "capacity_stop", "stopped_at": 990},
        },
    )
    cap = metric()["capacity"]
    cap.update(sampled_at=1100, latched=False,
               held_quarantine_sha256=("b" if case == "other_quarantine" else "a") * 64)
    _private_json(c["CAP_STATUS"], cap)
    gate_bytes = {
        "stale_gate": b"v1 1 open\n",
        "future_gate": b"v1 1101 open\n",
        "leading_zero": b"v1 01100 open\n",
        "bad_format": b"v2 1100 open\n",
        "other_quarantine": b"v1 1100 open\n",
    }[case]
    restore.atomic(c["CAP_GATE"], gate_bytes, 0o644)
    monkeypatch.setattr(restore, "log", lambda *a: None)
    monkeypatch.setattr(restore, "read_budget", lambda *a: {"ok": True, "ratio": 0.01})
    saved = restore.reconcile_resume(p, s, 1100)
    assert saved["status"] != "observing"


def test_failed_resume_intent_is_archived_only_after_confirmed_stop(tmp_path, monkeypatch):
    c = _controls(tmp_path, monkeypatch)
    _private_json(c["CAP_STATUS"], {
        "sampled_at": 200, "level": "STOP", "gate": "closed", "reasons": ["operator_review"],
        "latched": True, "active": 0, "held": 7, "held_approved": 7, "held_new": 0,
        "held_quarantine_ok": True, "held_quarantine_sha256": "a" * 64, "archive_failures": 0,
    })
    s = state()
    s["resume_intent"] = {"operation_id": "d" * 64, "stage": 1, "phase": "unconfirmed"}
    c["delivery"]["enabled_feeds"] = []
    monkeypatch.setattr(restore, "log", lambda *a: None)
    assert restore.abort(s, "resume_interrupted", 200, metric()) is True
    assert "resume_intent" not in s
    assert len(s["failed_resumes"]) == 1
    assert s["failed_resumes"][0]["operation_id"] == "d" * 64
    assert s["failed_resumes"][0]["outcome"] == "stopped_confirmed"


def test_controller_lock_is_exclusive(tmp_path, monkeypatch):
    monkeypatch.setattr(restore, "STATE_DIR", tmp_path)
    with restore.controller_lock():
        with pytest.raises(RuntimeError, match="another restore controller"):
            with restore.controller_lock():
                pass


@pytest.mark.parametrize("fault", ["alert", "state"])
def test_stop_evidence_write_failure_is_never_reported_confirmed(tmp_path, monkeypatch, fault):
    c = _controls(tmp_path, monkeypatch)
    monkeypatch.setattr(restore, "log", lambda *a: None)
    real = restore.atomic_json
    target = c["ALERT_PATH"] if fault == "alert" else c["STATE_PATH"]
    def broken(path, value, mode=0o600):
        if Path(path) == target:
            raise OSError("synthetic evidence write failure")
        return real(path, value, mode)
    monkeypatch.setattr(restore, "atomic_json", broken)
    s = state()
    s["resume_intent"] = {"operation_id": "e" * 64, "stage": 1}
    assert restore.abort(s, "synthetic_stop", 200, metric()) is False
    assert s["status"] == restore.STOP_UNCONFIRMED
    assert s["stop"]["confirmed"] is False
    assert s["stop"]["evidence_persisted"] is False
    assert "resume_intent" in s
    assert s["stop"]["containment_confirmed"] is True
    if fault == "state":
        alert = json.loads(c["ALERT_PATH"].read_text())
        assert alert["confirmed"] is False and alert["status"] == restore.STOP_UNCONFIRMED
    else:
        assert not c["ALERT_PATH"].exists()


@pytest.mark.parametrize("case", ["unconfigured", "wrong_mount", "rw_mount", "file_mount", "time_skew"])
def test_sender_runtime_or_status_time_mismatch_keeps_stop_unconfirmed(tmp_path, monkeypatch, case):
    c = _controls(tmp_path, monkeypatch)
    monkeypatch.setattr(restore, "log", lambda *a: None)
    gate_path = str(c["CAP_GATE"])
    if case == "time_skew":
        status = json.loads(c["CAP_STATUS"].read_text())
        status["sampled_at"] = 150
        _private_json(c["CAP_STATUS"], status)
    def inspect_sender(args, **kwargs):
        if args and args[0] == "ps":
            return SENDER_ID + "\n"
        env = [] if case == "unconfigured" else ["WEBHOOK_OUTBOX_CAPACITY_GATE=/run/ai-filter-capacity/gate"]
        if case == "file_mount":
            mounts = [{"Type": "bind", "Source": gate_path,
                       "Destination": "/run/ai-filter-capacity/gate", "RW": False}]
        else:
            source = str(Path(gate_path).parent) if case != "wrong_mount" else str(tmp_path / "other")
            mounts = [{"Type": "bind", "Source": source,
                       "Destination": "/run/ai-filter-capacity", "RW": case == "rw_mount"}]
        return json.dumps([_sender_payload(c["CAP_GATE"], env=env, mounts=mounts)])
    monkeypatch.setattr(restore, "docker_output", inspect_sender)
    s = state()
    assert restore.abort(s, "sender_check", 200, metric()) is False
    assert s["status"] == restore.STOP_UNCONFIRMED
    if case != "time_skew":
        assert s["stop"]["blocking"]["claims_blocked"] is False
    if case == "unconfigured":
        assert s["stop"]["states"]["sender"] == "failed"
        assert s["stop"]["sender_runtime"]["error"] == "sender_gate_unconfigured"
    elif case == "time_skew":
        assert s["stop"]["states"]["status"] == "failed"


def test_resume_refuses_without_an_active_supervisor(tmp_path, monkeypatch):
    c = _controls(tmp_path, monkeypatch)
    plan_path = tmp_path / "plan.json"
    restore.atomic(plan_path, (json.dumps(plan()) + "\n").encode(), 0o600)
    sha = hashlib.sha256(plan_path.read_bytes()).hexdigest()
    s = state()
    s.update({"status": "stopped", "stage": 1, "stopped_at": 990, "stop_reason": "capacity_stop",
              "approved_plan_sha256": sha, "approved_held": 7, "approved_held_count": 7,
              "quarantine_sha256": "a" * 64})
    _private_json(c["STATE_PATH"], s)
    (c["STATE_DIR"] / ".watch-heartbeat.json").unlink()
    monkeypatch.setattr(restore, "log", lambda *a: None)
    with pytest.raises(RuntimeError, match="no active staged restore supervisor"):
        restore.resume_restore(plan(), now=200, plan_path=plan_path)
    saved = json.loads(c["STATE_PATH"].read_text())
    assert saved["status"] == "stopped" and "resume_intent" not in saved
    assert json.loads(c["CAP_CONFIG"].read_text())["mode"] == "open"


def test_watch_singleton_is_exclusive(tmp_path, monkeypatch):
    _controls(tmp_path, monkeypatch)
    with restore.watch_singleton():
        with pytest.raises(RuntimeError, match="another restore watcher"):
            with restore.watch_singleton():
                pass


def test_watch_takes_over_persisted_resume_intent_without_operator(tmp_path, monkeypatch):
    c = _controls(tmp_path, monkeypatch)
    p = plan()
    sha = hashlib.sha256(json.dumps(p).encode()).hexdigest()
    s = state()
    s.update({
        "status": restore.RESUMING, "stage": 1, "stopped_at": 990, "stop_reason": "capacity_stop",
        "stage_started_at": 900, "stage_samples": 3, "samples": 12,
        "approved_plan_sha256": sha, "approved_held": 7, "approved_held_count": 7,
        "quarantine_sha256": "a" * 64, "stages_plan": p["stages"], "limits": p["limits"],
        "resume_intent": {
            "stage": 1, "operation_id": "f" * 64, "plan_sha256": sha,
            "target_feeds": [101, 102], "requested_at": 1000, "phase": "intent_persisted",
            "prior": {"stage": 1, "stop_reason": "capacity_stop", "stopped_at": 990},
        },
    })
    _private_json(c["STATE_PATH"], s)
    _private_json(c["CAP_STATUS"], {
        "sampled_at": 1100, "level": "OK", "gate": "open", "reasons": [], "latched": False,
        "active": 0, "held": 7, "held_approved": 7, "held_new": 0, "held_quarantine_ok": True,
        "held_quarantine_sha256": "a" * 64, "archive_failures": 0,
    })
    _private_json(c["CAP_CONFIG"], {"mode": "open"})
    _gate(c["CAP_GATE"], "open", 1100)
    c["delivery"].update(enabled_feeds=[101, 102])
    monkeypatch.setattr(restore, "log", lambda *a: None)
    monkeypatch.setattr(restore, "read_budget", lambda *a: {"ok": True, "ratio": 0.01})
    monkeypatch.setattr(restore.time, "sleep", lambda *a: None)
    monkeypatch.setattr(restore.time, "time", lambda: 1100)
    times = iter([1100])
    with pytest.raises(StopIteration):
        restore.watch(p, poll_seconds=0, now_fn=lambda: next(times))
    saved = json.loads(c["STATE_PATH"].read_text())
    assert saved["status"] == "observing" and saved["stage"] == 1
    assert saved["enabled_feeds"] == [101, 102]
    assert "resume_intent" not in saved and len(saved["resumes"]) == 1


def test_approved_plan_change_after_restart_never_completes_or_advances(tmp_path, monkeypatch):
    import copy as copy_module
    c = _controls(tmp_path, monkeypatch)
    approved = plan()
    approved["stages"] = [{"stage": 1, "feeds": [101, 102], "observe_seconds": 259200}]
    changed = copy_module.deepcopy(approved)
    changed["stages"][0]["observe_seconds"] = 60
    s = state()
    _private_json(c["STATE_PATH"], s)
    monkeypatch.setattr(restore, "log", lambda *a: None)
    monkeypatch.setattr(restore, "collect_metrics",
                        lambda st, n: (_ for _ in ()).throw(AssertionError("plan mismatch observed as valid")))
    monkeypatch.setattr(restore.time, "sleep", lambda *a: None)
    s.update({"status": "observing", "stage": 1, "stage_started_at": 100,
              "stage_observed_seconds": 61, "stage_samples": 2, "stages_plan": approved["stages"],
              "limits": approved["limits"]})
    _private_json(c["STATE_PATH"], s)
    times = iter([200])
    with pytest.raises(StopIteration):
        restore.watch(changed, poll_seconds=0, now_fn=lambda: next(times))
    saved = json.loads(c["STATE_PATH"].read_text())
    assert saved["status"] in {"stopped", restore.STOP_UNCONFIRMED}
    assert saved["stage"] == 1 and saved["history"] == []
    assert saved["stop"]["reason"] == "plan_changed"


def test_clock_rollback_with_pause_and_replay_credits_at_most_fifteen_seconds():
    s = state()
    restore._reset_observation_timing(s, 100)
    restore._account_valid_sample(s, 115)
    restore._pause_observation(s, 100)
    restore._account_valid_sample(s, 105)
    restore._account_valid_sample(s, 115)
    assert s["stage_observed_seconds"] <= 15
    assert s["stage_clock_anomalies"] >= 1


def test_watch_supervisor_closes_partially_crashed_resume_without_operator(tmp_path, monkeypatch):
    c = _controls(tmp_path, monkeypatch)
    p = plan()
    sha = hashlib.sha256(json.dumps(p).encode()).hexdigest()
    s = state()
    s.update({
        "status": restore.RESUMING, "stage": 1, "stopped_at": 990, "stop_reason": "capacity_stop",
        "approved_plan_sha256": sha, "approved_held": 7, "approved_held_count": 7,
        "quarantine_sha256": "a" * 64, "stages_plan": p["stages"], "limits": p["limits"],
        "resume_intent": {
            "stage": 1, "operation_id": "a" * 64, "plan_sha256": sha,
            "target_feeds": [101, 102], "requested_at": 1000, "phase": "intent_persisted",
            "prior": {"stage": 1, "stop_reason": "capacity_stop", "stopped_at": 990},
        },
    })
    _private_json(c["STATE_PATH"], s)
    _private_json(c["CAP_STATUS"], {
        "sampled_at": 1100, "level": "STOP", "gate": "closed", "reasons": ["operator_review"],
        "latched": True, "active": 0, "held": 7, "held_approved": 7, "held_new": 0,
        "held_quarantine_ok": True, "held_quarantine_sha256": "a" * 64, "archive_failures": 0,
    })
    c["delivery"].update(enabled_feeds=[101])  # partial resume state must not pass
    monkeypatch.setattr(restore, "log", lambda *a: None)
    monkeypatch.setattr(restore, "read_budget", lambda *a: {"ok": True, "ratio": 0.01})
    monkeypatch.setattr(restore.time, "sleep", lambda *a: None)
    times = iter([1100])
    with pytest.raises(StopIteration):
        restore.watch(p, poll_seconds=0, now_fn=lambda: next(times))
    saved = json.loads(c["STATE_PATH"].read_text())
    assert saved["status"] in {"stopped", restore.STOP_UNCONFIRMED}
    assert "resume_intent" not in saved and len(saved.get("failed_resumes", [])) == 1
    assert saved["failed_resumes"][0]["outcome"] == "stopped_confirmed"
    assert c["delivery"]["enabled_feeds"] == []
    assert json.loads(c["CAP_CONFIG"].read_text())["mode"] == "closed"


def test_staged_restore_service_restarts_after_any_unexpected_exit():
    unit = (Path(__file__).resolve().parents[1] / "ops/systemd/ai-filter-staged-restore.service").read_text()
    assert "Restart=always" in unit
    assert "ExecStart=/usr/bin/python3.11 -I -B /usr/local/libexec/ai-filter/staged_restore.py --watch" in unit


def _sender_inspect_case(cap_gate, case):
    gate_path = str(cap_gate)
    if case == "correct":
        env = ["WEBHOOK_OUTBOX_CAPACITY_GATE=/run/ai-filter-capacity/gate"]
        mounts = [{"Type": "bind", "Source": str(Path(gate_path).parent),
                   "Destination": "/run/ai-filter-capacity", "RW": False}]
    elif case == "unconfigured":
        env, mounts = [], []
    elif case == "wrong_mount":
        env = ["WEBHOOK_OUTBOX_CAPACITY_GATE=/run/ai-filter-capacity/gate"]
        mounts = [{"Type": "bind", "Source": str(Path(gate_path).parent / "elsewhere"),
                   "Destination": "/run/ai-filter-capacity", "RW": False}]
    elif case == "rw_mount":
        env = ["WEBHOOK_OUTBOX_CAPACITY_GATE=/run/ai-filter-capacity/gate"]
        mounts = [{"Type": "bind", "Source": str(Path(gate_path).parent),
                   "Destination": "/run/ai-filter-capacity", "RW": True}]
    else:
        env = ["WEBHOOK_OUTBOX_CAPACITY_GATE=/run/ai-filter-capacity/gate"]
        mounts = [{"Type": "bind", "Source": gate_path,
                   "Destination": "/run/ai-filter-capacity/gate", "RW": False}]
    return json.dumps([_sender_payload(cap_gate, env=env, mounts=mounts)])


def _sender_case_docker(cap_gate, case):
    def fake(args, **kwargs):
        if args and args[0] == "ps":
            return SENDER_ID + "\n"
        assert args[:2] == ["inspect", restore.SENDER]
        return _sender_inspect_case(cap_gate, case)
    return fake


def _sender_json(cap_gate, cid, running, env, mounts):
    return json.dumps([_sender_payload(cap_gate, cid=cid, running=running,
                                       env=env, mounts=mounts)])


def _resume_ready_state(tmp_path, monkeypatch, events):
    c = _controls(tmp_path, monkeypatch)
    p = plan()
    plan_path = tmp_path / "plan.json"
    restore.atomic(plan_path, (json.dumps(p) + "\n").encode(), 0o600)
    sha = hashlib.sha256(plan_path.read_bytes()).hexdigest()
    s = state()
    s.update({
        "status": "stopped", "stage": 2, "enabled_feeds": [101, 102, 103],
        "history": [{"stage": 1}], "stop_reason": "held_quarantine_anomaly",
        "stopped_at": 990, "stage_started_at": 900, "stage_samples": 61,
        "samples": 535, "approved_plan_sha256": sha,
        "approved_held": 7, "approved_held_count": 7,
        "quarantine_sha256": "a" * 64, "stages_plan": p["stages"], "limits": p["limits"],
    })
    _private_json(c["STATE_PATH"], s)
    cap = {"sampled_at": 1000, "level": "STOP", "gate": "closed", "reasons": ["operator_review"],
           "latched": True, "active": 0, "held": 7, "held_approved": 7, "held_new": 0,
           "held_quarantine_ok": True, "held_quarantine_sha256": "a" * 64, "archive_failures": 0}
    _private_json(c["CAP_STATUS"], cap)
    c["delivery"].update(enabled_feeds=[])
    monkeypatch.setattr(restore.time, "time", lambda: 1000)
    monkeypatch.setattr(restore, "read_budget", lambda *a: {"ok": True, "ratio": 0.01})
    monkeypatch.setattr(restore, "run_system",
                        lambda *a, **kw: subprocess.CompletedProcess([], 0, stdout=b""))
    monkeypatch.setattr(restore, "log", lambda *a: None)
    monkeypatch.setattr(restore, "activate_scheduler",
                        lambda st: events.append("activate"))
    def wait_gate(now):
        events.append("wait_gate")
        opened = {**cap, "level": "OK", "gate": "open", "reasons": [], "latched": False}
        _private_json(c["CAP_STATUS"], opened)
        _gate(c["CAP_GATE"], "open", 1000)
        return opened
    monkeypatch.setattr(restore, "wait_gate_open", wait_gate)
    def feeds(ids, allowed):
        events.append(("feeds", sorted(ids)))
        c["delivery"]["enabled_feeds"] = sorted(ids)
        return sorted(ids)
    monkeypatch.setattr(restore, "set_feeds", feeds)
    return c, p, plan_path, s


@pytest.mark.parametrize("case", ["unconfigured", "wrong_mount", "rw_mount", "file_mount"])
def test_resume_checks_rebuilt_miniflux_gate_before_opening_or_enabling(tmp_path, monkeypatch, case):
    events = []
    c, p, plan_path, _ = _resume_ready_state(tmp_path, monkeypatch, events)
    def inspect(args, **kwargs):
        if args and args[0] == "ps":
            return SENDER_ID + "\n"
        events.append("sender_inspect")
        return _sender_inspect_case(c["CAP_GATE"], case)
    monkeypatch.setattr(restore, "docker_output", inspect)
    with pytest.raises(ValueError, match="sender capacity gate"):
        restore.resume_restore(p, now=1000, plan_path=plan_path)
    assert events[0] == "activate" and events[1] == "sender_inspect"
    assert "wait_gate" not in events
    assert all(item[1] == [] for item in events if isinstance(item, tuple) and item[0] == "feeds")
    assert json.loads(c["CAP_CONFIG"].read_text())["mode"] == "closed"
    assert c["CAP_GATE"].read_text().endswith(" closed\n")
    assert c["CAP_LATCH"].exists()
    assert json.loads(c["STATE_PATH"].read_text())["status"] != "observing"


def test_resume_with_correct_rebuilt_gate_defers_timing_to_first_valid_sample(tmp_path, monkeypatch):
    events = []
    c, p, plan_path, _ = _resume_ready_state(tmp_path, monkeypatch, events)
    def inspect(args, **kwargs):
        if args and args[0] == "ps":
            return SENDER_ID + "\n"
        events.append("sender_inspect")
        return _sender_inspect_case(c["CAP_GATE"], "correct")
    monkeypatch.setattr(restore, "docker_output", inspect)
    result = restore.resume_restore(p, now=1000, plan_path=plan_path)
    assert result["status"] == "observing" and result["enabled_feeds"] == [101, 102, 103]
    assert events[0] == "activate" and events[1] == "sender_inspect"
    assert "wait_gate" in events and ("feeds", [101, 102, 103]) in events
    assert result["stage_awaiting_first_sample"] is True
    assert result["stage_observed_seconds"] == 0 and result["stage_started_at"] == 1000
    info = restore._account_valid_sample(result, 1100)
    assert info.get("anchor_initialized") is True
    assert result["stage_observed_seconds"] == 0
    assert result["stage_started_at"] == 1100 and result["stage_wall_started_at"] == 1100
    assert "stage_awaiting_first_sample" not in result
    restore._account_valid_sample(result, 1115)
    assert result["stage_observed_seconds"] == 15 and result["stage_started_at"] == 1100
    # Pause/error before the first valid sample also never credits preparation time.
    fresh = state()
    restore._reset_observation_timing(fresh, 1000, await_first_sample=True)
    restore._bind_watch_session(fresh, 1050, "session-after-resume")
    assert fresh["watch_instance"] == "session-after-resume"
    assert fresh["stage_observed_seconds"] == 0 and fresh["stage_awaiting_first_sample"] is True
    restore._pause_observation(fresh, 1080)
    assert fresh["stage_observed_seconds"] == 0
    restore._account_valid_sample(fresh, 1090)
    assert fresh["stage_observed_seconds"] == 0 and fresh["stage_started_at"] == 1090


@pytest.mark.parametrize("case", ["unconfigured", "wrong_mount", "rw_mount", "file_mount"])
def test_restart_takeover_rejects_sender_gate_drift(tmp_path, monkeypatch, case):
    c = _controls(tmp_path, monkeypatch)
    p = plan()
    sha = hashlib.sha256(json.dumps(p).encode()).hexdigest()
    s = state()
    s.update({
        "status": restore.RESUMING, "stage": 1, "stopped_at": 990,
        "stop_reason": "capacity_stop", "approved_plan_sha256": sha,
        "approved_held": 7, "approved_held_count": 7, "quarantine_sha256": "a" * 64,
        "stages_plan": p["stages"], "limits": p["limits"],
        "resume_intent": {
            "stage": 1, "operation_id": "c" * 64, "plan_sha256": sha,
            "target_feeds": [101, 102], "requested_at": 1000, "phase": "intent_persisted",
            "prior": {"stage": 1, "stop_reason": "capacity_stop", "stopped_at": 990},
        },
    })
    _private_json(c["STATE_PATH"], s)
    _private_json(c["CAP_STATUS"], {
        "sampled_at": 1100, "level": "OK", "gate": "open", "reasons": [], "latched": False,
        "active": 0, "held": 7, "held_approved": 7, "held_new": 0, "held_quarantine_ok": True,
        "held_quarantine_sha256": "a" * 64, "archive_failures": 0,
    })
    _private_json(c["CAP_CONFIG"], {"mode": "open"})
    _gate(c["CAP_GATE"], "open", 1100)
    c["delivery"].update(enabled_feeds=[101, 102])
    monkeypatch.setattr(restore, "docker_output", _sender_case_docker(c["CAP_GATE"], case))
    monkeypatch.setattr(restore, "read_budget", lambda *a: {"ok": True, "ratio": 0.01})
    monkeypatch.setattr(restore, "log", lambda *a: None)
    reconciled = restore.reconcile_resume(p, s, 1100)
    assert reconciled["status"] in {"stopped", restore.STOP_UNCONFIRMED}
    assert reconciled["status"] != "observing"
    assert reconciled["enabled_feeds"] == [] or c["delivery"]["enabled_feeds"] == []
    assert json.loads(c["CAP_CONFIG"].read_text())["mode"] == "closed"
    assert restore.CAP_LATCH.exists()


def _rebuild_env(tmp_path, monkeypatch, *, config_mode="open", pending=0,
                  sender_case="correct", fault=None):
    from ops import handoff_capacity as capacity
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    state_path = state_dir / "state.json"
    plan_path = tmp_path / "plan.json"
    restore.atomic(plan_path, (json.dumps(plan()) + "\n").encode(), 0o600)
    p = plan()
    paths = {
        "STATE_DIR": state_dir, "STATE_PATH": state_path,
        "ALERT_PATH": state_dir / "stopped.json", "CAP_CONFIG": tmp_path / "cap-config.json",
        "CAP_LATCH": tmp_path / "STOP", "CAP_GATE": tmp_path / "gate",
        "CAP_STATUS": tmp_path / "status.json", "MINIFLUX_COMPOSE": tmp_path / "compose.yml",
    }
    for name, value in paths.items():
        monkeypatch.setattr(restore, name, value)
    matches = {"STATE": tmp_path, "PRIVATE": tmp_path, "CONFIG": paths["CAP_CONFIG"]}
    for name, value in matches.items():
        monkeypatch.setattr(capacity, name, value)
    clock = {"now": 1000}
    monkeypatch.setattr(restore.time, "time", lambda: clock["now"])
    monkeypatch.setattr(restore.time, "sleep", lambda seconds: None)
    _private_json(paths["CAP_CONFIG"], {"mode": config_mode})
    _private_json(paths["CAP_LATCH"], {"time": 1000, "reasons": ["operator_review"], "actor": "staged_restore"})
    def report(stamp):
        return {"sampled_at": stamp, "level": "OK", "gate": "open", "reasons": [],
                "requested": "open", "proposed": "open", "held": 7, "held_approved": 7,
                "held_new": 0, "held_quarantine_ok": True, "held_quarantine_sha256": "a" * 64,
                "archive_failures": 0, "active": 0, "pending": 0, "inflight": 0}
    capacity.publish(report(1000))
    s = state()
    s.update(status="stopped", stage=3, enabled_feeds=[], stop_reason="capacity_stop",
             stopped_at=999, approved_plan_sha256=hashlib.sha256(plan_path.read_bytes()).hexdigest(),
             approved_held=7, approved_held_count=7, quarantine_sha256="a" * 64,
             stages_plan=p["stages"], limits=p["limits"], history=[{"stage": 1}])
    _private_json(state_path, s)
    outbox = {"enabled_feeds": [], "states": {"acked": 2, **({"pending": pending} if pending else {})},
              "held": 7, "pending_inflight": pending, "max_active_attempts": 0, "total_feeds": 6}
    events, publishes, inspects, feed_calls = [], [], [], []
    def observe():
        return {**outbox, "states": dict(outbox["states"]), "enabled_feeds": list(outbox["enabled_feeds"])}
    def set_feeds(ids, allowed):
        feed_calls.append(list(ids))
        outbox["enabled_feeds"] = sorted(ids)
        return outbox["enabled_feeds"]
    monkeypatch.setattr(restore, "collect_outbox_observation", observe)
    monkeypatch.setattr(restore, "set_feeds", set_feeds)
    monkeypatch.setattr(restore, "read_budget", lambda *a: {"ok": True, "ratio": 0.01})
    monkeypatch.setattr(restore, "log", lambda *a: None)
    sender = {"running": False, "id": "c" * 64}
    def snapshot(tag):
        gate_text = paths["CAP_GATE"].read_text().strip() if paths["CAP_GATE"].exists() else None
        config_mode_now = json.loads(paths["CAP_CONFIG"].read_text())["mode"] if paths["CAP_CONFIG"].exists() else None
        publishes.append({"tag": tag, "gate": gate_text, "config": config_mode_now,
                          "latch": paths["CAP_LATCH"].exists()})
    def fake_docker(args, **kwargs):
        if args and args[0] == "ps":
            return sender["id"] + "\n"
        assert args[0] == "inspect"
        assert args[1] in (restore.SENDER, sender["id"])
        events.append(("inspect", sender["running"]))
        inspects.append(sender["running"])
        base_env = ["WEBHOOK_OUTBOX_CAPACITY_GATE=/run/ai-filter-capacity/gate"]
        if sender_case == "correct":
            env, mounts = base_env, [{"Type": "bind", "Source": str(tmp_path),
                                      "Destination": "/run/ai-filter-capacity", "RW": False}]
        elif sender_case == "unconfigured":
            env, mounts = [], []
        elif sender_case == "wrong_mount":
            env, mounts = base_env, [{"Type": "bind", "Source": str(tmp_path / "elsewhere"),
                                      "Destination": "/run/ai-filter-capacity", "RW": False}]
        elif sender_case == "rw_mount":
            env, mounts = base_env, [{"Type": "bind", "Source": str(tmp_path),
                                      "Destination": "/run/ai-filter-capacity", "RW": True}]
        else:
            env, mounts = base_env, [{"Type": "bind", "Source": str(paths["CAP_GATE"]),
                                      "Destination": "/run/ai-filter-capacity/gate", "RW": False}]
        return _sender_json(paths["CAP_GATE"], sender["id"], sender["running"], env, mounts)
    monkeypatch.setattr(restore, "docker_output", fake_docker)
    def fake_system(args, **kwargs):
        events.append(("compose", tuple(args)))
        if tuple(args[:3]) == ("compose", "-f", str(paths["MINIFLUX_COMPOSE"])) and "up" in args and "--no-start" in args:
            if fault == "create_timeout":
                capacity.publish(report(1001))
                snapshot("compose_create")
                raise subprocess.TimeoutExpired(args, 120)
            capacity.publish(report(1001))
            snapshot("compose_create")
            sender["running"] = False
        elif tuple(args[:1]) == ("start",):
            assert args[1] == sender["id"]
            capacity.publish(report(1001))
            snapshot("compose_start")
            if fault == "start_fail":
                return subprocess.CompletedProcess([], 1, stdout=b"")
            sender["running"] = True
        elif "up" in args:
            events.append(("compose_rollback",))
        return subprocess.CompletedProcess([], 0, stdout=b"")
    monkeypatch.setattr(restore, "run_system", fake_system)
    def health(url, timeout=3):
        events.append(("health",))
        if fault == "health_fail":
            raise OSError("health failed")
        return 200
    monkeypatch.setattr(restore, "healthcheck_status", health)
    def wait_gate(now):
        events.append(("wait_gate",))
        snapshot("wait_before_open")
        if fault == "wait_timeout":
            raise RuntimeError("capacity gate did not open")
        clock["now"] = 1002
        capacity.publish(report(1002))
        snapshot("monitor_open")
        return restore.read_json_private(paths["CAP_STATUS"], 65536)
    monkeypatch.setattr(restore, "wait_gate_open", wait_gate)
    return {"paths": paths, "plan": p, "plan_path": plan_path, "clock": clock,
            "outbox": outbox, "events": events, "publishes": publishes, "inspects": inspects,
            "feed_calls": feed_calls, "sender": sender}


@pytest.mark.parametrize("initial_mode,pending", [("closed", 1), ("open", 0), ("open", 1)])
def test_rebuild_keeps_gate_closed_during_compose_capacity_publish(tmp_path, monkeypatch,
                                                                  initial_mode, pending):
    env = _rebuild_env(tmp_path, monkeypatch, config_mode=initial_mode, pending=pending,
                       sender_case="unconfigured")
    with pytest.raises(ValueError, match="sender capacity gate"):
        restore._resume_restore_impl(plan(), now=1000, plan_path=env["plan_path"])
    assert env["publishes"], "capacity publish during compose was not exercised"
    assert all(item["gate"] and item["gate"].endswith(" closed") for item in env["publishes"])
    assert all(item["latch"] for item in env["publishes"])
    assert all(item["config"] == "closed" for item in env["publishes"])
    assert not any(item[0] == "compose" and "start" in item[1] for item in env["events"])
    assert env["inspects"] and all(value is False for value in env["inspects"])
    assert env["sender"]["running"] is False
    assert env["outbox"]["states"].get("pending", 0) == pending and env["outbox"]["states"]["acked"] == 2
    assert env["outbox"]["enabled_feeds"] == [] and all(ids == [] for ids in env["feed_calls"])
    saved = restore.read_json_private(env["paths"]["STATE_PATH"], 524288)
    assert saved["status"] in {"stopped", restore.STOP_UNCONFIRMED}
    assert json.loads(env["paths"]["CAP_CONFIG"].read_text())["mode"] == "closed"
    assert env["paths"]["CAP_GATE"].read_text().endswith(" closed\n")
    assert env["paths"]["CAP_LATCH"].exists()


@pytest.mark.parametrize("case", ["unconfigured", "wrong_mount", "rw_mount", "file_mount"])
def test_rebuilt_sender_gate_rejected_before_any_start_or_feed_enable(tmp_path, monkeypatch, case):
    env = _rebuild_env(tmp_path, monkeypatch, config_mode="open", pending=1, sender_case=case)
    with pytest.raises(ValueError, match="sender capacity gate"):
        restore._resume_restore_impl(plan(), now=1000, plan_path=env["plan_path"])
    assert env["inspects"] and all(value is False for value in env["inspects"])
    assert env["sender"]["running"] is False
    assert not any(item[0] == "compose" and "start" in item[1] for item in env["events"])
    assert all(item["gate"].endswith(" closed") for item in env["publishes"])
    assert all(ids == [] for ids in env["feed_calls"])
    assert env["outbox"]["states"].get("pending") == 1
    assert json.loads(env["paths"]["CAP_CONFIG"].read_text())["mode"] == "closed"
    assert env["paths"]["CAP_LATCH"].exists()


def test_rebuilt_sender_gate_verified_before_controlled_unlock_and_open(tmp_path, monkeypatch):
    env = _rebuild_env(tmp_path, monkeypatch, config_mode="open", pending=1, sender_case="correct")
    result = restore._resume_restore_impl(plan(), now=1000, plan_path=env["plan_path"])
    assert result["status"] == "observing"
    assert result["enabled_feeds"] == sorted(plan()["stages"][2]["feeds"])
    assert result["stage_awaiting_first_sample"] is True
    assert result["stage_observed_seconds"] == 0
    events = env["events"]
    inspect_false = events.index(("inspect", False))
    start = next(i for i, item in enumerate(events)
                 if item[0] == "compose" and "start" in item[1])
    assert inspect_false < start
    assert env["inspects"].count(False) == 1 and env["inspects"].count(True) >= 2
    assert all(item["gate"].endswith(" closed") for item in env["publishes"]
               if item["tag"] in {"compose_create", "compose_start"})
    wait_snapshot = next(item for item in env["publishes"] if item["tag"] == "wait_before_open")
    assert wait_snapshot["gate"].endswith(" closed") and wait_snapshot["config"] == "open"
    assert wait_snapshot["latch"] is False
    open_snapshot = next(item for item in env["publishes"] if item["tag"] == "monitor_open")
    assert open_snapshot["gate"].endswith(" open")
    assert env["paths"]["CAP_GATE"].read_text().endswith(" open\n")
    assert not env["paths"]["CAP_LATCH"].exists()
    assert env["outbox"]["states"].get("pending") == 1 and env["outbox"]["states"]["acked"] == 2
    assert env["feed_calls"][-1] == sorted(plan()["stages"][2]["feeds"])


@pytest.mark.parametrize("fault", ["create_timeout", "start_fail", "health_fail", "wait_timeout"])
def test_rebuild_fault_interruption_keeps_controls_closed_and_pending_intact(tmp_path, monkeypatch, fault):
    env = _rebuild_env(tmp_path, monkeypatch, config_mode="open", pending=1,
                       sender_case="correct", fault=fault)
    with pytest.raises(Exception):
        restore._resume_restore_impl(plan(), now=1000, plan_path=env["plan_path"])
    assert all(item["gate"].endswith(" closed") for item in env["publishes"])
    assert json.loads(env["paths"]["CAP_CONFIG"].read_text())["mode"] == "closed"
    assert env["paths"]["CAP_GATE"].read_text().endswith(" closed\n")
    assert env["paths"]["CAP_LATCH"].exists()
    assert all(ids == [] for ids in env["feed_calls"])
    assert env["outbox"]["states"].get("pending") == 1 and env["outbox"]["states"]["acked"] == 2
    saved = restore.read_json_private(env["paths"]["STATE_PATH"], 524288)
    assert saved["status"] in {"stopped", restore.STOP_UNCONFIRMED}
    assert saved["status"] != "observing"


def test_sender_identity_accepts_complete_unique_container(tmp_path, monkeypatch):
    gate = tmp_path / "gate"
    monkeypatch.setattr(restore, "CAP_GATE", gate)
    monkeypatch.setattr(restore, "docker_output", _sender_case_docker(gate, "correct"))
    sender = restore._sender_capacity_gate(200)
    assert sender["valid"] is True and sender["configured"] is True
    assert sender["container_id"] == SENDER_ID and sender["running"] is True


@pytest.mark.parametrize("case", [
    "missing_id", "short_id", "uppercase_id", "missing_state", "missing_running",
    "nonbool_running", "running_status_mismatch", "missing_name", "wrong_name",
    "missing_config", "missing_labels", "wrong_project", "wrong_service",
    "wrong_number", "oneoff",
])
def test_sender_identity_rejects_missing_or_mismatched_fields(tmp_path, monkeypatch, case):
    gate = tmp_path / "gate"
    monkeypatch.setattr(restore, "CAP_GATE", gate)
    payload = _sender_payload(gate)
    if case == "missing_id":
        del payload["Id"]
    elif case == "short_id":
        payload["Id"] = "a" * 12
    elif case == "uppercase_id":
        payload["Id"] = "A" * 64
    elif case == "missing_state":
        del payload["State"]
    elif case == "missing_running":
        del payload["State"]["Running"]
    elif case == "nonbool_running":
        payload["State"]["Running"] = 1
    elif case == "running_status_mismatch":
        payload["State"] = {"Running": False, "Status": "running"}
    elif case == "missing_name":
        del payload["Name"]
    elif case == "wrong_name":
        payload["Name"] = "/miniflux-miniflux-2"
    elif case == "missing_config":
        del payload["Config"]
    elif case == "missing_labels":
        del payload["Config"]["Labels"]
    elif case == "wrong_project":
        payload["Config"]["Labels"]["com.docker.compose.project"] = "other"
    elif case == "wrong_service":
        payload["Config"]["Labels"]["com.docker.compose.service"] = "scheduler"
    elif case == "wrong_number":
        payload["Config"]["Labels"]["com.docker.compose.container-number"] = "2"
    else:
        payload["Config"]["Labels"]["com.docker.compose.oneoff"] = "True"
    def fake_docker(args, **kwargs):
        if args and args[0] == "ps":
            return SENDER_ID + "\n"
        return json.dumps([payload])
    monkeypatch.setattr(restore, "docker_output", fake_docker)
    sender = restore._sender_capacity_gate(200)
    assert sender["valid"] is False and sender["configured"] is False
    with pytest.raises(ValueError, match="sender capacity gate"):
        restore._require_sender_gate(200)


@pytest.mark.parametrize("ps_mode", ["two", "zero", "other"])
def test_activation_rejects_non_unique_sender_service_before_start(tmp_path, monkeypatch, ps_mode):
    env = _rebuild_env(tmp_path, monkeypatch, config_mode="open", pending=1, sender_case="correct")
    original = restore.docker_output
    def wrapped(args, **kwargs):
        if args and args[0] == "ps":
            ids = {"two": env["sender"]["id"] + "\n" + "b" * 64 + "\n",
                   "zero": "", "other": "b" * 64 + "\n"}[ps_mode]
            return ids
        return original(args, **kwargs)
    monkeypatch.setattr(restore, "docker_output", wrapped)
    with pytest.raises(ValueError, match="sender capacity gate"):
        restore._resume_restore_impl(plan(), now=1000, plan_path=env["plan_path"])
    assert not any(item[0] == "compose" and "start" in item[1] for item in env["events"])
    assert env["sender"]["running"] is False
    assert all(item["gate"].endswith(" closed") for item in env["publishes"])
    assert env["outbox"]["states"].get("pending") == 1 and env["outbox"]["states"]["acked"] == 2
    assert all(ids == [] for ids in env["feed_calls"])
    assert json.loads(env["paths"]["CAP_CONFIG"].read_text())["mode"] == "closed"
    assert env["paths"]["CAP_LATCH"].exists()


@pytest.mark.parametrize("case", ["missing_id", "missing_running", "wrong_name"])
def test_activation_rejects_incomplete_sender_identity_before_start(tmp_path, monkeypatch, case):
    env = _rebuild_env(tmp_path, monkeypatch, config_mode="open", pending=1, sender_case="correct")
    original = restore.docker_output
    def wrapped(args, **kwargs):
        raw = original(args, **kwargs)
        if args and args[0] == "inspect":
            payload = json.loads(raw)[0]
            if case == "missing_id":
                del payload["Id"]
            elif case == "missing_running":
                del payload["State"]["Running"]
            else:
                payload["Name"] = "/other-miniflux-1"
            return json.dumps([payload])
        return raw
    monkeypatch.setattr(restore, "docker_output", wrapped)
    with pytest.raises(ValueError, match="sender capacity gate"):
        restore._resume_restore_impl(plan(), now=1000, plan_path=env["plan_path"])
    assert not any(item[0] == "compose" and "start" in item[1] for item in env["events"])
    assert env["sender"]["running"] is False
    assert env["feed_calls"] == [] or all(ids == [] for ids in env["feed_calls"])
    assert json.loads(env["paths"]["CAP_CONFIG"].read_text())["mode"] == "closed"
    assert env["paths"]["CAP_GATE"].read_text().endswith(" closed\n")
    assert env["paths"]["CAP_LATCH"].exists()


def test_activation_starts_verified_id_and_rejects_same_name_replacement(tmp_path, monkeypatch):
    env = _rebuild_env(tmp_path, monkeypatch, config_mode="open", pending=1, sender_case="correct")
    verified_id = env["sender"]["id"]
    replacement = "b" * 64
    original_system = restore.run_system
    original_docker = restore.docker_output
    def system(args, **kwargs):
        result = original_system(args, **kwargs)
        if args and args[0] == "start":
            env["sender"]["replaced"] = True
        return result
    def docker(args, **kwargs):
        if env["sender"].get("replaced") and args and args[0] == "inspect":
            return json.dumps([_sender_payload(env["paths"]["CAP_GATE"], cid=replacement,
                                               running=True)])
        return original_docker(args, **kwargs)
    monkeypatch.setattr(restore, "run_system", system)
    monkeypatch.setattr(restore, "docker_output", docker)
    with pytest.raises(ValueError, match="sender capacity gate"):
        restore._resume_restore_impl(plan(), now=1000, plan_path=env["plan_path"])
    starts = [item[1] for item in env["events"] if item[0] == "compose" and "start" in item[1]]
    assert starts and all(step[1] == verified_id for step in starts)
    assert all(item["gate"].endswith(" closed") for item in env["publishes"])
    assert env["outbox"]["states"].get("pending") == 1 and env["outbox"]["states"]["acked"] == 2
    assert all(ids == [] for ids in env["feed_calls"])
    assert json.loads(env["paths"]["CAP_CONFIG"].read_text())["mode"] == "closed"
    assert env["paths"]["CAP_LATCH"].exists()
