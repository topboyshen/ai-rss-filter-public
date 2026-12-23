"""Bounded private staging for overflow inputs the continuation journal cannot admit.

The continuation journal is a rollback-sensitive, strictly inventoried
directory.  When it is full (or temporarily unavailable) an overflow input is
staged in a separate sibling directory before the feed result is discarded.
Each staged record carries only the minimal frozen scoring input, its durable
strategy/link identity and the spent attempt/retry metadata.  Staging never
starts a model call: the normal continuation batch promotes due records into
the strict journal once capacity is available, and promotion is idempotent by
identity.  Expired/contract-changed records lose their payload and stay visible
as tombstones; unresolved work is never silently evicted.
"""
from __future__ import annotations

import copy
import json
import logging
import math
import os
import stat
import tempfile
import time
from pathlib import Path

from services import natural_score_continuations as journal

logger = logging.getLogger(__name__)

SCHEMA = 1
MAX_RECORDS = 1024
MAX_BYTES = 32 * 1024 * 1024
MAX_RECORD_BYTES = 256 * 1024
TTL_SECONDS = journal.TTL_SECONDS
TOMBSTONE_RETENTION_SECONDS = 7 * TTL_SECONDS
ACTIVE_STATES = frozenset({"staged"})
TERMINAL_STATES = frozenset({"expired", "contract_changed", "invalid"})
_REASON_MAX = 64


def staging_directory() -> Path:
    # Sibling of the continuation journal and reconciliation state, never
    # inside the journal directory scanned by strict inventory/cutover tools.
    return journal.journal_directory().parent / "overflow_staging"


def _now(value=None) -> float:
    value = time.time() if value is None else value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError("invalid staging time")
    return float(value)


def _private_directory(path: Path) -> None:
    if path.is_symlink():
        raise ValueError("staging directory is a symlink")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.is_dir():
        raise ValueError("staging path is not a directory")
    path.chmod(0o700)


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _safe_reason(value) -> str:
    text = str(value or "").strip()
    if not text:
        return "unknown"
    if len(text) > _REASON_MAX or any(char not in "abcdefghijklmnopqrstuvwxyz0123456789_" for char in text):
        return "unknown"
    return text


def _validate(record, *, key=None) -> dict:
    if not isinstance(record, dict) or type(record.get("schema")) is not int or record.get("schema") != SCHEMA:
        raise ValueError("unknown staging schema")
    strategy, link, actual_key = journal.identity(record.get("strategy_version"), record.get("link"))
    if record.get("article_key") != actual_key or (key is not None and key != actual_key):
        raise ValueError("staging identity mismatch")
    state = record.get("state")
    if state not in ACTIVE_STATES | TERMINAL_STATES:
        raise ValueError("unknown staging state")
    created, updated = _now(record.get("created_at")), _now(record.get("updated_at"))
    next_at = _now(record.get("next_attempt_at"))
    if updated < created or next_at < created:
        raise ValueError("invalid staging time ordering")
    attempts = record.get("initial_attempts")
    if type(attempts) is not int or not 0 <= attempts <= journal.MAX_ATTEMPTS:
        raise ValueError("invalid staging attempt count")
    if "retry_at" in record and record["retry_at"] is not None:
        _now(record["retry_at"])
    result = {
        "schema": SCHEMA, "article_key": actual_key, "strategy_version": strategy,
        "link": link, "state": state, "created_at": created, "updated_at": updated,
        "next_attempt_at": next_at, "initial_attempts": attempts,
        "reason": _safe_reason(record.get("reason")),
        "isolated": bool(record.get("isolated", False)),
    }
    if type(record.get("isolated", False)) is not bool:
        raise ValueError("invalid staging isolation flag")
    if record.get("retry_at") is not None:
        result["retry_at"] = _now(record["retry_at"])
    if state in ACTIVE_STATES:
        payload = record.get("payload")
        journal._payload(payload)
        if payload.get("link", link) != link:
            raise ValueError("staging payload link does not match identity")
        result["payload"] = copy.deepcopy(payload)
        if "frozen_result" in record:
            frozen = record["frozen_result"]
            journal._safe_value(frozen)
            result["frozen_result"] = copy.deepcopy(frozen)
    elif "payload" in record or "frozen_result" in record:
        raise ValueError("terminal staging record must not retain article input")
    if state in TERMINAL_STATES and record.get("stop_reason") is not None:
        result["stop_reason"] = _safe_reason(record.get("stop_reason"))
    raw = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("staging record byte limit exceeded")
    return result


