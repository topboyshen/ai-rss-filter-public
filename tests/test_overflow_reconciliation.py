"""Unadmitted overflow work is traceable without raw links or SQLite item writes."""

import json
import re
import time

from core import processor
from services import natural_scoring
from services import natural_score_continuations as store
from services import overflow_reconciliation as reconciliation
from services import refresh
from tests.test_natural_continuation_terminal_outcomes import _real_refresh
from tests.test_natural_score_continuation import (
    FEED, LINK, PROMPT, SUMMARY, TITLE, _entry, _make_due, _record, _rows, pipeline,  # noqa: F401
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


def test_queue_full_trace_reappearance_completion_and_restart(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    stats, _, _, items, _ = _capped(monkeypatch, p)
    strategy = p.cfg["scoring_strategy_version"]
    monkeypatch.setattr(store, "MAX_ACTIVE_RECORDS", 1)
    occupant = LINK + "/occupant"
    assert store.enqueue(strategy, occupant, _payload(occupant), initial_attempts=0) == "stored"

    first = refresh._execute_feed_refresh()

    assert first["status"] == "partial"
    assert first["rss_overflow_seen"] == first["rss_overflow_unique_entries"] == 1
    assert first["rss_overflow_duplicate_entries"] == 0
    assert first["rss_overflow_pending"] == first["rss_overflow_unadmitted"] == 1
    assert first["source_entries"] == first["usable_entries"] == 2
    assert first["usable_entries"] == first["head_entries"] + first["rss_overflow_seen"]
    assert first["rss_overflow_unique_entries"] == (
        stats[-1]["total"] - stats[-1]["head_entries"] + stats[-1]["rss_overflow_pending"]
    )
    summary = first["overflow_reconciliation"]
    assert summary["unadmitted_occurrences"] == summary["unique_identities"] == 1
    assert summary["by_reason"] == {"overflow_journal_full": 1}
    assert summary["recovered_identities"] == 0 and summary["unknown_identities"] == 1
    assert summary["untracked_identities"] == summary["untracked_occurrences"] == 0
    assert summary["state_persisted"] is True
    assert summary["states"]["unadmitted"] == 1
    state_path = reconciliation._state_path()
    raw = state_path.read_text(encoding="utf-8")
    for marker in (LINK, TITLE, SUMMARY, FEED, occupant):
        assert marker not in raw
    state = json.loads(raw)
    key = store.identity(strategy, LINK)[2]
    assert state["records"][key]["status"] == "unadmitted"
    assert state["records"][key]["unadmitted_occurrences"] == 1

    with store.locked_record(strategy, occupant) as record:
        record.save(record.data | {"state": "completed", "updated_at": time.time()})
    second = refresh._execute_feed_refresh()

    assert second["rss_overflow_unadmitted"] == 0
    assert second["rss_overflow_admitted_pending"] == 1
    assert second["overflow_reconciliation"]["prior_unresolved_identities"] == 1
    assert second["overflow_reconciliation"]["prior_resolved_identities"] == 1
    saved = _record(p.cfg)
    assert saved["state"] == "pending" and saved["attempts"] == 0
    after_admit = json.loads(state_path.read_text(encoding="utf-8"))["records"][key]
    assert after_admit["status"] == "admitted" and after_admit["reappearances"] == 1

    _make_due(p.cfg)
    third = refresh._execute_feed_refresh()

    assert third["score_continuations"]["completed"] == 1
    assert len(p.calls) == 1
    cache, signals = _rows()
    assert len(cache) == len(signals) == 1
    completed = json.loads(state_path.read_text(encoding="utf-8"))["records"][key]
    assert completed["status"] == "completed" and completed["completed"] == 1
    assert third["overflow_reconciliation"]["registry"]["recovered"] >= 1

    processor._transport_retry_counts.clear()
    p.scorer.clear_runtime_cache()
    fourth = refresh._execute_feed_refresh()
    assert len(p.calls) == 1 and fourth["rss_overflow_pending"] == 0
    assert len(_rows()[1]) == 1


def test_reconciliation_bounds_occurrences_identity_and_privacy(monkeypatch, pipeline):  # noqa: F811
    monkeypatch.setattr(reconciliation, "MAX_RECORDS", 2)
    strategy = "reconciliation-bound-test"
    tracker = reconciliation.start(strategy)
    for number in range(2):
        reconciliation.record_unadmitted(
            strategy, f"https://article.invalid/{number}", f"https://feed.invalid/{number}",
            "overflow_journal_full",
        )
    reconciliation.record_unadmitted(
        strategy, "https://article.invalid/third", "https://feed.invalid/third",
        "overflow_journal_full",
    )
    reconciliation.record_unadmitted(
        strategy, "https://article.invalid/third", "https://feed.invalid/other",
        "overflow_storage_busy",
    )
    summary = tracker.close()
    assert summary["unadmitted_occurrences"] == 4
    assert summary["unique_identities"] == 3
    assert summary["untracked_identities"] == 1
    assert summary["untracked_occurrences"] == 2
    assert summary["registry"]["total"] == 2
    assert summary["by_reason"] == {"overflow_journal_full": 3, "overflow_storage_busy": 1}
    assert summary["unknown_identities"] == 3 and summary["recovered_identities"] == 0
    raw = reconciliation._state_path().read_text(encoding="utf-8")
    for marker in ("article.invalid", "feed.invalid"):
        assert marker not in raw
    overview = reconciliation.overview(strategy)
    assert overview["total"] == overview["unknown"] == 2
    assert reconciliation.overview(strategy, now=time.time() + reconciliation.TTL_SECONDS + 5)["total"] == 0

    later = reconciliation.start(strategy)
    reconciliation.observe_outcome(strategy, "https://article.invalid/0", "cache")
    resolved = later.close()
    assert resolved["prior_unresolved_identities"] == 2
    assert resolved["prior_resolved_identities"] == 1
    assert resolved["registry"]["recovered"] == 1


def test_reconciliation_write_failure_is_explicit(monkeypatch, pipeline):  # noqa: F811
    strategy = "reconciliation-write-failure"

    def fail(_records):
        raise OSError("synthetic reconciliation write failure")

    monkeypatch.setattr(reconciliation, "_write_locked", fail)
    tracker = reconciliation.start(strategy)
    reconciliation.record_unadmitted(
        strategy, "https://article.invalid/fail", "https://feed.invalid/fail",
        "overflow_storage_unavailable",
    )
    summary = tracker.close()
    assert summary["state_persisted"] is False
    assert summary["untracked_identities"] == summary["untracked_occurrences"] == 1
    assert summary["unknown_identities"] == 1 and summary["recovered_identities"] == 0
    assert summary["by_reason"] == {"overflow_storage_unavailable": 1}


def test_admission_details_distinguish_full_invalid_and_busy(monkeypatch, pipeline):  # noqa: F811
    strategy = "reconciliation-detail-test"
    bad_link = "https://article.invalid/invalid"
    outcomes = store.enqueue_overflow(strategy, {bad_link: {}}, return_details=True)
    assert outcomes[bad_link] == {"outcome": "invalid", "reason": "invalid_payload"}
    monkeypatch.setattr(store, "MAX_ACTIVE_RECORDS", 1)
    first = "https://article.invalid/first"
    second = "https://article.invalid/second"
    assert store.enqueue_overflow(strategy, {first: _payload(first)}, return_details=True)[first] == {
        "outcome": "stored", "reason": "stored",
    }
    assert store.enqueue_overflow(strategy, {second: _payload(second)}, return_details=True)[second] == {
        "outcome": "full", "reason": "capacity_full",
    }
    third = "https://article.invalid/busy"
    with store._lock(store.journal_directory() / ".lock"):
        busy = store.enqueue_overflow(strategy, {third: _payload(third)}, return_details=True)
    assert busy[third] == {"outcome": "unadmitted", "reason": "storage_busy"}


def test_duplicate_reread_failure_has_a_distinct_reason(monkeypatch, pipeline):  # noqa: F811
    strategy = "reconciliation-reread-test"
    link = "https://article.invalid/reread"
    assert store.enqueue(strategy, link, _payload(link), initial_attempts=0) == "stored"
    cfg = {"scoring_strategy_version": strategy}

    def fail_locked(*_args, **_kwargs):
        raise store.ContinuationBusy("synthetic busy")

    monkeypatch.setattr(store, "locked_record", fail_locked)
    details = {}
    states = natural_scoring.admit_overflow(cfg, {link: _payload(link)}, details=details)
    assert link not in states
    assert details[link] == "duplicate_read_failed"


def test_storage_write_failure_records_unavailable_reason(monkeypatch, pipeline):  # noqa: F811
    strategy = "reconciliation-write-reason-test"
    link = "https://article.invalid/write"
    original = store._write

    def fail_write(target, data):
        if data.get("link") == link:
            raise OSError("synthetic write failure")
        return original(target, data)

    monkeypatch.setattr(store, "_write", fail_write)
    outcomes = store.enqueue_overflow(strategy, {link: _payload(link)}, return_details=True)
    assert outcomes[link] == {"outcome": "unadmitted", "reason": "storage_unavailable"}


def test_scrolled_out_unadmitted_stays_explicitly_unknown(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    stats, _, _, items, _ = _capped(monkeypatch, p)
    strategy = p.cfg["scoring_strategy_version"]
    monkeypatch.setattr(store, "MAX_ACTIVE_RECORDS", 0)
    first = refresh._execute_feed_refresh()
    assert first["rss_overflow_unadmitted"] == 1
    assert first["overflow_reconciliation"]["unknown_identities"] == 1
    items[:] = [_entry(link=LINK + "/head", title="First")]
    monkeypatch.setattr(store, "MAX_ACTIVE_RECORDS", 128)
    second = refresh._execute_feed_refresh()
    assert second["rss_overflow_unadmitted"] == second["rss_overflow_pending"] == 0
    assert second["overflow_reconciliation"]["prior_unresolved_identities"] == 1
    assert second["overflow_reconciliation"]["prior_resolved_identities"] == 0
    assert second["overflow_reconciliation"]["registry"]["unknown"] == 1
    overview = reconciliation.overview(strategy)
    assert overview["total"] == overview["unknown"] == 1
    assert reconciliation._state_path().exists()


def test_duplicate_tail_entries_conserve_counts_and_deduplicate_identity(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    stats, _, _, items, _ = _capped(monkeypatch, p)
    monkeypatch.setattr(store, "MAX_ACTIVE_RECORDS", 0)
    items[:] = [_entry(link=LINK + "/head", title="First"), _entry(), _entry()]
    first = refresh._execute_feed_refresh()
    assert first["source_entries"] == first["usable_entries"] == 3
    assert first["head_entries"] == first["rss_overflow_unique_entries"] == 1
    assert first["rss_overflow_seen"] == 2
    assert first["rss_overflow_duplicate_entries"] == 1
    assert first["rss_overflow_pending"] == first["rss_overflow_unadmitted"] == 1
    assert first["usable_entries"] == first["head_entries"] + first["rss_overflow_seen"]
    assert first["rss_overflow_unique_entries"] == (
        stats[-1]["total"] - stats[-1]["head_entries"] + stats[-1]["rss_overflow_pending"]
    )
    summary = first["overflow_reconciliation"]
    assert summary["unique_identities"] == summary["unadmitted_occurrences"] == 1
    assert summary["by_reason"] == {"overflow_journal_full": 1}


def test_refresh_reports_storage_unavailable_reason(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    _, _, _, items, _ = _capped(monkeypatch, p)
    original = store._write

    def fail_write(target, data):
        if data.get("link") == LINK:
            raise OSError("synthetic journal write failure")
        return original(target, data)

    monkeypatch.setattr(store, "_write", fail_write)
    result = refresh._execute_feed_refresh()
    assert result["rss_overflow_unadmitted"] == 1
    assert result["overflow_reconciliation"]["by_reason"] == {"overflow_storage_unavailable": 1}
    assert _record(p.cfg) is None


def test_head_deferred_journal_full_records_reconciliation(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    _, _, _, items, _ = _real_refresh(monkeypatch, p)
    items[:] = [_entry()]
    monkeypatch.setattr(store, "MAX_ACTIVE_RECORDS", 0)
    result = refresh._execute_feed_refresh()
    assert result["score_deferred_entries"] == result["score_deferred_unadmitted"] == 1
    summary = result["overflow_reconciliation"]
    assert summary["unadmitted_occurrences"] == summary["unique_identities"] == 1
    assert summary["by_reason"] == {"head_journal_full": 1}
    assert summary["states"]["unadmitted"] == 1 and summary["unknown_identities"] == 1
    assert result["score_continuations"]["remaining"]["active"] == 0
