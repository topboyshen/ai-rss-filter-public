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
from contextlib import contextmanager
import datetime
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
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
SENDER_COMPOSE_PROJECT = "miniflux"
SENDER_COMPOSE_SERVICE = "miniflux"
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
GATE_LINE = re.compile(rb"v1 (0|[1-9][0-9]*) (open|closed|drain)\n")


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


def run_system(args, **kwargs):
    """Single host-command seam for Docker/Compose calls (mocked in unit tests)."""
    return subprocess.run(["/usr/bin/docker", *args], **kwargs)


def healthcheck_status(url, timeout=3):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return response.status


def docker_output(args, *, data=None, timeout=10):
    result = run_system(args, input=data, capture_output=True, timeout=timeout)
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
    """Initialize durable timing; legacy states never derive credit from wall clock."""
    now = int(now)
    started = int(state.get("stage_started_at", now))
    if "stage_wall_started_at" not in state:
        state["stage_wall_started_at"] = started
    if "stage_observed_seconds" not in state:
        last = int(state.get("last_check_at", started))
        state["stage_observed_seconds"] = 0
        state["stage_unverified_seconds"] = max(0, last - started) if state.get("samples", 0) else 0
        state["stage_timing_evidence"] = "legacy_unverified" if state.get("samples", 0) else "initialized"
        state["timing_migrated_at"] = now
        state["last_observation_at"] = last if state.get("samples", 0) else started
    else:
        state.setdefault("stage_unverified_seconds", 0)
        state.setdefault("stage_timing_evidence", "verified_since_reset")
        state.setdefault("last_observation_at", started)
    state.setdefault("observation_anchor_at", int(state["last_observation_at"]))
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


def _reset_observation_timing(state, now, *, await_first_sample=False):
    now = int(now)
    state.update({
        "stage_started_at": now,
        "stage_wall_started_at": now,
        "stage_observed_seconds": 0,
        "stage_unverified_seconds": 0,
        "stage_timing_evidence": "verified_since_reset",
        "timing_migrated_at": now,
        "last_observation_at": now,
        "observation_anchor_at": now,
        "last_valid_sample_at": now,
        "stage_total_gap_seconds": 0,
        "stage_max_gap_seconds": 0,
        "stage_gaps": [],
        "stage_clock_anomalies": 0,
        "stage_gap_started_at": None,
        "watch_instance": None,
    })
    if await_first_sample:
        state["stage_awaiting_first_sample"] = True
        state["stage_timing_evidence"] = "awaiting_first_valid_sample"
    else:
        state.pop("stage_awaiting_first_sample", None)
    return state


def _bind_watch_session(state, now, session_id):
    now = int(now)
    _ensure_observation_timing(state, now)
    previous = state.get("watch_instance")
    if state.get("stage_awaiting_first_sample"):
        state["watch_instance"] = session_id
        return state
    if previous is not None and previous != session_id:
        state["watch_restarts"] = int(state.get("watch_restarts", 0)) + 1
        if state.get("stage_gap_started_at") is None:
            anchor = int(state.get("observation_anchor_at", now))
            if now < anchor:
                state["stage_clock_anomalies"] = int(state.get("stage_clock_anomalies", 0)) + 1
            else:
                _record_gap(state, now - anchor, "watch_restart", started_at=anchor)
                state["observation_anchor_at"] = now
                state["last_observation_at"] = now
                state["stage_started_at"] = now - int(state["stage_observed_seconds"])
    state["watch_instance"] = session_id
    return state


def _pause_observation(state, now):
    """Account elapsed valid time up to an unavailable sample, then pause."""
    now = int(now)
    _ensure_observation_timing(state, now)
    if state.get("stage_awaiting_first_sample"):
        state["last_check_at"] = max(int(state.get("last_check_at", now)), now)
        return state
    if state.get("stage_gap_started_at") is None:
        anchor = int(state.get("observation_anchor_at", now))
        observed = int(state.get("stage_observed_seconds", 0))
        if now < anchor:
            state["stage_clock_anomalies"] = int(state.get("stage_clock_anomalies", 0)) + 1
            state["stage_gap_started_at"] = now
        else:
            delta = now - anchor
            if delta >= MAX_OBSERVATION_STEP_SECONDS:
                _record_gap(state, delta, "gap_before_sample_error", started_at=anchor)
            else:
                observed += delta
            state["stage_observed_seconds"] = observed
            state["observation_anchor_at"] = now
            state["last_observation_at"] = now
            state["stage_started_at"] = max(int(state.get("stage_started_at", now - observed)), now - observed)
            state["stage_gap_started_at"] = now
    state["last_check_at"] = max(int(state.get("last_check_at", now)), now)
    return state


def _clock_anomaly(state, info, now):
    state["stage_clock_anomalies"] = int(state.get("stage_clock_anomalies", 0)) + 1
    info["clock_anomaly"] = True
    state["last_check_at"] = max(int(state.get("last_check_at", now)), now)
    return info


def _account_valid_sample(state, now):
    """Credit only intervals after the highest accounted anchor; rollbacks never re-credit."""
    now = int(now)
    _ensure_observation_timing(state, now)
    info = {"credited": 0, "gap": 0, "resumed": False, "clock_anomaly": False}
    if state.pop("stage_awaiting_first_sample", False):
        state["stage_timing_evidence"] = "verified_since_reset"
        state.update({
            "stage_started_at": now, "stage_wall_started_at": now,
            "stage_observed_seconds": 0, "observation_anchor_at": now,
            "last_observation_at": now, "last_valid_sample_at": now,
            "last_check_at": max(int(state.get("last_check_at", now)), now),
            "stage_total_gap_seconds": 0, "stage_max_gap_seconds": 0,
            "stage_gaps": [], "stage_clock_anomalies": 0,
        })
        info["anchor_initialized"] = True
        return info
    observed = int(state.get("stage_observed_seconds", 0))
    anchor = int(state.get("observation_anchor_at", state.get("last_observation_at", now)))
    if now < anchor:
        if state.get("stage_gap_started_at") is not None:
            state.pop("stage_gap_started_at", None)
            info["resumed"] = True
        return _clock_anomaly(state, info, now)
    if state.get("stage_gap_started_at") is not None:
        gap_start = int(state["stage_gap_started_at"])
        info["resumed"] = True
        info["gap"] = max(0, now - anchor)
        if now >= gap_start and info["gap"]:
            _record_gap(state, info["gap"], "observation_gap", started_at=anchor)
        state.pop("stage_gap_started_at", None)
        anchor = now
    else:
        delta = now - anchor
        if delta >= MAX_OBSERVATION_STEP_SECONDS:
            info["gap"] = delta
            info["resumed"] = True
            _record_gap(state, delta, "long_gap", started_at=anchor)
            anchor = now
        elif delta > 0:
            observed += delta
            info["credited"] = delta
            anchor = now
    state["stage_observed_seconds"] = observed
    state["observation_anchor_at"] = anchor
    state["last_observation_at"] = max(int(state.get("last_observation_at", anchor)), anchor)
    state["last_check_at"] = max(int(state.get("last_check_at", now)), now)
    state["last_valid_sample_at"] = anchor
    state["stage_started_at"] = max(int(state.get("stage_started_at", now - observed)), now - observed)
    return info


