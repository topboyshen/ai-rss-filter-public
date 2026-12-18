"""Staged, fail-closed feed restoration controller for AI-RSS-Filter.

Only the host runs this component. It observes the capacity interlock, Miniflux
outbox, receiver/receipt state, API 503 evidence and the approved daily model
budget; advances through the approved feed stages after clean observation
windows; and immediately closes the gate/latch and disables feeds on anomaly.
The deployed plan and its real feed grouping stay in the site configuration.
"""
from __future__ import annotations

import argparse
import base64
import calendar
import datetime
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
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


def stage_summary(state, now):
    return {
        "stage": state["stage"],
        "feeds": state["enabled_feeds"],
        "started_at": state["stage_started_at"],
        "finished_at": now,
        "observed_seconds": now - state["stage_started_at"],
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


def close_gate(reason):
    try:
        config = read_json_private(CAP_CONFIG, 65536)
        config["mode"] = "closed"
        atomic_json(CAP_CONFIG, config, 0o600)
    except Exception:
        pass
    try:
        atomic(CAP_LATCH, json.dumps({"time": int(time.time()), "reasons": [reason],
                                      "actor": "staged_restore"}, sort_keys=True).encode(), 0o600)
    except Exception:
        pass
    try:
        atomic(CAP_GATE, f"v1 {int(time.time())} closed\n".encode(), 0o644)
    except Exception:
        pass


def abort(state, reason, now, metric=None):
    close_gate(reason)
    try:
        set_feeds([], ())
    except Exception:
        log(f"abort disable_feeds_failed reason={reason}")
    if state is not None:
        state["status"] = "stopped"
        state["stopped_at"] = now
        state["stop_reason"] = reason
        state["last_check_at"] = now
        if metric is not None:
            state["last_snapshot"] = {
                "capacity": metric["capacity"], "outbox": metric["outbox"], "budget": metric["budget"],
            }
        atomic_json(STATE_PATH, state)
    alert = {"schema": "ai-filter-staged-restore-alert-v1", "stopped_at": now,
             "reason": reason, "stage": state["stage"] if state else None,
             "action": "gate closed, STOP latch set, all feeds disabled; no auto-resume"}
    atomic_json(ALERT_PATH, alert)
    log(f"RESTORE_ABORT stage={state['stage'] if state else '?'} reason={reason}")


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
    gate_changed = False
    try:
        activate_scheduler(state)
        scheduler_changed = True
        config = read_json_private(CAP_CONFIG, 65536)
        config["mode"] = "open"
        atomic_json(CAP_CONFIG, config, 0o600)
        gate_changed = True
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


def resume_restore(plan, now=None, *, plan_path=PLAN_PATH):
    """Resume an explicitly reviewed stopped controller at its existing stage."""
    validate_plan(plan)
    now = int(time.time()) if now is None else int(now)
    state = read_json_private(STATE_PATH, 524288)
    require(state.get("schema") == SCHEMA and state.get("status") == "stopped",
            "restore is not stopped")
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
        prior = {
            "stopped_at": state.get("stopped_at"),
            "stop_reason": state.get("stop_reason"),
            "stage": stage,
            "previous_stage_started_at": state.get("stage_started_at"),
            "previous_samples": state.get("samples"),
            "resumed_at": now,
        }
        state.setdefault("resumes", []).append(prior)
        state.update({
            "status": "observing", "stopped_at": None, "stop_reason": None,
            "enabled_feeds": enabled, "stage_started_at": now,
            "stage_samples": 0, "stage_peaks": {}, "consecutive": {},
            "recent_503": [], "capacity_observation_errors": 0,
            "stage_gap_started_at": None, "last_check_at": now,
            "last_log_check_at": now - 1, "last_snapshot": None,
        })
        atomic_json(STATE_PATH, state)
        log(f"STAGE_RESUME stage={stage} feeds={enabled} prior_stop={prior['stop_reason']}")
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
        if latch_existed:
            try:
                atomic(CAP_LATCH, private_file_bytes(backup_latch, 65536), 0o600)
            except Exception:
                pass
        raise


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
        abort(state, "feed_enable_failed", now)
        return "stopped"
    state.update({
        "stage": next_stage["stage"], "enabled_feeds": enabled,
        "stage_started_at": now, "stage_samples": 0, "stage_peaks": {},
        "consecutive": {}, "recent_503": [], "last_log_check_at": now - 1,
        "last_check_at": now,
    })
    atomic_json(STATE_PATH, state)
    log(f"STAGE_ADVANCE stage={next_stage['stage']} feeds={enabled}")
    return "observing"


def watch(plan, *, poll_seconds=POLL_SECONDS, now_fn=time.time):
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    while True:
        now = int(now_fn())
        if not STATE_PATH.exists():
            log("watch waiting for armed restore state")
            time.sleep(min(poll_seconds, 15))
            continue
        try:
            state = read_json_private(STATE_PATH, 524288)
        except Exception:
            log("watch state invalid")
            time.sleep(min(poll_seconds, 15))
            continue
        if state.get("status") in ("complete", "stopped"):
            log(f"watch terminal status={state.get('status')}")
            return 0
        if state.get("status") != "observing":
            log("watch invalid status")
            return 0
        try:
            metric = collect_metrics(state, now)
        except ObservationError as exc:
            if exc.reason.startswith("budget_"):
                abort(state, "budget_anomaly", now)
                return 0
            state["consecutive"] = state.get("consecutive", {})
            state["consecutive"]["observation_error"] = state["consecutive"].get("observation_error", 0) + 1
            state["last_check_at"] = now
            if state.get("stage_gap_started_at") is None:
                state["stage_gap_started_at"] = now
            atomic_json(STATE_PATH, state)
            if state["consecutive"]["observation_error"] >= 2:
                abort(state, exc.reason, now)
                return 0
            time.sleep(min(poll_seconds, 15))
            continue
        if capacity_sample_error(metric["capacity"]):
            errors = state.get("capacity_observation_errors", 0) + 1
            state["capacity_observation_errors"] = errors
            state["last_check_at"] = now
            if state.get("stage_gap_started_at") is None:
                state["stage_gap_started_at"] = now
            cap = metric["capacity"]
            state["last_snapshot"] = {
                "capacity": {k: cap.get(k) for k in
                             ("level", "gate", "reasons", "sampled_at", "latched", "requested")},
                "outbox": metric["outbox"], "budget": metric["budget"],
                "events_503": len(metric.get("events_503", [])),
                "capacity_error": metric.get("capacity_error"),
            }
            atomic_json(STATE_PATH, state)
            if errors >= 2:
                abort(state, "capacity_observation_failed", now, metric)
                return 0
            log(f"CAPACITY_SAMPLE_UNAVAILABLE stage={state['stage']} errors={errors}")
            time.sleep(min(poll_seconds, 15))
            continue
        if state.get("stage_gap_started_at") is not None:
            gap = max(0, now - int(state["stage_gap_started_at"]))
            state.pop("stage_gap_started_at", None)
            state["stage_started_at"] += gap
            log(f"OBSERVATION_RESUMED stage={state['stage']} gap_seconds={gap}")
        state["capacity_observation_errors"] = 0
        state["consecutive"]["observation_error"] = 0
        state["stage_samples"] = state.get("stage_samples", 0) + 1
        reason = update_observation(plan, state, metric, now)
        if reason:
            abort(state, reason, now, metric)
            return 0
        stage = plan["stages"][state["stage"] - 1]
        if now - state["stage_started_at"] >= stage["observe_seconds"]:
            atomic_json(STATE_PATH, state)
            result = advance_stage(plan, state, now)
            if result in ("complete", "stopped"):
                return 0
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
