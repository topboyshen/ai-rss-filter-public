import re
from email.utils import formatdate
from xml.etree import ElementTree as ET

import pytest
from flask import Flask

from core import digest_engine, processor
from db.database import get_connection
from routes import feed_routes
from services import refresh
from services import natural_score_continuations as store
from services.ingestion_status import public_refresh_attempt, describe_refresh_coverage
from tests.test_natural_score_continuation import FEED, LINK, PROMPT, _entry, _make_due, _record, _rows, pipeline  # noqa: F401
from tests.test_natural_continuation_terminal_outcomes import _real_refresh
from utils.helpers import MemoryCache


def unavailable(*args, **kwargs):
    raise RuntimeError("sensitive database diagnostics")


@pytest.mark.parametrize("preview", [False, True])
def test_cached_feed_total_outage_is_retryable(monkeypatch, preview):
    monkeypatch.setattr(feed_routes, "validate_target_url", lambda *_a: (True, ""))
    monkeypatch.setattr(feed_routes.DB, "get_entries_for_cached_rss", unavailable)
    monkeypatch.setattr(feed_routes.DB, "get_recent_entries_for_feed_preview", unavailable)
    app = Flask(__name__)
    with app.test_request_context("/cached_feed", query_string={
        "url": FEED, "preview": str(preview).lower(),
    }):
        response = feed_routes.cached_feed()
    assert response.status_code == 503
    assert int(response.headers["Retry-After"]) > 0
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Filter-State"] == "unavailable"
    assert b"sensitive database" not in response.data


