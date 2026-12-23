"""Readiness uses the latest queue state and the last refresh snapshot.

* a drained queue never clears a snapshot that still has unadmitted work (those
  articles are not in the journal; only a later refresh can re-admit them);
* real saturation, a stalled worker and work that ended unscored after the
  snapshot all make readiness degraded even if the snapshot looked healthy;
* a healthy deferred-only snapshot with a draining queue stays healthy.
"""
import json
import time

import feedparser
import pytest

from services import natural_score_continuations as journal
from services import natural_scoring
from services import queue_live_state as live_state
from services import refresh_state as rs

STRATEGY = "strategy-current"
CFG = {"scoring_strategy_version": STRATEGY}
NOW = 1_800_000_000.0
STARTED = int(NOW - 3600)


def attempt(**changes):
    base = {
        "version": 1, "status": "success", "started_at": STARTED, "finished_at": STARTED + 600,
        "enabled_sources": 2, "succeeded_sources": 2, "failed_sources": 0, "partial_sources": 0,
        "source_unrecognized_entries": 0, "source_invalid_entries": 0,
        "score_deferred_entries": 0, "score_terminal_unscored_entries": 0, "entry_errors": 0,
        "score_deferred_unadmitted": 0, "rss_overflow_pending": 0, "rss_overflow_unadmitted": 0,
        "score_continuations": {"attempted": 0, "completed": 0, "deferred": 0,
                                "terminal_unscored": 0, "errors": 0,
                                "remaining": {"total": 5, "active": 0, "due": 0, "terminal": 5}},
    }
    return base | changes


def unadmitted_attempt(reason="overflow_journal_full"):
    """The 00:05 shape: 128 admitted, the rest failed tail admission."""
    return attempt(status="partial", succeeded_sources=1, partial_sources=1,
                   rss_overflow_pending=293, rss_overflow_unadmitted=119,
                   rss_overflow_unadmitted_reasons={reason: 119})


def cap_sampled_attempt():
    """Only the configured per-source cap refused these tail entries."""
    return unadmitted_attempt("overflow_source_limit")


def deferred_only_attempt():
    return attempt(status="partial", succeeded_sources=1, partial_sources=1,
                   rss_overflow_pending=118, rss_overflow_unadmitted=0)


def live(*, active=0, due=None, as_of=NOW - 60, unscored=0, last_unscored_at=None, max_active=128):
    return {"as_of": as_of, "summary": {
        "total": 200, "active": active, "due": active if due is None else due,
        "terminal": 200 - active, "unscored_terminal": unscored, "quarantined": 0,
        "max_active": max_active, "last_unscored_at": last_unscored_at,
        "oldest_active_age_seconds": 5 if active else None}}


def assess(att, lv, **kw):
    return rs.queue_assessment(att, lv, now=NOW, **kw)


# ---- degraded stays while real overflow exists -----------------------------

def test_drained_queue_does_not_clear_unadmitted_snapshot():
    result = assess(unadmitted_attempt(), live(active=0))
    assert result["degraded"] is True
    assert "unadmitted_unresolved" in result["reasons"]
    assert result["live_queue"]["active"] == 0 and result["live_queue"]["due"] == 0
    assert result["live_queue"]["unadmitted_at_last_refresh"] == 119
    assert result["live_queue"]["unadmitted_resolves_on"] == "next_refresh"


def test_deferred_unadmitted_alone_also_keeps_degraded_after_drain():
    att = attempt(status="partial", partial_sources=1, succeeded_sources=1,
                  score_deferred_entries=3, score_deferred_unadmitted=1)
    result = assess(att, live(active=0))
    assert result["degraded"] is True and "unadmitted_unresolved" in result["reasons"]


def test_configured_bounded_rss_overflow_is_a_warning_not_degraded():
    result = assess(cap_sampled_attempt(), live(active=0), accept_rss_overflow=True)
    assert result["degraded"] is False
    assert result["reasons"] == []
    assert result["warnings"] == ["rss_overflow_sampled"]
    assert result["live_queue"]["rss_overflow_unadmitted"] == 119
    assert result["live_queue"]["rss_overflow_cap_sampled"] == 119
    assert result["live_queue"]["rss_overflow_unadmitted_failures"] == 0
    assert result["live_queue"]["unadmitted_at_last_refresh"] == 119


