"""Bounded private journal for continuing an unfinished natural-feed score.

This module does not import the processor, start workers, open the database, or
call a model. A caller must hold ``locked_record`` while reserving an attempt
and while using a frozen result. Missing records are read without creating any
files. All identity locks are nonblocking; contention is never a fresh budget.
"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import logging
import math
import os
import stat
import tempfile
import threading
import time
import weakref
from contextlib import contextmanager, nullcontext
from pathlib import Path

from core.article_identity import bound_identity_url, reader_article_url

logger = logging.getLogger(__name__)

SCHEMA = 1
MAX_ACTIVE_RECORDS = 128
MAX_RECORDS = 8192
MAX_RECORD_BYTES = 256 * 1024
MAX_ATTEMPTS = 3
TTL_SECONDS = 24 * 60 * 60
TOMBSTONE_RETENTION_SECONDS = 7 * TTL_SECONDS
ACTIVE_STATES = frozenset({"pending", "running", "commit_pending"})
TERMINAL_STATES = frozenset({"completed", "expired", "contract_changed", "exhausted", "invalid"})
MISSING_VERDICT_STATE = "invalid"
MISSING_VERDICT_STOP_REASON = "missing_cached_verdict"
MISSING_VERDICT_DETAILS = frozenset({
    "missing_cached_verdict", "ambiguous_title", "missing_title", "future_title_only",
    "invalid_title_snapshot", "missing_event", "unverifiable_verdict", "invalid_score",
})
_PAYLOAD_KEYS = frozenset({
    "title", "link", "summary", "prompt", "feed_url", "few_shot_context", "published",
    "published_parsed", "updated_parsed", "source_date", "published_precision",
    "published_at", "first_seen_at", "reader_url",
})
_FORBIDDEN_KEYS = frozenset({"cfg", "config", "api_key", "authorization", "headers", "messages"})
_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS = weakref.WeakValueDictionary()


class ContinuationBusy(OSError):
    """Another execution owns this journal or record; do not run the model."""


class ContinuationInvalid(OSError):
    """An unknown, malformed, oversized or inconsistent record is retained."""


ISOLATED_DIRECTORY = ".scrapling-context"
PAUSE_DIRECTORY = ".pause-state"


def journal_directory() -> Path:
    fallback = Path(__file__).resolve().parents[1] / "data" / "cache.db"
    return Path(os.environ.get("AI_FILTER_DB_PATH") or fallback).parent / "natural_score_continuations"


def isolated_directory() -> Path:
    return journal_directory() / ISOLATED_DIRECTORY


def _record_directories() -> list[Path]:
    root = journal_directory()
    return [root, root / ISOLATED_DIRECTORY]


def _record_directory_for_link(strategy: str, link: str) -> Path:
    _strategy, _link, key = identity(strategy, link)
    root = journal_directory()
    if os.path.lexists(root / ISOLATED_DIRECTORY / f"{key}.json"):
        return root / ISOLATED_DIRECTORY
    return root


def _pause_path(strategy: str, link: str, feed_url: str = "") -> Path:
    _strategy, _link, _key = identity(strategy, link)
    source = str(feed_url or "").strip()
    pause_key = hashlib.sha256(
        f"{_link}\0{_strategy}\0{source}".encode()
    ).hexdigest()
    return journal_directory() / PAUSE_DIRECTORY / f"{pause_key}.json"


def _read_pause(
    strategy: str, link: str, feed_url: str = "",
) -> tuple[float, float | None]:
    path = _pause_path(strategy, link, feed_url)
    if not os.path.lexists(path):
        return 0.0, None
    if path.is_symlink():
        raise ContinuationInvalid("pause state is a symlink")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(data, dict)
                or set(data) != {"accumulated_seconds", "paused_at", "updated_at"}):
            raise ContinuationInvalid("pause state invalid")
        accumulated = _now(data["accumulated_seconds"])
        paused_at = None if data["paused_at"] is None else _now(data["paused_at"])
        _now(data["updated_at"])
        return accumulated, paused_at
    except ContinuationInvalid:
        raise
    except (OSError, ValueError, TypeError, UnicodeError) as exc:
        raise ContinuationInvalid("pause state invalid") from exc


def _write_pause(
    strategy: str, link: str, feed_url: str, accumulated: float,
    paused_at, now: float,
) -> None:
    path = _pause_path(strategy, link, feed_url)
    directory = path.parent
    _private_directory(directory)
    raw = _encoded({
        "accumulated_seconds": float(max(0.0, accumulated)),
        "paused_at": paused_at,
        "updated_at": float(now),
    })
    fd, name = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as output:
            fd = -1
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, path)
        _sync_directory(directory)
    finally:
        if fd >= 0:
            os.close(fd)
        if os.path.exists(name):
            os.unlink(name)


def mark_paused(
    strategy: str, link: str, now: float | None = None, *, feed_url: str = "",
) -> None:
    now = _now(now)
    accumulated, paused_at = _read_pause(strategy, link, feed_url)
    if paused_at is None:
        _write_pause(strategy, link, feed_url, accumulated, now, now)


def release_pause(
    strategy: str, link: str, now: float | None = None, *, feed_url: str = "",
) -> None:
    now = _now(now)
    accumulated, paused_at = _read_pause(strategy, link, feed_url)
    if paused_at is None:
        return
    _write_pause(
        strategy, link, feed_url,
        accumulated + max(0.0, now - paused_at), None, now,
    )


def _pause_status(data: dict, now: float) -> tuple[float, float | None]:
    feed_url = str((data.get("payload") or {}).get("feed_url") or "")
    return _read_pause(
        str(data.get("strategy_version") or ""), str(data.get("link") or ""), feed_url,
    )


def effective_age(data: dict, now: float) -> float:
    accumulated, paused_at = _pause_status(data, now)
    age = float(now) - float(data["created_at"]) - accumulated
    if paused_at is not None:
        age -= max(0.0, float(now) - paused_at)
    return max(0.0, age)


def sync_pause_state(strategy: str, enabled_urls, disabled_urls, *, now=None) -> None:
    now = _now(now)
    enabled = {str(url) for url in enabled_urls if url}
    disabled = {str(url) for url in disabled_urls if url}
    for directory in _record_directories():
        for path in _paths(directory):
            try:
                data = _read(path)
            except (FileNotFoundError, ContinuationInvalid):
                continue
            if data["state"] in TERMINAL_STATES or data.get("manual_review"):
                continue
            feed_url = str((data.get("payload") or {}).get("feed_url") or "")
            if feed_url in disabled:
                mark_paused(data["strategy_version"], data["link"], now, feed_url=feed_url)
            elif feed_url in enabled:
                release_pause(data["strategy_version"], data["link"], now, feed_url=feed_url)


def _remove_pause(strategy: str, link: str, feed_url: str = "") -> None:
    path = _pause_path(strategy, link, feed_url)
    directory = path.parent
    try:
        if os.path.lexists(path) and not path.is_symlink():
            path.unlink()
            _sync_directory(directory)
    except OSError:
        pass
    try:
        if (directory.is_dir() and not directory.is_symlink()
                and not any(directory.iterdir())):
            directory.rmdir()
    except OSError:
        pass


def identity(strategy: str, link: str) -> tuple[str, str, str]:
    if not isinstance(strategy, str) or not isinstance(link, str):
        raise ContinuationInvalid("invalid identity type")
    strategy, link = strategy.strip(), link.strip()
    if not strategy or len(strategy) > 512 or not link or len(link) > 2048:
        raise ContinuationInvalid("invalid identity length")
    key = hashlib.sha256(f"{link}\0{strategy}".encode()).hexdigest()
    return strategy, link, key


def _now(value=None) -> float:
    value = time.time() if value is None else value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ContinuationInvalid("invalid journal time")
    return float(value)


def _private_directory(path: Path) -> None:
    if path.is_symlink():
        raise ContinuationInvalid("journal directory is a symlink")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.is_dir():
        raise ContinuationInvalid("journal path is not a directory")
    path.chmod(0o700)


@contextmanager
def _lock(path: Path):
    with _LOCKS_GUARD:
        lock = _THREAD_LOCKS.setdefault(str(path), threading.Lock())
    if not lock.acquire(blocking=False):
        raise ContinuationBusy("continuation thread lock busy")
    fd = None
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ContinuationBusy("continuation process lock busy") from error
        # A sweeper can unlink an old lock after open() and before flock().
        # Only the owner of the current directory entry may use the record.
        try:
            current = path.lstat()
        except FileNotFoundError as error:
            raise ContinuationBusy("continuation lock was retired") from error
        if not os.path.samestat(os.fstat(fd), current):
            raise ContinuationBusy("continuation lock was replaced")
        yield
    finally:
        if fd is not None:
            os.close(fd)
        lock.release()


def _safe_value(value, depth=0) -> None:
    if depth > 30:
        raise ContinuationInvalid("record nesting exceeds limit")
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float) and math.isfinite(value):
        return
    if isinstance(value, list):
        for item in value:
            _safe_value(item, depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or key.lower() in _FORBIDDEN_KEYS:
                raise ContinuationInvalid("unsupported or sensitive record key")
            _safe_value(item, depth + 1)
        return
    raise ContinuationInvalid("record must contain finite JSON values")


def _encoded(value) -> bytes:
    _safe_value(value)
    try:
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError) as error:
        raise ContinuationInvalid("record serialization failed") from error
    if len(raw) > MAX_RECORD_BYTES:
        raise ContinuationInvalid("record byte limit exceeded; input was not truncated")
    return raw


def _payload(value) -> None:
    if not isinstance(value, dict) or not set(value).issubset(_PAYLOAD_KEYS):
        raise ContinuationInvalid("invalid payload fields")
    for key in ("title", "summary", "prompt", "feed_url"):
        if not isinstance(value.get(key), str):
            raise ContinuationInvalid("missing or invalid payload string")
    if not value["title"].strip() or not value["prompt"].strip() or not value["feed_url"].strip():
        raise ContinuationInvalid("empty required payload string")
    if "few_shot_context" in value and not isinstance(value["few_shot_context"], str):
        raise ContinuationInvalid("invalid few-shot context")
    if "link" in value and not isinstance(value["link"], str):
        raise ContinuationInvalid("invalid payload link")
    if "reader_url" in value:
        target = value["reader_url"]
        if (not isinstance(target, str) or not target or reader_article_url(target) != target
                or bound_identity_url(target) != value.get("link")):
            raise ContinuationInvalid("reader URL does not match journal identity")
    for name in ("published_parsed", "updated_parsed"):
        if name not in value or value[name] is None:
            continue
        if not isinstance(value[name], list) or len(value[name]) != 9 or any(type(part) is not int for part in value[name]):
            raise ContinuationInvalid("invalid parsed publication time")
    for name in ("source_date", "published_precision"):
        if name in value and (
            not isinstance(value[name], str) or len(value[name]) > 64
        ):
            raise ContinuationInvalid("invalid publication metadata")
    for name in ("published_at", "first_seen_at"):
        if name in value and value[name] is not None and (
            type(value[name]) is not int or value[name] <= 0
        ):
            raise ContinuationInvalid("invalid publication timestamp")
    if value.get("published_precision") == "day" and value.get("published_at") is not None:
        raise ContinuationInvalid("day-only publication carries timestamp")
    _encoded(value)


def _validated_link(data, key) -> str:
    if not isinstance(data, dict) or type(data.get("schema")) is not int or data["schema"] != SCHEMA:
        raise ContinuationInvalid("unknown journal schema")
    strategy, link, actual_key = identity(data.get("strategy_version"), data.get("link"))
    if data.get("article_key") != actual_key or (key is not None and key != actual_key):
        raise ContinuationInvalid("journal identity mismatch")
    if strategy != data["strategy_version"] or link != data["link"]:
        raise ContinuationInvalid("noncanonical journal identity")
    return link


def _validate(data, *, key=None) -> dict:
    link = _validated_link(data, key)
    if data.get("state") not in ACTIVE_STATES | TERMINAL_STATES:
        raise ContinuationInvalid("unknown journal state")
    if type(data.get("attempts")) is not int or not 0 <= data["attempts"] <= MAX_ATTEMPTS:
        raise ContinuationInvalid("invalid attempt counter")
    time_fields = ("created_at", "updated_at", "next_attempt_at")
    if any(name not in data or data[name] is None for name in time_fields):
        raise ContinuationInvalid("stored journal time is required")
    created, updated, due = (_now(data[name]) for name in time_fields)
    if updated < created or due < created:
        raise ContinuationInvalid("invalid journal time ordering")
    if "budget_retry_at" in data:
        _now(data["budget_retry_at"])
    if "manual_review" in data and (
        data["state"] != "commit_pending" or "frozen_result" not in data
        or data["manual_review"] not in ("contract_changed", "expired")
    ):
        raise ContinuationInvalid("invalid manual review marker")
    if "stop_reason" in data:
        if data["stop_reason"] != MISSING_VERDICT_STOP_REASON:
            raise ContinuationInvalid("unknown stop reason")
        if data["state"] not in TERMINAL_STATES and not data.get("manual_review"):
            raise ContinuationInvalid("stop reason requires terminal isolation")
    if "stop_detail" in data:
        if "stop_reason" not in data or data["stop_detail"] not in MISSING_VERDICT_DETAILS:
            raise ContinuationInvalid("invalid stop detail")
    if data["state"] in ACTIVE_STATES:
        _payload(data.get("payload"))
        if "link" in data["payload"] and data["payload"]["link"] != link:
            raise ContinuationInvalid("payload link does not match journal identity")
    elif "payload" in data or "frozen_result" in data:
        raise ContinuationInvalid("terminal records must not retain article bodies")
    _encoded(data)
    return data


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ContinuationInvalid("duplicate journal JSON key")
        value[key] = item
    return value


def _read(path: Path) -> dict:
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ContinuationInvalid("journal record is not a regular file")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ContinuationInvalid("journal record is not a regular file")
            raw = source.read(MAX_RECORD_BYTES + 1)
        if len(raw) > MAX_RECORD_BYTES:
            raise ContinuationInvalid("stored record byte limit exceeded")
        data = json.loads(raw, object_pairs_hook=_unique_object)
        return _validate(data, key=path.stem)
    except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError) as error:
        raise ContinuationInvalid("invalid stored journal record") from error


def _write(path: Path, data: dict) -> None:
    raw = _encoded(_validate(data, key=path.stem))
    fd, name = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as output:
            fd = -1
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, path)
        _sync_directory(path.parent)
    finally:
        if fd >= 0:
            os.close(fd)
        if os.path.exists(name):
            os.unlink(name)


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _is_key(key: str) -> bool:
    return len(key) == 64 and all(char in "0123456789abcdef" for char in key)


def _quarantine_path(path: Path) -> Path:
    directory = path.parent / ".quarantine"
    if directory.is_symlink():
        raise ContinuationInvalid("journal quarantine is a symlink")
    return directory / path.name


def _check_quarantine(path: Path) -> None:
    if os.path.lexists(_quarantine_path(path)):
        raise ContinuationInvalid("journal identity is quarantined")


def _paths(directory: Path) -> list[Path]:
    if directory.is_symlink():
        raise ContinuationInvalid("journal directory is a symlink")
    if not directory.exists():
        return []
    result = []
    for path in directory.iterdir():
        if path.suffix != ".json":
            continue
        result.append(path)
        if len(result) > MAX_RECORDS:
            raise ContinuationInvalid("journal record capacity exceeded")
    return sorted(result)


class Record:
    """One identity-locked record; ``data`` is a defensive snapshot."""

    def __init__(self, path: Path, data: dict):
        self.path, self._data, self._open = path, data, True

    @property
    def data(self) -> dict:
        return copy.deepcopy(self._data)

    def confirm(self) -> None:
        """A visible rename may still need its directory sync after an I/O failure."""
        if not self._open:
            raise ContinuationInvalid("record lock has been released")
        _sync_directory(self.path.parent)

    def save(self, data: dict) -> None:
        if not self._open:
            raise ContinuationInvalid("record lock has been released")
        updated = copy.deepcopy(data)
        for name in ("schema", "article_key", "strategy_version", "link", "created_at"):
            if updated.get(name) != self._data[name]:
                raise ContinuationInvalid("immutable journal identity changed")
        if type(updated.get("attempts")) is not int or updated["attempts"] < self._data["attempts"]:
            raise ContinuationInvalid("attempt budget cannot be reset")
        if self._data["state"] in TERMINAL_STATES or self._data.get("manual_review"):
            if updated != self._data:
                raise ContinuationInvalid("terminal journal record cannot be changed or revived")
            return
        if updated.get("state") in TERMINAL_STATES:
            updated.pop("payload", None)
            updated.pop("frozen_result", None)
            updated.pop("budget_retry_at", None)
        elif updated.get("payload") != self._data["payload"]:
            raise ContinuationInvalid("frozen input cannot be replaced")
        if _now(updated.get("updated_at")) < self._data["updated_at"]:
            raise ContinuationInvalid("journal update time cannot go backwards")
        feed_url = str((self._data.get("payload") or {}).get("feed_url") or "")
        _validate(updated, key=self.path.stem)
        _write(self.path, updated)
        self._data = updated
        if updated.get("state") in TERMINAL_STATES:
            _remove_pause(
                updated["strategy_version"], updated["link"], feed_url,
            )


@contextmanager
def locked_record(strategy: str, link: str, *, isolated: bool | None = None):
    """Yield ``None`` for absent work without creating a directory or lock file."""
    _strategy, _link, key = identity(strategy, link)
    root = journal_directory()
    if root.is_symlink():
        raise ContinuationInvalid("journal directory is a symlink")
    if isolated is True:
        directories = [root / ISOLATED_DIRECTORY]
    elif isolated is False:
        directories = [root]
    else:
        directories = [root, root / ISOLATED_DIRECTORY]
    path = directory = None
    for candidate in directories:
        if candidate.is_symlink():
            raise ContinuationInvalid("journal directory is a symlink")
        target = candidate / f"{key}.json"
        if os.path.lexists(target):
            path, directory = target, candidate
            break
    if path is None:
        for candidate in directories:
            _check_quarantine(candidate / f"{key}.json")
        yield None
        return
    _private_directory(directory / ".locks")
    with _lock(directory / ".locks" / f"{key}.lock"):
        record = Record(path, _read(path))
        try:
            yield record
        finally:
            record._open = False


def _pending_record(strategy, link, payload, initial_attempts, *, retry_at=None):
    strategy, link, key = identity(strategy, link)
    if type(initial_attempts) is not int or not 0 <= initial_attempts <= MAX_ATTEMPTS:
        raise ContinuationInvalid("invalid initial attempt counter")
    _payload(payload)
    now = _now()
    data = {
        "schema": SCHEMA, "article_key": key, "strategy_version": strategy, "link": link,
        "created_at": now, "updated_at": now,
        "next_attempt_at": now + 60 * max(1, initial_attempts),
        "attempts": initial_attempts, "state": "pending", "payload": copy.deepcopy(payload),
    }
    if retry_at is not None:
        data["budget_retry_at"] = data["next_attempt_at"] = max(data["next_attempt_at"], _now(retry_at))
    return _validate(data, key=key)


def _available_records(directory, *, terminal=False):
    paths = _paths(directory)
    remaining = MAX_RECORDS - len(paths) - len(_paths(directory / ".quarantine"))
    if terminal:
        return max(0, remaining)  # An exhaustion tombstone never queues work.
    if remaining <= 0 or MAX_ACTIVE_RECORDS <= 0:
        return 0
    active = 0
    for path in paths:
        try:
            active += _read(path)["state"] in ACTIVE_STATES
            if active >= MAX_ACTIVE_RECORDS:
                return 0
        except ContinuationInvalid:
            # The timer quarantines this identity; other admissions continue.
            continue
    return min(remaining, MAX_ACTIVE_RECORDS - active)


class _Admissions:
    """One capacity snapshot, valid only under the journal directory lock.

    Concurrent workers may finish jobs, but only this lock holder can add
    files. The snapshot may therefore underestimate free slots, never overbook.
    """

    def __init__(self, directory):
        self.directory = directory
        self.remaining = None
        self.lock_slots = 0

    def insert_detail(self, data):
        key = data["article_key"]
        target = self.directory / f"{key}.json"
        try:
            _check_quarantine(target)
        except ContinuationInvalid:
            return "invalid", "quarantined"
        if os.path.lexists(target):
            try:
                existing = _read(target)
            except ContinuationInvalid:
                return "invalid", "journal_invalid"
            if (data["state"] == "exhausted"
                    or data.get("stop_reason") == MISSING_VERDICT_STOP_REASON) and existing["state"] in ACTIVE_STATES:
                return "active", "existing_active"
            return "duplicate", f"existing_{existing['state']}"
        locks = self.directory / ".locks"
        if self.remaining is None:
            # A failed inventory must not trigger another full scan per item.
            self.remaining = 0
            try:
                if data["state"] in TERMINAL_STATES:
                    available = _available_records(self.directory, terminal=True)
                else:
                    available = _available_records(self.directory)
            except ContinuationInvalid:
                return "invalid", "journal_invalid"
            if available:
                _private_directory(locks)
                self.lock_slots = MAX_RECORDS - sum(1 for _ in locks.iterdir())
                self.remaining = available
        if not self.remaining:
            return "full", "capacity_full"
        lock_path = locks / f"{key}.lock"
        if not os.path.lexists(lock_path):
            if self.lock_slots <= 0:
                return "full", "capacity_full"
            self.lock_slots -= 1  # A failed initial write can leave the lock file.
        with _lock(lock_path):
            try:
                _write(target, data)
            finally:
                # Even an fsync error after replace consumes a physical slot.
                if os.path.lexists(target):
                    self.remaining -= 1
        return "stored", "stored"

    def insert(self, data):
        return self.insert_detail(data)[0]


@contextmanager
def _admissions(isolated: bool = False):
    directory = isolated_directory() if isolated else journal_directory()
    _private_directory(directory)
    with _lock(directory / ".lock"):
        yield _Admissions(directory)


def enqueue(strategy: str, link: str, payload: dict, initial_attempts=1, *, retry_at=None,
            return_details: bool = False, isolated: bool = False):
    """Freeze new input once; full/invalid never truncate or overwrite work."""
    try:
        data = _pending_record(strategy, link, payload, initial_attempts, retry_at=retry_at)
    except ContinuationInvalid:
        outcome, reason = "invalid", "invalid_payload"
    else:
        try:
            with _admissions(isolated=isolated) as batch:
                outcome, reason = batch.insert_detail(data)
        except ContinuationInvalid:
            outcome, reason = "invalid", "journal_invalid"
    if return_details:
        return {"outcome": outcome, "reason": reason}
    return outcome


def _merge_pending_result(data: dict, *, isolated: bool) -> str:
    """A duplicate identity alone is not proof that the paid result survived."""
    with locked_record(data["strategy_version"], data["link"], isolated=isolated) as record:
        if record is None:
            return "unadmitted"
        existing = record.data
        if existing.get("payload") != data["payload"]:
            return "conflict"
        if existing["state"] == "commit_pending" and existing.get("frozen_result") == data["frozen_result"]:
            record.confirm()
            return "duplicate"
        if existing["state"] not in {"pending", "running"} or "frozen_result" in existing:
            return "conflict"
        existing.update(
            state="commit_pending", frozen_result=data["frozen_result"],
            updated_at=max(existing["updated_at"], data["updated_at"]),
            next_attempt_at=max(existing["created_at"], data["next_attempt_at"]),
            attempts=max(existing["attempts"], data["attempts"]),
        )
        existing.pop("budget_retry_at", None)
        record.save(existing)
        return "stored"


def enqueue_pending_result(strategy: str, link: str, payload: dict, frozen_result,
                           initial_attempts=0, *, retry_at=None, isolated=False) -> str:
    """Persist an already-paid frozen decision awaiting only its DB write."""
    try:
        strategy, link, key = identity(strategy, link)
        _payload(payload)
        if payload.get("link", link) != link:
            raise ContinuationInvalid("payload link does not match journal identity")
        if type(initial_attempts) is not int or not 0 <= initial_attempts <= MAX_ATTEMPTS:
            raise ContinuationInvalid("invalid initial attempt counter")
        _safe_value(frozen_result)
        now = _now()
        data = _pending_record(strategy, link, payload, initial_attempts, retry_at=retry_at)
        data["state"] = "commit_pending"
        data["frozen_result"] = copy.deepcopy(frozen_result)
        data["updated_at"] = max(now, data["updated_at"])
        data["next_attempt_at"] = (
            data["created_at"] if retry_at is None
            else max(data["created_at"], _now(retry_at))
        )
        data = _validate(data, key=key)
    except ContinuationInvalid:
        return "invalid"
    try:
        with _admissions(isolated=isolated) as batch:
            outcome, _reason = batch.insert_detail(data)
            if outcome == "duplicate":
                return _merge_pending_result(data, isolated=isolated)
            return outcome
    except ContinuationBusy:
        return "unadmitted"
    except ContinuationInvalid:
        return "invalid"
    except OSError:
        return "unadmitted"


def record_exhaustion(strategy: str, link: str) -> str:
    """Record an exhausted arrival without admitting work for the timer."""
    strategy, link, key = identity(strategy, link)
    now = _now()
    data = _validate({
        "schema": SCHEMA, "article_key": key, "strategy_version": strategy, "link": link,
        "created_at": now, "updated_at": now, "next_attempt_at": now,
        "attempts": MAX_ATTEMPTS, "state": "exhausted",
    }, key=key)
    isolated = _record_directory_for_link(strategy, link) == isolated_directory()
    with _admissions(isolated=isolated) as batch:
        return batch.insert(data)


def is_missing_verdict(data) -> bool:
    """Whether a record is isolated for a bounded historical title-binding failure."""
    return isinstance(data, dict) and data.get("stop_reason") == MISSING_VERDICT_STOP_REASON


def _missing_verdict_detail(reason) -> str:
    reason = str(reason or "").strip()
    return reason if reason in MISSING_VERDICT_DETAILS else "missing_cached_verdict"


def record_missing_verdict(strategy: str, link: str, reason: str = "") -> str:
    """Isolate one deterministic title-binding failure in a rollback-safe format.

    The stored state is an existing terminal state that older releases already
    understand, with the missing-verdict reason kept in independent fields.
    """
    strategy, link, key = identity(strategy, link)
    now = _now()
    data = _validate({
        "schema": SCHEMA, "article_key": key, "strategy_version": strategy, "link": link,
        "created_at": now, "updated_at": now, "next_attempt_at": now,
        "attempts": 0, "state": MISSING_VERDICT_STATE,
        "stop_reason": MISSING_VERDICT_STOP_REASON,
        "stop_detail": _missing_verdict_detail(reason),
    }, key=key)
    isolated = _record_directory_for_link(strategy, link) == isolated_directory()
    with _admissions(isolated=isolated) as batch:
        return batch.insert(data)


def enqueue_overflow(strategy: str, payloads: dict[str, dict], *, initial_attempts=None,
                     return_details: bool = False, isolated: bool = False):
    """Admit one feed's unseen inputs. Each identity commits independently."""
    records, outcomes = {}, {}
    def _outcome(link, outcome, reason):
        outcomes[link] = {"outcome": outcome, "reason": reason} if return_details else outcome
    for link, payload in payloads.items():
        try:
            records[link] = _pending_record(strategy, link, payload, (initial_attempts or {}).get(link, 0))
        except ContinuationInvalid:
            _outcome(link, "invalid", "invalid_payload")
    if not records:
        return outcomes
    try:
        with _admissions(isolated=isolated) as batch:
            for link, data in records.items():
                try:
                    outcome, reason = batch.insert_detail(data)
                except ContinuationBusy:
                    outcome, reason = "unadmitted", "storage_busy"
                except ContinuationInvalid:
                    outcome, reason = "invalid", "journal_invalid"
                except OSError:
                    outcome, reason = "unadmitted", "storage_unavailable"
                _outcome(link, outcome, reason)
    except ContinuationBusy:
        for link in records:
            if link not in outcomes:
                _outcome(link, "unadmitted", "storage_busy")
    except ContinuationInvalid:
        for link in records:
            if link not in outcomes:
                _outcome(link, "unadmitted", "journal_invalid")
    except OSError:
        for link in records:
            if link not in outcomes:
                _outcome(link, "unadmitted", "storage_unavailable")
    return outcomes


