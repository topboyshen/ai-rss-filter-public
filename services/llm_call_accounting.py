"""Durable idempotent accounting for physical LLM calls.

A disabled budget still needs a reliable call log.  This private journal is
written before an SDK dispatch and updated with the response/accounting payload
before the SQLite transaction runs.  If SQLite is busy or the process dies,
the same physical call can be replayed without calling the model again; the
call_uid uniqueness check prevents duplicate ledger rows, budget deductions,
refunds or api_stats increments after a lost acknowledgement.
"""
from __future__ import annotations

import json
import logging
import math
import os
import stat
import tempfile
import time
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

SCHEMA = 1
MAX_PENDING = 2048
MAX_BYTES = 16 * 1024 * 1024
MAX_RECORD_BYTES = 256 * 1024
MAX_STR = 512
DISPATCH_STALE_SECONDS = 3600
UNKNOWN_RETENTION_SECONDS = 7 * 24 * 60 * 60
_FORBIDDEN_KEYS = frozenset({
    "messages", "content", "prompt", "summary", "title", "api_key", "authorization",
    "headers", "request", "body", "raw",
})


class AccountingUnavailable(OSError):
    """The durable pre-dispatch accounting record could not be written."""


def directory() -> Path:
    try:
        from db.database import DB_PATH
        path = Path(DB_PATH)
    except Exception:
        path = Path(os.environ.get("AI_FILTER_DB_PATH", "/app/data/cache.db"))
    return path.parent / "llm_call_accounting"


def _private_directory(path: Path) -> None:
    if path.is_symlink():
        raise OSError("accounting directory is a symlink")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.is_dir():
        raise OSError("accounting path is not a directory")
    path.chmod(0o700)


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _now(value=None) -> float:
    value = time.time() if value is None else value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError("invalid accounting time")
    return float(value)


def _safe_str(value, limit=MAX_STR) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or any(char in value for char in "\x00\r\n"):
        raise ValueError("invalid accounting string")
    return value[:limit]


def _safe_int(value, minimum=0, maximum=10**15) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValueError("invalid accounting integer")
    return value


def _safe_number(value, *, allow_none=False) -> float:
    if value is None and allow_none:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError("invalid accounting number")
    return float(value)


def _reservation_payload(reservation):
    if reservation is None:
        return None
    try:
        day, tokens, cost = reservation.day, reservation.tokens, reservation.cost
    except AttributeError:
        try:
            day, tokens, cost = reservation["day"], reservation["tokens"], reservation["cost"]
        except (KeyError, TypeError) as exc:
            raise ValueError("invalid budget reservation") from exc
    return {
        "day": _safe_int(day),
        "tokens": _safe_int(tokens),
        "cost": _safe_number(cost),
    }


def _attempt_payload(metadata, reservation) -> dict:
    metadata = dict(metadata or {})
    result = {
        "timestamp": _safe_int(int(time.time())),
        "purpose": _safe_str(metadata.get("purpose", ""), 64),
        "backend_name": _safe_str(metadata.get("backend_name", ""), 128),
        "model_name": _safe_str(metadata.get("model_name", ""), 256),
        "request_id": _safe_str(metadata.get("request_id", ""), 128),
        "attempt_kind": _safe_str(metadata.get("attempt_kind", ""), 16),
        "response_mode": _safe_str(metadata.get("response_mode", ""), 16),
        "format_retry": bool(metadata.get("format_retry", False)),
        "strategy_version": _safe_str(metadata.get("strategy_version", ""), 512),
        "processing_id": _safe_str(metadata.get("processing_id", ""), 128),
        "article_key": _safe_str(metadata.get("article_key", ""), 128),
        "budget_reservation": _reservation_payload(reservation),
    }
    return result