def test_storage_tail_failure_is_never_downgraded_to_sampling():
    result = assess(unadmitted_attempt(), live(active=0), accept_rss_overflow=True)
    assert result["degraded"] is True
    assert "last_refresh_partial" in result["reasons"]
    assert "unadmitted_unresolved" in result["reasons"]
    assert result["warnings"] == []
    assert result["live_queue"]["rss_overflow_unadmitted_failures"] == 119


def test_missing_or_mixed_unadmitted_reasons_fail_closed():
    missing = attempt(status="partial", succeeded_sources=1, partial_sources=1,
                      rss_overflow_pending=3, rss_overflow_unadmitted=2)
    assert assess(missing, live(active=0), accept_rss_overflow=True)["degraded"] is True
    mixed = cap_sampled_attempt() | {
        "rss_overflow_unadmitted_reasons": {
            "overflow_source_limit": 118, "overflow_storage_unavailable": 1,
        },
    }
    result = assess(mixed, live(active=0), accept_rss_overflow=True)
    assert result["degraded"] is True and result["reasons"]
    assert result["warnings"] == ["rss_overflow_sampled"]
    assert result["live_queue"]["rss_overflow_cap_sampled"] == 118
    assert result["live_queue"]["rss_overflow_unadmitted_failures"] == 1
    unknown = cap_sampled_attempt() | {
        "rss_overflow_unadmitted_reasons": {"overflow_source_limit": 118},
    }
    assert assess(unknown, live(active=0), accept_rss_overflow=True)["degraded"] is True


def test_bounded_rss_overflow_does_not_excuse_entry_errors():
    att = cap_sampled_attempt() | {"entry_errors": 1}
    result = assess(att, live(active=0), accept_rss_overflow=True)
    assert result["degraded"] is True
    assert "last_refresh_partial" in result["reasons"]
    assert result["warnings"] == ["rss_overflow_sampled"]


def test_bounded_rss_overflow_does_not_accept_deferred_unadmitted():
    att = cap_sampled_attempt() | {"score_deferred_unadmitted": 1}
    result = assess(att, live(active=0), accept_rss_overflow=True)
    assert result["degraded"] is True
    assert "unadmitted_unresolved" in result["reasons"]
    assert result["warnings"] == ["rss_overflow_sampled"]


def test_bounded_rss_overflow_default_remains_degraded():
    result = assess(cap_sampled_attempt(), live(active=0))
    assert result["degraded"] is True
    assert "unadmitted_unresolved" in result["reasons"]
    assert result["warnings"] == []


def test_deferred_only_partial_accepts_bounded_overflow_only_when_configured():
    att = cap_sampled_attempt()
    assert rs.deferred_only_partial(att) is False
    assert rs.deferred_only_partial(att, accept_rss_overflow=True) is True
    storage = unadmitted_attempt("overflow_storage_unavailable")
    assert rs.deferred_only_partial(storage, accept_rss_overflow=True) is False


def test_rss_overflow_sampling_enabled_reads_config():
    assert rs.rss_overflow_sampling_enabled(CFG) is False
    assert rs.rss_overflow_sampling_enabled(
        {"readiness": {"accept_rss_overflow": True}}
    ) is True
    assert rs.rss_overflow_sampling_enabled({"readiness": {}}) is False


def test_queue_at_capacity_is_degraded_even_when_snapshot_was_healthy():
    result = assess(deferred_only_attempt(), live(active=128))
    assert result["degraded"] is True
    assert result["reasons"] == ["queue_at_capacity"]


def test_failed_refresh_stays_degraded_with_a_drained_queue():
    result = assess(attempt(status="failed", succeeded_sources=0, failed_sources=2), live())
    assert result["degraded"] is True and result["reasons"] == ["last_refresh_failed"]


# ---- degraded clears only when truly drained and nothing unadmitted --------