def stop_record(record: Record, state: str, now: float, *, detail: str = "") -> bool:
    """Stop automatic work without discarding a decision awaiting a database commit."""
    data = record.data
    if data["state"] in TERMINAL_STATES or data.get("manual_review"):
        return False
    if state == "missing_verdict":
        data["stop_reason"] = MISSING_VERDICT_STOP_REASON
        data["stop_detail"] = _missing_verdict_detail(detail)
        if data["state"] == "commit_pending" and "frozen_result" in data:
            # Older releases accept these two manual-review markers only. The
            # independent stop fields below preserve the exact missing-verdict
            # reason without changing the rollback-safe state machine.
            data["manual_review"] = "contract_changed"
            logger.warning("[NaturalContinuation] frozen write requires manual review (missing verdict)")
        else:
            data["state"] = MISSING_VERDICT_STATE
    elif data["state"] == "commit_pending" and "frozen_result" in data:
        data["manual_review"] = state
        logger.warning("[NaturalContinuation] frozen write requires manual review (%s)", state)
    else:
        data["state"] = state
    data["updated_at"] = max(now, data["updated_at"])
    record.save(data)
    return True


def _terminalize(strategy: str, link: str, state: str, now: float) -> bool:
    with locked_record(strategy, link) as record:
        return record is not None and stop_record(record, state, now)


