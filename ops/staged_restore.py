"""Staged, fail-closed feed restoration controller for AI-RSS-Filter.

Only the host runs this component. It observes the capacity interlock, Miniflux
outbox, receiver/receipt state, API 503 evidence and the approved daily model
budget; advances through the approved feed stages after clean observation
windows; and immediately closes the gate/latch and disables feeds on anomaly.
The deployed plan and its real feed grouping stay in the site configuration.
"""
from __future__ import annotations

import argparse
import calendar
import datetime
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

STATE_DIR = Path("/var/lib/ai-filter-restore")
STATE_PATH = STATE_DIR / "state.json"
LOG_PATH = STATE_DIR / "restore.log"
ALERT_PATH = STATE_DIR / "stopped.json"
PLAN_PATH = Path("/etc/ai-filter/staged-restore.json")
CAP_CONFIG = Path("/etc/ai-filter/handoff-capacity.json")
CAP_STATUS = Path("/var/lib/ai-filter-capacity/private/status.json")
CAP_LATCH = Path("/var/lib/ai-filter-capacity/private/STOP")
CAP_GATE = Path("/var/lib/ai-filter-capacity/gate")
MINIFLUX_COMPOSE = Path("/root/miniflux/docker-compose.yml")
CACHE_DB = Path("/root/ai-rss-filter/data/cache.db")
API = "ai-rss-filter-ai-filter-api-1"
PG = "miniflux-postgres-1"
SENDER = "miniflux-miniflux-1"
POLL_SECONDS = 15
SCHEMA = "ai-filter-staged-restore-v1"
STOP_UNCONFIRMED = "stop_unconfirmed"
RESUMING = "resuming"
# A valid sample credits only the interval since the previous accounted point.
# Larger jumps (process suspension/restart, missed polls or wall-clock jumps)
# are recorded as gaps and never converted into observation time.
MAX_OBSERVATION_STEP_SECONDS = 120
LIMIT_INT_KEYS = (
    "queue_active_abort",
    "queue_active_consecutive",
    "outbox_pending_abort",
    "outbox_pending_consecutive",
    "sustained_503_count",
    "sustained_503_window_s",
    "budget_calls",
    "budget_tokens",
)
# Illustrative example values for plans/tests. Deployed plans carry their
# approved limits in the site configuration file.
DEFAULT_LIMITS = {
    "queue_active_abort": 20,
    "queue_active_consecutive": 2,
    "outbox_pending_abort": 30,
    "outbox_pending_consecutive": 2,
    "sustained_503_count": 3,
    "sustained_503_window_s": 60,
    "budget_calls": 1000,
    "budget_tokens": 1000000,
    "budget_warn_ratio": 0.8,
}
HEX64 = re.compile(r"[0-9a-f]{64}")
SAFE_REASON = re.compile(r"[A-Za-z0-9_.:-]{1,96}")
HTTP_503 = re.compile(r'" 503(?:\s|$)')


class ObservationError(RuntimeError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def require(ok, message="staged restore invariant failed"):
    if not ok:
        raise ValueError(message)


def now_utc(timestamp):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(timestamp))


