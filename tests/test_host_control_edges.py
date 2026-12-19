"""Synthetic unit coverage for host capacity and staged restore helpers."""
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ops import handoff_capacity as monitor
from ops import staged_restore as restore

ROOT = Path(__file__).resolve().parents[1]


def plan():
    return {
        "schema": restore.SCHEMA,
        "stages": [
            {"stage": 1, "feeds": [101, 102], "observe_seconds": 300},
            {"stage": 2, "feeds": [101, 102, 103], "observe_seconds": 600},
        ],
        "limits": dict(restore.DEFAULT_LIMITS),
    }


def cap_status(now=100):
    return {
        "sampled_at": now, "level": "OK", "gate": "open", "reasons": [],
        "held_approved": 7, "held_new": 0, "held_quarantine_ok": True,
        "held_quarantine_sha256": "a" * 64, "archive_failures": 0,
    }


def test_load_plan_and_capacity_status_helpers(tmp_path, monkeypatch):
    plan_path = tmp_path / "plan.json"
    restore.atomic_json(plan_path, plan(), 0o600)
    assert restore.load_plan(plan_path) == plan()
    monkeypatch.setattr(restore, "CAP_STATUS", tmp_path / "cap.json")
    monkeypatch.setattr(restore, "read_json_private", lambda *_a: (_ for _ in ()).throw(OSError()))
    with pytest.raises(restore.ObservationError, match="capacity_status_invalid"):
        restore.read_capacity_status(100)
    monkeypatch.setattr(restore, "read_json_private", lambda *_a: {"level": "OK"})
    with pytest.raises(restore.ObservationError, match="capacity_status_invalid"):
        restore.read_capacity_status(100)
    monkeypatch.setattr(restore, "read_json_private", lambda *_a: cap_status(100))
    assert restore.read_capacity_status(100)["gate"] == "open"


def test_docker_postgres_and_outbox_helpers(monkeypatch):
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        if "fail" in args:
            return subprocess.CompletedProcess([], 1, stdout=b"")
        return subprocess.CompletedProcess([], 0, stdout=b"ok")

    monkeypatch.setattr(restore.subprocess, "run", fake_run)
    assert restore.docker_output(["inspect"]) == "ok"
    with pytest.raises(restore.ObservationError, match="docker_command_failed"):
        restore.docker_output(["fail"])
    assert calls[0][1]["timeout"] == 10

    monkeypatch.setattr(restore, "docker_output", lambda args, **kw: '{"a": 1}')
    assert restore.pg_json("SELECT 1") == {"a": 1}
    assert restore.pg_exec("UPDATE x") == '{"a": 1}'
    monkeypatch.setattr(restore, "docker_output", lambda args, **kw: "x" * 262145)
    with pytest.raises(ValueError, match="too large"):
        restore.pg_json("SELECT 1")
    monkeypatch.setattr(restore, "pg_json", lambda sql: {"held": 2})
    assert restore.collect_outbox_observation()["held"] == 2
    monkeypatch.setattr(restore, "pg_json", lambda sql: [])
    with pytest.raises(ValueError, match="outbox observation invalid"):
        restore.collect_outbox_observation()


def test_read_api_events_collect_metrics_and_budget_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(restore, "docker_output", lambda *a, **kw: (_ for _ in ()).throw(OSError()))
    with pytest.raises(restore.ObservationError, match="api_logs_unavailable"):
        restore.read_api_events(1)

    lines = "\n".join([
        "no-space-line",
        restore.now_utc(1700000010) + ' POST "/webhook" 503 Service Unavailable',
        restore.now_utc(1700000020) + ' POST "/webhook" 503 again',
        restore.now_utc(1700000015) + " error ReceiptCapacityError: full",
        "2023-11-14T22:13:40 fallback timestamp",
        restore.now_utc(1699999999) + ' POST "/webhook" 503 old',
    ])
    monkeypatch.setattr(restore, "docker_output", lambda *a, **kw: lines)
    events, error = restore.read_api_events(1700000000)
    assert events == [1700000010.0, 1700000020.0]
    assert error == "capacity_error"

    monkeypatch.setattr(restore, "CACHE_DB", tmp_path / "missing.db")
    with pytest.raises(restore.ObservationError, match="budget_unavailable"):
        restore.read_budget(864010, restore.DEFAULT_LIMITS)

    monkeypatch.setattr(restore, "read_capacity_status", lambda now: {"sampled_at": now})
    monkeypatch.setattr(restore, "collect_outbox_observation", lambda: {"held": 0})
    monkeypatch.setattr(restore, "read_budget", lambda now, limits: {"ok": True})
    monkeypatch.setattr(restore, "read_api_events", lambda since: ([10.0], None))
    assert restore.collect_metrics({"limits": {}, "last_log_check_at": 55}, 200)["at"] == 200


