"""Unit tests for the host staged restoration controller (no production I/O)."""
import copy
import hashlib
import json
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from ops import staged_restore as restore

ROOT = Path(__file__).resolve().parents[1]


def plan():
    return {
        "schema": "ai-filter-staged-restore-v1",
        "stages": [
            {"stage": 1, "feeds": [101, 102], "observe_seconds": 300},
            {"stage": 2, "feeds": [101, 102, 103], "observe_seconds": 600},
            {"stage": 3, "feeds": [101, 102, 103, 104, 105], "observe_seconds": 900},
            {"stage": 4, "feeds": [101, 102, 103, 104, 105, 106], "observe_seconds": 1200},
        ],
        "limits": dict(restore.DEFAULT_LIMITS),
    }


def state():
    return {
        "schema": "ai-filter-staged-restore-v1", "status": "observing", "stage": 1,
        "approved_held_count": 7, "limits": dict(restore.DEFAULT_LIMITS),
        "enabled_feeds": [101, 102], "stage_started_at": 100, "stage_samples": 0,
        "stage_peaks": {}, "consecutive": {}, "recent_503": [], "samples": 0,
        "last_check_at": 100, "last_log_check_at": 99, "history": [],
    }


def metric(**updates):
    cap = {
        "level": "OK", "gate": "open", "reasons": [], "max_rows": 6000,
        "held": 7, "held_approved": 7, "held_new": 0,
        "held_quarantine_ok": True, "held_quarantine_sha256": "a" * 64,
        "archive_failures": 0, "active": 0, "hot_records": 3,
        "reserved_bytes": 1024, "archive_bytes": 2048,
        "tombstones": 5, "sampled_at": 100,
    }
    cap.update(updates.pop("cap", {}))
    out = {
        "states": {"acked": 12, "held": 7},
        "held": 7, "pending_inflight": 0, "max_active_attempts": 0,
        "enabled_feeds": [101, 102], "total_feeds": 6,
    }
    out.update(updates.pop("outbox", {}))
    budget = {"day": 0, "calls": 10, "tokens": 1000, "cost": 0.1,
              "limit_dimensions": "calls,tokens", "ratio": 0.025,
              "row_present": True, "within_limits": True, "ok": True}
    budget.update(updates.pop("budget", {}))
    result = {"capacity": cap, "outbox": out, "budget": budget,
              "events_503": [], "capacity_error": None, "at": 100}
    result.update(updates)
    return result


def test_plan_validates_schedule_shape_and_rejects_changes():
    assert restore.validate_plan(plan())["stages"][0]["feeds"] == [101, 102]
    example = json.loads((ROOT / "ops" / "staged-restore.example.json").read_text())
    assert restore.validate_plan(example)["stages"][0]["feeds"] == [101, 102]
    single = {
        "schema": restore.SCHEMA,
        "stages": [{"stage": 1, "feeds": [7], "observe_seconds": 1}],
        "limits": dict(restore.DEFAULT_LIMITS),
    }
    assert restore.validate_plan(single)["stages"] == single["stages"]
    for mutate in (
        lambda p: p["stages"][0].update(feeds=[201]),
        lambda p: p["stages"][3].update(observe_seconds=0),
        lambda p: p["stages"][2].update(observe_seconds=True),
        lambda p: p["stages"][1].update(feeds=[101, 102]),
        lambda p: p["stages"][1].update(feeds=[101, 103, 101, 102]),
        lambda p: p["stages"][0].update(stage=2),
        lambda p: p["limits"].update(budget_calls=0),
        lambda p: p["limits"].update(budget_calls="1000"),
        lambda p: p["limits"].update(budget_warn_ratio=1.5),
        lambda p: p["limits"].update(budget_warn_ratio=True),
        lambda p: p["limits"].update(extra=1),
        lambda p: p.pop("limits"),
        lambda p: p.update(schema="other"),
        lambda p: p.update(extra=1),
    ):
        bad = copy.deepcopy(plan())
        mutate(bad)
        with pytest.raises(ValueError):
            restore.validate_plan(bad)