def _retire(path: Path, now: float, *, confirmed=None) -> str | None:
    """Recheck the exact ledger-backed completion under both locks before removal."""
    directory = path.parent
    with _lock(directory / ".lock"):
        lock = nullcontext()
        if _is_key(path.stem):
            _private_directory(directory / ".locks")
            lock = _lock(directory / ".locks" / f"{path.stem}.lock")
        with lock:
            try:
                data = _read(path)
            except ContinuationInvalid:
                target = _quarantine_path(path)
                _private_directory(target.parent)
                _check_quarantine(path)
                path.rename(target)
                _sync_directory(target.parent)
                _sync_directory(directory)
                logger.warning("[NaturalContinuation] quarantined a malformed journal record")
                return "quarantined"
            if (data["state"] == "completed"
                    and confirmed == (data["strategy_version"], data["link"])
                    and now - data["updated_at"] >= TOMBSTONE_RETENTION_SECONDS):
                path.unlink()
                _sync_directory(directory)
                (directory / ".locks" / f"{path.stem}.lock").unlink()
                _sync_directory(directory / ".locks")
                return "retired"
    return None


def _prune_orphan_locks(directory: Path, now: float) -> None:
    locks = directory / ".locks"
    if locks.is_symlink():
        raise ContinuationInvalid("journal lock directory is a symlink")
    if not locks.is_dir():
        return
    for path in locks.iterdir():
        if path.suffix != ".lock" or not _is_key(path.stem):
            continue
        record = directory / f"{path.stem}.json"
        try:
            if os.path.lexists(record) or now - path.lstat().st_mtime < TOMBSTONE_RETENTION_SECONDS:
                continue
            with _lock(directory / ".lock"):
                if os.path.lexists(record) or now - path.lstat().st_mtime < TOMBSTONE_RETENTION_SECONDS:
                    continue
                with _lock(path):
                    path.unlink()
                    _sync_directory(locks)
        except (FileNotFoundError, ContinuationBusy):
            continue