def test_set_feeds_close_gate_and_wait_gate(tmp_path, monkeypatch):
    issued = []
    monkeypatch.setattr(restore, "pg_exec", lambda sql: issued.append(sql) or "")
    monkeypatch.setattr(restore, "collect_outbox_observation", lambda: {"enabled_feeds": [1, 2]})
    assert restore.set_feeds([2, 1], [1, 2, 3]) == [1, 2]
    assert "ARRAY[1,2]" in issued[0]
    with pytest.raises(ValueError, match="invalid feed id"):
        restore.set_feeds([9], [1, 2])

    cap_config = tmp_path / "cap.json"
    cap_latch = tmp_path / "STOP"
    cap_gate = tmp_path / "gate"
    restore.atomic_json(cap_config, {"mode": "open"}, 0o600)
    monkeypatch.setattr(restore, "CAP_CONFIG", cap_config)
    monkeypatch.setattr(restore, "CAP_LATCH", cap_latch)
    monkeypatch.setattr(restore, "CAP_GATE", cap_gate)
    report = restore.close_gate("test_reason", 200)
    assert report["confirmed"] is True
    assert json.loads(cap_config.read_text())["mode"] == "closed"
    assert json.loads(cap_latch.read_text())["reasons"] == ["test_reason"]
    assert cap_gate.read_text() == "v1 200 closed\n"
    missing = tmp_path / "missing" / "x"
    monkeypatch.setattr(restore, "CAP_CONFIG", missing)
    monkeypatch.setattr(restore, "CAP_LATCH", missing / "STOP")
    monkeypatch.setattr(restore, "CAP_GATE", missing / "gate")
    failed = restore.close_gate("ignored", 200)
    assert failed["confirmed"] is False
    assert failed["states"]["config"] in {"failed", "unknown"}
    assert "config" in failed["errors"]

    status = tmp_path / "status.json"
    now = int(time.time())
    restore.atomic_json(status, {"gate": "open", "level": "WARN", "sampled_at": now}, 0o600)
    restore.atomic(restore.CAP_GATE, f"v1 {now} open\n".encode(), 0o644)
    monkeypatch.setattr(restore, "CAP_STATUS", status)
    assert restore.wait_gate_open(now + 5, timeout=5)["level"] == "WARN"
    with pytest.raises(RuntimeError, match="did not open"):
        restore.wait_gate_open(0, timeout=0)



def _sender_payload(cap_gate, *, running=True, cid="a" * 64):
    return [{
        "Id": cid, "Name": "/miniflux-miniflux-1",
        "State": {"Running": running, "Status": "running" if running else "created"},
        "Config": {
            "Env": ["WEBHOOK_OUTBOX_CAPACITY_GATE=/run/ai-filter-capacity/gate"],
            "Labels": {"com.docker.compose.project": "miniflux",
                       "com.docker.compose.service": "miniflux",
                       "com.docker.compose.container-number": "1",
                       "com.docker.compose.oneoff": "False"},
        },
        "Mounts": [{"Type": "bind", "Source": str(Path(cap_gate).parent),
                    "Destination": "/run/ai-filter-capacity", "RW": False}],
    }]


def _sender_docker(cap_gate, *, running=True, cid="a" * 64):
    def fake(args, **kwargs):
        if args and args[0] == "ps":
            return cid + "\n"
        assert args[:2] in (["inspect", restore.SENDER], ["inspect", cid])
        return json.dumps(_sender_payload(cap_gate, running=running, cid=cid))
    return fake