def test_clean_observation_and_peaks():
    s = state()
    assert restore.update_observation(plan(), s, metric(), 100) is None
    assert s["samples"] == 1
    assert s["last_snapshot"]["capacity"]["held_approved"] == 7
    assert s["stage_peaks"]["queue_active"] == 0
    assert s["last_log_check_at"] == 100


@pytest.mark.parametrize(("mutate", "reason"), [
    (lambda m: m["capacity"].update({"held_quarantine_ok": False}), "held_quarantine_anomaly"),
    (lambda m: m["capacity"].update({"held_new": 1, "held": 8}), "held_quarantine_anomaly"),
    (lambda m: m["capacity"].update({"level": "STOP", "gate": "closed", "reasons": ["sample_ValueError"], "held_quarantine_ok": False}), "capacity_observation_failed"),
    (lambda m: m["capacity"].update({"level": "STOP", "reasons": ["archive_failure"]}), "archive_failure"),
    (lambda m: m["capacity"].update({"level": "STOP", "reasons": ["new_held"]}), "held_quarantine_anomaly"),
    (lambda m: m["capacity"].update({"level": "CRIT", "reasons": ["held"]}), "capacity_crit"),
    (lambda m: m["capacity"].update({"gate": "closed"}), "gate_not_open"),
    (lambda m: m["outbox"].update({"held": 8}), "new_held_or_identity_mismatch"),
    (lambda m: m["outbox"].update({"enabled_feeds": [101]}), "feed_set_mismatch"),
    (lambda m: m["outbox"].update({"max_active_attempts": 10}), "retry_pressure"),
    (lambda m: m.update({"events_503": [100.0, 101.0, 102.0]}), "sustained_503"),
    (lambda m: m.update({"capacity_error": "capacity_error"}), "capacity_error"),
    (lambda m: m["budget"].update({"ok": False, "calls": 1001, "ratio": 1.01, "within_limits": False}), "budget_anomaly"),
    (lambda m: m["budget"].update({"ok": False, "within_limits": False, "ratio": 0.9}), "budget_anomaly"),
    (lambda m: m["budget"].update({"within_limits": True, "ratio": 1.01}), "budget_anomaly"),
])
def test_hard_anomalies_abort(mutate, reason):
    s = state()
    m = metric()
    mutate(m)
    assert restore.update_observation(plan(), s, m, 103) == reason


def test_consecutive_backlog_triggers_second_poll_only():
    s = state()
    assert restore.update_observation(plan(), s, metric(cap={"active": 20}), 101) is None
    assert restore.update_observation(plan(), s, metric(cap={"active": 20}), 102) == "queue_backlog"
    s = state()
    assert restore.update_observation(plan(), s, metric(outbox={"pending_inflight": 30}), 101) is None
    assert restore.update_observation(plan(), s, metric(outbox={"pending_inflight": 30}), 102) == "outbox_backlog"


def test_503_events_roll_outside_window():
    s = state()
    assert restore.update_observation(plan(), s, metric(events_503=[10.0, 20.0]), 100) is None
    m = metric(events_503=[30.0])
    restore.update_observation(plan(), s, m, 100 + 61)  # old events expire ahead of new one


def test_advance_stage_and_complete_with_feed_changes():
    with tempfile.TemporaryDirectory() as d:
        state_file = Path(d) / "state.json"
        s = state()
        s["stage_started_at"] = 100
        s["stage_observed_seconds"] = 300
        s["observation_anchor_at"] = 400
        s["last_observation_at"] = 400
        with patch.object(restore, "STATE_DIR", Path(d)), patch.object(restore, "STATE_PATH", state_file), \
                patch.object(restore, "set_feeds", side_effect=lambda ids, allowed: sorted(ids)):
            assert restore.advance_stage(plan(), s, 400) == "observing"
            assert s["stage"] == 2 and s["enabled_feeds"] == [101, 102, 103]
            assert s["history"][0]["stage"] == 1 and s["history"][0]["observed_seconds"] == 300
            s["stage"] = 4
            s["enabled_feeds"] = list(plan()["stages"][-1]["feeds"])
            s["stage_started_at"] = 8000
            assert restore.advance_stage(plan(), s, 8000 + 1200) == "complete"
            assert s["status"] == "complete" and len(s["history"]) == 2


