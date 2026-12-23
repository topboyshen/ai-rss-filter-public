"""Durable staging for overflow work that cannot enter the strict journal."""
import re
import sqlite3
from types import SimpleNamespace

import pytest

from core import processor
from services import natural_overflow_staging as staging
from services import natural_scoring
from services import natural_score_continuations as store
from services import refresh
from tests.test_natural_continuation_terminal_outcomes import _real_refresh
from tests.test_natural_score_continuation import (  # noqa: F401
    FEED, LINK, PROMPT, SUMMARY, TITLE, _entry, _make_due, _record, _rows, pipeline,
)


def _payload(link=LINK):
    return {
        "title": TITLE, "link": link, "summary": SUMMARY, "prompt": PROMPT,
        "feed_url": FEED, "few_shot_context": "",
    }


def _capped(monkeypatch, p):
    p.control["mode"] = "recovered"
    stats, recorded, counts, items, cached = _real_refresh(monkeypatch, p)
    p.cfg["feeds"][0]["max_entries"] = 1
    p.cfg["_blacklist_re"] = re.compile("First")
    items[:] = [_entry(link=LINK + "/head", title="First"), _entry()]
    return stats, recorded, counts, items, cached


def test_tail_overflow_is_staged_when_journal_full_and_promotes_without_feed(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    _capped(monkeypatch, p)
    strategy = p.cfg["scoring_strategy_version"]
    monkeypatch.setattr(store, "MAX_ACTIVE_RECORDS", 1)
    occupant = LINK + "/occupant"
    assert store.enqueue(strategy, occupant, _payload(occupant), initial_attempts=0) == "stored"
    first = refresh._execute_feed_refresh()
    assert first["rss_overflow_unadmitted"] == 1
    assert first["rss_overflow_staged"] == 1
    staged = staging.lookup(strategy, LINK)
    assert staged["state"] == "staged" and staged["payload"]["title"] == TITLE
    assert staged["payload"]["feed_url"] == FEED
    assert _record(p.cfg) is None
    assert first["source_results"][0]["rss_overflow_staged"] == 1

    # Releasing capacity hands off the staged input without requiring the item
    # to reappear at the head of the feed.
    with store.locked_record(strategy, occupant) as record:
        record.save(record.data | {"state": "completed"})
    resumed = p.resume()
    assert resumed["staging"]["promoted_before"]["promoted"] == 1
    assert staging.lookup(strategy, LINK) is None
    assert _record(p.cfg)["state"] == "pending"
    _make_due(p.cfg)
    p.control["mode"] = "recovered"
    result = p.resume()
    assert result["completed"] == 1
    cache, signals = _rows()
    assert len(cache) == len(signals) == 1


def test_head_deferral_is_staged_when_journal_full_and_resumes(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    strategy = p.cfg["scoring_strategy_version"]
    monkeypatch.setattr(store, "MAX_ACTIVE_RECORDS", 0)
    assert p.run()[1] == processor.SCORE_DEFERRED_REASON
    assert _record(p.cfg) is None
    staged = staging.lookup(strategy, LINK)
    assert staged["state"] == "staged"
    assert staged["payload"]["title"] == TITLE and staged["payload"]["prompt"] == PROMPT
    monkeypatch.setattr(store, "MAX_ACTIVE_RECORDS", 128)
    p.control["mode"] = "recovered"
    first = p.resume()
    assert first["staging"]["promoted_before"]["promoted"] == 1
    assert staging.lookup(strategy, LINK) is None
    _make_due(p.cfg)
    paid = len(p.calls)
    second = p.resume()
    assert second["completed"] == 1 and len(p.calls) == paid + 1
    assert _record(p.cfg)["attempts"] == 2
    assert _rows()[1][0]["score"] == 8.0


def test_staging_ttl_and_contract_change_stop_automatic_scoring(monkeypatch, pipeline, caplog):  # noqa: F811
    p = pipeline
    strategy = p.cfg["scoring_strategy_version"]
    clock = [1000.0]
    monkeypatch.setattr(staging, "time", SimpleNamespace(time=lambda: clock[0]))
    assert staging.stage(strategy, LINK, _payload(), reason="capacity_full") == "stored"
    later = 1000.0 + staging.TTL_SECONDS + 1
    with caplog.at_level("WARNING", logger=staging.logger.name):
        result = staging.promote(strategy, now=later)
    assert result["expired"] == 1
    saved = staging.lookup(strategy, LINK)
    assert saved["state"] == "expired" and "payload" not in saved
    assert saved["stop_reason"] == "staging_ttl_exceeded"
    assert "expired" in caplog.text and "automatic scoring stopped" in caplog.text
    assert _record(p.cfg) is None
    # Expired tombstones never revive or disappear immediately.
    assert staging.promote(strategy, now=later + 1)["expired"] == 0
    assert staging.lookup(strategy, LINK)["state"] == "expired"

    other = LINK + "/other"
    assert staging.stage(strategy, other, _payload(other)) == "stored"
    changed = staging.promote("another-strategy", now=later + 2)
    assert changed["contract_changed"] == 1
    saved_other = staging.lookup(strategy, other)
    assert saved_other["state"] == "contract_changed" and "payload" not in saved_other


def test_staging_capacity_and_bytes_are_bounded(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    strategy = p.cfg["scoring_strategy_version"]
    monkeypatch.setattr(staging, "MAX_RECORDS", 1)
    assert staging.stage(strategy, LINK, _payload()) == "stored"
    assert staging.stage(strategy, LINK + "/second", _payload(LINK + "/second")) == "full"
    assert staging.overview(strategy)["staged"] == 1

    monkeypatch.setattr(staging, "MAX_RECORDS", 10)
    monkeypatch.setattr(staging, "MAX_BYTES", 1)
    assert staging.stage(strategy, LINK + "/third", _payload(LINK + "/third")) == "full"


def test_busy_tail_read_is_pending_and_ordinary_error_is_not_missing_verdict(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    item = _entry()
    original = processor.DB.get_cached_entry

    def busy(_link):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(processor.DB, "get_cached_entry", busy)
    _result, reason = processor._feed_overflow_outcome(item, PROMPT, p.cfg, FEED, capture=True)
    assert _result is None and reason == "unadmitted"
    assert staging.lookup(p.cfg["scoring_strategy_version"], LINK)["state"] == "staged"

    monkeypatch.setattr(processor.DB, "get_cached_entry", original)
    other = _entry(link=LINK + "/error")
    monkeypatch.setattr(
        processor.DB, "get_cached_entry",
        lambda _link: (_ for _ in ()).throw(RuntimeError("synthetic ordinary failure")),
    )
    _result, reason = processor._feed_overflow_outcome(other, PROMPT, p.cfg, FEED, capture=False)
    assert _result is None and reason == "overflow_error"
    assert staging.lookup(p.cfg["scoring_strategy_version"], other.link) is None


def test_tail_missing_verdict_is_isolated_once(pipeline):  # noqa: F811
    p = pipeline
    assert natural_scoring.isolate_tail_missing_verdict(p.cfg, LINK, "unverifiable_verdict")
    saved = _record(p.cfg)
    assert saved["state"] == "invalid" and saved["stop_reason"] == "missing_cached_verdict"
    assert saved["stop_detail"] == "unverifiable_verdict"
    assert natural_scoring.overflow_state(
        _entry(), PROMPT, p.cfg, FEED, "", capture=True,
    ) == "missing_cached_verdict"


def test_staged_input_clears_when_direct_admission_succeeds(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    strategy = p.cfg["scoring_strategy_version"]
    monkeypatch.setattr(store, "MAX_ACTIVE_RECORDS", 0)
    assert natural_scoring.overflow_state(
        _entry(), PROMPT, p.cfg, FEED, "", capture=True,
    ) == "unadmitted"
    assert staging.lookup(strategy, LINK)["state"] == "staged"
    monkeypatch.setattr(store, "MAX_ACTIVE_RECORDS", 128)
    assert natural_scoring.overflow_state(
        _entry(), PROMPT, p.cfg, FEED, "", capture=True,
    ) == "pending"
    assert staging.lookup(strategy, LINK) is None
    assert _record(p.cfg)["state"] == "pending"


def test_frozen_decision_from_first_write_failure_recovers_without_new_model_call(
    monkeypatch, pipeline,  # noqa: F811
):
    p = pipeline
    strategy = p.cfg["scoring_strategy_version"]
    p.control["mode"] = "recovered"
    real_write = processor.DB.set_cached_entry
    monkeypatch.setattr(
        processor.DB, "set_cached_entry",
        lambda *_a, **_kw: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")),
    )
    with pytest.raises(sqlite3.OperationalError):
        p.run()
    paid = len(p.calls)
    assert paid >= 1 and _rows() == ([], [])
    staged = staging.lookup(strategy, LINK)
    assert staged["state"] == "staged" and staged["frozen_result"]["kind"] == "scored"
    assert _record(p.cfg) is None

    # Simulate process restart: only the durable staged decision survives.
    processor._transport_retry_counts.clear()
    processor._transport_pending_writes.clear()
    p.scorer.clear_runtime_cache()
    monkeypatch.setattr(processor.DB, "set_cached_entry", real_write)
    resumed = p.resume()
    assert resumed["completed"] == 1, resumed
    assert len(p.calls) == paid
    assert staging.lookup(strategy, LINK) is None
    cache, signals = _rows()
    assert len(cache) == len(signals) == 1 and signals[0]["score"] == 8.0


def test_expired_staged_identity_is_not_automatically_rescored(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    strategy = p.cfg["scoring_strategy_version"]
    clock = [1000.0]
    monkeypatch.setattr(staging, "time", SimpleNamespace(time=lambda: clock[0]))
    assert staging.stage(strategy, LINK, _payload()) == "stored"
    monkeypatch.setattr(staging, "time", SimpleNamespace(time=lambda: 1000.0 + staging.TTL_SECONDS + 1))
    assert staging.promote(strategy, now=1000.0 + staging.TTL_SECONDS + 1)["expired"] == 1
    monkeypatch.setattr(staging, "time", lambda: __import__("types").SimpleNamespace(time=lambda: 1000.0 + staging.TTL_SECONDS + 1))
    paid = len(p.calls)
    assert p.run(persist=True) == (None, processor.SCORE_TERMINAL_UNSCORED_REASON)
    assert len(p.calls) == paid
    assert staging.lookup(strategy, LINK)["state"] == "expired"


def test_lost_ack_for_scoring_commit_recovers_staged_decision_without_rescore(
    monkeypatch, pipeline,  # noqa: F811
):
    p = pipeline
    strategy = p.cfg["scoring_strategy_version"]
    p.control["mode"] = "recovered"
    real_write = processor.DB.set_cached_entry

    def committed_then_lost(*args, **kwargs):
        real_write(*args, **kwargs)
        raise sqlite3.OperationalError("lost acknowledgement after commit")

    monkeypatch.setattr(processor.DB, "set_cached_entry", committed_then_lost)
    with pytest.raises(sqlite3.OperationalError):
        p.run()
    paid = len(p.calls)
    assert staging.lookup(strategy, LINK)["frozen_result"]["kind"] == "scored"
    processor._transport_retry_counts.clear()
    processor._transport_pending_writes.clear()
    p.scorer.clear_runtime_cache()
    monkeypatch.setattr(processor.DB, "set_cached_entry", real_write)
    result = p.resume()
    assert result["completed"] == 1 and len(p.calls) == paid
    assert len(_rows()[1]) == 1 and staging.lookup(strategy, LINK) is None