def _result_payload(result: dict) -> dict:
    result = dict(result or {})
    return {
        "success": bool(result.get("success", False)),
        "error_type": _safe_str(result.get("error_type", ""), 128),
        "prompt_tokens": _safe_int(result.get("prompt_tokens", 0)),
        "completion_tokens": _safe_int(result.get("completion_tokens", 0)),
        "total_tokens": _safe_int(result.get("total_tokens", 0)),
        "reported_total_tokens": result.get("reported_total_tokens"),
        "model_name": _safe_str(result.get("model_name", ""), 128),
        "estimated_cost": _safe_number(result.get("estimated_cost", 0.0) or 0.0),
        "cost_known": result.get("cost_known"),
        "latency_ms": _safe_int(result.get("latency_ms", 0)),
        "usage_status": _safe_str(result.get("usage_status", "legacy"), 16),
        "state": "result_pending",
    }


def _validate(record, *, key=None) -> dict:
    if not isinstance(record, dict) or type(record.get("schema")) is not int or record.get("schema") != SCHEMA:
        raise ValueError("unknown accounting schema")
    call_uid = record.get("call_uid")
    if not isinstance(call_uid, str) or not 32 <= len(call_uid) <= 64 or any(
        char not in "0123456789abcdef" for char in call_uid
    ):
        raise ValueError("invalid call identity")
    if key is not None and key != call_uid:
        raise ValueError("accounting identity mismatch")
    state = record.get("state")
    if state not in {"dispatched", "result_pending", "unknown"}:
        raise ValueError("invalid accounting state")
    attempt = record.get("attempt")
    if not isinstance(attempt, dict):
        raise ValueError("missing attempt metadata")
    if set(attempt) - {
        "timestamp", "purpose", "backend_name", "model_name", "request_id",
        "attempt_kind", "response_mode", "format_retry", "strategy_version",
        "processing_id", "article_key", "budget_reservation",
    }:
        raise ValueError("unexpected accounting attempt key")
    for key_name in ("purpose", "backend_name", "model_name", "request_id", "attempt_kind",
                     "response_mode", "strategy_version", "processing_id", "article_key"):
        _safe_str(attempt.get(key_name, ""), MAX_STR)
    if "budget_reservation" in attempt and attempt["budget_reservation"] is not None:
        reservation = attempt["budget_reservation"]
        if not isinstance(reservation, dict) or set(reservation) != {"day", "tokens", "cost"}:
            raise ValueError("invalid accounting reservation")
        _safe_int(reservation["day"])
        _safe_int(reservation["tokens"])
        _safe_number(reservation["cost"])
    if "result" in record:
        result = record["result"]
        if not isinstance(result, dict) or set(result) - {
            "success", "error_type", "prompt_tokens", "completion_tokens", "total_tokens",
            "reported_total_tokens", "model_name", "estimated_cost", "cost_known", "latency_ms", "usage_status", "state",
        }:
            raise ValueError("unexpected accounting result key")
        _safe_int(result.get("prompt_tokens", 0))
        _safe_int(result.get("completion_tokens", 0))
        _safe_int(result.get("total_tokens", 0))
        if result.get("reported_total_tokens") is not None:
            _safe_int(result["reported_total_tokens"])
        _safe_str(result.get("model_name", ""), 128)
        _safe_number(result.get("estimated_cost", 0.0))
        _safe_int(result.get("latency_ms", 0))
        _safe_str(result.get("error_type", ""), 128)
        _safe_str(result.get("usage_status", "legacy"), 16)
    else:
        if state == "result_pending":
            raise ValueError("missing accounting result")
    created, updated = _now(record.get("created_at")), _now(record.get("updated_at"))
    if updated < created:
        raise ValueError("invalid accounting time ordering")
    if "pid" in record and type(record["pid"]) is not int:
        raise ValueError("invalid accounting pid")
    if "reason" in record:
        _safe_str(record.get("reason"), 128)
    return record


def _encode(record: dict) -> bytes:
    raw = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("accounting record too large")
    return raw


def _write(path: Path, record: dict) -> None:
    raw = _encode(_validate(record, key=path.stem))
    fd, temporary = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as output:
            fd = -1
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        if fd >= 0:
            os.close(fd)
        if os.path.exists(temporary):
            os.unlink(temporary)


