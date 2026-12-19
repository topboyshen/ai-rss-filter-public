"""Local capacity interlock for the standalone Miniflux sender.

The host provides only short lived permits. No feed changes, delivery, approval,
database writes or automatic reopening of a stopped producer occur here.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time

MIB = 1024**2
MAX_BYTES = 256 * MIB
ARCHIVE_BYTES = 2 * 1024 * MIB
SAMPLE_LOCK_WAIT_S = 15
ALIAS_RESERVE = 3 * (8 * MIB + 16384 + 2048)
STATE = Path("/var/lib/ai-filter-capacity")
PRIVATE = STATE / "private"
CONFIG = Path("/etc/ai-filter/handoff-capacity.json")
SPOOL = Path("/root/ai-rss-filter/data/webhook_spool")
QUARANTINE = Path("/etc/ai-filter/historical-held-quarantine.json")
MAX_QUARANTINE_BYTES = 8 * MIB
HELD_FIELDS = (
    "delivery_id", "body_sha256", "body_digest", "body_bytes", "user_id",
    "feed_id", "entry_id", "target_url", "signature", "contract", "state",
    "attempts", "created_at", "next_attempt_at", "lease_token", "lease_until",
    "acked_at", "last_error",
)
PG = "miniflux-postgres-1"
SENDER = "miniflux-miniflux-1"
WORKER = "ai-rss-filter-ai-filter-worker-1"
API = "ai-rss-filter-ai-filter-api-1"
HEX = re.compile(r"[0-9a-f]{64}")
SQL = """
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '3s';
SET LOCAL lock_timeout = '1s';
WITH messages AS (
 SELECT state, attempts, created_at, acked_at,
        octet_length(body)+octet_length(target_url)+octet_length(contract)+1024 AS charge
 FROM public.webhook_outbox LIMIT 49153
), legacy AS (
 SELECT octet_length(body)+octet_length(target_url)+octet_length(contract)+1024 AS charge
 FROM public.webhook_legacy_originals LIMIT 49153
)
SELECT json_build_object(
 'db', json_build_array(current_database(),(SELECT system_identifier::text FROM pg_control_system()),
     'public.webhook_outbox'::regclass::oid::bigint,'public.webhook_legacy_originals'::regclass::oid::bigint),
 'rows',count(*)+(SELECT count(*) FROM legacy),'legacy',(SELECT count(*) FROM legacy),
 'charged_bytes',coalesce(sum(charge),0)+(SELECT coalesce(sum(charge),0) FROM legacy),
 'pending',count(*) FILTER (WHERE state='pending'), 'inflight',count(*) FILTER (WHERE state='inflight'),
 'acked',count(*) FILTER (WHERE state='acked'), 'held',count(*) FILTER (WHERE state='held'),
 'exhausted_held',count(*) FILTER (WHERE state='held' AND attempts>=20),
 'oldest_unacked_s',coalesce(extract(epoch from now()-min(created_at)
    FILTER (WHERE state<>'acked'))::bigint,0),
 'cleanup_due',count(*) FILTER (WHERE state='acked' AND acked_at<now()-interval '7 days'),
 'cleanup_lag_s',greatest(0,extract(epoch from now()-min(acked_at)
    FILTER (WHERE state='acked')-interval '7 days')::bigint),
 'max_attempts',coalesce(max(attempts) FILTER (WHERE state IN ('pending','inflight')),0),
 'last_day_rows',count(*) FILTER (WHERE created_at>=now()-interval '24 hours'),
 'last_day_bytes',coalesce(sum(charge) FILTER (WHERE created_at>=now()-interval '24 hours'),0),
 'feeds',(SELECT count(*) FROM public.feeds),
 'enabled_feeds',(SELECT count(*) FROM public.feeds WHERE NOT disabled),
 'held_rows',coalesce((SELECT json_agg(r ORDER BY r->>'delivery_id') FROM (
   SELECT json_build_object(
    'delivery_id',delivery_id,'body_sha256',body_sha256,
    'body_digest',encode(sha256(body),'hex'),'body_bytes',octet_length(body),
    'user_id',user_id,'feed_id',feed_id,'entry_id',entry_id,
    'target_url',target_url,'signature',signature,'contract',contract,
    'state',state,'attempts',attempts,
    'created_at',to_char(created_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
    'next_attempt_at',to_char(next_attempt_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
    'lease_token',lease_token,
    'lease_until',CASE WHEN lease_until IS NULL THEN NULL ELSE to_char(lease_until AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"') END,
    'acked_at',CASE WHEN acked_at IS NULL THEN NULL ELSE to_char(acked_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"') END,
    'last_error',last_error
   ) r FROM public.webhook_outbox WHERE state='held'
 ) q),'[]'::json)) FROM messages;
COMMIT;
"""


def require(ok, message="capacity evidence unavailable"):
    if not ok:
        raise ValueError(message)


def run(*args, data=None, timeout=6, max_output=65536):
    result = subprocess.run(["/usr/bin/docker", *args], input=data, capture_output=True,
                            check=True, timeout=timeout)
    require(len(result.stdout) <= max_output)
    return result.stdout


def sender_sample():
    raw = run("exec", "-i", PG, "psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1",
              "-U", "miniflux", "-d", "miniflux", data=SQL.encode(), max_output=2 * MIB)
    value = json.loads(raw)
    require(value["rows"] == sum(value[k] for k in ("pending", "inflight", "acked", "held", "legacy")))
    require(all(type(v) is int and v >= 0 for k, v in value.items() if k not in ("db", "held_rows")))
    require(isinstance(value.get("held_rows"), list) and len(value["held_rows"]) == value["held"])
    return value


def _canonical_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _held_row_hash(row):
    require(isinstance(row, dict) and set(row) == set(HELD_FIELDS), "held row fields mismatch")
    return hashlib.sha256(_canonical_bytes(row)).hexdigest()


def _read_private_bytes(path, max_bytes):
    before = private(path)
    require(0 < before.st_size <= max_bytes)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        current = os.fstat(fd)
        require((current.st_dev, current.st_ino, current.st_uid, current.st_mode, current.st_size)
                == (before.st_dev, before.st_ino, before.st_uid, before.st_mode, before.st_size))
        data = os.read(fd, max_bytes + 1)
        after = os.fstat(fd)
        require(len(data) == current.st_size
                and (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                == (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns))
        return data
    finally:
        os.close(fd)


def load_quarantine(config):
    expected = config.get("held_quarantine_sha256")
    require(isinstance(expected, str) and HEX.fullmatch(expected), "held quarantine hash missing")
    path = Path(config.get("held_quarantine_path", str(QUARANTINE)))
    data = _read_private_bytes(path, MAX_QUARANTINE_BYTES)
    require(hashlib.sha256(data).hexdigest() == expected, "held quarantine manifest hash mismatch")
    try:
        document = json.loads(data)
    except (ValueError, UnicodeError):
        raise ValueError("held quarantine manifest invalid json")
    require(isinstance(document, dict)
            and set(document) == {"schema", "created_at", "authorization", "state", "count",
                                  "total_body_bytes", "identities_sha256", "rows"}
            and document["schema"] == "ai-filter-historical-held-quarantine-v1"
            and document["state"] == "held", "held quarantine manifest schema mismatch")
    rows = document["rows"]
    require(isinstance(rows, list) and document["count"] == len(rows)
            and 0 < len(rows) <= 1000, "held quarantine row count invalid")
    require(all(type(value) is int and value >= 0
                for value in (document["count"], document["total_body_bytes"]))
            and document["total_body_bytes"] == sum(row.get("body_bytes", -1) for row in rows),
            "held quarantine totals invalid")
    by_id = {}
    for row in rows:
        require(isinstance(row, dict) and set(row) == set(HELD_FIELDS) | {"row_sha256"},
                "held quarantine row fields mismatch")
        for key in ("delivery_id", "body_sha256", "body_digest", "signature", "row_sha256"):
            require(isinstance(row[key], str) and HEX.fullmatch(row[key]), "held quarantine hash format")
        require(row["body_sha256"] == row["body_digest"] == row["delivery_id"]
                and row["state"] == "held" and row["attempts"] == 20,
                "held quarantine identity mismatch")
        require(type(row["user_id"]) is int and type(row["feed_id"]) is int
                and type(row["entry_id"]) is int and type(row["body_bytes"]) is int
                and row["body_bytes"] > 0
                and isinstance(row["target_url"], str) and isinstance(row["contract"], str)
                and isinstance(row["last_error"], str) and isinstance(row["created_at"], str)
                and isinstance(row["next_attempt_at"], str)
                and (row["lease_token"] is None or isinstance(row["lease_token"], str))
                and (row["lease_until"] is None or isinstance(row["lease_until"], str))
                and (row["acked_at"] is None or isinstance(row["acked_at"], str)),
                "held quarantine row types invalid")
        material = {key: row[key] for key in HELD_FIELDS}
        require(_held_row_hash(material) == row["row_sha256"], "held quarantine row hash mismatch")
        require(row["delivery_id"] not in by_id, "held quarantine duplicate identity")
        by_id[row["delivery_id"]] = row
    require([row["delivery_id"] for row in rows] == sorted(by_id),
            "held quarantine rows not canonical order")
    identities = hashlib.sha256(_canonical_bytes(rows)).hexdigest()
    require(identities == document["identities_sha256"], "held quarantine identities hash mismatch")
    return {"sha": expected, "count": len(rows), "by_id": by_id}


def verify_held_quarantine(values, config):
    rows = values.pop("held_rows", None)
    if not isinstance(rows, list):
        rows = []
    try:
        manifest = load_quarantine(config)
    except Exception:
        return dict(held_quarantine_ok=False, held_manifest_invalid=True,
                    held_identity_mismatch=False, held_approved=0,
                    held_new=values["held"], held_quarantine_sha256="")
    db_rows = {}
    malformed = False
    for row in rows:
        try:
            require(isinstance(row, dict) and set(row) == set(HELD_FIELDS),
                    "held sample fields mismatch")
            require(all(isinstance(row[key], str) and HEX.fullmatch(row[key])
                        for key in ("delivery_id", "body_sha256", "body_digest", "signature")),
                    "held sample hash format")
            require(row["body_sha256"] == row["body_digest"] == row["delivery_id"]
                    and row["state"] == "held" and row["attempts"] == 20,
                    "held sample identity mismatch")
            row_sha = _held_row_hash(row)
            require(row["delivery_id"] not in db_rows, "held sample duplicate")
            db_rows[row["delivery_id"]] = row_sha
        except Exception:
            malformed = True
    manifest_hashes = {identity: row["row_sha256"] for identity, row in manifest["by_id"].items()}
    new_ids = set(db_rows) - set(manifest_hashes)
    missing_ids = set(manifest_hashes) - set(db_rows)
    mismatched = [identity for identity in set(db_rows) & set(manifest_hashes)
                  if db_rows[identity] != manifest_hashes[identity]]
    approved = len(set(db_rows) & set(manifest_hashes)) - len(mismatched)
    identity_mismatch = malformed or bool(missing_ids) or bool(mismatched) or len(rows) != values["held"]
    return dict(held_quarantine_ok=(not identity_mismatch and not new_ids),
                held_manifest_invalid=False, held_identity_mismatch=identity_mismatch,
                held_approved=max(0, approved), held_new=len(new_ids),
                held_quarantine_sha256=manifest["sha"])


def private(path, directory=False):
    info = path.lstat()
    require(info.st_uid == os.getuid() and not info.st_mode & 0o077)
    require(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return info


def binding(spool, db):
    info = private(spool, True)
    return hashlib.sha256(json.dumps([info.st_dev, info.st_ino, db]).encode()).hexdigest()


def header(path):
    meta = private(path)
    require(0 < meta.st_size <= 8 * MIB)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb", buffering=1024) as stream:
        line = stream.readline(1024)
        require(line.endswith(b",\n") and os.fstat(stream.fileno()).st_ino == meta.st_ino)
    row = json.loads(line[:-2] + b"}")
    require(set(row) == {"delivery_id", "primary_delivery_id", "task_digest", "_reserved_bytes"})
    require(row["delivery_id"] == path.stem and all(HEX.fullmatch(row[k]) for k in row if k != "_reserved_bytes"))
    n = row["_reserved_bytes"]
    require(type(n) is int and meta.st_size * 2 <= n <= MAX_BYTES)
    return row


def hot_sample(spool):
    receipts = spool / "receipts"
    private(receipts, True)
    records = reserved = active = 0
    for path in receipts.iterdir():
        if path.name in ("tasks", "alias-intents"):
            private(path, True)
            continue
        require(path.suffix == ".json" and records < 4096)
        reserved += header(path)["_reserved_bytes"]
        records += 1
    aliases = receipts / "alias-intents"
    if aliases.exists():
        for idx, path in enumerate(aliases.iterdir()):
            require(idx < records and path.suffix == ".json" and (receipts / path.name).is_file())
    for folder in (spool, spool / "inflight"):
        private(folder, True)
        for path in folder.glob("*.json"):
            private(path)
            active += 1
            require(active <= 128)
    disk = os.statvfs(spool)
    return dict(hot_records=records, reserved_bytes=reserved, active=active,
                free_bytes=disk.f_frsize * disk.f_bavail)


def archive_sample(spool):
    root = spool / "receipt-archive"
    marker = spool / ".receipt-archive-v1"
    if not root.exists():
        require(not root.is_symlink() and not marker.exists() and not marker.is_symlink())
        return dict(tombstones=0, archive_bytes=0, recovery_due=False)
    require(private(marker).st_size < 64 and marker.read_bytes() == b"webhook-receipt-archive-v1\n")
    private(root, True)
    path = root / "receipts.sqlite3"
    size = private(path).st_size
    require(0 < size <= ARCHIVE_BYTES)
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
    try:
        connection.execute("PRAGMA trusted_schema=OFF")
        require(connection.execute("PRAGMA user_version").fetchone()[0] == 1)
        count = connection.execute("SELECT count(*) FROM tombstones").fetchone()[0]
        recovery = connection.execute("SELECT count(*) FROM cleanup").fetchone()[0]
    finally:
        connection.close()
    return dict(tombstones=count, archive_bytes=size, recovery_due=bool(recovery))


def sample(spool=SPOOL):
    values = sender_sample()
    values["binding"] = binding(spool, values.pop("db"))
    lock = spool / ".lock"
    private(lock)
    with os.fdopen(os.open(lock, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        deadline = time.monotonic() + SAMPLE_LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                require(time.monotonic() < deadline)
                time.sleep(0.1)
        values.update(hot_sample(spool))
        values.update(archive_sample(spool))
    return values


def check_images(config):
    result = run("inspect", "--format",
                 '{{.Image}} {{.State.Running}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}',
                 SENDER, API, WORKER, PG).decode().splitlines()
    require(len(result) == 4)
    for line, role in zip(result, ("sender", "receiver", "receiver", "postgres")):
        image, running, health = line.split()
        require(image == config[role] and running == "true" and health == ("none" if role == "sender" else "healthy"))


def evaluate(values, max_rows):
    require(type(max_rows) is int and 5000 <= max_rows <= 49152)
    approved = values.get("held_approved", 0)
    require(type(approved) is int and 0 <= approved <= values["held"],
            "held quarantine accounting invalid")
    new_held = values["held"] - approved
    pressure = {
        "sender_rows": (values["rows"], max_rows), "sender_bytes": (values["charged_bytes"], MAX_BYTES),
        "receiver_rows": (values["hot_records"], 4096), "receiver_bytes": (values["reserved_bytes"], MAX_BYTES),
        "queue": (values["active"], 128), "archive": (values["archive_bytes"], ARCHIVE_BYTES),
    }
    if new_held + values["legacy"]:
        pressure["held_new"] = (new_held + values["legacy"], 1000)
    used = {k: n * 10000 // cap for k, (n, cap) in pressure.items()}
    stops = sorted(k for k in used if used[k] >= 9000)
    critical = sorted(k for k in used if used[k] >= 8000)
    warnings = sorted(k for k in used if used[k] >= 7000)
    if values["recovery_due"]:
        stops.append("archive_recovery")
    if values.get("held_manifest_invalid"):
        stops.append("held_manifest_invalid")
    if values.get("held_identity_mismatch"):
        stops.append("held_identity_mismatch")
    if new_held:
        stops.append("new_held")
    if values["legacy"]:
        stops.append("held_present")
    if values["cleanup_lag_s"] >= 3600:
        critical.append("cleanup_stalled")
    if values["max_attempts"] >= 10:
        stops.append("retry_pressure")
    if values["free_bytes"] < 2 * 1024 * MIB:
        stops.append("disk_floor")
    # Stop claiming before a full queue or a new alias causes a failed POST.
    # A single poll must also cover traffic that was already queued at the sender.
    outstanding = values["inflight"] + values["pending"]
    if (values["hot_records"] + outstanding >= 4096 or
            values["reserved_bytes"] + ALIAS_RESERVE + 8 * MIB >= MAX_BYTES or
            values["active"] + outstanding >= 128):
        stops.append("drain_headroom")
    blocked = any(k in stops for k in ("disk_floor", "archive", "archive_recovery", "receiver_rows", "receiver_bytes",
                                       "queue", "retry_pressure", "drain_headroom", "new_held",
                                       "held_manifest_invalid", "held_identity_mismatch"))
    reasons = sorted(set(warnings + critical + stops))
    level = "STOP" if stops else "CRIT" if critical else "WARN" if warnings else "OK"
    mode = "closed" if blocked else "drain" if stops else "open"
    eta = [max(0, cap - n) * 86400 // rate for n, cap, rate in (
        (values["rows"], max_rows, values["last_day_rows"]),
        (values["charged_bytes"], MAX_BYTES, values["last_day_bytes"]),
        (values["hot_records"], 4096, values["last_day_rows"])) if rate]
    return dict(level=level, reasons=reasons, basis_points=used, proposed=mode,
                no_cleanup_eta_s=min(eta, default=None), max_rows=max_rows)


def atomic(path, content, mode=0o600):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        fd = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(name).unlink(missing_ok=True)


GATE_LINE = re.compile(rb"v1 (0|[1-9][0-9]*) (open|closed|drain)\n")


@contextmanager
def gate_lock():
    path = STATE / ".gate.lock"
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except FileNotFoundError:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) & 0o077 == 0)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _existing_gate():
    try:
        path = STATE / "gate"
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) & 0o022 == 0 and 0 < info.st_size <= 64)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            raw = os.read(fd, 65)
        finally:
            os.close(fd)
        match = GATE_LINE.fullmatch(raw)
        if match is None:
            return None, None
        return match.group(2).decode("ascii"), int(match.group(1))
    except Exception:
        return None, None


def _write_gate_locked(mode, stamp):
    require(mode in ("closed", "drain", "open"))
    atomic(STATE / "gate", f"v1 {stamp} {mode}\n".encode(), 0o644)


def write_gate(mode, stamp):
    with gate_lock():
        _write_gate_locked(mode, stamp)


def archive_batch(config):
    check_images(config)
    command = ("import json; from services.webhook_queue import archive_completed_receipts;"
               "print(json.dumps(archive_completed_receipts(batch_size=32)))")
    result = run("exec", WORKER, "python", "-B", "-c", command, timeout=30)
    response = json.loads(result)
    require(response["enabled"] is True and 0 <= response["archived"] <= 32)
    return response["archived"]


def cycle(config, now, previous):
    values = sample()
    if "held_quarantine_sha256" in config or values["held"]:
        values.update(verify_held_quarantine(values, config))
    else:
        values.pop("held_rows", None)
        values.update(held_quarantine_ok=True, held_manifest_invalid=False,
                      held_identity_mismatch=False, held_approved=0, held_new=0,
                      held_quarantine_sha256="")
    require(values["binding"] == config["binding"])
    check_images(config)
    control = config["mode"]
    require(control in ("closed", "drain", "open"))
    decision = evaluate(values, config["max_rows"])
    archive_due = values["recovery_due"] or values["hot_records"] >= 2000 or values["reserved_bytes"] >= 128 * MIB
    if previous.get("tombstones", 0) > values["tombstones"]:
        raise ValueError("archive count regressed")
    failures = previous.get("archive_failures", 0)
    lag_since = (previous.get("archive_due_since") or now) if archive_due else 0
    archived = 0
    if archive_due and config["archive"] is True:
        require(values["archive_bytes"] < ARCHIVE_BYTES and values["free_bytes"] >= 2 * 1024 * MIB)
        try:
            archived = archive_batch(config)
        except Exception:
            failures += 1
            decision.update(level="STOP", proposed="closed")
            decision["reasons"].append("archive_failure")
        if archived:
            lag_since = now
    if archive_due and now - lag_since > 300:
        decision.update(level="STOP", proposed="closed")
        decision["reasons"].append("archive_stalled")
    return dict(values, **decision, sampled_at=now, requested=control, archived=archived,
                archive_due_since=lag_since, archive_enabled=config["archive"] is True,
                archive_failures=failures)


def publish(report, *, latch_on_stop=True):
    with gate_lock():
        stamp = int(report["sampled_at"])
        latch = PRIVATE / "STOP"
        latch_present = latch.exists() or latch.is_symlink()
        if report["level"] == "STOP" and latch_on_stop and not latch_present:
            atomic(latch, json.dumps(dict(time=stamp, reasons=report["reasons"])).encode())
            latch_present = True
        try:
            config = json.loads(CONFIG.read_bytes())
            config_mode = config.get("mode") if isinstance(config, dict) else None
        except Exception:
            config_mode = None
        existing_mode, existing_stamp = _existing_gate()
        mode = min((report["requested"], report["proposed"]), key=("closed", "drain", "open").index)
        level = report["level"]
        reasons = list(report.get("reasons") or [])
        skip_write = False
        if latch_present or config_mode == "closed":
            mode = "closed"
            if latch_present and level != "STOP":
                level = "STOP"
            if latch_present and "operator_review" not in reasons:
                reasons.append("operator_review")
        elif (existing_mode == "closed" and existing_stamp is not None
              and stamp <= existing_stamp):
            mode = "closed"
            skip_write = True
        report.update(level=level, reasons=reasons, gate=mode, latched=latch_present)
        atomic(PRIVATE / "status.json", (json.dumps(report, sort_keys=True) + "\n").encode())
        if not skip_write:
            _write_gate_locked(mode, stamp)


def watch():
    previous = {}
    status = PRIVATE / "status.json"
    write_gate("closed", int(time.time()))
    if status.exists():
        private(status)
        previous = json.loads(status.read_bytes())
    while True:
        now = int(time.time())
        try:
            private(CONFIG)
            report = cycle(json.loads(CONFIG.read_bytes()), now, previous)
            require(0 <= int(time.time()) - now < 45)
        except Exception as error:
            write_gate("closed", int(time.time()))
            report = dict(sampled_at=now, level="STOP", reasons=["sample_" + type(error).__name__],
                          requested="closed", proposed="closed", archive_failures=previous.get("archive_failures", 0),
                          tombstones=previous.get("tombstones", 0), held_approved=0, held_new=0,
                          held_quarantine_ok=False, held_manifest_invalid=False,
                          held_identity_mismatch=False, held_quarantine_sha256="")
        # A transient sampling error fails closed at the gate, but does not
        # create an operator STOP latch; two consecutive errors make the
        # restore controller abort and set that latch. Persistent real STOP
        # decisions still latch normally.
        sampling_error = any(isinstance(r, str) and r.startswith("sample_")
                             for r in report.get("reasons", []))
        publish(report, latch_on_stop=not sampling_error)
        if (report["level"], report["reasons"]) != (previous.get("level"), previous.get("reasons")):
            print(report["level"], report["gate"], *report["reasons"], flush=True)
        previous = report
        time.sleep(15)


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["--sample"]:
        print(json.dumps(sample(), sort_keys=True))
    elif sys.argv[1:] == ["--watch"]:
        watch()
    else:
        raise SystemExit("use --sample or --watch")