def _encoded(record: dict) -> bytes:
    raw = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("staging record byte limit exceeded")
    return raw


def _read(path: Path) -> dict:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("staging record is not a regular file")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("staging record is not a regular file")
        raw = source.read(MAX_RECORD_BYTES + 1)
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("staging record byte limit exceeded")
    data = json.loads(raw)
    return _validate(data, key=path.stem)


def _write(path: Path, record: dict) -> None:
    raw = _encoded(_validate(record, key=path.stem))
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


def _paths(directory: Path) -> list[Path]:
    if directory.is_symlink():
        raise ValueError("staging directory is a symlink")
    if not directory.exists():
        return []
    result = []
    for path in directory.iterdir():
        if path.suffix != ".json":
            continue
        if not journal._is_key(path.stem):
            continue
        result.append(path)
        if len(result) > MAX_RECORDS + 1:
            raise ValueError("staging capacity exceeded")
    return sorted(result)


def _inventory(directory: Path) -> tuple[int, int]:
    count = total = 0
    for path in _paths(directory):
        count += 1
        try:
            total += path.lstat().st_size
        except OSError:
            pass
    quarantine = directory / ".quarantine"
    if quarantine.is_dir() and not quarantine.is_symlink():
        for path in quarantine.iterdir():
            if path.suffix != ".json":
                continue
            count += 1
            try:
                total += path.lstat().st_size
            except OSError:
                pass
    return count, total


def _lock_path(directory: Path) -> Path:
    return directory / ".lock"


def lookup(strategy: str, link: str) -> dict | None:
    """Read-only lookup without creating any directory or file."""
    strategy, link, key = journal.identity(strategy, link)
    directory = staging_directory()
    path = directory / f"{key}.json"
    if not path.exists() and not path.is_symlink():
        return None
    try:
        return _read(path)
    except (OSError, ValueError, TypeError):
        return None


def stage(strategy: str, link: str, payload: dict, *, initial_attempts=0, retry_at=None,
          reason="capacity_full", frozen_result=None, isolated=False) -> str:
    """Persist one minimal input before the caller discards it; idempotent."""
    try:
        strategy, link, key = journal.identity(strategy, link)
        journal._payload(payload)
        if payload.get("link", link) != link:
            return "invalid"
        initial_attempts = int(initial_attempts or 0)
        if not 0 <= initial_attempts <= journal.MAX_ATTEMPTS:
            return "invalid"
        if retry_at is not None:
            retry_at = _now(retry_at)
        now = _now()
        record = _validate({
            "schema": SCHEMA, "article_key": key, "strategy_version": strategy,
            "link": link, "state": "staged", "created_at": now, "updated_at": now,
            "next_attempt_at": retry_at if retry_at is not None and retry_at > now else now,
            "initial_attempts": initial_attempts, "reason": _safe_reason(reason),
            "isolated": bool(isolated),
            "payload": copy.deepcopy(payload),
            **({"frozen_result": copy.deepcopy(frozen_result)} if frozen_result is not None else {}),
            **({"retry_at": retry_at} if retry_at is not None else {}),
        }, key=key)
        raw = _encoded(record)
    except (ValueError, TypeError, OverflowError, RecursionError):
        return "invalid"
    # Do not stage an identity the strict journal already owns (including
    # tombstoned terminal identities).  A busy/missing journal read still
    # allows staging; promotion rechecks idempotently.
    try:
        with journal.locked_record(strategy, link) as existing:
            if existing is not None:
                return "duplicate"
    except journal.ContinuationInvalid:
        return "invalid"
    except journal.ContinuationBusy:
        pass
    except OSError:
        pass
    directory = staging_directory()
    path = directory / f"{key}.json"
    try:
        _private_directory(directory)
        with journal._lock(_lock_path(directory)):
            if path.exists() or path.is_symlink():
                try:
                    existing = _read(path)
                except (OSError, ValueError, TypeError):
                    return "invalid"
                if (frozen_result is not None and existing["state"] == "staged"
                        and existing.get("frozen_result") is None
                        and existing["payload"] == payload):
                    updated = dict(existing)
                    updated["frozen_result"] = copy.deepcopy(frozen_result)
                    updated["initial_attempts"] = max(initial_attempts, existing["initial_attempts"])
                    updated["updated_at"] = max(now, existing["updated_at"])
                    updated["next_attempt_at"] = updated["updated_at"]
                    _write(path, updated)
                    return "stored"
                return "duplicate"
            count, total = _inventory(directory)
            if count >= MAX_RECORDS or total + len(raw) > MAX_BYTES:
                return "full"
            _write(path, record)
        return "stored"
    except ValueError:
        return "invalid"
    except OSError:
        return "unavailable"