def test_clears_when_drained_and_next_refresh_admitted_everything():
    # 02:05 refresh: every previously unadmitted article was admitted (unadmitted=0).
    result = assess(deferred_only_attempt(), live(active=0))
    assert result["degraded"] is False and result["reasons"] == []


def test_draining_below_capacity_with_zero_unadmitted_is_not_degraded():
    result = assess(deferred_only_attempt(), live(active=91, due=91))
    assert result["degraded"] is False


def test_success_snapshot_and_empty_queue_is_healthy():
    assert assess(attempt(), live())["degraded"] is False


# ---- loss and stalls the snapshot cannot see -------------------------------

def test_work_that_ended_unscored_after_the_refresh_degrades():
    result = assess(deferred_only_attempt(),
                    live(unscored=2, last_unscored_at=STARTED + 900))
    assert result["degraded"] is True
    assert result["reasons"] == ["work_ended_unscored_after_refresh"]


def test_old_unscored_tombstones_do_not_degrade_a_later_clean_refresh():
    result = assess(attempt(), live(unscored=7, last_unscored_at=STARTED - 5))
    assert result["degraded"] is False


def test_stalled_worker_with_active_work_degrades():
    result = assess(attempt(), live(active=4, as_of=NOW - rs.LIVE_QUEUE_STALE_SECONDS - 5))
    assert result["degraded"] is True and result["reasons"] == ["continuation_worker_stalled"]


def test_silent_worker_with_nothing_to_drain_is_not_a_stall():
    assert assess(attempt(), live(active=0, as_of=NOW - 99999))["degraded"] is False


def test_running_refresh_owns_the_lane_so_old_live_record_is_not_a_stall():
    result = assess(attempt(), live(active=4, as_of=NOW - 99999), refresh_running=True)
    assert result["degraded"] is False


# ---- never fake health from absent or bad data ------------------------------

@pytest.mark.parametrize("bad", [None, "", "{", "[]", {"as_of": 1}, {"as_of": "x", "summary": {}},
                                 {"as_of": NOW, "summary": {"active": -1}}])
def test_absent_or_malformed_live_record_changes_nothing(bad):
    assert assess(unadmitted_attempt(), bad)["degraded"] is True
    healthy = assess(attempt(), bad)
    assert healthy["degraded"] is False and healthy["live_queue"]["available"] is False


def test_live_record_older_than_the_attempt_is_superseded():
    old = live(active=128, as_of=STARTED - 10)
    result = assess(attempt(), old)
    assert result["degraded"] is False and result["live_queue"]["available"] is False


def test_no_enabled_feeds_is_never_degraded():
    assert assess(unadmitted_attempt(), live(active=128), has_feeds=False)["reasons"] == [
        "queue_at_capacity"]  # live saturation is still reported ...
    assert assess(attempt(status="failed"), None, has_feeds=False)["degraded"] is False


def test_record_live_queue_roundtrip_and_failure_is_swallowed():
    stored = {}
    summary = live(active=3)["summary"]
    assert rs.record_live_queue(lambda k, v: stored.update({k: v}), summary, now=NOW) is True
    assert rs.parse_live_queue(stored[rs.LIVE_QUEUE_META_KEY])["summary"]["active"] == 3

    def boom(*_):
        raise RuntimeError("db busy")

    assert rs.record_live_queue(boom, summary, now=NOW) is False
    assert rs.record_live_queue(lambda *_: None, {"active": "x"}, now=NOW) is False
    assert rs.record_live_queue(lambda *_: None, None, now=NOW) is False


# ---- real journal: saturation, drain, re-admission --------------------------

def _payload():
    return {"title": "t", "summary": "s", "prompt": "p", "feed_url": "https://feeds.example/f",
            "few_shot_context": ""}


def _entry(n):
    return feedparser.FeedParserDict(title=f"t{n}", link=f"https://news.example/{n}", summary="s")


def _complete_all():
    for path in sorted(journal.journal_directory().glob("*.json")):
        data = journal._read(path)
        with journal.locked_record(STRATEGY, data["link"]) as record:
            record.save(record.data | {"state": "completed"})