def stage_summary(state, now):
    observed = int(state.get("stage_observed_seconds", 0))
    wall_started = int(state.get("stage_wall_started_at", state["stage_started_at"]))
    unverified = int(state.get("stage_unverified_seconds", 0))
    if "stage_observed_seconds" not in state:
        unverified = max(unverified, max(0, int(now) - int(state["stage_started_at"])))
    return {
        "stage": state["stage"],
        "feeds": state["enabled_feeds"],
        "started_at": state["stage_started_at"],
        "finished_at": now,
        "observed_seconds": observed,
        "unverified_seconds": unverified,
        "timing_evidence": state.get("stage_timing_evidence", "unverified"),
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
        valid = isinstance(mode, str) and mode in {"open", "closed", "drain"}
        return {"read": True, "valid": valid, "mode": mode if valid else "invalid",
                "confirmed": valid and mode == "closed", "open": valid and mode == "open"}
    except FileNotFoundError:
        return {"read": True, "valid": False, "mode": "missing", "confirmed": False, "open": False}
    except Exception as exc:
        return {"read": False, "valid": False, "mode": "unknown", "confirmed": False,
                "open": False, "error": type(exc).__name__}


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


def _gate_lock_path():
    return CAP_GATE.with_name(".gate.lock")


@contextmanager
def gate_lock():
    """Share gate write ordering with the capacity monitor publisher."""
    path = _gate_lock_path()
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except FileNotFoundError:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) & 0o077 == 0, "unsafe capacity gate lock")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_gate_record(now):
    now = int(now)
    try:
        info = CAP_GATE.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) & 0o022 == 0 and 0 < info.st_size <= 64,
                "unsafe capacity gate file")
        fd = os.open(CAP_GATE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            opened = os.fstat(fd)
            require((opened.st_dev, opened.st_ino, opened.st_uid, opened.st_mode, opened.st_nlink, opened.st_size)
                    == (info.st_dev, info.st_ino, info.st_uid, info.st_mode, info.st_nlink, info.st_size),
                    "capacity gate changed while opening")
            data = os.read(fd, 65)
            after = os.fstat(fd)
            require(len(data) == info.st_size and after.st_dev == info.st_dev and after.st_ino == info.st_ino
                    and after.st_size == info.st_size and after.st_mtime_ns == info.st_mtime_ns,
                    "capacity gate changed while reading")
        finally:
            os.close(fd)
        match = GATE_LINE.fullmatch(data)
        if match is None:
            return {"read": True, "valid": False, "mode": "invalid", "stamp": None, "age": None,
                    "fresh": False, "confirmed_closed": False, "confirmed_open": False,
                    "sender_produce": False, "sender_claim": False}
        stamp = int(match.group(1))
        mode = match.group(2).decode("ascii")
        fresh = 0 <= now - stamp <= 90
        return {"read": True, "valid": True, "mode": mode, "stamp": stamp, "age": now - stamp,
                "fresh": fresh,
                "confirmed_closed": bool(mode == "closed" and fresh),
                "confirmed_open": bool(mode == "open" and fresh),
                "sender_produce": bool(mode == "open" and fresh),
                "sender_claim": bool(mode in {"open", "drain"} and fresh),
                "sha256": hashlib.sha256(data).hexdigest()}
    except FileNotFoundError:
        return {"read": True, "valid": False, "mode": "missing", "stamp": None, "age": None,
                "fresh": False, "confirmed_closed": False, "confirmed_open": False,
                "sender_produce": False, "sender_claim": False}
    except Exception as exc:
        return {"read": False, "valid": False, "mode": "unknown", "stamp": None, "age": None,
                "fresh": False, "confirmed_closed": False, "confirmed_open": False,
                "sender_produce": False, "sender_claim": False, "error": type(exc).__name__}


def _safe_read_gate_mode(now=None):
    return _read_gate_record(int(time.time()) if now is None else int(now))


def _sender_identity(info):
    """Validate the inspected container is the unique Compose sender instance."""
    container_id = info.get("Id")
    require(isinstance(container_id, str) and HEX64.fullmatch(container_id),
            "sender container id invalid")
    name = info.get("Name")
    require(name in (SENDER, "/" + SENDER), "sender container name mismatch")
    config = info.get("Config")
    require(isinstance(config, dict), "sender config invalid")
    labels = config.get("Labels")
    require(isinstance(labels, dict), "sender labels invalid")
    require(labels.get("com.docker.compose.project") == SENDER_COMPOSE_PROJECT
            and labels.get("com.docker.compose.service") == SENDER_COMPOSE_SERVICE,
            "sender compose project/service mismatch")
    if "com.docker.compose.container-number" in labels:
        require(labels["com.docker.compose.container-number"] == "1",
                "sender container number invalid")
    if "com.docker.compose.oneoff" in labels:
        require(labels["com.docker.compose.oneoff"] == "False",
                "sender one-off container invalid")
    state = info.get("State")
    require(isinstance(state, dict), "sender state invalid")
    running = state.get("Running")
    require(type(running) is bool, "sender running state missing")
    status = state.get("Status")
    if status is not None:
        require(isinstance(status, str) and status != "", "sender status invalid")
        if running:
            require(status in {"running", "restarting"}, "sender running status mismatch")
        else:
            require(status in {"created", "exited", "dead"}, "sender stopped status mismatch")
    return container_id, running, config


def _sender_service_instance(container_id):
    raw = docker_output([
        "ps", "-aq", "--no-trunc",
        "--filter", f"label=com.docker.compose.project={SENDER_COMPOSE_PROJECT}",
        "--filter", f"label=com.docker.compose.service={SENDER_COMPOSE_SERVICE}",
    ], timeout=10)
    ids = [line.strip() for line in raw.splitlines() if line.strip()]
    require(len(ids) == 1 and ids[0] == container_id
            and HEX64.fullmatch(ids[0]), "sender compose service not unique")
    return ids[0]


def _sender_capacity_gate(now, *, container=None):
    """Prove the live sender reads the same closed gate through its own read-only mount."""
    unsafe = {"read": False, "valid": False, "configured": False,
              "sender_produce": True, "sender_claim": True, "error": None,
              "container_id": None, "running": None}
    try:
        target = SENDER if container is None else container
        require(target == SENDER or (isinstance(target, str)
                                     and HEX64.fullmatch(target)),
                "sender inspect target invalid")
        raw = docker_output(["inspect", target], timeout=10)
        data = json.loads(raw)
        require(isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict),
                "sender inspect shape invalid")
        info = data[0]
        container_id, running, config = _sender_identity(info)
        if target != SENDER:
            require(container_id == target, "sender container id changed")
        _sender_service_instance(container_id)
        env_items = config.get("Env") or []
        require(isinstance(env_items, list) and all(isinstance(item, str) and "=" in item
                                                    for item in env_items), "sender env invalid")
        env = {}
        for item in env_items:
            key, value = item.split("=", 1)
            require(key not in env, "duplicate sender environment key")
            env[key] = value
        path = env.get("WEBHOOK_OUTBOX_CAPACITY_GATE")
        configured = (isinstance(path, str) and path.startswith("/") and path != "/"
                      and "\x00" not in path and "\n" not in path and "\r" not in path
                      and str(Path(path)) == path)
        meta = {"container_id": container_id, "running": running}
        if not configured:
            return {**unsafe, **meta, "read": True, "configured": False,
                    "error": "sender_gate_unconfigured"}
        mounts = info.get("Mounts")
        require(isinstance(mounts, list) and all(isinstance(item, dict) for item in mounts),
                "sender mounts invalid")
        covering = []
        for mount in mounts:
            destination = mount.get("Destination")
            if not isinstance(destination, str) or not destination.startswith("/"):
                continue
            prefix = destination.rstrip("/") + "/"
            if path == destination or path.startswith(prefix):
                covering.append(mount)
        require(covering, "sender gate mount missing")
        selected = max(covering, key=lambda item: len(str(item.get("Destination", ""))))
        destination = selected.get("Destination")
        prefix = destination.rstrip("/") + "/"
        require(path.startswith(prefix) and path != destination,
                "sender gate must be mounted by its parent directory")
        require(selected.get("Type") == "bind" and selected.get("RW") is False,
                "sender gate mount must be read-only bind")
        source = selected.get("Source")
        require(isinstance(source, str) and source.startswith("/") and str(Path(source)) == source,
                "sender gate source invalid")
        relative = path[len(prefix):]
        mapped = os.path.normpath(os.path.join(source, relative))
        require(mapped == str(CAP_GATE), "sender gate mount does not alias host gate")
        return {"read": True, "valid": True, "configured": True,
                "gate_path": path, "destination": destination, "source": source,
                "mapped_host_path": mapped, "read_only": True,
                "sender_produce": False, "sender_claim": False, "error": None, **meta}
    except Exception as exc:
        return {**unsafe, "error": type(exc).__name__}