def remove(strategy: str, link: str) -> bool:
    """Remove one staged handoff after the strict journal confirmed ownership."""
    strategy, link, key = journal.identity(strategy, link)
    directory = staging_directory()
    path = directory / f"{key}.json"
    if not path.exists() and not path.is_symlink():
        return True
    if directory.is_symlink():
        raise ValueError("staging directory is a symlink")
    _private_directory(directory)
    with journal._lock(_lock_path(directory)):
        try:
            if path.is_symlink() or (path.exists() and not stat.S_ISREG(path.lstat().st_mode)):
                return False
            path.unlink()
            _sync_directory(directory)
            return True
        except FileNotFoundError:
            return True


def _remove_if_unchanged(path: Path, expected: bytes | None = None) -> bool:
    try:
        if expected is not None and path.read_bytes() != expected:
            return False
        path.unlink()
        _sync_directory(path.parent)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _quarantine(directory: Path, path: Path) -> bool:
    target_dir = directory / ".quarantine"
    try:
        if target_dir.is_symlink():
            return False
        target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        target_dir.chmod(0o700)
        target = target_dir / path.name
        if target.exists() or target.is_symlink():
            return False
        os.replace(path, target)
        os.chmod(target, 0o600)
        _sync_directory(target_dir)
        _sync_directory(directory)
        return True
    except OSError:
        return False


def _finish(path: Path, record: dict, state: str, *, now: float, stop_reason: str) -> bool:
    record = dict(record)
    record.pop("payload", None)
    record.pop("frozen_result", None)
    record["state"] = state
    record["updated_at"] = max(now, record["updated_at"])
    record["stop_reason"] = stop_reason
    try:
        _write(path, record)
        return True
    except (OSError, ValueError):
        return False


