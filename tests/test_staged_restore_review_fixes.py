"""Synthetic regression tests for R2-R4 staged restore review findings."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from ops import staged_restore as restore
from test_staged_restore import metric, plan, state


def _private_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    restore.atomic_json(path, value, 0o600)


def _gate(path, mode, stamp=1):
    restore.atomic(path, f"v1 {stamp} {mode}\n".encode(), 0o644)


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
        "CAP_STATUS": tmp_path / "cap-status.json",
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
    return {**paths, "delivery": delivery, "calls": calls}


def test_abort_confirms_actual_controls_and_records_delivery(tmp_path, monkeypatch):
    c = _controls(tmp_path, monkeypatch)
    s = state()
    assert restore.abort(s, "synthetic_stop", 200, metric()) is True
    assert s["status"] == "stopped" and s["stop"]["confirmed"] is True
    assert s["stop"]["states"] == {"config": "confirmed", "latch": "confirmed",
                                   "gate": "confirmed", "feeds": "confirmed",
                                   "status": "confirmed"}
    assert json.loads(c["CAP_CONFIG"].read_text())["mode"] == "closed"
    assert json.loads(c["CAP_LATCH"].read_text())["reasons"] == ["synthetic_stop"]
    gate_text = c["CAP_GATE"].read_text()
    assert gate_text.startswith("v1 ") and gate_text.endswith(" closed\n")
    assert c["delivery"]["enabled_feeds"] == []
    alert = json.loads(c["ALERT_PATH"].read_text())
    assert alert["confirmed"] is True and alert["status"] == "stopped"
    assert alert["action"] == "gate closed, STOP latch set, all feeds disabled; no auto-resume"
    assert s["stop"]["delivery"]["states"] == {"acked": 2}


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
    assert restore.watch(plan(), poll_seconds=0, now_fn=lambda: next(times)) == 0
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
    assert open_calls == ["open"] and schedule_calls == [("scheduler", 2)]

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
    assert open_calls == ["open"]  # no second config open request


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
    assert restore.watch(small_plan, poll_seconds=15, now_fn=lambda: next(times)) == 0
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
    def disable(*args):
        c["delivery"].update(enabled_feeds=[], states={"inflight": 1}, pending_inflight=1)
        capacity.publish(report)
    monkeypatch.setattr(restore, "set_feeds", disable)
    s = state()
    result = restore.abort(s, "synthetic_stop", 200, metric())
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