def _require_sender_gate(now, *, expected_running=None, expected_id=None, container=None):
    sender = _sender_capacity_gate(now, container=container)
    require(sender.get("valid") is True and sender.get("configured") is True,
            "sender capacity gate not verified after Miniflux recreate")
    if expected_running is not None:
        require(sender.get("running") is expected_running,
                "sender container running state mismatch")
    if expected_id is not None:
        require(sender.get("container_id") == expected_id,
                "sender container identity changed after start")
    return sender


def _verify_rebuild_protection(now):
    """Under the shared capacity gate lock, prove controls are safely closed."""
    with gate_lock():
        config = _safe_read_config_mode()
        latch = _safe_read_latch()
        gate = _read_gate_record(now)
        require(config.get("confirmed") is True and latch.get("confirmed") is True
                and gate.get("read") is True and gate.get("valid") is True
                and gate.get("mode") == "closed",
                "restore rebuild protection not closed")
    return True


def _prepare_rebuild_protection(reason, now):
    """Establish closed config/latch/gate under the shared lock before rebuild."""
    with gate_lock():
        _writes, errors = _write_stop_controls(reason, now)
        require(not errors, "restore rebuild protection write failed")
        config = _safe_read_config_mode()
        latch = _safe_read_latch()
        gate = _read_gate_record(now)
        require(config.get("confirmed") is True and latch.get("confirmed") is True
                and gate.get("valid") is True and gate.get("mode") == "closed",
                "restore rebuild protection not confirmed")
    return True


def _release_rebuild_protection(now):
    """After sender verification, atomically open config and remove the STOP latch.

    The gate file itself stays closed until the capacity monitor publishes a fresh
    open decision; a crash before or after this step leaves a safe state.
    """
    with gate_lock():
        config_check = _safe_read_config_mode()
        latch_check = _safe_read_latch()
        gate_check = _read_gate_record(now)
        require(config_check.get("confirmed") is True and latch_check.get("confirmed") is True
                and gate_check.get("valid") is True and gate_check.get("mode") == "closed",
                "restore rebuild protection missing before release")
        config = read_json_private(CAP_CONFIG, 65536)
        require(isinstance(config, dict), "capacity config invalid")
        config["mode"] = "open"
        atomic_json(CAP_CONFIG, config, 0o600)
        try:
            CAP_LATCH.unlink()
        except FileNotFoundError:
            pass
    return True