def _read(path: Path) -> dict:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("accounting record is not a regular file")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("accounting record is not a regular file")
        raw = source.read(MAX_RECORD_BYTES + 1)
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("accounting record too large")
    return _validate(json.loads(raw), key=path.stem)


def _paths(directory: Path) -> list[Path]:
    if directory.is_symlink():
        raise OSError("accounting directory is a symlink")
    if not directory.exists():
        return []
    paths = []
    for path in directory.iterdir():
        if path.suffix == ".json" and len(path.stem) == 32 and all(
            char in "0123456789abcdef" for char in path.stem
        ):
            paths.append(path)
    return sorted(paths)


def _inventory(directory: Path) -> tuple[int, int]:
    paths = _paths(directory)
    total = 0
    for path in paths:
        try:
            total += path.lstat().st_size
        except OSError:
            pass
    return len(paths), total


class _Lock:
    def __init__(self, directory: Path):
        _private_directory(directory)
        self.path = directory / ".accounting.lock"
        self.fd = None

    def __enter__(self):
        import fcntl
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.fchmod(self.fd, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *_exc):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def begin_call(metadata, reservation, *, call_uid=None, now=None) -> str:
    """Persist a dispatched-call marker before the SDK request is made."""
    uid = call_uid or uuid.uuid4().hex
    if not isinstance(uid, str) or len(uid) != 32 or any(char not in "0123456789abcdef" for char in uid):
        raise AccountingUnavailable("invalid call identity")
    timestamp = _now(now)
    record = _validate({
        "schema": SCHEMA, "call_uid": uid, "state": "dispatched",
        "pid": os.getpid(), "created_at": timestamp, "updated_at": timestamp,
        "attempt": _attempt_payload(metadata, reservation),
    })
    directory_path = directory()
    path = directory_path / f"{uid}.json"
    try:
        with _Lock(directory_path):
            if path.exists():
                raise AccountingUnavailable("accounting identity already exists")
            count, total = _inventory(directory_path)
            if count >= MAX_PENDING or total + len(_encode(record)) > MAX_BYTES:
                raise AccountingUnavailable("accounting capacity full")
            _write(path, record)
    except (OSError, ValueError) as exc:
        if isinstance(exc, AccountingUnavailable):
            raise
        raise AccountingUnavailable("accounting pre-dispatch write failed") from exc
    return uid


def mark_result(call_uid: str, result: dict, *, now=None) -> bool:
    """Persist the response/usage/accounting payload before SQLite logging."""
    directory_path = directory()
    path = directory_path / f"{call_uid}.json"
    try:
        with _Lock(directory_path):
            if not path.exists():
                return False
            record = _read(path)
            if record["state"] not in {"dispatched", "result_pending"}:
                return record["state"] == "result_pending"
            record = dict(record)
            record["result"] = _result_payload(result)
            record["state"] = "result_pending"
            record["updated_at"] = max(_now(now), record["updated_at"])
            _write(path, record)
            return True
    except (OSError, ValueError, TypeError):
        return False


def remove(call_uid: str) -> bool:
    """Delete one settled accounting marker after SQLite confirmed it."""
    directory_path = directory()
    path = directory_path / f"{call_uid}.json"
    if not path.exists() and not path.is_symlink():
        return True
    try:
        with _Lock(directory_path):
            try:
                path.unlink()
                _sync_directory(directory_path)
            except FileNotFoundError:
                pass
            return True
    except OSError:
        return False