def test_briefing_rss_evidence_identity_and_date(monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://reports.example/sub/")
    theme = {"theme": "芯片", "articles": [
        {"link": "https://news.example/a", "event_id": "e1", "created_at": 1700000000},
        {"link": "https://news.example/b", "event_id": "e2", "created_at": 1700000060},
    ]}
    def render(themes, generated):
        return ET.fromstring(digest_engine.render_themes_rss(
            {"themes": themes, "generated_at": generated}, 48,
        )).find("channel")
    a = render([theme], "2026-10-12")
    b = render([{"theme": "其他"}, dict(theme, articles=theme["articles"][::-1])], "2026-10-13")
    old = a.find("item")
    new = b.findall("item")[1]
    assert a.findtext("link").startswith("https://reports.example/sub/briefing?")
    assert old.findtext("link") == new.findtext("link")
    assert old.findtext("guid") == new.findtext("guid")
    assert old.findtext("pubDate") == new.findtext("pubDate") == "Tue, 14 Nov 2023 22:14:20 GMT"
    html = digest_engine.render_themes_html({"themes": [theme]}, 48)
    assert f'id="{old.findtext("link").split("#")[1]}"' in html
    c = render([dict(theme, articles=theme["articles"][:1])], "2026-10-13")
    assert old.findtext("guid") != c.findtext("item/guid")


def test_overflow_drains_after_leaving_upstream(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    cfg = dict(p.cfg, max_entries=1, cache_ttl=60, output={"max_items": 1}, _blacklist_re=re.compile("First"))
    p.control["mode"] = "recovered"
    front = "<item><title>First</title><link>https://news.invalid/front</link></item>"
    tail = (f"<item><title>Company reports stronger demand</title><link>{LINK}</link>"
            f"<pubDate>{formatdate(usegmt=True)}</pubDate>"
            "<description>Original publisher context retained.</description></item>")
    source_items = [front, tail]
    def feed_bytes(*_args):
        return ("<rss version='2.0'><channel><title>source</title>"
                + "".join(source_items) + "</channel></rss>").encode()
    monkeypatch.setattr(processor, "_load_feed_bytes", feed_bytes)
    monkeypatch.setattr(processor, "resolve_scoring_contract", lambda cfg, **_kw: cfg)
    _entries, stats, error, _title = processor.process_feed(
        FEED, PROMPT, cfg=cfg, check_output_cache=False, persist_deferred=True,
    )
    assert error is None
    assert stats["rss_overflow_pending"] == 1 and stats["total"] == 1
    assert not processor.feed_processing_complete(stats)
    assert "rss_overflow" in refresh._incomplete_feed_reason(stats)
    assert _rows(LINK) == ([], [])
    assert not _exported_signals(LINK)
    record = _record(cfg, LINK)
    assert record["attempts"] == 0 and record["payload"]["prompt"] == PROMPT
    source_items.remove(tail)
    _make_due(cfg, LINK)
    resumed = p.resume(cfg)
    assert resumed["completed"] == 1 and resumed["errors"] == 0
    signals = _rows(LINK)[1]
    assert len(signals) == 1
    revisions = _exported_signals(LINK)
    assert revisions == [(signals[0]["id"], signals[0]["score"], signals[0]["selected"])]
    cache = MemoryCache()
    monkeypatch.setattr(refresh, "set_cached", cache.set)
    monkeypatch.setattr(refresh, "resolve_prompt", lambda *_a: ("test", PROMPT))
    monkeypatch.setattr(feed_routes, "_cfg", lambda: cfg)
    monkeypatch.setattr(feed_routes, "resolve_scoring_contract", lambda cfg, **_kw: cfg)
    monkeypatch.setattr(feed_routes, "validate_target_url", lambda *_a: (True, ""))
    monkeypatch.setattr(feed_routes, "check_api_key", lambda: True)
    monkeypatch.setattr(feed_routes, "get_cached", cache.get)
    app = Flask(__name__)
    app.register_blueprint(feed_routes.feed_bp)
    client = app.test_client()
    # The current-round subscription may now be empty, but the public
    # time-window subscription must publish the completed article from the DB.
    stats, error, incomplete = refresh._refresh_one_feed({"url": FEED}, cfg, "publisher")
    assert error is None and incomplete is None and stats["passed"] == 0
    response = client.get("/feed/rss", query_string={"url": FEED, "hours": 24, "limit": 1})
    assert response.status_code == 200
    assert [item.findtext("link") for item in ET.fromstring(response.data).findall("channel/item")] == [LINK]

    source_items.append(tail)
    paid = len(p.calls)
    stats, error, incomplete = refresh._refresh_one_feed({"url": FEED}, cfg, "publisher")
    assert error is None and stats["rss_overflow_pending"] == 0
    assert incomplete is None and stats["total"] == 2 and stats["passed"] == 1
    assert processor.feed_processing_complete(stats)
    assert _exported_signals(LINK) == revisions and len(p.calls) == paid
    response = client.get("/filter", query_string={"url": FEED})
    assert response.status_code == 200 and response.headers["X-Filter-State"] == "complete"
    assert [item.findtext("link") for item in ET.fromstring(response.data).findall("channel/item")] == [LINK]


def test_deferral_without_journal_capacity_blocks_collection_clock(monkeypatch, pipeline):  # noqa: F811
    stats, recorded, _counts, _entries, cached = _real_refresh(monkeypatch, pipeline)
    monkeypatch.setattr(store, "MAX_ACTIVE_RECORDS", 0)
    result = refresh._execute_feed_refresh()
    assert stats[-1]["score_deferred"] == stats[-1]["score_deferred_unadmitted"] == 1
    assert result["status"] == "partial" and result["score_deferred_unadmitted"] == 1
    assert not result["collection_complete"] and recorded[-1][1] is None
    assert _record(pipeline.cfg, LINK) is None and not cached
    assert public_refresh_attempt(result)["score_deferred_unadmitted"] == 1
    assert "尚未确认入队 1 条" in describe_refresh_coverage(result)[1]


@pytest.mark.parametrize("changes,queued,previously_completed,scored,expected_passed", [
    (("UPDATE news_cache SET score_path='quality_quarantine', score=0 WHERE link=?",), False, False, True, 0),
    (("DELETE FROM news_cache WHERE link=?",), False, False, True, 1),
    (("UPDATE news_cache SET strategy_version='different' WHERE link=?",), False, False, True, 1),
    (("DELETE FROM news_cache WHERE link=?",), False, True, True, 1),
    (("DELETE FROM news_cache WHERE link=?",), True, False, False, 0),
])
def test_refresh_rechecks_committed_overflow_after_the_scoring_batch(
    monkeypatch, pipeline, changes, queued, previously_completed, scored, expected_passed,  # noqa: F811
):
    p = pipeline
    if previously_completed:
        assert p.run()[1] == processor.SCORE_DEFERRED_REASON
        _make_due(p.cfg, LINK)
        p.control["mode"] = "recovered"
        assert p.resume()["completed"] == 1
    else:
        p.control["mode"] = "recovered"
        if scored:
            assert p.run()[0] is not None
    paid = len(p.calls)
    stats, _recorded, _counts, items, cached = _real_refresh(monkeypatch, p)
    p.cfg["feeds"][0]["max_entries"] = 1
    p.cfg["_blacklist_re"] = re.compile("First")
    items.insert(0, _entry(link=LINK + "/head", title="First"))
    process_head = processor.process_entry
    def change_tail_while_processing_head(*args, **kwargs):
        with get_connection() as conn:
            for change in changes:
                conn.execute(change, (LINK,))
            conn.commit()
        return process_head(*args, **kwargs)
    monkeypatch.setattr(processor, "process_entry", change_tail_while_processing_head)

    result = refresh._execute_feed_refresh()
    assert stats[-1]["passed"] == expected_passed
    assert len(p.calls) == paid
    assert result["rss_overflow_pending"] == int(queued)
    if queued:
        assert result["status"] == "partial" and not cached
        assert _record(p.cfg, LINK)["attempts"] == 0
        _make_due(p.cfg, LINK)
        assert p.resume()["completed"] == 1
        assert len(p.calls) == paid + 1 and len(_rows(LINK)[1]) == 1
    else:
        assert result["status"] == "success"
        assert result["entry_errors"] == 0 and result["collection_complete"] is True
        assert cached and len(_rows(LINK)[1]) == 1
        if previously_completed:
            assert _record(p.cfg, LINK)["state"] == "completed"
        else:
            assert _record(p.cfg, LINK) is None


@pytest.mark.parametrize("outcome", ["selected", "selected_after_read", "ledger_only", "blacklist", "missing_verdict"])
def test_overflow_completed_while_the_head_runs(monkeypatch, pipeline, outcome):  # noqa: F811
    p = pipeline
    assert p.run()[1] == processor.SCORE_DEFERRED_REASON
    assert _rows(LINK) == ([], [])
    p.control["mode"] = "recovered"
    stats, _, _, items, cached = _real_refresh(monkeypatch, p)
    p.cfg["feeds"][0]["max_entries"] = 1
    p.cfg["output"] = {"max_items": 1}
    p.cfg["_blacklist_re"] = re.compile("First")
    selected = outcome.startswith("selected")
    if selected:
        second = _entry(link=LINK + "/other", title="Central bank announces new interest rate decision")
        assert p.run(link=second.link, title=second.title)[0] is not None
        items.append(second)
    elif outcome == "ledger_only":
        p.cfg["cache_rejected_entries"] = False
        p.cfg["threshold"]["pass"] = 9
    else:
        p.cfg["_blacklist_re"] = re.compile("First|" + re.escape(items[0].title))
        if outcome == "missing_verdict":
            items[0] = _entry(title="A different publisher claim at the same URL")
    items.insert(0, _entry(link=LINK + "/head", title="First"))
    calls_after_resume = []
    module, name, trigger = (
        (processor.natural_scoring, "overflow_state", LINK) if outcome == "selected_after_read"
        else (processor, "process_entry", items[0].link)
    )
    original = getattr(module, name)
    def complete_at_read_boundary(entry, *args, **kwargs):
        if entry.link == trigger:
            _make_due(p.cfg, LINK)
            assert p.resume()["completed"] == 1
            calls_after_resume.append(len(p.calls))
        return original(entry, *args, **kwargs)
    monkeypatch.setattr(module, name, complete_at_read_boundary)

    result = refresh._execute_feed_refresh()
    assert calls_after_resume == [len(p.calls)] and _record(p.cfg, LINK)["state"] == "completed"
    if outcome == "missing_verdict":
        assert _rows(LINK) == ([], [])
        assert result["status"] == "partial" and result["entry_errors"] == 1
        assert not result["collection_complete"] and not cached
        return
    assert result["status"] == "success" and result["rss_overflow_pending"] == 0
    links = [node.findtext("link") for node in ET.fromstring(cached[-1][1]).findall("channel/item")]
    if selected:
        assert _rows(LINK)[1][0]["selected"] and stats[-1]["passed"] == 2 and links == [LINK]
    else:
        cache, ledger = _rows(LINK)
        assert not cache and not links and stats[-1]["passed"] == 0
        assert len(ledger) == int(outcome == "ledger_only")


def _exported_signals(link):
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT o.ledger_signal_id, o.score, o.selected
            FROM integration_signal_outbox o
            JOIN backtest_signals s ON s.id = o.ledger_signal_id
            WHERE s.link = ? ORDER BY o.seq
        """, (link,))
        return [tuple(row) for row in rows]


def _independent_score_rss(monkeypatch, p):
    p.control["mode"] = "recovered"
    stats, _, _, items, cached = _real_refresh(monkeypatch, p)
    p.cfg["feeds"][0]["max_entries"] = 1
    p.cfg["_blacklist_re"] = re.compile("First")
    items.insert(0, _entry(link=LINK + "/head", title="First"))
    return stats, cached


def test_independent_scorer_wins_between_cache_read_and_overflow_admission(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    stats, cached = _independent_score_rss(monkeypatch, p)
    original = processor.natural_scoring.overflow_state
    def independent_score(*args, **kwargs):
        assert p.run()[0] is not None
        assert _rows(LINK)[1][0]["selected"] and _record(p.cfg, LINK) is None
        return original(*args, **kwargs)
    monkeypatch.setattr(processor.natural_scoring, "overflow_state", independent_score)
    result = refresh._execute_feed_refresh()
    assert result["status"] == "success" and result["rss_overflow_pending"] == 0
    assert result["score_continuations"]["remaining"]["active"] == 0
    assert stats[-1]["passed"] == 1 and len(p.calls) == 1
    assert ET.fromstring(cached[-1][1]).findtext("channel/item/link") == LINK
    record = _record(p.cfg, LINK)
    assert record is None or (record["state"] == "completed" and record["attempts"] == 0)


def test_initial_ledger_only_filter_never_enters_overflow_queue(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    stats, cached = _independent_score_rss(monkeypatch, p)
    p.cfg["threshold"]["pass"] = 9
    p.cfg["cache_rejected_entries"] = False
    assert p.run() == (None, "filtered") and _rows(LINK)[1][0]["score"] == 8
    assert not _rows(LINK)[0] and _record(p.cfg, LINK) is None
    paid = len(p.calls)
    result = refresh._execute_feed_refresh()
    assert result["status"] == "success" and result["rss_overflow_pending"] == 0
    assert stats[-1]["passed"] == 0 and not ET.fromstring(cached[-1][1]).findall("channel/item")
    assert len(p.calls) == paid and _record(p.cfg, LINK) is None


def test_unscored_overflow_preserves_original_input_in_journal(pipeline):  # noqa: F811
    p = pipeline
    item = _entry(title="<b>Demand</b> &amp;amp;lt;5%", summary="<p>Original excerpt</p>")
    original = item.copy()

    assert processor._feed_overflow_outcome(item, PROMPT, p.cfg, FEED, capture=True) == (None, "pending")

    record = _record(p.cfg, LINK)
    assert record["attempts"] == 0
    assert record["payload"]["title"] == original["title"]
    assert record["payload"]["summary"] == original["summary"]
    assert item == original and not p.calls


@pytest.mark.parametrize("capture", [False, True])
def test_unscored_overflow_keeps_terminal_state_despite_rejected_arrival(pipeline, capture):  # noqa: F811
    p = pipeline
    p.cfg["_blacklist_re"] = re.compile("blacklisted")
    assert store.record_exhaustion(p.cfg["scoring_strategy_version"], LINK) == "stored"
    original = _record(p.cfg, LINK)
    item = _entry(title="<b>blacklisted arrival</b>")

    assert processor._feed_overflow_outcome(item, PROMPT, p.cfg, FEED, capture=capture) == (None, "exhausted")
    assert _record(p.cfg, LINK) == original and not p.calls


@pytest.mark.parametrize("has_verdict", [True, False])
def test_quarantined_journal_preserves_the_actual_overflow_verdict(monkeypatch, pipeline, caplog, has_verdict):  # noqa: F811
    p = pipeline
    stats, cached = _independent_score_rss(monkeypatch, p)
    if has_verdict:
        assert p.run()[0] is not None and _rows(LINK)[1][0]["selected"]
    paid = len(p.calls)
    directory = store.journal_directory()
    directory.mkdir(mode=0o700, exist_ok=True)
    damaged = directory / (store.identity(p.cfg["scoring_strategy_version"], LINK)[2] + ".json")
    damaged.write_text("{damaged", encoding="utf-8")
    damaged.chmod(0o600)

    result = refresh._execute_feed_refresh()

    assert result["status"] == "partial" and not result["collection_complete"]
    assert result["score_continuations"]["terminal_unscored"] == 1
    assert result["score_continuations"]["remaining"]["quarantined"] == 1
    assert (directory / ".quarantine" / damaged.name).read_text() == "{damaged"
    assert len(p.calls) == paid and result["entry_errors"] == 0
    if has_verdict:
        assert "overflow cleanup failed; committed verdict retained (ContinuationInvalid)" in caplog.text
        assert stats[-1]["passed"] == 1 and result["rss_overflow_pending"] == 0
        assert ET.fromstring(cached[-1][1]).findtext("channel/item/link") == LINK
    else:
        assert "overflow cleanup failed" not in caplog.text
        assert stats[-1]["passed"] == 0 and result["rss_overflow_unadmitted"] == 1 and not cached


def test_first_blacklisted_overflow_requires_no_model_or_journal(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    stats, cached = _independent_score_rss(monkeypatch, p)
    p.cfg["_blacklist_re"] = re.compile("First|" + re.escape(_entry().title))
    result = refresh._execute_feed_refresh()
    assert result["status"] == "success" and stats[-1]["blacklist_hits"] == 2
    assert not ET.fromstring(cached[-1][1]).findall("channel/item")
    assert not p.calls and _record(p.cfg, LINK) is None
    first = processor.DB.get_terminal_decision(LINK, p.cfg["scoring_strategy_version"], FEED)
    assert first and first["terminal_reason"] == "blacklist" and first["raw_title"] == _entry().title
    assert refresh._execute_feed_refresh()["status"] == "success"
    again = processor.DB.get_terminal_decision(LINK, p.cfg["scoring_strategy_version"], FEED)
    assert again["first_seen_at"] == first["first_seen_at"]
    assert not p.calls and _record(p.cfg, LINK) is None and _rows() == ([], [])


@pytest.mark.parametrize("threshold,expected", [(0, 1), (0.1, 0)])
def test_substantive_zero_score_uses_the_actual_pass_threshold(monkeypatch, pipeline, threshold, expected):  # noqa: F811
    p = pipeline
    stats, cached = _independent_score_rss(monkeypatch, p)
    p.cfg["local_reject_rules"] = {
        "enabled": True, "rules": [{"pattern": re.escape(_entry().title), "score": 0}],
    }
    assert p.run()[1] == "filtered"
    assert _rows(LINK)[0][0]["score"] == _rows(LINK)[1][0]["score"] == 0
    p.cfg["feeds"][0]["pass_threshold"] = threshold
    result = refresh._execute_feed_refresh()
    assert result["status"] == "success" and stats[-1]["passed"] == expected
    assert len(ET.fromstring(cached[-1][1]).findall("channel/item")) == expected
    assert not p.calls and _record(p.cfg, LINK) is None


@pytest.mark.parametrize("batch_size", [1, 2])
@pytest.mark.parametrize("assignment,threshold,blacklist,status", [
    ("score_path=''", 8, False, "partial"),
    ("score=NULL", 8, False, "partial"),
    ("score=0", 7, False, "success"),
    ("score_path=''", 9, False, "success"),
    ("score=NULL", 7, True, "success"),
])
def test_unverifiable_cached_verdict_requires_proof_of_exclusion(
    monkeypatch, pipeline, batch_size, assignment, threshold, blacklist, status,  # noqa: F811
):
    p = pipeline
    stats, cached = _independent_score_rss(monkeypatch, p)
    assert p.run()[0] is not None and _rows(LINK)[1][0]["selected"] == 1
    paid = len(p.calls)
    with get_connection() as conn:
        conn.execute(f"UPDATE news_cache SET {assignment} WHERE link=?", (LINK,))
        conn.commit()
    p.cfg["feeds"][0]["max_entries"] = batch_size
    p.cfg["threshold"]["pass"] = threshold
    if blacklist:
        p.cfg["_blacklist_re"] = re.compile("First|" + re.escape(_entry().title))
    result = refresh._execute_feed_refresh()
    assert result["status"] == status and result["collection_complete"] == (status == "success")
    assert result["entry_errors"] == int(status == "partial") and stats[-1]["passed"] == 0
    assert bool(cached) == (status == "success")
    assert len(p.calls) == paid and _record(p.cfg, LINK) is None


@pytest.mark.parametrize("base", ["", "https://example.invalid", "http://127.0.0.1:8000", "http://localhost"])
def test_briefing_rss_requires_configured_external_base(monkeypatch, base):
    from routes import dashboard_routes
    from services import briefing

    monkeypatch.setenv("PUBLIC_BASE_URL", base)
    monkeypatch.delenv("AI_FILTER_PUBLIC_DASHBOARD_ORIGIN", raising=False)
    app = Flask(__name__)
    app.register_blueprint(dashboard_routes.dash_bp)
    response = app.test_client().get("/briefing?format=rss", headers={"Host": "wrong.example.org"})
    assert response.status_code == 503
    assert response.headers["Cache-Control"] == "no-store"

    monkeypatch.setenv("AI_FILTER_PUBLIC_DASHBOARD_ORIGIN", "https://briefing.example.org")
    monkeypatch.setattr(briefing, "get_briefing_articles", lambda **_kw: [])
    monkeypatch.setattr(dashboard_routes, "attach_quant_market_context", lambda result: result)
    response = app.test_client().get("/briefing?format=rss&hours=48")
    assert response.status_code == 200
    assert ET.fromstring(response.data).findtext("channel/link") == (
        "https://briefing.example.org/briefing?format=html&hours=48"
    )
    monkeypatch.setattr(briefing, "get_briefing_articles", unavailable)
    response = app.test_client().get("/briefing?format=rss")
    assert response.status_code == 503


def test_web_process_serves_the_worker_zero_selection_round_as_complete(monkeypatch):
    """A warm Web cache must not survive a newer empty round in another process."""
    import time

    from db import database
    from utils import helpers

    database.init_db()
    feed_url = "https://example.com/audit-feed"
    cfg = {
        "feeds": [{"url": feed_url, "name": "audit"}],
        "output": {"max_items": 30},
        "cache_ttl": 60,
        "scoring_strategy_version": "audit-v1",
    }
    key = helpers.strategy_cache_key(feed_url, cfg)
    old_xml = (
        '<rss version="2.0"><channel><title>old round</title>'
        "<item><title>old article</title><link>https://example.com/old</link>"
        "<pubDate>Mon, 30 Nov 2026 00:00:00 GMT</pubDate></item>"
        "</channel></rss>"
    )
    web_cache = helpers.MemoryCache()
    web_cache._store[key] = (time.time() - 10, old_xml)
    monkeypatch.setattr(helpers, "_cache", web_cache)

    monkeypatch.setattr(refresh, "_cfg", lambda: cfg)
    monkeypatch.setattr(refresh, "resolve_prompt", lambda *_a: ("default", "prompt"))
    monkeypatch.setattr(
        refresh,
        "process_feed",
        lambda *_a, **_k: (
            [], {"total": 0, "passed": 0, "api_calls": 0}, None, "audit",
        ),
    )
    stats, error, incomplete = refresh._refresh_one_feed(
        {"url": feed_url}, cfg, "audit",
    )
    assert error is None and incomplete is None
    assert stats["passed"] == 0

    monkeypatch.setattr(feed_routes, "_cfg", lambda: cfg)
    monkeypatch.setattr(
        feed_routes, "resolve_scoring_contract", lambda value, **_kw: value,
    )
    monkeypatch.setattr(feed_routes, "validate_target_url", lambda *_a: (True, ""))
    monkeypatch.setattr(feed_routes, "check_api_key", lambda: True)

    def forbidden_refetch(*_args, **_kwargs):
        raise AssertionError("Web re-fetched the source instead of reading the round")

    monkeypatch.setattr(feed_routes, "process_feed", forbidden_refetch)
    app = Flask(__name__)
    app.register_blueprint(feed_routes.feed_bp)
    response = app.test_client().get("/filter", query_string={"url": feed_url})

    assert response.status_code == 200
    assert response.headers["X-Filter-State"] == "complete"
    assert b"<item>" not in response.data
    assert b"ai-filter-round-complete" in response.data
    assert b"old article" not in response.data


def test_overflow_blacklist_failed_write_is_not_a_successful_filter(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    stats, _ = _independent_score_rss(monkeypatch, p)
    p.cfg["_blacklist_re"] = re.compile("First|" + re.escape(_entry().title))
    record = processor.DB.record_terminal_decision

    def fail_tail(link, *args, **kwargs):
        if link == LINK:
            raise OSError("synthetic write error")
        record(link, *args, **kwargs)

    monkeypatch.setattr(processor.DB, "record_terminal_decision", fail_tail)
    result = refresh._execute_feed_refresh()
    assert result["status"] == "partial" and not result["collection_complete"]
    assert stats[-1]["rss_overflow_errors"] == 1 and stats[-1]["blacklist_hits"] == 1
    assert processor.DB.get_terminal_decision(LINK, p.cfg["scoring_strategy_version"], FEED) is None
    assert not p.calls and _record(p.cfg, LINK) is None
    monkeypatch.setattr(processor.DB, "record_terminal_decision", record)
    assert refresh._execute_feed_refresh()["status"] == "success"
    assert processor.DB.get_terminal_decision(LINK, p.cfg["scoring_strategy_version"], FEED)


def test_tail_rejection_is_durable_only_on_capture(pipeline):  # noqa: F811
    p = pipeline
    p.cfg["_blacklist_re"] = re.compile("风险提示")
    item = _entry(title="<b>复牌</b> 风险提示")
    item.update(published_precision="day", source_date="2026-01-05", first_seen_at=1767600000)
    version = p.cfg["scoring_strategy_version"]
    for capture in (False, True):
        outcomes = processor._resolve_feed_overflow([item], PROMPT, p.cfg, FEED, capture)
        assert outcomes[LINK] == (None, "blacklist")
        row = processor.DB.get_terminal_decision(LINK, version, FEED)
        if not capture:
            assert row is None
            continue
        assert row["raw_title"] == "复牌 风险提示"
        assert row["first_seen_at"] == 1767600000 and row["source_date"] == "2026-01-05"
        assert row["published_precision"] == "day" and row["published_at"] is None
        assert not processor.DB.get_terminal_decision(LINK, version, FEED + "/other")
        assert not processor.DB.get_terminal_decision(LINK, version + "-other", FEED)
    assert not p.calls and _record(p.cfg, LINK) is None