def _stop_delivery_observation():
    try:
        outbox = collect_outbox_observation()
        enabled = outbox.get("enabled_feeds")
        states = outbox.get("states")
        require(isinstance(states, dict), "outbox states invalid")
        values = {}
        for key in ("pending", "inflight", "acked"):
            count = states.get(key, 0)
            require(type(count) is int and count >= 0, "outbox state count invalid")
            values[key] = count
        held = outbox.get("held")
        require(type(held) is int and held >= 0, "held count invalid")
        pending_inflight = values["pending"] + values["inflight"]
        if "pending_inflight" in outbox:
            require(outbox["pending_inflight"] == pending_inflight, "outbox state contradiction")
        feeds_disabled = isinstance(enabled, list) and enabled == []
        return {
            "read": True, "valid": True, "confirmed": feeds_disabled,
            "enabled_feeds": enabled if isinstance(enabled, list) else None,
            "feeds_disabled": feeds_disabled,
            "states": dict(states), "pending": values["pending"], "inflight": values["inflight"],
            "acked": values["acked"], "pending_inflight": pending_inflight,
            "held": held, "max_active_attempts": outbox.get("max_active_attempts"),
        }
    except Exception as exc:
        return {"read": False, "valid": False, "confirmed": False, "feeds_disabled": False,
                "error": type(exc).__name__}


def _capacity_status_observation(now):
    try:
        value = read_json_private(CAP_STATUS, 65536)
        valid = bool(isinstance(value, dict)
                     and type(value.get("sampled_at")) is int
                     and value.get("level") in {"STOP", "CRIT", "WARN", "OK"}
                     and value.get("gate") in {"open", "closed", "drain"}
                     and isinstance(value.get("latched"), bool)
                     and isinstance(value.get("reasons"), list))
        if not valid:
            return {"read": True, "valid": False, "fresh": False}
        sampled_at = value["sampled_at"]
        return {"read": True, "valid": True, "fresh": -30 <= now - sampled_at <= 90,
                "sampled_at": sampled_at, "level": value.get("level"), "gate": value.get("gate"),
                "latched": value.get("latched"), "active": value.get("active"),
                "pending": value.get("pending"), "inflight": value.get("inflight"),
                "held_new": value.get("held_new"),
                "reasons": value.get("reasons")}
    except FileNotFoundError:
        return {"read": True, "valid": False, "fresh": False, "error": "missing"}
    except Exception as exc:
        return {"read": False, "valid": False, "fresh": False, "error": type(exc).__name__}


def _stop_item_status(check, *, confirmed_key, write_state=None):
    if isinstance(check, dict) and check.get(confirmed_key) is True:
        return "confirmed"
    if isinstance(check, dict) and check.get("read") is True:
        return "failed"
    return "unknown"


def _write_stop_controls(reason, now):
    writes, errors = {}, {}
    try:
        config = read_json_private(CAP_CONFIG, 65536)
        require(isinstance(config, dict), "capacity config invalid")
        config["mode"] = "closed"
        atomic_json(CAP_CONFIG, config, 0o600)
        writes["config"] = "requested"
    except Exception as exc:
        writes["config"] = "failed"
        errors["config"] = type(exc).__name__
    try:
        atomic(CAP_LATCH, json.dumps({"time": now, "reasons": [reason],
                                      "actor": "staged_restore"}, sort_keys=True).encode(), 0o600)
        writes["latch"] = "requested"
    except Exception as exc:
        writes["latch"] = "failed"
        errors["latch"] = type(exc).__name__
    try:
        atomic(CAP_GATE, f"v1 {now} closed\n".encode(), 0o644)
        writes["gate"] = "requested"
    except Exception as exc:
        writes["gate"] = "failed"
        errors["gate"] = type(exc).__name__
    return writes, errors


def close_gate(reason, now=None):
    """Request the fail-closed controls under the shared gate lock and read them back."""
    now = int(time.time()) if now is None else int(now)
    report = {"requested_at": now, "reason": reason, "writes": {}, "errors": {}, "checks": {}}
    try:
        with gate_lock():
            writes, errors = _write_stop_controls(reason, now)
            checks = {
                "config": _safe_read_config_mode(),
                "latch": _safe_read_latch(),
                "gate": _read_gate_record(now),
            }
    except Exception as exc:
        writes, errors = {}, {"gate_lock": type(exc).__name__}
        checks = {"config": _safe_read_config_mode(), "latch": _safe_read_latch(),
                  "gate": _read_gate_record(now)}
    report["writes"] = writes
    report["errors"] = errors
    report["checks"] = checks
    report["states"] = {
        "config": _stop_item_status(checks["config"], confirmed_key="confirmed"),
        "latch": _stop_item_status(checks["latch"], confirmed_key="confirmed"),
        "gate": _stop_item_status(checks["gate"], confirmed_key="confirmed_closed"),
    }
    report["confirmed"] = (not errors and all(value == "confirmed" for value in report["states"].values()))
    return report


def _read_stop_evidence(reason, now):
    try:
        with gate_lock():
            writes, errors = _write_stop_controls(reason, now)
            return {
                "writes": writes, "errors": errors,
                "config": _safe_read_config_mode(), "latch": _safe_read_latch(),
                "gate": _read_gate_record(now), "status": _capacity_status_observation(now),
                "delivery": _stop_delivery_observation(), "sender": _sender_capacity_gate(now),
            }
    except Exception as exc:
        return {
            "writes": {}, "errors": {"gate_lock_final": type(exc).__name__},
            "config": _safe_read_config_mode(), "latch": _safe_read_latch(),
            "gate": _read_gate_record(now), "status": _capacity_status_observation(now),
            "delivery": _stop_delivery_observation(), "sender": _sender_capacity_gate(now),
        }


