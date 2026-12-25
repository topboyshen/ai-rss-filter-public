import json
import fcntl

import pytest


def _configure_refresh(monkeypatch, outcomes):
    import services.refresh as refresh

    feeds = [
        {"url": f"https://example.com/{index}", "name": f"source-{index}"}
        for index in range(len(outcomes))
    ]
    cfg = {"feeds": feeds, "output": {"max_items": 0}}
    responses = iter(outcomes)
    recorded = []

    monkeypatch.setattr(refresh, "_cfg", lambda: cfg)
    monkeypatch.setattr(
        refresh, "resolve_prompt", lambda *_args, **_kwargs: ("default", "prompt")
    )
    monkeypatch.setattr(refresh, "process_feed", lambda *_args, **_kwargs: next(responses))
    monkeypatch.setattr(refresh, "flush_stats", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(refresh, "cleanup_old_entries", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        refresh.DB,
        "record_refresh_attempt",
        lambda result, successful_at=None: recorded.append((result, successful_at)),
    )
    return refresh, recorded


def _feed_result(error=None):
    return (
        [],
        {"total": 0, "passed": 0, "api_calls": 0},
        error,
        None,
    )


def test_partial_refresh_is_successful_but_explicitly_observable(monkeypatch):
    refresh, recorded = _configure_refresh(
        monkeypatch,
        [_feed_result(), _feed_result("upstream timeout")],
    )

    result = refresh._execute_feed_refresh()

    assert result["status"] == "partial"
    assert result["enabled_sources"] == 2
    assert result["succeeded_sources"] == 1
    assert result["failed_sources"] == 1
    assert result["failures"] == [
        {"source": "source-1", "error": "upstream timeout"}
    ]
    assert recorded[0][0] == result
    assert recorded[0][1] is None


def test_all_sources_success_advances_full_refresh_freshness(monkeypatch):
    refresh, recorded = _configure_refresh(
        monkeypatch,
        [_feed_result(), _feed_result()],
    )

    result = refresh._execute_feed_refresh()

    assert result["status"] == "success"
    assert recorded == [(result, result["finished_at"])]


def test_all_source_failure_does_not_advance_freshness(monkeypatch):
    refresh, recorded = _configure_refresh(
        monkeypatch,
        [_feed_result("503"), _feed_result("timeout")],
    )

    result = refresh._execute_feed_refresh()

    assert result["status"] == "failed"
    assert result["succeeded_sources"] == 0
    assert recorded == [(result, None)]


def test_only_partial_source_is_not_complete_and_does_not_cache_passed_news(monkeypatch):
    from types import SimpleNamespace

    stats = {"total": 3, "passed": 1, "api_calls": 0,
             "source_unrecognized": 1, "score_deferred": 2}
    refresh, recorded = _configure_refresh(monkeypatch, [
        ([SimpleNamespace(title="[⭐8.0] 有效消息")], stats, None, "source"),
    ])
    cached = []
    monkeypatch.setattr(refresh, "set_cached", lambda *args: cached.append(args))

    result = refresh._execute_feed_refresh()

    assert result["status"] == "partial"
    assert result["succeeded_sources"] == result["failed_sources"] == 0
    assert result["partial_sources"] == 1
    assert result["source_unrecognized_entries"] == 1
    assert result["score_deferred_entries"] == 2
    assert recorded == [(result, None)] and cached == []


def test_refresh_counts_complete_partial_and_failed_separately(monkeypatch):
    deferred = ([], {"total": 1, "passed": 0, "api_calls": 2, "score_deferred": 1}, None, None)
    refresh, recorded = _configure_refresh(monkeypatch, [
        _feed_result(), deferred, _feed_result("upstream unavailable"),
    ])

    result = refresh._execute_feed_refresh()

    assert result["status"] == "partial" and result["enabled_sources"] == 3
    assert [result[key] for key in ("succeeded_sources", "partial_sources", "failed_sources")] == [1, 1, 1]
    assert result["score_deferred_entries"] == 1 and result["source_unrecognized_entries"] == 0
    assert recorded == [(result, None)]


def test_partial_entry_failure_never_populates_complete_refresh_cache(monkeypatch):
    from types import SimpleNamespace

    stats = {"total": 2, "passed": 1, "api_calls": 1, "entry_errors": 1}
    refresh, recorded = _configure_refresh(monkeypatch, [
        ([SimpleNamespace(title="[⭐8.0] 有效消息")], stats, None, "source"),
    ])
    cached = []
    monkeypatch.setattr(refresh, "set_cached", lambda *args: cached.append(args))

    result = refresh._execute_feed_refresh()

    assert result["status"] == "partial" and result["partial_sources"] == 1
    assert result["succeeded_sources"] == result["failed_sources"] == 0
    assert recorded == [(result, None)] and cached == []


def test_partial_refresh_command_does_not_request_automatic_collection_retry(monkeypatch, tmp_path):
    import services.refresh as refresh

    monkeypatch.setattr(refresh, "try_acquire_refresh_lock", lambda: True)
    monkeypatch.setattr(refresh, "set_refresh_running", lambda _running: None)
    monkeypatch.setattr(refresh, "_execute_feed_refresh", lambda: {"status": "partial"})
    monkeypatch.setenv("AI_FILTER_REFRESH_LOCK", str(tmp_path / "refresh.lock"))

    assert refresh.run_refresh_command() is True


def test_no_enabled_sources_is_a_successful_noop(monkeypatch):
    import services.refresh as refresh

    recorded = []
    monkeypatch.setattr(
        refresh,
        "_cfg",
        lambda: {
            "feeds": [
                {"url": "https://example.com/disabled", "enabled": False}
            ]
        },
    )
    monkeypatch.setattr(refresh, "flush_stats", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        refresh.DB,
        "record_refresh_attempt",
        lambda result, successful_at=None: recorded.append((result, successful_at)),
    )

    result = refresh._execute_feed_refresh()

    assert result["status"] == "noop"
    assert result["enabled_sources"] == 0
    assert recorded == [(result, None)]


def test_refresh_command_returns_failure_for_all_source_failure(monkeypatch, tmp_path):
    import services.refresh as refresh

    monkeypatch.setattr(refresh, "try_acquire_refresh_lock", lambda: True)
    monkeypatch.setattr(refresh, "set_refresh_running", lambda _running: None)
    monkeypatch.setattr(
        refresh,
        "_execute_feed_refresh",
        lambda: {"status": "failed"},
    )
    monkeypatch.setenv("AI_FILTER_REFRESH_LOCK", str(tmp_path / "refresh.lock"))

    assert refresh.run_refresh_command() is False


def test_refresh_lock_contention_has_a_distinct_busy_result(monkeypatch):
    import services.refresh as refresh

    monkeypatch.setattr(refresh, "try_acquire_refresh_lock", lambda: False)

    assert refresh.run_refresh_command() == refresh.REFRESH_BUSY


def test_refresh_execution_lock_is_nonblocking_and_released(monkeypatch, tmp_path):
    import services.refresh as refresh

    lock_path = tmp_path / "refresh.lock"
    monkeypatch.setenv("AI_FILTER_REFRESH_LOCK", str(lock_path))
    with lock_path.open("a+", encoding="utf-8") as owner:
        fcntl.flock(owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with refresh.refresh_execution_lock() as acquired:
            assert acquired is False

    with refresh.refresh_execution_lock() as acquired:
        assert acquired is True

    with lock_path.open("a+", encoding="utf-8") as next_owner:
        fcntl.flock(next_owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_missing_real_refresh_is_stale_and_last_attempt_is_exposed(monkeypatch):
    import routes.shared as shared

    last_attempt = {
        "status": "failed",
        "enabled_sources": 2,
        "succeeded_sources": 0,
    }
    monkeypatch.setattr(shared, "get_last_full_refresh_ts", lambda: 0)
    monkeypatch.setattr(
        shared.DB,
        "get_app_meta",
        lambda key: json.dumps(last_attempt) if key == "last_refresh_result" else None,
    )

    result = shared._staleness_info(
        {"feeds": [{"url": "https://example.com/feed"}], "cache_ttl": 60}
    )

    assert result["stale"] is True
    assert result["degraded"] is True
    assert result["last_full_refresh_at"] is None
    assert result["last_attempt"] == last_attempt


def test_refresh_attempt_and_freshness_are_persisted_together():
    from db import database

    database.init_db()
    database.set_last_full_refresh_ts(123)
    failed = {"status": "failed", "succeeded_sources": 0}
    database.record_refresh_attempt(failed)

    assert database.get_last_full_refresh_ts() == 123
    assert json.loads(database.get_app_meta("last_refresh_result")) == failed

    partial = {"status": "partial", "succeeded_sources": 1}
    database.record_refresh_attempt(partial, successful_at=456)

    assert database.get_last_full_refresh_ts() == 123
    assert json.loads(database.get_app_meta("last_refresh_result")) == partial

    success = {"status": "success", "succeeded_sources": 2}
    database.record_refresh_attempt(success, successful_at=456)

    assert database.get_last_full_refresh_ts() == 456
    assert json.loads(database.get_app_meta("last_refresh_result")) == success


def test_zero_selection_success_replaces_the_previous_complete_cache(monkeypatch):
    import feedparser

    refresh, recorded = _configure_refresh(monkeypatch, [_feed_result()])
    cached = []
    monkeypatch.setattr(
        refresh, "set_cached", lambda key, xml: cached.append((key, xml))
    )

    result = refresh._execute_feed_refresh()

    assert result["status"] == "success"
    assert recorded == [(result, result["finished_at"])]
    assert len(cached) == 1
    _, xml = cached[0]
    assert "<item>" not in xml
    assert "<!-- ai-filter-round-complete -->" in xml
    parsed = feedparser.parse(xml)
    assert not parsed.bozo and parsed.version.startswith("rss")
    assert parsed.entries == []


def test_cached_zero_selection_round_is_complete_not_a_cache_miss():
    from core.processor import build_rss_xml
    from routes.feed_routes import _cached_rss_has_item_dates

    xml = build_rss_xml(
        [], "AI 智能过滤: source", "https://example.com/rss",
        "https://example.com/filter?url=https://example.com/rss", {},
    )
    assert _cached_rss_has_item_dates(xml) is True
    assert _cached_rss_has_item_dates("<html>maintenance</html>") is False
    assert _cached_rss_has_item_dates("<rss><channel></channel></rss>") is False


def test_deferred_only_partial_advances_the_full_refresh_clock(monkeypatch):
    refresh, recorded = _configure_refresh(monkeypatch, [_feed_result()])
    monkeypatch.setattr(
        refresh,
        "run_continuations_batch",
        lambda *_a, **_k: {
            "attempted": 0, "completed": 0, "deferred": 1,
            "terminal_unscored": 0, "errors": 0,
            "remaining": {"active": 0},
        },
    )
    monkeypatch.setattr(refresh, "remaining_overview", lambda *_a, **_k: {"active": 0})

    result = refresh._execute_feed_refresh()

    assert result["status"] == "partial"
    assert result["collection_complete"] is True
    assert recorded == [(result, result["finished_at"])]


def test_bounded_rss_overflow_advances_clock_when_configured(monkeypatch):
    stats = {
        "total": 2, "passed": 1, "api_calls": 0,
        "rss_overflow_pending": 5, "rss_overflow_unadmitted": 5,
        "rss_overflow_unadmitted_reasons": {"overflow_source_limit": 5},
    }
    refresh, recorded = _configure_refresh(monkeypatch, [([], stats, None, "source")])
    refresh._cfg()["readiness"] = {"accept_rss_overflow": True}

    result = refresh._execute_feed_refresh()

    assert result["status"] == "partial"
    assert result["rss_overflow_unadmitted"] == 5
    assert result["rss_overflow_unadmitted_reasons"] == {"overflow_source_limit": 5}
    assert result["collection_complete"] is True
    assert recorded == [(result, result["finished_at"])]


def test_bounded_rss_overflow_default_does_not_advance_clock(monkeypatch):
    stats = {
        "total": 2, "passed": 1, "api_calls": 0,
        "rss_overflow_pending": 5, "rss_overflow_unadmitted": 5,
        "rss_overflow_unadmitted_reasons": {"overflow_source_limit": 5},
    }
    refresh, recorded = _configure_refresh(monkeypatch, [([], stats, None, "source")])

    result = refresh._execute_feed_refresh()

    assert result["status"] == "partial"
    assert result["collection_complete"] is False
    assert recorded == [(result, None)]


@pytest.mark.parametrize("reasons,accepted", [
    ({"overflow_storage_unavailable": 5}, False),
    ({"overflow_journal_full": 5}, False),
    ({"overflow_storage_busy": 5}, False),
    ({"overflow_journal_invalid": 5}, False),
    ({"overflow_unknown": 5}, False),
    ({"overflow_source_limit": 4, "overflow_storage_unavailable": 1}, False),
    (None, False),
])
def test_real_tail_failures_never_advance_clock_with_sampling_enabled(
    monkeypatch, reasons, accepted,
):
    stats = {
        "total": 2, "passed": 1, "api_calls": 0,
        "rss_overflow_pending": 5, "rss_overflow_unadmitted": 5,
    }
    if reasons is not None:
        stats["rss_overflow_unadmitted_reasons"] = reasons
    refresh, recorded = _configure_refresh(monkeypatch, [([], stats, None, "source")])
    refresh._cfg()["readiness"] = {"accept_rss_overflow": True}

    result = refresh._execute_feed_refresh()

    assert result["collection_complete"] is accepted
    assert recorded == [(result, result["finished_at"] if accepted else None)]


def test_record_refresh_attempt_requires_collection_complete(isolate_ai_filter_db):
    from db import database

    database.init_db()
    database.record_refresh_attempt(
        {"status": "partial", "collection_complete": True}, successful_at=123,
    )
    assert database.get_last_full_refresh_ts() == 123

    database.record_refresh_attempt(
        {"status": "partial", "collection_complete": False}, successful_at=456,
    )
    assert database.get_last_full_refresh_ts() == 123


def test_newer_round_from_another_process_replaces_stale_local_cache(monkeypatch):
    import time

    from db import database
    from utils import helpers

    database.init_db()
    key = "https://example.com/feed#strategy=v1"
    old_xml = (
        '<rss version="2.0"><channel><title>old</title>'
        "<item><pubDate>Mon, 30 Nov 2026 00:00:00 GMT</pubDate></item>"
        "</channel></rss>"
    )
    empty_xml = (
        '<rss version="2.0"><channel><title>new</title>'
        "<!-- ai-filter-round-complete --></channel></rss>"
    )
    # The worker finished the empty round after the Web process cached the old
    # one.  The Web memory entry is warm but older than the persisted round.
    web_cache = helpers.MemoryCache()
    web_cache._store[key] = (time.time() - 10, old_xml)
    database.set_rss_round(key, empty_xml, completed_at=time.time() - 1)
    monkeypatch.setattr(helpers, "_cache", web_cache)

    assert helpers.get_cached(key, 60) == empty_xml


def test_cold_process_reads_the_persisted_zero_selection_round(monkeypatch):
    import time

    from db import database
    from utils import helpers

    database.init_db()
    key = "https://example.com/feed#strategy=v1"
    empty_xml = (
        '<rss version="2.0"><channel><title>new</title>'
        "<!-- ai-filter-round-complete --></channel></rss>"
    )
    database.set_rss_round(key, empty_xml, completed_at=time.time())
    monkeypatch.setattr(helpers, "_cache", helpers.MemoryCache())

    assert helpers.get_cached(key, 60) == empty_xml


def test_set_cached_persists_the_round_for_other_processes():
    from db import database
    from utils import helpers

    database.init_db()
    key = "https://example.com/feed#strategy=v1"
    xml = '<rss version="2.0"><channel></channel></rss>'
    helpers.set_cached(key, xml)

    round_id, completed_at, stored = database.get_rss_round(key)
    assert stored == xml
    assert round_id
    assert completed_at > 0


def test_invalid_source_entries_keep_refresh_partial_and_uncached(monkeypatch):
    stats = {
        "total": 0, "passed": 0, "api_calls": 0,
        "source_invalid": 1, "source_entries": 1, "usable_entries": 0,
    }
    refresh, recorded = _configure_refresh(
        monkeypatch, [([], stats, None, "source")]
    )
    cached = []
    monkeypatch.setattr(refresh, "set_cached", lambda *args: cached.append(args))

    result = refresh._execute_feed_refresh()

    assert result["status"] == "partial"
    assert result["partial_sources"] == 1
    assert result["succeeded_sources"] == 0
    assert result["source_invalid_entries"] == 1
    assert result["source_entries"] == 1
    assert result["usable_entries"] == 0
    assert result["collection_complete"] is False
    assert cached == []
    assert recorded == [(result, None)]


def test_invalid_source_entries_disable_the_deferred_only_shortcut():
    from services.refresh_state import deferred_only_partial

    attempt = {
        "status": "partial",
        "failed_sources": 0,
        "entry_errors": 0,
        "rss_overflow_unadmitted": 0,
        "score_deferred_unadmitted": 0,
        "source_unrecognized_entries": 0,
        "source_invalid_entries": 1,
        "score_terminal_unscored_entries": 0,
        "score_deferred_entries": 1,
        "score_continuations": {
            "errors": 0,
            "terminal_unscored": 0,
            "deferred": 1,
            "remaining": {"active": 0},
        },
    }

    assert deferred_only_partial(attempt) is False