def test_abort_closes_gate_latch_and_disables_feeds():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        state_file = root / "state.json"
        alert_file = root / "stopped.json"
        cap_config, latch, gate, status = (root / n for n in ("cfg.json", "STOP", "gate", "status.json"))
        restore.atomic_json(cap_config, {"mode": "open"}, 0o600)
        restore.atomic_json(status, {"sampled_at": 200, "level": "STOP", "gate": "closed",
                                     "reasons": ["operator_review"], "latched": True,
                                     "held_new": 0}, 0o600)
        enabled = {"ids": [101, 102]}
        def observe():
            return {"states": {"acked": 2}, "held": 7, "pending_inflight": 0,
                    "max_active_attempts": 0, "enabled_feeds": list(enabled["ids"])}
        def set_feeds(ids, allowed):
            enabled["ids"] = sorted(ids)
            return enabled["ids"]
        s = state()
        def inspect_sender(args, **kwargs):
            if args[0] == "ps":
                return "a" * 64 + "\n"
            return json.dumps([{
                "Id": "a" * 64, "Name": "/miniflux-miniflux-1",
                "State": {"Running": True, "Status": "running"},
                "Config": {"Env": ["WEBHOOK_OUTBOX_CAPACITY_GATE=/run/ai-filter-capacity/gate"],
                           "Labels": {"com.docker.compose.project": "miniflux",
                                      "com.docker.compose.service": "miniflux",
                                      "com.docker.compose.container-number": "1",
                                      "com.docker.compose.oneoff": "False"}},
                "Mounts": [{"Type": "bind", "Source": str(root),
                            "Destination": "/run/ai-filter-capacity", "RW": False}]}])
        with patch.object(restore, "STATE_DIR", root), patch.object(restore, "STATE_PATH", state_file), \
                patch.object(restore, "ALERT_PATH", alert_file), \
                patch.object(restore, "CAP_CONFIG", cap_config), patch.object(restore, "CAP_LATCH", latch), \
                patch.object(restore, "CAP_GATE", gate), patch.object(restore, "CAP_STATUS", status), \
                patch.object(restore, "docker_output", side_effect=inspect_sender), \
                patch.object(restore, "collect_outbox_observation", side_effect=observe), \
                patch.object(restore, "set_feeds", side_effect=set_feeds):
            assert restore.abort(s, "new_held", 200, metric()) is True
        assert json.loads(cap_config.read_text())["mode"] == "closed"
        assert json.loads(latch.read_text())["reasons"] == ["new_held"]
        assert gate.read_text() == "v1 200 closed\n"
        assert enabled["ids"] == []
        saved = json.loads(state_file.read_text())
        assert saved["status"] == "stopped" and saved["stop_reason"] == "new_held"
        assert saved["stop"]["blocking"]["new_intake_blocked"] is True
        assert saved["stop"]["blocking"]["claims_blocked"] is True
        alert = json.loads(alert_file.read_text())
        assert alert["reason"] == "new_held" and alert["stage"] == 1 and alert["confirmed"] is True


def test_capacity_sample_error_classification():
    assert restore.capacity_sample_error({"level": "STOP", "reasons": ["sample_ValueError"]})
    assert not restore.capacity_sample_error({"level": "STOP", "reasons": ["new_held"]})
    assert not restore.capacity_sample_error({"level": "OK", "reasons": ["sample_ValueError"]})


def _bad_sample_metric():
    m = metric()
    m["capacity"].update({"level": "STOP", "gate": "closed", "reasons": ["sample_ValueError"],
                          "held_quarantine_ok": False, "held_approved": 0})
    return m