def promote(strategy: str, *, limit=64, now=None, isolated=None) -> dict:
    """Move due staged records into the strict journal, bounded per call.

    No model call, database access or network work happens here.  A record is
    removed only after the journal confirmed stored/duplicate; a crash between
    both steps is harmless because journal admission is identity-idempotent.
    """
    if not isinstance(strategy, str) or not strategy.strip():
        raise ValueError("current strategy is required")
    if type(limit) is not int or not 0 <= limit <= MAX_RECORDS:
        raise ValueError("invalid staging promotion limit")
    strategy, now = strategy.strip(), _now(now)
    directory = staging_directory()
    result = {
        "staged": 0, "promoted": 0, "duplicate": 0, "expired": 0,
        "contract_changed": 0, "invalid": 0, "full": 0, "errors": 0,
        "remaining": 0,
    }
    if not directory.exists():
        return result
    if directory.is_symlink():
        raise ValueError("staging directory is a symlink")
    try:
        paths = _paths(directory)
    except (OSError, ValueError):
        result["errors"] = 1
        return result
    processed = 0
    for path in paths:
        if processed >= limit:
            break
        try:
            record = _read(path)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, TypeError):
            if _quarantine(directory, path):
                result["invalid"] += 1
            else:
                result["errors"] += 1
            continue
        state = record["state"]
        if isolated is not None and bool(record.get("isolated", False)) != bool(isolated):
            continue
        if state in TERMINAL_STATES:
            if now - record["updated_at"] >= TOMBSTONE_RETENTION_SECONDS:
                try:
                    path.unlink()
                    _sync_directory(directory)
                except OSError:
                    result["errors"] += 1
            continue
        if record["strategy_version"] != strategy:
            if _finish(path, record, "contract_changed", now=now, stop_reason="contract_changed"):
                result["contract_changed"] += 1
                logger.warning("[NaturalOverflowStaging] staged input stopped after strategy change")
            else:
                result["errors"] += 1
            continue
        if now - record["created_at"] >= TTL_SECONDS:
            if _finish(path, record, "expired", now=now, stop_reason="staging_ttl_exceeded"):
                result["expired"] += 1
                logger.warning("[NaturalOverflowStaging] staged input expired; automatic scoring stopped")
            else:
                result["errors"] += 1
            continue
        if record["next_attempt_at"] > now:
            continue
        processed += 1
        result["staged"] += 1
        expected = path.read_bytes()
        try:
            target_isolated = bool(record.get("isolated", False))
            if "frozen_result" in record:
                outcome = journal.enqueue_pending_result(
                    strategy, record["link"], record["payload"], record["frozen_result"],
                    initial_attempts=record["initial_attempts"], retry_at=record.get("retry_at"),
                    isolated=target_isolated,
                )
            else:
                outcome = journal.enqueue(
                    strategy, record["link"], record["payload"], record["initial_attempts"],
                    retry_at=record.get("retry_at"), isolated=target_isolated,
                )
        except OSError:
            result["errors"] += 1
            continue
        if outcome in {"stored", "duplicate"}:
            if _remove_if_unchanged(path, expected):
                result["promoted" if outcome == "stored" else "duplicate"] += 1
            else:
                result["errors"] += 1
        elif outcome in {"full", "invalid", "unadmitted"}:
            result[outcome] += 1
        else:
            result["errors"] += 1
    try:
        result["remaining"] = len(_paths(directory))
    except (OSError, ValueError):
        result["remaining"] = 0
        result["errors"] += 1
    return result


def overview(strategy=None, *, now=None, directory=None) -> dict:
    """Read-only inventory counts; never creates files or mutates expiry."""
    now = _now(now)
    directory = Path(directory) if directory is not None else staging_directory()
    result = {
        "total": 0, "staged": 0, "expired": 0, "contract_changed": 0,
        "invalid": 0, "quarantined": 0, "due": 0, "bytes": 0,
        "max_records": MAX_RECORDS, "max_bytes": MAX_BYTES,
        "unreadable": 0,
    }
    try:
        paths = _paths(directory)
    except (OSError, ValueError):
        result["unreadable"] = 1
        return result
    wanted = str(strategy).strip() if isinstance(strategy, str) and strategy.strip() else ""
    for path in paths:
        try:
            size = path.lstat().st_size
            data = _read(path)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, TypeError):
            result["unreadable"] += 1
            result["total"] += 1
            continue
        result["total"] += 1
        result["bytes"] += size
        state = data["state"]
        result[state] += 1
        if state == "staged" and (not wanted or data["strategy_version"] == wanted):
            if data["next_attempt_at"] <= now and now - data["created_at"] < TTL_SECONDS:
                result["due"] += 1
    quarantine = directory / ".quarantine"
    if quarantine.is_dir() and not quarantine.is_symlink():
        for path in quarantine.iterdir():
            if path.suffix == ".json" and journal._is_key(path.stem):
                result["quarantined"] += 1
                result["total"] += 1
    return result