def _stop_evaluation(evidence):
    config_check, latch_check = evidence["config"], evidence["latch"]
    gate_check, status_check = evidence["gate"], evidence["status"]
    delivery, sender = evidence["delivery"], evidence["sender"]
    controls = {
        "config": _stop_item_status(config_check, confirmed_key="confirmed"),
        "latch": _stop_item_status(latch_check, confirmed_key="confirmed"),
        "gate": _stop_item_status(gate_check, confirmed_key="confirmed_closed"),
        "feeds": ("confirmed" if delivery.get("read") and delivery.get("feeds_disabled")
                  else "unknown" if not delivery.get("read") else "failed"),
        "sender": "confirmed" if sender.get("valid") is True and sender.get("configured") is True
                  else "unknown" if not sender.get("read") else "failed",
    }
    status_time_ok = bool(type(status_check.get("sampled_at")) is int
                          and type(gate_check.get("stamp")) is int
                          and abs(status_check["sampled_at"] - gate_check["stamp"]) <= 30)
    status_consistent = bool(status_check.get("read") and status_check.get("valid")
                             and status_check.get("fresh") and status_check.get("gate") == "closed"
                             and status_check.get("level") == "STOP"
                             and status_check.get("latched") is True
                             and status_check.get("held_new") == 0 and status_time_ok)
    controls["status"] = "confirmed" if status_consistent else (
        "unknown" if not status_check.get("read") else "failed")
    sender_ready = bool(sender.get("valid") is True and sender.get("configured") is True)
    sender_produce = bool(gate_check.get("sender_produce", True) or not sender_ready)
    sender_claim = bool(gate_check.get("sender_claim", True) or not sender_ready)
    inflight_tracked = bool(delivery.get("read") and delivery.get("valid"))
    blocking = {
        "new_intake_blocked": bool(controls["config"] == "confirmed" and controls["latch"] == "confirmed"
                                   and gate_check.get("valid") and gate_check.get("mode") == "closed"
                                   and sender_ready and not sender_produce),
        "claims_blocked": bool(gate_check.get("valid") and gate_check.get("mode") == "closed"
                               and gate_check.get("fresh") and sender_ready and not sender_claim),
        "inflight": {"pending": delivery.get("pending"), "inflight": delivery.get("inflight"),
                     "max_active_attempts": delivery.get("max_active_attempts"),
                     "tracked": inflight_tracked},
        "lock_drain": {"held": delivery.get("held"), "pending_inflight": delivery.get("pending_inflight"),
                       "acked": delivery.get("acked"), "states": delivery.get("states")},
    }
    required = bool(all(value == "confirmed" for value in controls.values())
                    and blocking["new_intake_blocked"] and blocking["claims_blocked"]
                    and not sender_produce and not sender_claim and inflight_tracked)
    return controls, blocking, required, sender_produce, sender_claim

def _apply_stop_state(state, reason, now, confirmed, stop_record, metric):
    state["status"] = "stopped" if confirmed else STOP_UNCONFIRMED
    state["stop_reason"] = reason
    state["stop_requested_at"] = now
    state["last_check_at"] = now
    state["stopped_at"] = now if confirmed else None
    state["stop_confirmed_at"] = now if confirmed else None
    state["stop"] = stop_record
    if confirmed and isinstance(state.get("resume_intent"), dict):
        closed_intent = {**state.pop("resume_intent"), "closed_at": now,
                         "stop_reason": reason, "outcome": "stopped_confirmed"}
        history = state.setdefault("failed_resumes", [])
        history.append(closed_intent)
        del history[:-8]
        log(f"RESUME_INTENT_CLOSED operation={closed_intent.get('operation_id')} reason={reason}")
    if metric is not None and isinstance(metric, dict) and "capacity" in metric:
        state["last_snapshot"] = {
            "capacity": metric["capacity"], "outbox": metric["outbox"], "budget": metric["budget"],
        }


def _alert_payload(reason, now, state, confirmed, attempts, controls, errors,
                   delivery, status_check, blocking, sender_runtime):
    return {
        "schema": "ai-filter-staged-restore-alert-v1", "requested_at": now,
        "stopped_at": now if confirmed else None, "reason": reason,
        "stage": state["stage"] if state else None, "confirmed": confirmed,
        "status": "stopped" if confirmed else STOP_UNCONFIRMED, "attempts": attempts,
        "action": ("gate closed, STOP latch set, all feeds disabled; no auto-resume"
                   if confirmed else
                   "STOP_UNCONFIRMED: stop requested but actual gate/latch/feeds/status/sender are not all verified; alarm remains active"),
        "states": controls, "errors": errors, "delivery": delivery,
        "capacity_status": status_check, "blocking": blocking,
        "sender_runtime": sender_runtime,
    }