def test_watch_tolerates_one_sample_error_and_extends_stage_window():
    with tempfile.TemporaryDirectory() as d:
        state_path = Path(d) / "state.json"
        s = state()
        s["stage_started_at"] = 100
        restore.atomic_json(state_path, s, 0o600)
        times = iter([200, 215])
        events = []

        def fake_metrics(st, n):
            return _bad_sample_metric() if n == 200 else metric()

        def fake_abort(st, reason, n, m=None):
            events.append(("abort", reason))
            st["status"] = "stopped"
            restore.atomic_json(state_path, st, 0o600)
            return True

        with patch.object(restore, "STATE_DIR", Path(d)), \
                patch.object(restore, "STATE_PATH", state_path), \
                patch.object(restore, "collect_metrics", side_effect=fake_metrics), \
                patch.object(restore, "update_observation", return_value="test_stop"), \
                patch.object(restore, "abort", side_effect=fake_abort), \
                patch.object(restore, "log", side_effect=lambda msg: events.append(("log", msg))), \
                patch.object(restore.time, "sleep", return_value=None):
            with pytest.raises(StopIteration):
                restore.watch(plan(), poll_seconds=0, now_fn=lambda: next(times))
        assert events[-1] == ("abort", "test_stop")
        logs = [msg for kind, msg in events if kind == "log"]
        assert any("CAPACITY_SAMPLE_UNAVAILABLE stage=1 errors=1" in msg for msg in logs)
        assert any("OBSERVATION_RESUMED stage=1 gap_seconds=15" in msg for msg in logs)
        saved = json.loads(state_path.read_text())
        assert saved["stage_started_at"] == 115
        assert saved["capacity_observation_errors"] == 0
        assert "stage_gap_started_at" not in saved


def test_watch_two_consecutive_sample_errors_abort_without_latch_misdiagnosis():
    with tempfile.TemporaryDirectory() as d:
        state_path = Path(d) / "state.json"
        s = state()
        s["stage_started_at"] = 100
        restore.atomic_json(state_path, s, 0o600)
        times = iter([200, 215])
        events = []

        def fake_abort(st, reason, n, m=None):
            events.append(("abort", reason))
            st["status"] = "stopped"
            restore.atomic_json(state_path, st, 0o600)
            return True

        with patch.object(restore, "STATE_DIR", Path(d)), \
                patch.object(restore, "STATE_PATH", state_path), \
                patch.object(restore, "collect_metrics", return_value=_bad_sample_metric()), \
                patch.object(restore, "abort", side_effect=fake_abort), \
                patch.object(restore, "log", side_effect=lambda msg: events.append(("log", msg))), \
                patch.object(restore.time, "sleep", return_value=None):
            with pytest.raises(StopIteration):
                restore.watch(plan(), poll_seconds=0, now_fn=lambda: next(times))
        assert ("abort", "capacity_observation_failed") in events
        saved = json.loads(state_path.read_text())
        assert saved["capacity_observation_errors"] == 2
        assert saved["stage_started_at"] == 100
        assert saved["stage_gap_started_at"] == 200
        assert not any("OBSERVATION_RESUMED" in msg for kind, msg in events if kind == "log")


def test_resume_refuses_dirty_held_and_keeps_latch():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        state_dir = root / "state"
        state_dir.mkdir(mode=0o700)
        plan_path = root / "plan.json"
        restore.atomic(plan_path, (json.dumps(plan()) + "\n").encode(), 0o600)
        plan_sha = hashlib.sha256(plan_path.read_bytes()).hexdigest()
        state_path = state_dir / "state.json"
        s = state()
        s.update({"status": "stopped", "stage": 2, "stop_reason": "held_quarantine_anomaly",
                  "stopped_at": 990, "approved_plan_sha256": plan_sha,
                  "approved_held": 7, "approved_held_count": 7,
                  "quarantine_sha256": "a" * 64})
        restore.atomic_json(state_path, s, 0o600)
        cap_status = root / "cap-status.json"
        cap_config = root / "cap-config.json"
        latch = root / "STOP"
        cap = {"level": "STOP", "gate": "closed", "reasons": ["operator_review"],
               "latched": True, "sampled_at": 1000, "held": 8, "held_approved": 7,
               "held_new": 1, "held_quarantine_ok": True, "archive_failures": 0,
               "held_quarantine_sha256": "a" * 64}
        restore.atomic_json(cap_status, cap, 0o600)
        restore.atomic_json(cap_config, {"mode": "closed"}, 0o600)
        restore.atomic(latch, b'{"time": 1}', 0o600)
        with patch.object(restore, "STATE_DIR", state_dir), \
                patch.object(restore, "STATE_PATH", state_path), \
                patch.object(restore, "CAP_STATUS", cap_status), \
                patch.object(restore, "CAP_CONFIG", cap_config), \
                patch.object(restore, "CAP_LATCH", latch), \
                patch.object(restore, "collect_outbox_observation", return_value={"held": 7, "enabled_feeds": []}), \
                patch.object(restore, "read_budget", return_value={"ok": True, "ratio": 0.1}):
            restore._write_watch_heartbeat("test-session")
            with pytest.raises(ValueError, match="quarantine not clean"):
                restore.resume_restore(plan(), now=1000, plan_path=plan_path)
        assert latch.exists()
        assert json.loads(cap_config.read_text())["mode"] == "closed"