def _retire_committed(candidates, confirm_committed, now):
    # Resolve database identities before taking any journal or article lock.
    if not candidates or confirm_committed is None:
        return
    confirmed = confirm_committed(list(candidates))
    for identity, path in candidates.items():
        if identity in confirmed:
            try:
                _retire(path, now, confirmed=identity)
            except (FileNotFoundError, ContinuationBusy):
                continue


def compact_journal() -> int:
    """Move drained tombstones to the legacy root and remove empty side dirs.

    Active Scrapling work stays isolated. Once a record is terminal, its
    body-free tombstone remains valid for older releases and can live in the
    common root directory; empty pause/isolation/lock scaffolding is removed
    so unmodified cutover and drain inventory readers accept the drained
    directory without weakening unknown-artifact rejection.
    """
    root = journal_directory()
    isolated = root / ISOLATED_DIRECTORY
    if isolated.is_symlink():
        raise ContinuationInvalid("journal directory is a symlink")
    if not isolated.is_dir():
        pause_dir = root / PAUSE_DIRECTORY
        try:
            if pause_dir.is_dir() and not pause_dir.is_symlink() and not any(pause_dir.iterdir()):
                pause_dir.rmdir()
        except OSError:
            pass
        return 0
    moved = 0
    with _lock(root / ".lock"):
        for path in _paths(isolated):
            try:
                data = _read(path)
            except ContinuationInvalid:
                continue
            if data["state"] not in TERMINAL_STATES:
                continue
            target = root / path.name
            if os.path.lexists(target) or os.path.lexists(_quarantine_path(target)):
                continue
            os.replace(path, target)
            _sync_directory(root)
            _sync_directory(isolated)
            moved += 1
            lock_path = isolated / ".locks" / f"{path.stem}.lock"
            try:
                if lock_path.is_file() and not lock_path.is_symlink():
                    lock_path.unlink()
                    _sync_directory(lock_path.parent)
            except OSError:
                pass
        if not _paths(isolated):
            locks = isolated / ".locks"
            if locks.is_dir() and not locks.is_symlink():
                try:
                    for lock in list(locks.iterdir()):
                        if (lock.suffix == ".lock" and _is_key(lock.stem)
                                and lock.is_file() and not lock.is_symlink()):
                            lock.unlink()
                    locks.rmdir()
                except OSError:
                    pass
            isolated_lock = isolated / ".lock"
            try:
                if (isolated_lock.is_file() and not isolated_lock.is_symlink()
                        and isolated_lock.stat().st_size == 0):
                    isolated_lock.unlink()
            except OSError:
                pass
            quarantine = isolated / ".quarantine"
            try:
                if (quarantine.is_dir() and not quarantine.is_symlink()
                        and not any(quarantine.iterdir())):
                    quarantine.rmdir()
            except OSError:
                pass
            try:
                if not any(isolated.iterdir()):
                    isolated.rmdir()
            except OSError:
                pass
    pause_dir = root / PAUSE_DIRECTORY
    try:
        if pause_dir.is_dir() and not pause_dir.is_symlink() and not any(pause_dir.iterdir()):
            pause_dir.rmdir()
    except OSError:
        pass
    return moved