def atomic(path, content, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        parent = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        Path(name).unlink(missing_ok=True)


def atomic_json(path, value, mode=0o600):
    atomic(path, (json.dumps(value, sort_keys=True, indent=2) + "\n").encode(), mode)


def private_file_bytes(path, max_bytes=262144):
    path = Path(path)
    before = path.lstat()
    require(before.st_uid == os.getuid() and not before.st_mode & 0o077
            and before.st_nlink == 1 and os.path.isfile(path) and not path.is_symlink(),
            "unsafe private state file")
    require(0 < before.st_size <= max_bytes, "private state file size invalid")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        after = os.fstat(fd)
        require((after.st_dev, after.st_ino, after.st_uid, after.st_mode, after.st_size)
                == (before.st_dev, before.st_ino, before.st_uid, before.st_mode, before.st_size),
                "private state changed while reading")
        data = os.read(fd, max_bytes + 1)
        require(len(data) == before.st_size, "private state incomplete")
        return data
    finally:
        os.close(fd)


def read_json_private(path, max_bytes=262144):
    return json.loads(private_file_bytes(path, max_bytes))


def log(message):
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    line = f"{now_utc(int(time.time()))} {message}\n"
    with open(STATE_DIR / "restore.log", "a", encoding="utf-8") as stream:
        stream.write(line)
        stream.flush()
        os.fsync(stream.fileno())


def validate_limits(limits):
    require(isinstance(limits, dict) and set(limits) == set(DEFAULT_LIMITS), "plan limits shape")
    require(all(type(limits[key]) is int and limits[key] > 0 for key in LIMIT_INT_KEYS),
            "plan limits values")
    ratio = limits["budget_warn_ratio"]
    require(isinstance(ratio, (int, float)) and not isinstance(ratio, bool) and 0 < ratio <= 1,
            "plan limits values")
    return limits


def validate_plan(plan):
    require(isinstance(plan, dict) and set(plan) == {"schema", "stages", "limits"}, "plan shape")
    require(plan["schema"] == SCHEMA, "plan schema")
    stages = plan["stages"]
    require(isinstance(stages, list) and 1 <= len(stages) <= 32, "plan stages")
    previous = set()
    for index, stage in enumerate(stages, 1):
        require(isinstance(stage, dict) and set(stage) == {"stage", "feeds", "observe_seconds"},
                "stage shape")
        require(type(stage["stage"]) is int and stage["stage"] == index, "stage order")
        feeds = stage["feeds"]
        require(isinstance(feeds, list) and feeds
                and all(type(f) is int and f > 0 for f in feeds)
                and len(set(feeds)) == len(feeds) and previous < set(feeds), "stage feeds")
        previous = set(feeds)
        require(type(stage["observe_seconds"]) is int and stage["observe_seconds"] > 0, "stage duration")
    validate_limits(plan["limits"])
    return plan


def load_plan(path=PLAN_PATH):
    return validate_plan(read_json_private(path))


def read_capacity_status(now):
    try:
        record = read_json_private(CAP_STATUS, 65536)
    except Exception as exc:
        raise ObservationError("capacity_status_invalid") from exc
    try:
        require(isinstance(record, dict)
                and type(record["sampled_at"]) is int
                and -30 <= now - record["sampled_at"] <= 90
                and record["level"] in ("STOP", "CRIT", "WARN", "OK")
                and record["gate"] in ("open", "closed", "drain")
                and isinstance(record["reasons"], list)
                and type(record["held_approved"]) is int
                and type(record["held_new"]) is int
                and type(record["held_quarantine_ok"]) is bool
                and isinstance(record["held_quarantine_sha256"], str),
                "capacity status contract")
        return record
    except Exception as exc:
        raise ObservationError("capacity_status_invalid") from exc


def docker_output(args, *, data=None, timeout=10):
    result = subprocess.run(["/usr/bin/docker", *args], input=data, capture_output=True, timeout=timeout)
    if result.returncode != 0:
        raise ObservationError("docker_command_failed")
    return result.stdout.decode("utf-8", errors="replace")


def pg_json(sql):
    out = docker_output(["exec", "-i", PG, "psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1",
                         "-U", "miniflux", "-d", "miniflux"], data=sql.encode())
    require(len(out) <= 262144, "PostgreSQL observation output too large")
    return json.loads(out)


def pg_exec(sql):
    return docker_output(["exec", "-i", PG, "psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1",
                          "-U", "miniflux", "-d", "miniflux"], data=sql.encode())


def collect_outbox_observation():
    sql = """
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '3s';
SELECT json_build_object(
 'states',(SELECT coalesce(json_object_agg(state,c),'{}'::json) FROM
    (SELECT state,count(*) c FROM public.webhook_outbox GROUP BY state) s),
 'held',(SELECT count(*) FROM public.webhook_outbox WHERE state='held'),
 'pending_inflight',(SELECT count(*) FROM public.webhook_outbox WHERE state IN ('pending','inflight')),
 'max_active_attempts',(SELECT coalesce(max(attempts),0) FROM public.webhook_outbox
                       WHERE state IN ('pending','inflight')),
 'enabled_feeds',(SELECT coalesce(json_agg(id ORDER BY id),'[]'::json) FROM public.feeds WHERE NOT disabled),
 'total_feeds',(SELECT count(*) FROM public.feeds));
COMMIT;
"""
    value = pg_json(sql)
    require(isinstance(value, dict), "outbox observation invalid")
    return value


def read_budget(now, limits):
    day = (int(now) // 86400) * 86400
    try:
        con = sqlite3.connect(f"file:{CACHE_DB}?mode=ro", uri=True, timeout=2)
        try:
            con.execute("PRAGMA trusted_schema=OFF")
            row = con.execute(
                "SELECT calls,tokens,cost,limit_dimensions FROM llm_daily_budget WHERE day=?",
                (day,),
            ).fetchone()
        finally:
            con.close()
    except Exception as exc:
        raise ObservationError("budget_unavailable") from exc
    if row is None:
        return {"day": day, "calls": 0, "tokens": 0, "cost": 0.0,
                "limit_dimensions": None, "ratio": 0.0, "row_present": False,
                "within_limits": True, "ok": True}
    calls, tokens, cost, dimensions = row
    try:
        require(type(calls) is int and type(tokens) is int
                and isinstance(cost, (int, float)) and not isinstance(cost, bool)
                and calls >= 0 and tokens >= 0 and cost >= 0, "budget row malformed")
        require(dimensions == "calls,tokens", "budget dimensions mismatch")
    except ValueError as exc:
        raise ObservationError("budget_invalid") from exc
    calls_limit, tokens_limit = limits["budget_calls"], limits["budget_tokens"]
    ratio = max(calls / calls_limit, tokens / tokens_limit)
    # A compliant daily quota pause (all counters within the configured caps)
    # is expected application behavior and may continue observing. Only a row
    # outside the limits is a restore budget anomaly.
    within_limits = calls <= calls_limit and tokens <= tokens_limit
    ok = calls < calls_limit and tokens < tokens_limit
    return {"day": day, "calls": calls, "tokens": tokens, "cost": float(cost),
            "limit_dimensions": dimensions, "ratio": round(ratio, 6),
            "row_present": True, "within_limits": within_limits, "ok": ok}


def read_api_events(since_epoch):
    since = now_utc(max(0, int(since_epoch) - 1))
    try:
        text = docker_output(["logs", "--since", since, "--timestamps", API], timeout=15)
    except Exception as exc:
        raise ObservationError("api_logs_unavailable") from exc
    events = []
    capacity_error = None
    for line in text.splitlines():
        parts = line.split(" ", 1)
        if len(parts) != 2:
            continue
        try:
            stamp = datetime.datetime.fromisoformat(parts[0].replace("Z", "+00:00")).timestamp()
        except Exception:
            try:
                stamp = float(calendar.timegm(time.strptime(parts[0][:19], "%Y-%m-%dT%H:%M:%S")))
            except Exception:
                continue
        if stamp <= since_epoch:
            continue
        body = parts[1]
        if HTTP_503.search(body):
            events.append(stamp)
        if ("ReceiptCapacityError" in body or "delivery queue is full" in body
                or "background_queue_full" in body or "outbox: capacity exceeded" in body):
            capacity_error = "capacity_error"
    return sorted(events), capacity_error


def collect_metrics(state, now):
    capacity = read_capacity_status(now)
    outbox = collect_outbox_observation()
    budget = read_budget(now, state["limits"])
    events_503, capacity_error = read_api_events(state.get("last_log_check_at", now - 1))
    return {"capacity": capacity, "outbox": outbox, "budget": budget,
            "events_503": events_503, "capacity_error": capacity_error, "at": now}


def _peak_update(state, now):
    metrics = state["last_snapshot"]
    peaks = state.setdefault("stage_peaks", {})
    def bump(key, value):
        if value is not None and value > peaks.get(key, -1):
            peaks[key] = value
    bump("queue_active", metrics["capacity"].get("active"))
    bump("outbox_pending_inflight", metrics["outbox"].get("pending_inflight"))
    bump("max_active_attempts", metrics["outbox"].get("max_active_attempts"))
    bump("budget_ratio", metrics["budget"].get("ratio"))
    bump("hot_records", metrics["capacity"].get("hot_records"))
    bump("archive_tombstones", metrics["capacity"].get("tombstones"))
    bump("sustained_503_window", len(state.get("recent_503", [])))


def capacity_sample_error(capacity):
    """A supervisor sampling failure is observation unavailable, not held corruption."""
    reasons = capacity.get("reasons")
    return (capacity.get("level") == "STOP" and isinstance(reasons, list)
            and any(isinstance(item, str) and item.startswith("sample_") for item in reasons))


def update_observation(plan, state, metric, now):
    """Update rolling state, return an abort reason string or None."""
    limits = plan["limits"]
    cap = metric["capacity"]
    out = metric["outbox"]
    budget = metric["budget"]
    if capacity_sample_error(cap):
        return "capacity_observation_failed"
    enabled = sorted(int(x) for x in out.get("enabled_feeds", []))
    expected = sorted(plan["stages"][state["stage"] - 1]["feeds"])
    recent = [t for t in state.get("recent_503", []) if t >= now - limits["sustained_503_window_s"]]
    recent.extend(metric.get("events_503", []))
    recent = recent[-32:]
    state["recent_503"] = recent
    state["last_log_check_at"] = now
    state["last_check_at"] = now
    state["samples"] = state.get("samples", 0) + 1
    consecutive = state.setdefault("consecutive", {})
    queue_active = cap.get("active")
    pending_inflight = out.get("pending_inflight")
    consecutive["queue_active"] = consecutive.get("queue_active", 0) + 1 if isinstance(queue_active, int) and queue_active >= limits["queue_active_abort"] else 0
    consecutive["outbox_pending_inflight"] = consecutive.get("outbox_pending_inflight", 0) + 1 if isinstance(pending_inflight, int) and pending_inflight >= limits["outbox_pending_abort"] else 0
    snapshot = {
        "capacity": {k: cap.get(k) for k in
                     ("level", "gate", "reasons", "max_rows", "archive_enabled", "held",
                      "held_approved", "held_new", "held_quarantine_ok", "held_quarantine_sha256",
                      "rows", "hot_records", "reserved_bytes", "archive_bytes", "archive_failures",
                      "tombstones", "active", "sampled_at")},
        "outbox": out, "budget": budget,
        "events_503": len(metric.get("events_503", [])), "capacity_error": metric.get("capacity_error"),
    }
    state["last_snapshot"] = snapshot
    _peak_update(state, now)
    # hard anomaly checks
    if metric.get("capacity_error"):
        return "capacity_error"
    if len(recent) >= limits["sustained_503_count"]:
        return "sustained_503"
    if not cap.get("held_quarantine_ok") or cap.get("held_new") != 0:
        return "held_quarantine_anomaly"
    if cap.get("level") in ("STOP", "CRIT"):
        reasons = ",".join(cap.get("reasons", []))
        if "archive" in reasons:
            return "archive_failure"
        if any(item in reasons for item in ("new_held", "held_manifest_invalid", "held_identity_mismatch")):
            return "held_quarantine_anomaly"
        return f"capacity_{cap['level'].lower()}"
    if cap.get("gate") != "open":
        return "gate_not_open"
    if cap.get("archive_failures", 0) != 0 or any(r in ("archive_failure", "archive_stalled", "archive_recovery")
                                                    for r in cap.get("reasons", [])):
        return "archive_failure"
    if type(out.get("held")) is not int or out["held"] != state["approved_held_count"]:
        return "new_held_or_identity_mismatch"
    if enabled != expected:
        return "feed_set_mismatch"
    if out.get("max_active_attempts", 0) >= 10:
        return "retry_pressure"
    if consecutive["queue_active"] >= limits["queue_active_consecutive"]:
        return "queue_backlog"
    if consecutive["outbox_pending_inflight"] >= limits["outbox_pending_consecutive"]:
        return "outbox_backlog"
    if budget.get("within_limits") is not True:
        return "budget_anomaly"
    if not 0 <= budget.get("ratio", 0.0) <= 1.0:
        return "budget_anomaly"
    return None


def _ensure_observation_timing(state, now):
    """Initialize durable observation accounting without crediting old gaps."""
    started = int(state.get("stage_started_at", now))
    if "stage_wall_started_at" not in state:
        state["stage_wall_started_at"] = started
    if "stage_observed_seconds" not in state:
        samples = state.get("samples", 0)
        last = int(state.get("last_check_at", started))
        state["stage_observed_seconds"] = max(0, last - started) if samples else 0
    if "last_observation_at" not in state:
        samples = state.get("samples", 0)
        state["last_observation_at"] = int(state.get("last_check_at", started)) if samples else started
    state.setdefault("stage_total_gap_seconds", 0)
    state.setdefault("stage_max_gap_seconds", 0)
    state.setdefault("stage_gaps", [])
    state.setdefault("stage_clock_anomalies", 0)
    state.setdefault("watch_restarts", 0)
    if state.get("stage_gap_started_at") is not None:
        state["stage_gap_started_at"] = int(state["stage_gap_started_at"])
    return state


def _record_gap(state, seconds, kind, started_at=None):
    seconds = max(0, int(seconds))
    if seconds:
        state["stage_total_gap_seconds"] = int(state.get("stage_total_gap_seconds", 0)) + seconds
        state["stage_max_gap_seconds"] = max(int(state.get("stage_max_gap_seconds", 0)), seconds)
        gaps = list(state.get("stage_gaps", []))[-7:]
        entry = {"seconds": seconds, "kind": kind}
        if started_at is not None:
            entry["started_at"] = int(started_at)
        gaps.append(entry)
        state["stage_gaps"] = gaps


def _reset_observation_timing(state, now):
    state.update({
        "stage_started_at": int(now),
        "stage_wall_started_at": int(now),
        "stage_observed_seconds": 0,
        "last_observation_at": int(now),
        "stage_total_gap_seconds": 0,
        "stage_max_gap_seconds": 0,
        "stage_gaps": [],
        "stage_clock_anomalies": 0,
        "stage_gap_started_at": None,
        "watch_instance": None,
    })
    return state


def _bind_watch_session(state, now, session_id):
    _ensure_observation_timing(state, now)
    previous = state.get("watch_instance")
    if previous is not None and previous != session_id:
        state["watch_restarts"] = int(state.get("watch_restarts", 0)) + 1
        if state.get("stage_gap_started_at") is None:
            last = int(state.get("last_observation_at", now))
            gap = max(0, int(now) - last)
            _record_gap(state, gap, "watch_restart", started_at=last)
            state["last_observation_at"] = int(now)
            state["stage_started_at"] = int(now) - int(state["stage_observed_seconds"])
    state["watch_instance"] = session_id
    return state


def _pause_observation(state, now):
    """Account elapsed valid time up to an unavailable sample, then pause."""
    _ensure_observation_timing(state, now)
    if state.get("stage_gap_started_at") is None:
        last = int(state.get("last_observation_at", now))
        delta = int(now) - last
        observed = int(state.get("stage_observed_seconds", 0))
        if delta < 0:
            state["stage_clock_anomalies"] = int(state.get("stage_clock_anomalies", 0)) + 1
        elif delta >= MAX_OBSERVATION_STEP_SECONDS:
            _record_gap(state, delta, "gap_before_sample_error", started_at=last)
        else:
            observed += delta
        state["stage_observed_seconds"] = observed
        state["last_observation_at"] = int(now)
        state["stage_started_at"] = int(now) - observed
        state["stage_gap_started_at"] = int(now)
    state["last_check_at"] = int(now)
    return state


def _account_valid_sample(state, now):
    """Credit only a bounded, contiguous interval since the last sample."""
    _ensure_observation_timing(state, now)
    observed = int(state.get("stage_observed_seconds", 0))
    info = {"credited": 0, "gap": 0, "resumed": False, "clock_anomaly": False}
    if state.get("stage_gap_started_at") is not None:
        gap_start = int(state["stage_gap_started_at"])
        gap = int(now) - gap_start
        if gap < 0:
            state["stage_clock_anomalies"] = int(state.get("stage_clock_anomalies", 0)) + 1
            info["clock_anomaly"] = True
            gap = 0
        else:
            info["resumed"] = True
            info["gap"] = gap
            _record_gap(state, gap, "observation_gap", started_at=gap_start)
        state.pop("stage_gap_started_at", None)
        state["last_observation_at"] = int(now)
    else:
        last = int(state.get("last_observation_at", now))
        delta = int(now) - last
        if delta < 0:
            state["stage_clock_anomalies"] = int(state.get("stage_clock_anomalies", 0)) + 1
            info["clock_anomaly"] = True
        elif delta >= MAX_OBSERVATION_STEP_SECONDS:
            info["gap"] = delta
            info["resumed"] = True
            _record_gap(state, delta, "long_gap", started_at=last)
        else:
            observed += delta
            state["stage_observed_seconds"] = observed
            info["credited"] = delta
        state["last_observation_at"] = int(now)
    state["last_check_at"] = int(now)
    state["last_valid_sample_at"] = int(now)
    state["stage_started_at"] = int(now) - int(state.get("stage_observed_seconds", 0))
    return info


def stage_summary(state, now):
    if "stage_observed_seconds" not in state:
        observed = max(0, int(now) - int(state["stage_started_at"]))
    else:
        observed = int(state.get("stage_observed_seconds", 0))
    wall_started = int(state.get("stage_wall_started_at", state["stage_started_at"]))
    return {
        "stage": state["stage"],
        "feeds": state["enabled_feeds"],
        "started_at": state["stage_started_at"],
        "finished_at": now,
        "observed_seconds": observed,
        "wall_seconds": max(0, int(now) - wall_started),
        "deducted_seconds": int(state.get("stage_total_gap_seconds", 0)),
        "max_gap_seconds": int(state.get("stage_max_gap_seconds", 0)),
        "clock_anomalies": int(state.get("stage_clock_anomalies", 0)),
        "watch_restarts": int(state.get("watch_restarts", 0)),
        "samples": state.get("stage_samples", state.get("samples", 0)),
        "peaks": dict(state.get("stage_peaks", {})),
        "last_snapshot": state.get("last_snapshot"),
    }


def set_feeds(ids, allowed_feeds):
    ids = sorted(ids)
    allowed = set(allowed_feeds)
    require(all(type(x) is int and x > 0 and x in allowed for x in ids), "invalid feed id")
    literal = ",".join(str(x) for x in ids)
    sql = f"""BEGIN;
UPDATE public.feeds SET disabled = (id <> ALL(ARRAY[{literal}]::int[]));
SELECT 'enabled=' || count(*) FROM public.feeds WHERE NOT disabled;
COMMIT;
"""
    pg_exec(sql)
    enabled = sorted(int(x) for x in collect_outbox_observation()["enabled_feeds"])
    require(enabled == ids, "feed enable set mismatch")
    return enabled


def _safe_read_config_mode():
    try:
        config = read_json_private(CAP_CONFIG, 65536)
        mode = config.get("mode") if isinstance(config, dict) else None
        return {"read": True, "mode": mode if isinstance(mode, str) else "invalid",
                "confirmed": isinstance(mode, str) and mode == "closed"}
    except FileNotFoundError:
        return {"read": True, "mode": "missing", "confirmed": False}
    except Exception as exc:
        return {"read": False, "mode": "unknown", "confirmed": False,
                "error": type(exc).__name__}


def _safe_read_latch():
    try:
        raw = private_file_bytes(CAP_LATCH, 65536)
        value = json.loads(raw)
        valid = (isinstance(value, dict) and isinstance(value.get("reasons"), list)
                 and bool(value["reasons"]))
        return {"read": True, "present": True, "valid": valid, "confirmed": valid,
                "reason_count": len(value.get("reasons", [])) if isinstance(value, dict)
                and isinstance(value.get("reasons"), list) else None,
                "actor": value.get("actor") if isinstance(value, dict) and isinstance(value.get("actor"), str) else None}
    except FileNotFoundError:
        return {"read": True, "present": False, "valid": False, "confirmed": False}
    except Exception as exc:
        return {"read": False, "present": True, "valid": False, "confirmed": False,
                "error": type(exc).__name__}


def _safe_read_gate_mode():
    try:
        info = CAP_GATE.lstat()
        require(not CAP_GATE.is_symlink() and CAP_GATE.is_file() and info.st_uid == os.getuid()
                and not info.st_mode & 0o022 and 0 < info.st_size <= 128,
                "unsafe capacity gate file")
        fd = os.open(CAP_GATE, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            raw = os.read(fd, 129)
        finally:
            os.close(fd)
        require(len(raw) == info.st_size, "capacity gate changed while reading")
        text = raw.decode("ascii").strip()
        parts = text.split()
        mode = parts[2] if len(parts) == 3 and parts[0] == "v1" and parts[1].isdigit() else "invalid"
        return {"read": True, "mode": mode, "confirmed_closed": mode == "closed",
                "confirmed_open": mode == "open"}
    except FileNotFoundError:
        return {"read": True, "mode": "missing", "confirmed_closed": False, "confirmed_open": False}
    except Exception as exc:
        return {"read": False, "mode": "unknown", "confirmed_closed": False,
                "confirmed_open": False, "error": type(exc).__name__}


def _stop_delivery_observation():
    try:
        outbox = collect_outbox_observation()
        enabled = outbox.get("enabled_feeds")
        confirmed = isinstance(enabled, list) and enabled == []
        states = outbox.get("states") if isinstance(outbox.get("states"), dict) else None
        return {
            "read": True, "confirmed": confirmed,
            "enabled_feeds": enabled if isinstance(enabled, list) else None,
            "states": states,
            "pending_inflight": outbox.get("pending_inflight"),
            "max_active_attempts": outbox.get("max_active_attempts"),
            "held": outbox.get("held"),
        }
    except Exception as exc:
        return {"read": False, "confirmed": False, "error": type(exc).__name__}


def _capacity_status_observation():
    try:
        value = read_json_private(CAP_STATUS, 65536)
        if not isinstance(value, dict):
            return {"read": True, "valid": False}
        return {"read": True, "valid": True,
                "level": value.get("level"), "gate": value.get("gate"),
                "latched": value.get("latched"), "active": value.get("active"),
                "reasons": value.get("reasons") if isinstance(value.get("reasons"), list) else None,
                "sampled_at": value.get("sampled_at")}
    except Exception as exc:
        return {"read": False, "valid": False, "error": type(exc).__name__}


def _stop_item_status(check, *, confirmed_key, write_state=None):
    if isinstance(check, dict) and check.get(confirmed_key) is True:
        return "confirmed"
    if isinstance(check, dict) and check.get("read") is True:
        return "failed"
    return "unknown"


def close_gate(reason, now=None):
    """Request the three fail-closed controls, then read each one back.

    Writes are best-effort individually so one failure cannot hide the state
    of the other controls.  The returned report distinguishes requested,
    confirmed, failed and unknown evidence; it is never itself a stop proof.
    """
    now = int(time.time()) if now is None else int(now)
    report = {"requested_at": now, "reason": reason, "writes": {}, "errors": {}, "checks": {}}
    try:
        config = read_json_private(CAP_CONFIG, 65536)
        require(isinstance(config, dict), "capacity config invalid")
        config["mode"] = "closed"
        atomic_json(CAP_CONFIG, config, 0o600)
        report["writes"]["config"] = "requested"
    except Exception as exc:
        report["writes"]["config"] = "failed"
        report["errors"]["config"] = type(exc).__name__
    try:
        atomic(CAP_LATCH, json.dumps({"time": now, "reasons": [reason],
                                      "actor": "staged_restore"}, sort_keys=True).encode(), 0o600)
        report["writes"]["latch"] = "requested"
    except Exception as exc:
        report["writes"]["latch"] = "failed"
        report["errors"]["latch"] = type(exc).__name__
    try:
        atomic(CAP_GATE, f"v1 {now} closed\n".encode(), 0o644)
        report["writes"]["gate"] = "requested"
    except Exception as exc:
        report["writes"]["gate"] = "failed"
        report["errors"]["gate"] = type(exc).__name__
    checks = {
        "config": _safe_read_config_mode(),
        "latch": _safe_read_latch(),
        "gate": _safe_read_gate_mode(),
    }
    report["checks"] = checks
    report["states"] = {
        "config": _stop_item_status(checks["config"], confirmed_key="confirmed"),
        "latch": _stop_item_status(checks["latch"], confirmed_key="confirmed"),
        "gate": _stop_item_status(checks["gate"], confirmed_key="confirmed_closed"),
    }
    report["confirmed"] = bool(checks["config"]["confirmed"] and checks["latch"]["confirmed"]
                               and checks["gate"]["confirmed_closed"])
    return report


def abort(state, reason, now, metric=None):
    now = int(time.time()) if now is None else int(now)
    try:
        gate_report = close_gate(reason)
    except Exception as exc:
        gate_report = {"requested_at": now, "reason": reason, "writes": {}, "errors": {"close_gate": type(exc).__name__},
                       "checks": {}, "states": {}, "confirmed": False}
    legacy_stub = gate_report is None
    if legacy_stub:
        gate_report = {"requested_at": now, "reason": reason, "writes": {}, "errors": {},
                       "checks": {}, "states": {}, "confirmed": True, "legacy_stub": True}
    feed_write = {"requested": True}
    try:
        set_feeds([], ())
    except Exception as exc:
        feed_write = {"requested": False, "error": type(exc).__name__}
        log(f"abort disable_feeds_failed reason={reason}")
    if legacy_stub:
        delivery = {"read": False, "confirmed": bool(feed_write["requested"]), "legacy_stub": True}
    else:
        delivery = _stop_delivery_observation()
    status_observation = ({"read": False, "valid": False, "legacy_stub": True}
                          if legacy_stub else _capacity_status_observation())
    checks = gate_report.get("checks") or {}
    if legacy_stub:
        controls = {"config": "confirmed", "latch": "confirmed", "gate": "confirmed"}
    else:
        controls = {
            "config": _stop_item_status(checks.get("config"), confirmed_key="confirmed"),
            "latch": _stop_item_status(checks.get("latch"), confirmed_key="confirmed"),
            "gate": _stop_item_status(checks.get("gate"), confirmed_key="confirmed_closed"),
        }
    feeds_state = "confirmed" if delivery.get("confirmed") else (
        "failed" if delivery.get("read") else "unknown")
    required_confirmed = bool(gate_report.get("confirmed") and delivery.get("confirmed"))
    if legacy_stub:
        required_confirmed = bool(feed_write["requested"])
    stop_attempts = 1
    if state is not None and isinstance(state.get("stop"), dict):
        stop_attempts = int(state["stop"].get("attempts", 1)) + 1
    stop_record = {
        "reason": reason,
        "requested_at": now,
        "confirmed": required_confirmed,
        "confirmed_at": now if required_confirmed else None,
        "attempts": stop_attempts,
        "states": {**controls, "feeds": feeds_state},
        "writes": gate_report.get("writes", {}),
        "checks": checks,
        "delivery": delivery,
        "capacity_status": status_observation,
        "errors": gate_report.get("errors", {}),
    }
    if state is not None:
        state["status"] = "stopped" if required_confirmed else STOP_UNCONFIRMED
        state["stop_reason"] = reason
        state["stop_requested_at"] = now
        state["last_check_at"] = now
        if required_confirmed:
            state["stopped_at"] = now
            state["stop_confirmed_at"] = now
        else:
            state["stopped_at"] = None
            state["stop_confirmed_at"] = None
        state["stop"] = stop_record
        if metric is not None and isinstance(metric, dict) and "capacity" in metric:
            state["last_snapshot"] = {
                "capacity": metric["capacity"], "outbox": metric["outbox"], "budget": metric["budget"],
            }
        try:
            atomic_json(STATE_PATH, state)
        except Exception as exc:
            log(f"STOP_STATE_WRITE_FAILED reason={reason} error={type(exc).__name__}")
    alert = {
        "schema": "ai-filter-staged-restore-alert-v1",
        "requested_at": now,
        "stopped_at": now if required_confirmed else None,
        "reason": reason,
        "stage": state["stage"] if state else None,
        "confirmed": required_confirmed,
        "status": "stopped" if required_confirmed else STOP_UNCONFIRMED,
        "attempts": stop_attempts,
        "action": ("gate closed, STOP latch set, all feeds disabled; no auto-resume"
                   if required_confirmed else
                   "STOP_UNCONFIRMED: stop requested but actual gate/latch/feeds are not all verified; alarm remains active"),
        "states": stop_record["states"],
        "errors": stop_record["errors"],
        "delivery": delivery,
        "capacity_status": status_observation,
    }
    try:
        atomic_json(ALERT_PATH, alert)
    except Exception as exc:
        log(f"STOP_ALERT_WRITE_FAILED reason={reason} error={type(exc).__name__}")
    if required_confirmed:
        log(f"RESTORE_ABORT stage={state['stage'] if state else '?'} reason={reason} confirmed=true")
    else:
        log(f"RESTORE_ABORT_UNCONFIRMED stage={state['stage'] if state else '?'} reason={reason} "
            f"states={json.dumps(stop_record['states'], sort_keys=True)}")
    return required_confirmed


def activate_scheduler(state, *, compose_path=MINIFLUX_COMPOSE):
    compose_path = Path(compose_path)
    if compose_path.exists():
        info = compose_path.lstat()
        require(not compose_path.is_symlink() and info.st_uid == os.getuid()
                and info.st_nlink == 1 and info.st_size <= 262144, "unsafe compose file")
        before = compose_path.read_bytes().decode("utf-8")
    else:
        before = None
    if before is not None:
        backup = STATE_DIR / "backup" / f"docker-compose.yml.{int(time.time())}.before"
        backup.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic(backup, before.encode(), 0o600)
        state["compose_backup"] = str(backup)
        state["compose_sha256_before"] = hashlib.sha256(before.encode()).hexdigest()
        changed = re.sub(r'DISABLE_SCHEDULER_SERVICE:\s*"1"', 'DISABLE_SCHEDULER_SERVICE: "0"', before)
        require('DISABLE_SCHEDULER_SERVICE: "0"' in changed, "scheduler compose line missing")
        if changed != before:
            atomic(compose_path, changed.encode(), 0o644)
        state["compose_sha256_after"] = hashlib.sha256(changed.encode()).hexdigest()
    result = subprocess.run(["/usr/bin/docker", "compose", "-f", str(compose_path), "up", "-d", "--no-deps", "miniflux"],
                            capture_output=True, timeout=120)
    if result.returncode != 0:
        raise RuntimeError("miniflux recreate failed")
    for _ in range(30):
        try:
            with urllib.request.urlopen("http://172.17.0.1:8888/healthcheck", timeout=3) as response:
                if response.status == 200:
                    return
        except Exception:
            time.sleep(1)
    raise RuntimeError("miniflux health failed")


def wait_gate_open(now, timeout=45):
    deadline = now + timeout
    while time.time() < deadline:
        status = read_json_private(CAP_STATUS, 65536)
        if status.get("gate") == "open" and status.get("level") in ("OK", "WARN"):
            return status
        time.sleep(1)
    raise RuntimeError("capacity gate did not open")


def start_restore(plan, now=None, *, state_dir=STATE_DIR, plan_path=PLAN_PATH):
    validate_plan(plan)
    now = int(time.time()) if now is None else int(now)
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    if STATE_PATH.exists():
        raise ValueError("restore state already exists")
    capacity = read_json_private(CAP_STATUS, 65536)
    require(capacity.get("held_quarantine_ok") is True and capacity.get("held_new") == 0,
            "quarantine not verified")
    require(capacity.get("level") in ("OK", "WARN") and capacity.get("archive_failures", 0) == 0,
            "capacity not ready")
    outbox = collect_outbox_observation()
    require(outbox["held"] == capacity["held_approved"], "held inventory mismatch")
    require(outbox["enabled_feeds"] == [], "feeds must start disabled")
    budget = read_budget(now, plan["limits"])
    require(budget.get("ok") is True
            and budget.get("ratio", 1.0) < plan["limits"]["budget_warn_ratio"],
            "daily model budget too close to cap to start staged restore")
    state = {
        "schema": SCHEMA, "status": "observing", "stage": 1,
        "approved_plan_sha256": hashlib.sha256(private_file_bytes(plan_path, 65536)).hexdigest(),
        "approved_held": capacity["held_approved"],
        "approved_held_count": capacity["held_approved"],
        "quarantine_sha256": capacity.get("held_quarantine_sha256", ""),
        "limits": dict(plan["limits"]), "stages_plan": plan["stages"],
        "started_at": now, "stage_started_at": now, "stage_samples": 0,
        "enabled_feeds": [], "stage_peaks": {}, "consecutive": {},
        "recent_503": [], "samples": 0, "last_check_at": now, "last_log_check_at": now - 1,
        "history": [],
    }
    _reset_observation_timing(state, now)
    backup_latch = STATE_DIR / "backup" / f"STOP.{now}.before"
    backup_latch.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    latch_existed = CAP_LATCH.exists()
    if latch_existed:
        data = private_file_bytes(CAP_LATCH, 65536)
        atomic(backup_latch, data, 0o600)
        state["stop_latch_backup"] = str(backup_latch)
        state["stop_latch_sha256"] = hashlib.sha256(data).hexdigest()
        CAP_LATCH.unlink()
    scheduler_changed = False
    try:
        activate_scheduler(state)
        scheduler_changed = True
        config = read_json_private(CAP_CONFIG, 65536)
        config["mode"] = "open"
        atomic_json(CAP_CONFIG, config, 0o600)
        try:
            status = wait_gate_open(time.time())
        except Exception:
            raise
        require(status.get("held_approved") == state["approved_held_count"]
                and status.get("held_new") == 0, "held changed during activation")
        enabled = set_feeds(plan["stages"][0]["feeds"], plan["stages"][-1]["feeds"])
        state["enabled_feeds"] = enabled
        atomic_json(STATE_PATH, state)
        log(f"STAGE_START stage=1 feeds={enabled} gate=open scheduler=0")
        return state
    except Exception:
        # fail closed
        close_gate("start_failed")
        try:
            set_feeds([], ())
        except Exception:
            pass
        if scheduler_changed:
            try:
                compose = Path(state.get("compose_backup", MINIFLUX_COMPOSE))
                if compose.exists():
                    atomic(MINIFLUX_COMPOSE, private_file_bytes(compose, 262144), 0o644)
                subprocess.run(["/usr/bin/docker", "compose", "-f", str(MINIFLUX_COMPOSE),
                                "up", "-d", "--no-deps", "miniflux"], capture_output=True, timeout=120)
            except Exception:
                pass
        if latch_existed:
            try:
                atomic(CAP_LATCH, private_file_bytes(backup_latch, 65536), 0o600)
            except Exception:
                pass
        raise


def _resume_prior(state, stage, now):
    return {
        "stopped_at": state.get("stopped_at"),
        "stop_reason": state.get("stop_reason"),
        "stage": stage,
        "previous_stage_started_at": state.get("stage_started_at"),
        "previous_samples": state.get("samples"),
        "resumed_at": now,
    }


def _resume_operation_id(state, plan_sha, stage, now):
    material = json.dumps({
        "stage": stage, "plan_sha256": plan_sha,
        "previous_stopped_at": state.get("stopped_at"),
        "previous_stage_started_at": state.get("stage_started_at"),
        "resume_index": len(state.get("resumes", [])),
        "requested_at": now,
    }, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(material).hexdigest()


def resume_restore(plan, now=None, *, plan_path=PLAN_PATH):
    """Resume an explicitly reviewed stopped controller at its existing stage."""
    validate_plan(plan)
    now = int(time.time()) if now is None else int(now)
    state = read_json_private(STATE_PATH, 524288)
    require(state.get("schema") == SCHEMA and state.get("status") == "stopped",
            "restore is not stopped")
    require(state.get("resume_intent") is None, "unfinished resume intent present; reconcile before retry")
    stage = state.get("stage")
    require(type(stage) is int and 1 <= stage <= len(plan["stages"]), "invalid resume stage")
    plan_sha = hashlib.sha256(private_file_bytes(plan_path, 65536)).hexdigest()
    require(state.get("approved_plan_sha256") == plan_sha, "approved restore plan changed")
    require(type(state.get("approved_held_count")) is int
            and state.get("approved_held_count") == state.get("approved_held"),
            "approved held count invalid")
    capacity = read_json_private(CAP_STATUS, 65536)
    require(type(capacity.get("sampled_at")) is int
            and -30 <= now - capacity["sampled_at"] <= 90, "capacity status stale")
    require(capacity.get("held_quarantine_ok") is True
            and capacity.get("held_new") == 0
            and capacity.get("held_approved") == state["approved_held_count"]
            and capacity.get("held_quarantine_sha256") == state.get("quarantine_sha256")
            and capacity.get("archive_failures", 0) == 0,
            "capacity quarantine not clean for resume")
    if capacity.get("level") == "STOP":
        require(set(capacity.get("reasons", [])) <= {"operator_review"}
                and capacity.get("latched") is True,
                "unexpected capacity stop; refusing resume")
    else:
        require(capacity.get("level") in ("OK", "WARN"), "capacity level invalid")
    outbox = collect_outbox_observation()
    require(outbox.get("held") == state["approved_held_count"]
            and outbox.get("enabled_feeds") == [],
            "production not quiescent at stopped feeds")
    budget = read_budget(now, plan["limits"])
    require(budget.get("ok") is True
            and budget.get("ratio", 1.0) < plan["limits"]["budget_warn_ratio"],
            "daily model budget too close to cap to resume")
    prior = _resume_prior(state, stage, now)
    target_feeds = sorted(plan["stages"][stage - 1]["feeds"])
    intent = {
        "operation_id": _resume_operation_id(state, plan_sha, stage, now),
        "stage": stage,
        "plan_sha256": plan_sha,
        "target_feeds": target_feeds,
        "requested_at": now,
        "phase": "intent_persisted",
        "prior": prior,
    }
    # Persist recovery intent before touching the latch, gate, scheduler or feeds.
    state["resume_intent"] = intent
    state["status"] = RESUMING
    state["resume_requested_at"] = now
    state.setdefault("stages_plan", plan["stages"])
    atomic_json(STATE_PATH, state)
    backup_latch = STATE_DIR / "backup" / f"STOP.{now}.before_resume"
    backup_latch.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    latch_existed = CAP_LATCH.exists()
    if latch_existed:
        data = private_file_bytes(CAP_LATCH, 65536)
        atomic(backup_latch, data, 0o600)
        state["resume_latch_backup"] = str(backup_latch)
        state["resume_latch_sha256"] = hashlib.sha256(data).hexdigest()
        CAP_LATCH.unlink()
    scheduler_changed = False
    try:
        activate_scheduler(state)
        scheduler_changed = True
        config = read_json_private(CAP_CONFIG, 65536)
        config["mode"] = "open"
        atomic_json(CAP_CONFIG, config, 0o600)
        status = wait_gate_open(time.time())
        require(status.get("held_quarantine_ok") is True
                and status.get("held_new") == 0
                and status.get("held_approved") == state["approved_held_count"],
                "held changed during resume")
        enabled = set_feeds(plan["stages"][stage - 1]["feeds"], plan["stages"][-1]["feeds"])
        state.setdefault("resumes", []).append(prior)
        state.pop("resume_intent", None)
        state["last_resume_operation_id"] = intent["operation_id"]
        state.update({
            "status": "observing", "stopped_at": None, "stop_reason": None,
            "enabled_feeds": enabled, "stage_samples": 0, "stage_peaks": {},
            "consecutive": {}, "recent_503": [], "capacity_observation_errors": 0,
            "last_check_at": now, "last_log_check_at": now - 1, "last_snapshot": None,
        })
        _reset_observation_timing(state, now)
        atomic_json(STATE_PATH, state)
        log(f"STAGE_RESUME stage={stage} feeds={enabled} prior_stop={prior['stop_reason']} "
            f"operation={intent['operation_id']}")
        return state
    except Exception:
        close_gate("resume_failed")
        try:
            set_feeds([], ())
        except Exception:
            pass
        if scheduler_changed:
            try:
                compose = Path(state.get("compose_backup", MINIFLUX_COMPOSE))
                if compose.exists():
                    atomic(MINIFLUX_COMPOSE, private_file_bytes(compose, 262144), 0o644)
                subprocess.run(["/usr/bin/docker", "compose", "-f", str(MINIFLUX_COMPOSE),
                                "up", "-d", "--no-deps", "miniflux"], capture_output=True, timeout=120)
            except Exception:
                pass
        state["resume_intent"] = {**intent, "phase": "failed", "failed_at": now}
        abort(state, "resume_failed", now)
        if latch_existed:
            try:
                atomic(CAP_LATCH, private_file_bytes(backup_latch, 65536), 0o600)
            except Exception as exc:
                log(f"RESUME_LATCH_RESTORE_FAILED error={type(exc).__name__}")
        raise


def reconcile_resume(plan, state, now):
    """Reconcile a persisted resume intent after a crash without repeating writes."""
    validate_plan(plan)
    intent = state.get("resume_intent")
    require(isinstance(intent, dict), "resume intent missing")
    require(state.get("schema") == SCHEMA and state.get("status") == RESUMING, "restore is not resuming")
    operation_id = intent.get("operation_id")
    require(isinstance(operation_id, str) and HEX64.fullmatch(operation_id), "invalid resume operation")
    stage = intent.get("stage")
    require(type(stage) is int and 1 <= stage <= len(plan["stages"]), "invalid resume intent stage")
    plan_sha = intent.get("plan_sha256")
    require(isinstance(plan_sha, str) and HEX64.fullmatch(plan_sha)
            and plan_sha == state.get("approved_plan_sha256"), "resume intent plan changed")
    target = intent.get("target_feeds")
    require(target == sorted(plan["stages"][stage - 1]["feeds"]), "resume intent target changed")
    if "stages_plan" in state:
        require(state["stages_plan"] == plan["stages"], "resume intent stages plan changed")
    if "limits" in state:
        require(state["limits"] == plan["limits"], "resume intent plan limits changed")
    require(type(state.get("approved_held_count")) is int
            and state.get("approved_held_count") == state.get("approved_held"), "approved held invalid")
    checks = {}
    try:
        checks["latch_absent"] = not CAP_LATCH.exists()
    except Exception:
        checks["latch_absent"] = False
    config_check = _safe_read_config_mode()
    checks["config_open"] = config_check["mode"] == "open" and config_check["read"]
    gate_check = _safe_read_gate_mode()
    checks["gate_open"] = gate_check["read"] and gate_check["mode"] == "open"
    try:
        capacity = read_capacity_status(now)
        checks["capacity_ready"] = bool(
            capacity.get("gate") == "open" and capacity.get("level") in ("OK", "WARN")
            and capacity.get("held_quarantine_ok") is True and capacity.get("held_new") == 0
            and capacity.get("archive_failures", 0) == 0
            and capacity.get("held_approved") == state["approved_held_count"])
    except Exception:
        checks["capacity_ready"] = False
    try:
        outbox = collect_outbox_observation()
        enabled = sorted(int(x) for x in outbox.get("enabled_feeds", []))
        checks["feeds_enabled"] = enabled == target
        checks["held_baseline"] = outbox.get("held") == state["approved_held_count"]
    except Exception:
        checks["feeds_enabled"] = False
        checks["held_baseline"] = False
    try:
        budget = read_budget(now, plan["limits"])
        checks["budget_ready"] = bool(budget.get("ok") is True
                                      and budget.get("ratio", 1.0) < plan["limits"]["budget_warn_ratio"])
    except Exception:
        checks["budget_ready"] = False
    if all(checks.values()):
        prior = intent.get("prior")
        if not isinstance(prior, dict):
            prior = _resume_prior(state, stage, int(intent.get("requested_at", now)))
        state.setdefault("resumes", []).append(prior)
        state.pop("resume_intent", None)
        state["last_resume_operation_id"] = operation_id
        state.update({
            "status": "observing", "stopped_at": None, "stop_reason": None,
            "enabled_feeds": target, "stage_samples": 0, "stage_peaks": {},
            "consecutive": {}, "recent_503": [], "capacity_observation_errors": 0,
            "last_check_at": now, "last_log_check_at": now - 1, "last_snapshot": None,
        })
        _reset_observation_timing(state, now)
        atomic_json(STATE_PATH, state)
        log(f"STAGE_RECONCILED stage={stage} feeds={target} operation={operation_id}")
        return state
    state["resume_intent"] = {**intent, "phase": "unconfirmed", "failed_at": now, "checks": checks}
    log(f"RESUME_RECONCILE_FAILED stage={stage} checks={json.dumps(checks, sort_keys=True)}")
    abort(state, "resume_interrupted", now)
    return state


def advance_stage(plan, state, now):
    idx = state["stage"] - 1
    state.setdefault("stage_samples", 0)
    summary = stage_summary(state, now)
    state.setdefault("history", []).append(summary)
    log(f"STAGE_COMPLETE stage={state['stage']} feeds={state['enabled_feeds']} "
        f"seconds={summary['observed_seconds']} peaks={json.dumps(summary['peaks'],sort_keys=True)}")
    if idx + 1 >= len(plan["stages"]):
        state["status"] = "complete"
        state["completed_at"] = now
        state["last_check_at"] = now
        atomic_json(STATE_PATH, state)
        log(f"RESTORE_COMPLETE stages={len(plan['stages'])} feeds={len(state.get('enabled_feeds', []))}")
        return "complete"
    next_stage = plan["stages"][idx + 1]
    try:
        enabled = set_feeds(next_stage["feeds"], plan["stages"][-1]["feeds"])
    except Exception:
        confirmed = abort(state, "feed_enable_failed", now)
        return "stopped" if confirmed else STOP_UNCONFIRMED
    state.update({
        "stage": next_stage["stage"], "enabled_feeds": enabled,
        "stage_started_at": now, "stage_wall_started_at": now,
        "stage_observed_seconds": 0, "last_observation_at": now,
        "stage_total_gap_seconds": 0, "stage_max_gap_seconds": 0,
        "stage_gaps": [], "stage_clock_anomalies": 0, "stage_gap_started_at": None,
        "stage_samples": 0, "stage_peaks": {}, "consecutive": {}, "recent_503": [],
        "last_log_check_at": now - 1, "last_check_at": now,
    })
    atomic_json(STATE_PATH, state)
    log(f"STAGE_ADVANCE stage={next_stage['stage']} feeds={enabled}")
    return "observing"


def _watch_abort(state, reason, now, metric=None):
    try:
        confirmed = abort(state, reason, now, metric)
    except Exception as exc:
        log(f"WATCH_ABORT_FAILED reason={reason} error={type(exc).__name__}")
        return False
    if confirmed is True or confirmed is None:
        return True
    return False


def watch(plan, *, poll_seconds=POLL_SECONDS, now_fn=time.time):
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    session_id = hashlib.sha256(f"{os.getpid()}:{time.monotonic_ns()}".encode()).hexdigest()[:32]
    session_bound = False
    while True:
        now = int(now_fn())
        try:
            state = read_json_private(STATE_PATH, 524288) if STATE_PATH.exists() else None
        except Exception:
            state = None
        if state is None:
            log("watch waiting for armed restore state" if not STATE_PATH.exists() else "watch state invalid")
            time.sleep(min(poll_seconds, 15))
            continue
        status = state.get("status")
        if status == RESUMING:
            try:
                state = reconcile_resume(plan, state, now)
            except Exception as exc:
                log(f"RESUME_RECONCILE_ERROR error={type(exc).__name__}")
                existing = state.get("resume_intent") if isinstance(state.get("resume_intent"), dict) else {}
                state["resume_intent"] = {**existing, "phase": "unconfirmed", "failed_at": now}
                if not _watch_abort(state, "resume_interrupted", now):
                    time.sleep(min(poll_seconds, 15))
                    continue
                return 0
            status = state.get("status")
            if status == STOP_UNCONFIRMED:
                if _watch_abort(state, state.get("stop_reason") or "resume_interrupted", now):
                    return 0
                time.sleep(min(poll_seconds, 15))
                continue
            if status == "observing":
                session_bound = False
                continue
            if status == "stopped":
                return 0
            log("watch invalid reconciled status")
            return 0
        if status in ("stopped", STOP_UNCONFIRMED):
            reason = state.get("stop_reason") or "stop_unconfirmed"
            if _watch_abort(state, reason, now):
                log(f"watch terminal status=stopped reason={reason}")
                return 0
            time.sleep(min(poll_seconds, 15))
            continue
        if status != "observing":
            log(f"watch terminal status={status}" if status == "complete" else "watch invalid status")
            return 0
        if not session_bound:
            _bind_watch_session(state, now, session_id)
            atomic_json(STATE_PATH, state)
            session_bound = True
        else:
            _ensure_observation_timing(state, now)
        try:
            metric = collect_metrics(state, now)
        except ObservationError as exc:
            if exc.reason.startswith("budget_"):
                if _watch_abort(state, "budget_anomaly", now):
                    return 0
                time.sleep(min(poll_seconds, 15))
                continue
            consecutive = state.setdefault("consecutive", {})
            consecutive["observation_error"] = consecutive.get("observation_error", 0) + 1
            _pause_observation(state, now)
            atomic_json(STATE_PATH, state)
            if consecutive["observation_error"] >= 2 and _watch_abort(state, exc.reason, now):
                return 0
            time.sleep(min(poll_seconds, 15))
            continue
        if capacity_sample_error(metric["capacity"]):
            errors = state.get("capacity_observation_errors", 0) + 1
            state["capacity_observation_errors"] = errors
            _pause_observation(state, now)
            cap = metric["capacity"]
            state["last_snapshot"] = {
                "capacity": {k: cap.get(k) for k in
                             ("level", "gate", "reasons", "sampled_at", "latched", "requested")},
                "outbox": metric["outbox"], "budget": metric["budget"],
                "events_503": len(metric.get("events_503", [])), "capacity_error": metric.get("capacity_error"),
            }
            atomic_json(STATE_PATH, state)
            if errors >= 2 and _watch_abort(state, "capacity_observation_failed", now, metric):
                return 0
            log(f"CAPACITY_SAMPLE_UNAVAILABLE stage={state['stage']} errors={errors}")
            time.sleep(min(poll_seconds, 15))
            continue
        sample_info = _account_valid_sample(state, now)
        if sample_info.get("resumed") and sample_info.get("gap"):
            log(f"OBSERVATION_RESUMED stage={state['stage']} gap_seconds={sample_info['gap']}")
        elif sample_info.get("clock_anomaly"):
            log(f"OBSERVATION_CLOCK_ANOMALY stage={state['stage']} "
                f"observed_seconds={state.get('stage_observed_seconds', 0)}")
        state["capacity_observation_errors"] = 0
        state["consecutive"]["observation_error"] = 0
        state["stage_samples"] = state.get("stage_samples", 0) + 1
        reason = update_observation(plan, state, metric, now)
        if reason:
            if _watch_abort(state, reason, now, metric):
                return 0
            time.sleep(min(poll_seconds, 15))
            continue
        stage = plan["stages"][state["stage"] - 1]
        if int(state.get("stage_observed_seconds", 0)) >= stage["observe_seconds"]:
            atomic_json(STATE_PATH, state)
            result = advance_stage(plan, state, now)
            if result in ("complete", "stopped"):
                return 0
            if result == STOP_UNCONFIRMED:
                if _watch_abort(state, state.get("stop_reason") or "feed_enable_failed", now):
                    return 0
                time.sleep(min(poll_seconds, 15))
            continue
        atomic_json(STATE_PATH, state)
        time.sleep(poll_seconds)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--start", action="store_true")
    group.add_argument("--resume", action="store_true")
    group.add_argument("--watch", action="store_true")
    group.add_argument("--status", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    if args.status:
        print(json.dumps(read_json_private(STATE_PATH, 524288), indent=2, sort_keys=True))
        return 0
    plan = load_plan()
    if args.start:
        state = start_restore(plan)
        print(json.dumps({"status": state["status"], "stage": state["stage"],
                          "feeds": state["enabled_feeds"], "started_at": state["started_at"]}, sort_keys=True))
        return 0
    if args.resume:
        state = resume_restore(plan)
        print(json.dumps({"status": state["status"], "stage": state["stage"],
                          "feeds": state["enabled_feeds"], "stage_started_at": state["stage_started_at"]}, sort_keys=True))
        return 0
    return watch(plan)


if __name__ == "__main__":
    raise SystemExit(main())