def test_activate_scheduler_updates_compose_and_checks_health(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    compose = tmp_path / "docker-compose.yml"
    compose.write_text('services:\n  miniflux:\n    environment:\n      DISABLE_SCHEDULER_SERVICE: "1"\n')
    compose.chmod(0o644)
    cap_config, cap_latch, cap_gate = (tmp_path / n for n in ("cap.json", "STOP", "gate"))
    restore.atomic_json(cap_config, {"mode": "closed"}, 0o600)
    restore.atomic(cap_latch, b'{"time":1,"reasons":["operator_review"]}', 0o600)
    restore.atomic(cap_gate, b"v1 0 closed\n", 0o644)
    for name, value in {"STATE_DIR": state_dir, "MINIFLUX_COMPOSE": compose,
                        "CAP_CONFIG": cap_config, "CAP_LATCH": cap_latch, "CAP_GATE": cap_gate}.items():
        monkeypatch.setattr(restore, name, value)
    sender = {"running": False}
    def inspect(args, **kw):
        if args[0] == "ps":
            return "a" * 64 + "\n"
        assert args[:2] in (["inspect", restore.SENDER], ["inspect", "a" * 64])
        return json.dumps(_sender_payload(cap_gate, running=sender["running"]))
    monkeypatch.setattr(restore, "docker_output", inspect)
    calls = []
    def system(args, **kw):
        calls.append(tuple(args))
        if args[:2] == ["compose", "-f"] and "up" in args:
            sender["running"] = False
        if args[:1] == ["start"]:
            sender["running"] = True
        return subprocess.CompletedProcess([], 0, stdout=b"")
    monkeypatch.setattr(restore, "run_system", system)
    monkeypatch.setattr(restore, "healthcheck_status", lambda *a, **kw: 200)
    state = {}
    restore.activate_scheduler(state, compose_path=compose)
    assert 'DISABLE_SCHEDULER_SERVICE: "0"' in compose.read_text()
    assert state["compose_backup"] and Path(state["compose_backup"]).exists()
    assert state["compose_sha256_before"] != state["compose_sha256_after"]
    assert calls[0][:4] == ("compose", "-f", str(compose), "up")
    assert "--no-start" in calls[0] and "--force-recreate" in calls[0]
    assert calls[1] == ("start", "a" * 64)
    assert sender["running"] is True
    assert state["sender_container_id"] == "a" * 64

    # Missing compose file skips backup but still creates, verifies and starts.
    sender["running"] = False
    restore.activate_scheduler({}, compose_path=tmp_path / "absent.yml")

    # Recreate failure, start failure and health failure are explicit errors.
    sender["running"] = False
    monkeypatch.setattr(restore, "run_system", lambda *a, **kw: subprocess.CompletedProcess([], 1, stdout=b""))
    with pytest.raises(RuntimeError, match="miniflux recreate failed"):
        restore.activate_scheduler({}, compose_path=tmp_path / "absent.yml")
    sender["running"] = False
    def fail_start(args, **kw):
        if args[:1] == ["start"]:
            return subprocess.CompletedProcess([], 1, stdout=b"")
        sender["running"] = False
        return subprocess.CompletedProcess([], 0, stdout=b"")
    monkeypatch.setattr(restore, "run_system", fail_start)
    with pytest.raises(RuntimeError, match="miniflux start failed"):
        restore.activate_scheduler({}, compose_path=tmp_path / "absent.yml")
    sender["running"] = False
    monkeypatch.setattr(restore, "run_system", system)
    monkeypatch.setattr(restore, "healthcheck_status",
                        lambda *a, **kw: (_ for _ in ()).throw(OSError()))
    monkeypatch.setattr(restore.time, "sleep", lambda _s: None)
    with pytest.raises(RuntimeError, match="miniflux health failed"):
        restore.activate_scheduler({}, compose_path=tmp_path / "absent.yml")


def _prepare_restore_paths(tmp_path, monkeypatch, status=None, latch_content=b'{"time": 1}'):
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    state_path = state_dir / "state.json"
    plan_path = tmp_path / "plan.json"
    restore.atomic_json(plan_path, plan(), 0o600)
    cap_config = tmp_path / "cap-config.json"
    restore.atomic_json(cap_config, {"mode": "closed"}, 0o600)
    cap_status_path = tmp_path / "cap-status.json"
    restore.atomic_json(cap_status_path, status or cap_status(100), 0o600)
    latch = tmp_path / "STOP"
    if latch_content is not None:
        restore.atomic(latch, latch_content, 0o600)
    alert = state_dir / "stopped.json"
    compose = tmp_path / "compose.yml"
    cap_gate = tmp_path / "gate"
    monkeypatch.setattr(restore, "STATE_DIR", state_dir)
    monkeypatch.setattr(restore, "STATE_PATH", state_path)
    monkeypatch.setattr(restore, "ALERT_PATH", alert)
    monkeypatch.setattr(restore, "CAP_CONFIG", cap_config)
    monkeypatch.setattr(restore, "CAP_LATCH", latch)
    monkeypatch.setattr(restore, "CAP_GATE", cap_gate)
    monkeypatch.setattr(restore, "CAP_STATUS", cap_status_path)
    monkeypatch.setattr(restore, "MINIFLUX_COMPOSE", compose)
    monkeypatch.setattr(restore, "docker_output", _sender_docker(cap_gate))
    restore._write_watch_heartbeat("test-session")
    return state_dir, state_path, plan_path, cap_config, cap_status_path, latch, alert


def test_start_restore_success_and_failure_paths(tmp_path, monkeypatch):
    state_dir, state_path, plan_path, cap_config, _, latch, _ = _prepare_restore_paths(tmp_path, monkeypatch)
    monkeypatch.setattr(restore, "collect_outbox_observation", lambda: {"held": 7, "enabled_feeds": []})
    monkeypatch.setattr(restore, "read_budget", lambda now, limits: {"ok": True, "ratio": 0.1})
    monkeypatch.setattr(restore, "activate_scheduler", lambda st: st.update(compose_backup=str(tmp_path / "bak")))
    monkeypatch.setattr(restore, "wait_gate_open", lambda timeout: {**cap_status(100), "gate": "open"})
    monkeypatch.setattr(restore, "set_feeds", lambda ids, allowed: sorted(ids))
    state = restore.start_restore(plan(), now=100, plan_path=plan_path)
    assert state["status"] == "observing" and state["enabled_feeds"] == [101, 102]
    assert not latch.exists() and Path(state["stop_latch_backup"]).exists()
    assert json.loads(cap_config.read_text())["mode"] == "open"
    assert json.loads(state_path.read_text())["stage"] == 1
    with pytest.raises(ValueError, match="already exists"):
        restore.start_restore(plan(), now=101, plan_path=plan_path)

    # Failure after scheduler activation restores the original latch and re-raises.
    root = tmp_path / "failure"
    root.mkdir(mode=0o700)
    state_dir2, state_path2, plan_path2, cap_config2, _, latch2, _ = _prepare_restore_paths(
        root, monkeypatch, latch_content=b'{"time": 1}',
    )
    cap_status2 = restore.CAP_STATUS
    monkeypatch.setattr(restore, "collect_outbox_observation", lambda: {"held": 7, "enabled_feeds": []})
    monkeypatch.setattr(restore, "read_budget", lambda now, limits: {"ok": True, "ratio": 0.1})
    monkeypatch.setattr(restore, "activate_scheduler", lambda st: st.update(compose_backup=str(root / "missing-bak")))
    monkeypatch.setattr(restore, "wait_gate_open", lambda timeout: {**cap_status(100), "gate": "open"})
    monkeypatch.setattr(restore, "set_feeds", lambda ids, allowed: [101, 102])
    monkeypatch.setattr(restore.subprocess, "run",
                        lambda *a, **kw: subprocess.CompletedProcess([], 0, stdout=b""))
    with pytest.raises(RuntimeError, match="boom"):
        monkeypatch.setattr(restore, "set_feeds", lambda ids, allowed: (_ for _ in ()).throw(RuntimeError("boom")))
        restore.start_restore(plan(), now=100, plan_path=plan_path2)
    assert latch2.read_bytes() == b'{"time": 1}'
    assert json.loads(cap_config2.read_text())["mode"] == "closed"
    assert cap_status2.exists()


def test_advance_stage_failure_and_abort_logs_set_feeds_error(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    monkeypatch.setattr(restore, "STATE_DIR", state_dir)
    monkeypatch.setattr(restore, "STATE_PATH", state_dir / "state.json")
    monkeypatch.setattr(restore, "ALERT_PATH", state_dir / "stopped.json")
    monkeypatch.setattr(restore, "CAP_CONFIG", tmp_path / "cap.json")
    monkeypatch.setattr(restore, "CAP_LATCH", tmp_path / "STOP")
    monkeypatch.setattr(restore, "CAP_GATE", tmp_path / "gate")
    cap_status_path = tmp_path / "cap-status.json"
    restore.atomic_json(cap_status_path, {"sampled_at": 400, "level": "STOP", "gate": "closed",
                                          "reasons": ["operator_review"], "latched": True,
                                          "held_new": 0}, 0o600)
    monkeypatch.setattr(restore, "CAP_STATUS", cap_status_path)
    monkeypatch.setattr(restore, "docker_output", _sender_docker(tmp_path / "gate"))
    monkeypatch.setattr(restore, "collect_outbox_observation",
                        lambda: {"states": {"pending": 0, "inflight": 0, "acked": 1},
                                 "held": 7, "pending_inflight": 0, "enabled_feeds": [101, 102]})
    monkeypatch.setattr(restore, "set_feeds", lambda ids, allowed: (_ for _ in ()).throw(RuntimeError("feed fail")))
    state = {
        "schema": restore.SCHEMA, "status": "observing", "stage": 1,
        "approved_held_count": 7, "limits": dict(restore.DEFAULT_LIMITS),
        "enabled_feeds": [101, 102], "stage_started_at": 100, "stage_samples": 0,
        "stage_peaks": {}, "consecutive": {}, "recent_503": [], "samples": 0,
        "last_check_at": 100, "last_log_check_at": 99, "history": [],
    }
    assert restore.advance_stage(plan(), state, 400) == restore.STOP_UNCONFIRMED
    assert state["status"] == restore.STOP_UNCONFIRMED
    assert state["stop_reason"] == "feed_enable_failed"
    assert "abort disable_feeds_failed reason=feed_enable_failed" in (state_dir / "restore.log").read_text()


def test_resume_failure_restores_latch_and_gate(tmp_path, monkeypatch):
    import hashlib
    root = tmp_path / "resume"
    root.mkdir(mode=0o700)
    state_dir, state_path, plan_path, cap_config, cap_status_path, latch, _ = _prepare_restore_paths(
        root, monkeypatch, status={**cap_status(100), "level": "STOP", "gate": "closed",
                                   "reasons": ["operator_review"], "latched": True},
    )
    plan_sha = hashlib.sha256(plan_path.read_bytes()).hexdigest()
    state = {
        "schema": restore.SCHEMA, "status": "stopped", "stage": 1,
        "enabled_feeds": [101, 102], "approved_held": 7, "approved_held_count": 7,
        "quarantine_sha256": "a" * 64, "approved_plan_sha256": plan_sha,
        "history": [{"stage": 0}], "stop_reason": "held_quarantine_anomaly",
        "stopped_at": 90, "stage_started_at": 90, "stage_samples": 1, "samples": 2,
    }
    restore.atomic_json(state_path, state, 0o600)
    monkeypatch.setattr(restore, "collect_outbox_observation", lambda: {"held": 7, "enabled_feeds": []})
    monkeypatch.setattr(restore, "read_budget", lambda now, limits: {"ok": True, "ratio": 0.1})
    monkeypatch.setattr(restore, "activate_scheduler", lambda st: st.update(compose_backup=str(root / "missing")))
    monkeypatch.setattr(restore, "wait_gate_open", lambda timeout: (_ for _ in ()).throw(RuntimeError("no gate")))
    monkeypatch.setattr(restore, "set_feeds", lambda ids, allowed: [101, 102])
    monkeypatch.setattr(restore.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 0, stdout=b""))
    with pytest.raises(RuntimeError, match="no gate"):
        restore.resume_restore(plan(), now=100, plan_path=plan_path)
    assert latch.read_bytes() == b'{"time": 1}'
    assert json.loads(cap_config.read_text())["mode"] == "closed"
    assert cap_status_path.exists()


def test_watch_terminal_waiting_advance_and_main(tmp_path, monkeypatch, capsys):
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    state_path = state_dir / "state.json"
    monkeypatch.setattr(restore, "STATE_DIR", state_dir)
    monkeypatch.setattr(restore, "STATE_PATH", state_path)
    monkeypatch.setattr(restore, "CAP_STATUS", tmp_path / "cap-status.json")
    monkeypatch.setattr(restore, "CAP_CONFIG", tmp_path / "cap-config.json")
    monkeypatch.setattr(restore, "CAP_LATCH", tmp_path / "STOP")
    monkeypatch.setattr(restore, "CAP_GATE", tmp_path / "gate")
    monkeypatch.setattr(restore, "ALERT_PATH", state_dir / "stopped.json")
    monkeypatch.setattr(restore.time, "sleep", lambda _s: None)

    def once():
        times = iter([100])
        try:
            return restore.watch(plan(), poll_seconds=0, now_fn=lambda: next(times))
        except StopIteration:
            return 0

    assert once() == 0  # no state yet: supervisor stays alive
    state_path.write_text("{bad json", encoding="utf-8")
    assert once() == 0
    restore.atomic_json(state_path, {"status": "complete"}, 0o600)
    assert once() == 0
    restore.atomic_json(state_path, {"status": "bogus"}, 0o600)
    assert once() == 0

    observing = {
        "schema": restore.SCHEMA, "status": "observing", "stage": 1,
        "approved_held_count": 7, "limits": dict(restore.DEFAULT_LIMITS),
        "enabled_feeds": [101, 102], "stage_started_at": 0, "stage_samples": 0,
        "stage_observed_seconds": 300, "last_observation_at": 1000,
        "observation_anchor_at": 1000,
        "stage_peaks": {}, "consecutive": {}, "recent_503": [], "samples": 0,
        "last_check_at": 0, "last_log_check_at": -1, "history": [],
    }
    restore.atomic_json(state_path, observing, 0o600)
    monkeypatch.setattr(restore, "collect_metrics", lambda state, now: {
        "capacity": {"level": "OK", "gate": "open", "reasons": [], "sampled_at": 1000},
        "outbox": {"enabled_feeds": [101, 102], "held": 7, "states": {}, "pending_inflight": 0,
                   "max_active_attempts": 0},
        "budget": {"ok": True, "ratio": 0.1, "within_limits": True}})
    monkeypatch.setattr(restore, "update_observation", lambda plan, state, metric, now: None)
    calls = []
    monkeypatch.setattr(restore, "advance_stage", lambda plan, state, now: calls.append(now) or "complete")
    times = iter([1000])
    with pytest.raises(StopIteration):
        restore.watch(plan(), poll_seconds=0, now_fn=lambda: next(times))
    assert calls == [1000]

    monkeypatch.setattr(restore, "load_plan", lambda: plan())
    monkeypatch.setattr(restore, "read_json_private", lambda *_a: {"status": "complete"})
    monkeypatch.setattr(sys, "argv", ["staged_restore.py", "--status"])
    assert restore.main() == 0
    assert json.loads(capsys.readouterr().out)["status"] == "complete"
    monkeypatch.setattr(restore, "start_restore",
                        lambda p: {"status": "observing", "stage": 1, "enabled_feeds": [101], "started_at": 1})
    monkeypatch.setattr(sys, "argv", ["staged_restore.py", "--start"])
    assert restore.main() == 0
    assert json.loads(capsys.readouterr().out)["stage"] == 1
    monkeypatch.setattr(restore, "resume_restore",
                        lambda p: {"status": "observing", "stage": 1, "enabled_feeds": [101], "stage_started_at": 2})
    monkeypatch.setattr(sys, "argv", ["staged_restore.py", "--resume"])
    assert restore.main() == 0
    assert json.loads(capsys.readouterr().out)["stage_started_at"] == 2
    monkeypatch.setattr(restore, "watch", lambda p: 0)
    monkeypatch.setattr(sys, "argv", ["staged_restore.py", "--watch"])
    assert restore.main() == 0
def _receipt_header(delivery_id, task_digest, reserved=1024, padding=100):
    line = (f'{{"_reserved_bytes":{reserved},"delivery_id":"{delivery_id}",'
            f'"task_digest":"{task_digest}","primary_delivery_id":"{delivery_id}",\n').encode()
    return line + b"x" * padding


def test_monitor_run_sender_sample_and_checks(monkeypatch):
    payload = {
        "db": ["db", "sys", 1, 2], "rows": 3, "legacy": 0, "charged_bytes": 10,
        "pending": 1, "inflight": 0, "acked": 0, "held": 2, "exhausted_held": 0,
        "oldest_unacked_s": 1, "cleanup_due": 0, "cleanup_lag_s": 0, "max_attempts": 1,
        "last_day_rows": 3, "last_day_bytes": 10, "feeds": 1, "enabled_feeds": 1,
        "held_rows": [{"delivery_id": "a" * 64}, {"delivery_id": "b" * 64}],
    }
    monkeypatch.setattr(monitor.subprocess, "run",
                        lambda *a, **kw: subprocess.CompletedProcess([], 0, stdout=json.dumps(payload).encode()))
    assert monitor.run("inspect") == json.dumps(payload).encode()
    assert monitor.sender_sample()["held"] == 2
    for mutate in (
        lambda v: v.update(rows=99),
        lambda v: v.update(pending=-1),
        lambda v: v.update(held_rows=[]),
    ):
        value = json.loads(json.dumps(payload))
        mutate(value)
        monkeypatch.setattr(monitor.subprocess, "run",
                            lambda *a, _v=value, **kw: subprocess.CompletedProcess([], 0, stdout=json.dumps(_v).encode()))
        with pytest.raises(ValueError):
            monitor.sender_sample()
    monkeypatch.setattr(monitor.subprocess, "run",
                        lambda *a, **kw: subprocess.CompletedProcess([], 0, stdout=b'{"rows": 1}'))
    with pytest.raises(ValueError):
        monitor.run("inspect", max_output=4)

    config = {"sender": "s", "receiver": "r", "postgres": "p"}
    good = b"s true none\nr true healthy\nr true healthy\np true healthy\n"
    monkeypatch.setattr(monitor, "run", lambda *a, **kw: good)
    monitor.check_images(config)
    monkeypatch.setattr(monitor, "run", lambda *a, **kw: b"short\n")
    with pytest.raises(ValueError):
        monitor.check_images(config)
    monkeypatch.setattr(monitor, "run", lambda *a, **kw: good.replace(b"healthy", b"starting"))
    with pytest.raises(ValueError):
        monitor.check_images(config)
    monkeypatch.setattr(monitor, "check_images", lambda _cfg: None)
    monkeypatch.setattr(monitor, "run", lambda *a, **kw: b'{"enabled": true, "archived": 3}')
    assert monitor.archive_batch(config) == 3
    monkeypatch.setattr(monitor, "run", lambda *a, **kw: b'{"enabled": false, "archived": 0}')
    with pytest.raises(ValueError):
        monitor.archive_batch(config)


def test_monitor_hot_archive_sample_and_sample(tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    receipts = spool / "receipts"
    for directory in (spool, receipts, receipts / "tasks", receipts / "alias-intents", spool / "inflight"):
        directory.mkdir(mode=0o700, exist_ok=True)
        directory.chmod(0o700)
    delivery = "a" * 64
    task = "b" * 64
    receipt = receipts / f"{delivery}.json"
    receipt.write_bytes(_receipt_header(delivery, task))
    receipt.chmod(0o600)
    inflight = spool / "inflight" / "task.json"
    inflight.write_bytes(b"{}")
    inflight.chmod(0o600)
    lock = spool / ".lock"
    lock.write_bytes(b"")
    lock.chmod(0o600)
    assert monitor.binding(spool, ["db"]) == monitor.binding(spool, ["db"])
    hot = monitor.hot_sample(spool)
    assert hot["hot_records"] == 1 and hot["reserved_bytes"] == 1024 and hot["active"] == 1

    assert monitor.archive_sample(spool) == {"tombstones": 0, "archive_bytes": 0, "recovery_due": False}
    archive = spool / "receipt-archive"
    archive.mkdir(mode=0o700)
    marker = spool / ".receipt-archive-v1"
    marker.write_bytes(b"webhook-receipt-archive-v1\n")
    marker.chmod(0o600)
    db = archive / "receipts.sqlite3"
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA user_version=1")
        conn.execute("CREATE TABLE tombstones (x INTEGER)")
        conn.execute("CREATE TABLE cleanup (x INTEGER)")
        conn.execute("INSERT INTO tombstones VALUES (1)")
        conn.commit()
    db.chmod(0o600)
    sampled = monitor.archive_sample(spool)
    assert sampled["tombstones"] == 1 and sampled["archive_bytes"] == db.stat().st_size
    assert sampled["recovery_due"] is False

    identity = ["db"]
    monkeypatch.setattr(monitor, "sender_sample", lambda: {"db": identity, "held": 0, "rows": 0})
    monkeypatch.setattr(monitor, "hot_sample", lambda _spool: {"hot_records": 1, "reserved_bytes": 1024, "active": 0})
    monkeypatch.setattr(monitor, "archive_sample", lambda _spool: {"tombstones": 1, "archive_bytes": 10, "recovery_due": False})
    monkeypatch.setattr(monitor, "SAMPLE_LOCK_WAIT_S", 1)
    values = monitor.sample(spool)
    assert values["binding"] == monitor.binding(spool, identity)


def test_monitor_cycle_archive_paths_and_publish_watch(tmp_path, monkeypatch):
    base = dict(rows=10, pending=0, inflight=0, held=0, held_approved=0, legacy=0,
                charged_bytes=60000, hot_records=100, active=0, reserved_bytes=3000000,
                free_bytes=1 << 33, archive_bytes=0, recovery_due=False,
                cleanup_lag_s=0, max_attempts=0, last_day_rows=200, last_day_bytes=60000,
                binding="test", tombstones=0, held_quarantine_ok=True,
                held_manifest_invalid=False, held_identity_mismatch=False,
                held_new=0, held_quarantine_sha256="")
    config = dict(mode="open", archive=True, max_rows=5000, binding="test")
    monkeypatch.setattr(monitor, "check_images", lambda cfg: None)
    monkeypatch.setattr(monitor, "sample", lambda: dict(base, held_rows=[]))
    values = monitor.cycle(config, 100, {})
    assert values["held_approved"] == 0 and values["held_quarantine_ok"] is True

    # Due archive succeeds and resets the archive-due timer.
    due = dict(base, hot_records=2000)
    monkeypatch.setattr(monitor, "sample", lambda: dict(due, held_rows=[]))
    monkeypatch.setattr(monitor, "archive_batch", lambda cfg: 4)
    result = monitor.cycle(config, 100, {"archive_due_since": 1})
    assert result["archived"] == 4 and result["archive_due_since"] == 100

    # Stall keeps the old due timestamp and emits a STOP reason.
    stall = dict(base, recovery_due=True, free_bytes=1 << 33)
    monkeypatch.setattr(monitor, "sample", lambda: dict(stall, held_rows=[]))
    monkeypatch.setattr(monitor, "archive_batch", lambda cfg: 0)
    result = monitor.cycle(config, 400, {"archive_due_since": 1})
    assert result["level"] == "STOP" and "archive_stalled" in result["reasons"]

    # Archive failure increments failures and closes.
    monkeypatch.setattr(monitor, "sample", lambda: dict(due, held_rows=[]))
    monkeypatch.setattr(monitor, "archive_batch", lambda cfg: (_ for _ in ()).throw(OSError()))
    result = monitor.cycle(config, 100, {"archive_failures": 1})
    assert result["archive_failures"] == 2 and "archive_failure" in result["reasons"]

    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    config_path = state_dir / "config.json"
    monkeypatch.setattr(monitor, "STATE", state_dir)
    monkeypatch.setattr(monitor, "PRIVATE", state_dir)
    monkeypatch.setattr(monitor, "CONFIG", config_path)
    restore.atomic_json(config_path, config, 0o600)
    restore.atomic_json(state_dir / "status.json", {"level": "OK"}, 0o600)

    class StopWatch(Exception):
        pass

    monkeypatch.setattr(monitor.time, "sleep", lambda _s: (_ for _ in ()).throw(StopWatch()))
    monkeypatch.setattr(monitor, "cycle", lambda cfg, now, previous: dict(
        base, level="STOP", reasons=["sample_ValueError"], requested="open", proposed="closed",
        archive_failures=0, tombstones=0, sampled_at=now,
    ))
    with pytest.raises(StopWatch):
        monitor.watch()
    assert not (state_dir / "STOP").exists()  # sampling errors do not latch

    monkeypatch.setattr(monitor, "cycle", lambda cfg, now, previous: dict(
        base, level="STOP", reasons=["new_held"], requested="open", proposed="closed",
        archive_failures=0, tombstones=0, sampled_at=now,
    ))
    with pytest.raises(StopWatch):
        monitor.watch()
    assert (state_dir / "STOP").exists()
    with pytest.raises(ValueError):
        monitor.write_gate("bad", 1)