def test_resume_restarts_stage_window_and_preserves_history():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        state_dir = root / "state"
        state_dir.mkdir(mode=0o700)
        plan_path = root / "plan.json"
        restore.atomic(plan_path, (json.dumps(plan()) + "\n").encode(), 0o600)
        plan_sha = hashlib.sha256(plan_path.read_bytes()).hexdigest()
        state_path = state_dir / "state.json"
        s = state()
        s.update({"status": "stopped", "stage": 2, "enabled_feeds": [101, 102, 103],
                  "history": [{"stage": 1}], "stop_reason": "held_quarantine_anomaly",
                  "stopped_at": 990, "stage_started_at": 900, "stage_samples": 61,
                  "samples": 535, "approved_plan_sha256": plan_sha,
                  "approved_held": 7, "approved_held_count": 7,
                  "quarantine_sha256": "a" * 64, "stages_plan": plan()["stages"]})
        restore.atomic_json(state_path, s, 0o600)
        cap_status = root / "cap-status.json"
        cap_config = root / "cap-config.json"
        cap_gate = root / "gate"
        latch = root / "STOP"
        cap = {"level": "STOP", "gate": "closed", "reasons": ["operator_review"],
               "latched": True, "sampled_at": 1000, "held": 7, "held_approved": 7,
               "held_new": 0, "held_quarantine_ok": True, "archive_failures": 0,
               "held_quarantine_sha256": "a" * 64}
        restore.atomic_json(cap_status, cap, 0o600)
        restore.atomic_json(cap_config, {"mode": "closed"}, 0o600)
        restore.atomic(latch, b'{"time": 1}', 0o600)
        calls = []
        enabled = {"ids": []}
        def outbox():
            return {"held": 7, "enabled_feeds": list(enabled["ids"]), "states": {},
                    "pending_inflight": 0, "max_active_attempts": 0}
        def feeds(ids, allowed):
            calls.append(("feeds", list(ids)))
            enabled["ids"] = sorted(ids)
            return enabled["ids"]
        def wait_gate(timeout):
            calls.append(("wait",))
            cap_open = {**cap, "level": "OK", "gate": "open", "latched": False,
                        "reasons": [], "sampled_at": 1000}
            restore.atomic_json(cap_status, cap_open, 0o600)
            restore.atomic(cap_gate, b"v1 1000 open\n", 0o644)
            return cap_open
        def sender_inspect(args, **kwargs):
            if args[0] == "ps":
                return "a" * 64 + "\n"
            return json.dumps([{
                "Id": "a" * 64, "Name": "/miniflux-miniflux-1",
                "State": {"Running": True, "Status": "running"},
                "Config": {"Env": ["WEBHOOK_OUTBOX_CAPACITY_GATE=/run/ai-filter-capacity/gate"],
                           "Labels": {"com.docker.compose.project": "miniflux",
                                      "com.docker.compose.service": "miniflux",
                                      "com.docker.compose.container-number": "1",
                                      "com.docker.compose.oneoff": "False"}},
                "Mounts": [{"Type": "bind", "Source": str(root),
                            "Destination": "/run/ai-filter-capacity", "RW": False}]}])
        with patch.object(restore, "STATE_DIR", state_dir), \
                patch.object(restore, "STATE_PATH", state_path), \
                patch.object(restore, "CAP_STATUS", cap_status), \
                patch.object(restore, "CAP_CONFIG", cap_config), \
                patch.object(restore, "CAP_LATCH", latch), \
                patch.object(restore, "CAP_GATE", cap_gate), \
                patch.object(restore.time, "time", return_value=1000), \
                patch.object(restore, "collect_outbox_observation", side_effect=outbox), \
                patch.object(restore, "read_budget", return_value={"ok": True, "ratio": 0.1}), \
                patch.object(restore, "activate_scheduler", side_effect=lambda st: calls.append(("scheduler", st["stage"]))), \
                patch.object(restore, "docker_output", side_effect=sender_inspect), \
                patch.object(restore, "wait_gate_open", side_effect=wait_gate), \
                patch.object(restore, "set_feeds", side_effect=feeds), \
                patch.object(restore, "log", side_effect=lambda msg: calls.append(("log", msg))):
            restore._write_watch_heartbeat("test-session")
            result = restore.resume_restore(plan(), now=1000, plan_path=plan_path)
        assert not latch.exists()
        assert json.loads(cap_config.read_text())["mode"] == "open"
        assert calls[0] == ("scheduler", 2)
        assert calls[1] == ("wait",)
        assert ("feeds", [101, 102, 103]) in calls
        assert any(kind == "log" and msg.startswith("STAGE_RESUME stage=2") for kind, *rest in calls for msg in rest)
        assert result["status"] == "observing" and result["stage"] == 2
        assert result["enabled_feeds"] == [101, 102, 103]
        assert result["stage_started_at"] == 1000 and result["stage_samples"] == 0
        assert result["history"] == [{"stage": 1}]
        assert result["samples"] == 535
        assert len(result["resumes"]) == 1
        resumed = result["resumes"][0]
        assert resumed["stop_reason"] == "held_quarantine_anomaly"
        assert resumed["previous_stage_started_at"] == 900
        assert resumed["previous_samples"] == 535
        assert result["capacity_observation_errors"] == 0
        assert result["stage_gap_started_at"] is None
        assert result["last_check_at"] == 1000 and result["last_log_check_at"] == 999
        backup = Path(result["resume_latch_backup"])
        assert backup.read_bytes() == b'{"time": 1}'
        assert result["resume_latch_sha256"] == hashlib.sha256(b'{"time": 1}').hexdigest()
        assert json.loads(state_path.read_text())["status"] == "observing"