def abort(state, reason, now, metric=None):
    now = int(time.time()) if now is None else int(now)
    try:
        first_report = close_gate(reason, now)
    except Exception as exc:
        first_report = {"errors": {"close_gate": type(exc).__name__}}
    if not isinstance(first_report, dict):
        first_report = {"errors": {"close_gate": "invalid_report"}}
    feed_error = None
    try:
        set_feeds([], ())
    except Exception as exc:
        feed_error = type(exc).__name__
        log(f"abort disable_feeds_failed reason={reason} error={feed_error}")
    evidence = _read_stop_evidence(reason, now)
    controls, blocking, containment, sender_produce, sender_claim = _stop_evaluation(evidence)
    attempts = 1
    if state is not None and isinstance(state.get("stop"), dict):
        attempts = int(state["stop"].get("attempts", 1)) + 1
    errors = {**first_report.get("errors", {}), **evidence["errors"]}
    if feed_error:
        errors["feeds"] = feed_error
    stop_record = {
        "reason": reason, "requested_at": now, "confirmed": False,
        "confirmed_at": None, "containment_confirmed": containment,
        "evidence_persisted": False, "attempts": attempts,
        "states": controls, "writes": evidence["writes"], "errors": errors,
        "checks": {"config": evidence["config"], "latch": evidence["latch"], "gate": evidence["gate"]},
        "delivery": evidence["delivery"], "capacity_status": evidence["status"],
        "blocking": blocking, "sender_runtime": evidence["sender"],
        "sender": {"produce_allowed": sender_produce, "claim_allowed": sender_claim,
                   "gate_mode": evidence["gate"].get("mode"), "gate_fresh": evidence["gate"].get("fresh")},
    }
    alert = _alert_payload(reason, now, state, containment, attempts, controls, errors,
                           evidence["delivery"], evidence["status"], blocking, evidence["sender"])
    alert_written = False
    try:
        atomic_json(ALERT_PATH, alert)
        alert_written = True
    except Exception as exc:
        errors["alert"] = type(exc).__name__
        log(f"STOP_ALERT_WRITE_FAILED reason={reason} error={type(exc).__name__}")
    confirmed = bool(containment and alert_written)
    stop_record.update({"confirmed": confirmed, "confirmed_at": now if confirmed else None,
                        "evidence_persisted": bool(alert_written and state is not None)})
    alert = _alert_payload(reason, now, state, confirmed, attempts, controls, errors,
                           evidence["delivery"], evidence["status"], blocking, evidence["sender"])
    state_written = False
    saved_intent = state.get("resume_intent") if isinstance(state, dict) else None
    saved_failed = list(state.get("failed_resumes", [])) if isinstance(state, dict) else []
    if state is not None:
        _apply_stop_state(state, reason, now, confirmed, stop_record, metric)
        try:
            atomic_json(STATE_PATH, state)
            state_written = True
        except Exception as exc:
            errors["state"] = type(exc).__name__
            log(f"STOP_STATE_WRITE_FAILED reason={reason} error={type(exc).__name__}")
    final_confirmed = bool(confirmed and state_written)
    if not final_confirmed:
        stop_record.update({"confirmed": False, "confirmed_at": None,
                            "evidence_persisted": False})
        if state is not None:
            if saved_intent is not None:
                state["resume_intent"] = saved_intent
                state["failed_resumes"] = saved_failed
            _apply_stop_state(state, reason, now, False, stop_record, metric)
            try:
                atomic_json(STATE_PATH, state)
            except Exception as exc:
                log(f"STOP_STATE_WRITE_FAILED reason={reason} error={type(exc).__name__}")
        alert = _alert_payload(reason, now, state, False, attempts, controls, errors,
                               evidence["delivery"], evidence["status"], blocking, evidence["sender"])
        try:
            atomic_json(ALERT_PATH, alert)
        except Exception as exc:
            log(f"STOP_ALERT_WRITE_FAILED reason={reason} error={type(exc).__name__}")
    if final_confirmed:
        log(f"RESTORE_ABORT stage={state['stage'] if state else '?'} reason={reason} confirmed=true")
    else:
        log(f"RESTORE_ABORT_UNCONFIRMED stage={state['stage'] if state else '?'} reason={reason} "
            f"states={json.dumps(controls, sort_keys=True)}")
    return final_confirmed


def activate_scheduler(state, *, compose_path=None):
    compose_path = Path(MINIFLUX_COMPOSE if compose_path is None else compose_path)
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
    sender_id = _create_verify_start_sender(compose_path, check_health=True)
    if isinstance(state, dict):
        state["sender_container_id"] = sender_id
    return sender_id


def _create_verify_start_sender(compose_path, *, check_health):
    """Create stopped, verify its real gate config, start same id, re-verify."""
    result = run_system(["compose", "-f", str(compose_path), "up", "--no-start",
                         "--force-recreate", "--no-deps", "miniflux"],
                        capture_output=True, timeout=120)
    if result.returncode != 0:
        raise RuntimeError("miniflux recreate failed")
    check_now = int(time.time())
    pre = _require_sender_gate(check_now, expected_running=False)
    _verify_rebuild_protection(int(time.time()))
    container_id = pre["container_id"]
    start_result = run_system(["start", container_id],
                              capture_output=True, timeout=120)
    if start_result.returncode != 0:
        raise RuntimeError("miniflux start failed")
    _require_sender_gate(int(time.time()), expected_running=True,
                         expected_id=container_id, container=container_id)
    if not check_health:
        return container_id
    for _ in range(30):
        try:
            if healthcheck_status("http://172.17.0.1:8888/healthcheck", timeout=3) == 200:
                return container_id
        except Exception:
            time.sleep(1)
    raise RuntimeError("miniflux health failed")


def wait_gate_open(now, timeout=45):
    deadline = now + timeout
    while time.time() < deadline:
        current = int(time.time())
        try:
            status = read_json_private(CAP_STATUS, 65536)
        except Exception:
            status = None
        gate = _read_gate_record(current)
        if (isinstance(status, dict) and status.get("gate") == "open"
                and status.get("level") in ("OK", "WARN")
                and type(status.get("sampled_at")) is int
                and -30 <= current - status["sampled_at"] <= 90
                and gate.get("valid") and gate.get("mode") == "open" and gate.get("fresh")):
            return status
        time.sleep(1)
    raise RuntimeError("capacity gate did not open")