def _read_for_pending(path, now, terminal_counts) -> dict | None:
    """A broken identity must not block other ready work in this sweep."""
    try:
        return _read(path)
    except ContinuationInvalid:
        if _retire(path, now) == "quarantined" and terminal_counts is not None:
            terminal_counts["invalid"] = terminal_counts.get("invalid", 0) + 1
        return None


def pending(strategy, *, limit=20, now=None, terminal_counts=None, confirm_committed=None,
            terminalized=None) -> list[dict]:
    """Return at most 20 due, same-contract records; expiry never renews a budget."""
    if isinstance(strategy, dict):
        strategy = strategy.get("scoring_strategy_version")
    if not isinstance(strategy, str) or not strategy.strip():
        raise ContinuationInvalid("current strategy is required")
    if type(limit) is not int or not 0 <= limit <= 20:
        raise ContinuationInvalid("pending limit must be between 0 and 20")
    strategy, now = strategy.strip(), _now(now)
    due, candidates = [], {}
    directories = _record_directories()
    for directory in directories:
        for path in _paths(directory):
            try:
                data = _read_for_pending(path, now, terminal_counts)
            except (FileNotFoundError, ContinuationBusy):
                continue
            if data is None:
                continue
            if data["state"] in TERMINAL_STATES or data.get("manual_review"):
                if (data["state"] == "completed"
                        and now - data["updated_at"] >= TOMBSTONE_RETENTION_SECONDS):
                    candidates[(data["strategy_version"], data["link"])] = path
                continue
            _acc, paused_at = _pause_status(data, now)
            if data["strategy_version"] != strategy:
                terminal = "contract_changed"
            elif paused_at is not None:
                continue
            elif effective_age(data, now) >= TTL_SECONDS:
                terminal = "expired"
            else:
                terminal = ""
            if terminal:
                try:
                    changed = _terminalize(data["strategy_version"], data["link"], terminal, now)
                    if changed:
                        if terminal_counts is not None:
                            terminal_counts[terminal] = terminal_counts.get(terminal, 0) + 1
                        if terminalized is not None:
                            terminalized.append((
                                data["strategy_version"], data["link"],
                                (data.get("payload") or {}).get("feed_url", ""),
                            ))
                except ContinuationBusy:
                    pass
                continue
            if data["next_attempt_at"] <= now:
                due.append(data)
    _retire_committed(candidates, confirm_committed, now)
    for directory in directories:
        _prune_orphan_locks(directory, now)
    return sorted(due, key=lambda data: (data["created_at"], data["article_key"]))[:limit]