def test_read_budget_exact_daily_cap_is_normal_quota_pause(tmp_path):
    db = tmp_path / "cache.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE llm_daily_budget (day INTEGER PRIMARY KEY, calls INTEGER NOT NULL, "
                "tokens INTEGER NOT NULL, cost REAL NOT NULL, limit_dimensions TEXT)")
    day = 864000
    con.execute("INSERT INTO llm_daily_budget VALUES(?,?,?,?,?)",
                (day, 1000, 1000000, 0.0, "calls,tokens"))
    con.commit()
    con.close()
    for calls, tokens in ((1000, 1000000), (1000, 500000), (500, 1000000)):
        con = sqlite3.connect(db)
        con.execute("UPDATE llm_daily_budget SET calls=?,tokens=? WHERE day=?",
                    (calls, tokens, day))
        con.commit()
        con.close()
        with patch.object(restore, "CACHE_DB", db):
            budget = restore.read_budget(day + 10, restore.DEFAULT_LIMITS)
        assert budget["within_limits"] is True
        assert budget["ok"] is False
        assert budget["ratio"] == 1.0
        s = state()
        m = metric()
        m["budget"] = budget
        assert restore.update_observation(plan(), s, m, 110) is None
        assert s["stage_peaks"]["budget_ratio"] == 1.0