def record_to_kwargs(record: dict) -> dict:
    """Rebuild the database.log_llm_call arguments from a durable marker."""
    attempt = record["attempt"]
    result = record.get("result") or {}
    reservation = attempt.get("budget_reservation")
    reservation_obj = None
    if reservation is not None:
        from db.llm_budget import Reservation
        reservation_obj = Reservation(reservation["day"], reservation["tokens"], reservation["cost"])
    return {
        "purpose": attempt["purpose"], "backend_name": attempt["backend_name"],
        "model_name": result.get("model_name") or attempt["model_name"],
        "prompt_tokens": result.get("prompt_tokens", 0),
        "reported_total_tokens": result.get("reported_total_tokens"),
        "completion_tokens": result.get("completion_tokens", 0),
        "total_tokens": result.get("total_tokens", 0),
        "estimated_cost": result.get("estimated_cost", 0.0),
        "latency_ms": result.get("latency_ms", 0), "success": bool(result.get("success")),
        "error_type": result.get("error_type", ""), "strategy_version": attempt["strategy_version"],
        "request_id": attempt["request_id"], "attempt_kind": attempt["attempt_kind"],
        "response_mode": attempt["response_mode"], "format_retry": bool(attempt["format_retry"]),
        "usage_status": result.get("usage_status", "unavailable"),
        "cost_known": result.get("cost_known"),
        "processing_id": attempt["processing_id"], "article_key": attempt["article_key"],
        "budget_reservation": reservation_obj, "call_uid": record["call_uid"],
    }


def _pid_alive(pid) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def recover_pending(*, log_fn=None, now=None, mark_unknown=True) -> dict:
    """Settle durable result markers; never resumes or retries a model call."""
    now = _now(now)
    directory_path = directory()
    summary = {"logged": 0, "pending": 0, "dispatched": 0, "unknown": 0,
               "invalid": 0, "failed": 0, "unresolved": 0}
    if not directory_path.exists():
        return summary
    try:
        paths = _paths(directory_path)
    except OSError:
        summary["failed"] = 1
        return summary
    for path in paths:
        try:
            record = _read(path)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, TypeError):
            summary["invalid"] += 1
            continue
        state = record["state"]
        if state == "result_pending":
            handled = False
            if log_fn is not None:
                try:
                    log_fn(record_to_kwargs(record))
                    handled = True
                except Exception:
                    summary["failed"] += 1
            if handled:
                remove(record["call_uid"])
                summary["logged"] += 1
            else:
                summary["pending"] += 1
        elif state == "dispatched":
            stale = now - record.get("created_at", now) >= DISPATCH_STALE_SECONDS
            if mark_unknown and (not _pid_alive(record.get("pid")) or stale):
                updated = dict(record)
                updated["state"] = "unknown"
                updated["reason"] = "dispatched_result_unknown"
                updated["updated_at"] = max(now, record["updated_at"])
                try:
                    _write(path, updated)
                    summary["unknown"] += 1
                    logger.warning("[LLM] unresolved physical call marker retained")
                except (OSError, ValueError):
                    summary["failed"] += 1
            else:
                summary["dispatched"] += 1
        elif state == "unknown":
            summary["unknown"] += 1
            if now - record.get("updated_at", now) >= UNKNOWN_RETENTION_SECONDS:
                summary["unresolved"] += 1
    return summary


def recover_with_database(*, now=None) -> dict:
    """Replay durable result markers idempotently into SQLite."""
    directory_path = directory()
    if not directory_path.exists():
        return {"logged": 0, "pending": 0, "dispatched": 0, "unknown": 0,
                "invalid": 0, "failed": 0, "unresolved": 0}
    from db import database

    def log_fn(payload):
        database.log_llm_call(**payload)

    return recover_pending(log_fn=log_fn, now=now)


def overview(*, now=None) -> dict:
    now = _now(now)
    directory_path = directory()
    result = {"total": 0, "dispatched": 0, "result_pending": 0, "unknown": 0,
              "invalid": 0, "bytes": 0, "max_pending": MAX_PENDING, "max_bytes": MAX_BYTES}
    try:
        paths = _paths(directory_path)
    except OSError:
        result["unreadable"] = 1
        return result
    for path in paths:
        try:
            size = path.lstat().st_size
            record = _read(path)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, TypeError):
            result["invalid"] += 1
            result["total"] += 1
            continue
        result["total"] += 1
        result["bytes"] += size
        result[record["state"]] += 1
    return result
