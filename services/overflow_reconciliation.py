"""Bounded, expiring reconciliation of unadmitted natural-queue work.

Only hashed article/source identities, outcome codes and timestamps are kept.
No link, title, summary, prompt or feed URL is stored. State lives beside the
private continuation journal (never inside its scanned directory) and is
updated at most once per refresh or continuation batch under a private lock,
never per item in the contended SQLite database. Scoring, admission and journal
record formats are unchanged: this module only observes them so an unadmitted
item can be traced to admission, reuse, completion, a terminal outcome, or an
explicit unknown outcome.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import os
import stat
import tempfile
import time
from collections import Counter, OrderedDict
from contextvars import ContextVar

from services import natural_score_continuations as store

logger = logging.getLogger(__name__)

SCHEMA = 1
MAX_RECORDS = 1024
TTL_SECONDS = 7 * 24 * 60 * 60
MAX_STATE_BYTES = 1024 * 1024
STATUSES = frozenset({
    "unadmitted", "reappeared", "admitted", "reused", "completed",
    "missing_verdict", "terminal_unscored",
})
RECOVERED_STATUSES = frozenset({"reused", "completed"})
ADMITTED_STATUSES = frozenset({"admitted"})
TERMINAL_STATUSES = frozenset({"missing_verdict", "terminal_unscored"})
UNRESOLVED_STATUSES = frozenset({"unadmitted", "reappeared"})
REASONS = frozenset({
    "overflow_journal_full", "overflow_invalid_payload", "overflow_journal_invalid",
    "overflow_journal_quarantined", "overflow_storage_busy",
    "overflow_storage_unavailable", "overflow_duplicate_read_failed", "overflow_unknown",
    "overflow_source_limit",
    "head_journal_full", "head_invalid_payload", "head_journal_invalid",
    "head_journal_quarantined", "head_storage_busy", "head_storage_unavailable",
    "head_duplicate_read_failed", "head_unknown",
    "overflow_staging_full", "overflow_staging_unavailable",
    "overflow_staging_invalid", "head_staging_full",
    "head_staging_unavailable", "head_staging_invalid",
})
_DETAIL_REASONS = {
    "capacity_full": "journal_full", "full": "journal_full", "journal_full": "journal_full",
    "invalid_payload": "invalid_payload",
    "journal_invalid": "journal_invalid",
    "quarantined": "journal_quarantined", "journal_quarantined": "journal_quarantined",
    "storage_busy": "storage_busy", "busy": "storage_busy",
    "storage_unavailable": "storage_unavailable", "unavailable": "storage_unavailable",
    "duplicate_read_failed": "duplicate_read_failed",
    "duplicate_missing": "duplicate_read_failed",
    "invalid": "journal_invalid",
    "staging_full": "staging_full",
    "staging_unavailable": "staging_unavailable",
    "staging_invalid": "staging_invalid",
    "staging_duplicate": "staging_full",
    "source_limit": "source_limit",
}
_OUTCOME_EVENTS = {
    "cache": "reused", "similarity": "reused",
    "scored": "completed", "local_fast": "completed", "fast_pass": "completed",
    "filtered": "completed", "blacklist": "completed", "quality_quarantine": "completed",
    "missing_cached_verdict": "missing_verdict",
    "score_terminal_unscored": "terminal_unscored",
}
_STATE_EVENTS = {
    "pending": "admitted", "running": "admitted", "commit_pending": "admitted",
    "completed": "completed", "missing_verdict": "missing_verdict",
}
_ACTIVE = ContextVar("overflow_reconciliation_tracker", default=None)


class _StateError(Exception):
    """A state read failed; the existing file must be preserved untouched."""

    def __init__(self, code: str, *, reset: bool = False):
        self.code = str(code or "read_failed")
        self.reset = bool(reset)
        super().__init__(self.code)


def reason_code(scope: str, detail: str) -> str:
    prefix = "overflow" if str(scope) == "overflow" else "head"
    name = _DETAIL_REASONS.get(str(detail or "").strip(), "unknown")
    return f"{prefix}_{name}"


def _state_directory():
    # Sibling of the continuation journal inside the existing private data
    # directory. Continuation cutover/inventory scanners must only see journal
    # artifacts under ``journal_directory()`` and reject unknown entries there.
    return store.journal_directory().parent / "overflow_reconciliation"


def _state_path():
    return _state_directory() / "state.json"


def _lock_path():
    return _state_directory() / ".lock"


def _state_present() -> bool:
    try:
        path = _state_path()
        return path.exists() or path.is_symlink()
    except OSError:
        return False


def _now(value=None) -> float:
    value = time.time() if value is None else value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError("invalid reconciliation time")
    return float(value)


def _source_key(feed_url) -> str:
    value = str(feed_url or "").strip()
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16] if value else ""


def _article_key(strategy, link):
    try:
        return store.identity(str(strategy or ""), str(link or ""))[2]
    except (OSError, ValueError, TypeError):
        return ""


def _empty_record(strategy, source_key, now):
    return {
        "strategy_version": str(strategy or ""),
        "source_key": source_key,
        "created_at": now,
        "updated_at": now,
        "first_unadmitted_at": now,
        "last_unadmitted_at": now,
        "unadmitted_occurrences": 0,
        "reappearances": 0,
        "admitted": 0,
        "reused": 0,
        "completed": 0,
        "missing_verdict": 0,
        "terminal_unscored": 0,
        "by_reason": {},
        "status": "unadmitted",
        "resolved_at": None,
    }


def _validate_record(key, record, now) -> dict:
    if not isinstance(key, str) or not store._is_key(key):
        raise ValueError("invalid reconciliation identity")
    if not isinstance(record, dict):
        raise ValueError("invalid reconciliation record")
    strategy = record.get("strategy_version")
    source_key = record.get("source_key")
    status = record.get("status")
    if not isinstance(strategy, str) or not strategy or len(strategy) > 512:
        raise ValueError("invalid reconciliation strategy")
    if not isinstance(source_key, str) or (source_key and (
            len(source_key) != 16 or any(char not in "0123456789abcdef" for char in source_key))):
        raise ValueError("invalid reconciliation source")
    if not isinstance(status, str) or status not in STATUSES:
        raise ValueError("invalid reconciliation status")
    result = _empty_record(strategy, source_key, now)
    for field in ("created_at", "updated_at", "first_unadmitted_at", "last_unadmitted_at"):
        result[field] = _now(record.get(field))
    for field in (
        "unadmitted_occurrences", "reappearances", "admitted", "reused",
        "completed", "missing_verdict", "terminal_unscored",
    ):
        value = record.get(field)
        if type(value) is not int or value < 0:
            raise ValueError("invalid reconciliation count")
        result[field] = value
    result["status"] = status
    resolved = record.get("resolved_at")
    if resolved is not None:
        result["resolved_at"] = _now(resolved)
    reasons = record.get("by_reason")
    if not isinstance(reasons, dict) or len(reasons) > len(REASONS):
        raise ValueError("invalid reconciliation reasons")
    for reason, count in reasons.items():
        if reason not in REASONS or type(count) is not int or count < 0:
            raise ValueError("invalid reconciliation reason")
    result["by_reason"] = dict(reasons)
    return result


def _read_locked():
    """Return ``(records, status)`` without ever overwriting an unreadable file.

    A missing file, a malformed file and a transient read failure are distinct:
    only a missing file is a clean empty start.
    """
    path = _state_path()
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}, "missing"
    except OSError as error:
        raise _StateError("read_failed") from error
    if not stat.S_ISREG(info.st_mode):
        raise _StateError("invalid_state", reset=True)
    if info.st_size > MAX_STATE_BYTES:
        raise _StateError("invalid_state", reset=True)
    try:
        # Size was bounded before reading; keep the ordinary read path so
        # tests and OS-level transient read faults behave predictably.
        raw = path.read_bytes()
    except OSError as error:
        raise _StateError("read_failed") from error
    if len(raw) > MAX_STATE_BYTES:
        raise _StateError("invalid_state", reset=True)
    try:
        payload = json.loads(raw, object_pairs_hook=store._unique_object)
        if not isinstance(payload, dict) or payload.get("schema") != SCHEMA:
            raise ValueError("invalid reconciliation schema")
        records = payload.get("records")
        if not isinstance(records, dict) or len(records) > MAX_RECORDS:
            raise ValueError("invalid reconciliation records")
        validated = {
            key: _validate_record(key, value, time.time())
            for key, value in records.items()
        }
    except (ValueError, TypeError, OverflowError, RecursionError, store.ContinuationInvalid) as error:
        raise _StateError("invalid_state", reset=True) from error
    return validated, "ok"


def _encode_state(records):
    payload = {"schema": SCHEMA, "updated_at": time.time(), "records": records}
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")


def _write_locked(records):
    if len(records) > MAX_RECORDS:
        raise OSError("reconciliation record limit exceeded")
    directory = _state_directory()
    store._private_directory(directory)
    raw = _encode_state(records)
    if len(raw) > MAX_STATE_BYTES:
        raise OSError("reconciliation state exceeds byte limit")
    fd, name = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as output:
            fd = -1
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, _state_path())
        store._sync_directory(directory)
    finally:
        if fd >= 0:
            os.close(fd)
        if os.path.exists(name):
            os.unlink(name)


def _status_rank(status) -> int:
    return {
        "unadmitted": 0, "reappeared": 1, "admitted": 2,
        "missing_verdict": 3, "terminal_unscored": 3, "reused": 4, "completed": 5,
    }.get(status, 0)


def _apply_record(record, event, now, *, reappeared):
    record = copy.deepcopy(record)
    record["updated_at"] = max(record["updated_at"], now)
    record["unadmitted_occurrences"] += event["unadmitted"]
    if event["source_key"] and not record["source_key"]:
        record["source_key"] = event["source_key"]
    if event["unadmitted"]:
        record["first_unadmitted_at"] = min(record["first_unadmitted_at"], event["first_at"])
        record["last_unadmitted_at"] = max(record["last_unadmitted_at"], event["last_at"])
    reasons = Counter(record["by_reason"])
    reasons.update(event["reasons"])
    record["by_reason"] = dict(reasons)
    for field in ("admitted", "reused", "completed", "missing_verdict", "terminal_unscored"):
        record[field] += event[field]
    last = event["last_status"]
    if (reappeared and record["status"] not in RECOVERED_STATUSES
            and (event["unadmitted"] or last == "admitted")):
        record["reappearances"] += 1
    if reappeared and record["status"] == "unadmitted" and not last:
        record["status"] = "reappeared"
    if last == "completed":
        record["status"] = "completed"
    elif last == "reused":
        if record["status"] != "completed":
            record["status"] = "reused"
    elif last in TERMINAL_STATUSES:
        if record["status"] not in RECOVERED_STATUSES:
            record["status"] = last
    elif last == "admitted":
        if record["status"] not in RECOVERED_STATUSES | TERMINAL_STATUSES:
            if _status_rank(last) >= _status_rank(record["status"]):
                record["status"] = "admitted"
    elif record["status"] == "unadmitted" and event["observed"] and not event["unadmitted"]:
        record["status"] = "reappeared"
    if record["status"] in RECOVERED_STATUSES and record["resolved_at"] is None:
        record["resolved_at"] = now
    return record


def _evict_rank(item):
    key, record = item
    # Drop already recovered records before unresolved ones, oldest first.
    return (record["status"] not in RECOVERED_STATUSES, record["updated_at"], key)


def _trim_records(records):
    records = dict(records)
    evicted = []
    while len(records) > MAX_RECORDS:
        key, _ = min(records.items(), key=_evict_rank)
        records.pop(key)
        evicted.append(key)
    while records:
        raw = _encode_state(records)
        if len(raw) <= MAX_STATE_BYTES:
            break
        key, _ = min(records.items(), key=_evict_rank)
        records.pop(key)
        evicted.append(key)
    return records, evicted


class RoundTracker:
    """Collect one bounded batch in memory and reconcile once at close."""

    def __init__(self, strategy: str, *, now=None):
        self.strategy = str(strategy or "")
        self.started_at = _now(now)
        self._events = OrderedDict()
        self._event_strategies = {}
        self._untracked_occurrences = 0
        self._untracked_reasons = Counter()
        self._untracked_keys = set()
        self._untracked_strategies = {}
        self._untracked_keys_truncated = False
        self._flushed = False
        self._reappeared = set()
        self._initial = {}
        self._state_read_status = "missing"
        self._degraded = False
        self._state_reset = False
        self._last_summary = {}
        try:
            if _state_present():
                records, status = _read_locked()
                self._state_read_status = status
                self._initial = {
                    key: value for key, value in records.items()
                    if self.started_at - value["updated_at"] < TTL_SECONDS
                }
        except _StateError as error:
            self._state_read_status = error.code
            self._state_reset = error.reset
            self._degraded = True
            logger.warning("[OverflowReconciliation] state read degraded (%s)", error.code)
        except Exception:
            self._state_read_status = "tracking_error"
            self._degraded = True
            logger.warning("[OverflowReconciliation] tracker startup degraded")

    def _add_untracked_key(self, key, strategy):
        if key in self._untracked_keys:
            return
        if len(self._untracked_keys) < MAX_RECORDS:
            self._untracked_keys.add(key)
            self._untracked_strategies[key] = strategy
        else:
            self._untracked_keys_truncated = True

    def _event(self, key, strategy, *, timestamp, source_key="", kind=""):
        event = self._events.get(key)
        if event is None:
            if len(self._events) >= MAX_RECORDS and key not in self._initial:
                self._add_untracked_key(key, strategy)
                return None
            event = {
                "source_key": source_key, "first_at": timestamp, "last_at": timestamp,
                "unadmitted": 0, "reasons": Counter(), "admitted": 0, "reused": 0,
                "completed": 0, "missing_verdict": 0, "terminal_unscored": 0,
                "last_status": "", "observed": False,
            }
            self._events[key] = event
            self._event_strategies[key] = strategy
        event["last_at"] = max(event["last_at"], timestamp)
        if source_key and not event["source_key"]:
            event["source_key"] = source_key
        if kind in ("reused", "completed", "admitted", "missing_verdict", "terminal_unscored"):
            if not event["last_status"]:
                event["last_status"] = kind
            elif event["last_status"] not in RECOVERED_STATUSES:
                event["last_status"] = kind
        return event

    def record_unadmitted(self, strategy, link, feed_url, reason, *, count=1, occurred_at=None):
        if self._flushed:
            raise RuntimeError("reconciliation tracker already closed")
        strategy = str(strategy or "")
        key = _article_key(strategy, link)
        timestamp = _now(occurred_at)
        code = reason if reason in REASONS else reason_code("overflow", reason)
        if not key:
            self._untracked_occurrences += count
            self._untracked_reasons[code] += count
            return
        event = self._event(
            key, strategy, timestamp=timestamp, source_key=_source_key(feed_url), kind="unadmitted",
        )
        if event is None:
            self._untracked_occurrences += count
            self._untracked_reasons[code] += count
            return
        event["unadmitted"] += count
        event["reasons"][code] += count
        event["observed"] = True

    def note_event(self, strategy, link, kind, *, feed_url="", occurred_at=None):
        if self._flushed:
            raise RuntimeError("reconciliation tracker already closed")
        if kind not in ("admitted", "reused", "completed", "missing_verdict", "terminal_unscored"):
            return
        strategy = str(strategy or "")
        key = _article_key(strategy, link)
        if not key or (key not in self._initial and key not in self._events):
            return
        timestamp = _now(occurred_at)
        event = self._event(
            key, strategy, timestamp=timestamp, source_key=_source_key(feed_url), kind=kind,
        )
        if event is None:
            return
        event[kind] += 1
        event["observed"] = True

    def close(self):
        return close(self)

    def flush(self) -> dict:
        if self._flushed:
            return copy.deepcopy(self._last_summary)
        self._flushed = True
        if self._degraded:
            summary = self._failure_summary(
                self._state_read_status or "tracking_error", reset=self._state_reset,
            )
            self._last_summary = summary
            return copy.deepcopy(summary)
        try:
            summary = self._flush_impl()
        except Exception:
            logger.warning("[OverflowReconciliation] state update degraded")
            summary = self._failure_summary("flush_failed", reset=False)
        self._last_summary = summary
        return copy.deepcopy(summary)

    def _flush_impl(self):
        now = time.time()
        if not self._events:
            reset = False
            persisted = True
            state_status = self._state_read_status
            records = {}
            if _state_present():
                try:
                    records, state_status = _read_locked()
                except _StateError as error:
                    return self._failure_summary(error.code, reset=error.reset, now=now)
            before = records
            records = {k: v for k, v in records.items() if now - v["updated_at"] <= TTL_SECONDS}
            prior = self._prior_counts(before, records, now)
            return self._summary(
                records, persisted=persisted, reset=reset, expired_removed=len(before) - len(records),
                evicted=0, prior=prior, now=now, state_status=state_status,
            )
        try:
            store._private_directory(_state_directory())
            with store._lock(_lock_path()):
                prior_records, state_status = _read_locked()
                before_unresolved = {
                    key: value for key, value in prior_records.items()
                    if value["strategy_version"] == self.strategy
                }
                records = {
                    key: value for key, value in prior_records.items()
                    if now - value["updated_at"] <= TTL_SECONDS
                }
                expired_removed = len(prior_records) - len(records)
                for key, event in self._events.items():
                    strategy = self._event_strategies.get(key, self.strategy)
                    current = records.get(key)
                    existed = key in self._initial and key not in self._reappeared
                    self._reappeared.add(key)
                    event_record = current if current is not None else _empty_record(
                        strategy, event["source_key"], event["first_at"],
                    )
                    records[key] = _apply_record(
                        event_record, event, now, reappeared=existed,
                    )
                records, evicted_keys = _trim_records(records)
                for key in evicted_keys:
                    if key in self._events:
                        self._add_untracked_key(key, self._event_strategies.get(key, self.strategy))
                _write_locked(records)
        except _StateError as error:
            return self._failure_summary(error.code, reset=error.reset, now=now)
        except (OSError, ValueError, TypeError):
            logger.warning("[OverflowReconciliation] state update skipped")
            return self._failure_summary("write_failed", reset=False, now=now)
        prior = self._prior_counts(before_unresolved, records, now)
        return self._summary(
            records, persisted=True, reset=False, expired_removed=expired_removed,
            evicted=len(evicted_keys), prior=prior, now=now, state_status=state_status,
        )

    def _prior_counts(self, prior_records, records, now):
        prior = {
            key: value for key, value in prior_records.items()
            if value["strategy_version"] == self.strategy
        }
        unresolved = {
            key for key, value in prior.items()
            if value["status"] in UNRESOLVED_STATUSES
        }
        current = {
            key: value for key, value in records.items()
            if value["strategy_version"] == self.strategy
        }
        resolved = [current[key]["status"] for key in unresolved if key in current]
        return {
            "prior_unresolved_identities": len(unresolved),
            "prior_resolved_identities": sum(
                1 for status in resolved if status in RECOVERED_STATUSES | ADMITTED_STATUSES
            ),
            "prior_admitted_identities": sum(1 for status in resolved if status in ADMITTED_STATUSES),
            "prior_recovered_identities": sum(1 for status in resolved if status in RECOVERED_STATUSES),
            "prior_terminal_identities": sum(1 for status in resolved if status in TERMINAL_STATUSES),
        }

    def _failure_summary(self, state_status, *, reset=False, now=None):
        now = time.time() if now is None else now
        return self._summary(
            {}, persisted=False, reset=reset, expired_removed=0, evicted=0,
            prior={
                "prior_unresolved_identities": 0, "prior_resolved_identities": 0,
                "prior_admitted_identities": 0, "prior_recovered_identities": 0,
                "prior_terminal_identities": 0,
            }, now=now, state_status=state_status, force_untracked=True,
        )

    def _own_keys(self, keys, strategies):
        return {key for key in keys if strategies.get(key, self.strategy) == self.strategy}

    def _summary(self, records, *, persisted, reset, expired_removed, evicted,
                 prior, now, state_status, force_untracked=False) -> dict:
        own_event_keys = self._own_keys(self._events, self._event_strategies)
        own_untracked_keys = self._own_keys(self._untracked_keys, self._untracked_strategies)
        state_records = {
            key: value for key, value in records.items()
            if value["strategy_version"] == self.strategy
        }
        untracked_keys = set(own_untracked_keys)
        if force_untracked or not persisted:
            untracked_keys |= own_event_keys
        else:
            untracked_keys |= {key for key in own_event_keys if key not in state_records}
        round_keys = own_event_keys | own_untracked_keys
        states = {status: 0 for status in sorted(STATUSES)}
        for key in round_keys - untracked_keys:
            if key in state_records:
                states[state_records[key]["status"]] += 1
        reasons = Counter()
        occurrences = 0
        untracked_occ = self._untracked_occurrences
        for key in own_event_keys:
            event = self._events[key]
            occurrences += event["unadmitted"]
            reasons.update(event["reasons"])
            if key in untracked_keys:
                untracked_occ += event["unadmitted"]
        reasons.update(self._untracked_reasons)
        occurrences += self._untracked_occurrences
        recovered = sum(1 for key in round_keys if key not in untracked_keys
                        and key in state_records and state_records[key]["status"] in RECOVERED_STATUSES)
        admitted = sum(1 for key in round_keys if key not in untracked_keys
                       and key in state_records and state_records[key]["status"] in ADMITTED_STATUSES)
        terminal = sum(1 for key in round_keys if key not in untracked_keys
                       and key in state_records and state_records[key]["status"] in TERMINAL_STATUSES)
        registry = {
            "total": len(state_records),
            "recovered": sum(1 for value in state_records.values() if value["status"] in RECOVERED_STATUSES),
            "admitted_pending": sum(1 for value in state_records.values()
                                    if value["status"] in ADMITTED_STATUSES),
            "terminal": sum(1 for value in state_records.values() if value["status"] in TERMINAL_STATUSES),
            "unknown": sum(1 for value in state_records.values() if value["status"] in UNRESOLVED_STATUSES),
            "expired_removed": expired_removed,
            "evicted": evicted,
        }
        return {
            "schema": SCHEMA,
            "unadmitted_occurrences": occurrences,
            "unique_identities": len(round_keys),
            "unique_identities_exact": not self._untracked_keys_truncated,
            "by_reason": dict(sorted(reasons.items())),
            "states": states,
            "recovered_identities": recovered,
            "admitted_pending_identities": admitted,
            "terminal_identities": terminal,
            "unknown_identities": len(round_keys) - recovered - admitted - terminal,
            "untracked_occurrences": untracked_occ,
            "untracked_identities": len(untracked_keys),
            "untracked_identities_exact": not self._untracked_keys_truncated,
            **prior,
            "state_persisted": persisted,
            "tracking_complete": bool(persisted and state_status in {"ok", "missing"} and not self._degraded
                                      and not untracked_keys and not untracked_occ
                                      and not self._untracked_keys_truncated),
            "state_read_status": state_status,
            "registry_reset": bool(reset),
            "registry": registry,
            "global_registry": {
                "total": len(records), "capacity": MAX_RECORDS, "evicted": evicted,
            },
            "as_of": int(now),
        }


class _DegradedTracker:
    """Keep refresh and continuation work alive when reconciliation cannot start."""

    def __init__(self, strategy, reason, *, now=None):
        self.strategy = str(strategy or "")
        self.reason = str(reason or "tracking_error")
        self.started_at = _now(now)
        self._events = {}
        self._event_strategies = {}
        self._untracked_occurrences = 0
        self._untracked_reasons = Counter()
        self._untracked_keys = set()
        self._untracked_strategies = {}
        self._untracked_keys_truncated = False

    def record_unadmitted(self, strategy, link, feed_url, reason, *, count=1, occurred_at=None):
        code = reason if reason in REASONS else reason_code("overflow", reason)
        self._untracked_occurrences += max(0, int(count))
        self._untracked_reasons[code] += max(0, int(count))
        key = _article_key(strategy, link)
        if key and len(self._untracked_keys) < MAX_RECORDS:
            self._untracked_keys.add(key)
            self._untracked_strategies[key] = str(strategy or "")
        elif key:
            self._untracked_keys_truncated = True

    def note_event(self, *_args, **_kwargs):
        return None

    def flush(self) -> dict:
        state_records = {}
        own_keys = {
            key for key in self._untracked_keys
            if self._untracked_strategies.get(key, self.strategy) == self.strategy
        }
        states = {status: 0 for status in sorted(STATUSES)}
        reasons = dict(sorted(self._untracked_reasons.items()))
        return {
            "schema": SCHEMA, "unadmitted_occurrences": self._untracked_occurrences,
            "unique_identities": len(own_keys),
            "unique_identities_exact": not self._untracked_keys_truncated,
            "by_reason": reasons, "states": states,
            "recovered_identities": 0, "admitted_pending_identities": 0,
            "terminal_identities": 0, "unknown_identities": len(own_keys),
            "untracked_occurrences": self._untracked_occurrences,
            "untracked_identities": len(own_keys),
            "untracked_identities_exact": not self._untracked_keys_truncated,
            "prior_unresolved_identities": 0, "prior_resolved_identities": 0,
            "prior_admitted_identities": 0, "prior_recovered_identities": 0,
            "prior_terminal_identities": 0,
            "state_persisted": False, "tracking_complete": False,
            "state_read_status": self.reason, "registry_reset": False,
            "registry": {"total": 0, "recovered": 0, "admitted_pending": 0,
                         "terminal": 0, "unknown": 0, "expired_removed": 0, "evicted": 0},
            "global_registry": {"total": len(state_records), "capacity": MAX_RECORDS, "evicted": 0},
            "as_of": int(time.time()),
        }

    def close(self):
        return self.flush()


def current():
    return _ACTIVE.get()


def start(strategy: str, *, now=None):
    try:
        tracker = RoundTracker(strategy, now=now)
    except Exception:
        logger.warning("[OverflowReconciliation] tracker start degraded")
        tracker = _DegradedTracker(strategy, "tracking_error", now=now)
    try:
        token = _ACTIVE.set(tracker)
        tracker._token = token
    except Exception:
        logger.warning("[OverflowReconciliation] tracker context degraded")
    return tracker


def close(tracker) -> dict:
    if tracker is None:
        return {}
    try:
        return tracker.flush()
    except Exception:
        logger.warning("[OverflowReconciliation] tracker close degraded")
        return _DegradedTracker(getattr(tracker, "strategy", ""), "close_failed").flush()
    finally:
        token = getattr(tracker, "_token", None)
        if token is not None:
            try:
                _ACTIVE.reset(token)
            except ValueError:
                pass


def safe_start(strategy: str, *, now=None):
    """Start reconciliation without ever blocking refresh or continuation work."""
    try:
        return start(strategy, now=now)
    except Exception:
        logger.warning("[OverflowReconciliation] tracker start unavailable")
        tracker = _DegradedTracker(strategy, "start_failed", now=now)
        try:
            token = _ACTIVE.set(tracker)
            tracker._token = token
        except Exception:
            pass
        return tracker


def safe_flush(tracker) -> dict:
    try:
        return tracker.flush()
    except Exception:
        logger.warning("[OverflowReconciliation] tracker flush degraded")
        return _DegradedTracker(getattr(tracker, "strategy", ""), "flush_failed").flush()


def safe_close(tracker) -> dict:
    try:
        return close(tracker)
    except Exception:
        logger.warning("[OverflowReconciliation] tracker close degraded")
        return _DegradedTracker(getattr(tracker, "strategy", ""), "close_failed").flush()


def overview(strategy: str, *, now=None) -> dict:
    """Read-only bounded view; never creates files or mutates records."""
    now = _now(now)
    target = str(strategy or "")
    records = {}
    state_status = "missing"
    reset = False
    if _state_present():
        try:
            records, state_status = _read_locked()
        except _StateError as error:
            records, state_status, reset = {}, error.code, error.reset
    records = {
        key: value for key, value in records.items()
        if now - value["updated_at"] <= TTL_SECONDS
    }
    selected = {
        key: value for key, value in records.items()
        if value["strategy_version"] == target
    }
    states = {status: 0 for status in sorted(STATUSES)}
    for record in selected.values():
        states[record["status"]] += 1
    recovered = sum(states[status] for status in RECOVERED_STATUSES)
    admitted = sum(states[status] for status in ADMITTED_STATUSES)
    terminal = sum(states[status] for status in TERMINAL_STATUSES)
    unknown = sum(states[status] for status in UNRESOLVED_STATUSES)
    return {
        "schema": SCHEMA,
        "total": len(selected),
        "recovered": recovered,
        "admitted_pending": admitted,
        "terminal": terminal,
        "unknown": unknown,
        "states": states,
        "global_total": len(records),
        "global_capacity": MAX_RECORDS,
        "state_read_status": state_status,
        "reset": bool(reset),
        "as_of": int(now),
    }


def _active_tracker():
    return _ACTIVE.get()


def record_unadmitted(strategy, link, feed_url, reason, *, count=1):
    tracker = _active_tracker()
    if tracker is None:
        return
    try:
        tracker.record_unadmitted(strategy, link, feed_url, reason, count=count)
    except Exception:
        tracker._untracked_occurrences = getattr(tracker, "_untracked_occurrences", 0) + max(0, int(count))
        try:
            code = reason if reason in REASONS else reason_code("overflow", reason)
            tracker._untracked_reasons[code] += max(0, int(count))
        except Exception:
            pass
        logger.warning("[OverflowReconciliation] unadmitted event not tracked")


def note_event(strategy, link, kind, *, feed_url=""):
    tracker = _active_tracker()
    if tracker is None:
        return
    try:
        tracker.note_event(strategy, link, kind, feed_url=feed_url)
    except Exception:
        logger.warning("[OverflowReconciliation] outcome event not tracked")


def observe_outcome(strategy, link, reason, *, feed_url=""):
    reason = str(reason or "")
    kind = _OUTCOME_EVENTS.get(reason) or _STATE_EVENTS.get(reason)
    if kind is None and reason in store.TERMINAL_STATES:
        kind = "terminal_unscored"
    if kind:
        note_event(strategy, link, kind, feed_url=feed_url)