def test_live_summary_counts_and_never_writes():
    for n in range(3):
        assert journal.enqueue(STRATEGY, f"https://news.example/{n}", _payload()) == "stored"
    before = sorted(p.name for p in journal.journal_directory().iterdir())
    summary = live_state.live_summary(STRATEGY)
    assert (summary["active"], summary["due"], summary["terminal"], summary["total"]) == (3, 0, 0, 3)
    assert summary["max_active"] == 128 and summary["oldest_active_age_seconds"] is not None
    assert sorted(p.name for p in journal.journal_directory().iterdir()) == before


def test_frozen_manual_review_occupies_capacity_but_is_not_due_after_rollback():
    link = "https://news.example/held"
    assert journal.enqueue(STRATEGY, link, _payload()) == "stored"
    with journal.locked_record(STRATEGY, link) as record:
        record.save(record.data | {"state": "commit_pending", "frozen_result": {"score": 8}})
        due = record.data["next_attempt_at"]
    assert journal.pending("replacement", now=due) == []
    assert journal.pending(STRATEGY, now=due) == []
    for summary in (live_state.live_summary(STRATEGY, now=due), journal.overview(STRATEGY, now=due)):
        assert summary["manual_review"] == summary["active"] == summary["total"] == 1
        assert summary["due"] == summary["terminal"] == 0


def test_unadmitted_stays_unadmitted_after_drain_until_a_refresh_readmits_it():
    for n in range(128):
        assert journal.enqueue(STRATEGY, f"https://news.example/{n}", _payload()) == "stored"
    starved = _entry(1000)
    real = time.time()
    started = {"started_at": int(real) - 100, "finished_at": int(real) - 50}
    assert natural_scoring.overflow_state(
        starved, "p", CFG, "https://feeds.example/f", "", capture=True) == "unadmitted"

    # Saturated: the live view alone is already degraded.
    full = live_state.live_overview(CFG)
    assert full["active"] == 128
    assert rs.queue_assessment(deferred_only_attempt() | started, {"as_of": real, "summary": full}, now=real)[
        "reasons"] == ["queue_at_capacity"]

    # The worker drains everything.  The starved article is NOT in the journal,
    # so draining cannot have admitted it; degraded must not clear.
    _complete_all()
    drained = live_state.live_overview(CFG)
    assert drained["active"] == 0 and drained["due"] == 0
    with journal.locked_record(STRATEGY, starved["link"]) as record:
        assert record is None
    still = rs.queue_assessment(
        unadmitted_attempt() | started, {"as_of": time.time(), "summary": drained}, now=time.time())
    assert still["degraded"] is True and "unadmitted_unresolved" in still["reasons"]

    # The next refresh re-reads the feed and admits it; only then does it clear.
    assert natural_scoring.overflow_state(
        starved, "p", CFG, "https://feeds.example/f", "", capture=True) == "pending"
    after = live_state.live_overview(CFG)
    cleared = rs.queue_assessment(
        deferred_only_attempt() | started, {"as_of": time.time(), "summary": after}, now=time.time())
    assert cleared["degraded"] is False


def test_exhausted_after_snapshot_is_reported_from_the_live_journal():
    assert journal.enqueue(STRATEGY, "https://news.example/x", _payload()) == "stored"
    with journal.locked_record(STRATEGY, "https://news.example/x") as record:
        record.save(record.data | {"state": "exhausted"})
    summary = live_state.live_summary(STRATEGY)
    assert summary["exhausted"] == 1 and summary["unscored_terminal"] == 1
    assert summary["last_unscored_at"] is not None
    result = rs.queue_assessment(
        attempt(started_at=int(summary["last_unscored_at"]) - 10),
        {"as_of": summary["last_unscored_at"] + 1, "summary": summary},
        now=summary["last_unscored_at"] + 2)
    assert result["degraded"] is True
    assert result["reasons"] == ["work_ended_unscored_after_refresh"]


def test_live_overview_is_none_without_strategy_or_on_unreadable_journal(monkeypatch):
    assert live_state.live_overview({}) is None
    monkeypatch.setattr(live_state, "live_summary", lambda *_: (_ for _ in ()).throw(OSError("x")))
    assert live_state.live_overview(CFG) is None


# ---- wiring: worker publishes, readiness reads ------------------------------

