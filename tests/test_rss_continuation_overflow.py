"""An RSS score cap limits work in this round, not coverage reporting."""
import re
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from core import processor
from db.event_core import EventCoreConflictError
from services import natural_score_continuations as store
from services import refresh
from tests.test_natural_continuation_terminal_outcomes import _real_refresh
from tests.test_natural_score_continuation import (
    FEED, LINK, PROMPT, SUMMARY, TITLE, _entry, _make_due, _record, _rows,
    pipeline,  # noqa: F401
)


def _capped_refresh(monkeypatch, p):
    p.control["mode"] = "recovered"
    state = _real_refresh(monkeypatch, p)
    p.cfg["feeds"][0]["max_entries"] = 1
    p.cfg["_blacklist_re"] = re.compile("First")
    state[3].insert(0, _entry(link=LINK + "/head", title="First"))
    return state


def test_tail_is_queued_once_and_resumes_after_sliding_out(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    stats, recorded, counts, items, cached = _capped_refresh(monkeypatch, p)
    items.extend([_entry(title="Duplicate"), items[0]])
    first = refresh._execute_feed_refresh()
    assert first["status"] == "partial" and first["collection_complete"] is True
    assert recorded[-1] == (first, first["finished_at"])
    assert first["rss_overflow_seen"] == 3 and first["rss_overflow_pending"] == 1
    assert first["rss_overflow_unadmitted"] == 0
    assert not processor.feed_processing_complete(stats[-1])
    assert "rss_overflow_pending=1" in first["failures"][0]["error"]
    assert not cached and stats[-1]["total"] == counts[-1]["filtered_count"] == 1
    assert not p.calls and _rows() == ([], [])
    saved = _record(p.cfg)
    assert saved["attempts"] == 0 and saved["state"] == "pending"
    assert saved["payload"] == dict(
        link=LINK, title=TITLE, summary=SUMMARY, prompt=PROMPT, feed_url=FEED, few_shot_context="",
    )
    del items[1:]
    _make_due(p.cfg)
    second = refresh._execute_feed_refresh()
    assert second["status"] == "success" and second["score_continuations"]["completed"] == 1
    assert _record(p.cfg)["state"] == "completed" and len(_rows()[1]) == 1
    items.append(_entry())
    third = refresh._execute_feed_refresh()
    assert third["status"] == "success" and third["rss_overflow_pending"] == 0
    assert stats[-1]["total"] == 2 and stats[-1]["cache_hits"] == stats[-1]["passed"] == 1
    assert cached and len(p.calls) == 1


def test_unadmitted_tail_is_visible_without_a_score_or_false_freshness(monkeypatch, pipeline):  # noqa: F811
    stats, recorded, counts, _, cached = _capped_refresh(monkeypatch, pipeline)
    monkeypatch.setattr(store, "MAX_ACTIVE_RECORDS", 0)
    result = refresh._execute_feed_refresh()
    assert result["status"] == "partial" and recorded[-1][1] is None
    assert result["rss_overflow_pending"] == result["rss_overflow_unadmitted"] == 1
    assert not cached and not pipeline.calls and _record(pipeline.cfg) is None
    assert stats[-1]["total"] == counts[-1]["filtered_count"] == 1


def test_ordinary_read_does_not_enqueue_and_blacklisted_tail_does_not_need_a_job(monkeypatch, pipeline):  # noqa: F811
    stats, _, _, _, _ = _capped_refresh(monkeypatch, pipeline)
    _, read, error, _ = processor.process_feed(FEED, PROMPT, cfg=pipeline.cfg, check_output_cache=False)
    assert error is None and read["rss_overflow_pending"] == 1
    assert not processor.feed_processing_complete(read) and _record(pipeline.cfg) is None
    pipeline.cfg["_blacklist_re"] = re.compile("First|" + re.escape(TITLE))
    result = refresh._execute_feed_refresh()
    assert result["status"] == "success" and stats[-1]["blacklist_hits"] == 2
    assert _record(pipeline.cfg) is None and not pipeline.calls


def test_independent_commit_during_tail_admission_reuses_verdict(monkeypatch, pipeline):  # noqa: F811
    stats, _, _, _, cached = _capped_refresh(monkeypatch, pipeline)
    original = processor.natural_scoring.overflow_state

    def race(*args, **kwargs):
        assert pipeline.run()[0] is not None
        return original(*args, **kwargs)

    monkeypatch.setattr(processor.natural_scoring, "overflow_state", race)
    result = refresh._execute_feed_refresh()
    assert result["status"] == "success" and result["rss_overflow_pending"] == 0
    assert stats[-1]["passed"] == 1 and len(pipeline.calls) == 1 and cached
    record = _record(pipeline.cfg)
    assert record["state"] == "completed" and record["attempts"] == 0


def test_deferred_head_at_capacity_is_not_treated_as_durable(monkeypatch, pipeline):  # noqa: F811
    _, recorded, _, _, cached = _real_refresh(monkeypatch, pipeline)
    monkeypatch.setattr(store, "MAX_ACTIVE_RECORDS", 0)
    result = refresh._execute_feed_refresh()
    assert result["status"] == "partial" and recorded[-1][1] is None
    assert result["score_deferred_entries"] == result["score_deferred_unadmitted"] == 1
    assert not cached and _record(pipeline.cfg) is None


@pytest.mark.parametrize("has_usable_item", [False, True])
def test_frozen_conflict_cannot_advance_refresh_or_cache(monkeypatch, pipeline, has_usable_item):  # noqa: F811
    p = pipeline
    p.control["mode"] = "recovered"
    stats, recorded, _, items, cached = _real_refresh(monkeypatch, p)
    if has_usable_item:
        items.insert(0, _entry(link=LINK + "/usable", title="Valid independent article"))
    original = processor.process_entry

    def conflict(entry, *args, **kwargs):
        if entry.link == LINK:
            raise EventCoreConflictError("internal conflict detail")
        return original(entry, *args, **kwargs)

    monkeypatch.setattr(processor, "process_entry", conflict)
    result = refresh._execute_feed_refresh()
    assert result["status"] == ("partial" if has_usable_item else "failed")
    assert result["entry_errors"] == stats[-1]["entry_errors"] == 1
    assert stats[-1]["passed"] == int(has_usable_item)
    assert not processor.feed_processing_complete(stats[-1])
    assert "internal conflict detail" not in str(result)
    assert recorded[-1][1] is None and not cached


def test_full_journal_is_checked_once_per_feed_without_hiding_existing_jobs(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    stats, _, _, items, _ = _capped_refresh(monkeypatch, p)
    monkeypatch.setattr(store, "MAX_ACTIVE_RECORDS", 1)
    existing = LINK + "/already-queued"
    assert store.enqueue(p.cfg["scoring_strategy_version"], existing, {
        "title": TITLE, "summary": SUMMARY, "prompt": PROMPT, "feed_url": FEED,
    }, initial_attempts=0) == "stored"
    items.extend([_entry(link=LINK + "/new"), _entry(link=existing), _entry(link=LINK + "/skip", title="First")])
    checks = []
    original = store._available_records

    def counted(directory):
        checks.append(directory)
        return original(directory)

    monkeypatch.setattr(store, "_available_records", counted)
    result = refresh._execute_feed_refresh()
    assert result["status"] == "partial" and result["rss_overflow_pending"] == 3
    assert result["rss_overflow_unadmitted"] == 2 and checks == [store.journal_directory()]
    assert stats[-1]["blacklist_hits"] == 2 and not p.calls
    _make_due(p.cfg, existing)
    assert p.resume()["completed"] == 1 and len(_rows(existing)[1]) == 1


def test_twenty_tail_entries_use_one_scan_with_database_reads_outside_lock(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    _, _, _, items, _ = _capped_refresh(monkeypatch, p)
    items.extend(_entry(link=LINK + f"/{index}") for index in range(19))
    directory = store.journal_directory()
    directory.mkdir(exist_ok=True)
    reads, scans = [], []
    original_read, original_scan = processor._reuse_feed_tail_entry, store._available_records

    def read(*args):
        # Reacquiring a held journal lock would fail immediately.
        with store._lock(directory / ".lock"):
            reads.append(args[0].link)
        return original_read(*args)

    def scan(path):
        scans.append(path)
        return original_scan(path)

    monkeypatch.setattr(processor, "_reuse_feed_tail_entry", read)
    monkeypatch.setattr(store, "_available_records", scan)
    result = refresh._execute_feed_refresh()
    assert result["rss_overflow_pending"] == 20 and result["rss_overflow_unadmitted"] == 0
    assert scans == [directory] and len(reads) == 40 and not p.calls
    assert result["score_continuations"]["remaining"]["active"] == 20


def test_concurrent_terminal_wins_at_batch_admission(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    _, recorded, _, _, cached = _capped_refresh(monkeypatch, p)
    original = store.enqueue_overflow

    def race(strategy, submissions, **kwargs):
        assert store.enqueue(strategy, LINK, submissions[LINK]) == "stored"
        with store.locked_record(strategy, LINK) as record:
            record.save(record.data | {"state": "expired"})
        return original(strategy, submissions, **kwargs)

    monkeypatch.setattr(store, "enqueue_overflow", race)
    result = refresh._execute_feed_refresh()
    assert result["status"] == "partial" and recorded[-1][1] is None
    assert result["score_terminal_unscored_entries"] == 1 and result["rss_overflow_pending"] == 0
    assert not cached and not p.calls


@pytest.mark.parametrize("initial", ["webhook", "full"])
def test_overflow_preserves_spent_transport_budget_after_restart(monkeypatch, pipeline, initial):  # noqa: F811
    p = pipeline
    with monkeypatch.context() as patch:
        if initial == "full":
            patch.setattr(store, "MAX_ACTIVE_RECORDS", 0)
        assert p.run(persist=initial == "full")[1] == processor.SCORE_DEFERRED_REASON
    assert _record(p.cfg) is None and len(p.calls) == 2
    _capped_refresh(monkeypatch, p)
    p.control["mode"] = "unverdicted"
    assert refresh._execute_feed_refresh()["rss_overflow_pending"] == 1
    assert _record(p.cfg)["attempts"] == 1
    for expected in (2, 3):
        processor._transport_retry_counts.clear()
        p.scorer.clear_runtime_cache()
        _make_due(p.cfg)
        assert p.resume()["attempted"] == 1
        assert _record(p.cfg)["attempts"] == expected
    assert _record(p.cfg)["state"] == "completed" and len(p.calls) == 6


def test_overflow_cannot_publish_zero_attempts_during_first_score(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    _capped_refresh(monkeypatch, p)
    p.control["mode"] = "unverdicted"
    entered, release = threading.Event(), threading.Event()
    p.control["pause"] = (entered, release)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(p.run)
        try:
            assert entered.wait(3)
            result = refresh._execute_feed_refresh()
            assert result["rss_overflow_unadmitted"] == 1 and _record(p.cfg) is None
        finally:
            release.set()
        assert first.result(timeout=3)[1] == processor.SCORE_DEFERRED_REASON
    assert _record(p.cfg)["attempts"] == 1 and len(p.calls) == 2


def test_visible_but_unsynced_initial_journal_is_unconfirmed(monkeypatch, pipeline):  # noqa: F811
    _real_refresh(monkeypatch, pipeline)

    def fail(_directory):
        raise OSError("directory sync failed")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_sync_directory", fail)
        result = refresh._execute_feed_refresh()
    assert result["status"] == "partial" and result["score_deferred_unadmitted"] == 1
    assert _record(pipeline.cfg)["attempts"] == 1
    assert processor.natural_scoring.deferral_is_durable(pipeline.cfg, LINK)


@pytest.mark.parametrize("max_entries", [1, 2])
def test_completed_journal_without_db_verdict_is_not_terminal_unscored(monkeypatch, pipeline, max_entries):  # noqa: F811
    """A completed continuation tombstone with a missing DB verdict is unknown work."""
    p = pipeline
    assert p.run() == (None, processor.SCORE_DEFERRED_REASON)
    _make_due(p.cfg)
    p.control["mode"] = "recovered"
    assert p.resume()["completed"] == 1
    from db.database import get_connection

    with get_connection() as connection:
        connection.execute("DELETE FROM news_cache WHERE link=?", (LINK,))
        connection.execute("DELETE FROM backtest_signals WHERE link=?", (LINK,))
        connection.commit()
    stats, recorded, _counts, items, cached = _real_refresh(monkeypatch, p)
    p.cfg["feeds"][0]["max_entries"] = max_entries
    p.cfg["_blacklist_re"] = re.compile("First")
    items.insert(0, _entry(link=LINK + "/head", title="First"))
    saved_record = _record(p.cfg)
    saved_overview = store.overview(p.cfg["scoring_strategy_version"])
    paid = len(p.calls)
    result = refresh._execute_feed_refresh()
    assert len(p.calls) == paid
    assert stats[-1]["entry_errors"] == 1 and stats[-1]["score_terminal_unscored"] == 0
    assert result["status"] == "partial"
    assert result["entry_errors"] == 1 and result["score_terminal_unscored_entries"] == 0
    assert result["rss_overflow_pending"] == 0
    assert recorded[-1][1] is None and not cached
    assert _record(p.cfg) == saved_record
    assert store.overview(p.cfg["scoring_strategy_version"]) == saved_overview
    assert saved_overview["active"] == 0