@contextmanager
def controller_lock(wait=False):
    """Allow exactly one restore observer/resumer to own durable state writes."""
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = STATE_DIR / ".controller.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) & 0o077 == 0, "unsafe controller lock")
        if wait:
            fcntl.flock(fd, fcntl.LOCK_EX)
        else:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("another restore controller is active") from exc
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _resume_runtime_checks(plan, state, now, target_feeds):
    checks = {}
    try:
        checks["latch_absent"] = not CAP_LATCH.exists() and not CAP_LATCH.is_symlink()
    except Exception:
        checks["latch_absent"] = False
    config_check = _safe_read_config_mode()
    checks["config_open"] = bool(config_check.get("read") and config_check.get("valid")
                                 and config_check.get("mode") == "open")
    gate_check = _read_gate_record(now)
    checks["gate_open"] = bool(gate_check.get("read") and gate_check.get("valid")
                               and gate_check.get("mode") == "open" and gate_check.get("fresh")
                               and gate_check.get("sender_produce") and gate_check.get("sender_claim"))
    try:
        capacity = read_capacity_status(now)
        checks["capacity_ready"] = bool(
            capacity.get("gate") == "open" and capacity.get("level") in ("OK", "WARN")
            and capacity.get("held_quarantine_ok") is True and capacity.get("held_new") == 0
            and capacity.get("held_approved") == state.get("approved_held_count")
            and capacity.get("held_quarantine_sha256") == state.get("quarantine_sha256")
            and capacity.get("archive_failures", 0) == 0)
    except Exception:
        checks["capacity_ready"] = False
    try:
        outbox = collect_outbox_observation()
        enabled = sorted(int(x) for x in outbox.get("enabled_feeds", []))
        checks["feeds_enabled"] = enabled == sorted(target_feeds)
        checks["held_baseline"] = outbox.get("held") == state.get("approved_held_count")
    except Exception:
        checks["feeds_enabled"] = False
        checks["held_baseline"] = False
    try:
        budget = read_budget(now, plan["limits"])
        checks["budget_ready"] = bool(budget.get("ok") is True
                                      and budget.get("ratio", 1.0) < plan["limits"]["budget_warn_ratio"])
    except Exception:
        checks["budget_ready"] = False
    sender_container = state.get("sender_container_id") if isinstance(state, dict) else None
    sender = _sender_capacity_gate(now, container=sender_container)
    checks["sender_gate"] = bool(sender.get("valid") is True and sender.get("configured") is True
                                 and sender.get("running") is True)
    return checks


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
    latch_existed = CAP_LATCH.exists() or CAP_LATCH.is_symlink()
    if latch_existed:
        data = private_file_bytes(CAP_LATCH, 65536)
        atomic(backup_latch, data, 0o600)
        state["stop_latch_backup"] = str(backup_latch)
        state["stop_latch_sha256"] = hashlib.sha256(data).hexdigest()
    scheduler_changed = False
    try:
        _prepare_rebuild_protection("start_rebuild", now)
        sender_id = activate_scheduler(state)
        scheduler_changed = True
        check_now = int(time.time())
        _require_sender_gate(check_now, expected_running=True, expected_id=sender_id,
                             container=sender_id)
        _release_rebuild_protection(check_now)
        status = wait_gate_open(time.time())
        require(status.get("held_approved") == state["approved_held_count"]
                and status.get("held_new") == 0, "held changed during activation")
        enabled = set_feeds(plan["stages"][0]["feeds"], plan["stages"][-1]["feeds"])
        check_now = int(time.time())
        _require_sender_gate(check_now, expected_running=True, expected_id=sender_id,
                             container=sender_id)
        state["enabled_feeds"] = enabled
        _reset_observation_timing(state, check_now, await_first_sample=True)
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
                _create_verify_start_sender(Path(MINIFLUX_COMPOSE), check_health=False)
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


def _resume_restore_impl(plan, now=None, *, plan_path=PLAN_PATH):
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
    latch_existed = CAP_LATCH.exists() or CAP_LATCH.is_symlink()
    if latch_existed:
        data = private_file_bytes(CAP_LATCH, 65536)
        atomic(backup_latch, data, 0o600)
        state["resume_latch_backup"] = str(backup_latch)
        state["resume_latch_sha256"] = hashlib.sha256(data).hexdigest()
    scheduler_changed = False
    try:
        _prepare_rebuild_protection("resume_rebuild", now)
        sender_id = activate_scheduler(state)
        scheduler_changed = True
        check_now = int(time.time())
        _require_sender_gate(check_now, expected_running=True, expected_id=sender_id,
                             container=sender_id)
        _release_rebuild_protection(check_now)
        status = wait_gate_open(time.time())
        require(status.get("held_quarantine_ok") is True
                and status.get("held_new") == 0
                and status.get("held_approved") == state["approved_held_count"],
                "held changed during resume")
        enabled = set_feeds(plan["stages"][stage - 1]["feeds"], plan["stages"][-1]["feeds"])
        check_now = int(time.time())
        checks = _resume_runtime_checks(plan, state, check_now, enabled)
        require(all(checks.values()), "resumed runtime did not verify: " + ",".join(
            name for name, ok in sorted(checks.items()) if not ok))
        state.setdefault("resumes", []).append(prior)
        state.pop("resume_intent", None)
        state["last_resume_operation_id"] = intent["operation_id"]
        state.update({
            "status": "observing", "stopped_at": None, "stop_reason": None,
            "enabled_feeds": enabled, "stage_samples": 0, "stage_peaks": {},
            "consecutive": {}, "recent_503": [], "capacity_observation_errors": 0,
            "last_check_at": check_now, "last_log_check_at": check_now - 1, "last_snapshot": None,
        })
        _reset_observation_timing(state, check_now, await_first_sample=True)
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
                _create_verify_start_sender(Path(MINIFLUX_COMPOSE), check_health=False)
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


def resume_restore(plan, now=None, *, plan_path=PLAN_PATH):
    _require_watch_supervisor()
    with controller_lock(wait=True):
        _require_watch_supervisor()
        state = _resume_restore_impl(plan, now=now, plan_path=plan_path)
        if not _watch_supervisor_alive():
            abort(state, "supervisor_missing", int(time.time()))
            raise RuntimeError("restore supervisor disappeared during resume; stopped fail-closed")
        return state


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
    checks = _resume_runtime_checks(plan, state, now, target)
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
        _reset_observation_timing(state, now, await_first_sample=True)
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
        "stage_observed_seconds": 0, "stage_unverified_seconds": 0,
        "stage_timing_evidence": "verified_since_reset", "timing_migrated_at": now,
        "last_observation_at": now, "observation_anchor_at": now,
        "last_valid_sample_at": now,
        "stage_total_gap_seconds": 0, "stage_max_gap_seconds": 0,
        "stage_gaps": [], "stage_clock_anomalies": 0, "stage_gap_started_at": None,
        "stage_samples": 0, "stage_peaks": {}, "consecutive": {}, "recent_503": [],
        "last_log_check_at": now - 1, "last_check_at": now,
    })
    atomic_json(STATE_PATH, state)
    log(f"STAGE_ADVANCE stage={next_stage['stage']} feeds={enabled}")
    return "observing"


def _boot_id():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except Exception:
        return ""


def _watch_heartbeat_path():
    return STATE_DIR / ".watch-heartbeat.json"


def _proc_start(pid):
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
        tail = raw[raw.rfind(")") + 2:].split()
        return tail[19] if len(tail) > 19 else None
    except Exception:
        return None


def _write_watch_heartbeat(session_id):
    atomic_json(_watch_heartbeat_path(), {
        "session": session_id, "pid": os.getpid(),
        "boot_id": _boot_id(), "proc_start": _proc_start(os.getpid()),
        "monotonic": time.monotonic(),
    }, 0o600)