def test_publish_live_queue_writes_through_app_meta(monkeypatch):
    from services import refresh

    assert journal.enqueue(STRATEGY, "https://news.example/a", _payload()) == "stored"
    stored = {}
    monkeypatch.setattr(refresh.DB, "set_app_meta", staticmethod(lambda k, v: stored.update({k: v})))
    assert refresh.publish_live_queue(CFG) is True
    assert json.loads(stored[rs.LIVE_QUEUE_META_KEY])["summary"]["active"] == 1


def test_publish_live_queue_never_raises(monkeypatch):
    from services import refresh

    def boom(*_):
        raise RuntimeError("db locked")

    monkeypatch.setattr(refresh, "live_overview", boom)
    assert refresh.publish_live_queue(CFG) is False


def test_worker_tick_publishes_after_the_batch_and_skipped_tick_does_not(monkeypatch):
    from services import score_continuation_worker as worker

    calls = []
    monkeypatch.setattr(worker, "_publish_live_queue", lambda cfg: calls.append(("pub", cfg)))
    monkeypatch.setattr(worker, "_run_batch", lambda cfg: calls.append(("run", cfg)) or {})
    monkeypatch.setattr(worker, "_refresh_running", lambda: False)
    worker.run_once(cfg="cfg")
    assert [c[0] for c in calls] == ["run", "pub"]
    calls.clear()
    monkeypatch.setattr(worker, "_refresh_running", lambda: True)
    assert worker.run_once(cfg="cfg") == {"skipped": "refresh_running"} and calls == []


def _staleness(monkeypatch, attempt_payload, live_payload):
    import routes.shared as shared

    meta = {"last_refresh_result": json.dumps(attempt_payload)}
    if live_payload is not None:
        meta[rs.LIVE_QUEUE_META_KEY] = json.dumps(live_payload)
    monkeypatch.setattr(shared.DB, "get_app_meta", staticmethod(lambda key: meta.get(key)))
    monkeypatch.setattr(shared, "get_last_full_refresh_ts", lambda: int(time.time()) - 60)
    monkeypatch.setattr(shared, "is_refresh_job_running", lambda: False)
    return shared._staleness_info({"feeds": [{"url": "https://feeds.example/f", "enabled": True}]})


def test_staleness_info_exposes_reasons_and_live_queue(monkeypatch):
    now = time.time()
    att = deferred_only_attempt() | {"started_at": int(now) - 600, "finished_at": int(now) - 300}
    info = _staleness(monkeypatch, att, live(active=128, as_of=now - 30))
    assert info["degraded"] is True and info["degraded_reasons"] == ["queue_at_capacity"]
    assert info["live_queue"]["active"] == 128 and info["live_queue"]["fresh"] is True

    drained = _staleness(monkeypatch, att, live(active=0, as_of=now - 30))
    assert drained["degraded"] is False and drained["degraded_reasons"] == []

    legacy = _staleness(monkeypatch, att, None)
    assert legacy["degraded"] is False and legacy["live_queue"] == {"available": False}


def test_readiness_endpoint_and_strict_mode_follow_live_state(monkeypatch):
    from app import app
    import routes.admin_routes as admin_routes

    now = time.time()
    att = unadmitted_attempt() | {"started_at": int(now) - 600, "finished_at": int(now) - 300}
    monkeypatch.setattr(admin_routes, "check_api_key", lambda: False)
    monkeypatch.setattr(admin_routes, "_cfg", lambda: {"feeds": [{"url": "u", "enabled": True}]})
    monkeypatch.setattr(admin_routes, "is_refresh_job_running", lambda: False)
    monkeypatch.setattr(admin_routes, "_staleness_info",
                        lambda cfg: _staleness(monkeypatch, att, live(active=0, as_of=now - 5)))
    with app.test_client() as client:
        body = client.get("/readiness").get_json()
        strict = client.get("/readiness?strict=1")
    assert body["degraded"] is True
    assert "unadmitted_unresolved" in body["degraded_reasons"]
    assert body["live_queue"]["active"] == 0 and body["live_queue"]["due"] == 0
    assert strict.status_code == 503