def overview(strategy, *, now=None) -> dict:
    """Read bounded counts without creating files or mutating expired records.

    State counts describe stored states. ``due`` only counts same-contract,
    unexpired active records ready to run, including those beyond a 20-job batch.
    """
    if isinstance(strategy, dict):
        strategy = strategy.get("scoring_strategy_version")
    if not isinstance(strategy, str) or not strategy.strip():
        raise ContinuationInvalid("current strategy is required")
    strategy, now = strategy.strip(), _now(now)
    result = {
        "total": 0, "active": 0, "due": 0, "terminal": 0, "manual_review": 0,
        "missing_verdict": 0,
    }
    result.update({state: 0 for state in sorted(TERMINAL_STATES)})
    result["quarantined"] = 0
    for directory in _record_directories():
        for path in _paths(directory):
            try:
                data = _read(path)
            except FileNotFoundError:
                continue
            result["total"] += 1
            if is_missing_verdict(data):
                result["missing_verdict"] += 1
            if data["state"] in TERMINAL_STATES:
                result["terminal"] += 1
                result[data["state"]] += 1
            else:
                result["active"] += 1
                if data.get("manual_review"):
                    result["manual_review"] += 1
                    continue
                _acc, paused_at = _pause_status(data, now)
                if (data["strategy_version"] == strategy and paused_at is None
                        and effective_age(data, now) < TTL_SECONDS
                        and data["next_attempt_at"] <= now):
                    result["due"] += 1
        result["quarantined"] += len(_paths(directory / ".quarantine"))
    result["total"] += result["quarantined"]
    try:
        from services import natural_overflow_staging as staging
        result["staging"] = staging.overview(strategy, now=now)
    except (OSError, ValueError, TypeError):
        result["staging"] = {"unreadable": 1}
    return result