def _watch_supervisor_alive():
    try:
        value = read_json_private(_watch_heartbeat_path(), 4096)
        require(isinstance(value, dict) and type(value.get("pid")) is int and value["pid"] > 0
                and isinstance(value.get("session"), str) and value.get("boot_id") == _boot_id()
                and isinstance(value.get("monotonic"), (int, float))
                and not isinstance(value.get("monotonic"), bool), "watch heartbeat invalid")
        age = time.monotonic() - float(value["monotonic"])
        require(0 <= age <= 120, "watch heartbeat stale")
        try:
            os.kill(value["pid"], 0)
        except ProcessLookupError as exc:
            raise RuntimeError("watch process gone") from exc
        except PermissionError:
            pass
        if value.get("proc_start") is not None:
            require(_proc_start(value["pid"]) == value["proc_start"], "watch process identity changed")
        return True
    except RuntimeError:
        return False
    except Exception:
        return False


def _require_watch_supervisor():
    if not _watch_supervisor_alive():
        raise RuntimeError("no active staged restore supervisor; refusing unsupervised resume")


@contextmanager
def watch_singleton():
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = STATE_DIR / ".watch.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) & 0o077 == 0, "unsafe watcher lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another restore watcher is active") from exc
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _plan_matches_state(state, plan):
    if "stages_plan" in state and state["stages_plan"] != plan["stages"]:
        return False
    if "limits" in state and state["limits"] != plan["limits"]:
        return False
    if "approved_plan_sha256" in state:
        try:
            raw = private_file_bytes(PLAN_PATH, 65536)
        except FileNotFoundError:
            raw = None
        except Exception:
            return False
        if raw is not None and hashlib.sha256(raw).hexdigest() != state["approved_plan_sha256"]:
            return False
    return True


def _watch_observe_tick(plan, state, session_id, now, poll_seconds):
    if state.get("watch_instance") != session_id:
        _bind_watch_session(state, now, session_id)
        atomic_json(STATE_PATH, state)
    else:
        _ensure_observation_timing(state, now)
    try:
        metric = collect_metrics(state, now)
    except ObservationError as exc:
        if exc.reason.startswith("budget_"):
            _watch_abort(state, "budget_anomaly", now)
            return
        consecutive = state.setdefault("consecutive", {})
        consecutive["observation_error"] = consecutive.get("observation_error", 0) + 1
        _pause_observation(state, now)
        atomic_json(STATE_PATH, state)
        if consecutive["observation_error"] >= 2:
            _watch_abort(state, exc.reason, now)
        return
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
        if errors >= 2:
            _watch_abort(state, "capacity_observation_failed", now, metric)
        else:
            log(f"CAPACITY_SAMPLE_UNAVAILABLE stage={state['stage']} errors={errors}")
        return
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
        _watch_abort(state, reason, now, metric)
        return
    stage = plan["stages"][state["stage"] - 1]
    if int(state.get("stage_observed_seconds", 0)) >= stage["observe_seconds"]:
        atomic_json(STATE_PATH, state)
        result = advance_stage(plan, state, now)
        if result == STOP_UNCONFIRMED:
            _watch_abort(state, state.get("stop_reason") or "feed_enable_failed", now)
        return
    atomic_json(STATE_PATH, state)


def _watch_resuming_tick(plan, state, now):
    try:
        state = reconcile_resume(plan, state, now)
    except Exception as exc:
        log(f"RESUME_RECONCILE_ERROR error={type(exc).__name__}")
        existing = state.get("resume_intent") if isinstance(state.get("resume_intent"), dict) else {}
        state["resume_intent"] = {**existing, "phase": "unconfirmed", "failed_at": now}
        _watch_abort(state, "resume_interrupted", now)
        return
    if state.get("status") == STOP_UNCONFIRMED:
        _watch_abort(state, state.get("stop_reason") or "resume_interrupted", now)
        return
    if state.get("status") == "observing":
        log(f"RESUME_SUPERVISOR_TAKEOVER stage={state.get('stage')}")
    elif state.get("status") not in ("stopped", "complete"):
        log("watch invalid reconciled status")


def _watch_tick(plan, state, session_id, now, poll_seconds):
    if not isinstance(state, dict):
        log("watch waiting for armed restore state" if not STATE_PATH.exists() else "watch state invalid")
        return
    if not _plan_matches_state(state, plan):
        log("WATCH_PLAN_MISMATCH")
        if state.get("status") in ("observing", RESUMING, STOP_UNCONFIRMED):
            _watch_abort(state, "plan_changed", now)
        return
    status = state.get("status")
    if status == RESUMING:
        _watch_resuming_tick(plan, state, now)
        return
    if status in ("stopped", STOP_UNCONFIRMED):
        if status == STOP_UNCONFIRMED:
            reason = state.get("stop_reason") or "stop_unconfirmed"
            if _watch_abort(state, reason, now):
                log(f"watch terminal status=stopped reason={reason}")
        return
    if status == "observing":
        _watch_observe_tick(plan, state, session_id, now, poll_seconds)
        return
    if status == "complete":
        return
    log(f"watch terminal status={status}" if status else "watch invalid status")


def _watch_abort(state, reason, now, metric=None):
    try:
        confirmed = abort(state, reason, now, metric)
    except Exception as exc:
        log(f"WATCH_ABORT_FAILED reason={reason} error={type(exc).__name__}")
        return False
    if confirmed is True:
        return True
    return False


def _watch_impl(plan, *, poll_seconds=POLL_SECONDS, now_fn=time.time):
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    session_id = hashlib.sha256(f"{os.getpid()}:{time.monotonic_ns()}".encode()).hexdigest()[:32]
    while True:
        now = int(now_fn())
        try:
            _write_watch_heartbeat(session_id)
        except Exception as exc:
            log(f"WATCH_HEARTBEAT_FAILED error={type(exc).__name__}")
        try:
            with controller_lock():
                try:
                    state = read_json_private(STATE_PATH, 524288) if STATE_PATH.exists() else None
                except Exception:
                    state = None
                _watch_tick(plan, state, session_id, now, poll_seconds)
        except RuntimeError as exc:
            if "another restore controller" not in str(exc):
                raise
        time.sleep(poll_seconds)


def watch(plan, *, poll_seconds=POLL_SECONDS, now_fn=time.time):
    with watch_singleton():
        return _watch_impl(plan, poll_seconds=poll_seconds, now_fn=now_fn)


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
