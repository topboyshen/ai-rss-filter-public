"""A durable completed decision is retried as a write, never a paid score."""
import sqlite3
import time
from types import SimpleNamespace

import pytest

from core import processor
from services import natural_scoring
from services import natural_score_continuations as store
from tests.test_natural_score_continuation import (
    LINK, _make_due, _record, _rows, pipeline,  # noqa: F401
)


@pytest.mark.parametrize("terminal_neutral", [False, True])
@pytest.mark.parametrize("cache_rejected", [False, True])
def test_restart_after_failed_final_write_only_retries_frozen_decision(
    monkeypatch, pipeline, terminal_neutral, cache_rejected,  # noqa: F811
):
    p = pipeline
    p.cfg["cache_rejected_entries"] = cache_rejected
    assert p.run() == (None, processor.SCORE_DEFERRED_REASON)
    if terminal_neutral:
        _make_due(p.cfg)
        assert p.resume()["deferred"] == 1
    else:
        p.control["mode"] = "recovered"
    _make_due(p.cfg)
    name = "store_backtest_signal" if terminal_neutral and not cache_rejected else "set_cached_entry"
    real_write = getattr(processor.DB, name)

    def fail(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(processor.DB, name, fail)
    assert p.resume()["errors"] == 1
    paid = len(p.calls)
    saved = _record(p.cfg)
    assert saved["state"] == "commit_pending" and saved["frozen_result"]["result"]["score"] == (
        4.0 if terminal_neutral else 8.0
    )
    assert _rows() == ([], [])
    processor._transport_retry_counts.clear()
    processor._transport_pending_writes.clear()
    p.scorer.clear_runtime_cache()
    monkeypatch.setattr(processor.DB, name, real_write)
    _make_due(p.cfg)
    assert p.resume()["completed"] == 1 and len(p.calls) == paid
    cache, signals = _rows()
    assert len(signals) == 1
    assert len(cache) == int(cache_rejected or not terminal_neutral)
    assert signals[0]["score"] == (4.0 if terminal_neutral else 8.0)
    assert _record(p.cfg)["state"] == "completed"


def test_committed_but_unacknowledged_write_is_reused_after_restart(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    assert p.run()[1] == processor.SCORE_DEFERRED_REASON
    p.control["mode"] = "recovered"
    _make_due(p.cfg)
    real_write = processor.DB.set_cached_entry

    def write_then_fail(*args, **kwargs):
        real_write(*args, **kwargs)
        raise sqlite3.OperationalError("acknowledgement lost")

    monkeypatch.setattr(processor.DB, "set_cached_entry", write_then_fail)
    assert p.resume()["errors"] == 1
    before, paid = _rows(), len(p.calls)
    processor._transport_retry_counts.clear()
    processor._transport_pending_writes.clear()
    p.scorer.clear_runtime_cache()
    _make_due(p.cfg)
    assert p.resume()["completed"] == 1
    assert _rows() == before and len(p.calls) == paid
    assert _record(p.cfg)["state"] == "completed"


@pytest.mark.parametrize("legacy", [False, True])
def test_compatible_frozen_scores_do_not_request_a_new_verdict(monkeypatch, pipeline, legacy):  # noqa: F811
    p = pipeline
    assert p.run()[1] == processor.SCORE_DEFERRED_REASON
    _make_due(p.cfg)
    p.control["mode"] = "recovered"

    def fail(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(processor.DB, "set_cached_entry", fail)
        assert p.resume()["errors"] == 1
    paid = len(p.calls)
    with store.locked_record(p.cfg["scoring_strategy_version"], LINK) as record:
        data = record.data
        result = data["frozen_result"]["result"]
        for field in ("original_model_score", "retryable_no_verdict", "budget_retry_at"):
            assert field in result
            if legacy:
                del result[field]
        data["next_attempt_at"] = data["created_at"]
        record.save(data)
    processor._transport_pending_writes.clear()
    p.scorer.clear_runtime_cache()
    assert p.resume()["completed"] == 1
    assert len(p.calls) == paid and len(_rows()[1]) == 1
    assert _record(p.cfg)["state"] == "completed"


def test_normal_unjournaled_io_failure_is_not_mislabelled_as_deferral(pipeline):  # noqa: F811
    p = pipeline

    def broken(*_args):
        raise OSError("ordinary failure")

    from tests.test_natural_score_continuation import FEED, PROMPT, _entry

    with pytest.raises(OSError, match="ordinary failure"):
        natural_scoring.run_with_continuation(
            _entry(), PROMPT, p.cfg, FEED, "", broken, capture=True,
        )
    assert _record(p.cfg) is None and _rows() == ([], [])


def test_not_due_journal_does_not_fill_process_local_retry_registry(pipeline):  # noqa: F811
    p = pipeline
    assert p.run()[1] == processor.SCORE_DEFERRED_REASON
    before = _record(p.cfg)
    processor._transport_retry_counts.clear()
    for _ in range(5):
        assert p.run(persist=False)[1] == processor.SCORE_DEFERRED_REASON
    assert len(p.calls) == 2 and processor._transport_retry_counts == {}
    assert _record(p.cfg) == before  # Duplicate arrivals cannot postpone due time forever.
    _make_due(p.cfg)
    p.control["mode"] = "recovered"
    assert p.resume()["completed"] == 1 and len(p.calls) == 3


@pytest.mark.parametrize("expire_via_sweep", [False, True])
def test_expired_frozen_result_cannot_be_written_by_webhook_or_legacy_memory(
    monkeypatch, pipeline, expire_via_sweep,  # noqa: F811
):
    p = pipeline
    assert p.run()[1] == processor.SCORE_DEFERRED_REASON
    _make_due(p.cfg)
    assert p.resume()["deferred"] == 1
    _make_due(p.cfg)
    real_write = processor.DB.set_cached_entry

    def fail(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(processor.DB, "set_cached_entry", fail)
    assert p.resume()["errors"] == 1
    assert processor._transport_pending_writes
    paid = len(p.calls)
    later = time.time() + store.TTL_SECONDS + 1
    monkeypatch.setattr(store, "time", SimpleNamespace(time=lambda: later))
    monkeypatch.setattr(natural_scoring, "time", SimpleNamespace(time=lambda: later))
    if expire_via_sweep:
        assert store.pending(p.cfg) == []
    monkeypatch.setattr(processor.DB, "set_cached_entry", real_write)
    assert p.run(persist=False) == (None, processor.SCORE_TERMINAL_UNSCORED_REASON)
    assert len(p.calls) == paid and _rows() == ([], [])
    assert _record(p.cfg)["state"] == "commit_pending"
    assert _record(p.cfg)["manual_review"] == "expired"
    assert processor._transport_pending_writes == {}


@pytest.mark.parametrize("change", ["strategy", "feed"])
def test_frozen_write_on_contract_change_requires_manual_review(pipeline, monkeypatch, change, caplog):  # noqa: F811
    p = pipeline
    assert p.run()[1] == processor.SCORE_DEFERRED_REASON
    _make_due(p.cfg)
    p.control["mode"] = "recovered"

    def fail(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(processor.DB, "set_cached_entry", fail)
        assert p.resume()["errors"] == 1
    _make_due(p.cfg)
    before, paid = _record(p.cfg), len(p.calls)
    cfg = dict(p.cfg, scoring_strategy_version="new") if change == "strategy" else dict(p.cfg, feeds=[])
    result = p.resume(cfg)
    assert result["attempted"] == 0 and result["remaining"]["manual_review"] == 1
    assert "requires manual review" in caplog.text
    processor._transport_pending_writes.clear()
    assert p.resume()["attempted"] == 0
    assert p.run(persist=False) == (None, processor.SCORE_TERMINAL_UNSCORED_REASON)
    saved = _record(p.cfg)
    assert saved["manual_review"] == "contract_changed" and saved["state"] == "commit_pending"
    for field in ("attempts", "payload", "frozen_result"):
        assert saved[field] == before[field]
    assert len(p.calls) == paid and _rows() == ([], [])


def test_old_completion_reclaimed_only_when_same_strategy_ledger_is_readable(pipeline, monkeypatch):  # noqa: F811
    from db import query_support

    p = pipeline
    assert p.run()[1] == processor.SCORE_DEFERRED_REASON
    payload = _record(p.cfg)["payload"]
    _make_due(p.cfg)
    p.control["mode"] = "recovered"
    assert p.resume()["completed"] == 1
    saved, paid = _record(p.cfg), len(p.calls)
    other = dict(p.cfg, scoring_strategy_version="other")
    assert store.enqueue("other", LINK, payload) == "stored"
    with store.locked_record("other", LINK) as record:
        record.save(record.data | {"state": "completed"})
    later = time.time() + store.TOMBSTONE_RETENTION_SECONDS + 1
    monkeypatch.setattr(store, "time", SimpleNamespace(time=lambda: later))

    def unavailable():
        raise sqlite3.OperationalError("database unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(query_support, "locked_read_connection", unavailable)
        assert p.resume()["attempted"] == 0
        assert _record(p.cfg) == saved
    assert p.resume()["attempted"] == 0
    assert _record(p.cfg) is None and _record(other)["state"] == "completed"
    assert p.run(persist=False)[1] == "cache" and len(p.calls) == paid