def test_read_budget_over_limit_is_anomaly(tmp_path):
    db = tmp_path / "cache.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE llm_daily_budget (day INTEGER PRIMARY KEY, calls INTEGER NOT NULL, "
                "tokens INTEGER NOT NULL, cost REAL NOT NULL, limit_dimensions TEXT)")
    day = 864000
    con.execute("INSERT INTO llm_daily_budget VALUES(?,?,?,?,?)",
                (day, 999, 1000001, 0.0, "calls,tokens"))
    con.commit()
    con.close()
    with patch.object(restore, "CACHE_DB", db):
        budget = restore.read_budget(day + 10, restore.DEFAULT_LIMITS)
    assert budget["within_limits"] is False
    m = metric()
    m["budget"] = budget
    assert restore.update_observation(plan(), state(), m, 110) == "budget_anomaly"


def test_read_budget_malformed_or_dimension_drift_is_observation_error(tmp_path):
    db = tmp_path / "cache.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE llm_daily_budget (day INTEGER PRIMARY KEY, calls INTEGER NOT NULL, "
                "tokens INTEGER NOT NULL, cost REAL NOT NULL, limit_dimensions TEXT)")
    day = 864000
    con.execute("INSERT INTO llm_daily_budget VALUES(?,?,?,?,?)",
                (day, 10, 100, 0.0, "calls"))
    con.commit()
    con.close()
    with patch.object(restore, "CACHE_DB", db), pytest.raises(restore.ObservationError,
                                                              match="budget_invalid"):
        restore.read_budget(day + 10, restore.DEFAULT_LIMITS)


def test_missing_budget_row_and_start_remain_fail_closed(tmp_path):
    db = tmp_path / "cache.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE llm_daily_budget (day INTEGER PRIMARY KEY, calls INTEGER NOT NULL, "
                "tokens INTEGER NOT NULL, cost REAL NOT NULL, limit_dimensions TEXT)")
    con.commit()
    con.close()
    with patch.object(restore, "CACHE_DB", db):
        budget = restore.read_budget(864010, restore.DEFAULT_LIMITS)
    assert budget["row_present"] is False
    assert budget["within_limits"] is True and budget["ok"] is True

    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        latch = root / "STOP"
        latch.write_bytes(b"{}")
        cap_status = root / "cap-status.json"
        restore.atomic_json(cap_status, {"held_quarantine_ok": True, "held_new": 0,
                                         "level": "OK", "archive_failures": 0,
                                         "held_approved": 7}, 0o600)
        with patch.object(restore, "STATE_DIR", root), \
                patch.object(restore, "STATE_PATH", root / "state.json"), \
                patch.object(restore, "CAP_STATUS", cap_status), \
                patch.object(restore, "CAP_LATCH", latch), \
                patch.object(restore, "collect_outbox_observation",
                             return_value={"held": 7, "enabled_feeds": []}), \
                patch.object(restore, "read_budget",
                             return_value={"ok": False, "within_limits": True, "ratio": 1.0}):
            # Exact-cap headroom rejection still prevents explicit start/resume.
            with pytest.raises(ValueError, match="daily model budget"):
                restore.start_restore(plan(), now=1000, state_dir=root)


def test_watch_budget_observation_error_aborts_immediately():
    with tempfile.TemporaryDirectory() as d:
        state_path = Path(d) / "state.json"
        s = state()
        restore.atomic_json(state_path, s, 0o600)
        events = []

        def fake_abort(st, reason, n, m=None):
            events.append(reason)
            st["status"] = "stopped"
            restore.atomic_json(state_path, st, 0o600)
            return True

        times = iter([100])
        with patch.object(restore, "STATE_DIR", Path(d)), \
                patch.object(restore, "STATE_PATH", state_path), \
                patch.object(restore, "collect_metrics",
                             side_effect=restore.ObservationError("budget_invalid")), \
                patch.object(restore, "abort", side_effect=fake_abort), \
                patch.object(restore, "log", side_effect=lambda msg: None), \
                patch.object(restore.time, "sleep", return_value=None):
            with pytest.raises(StopIteration):
                restore.watch(plan(), poll_seconds=0, now_fn=lambda: next(times))
        assert events == ["budget_anomaly"]
        assert json.loads(state_path.read_text())["status"] == "stopped"
