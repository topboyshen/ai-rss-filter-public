"""Synthetic link identity regressions for shared sections, tracking and aliases."""
import json
from datetime import datetime, timedelta
from xml.etree import ElementTree
from urllib.parse import parse_qs, urlsplit

import pytest

from core import article_identity as ai, processor
from db import database
from services import webhook_queue as queue, webhook_tasks as wt
from test_cross_version_webhook_regression import (
    _claim_execute_complete, _counts, _payload, _post_signed,
)
from test_webhook_shared_section_links import CountingScorer, FEED, SECTION, cfg  # noqa: F401
from tests.test_natural_score_continuation import _make_due, _record, pipeline  # noqa: F401

TITLE = "合成甲公司披露季度经营数据"
OTHER = "合成乙公司公告资产交割"
LONG = "https://news.example.com/story/" + "x" * 2050


def _model(monkeypatch):
    calls = []
    monkeypatch.setattr(wt, "Scorer", lambda: CountingScorer(calls))
    monkeypatch.setattr(wt, "_queue_committed_dashboard_inputs", lambda: None)
    return calls


def test_shared_long_section_keeps_two_items(cfg, isolated_spool, monkeypatch):  # noqa: F811
    cfg["webhook_shared_section_urls"] = [LONG]
    calls = _model(monkeypatch)
    entries = [dict(url=LONG, title=TITLE, hash="h1"), dict(url=LONG, title=OTHER, hash="h2")]
    direct = [ai.per_item_link(e, LONG, e["title"], ai.shared_section_urls(cfg)) for e in entries]
    body = _payload(entries)
    task = wt.normalize_webhook_delivery(body)
    links = [e["url"] for e in task["entries"]]
    targets = [LONG + "?ai_filter_item=h-" + e["hash"] for e in entries]
    assert [e["reader_url"] for e in task["entries"]] == targets
    assert links == direct
    assert _post_signed(body).status_code == 202
    _claim_execute_complete(queue)
    assert len(set(direct)) == len(set(links)) == 2
    assert len(calls) == 2 and _counts()["backtest_signals"] == 2
    with database.get_connection() as conn:
        assert dict(conn.execute("SELECT link, reader_url FROM news_cache")) == dict(zip(links, targets))


def test_shared_link_checks_reader_limit_after_adding_item(cfg, isolated_spool):  # noqa: F811
    section = LONG.ljust(ai.MAX_READER_URL_CHARS, "x")
    cfg["webhook_shared_section_urls"] = [section]
    body = _payload([dict(url=section, title=TITLE, hash="h1")])
    assert _post_signed(body).status_code == 413
    assert queue.lookup_delivery_receipt(body) is None


@pytest.mark.parametrize("kind", ["utm_source", "fragment"])
def test_tracking_only_variants_share_identity(cfg, isolated_spool, monkeypatch, kind):  # noqa: F811
    calls = _model(monkeypatch)
    base = "https://news.example.com/read?id=42"
    urls = [base + ("&utm_source=" if kind == "utm_source" else "#") + "x" * 2050 + suffix for suffix in ("a", "b")]
    assert ai.article_identity_key(urls[0]) == ai.article_identity_key(urls[1])
    body = _payload([dict(url=u, title=TITLE) for u in urls])
    assert _post_signed(body).status_code == 202
    _claim_execute_complete(queue)
    assert len(calls) == 1 and _counts()["events"] == 1


def test_clickable_link_keeps_article_id_and_natural_long_link_stays_deferred(pipeline, monkeypatch):  # noqa: F811
    p = pipeline
    p.control["mode"] = "recovered"
    raw = "https://news.example.com/read?pad=" + "x" * 1970 + "&article_id=42&utm_source=" + "y" * 120
    assert "article_id=42" in raw[:2048]
    url = wt._normalize_webhook_entries([{"url": raw, "title": TITLE}], {})[0]["url"]
    scored, reason = p.run(link=url, persist=False)
    assert scored and reason
    rss = processor.build_rss_xml([scored], "Feed", FEED, FEED, p.cfg)
    target = ElementTree.fromstring(rss).findtext("channel/item/link")
    assert parse_qs(urlsplit(target).query).get("article_id") == ["42"]
    assert "ai_filter_long_url=" not in target
    assert p.run(link=raw, persist=True)[1] == processor.SCORE_DEFERRED_REASON


def test_long_feed_alias_resolves_before_length_bound(cfg, isolated_spool):  # noqa: F811
    alias = "https://example.invalid/feed?key=" + "a" * 2050
    cfg["_runtime_feed_url_aliases"] = {FEED: [alias]}
    cfg["feeds"][0]["aggregation_threshold"] = 9.0
    assert database.canonical_feed_url(cfg, alias) == FEED
    body = json.dumps({"feed": {"feed_url": alias}, "entries": [{"url": SECTION, "hash": "x", "title": TITLE}]}).encode()
    task = wt.normalize_webhook_delivery(body)
    assert database.get_feed_thresholds(cfg, task["feed_url"])["aggregation"] == 9.0


def test_long_configured_feed_preserves_threshold_identity(cfg, isolated_spool):  # noqa: F811
    source = "https://feed.example.com/long?key=" + "x" * 2100
    cfg["feeds"][0]["url"] = source
    cfg["feeds"][0]["aggregation_threshold"] = 9.0
    body = json.dumps({"feed": {"feed_url": source}, "entries": [{"url": SECTION, "hash": "x", "title": TITLE}]}).encode()
    task = wt.normalize_webhook_delivery(body)
    assert task["feed_url"] == source
    assert database.get_feed_thresholds(cfg, task["feed_url"])["aggregation"] == 9.0


def test_semantic_long_canonical_separates_reader_and_identity(pipeline):  # noqa: F811
    from services.home_projection import _news_public_link
    from services.intelligence_query import query_briefing_tuples

    p = pipeline
    p.control["mode"] = "recovered"
    raw = "https://news.example.com/read?pad=" + "x" * 1970 + "&article_id=42&source_type=" + "y" * 120
    helper = wt._normalize_webhook_entries([{"url": raw, "title": TITLE}], {})[0]
    assert helper["url"] == raw and helper["reader_url"] == raw
    assert len(helper["identity_url"]) <= ai.MAX_ARTICLE_LINK_CHARS
    assert helper["identity_url"] != raw
    task = wt.normalize_webhook_delivery(json.dumps({
        "feed": {"feed_url": p.cfg["feeds"][0]["url"]},
        "entries": [{"url": raw, "title": TITLE}],
    }).encode())
    durable = task["entries"][0]
    assert durable["url"] == helper["identity_url"]
    assert len(durable["url"]) <= ai.MAX_ARTICLE_LINK_CHARS
    assert durable["reader_url"] == raw
    scored, reason = p.run(link=helper["url"], persist=False)
    assert scored and reason
    rss = processor.build_rss_xml([scored], "Feed", FEED, FEED, p.cfg)
    target = ElementTree.fromstring(rss).findtext("channel/item/link")
    assert parse_qs(urlsplit(target).query).get("article_id") == ["42"]
    assert target == _news_public_link(raw)
    with database.get_connection() as conn:
        row = conn.execute(
            "SELECT link, reader_url FROM news_cache WHERE reader_url=?", (raw,),
        ).fetchone()
    assert row is not None and row["link"] == helper["identity_url"]
    assert row["reader_url"] == raw
    rows = query_briefing_tuples(p.cfg, hours=48, limit=20)
    assert any(row[0] == raw for row in rows)


def test_unsupported_reader_length_is_rejected_not_truncated(cfg, isolated_spool):  # noqa: F811
    raw = "https://news.example.com/read?pad=" + "x" * ai.MAX_READER_URL_CHARS
    body = json.dumps({"feed": {"feed_url": FEED}, "entries": [{"url": raw, "title": TITLE}]}).encode()
    with pytest.raises(wt.WebhookPayloadError) as caught:
        wt.normalize_webhook_delivery(body)
    assert caught.value.status == 413
    assert caught.value.payload.get("max_reader_url_chars") == ai.MAX_READER_URL_CHARS


def test_natural_resume_keeps_reader_link_across_event_views(pipeline):  # noqa: F811
    from services import event_daily_report as daily, event_home_digest, event_weekly_report
    from services.event_radar_query import load_event_radar
    from services.intelligence_query import query_briefing_tuples
    from services.natural_score_continuations import ContinuationInvalid, _payload as validate_payload

    raw = LONG + "?article_id=42"
    key = ai.bound_identity_url(raw)
    assert pipeline.run(link=raw, title=TITLE)[1] == processor.SCORE_DEFERRED_REASON
    payload = _record(pipeline.cfg, key)["payload"]
    assert payload["reader_url"] == raw and payload["link"] == key
    with pytest.raises(ContinuationInvalid):
        validate_payload({**payload, "reader_url": raw + "1"})
    _make_due(pipeline.cfg, key)
    pipeline.control["mode"] = "recovered"
    assert pipeline.resume()["completed"] == 1
    with database.get_connection() as conn:
        event_id, source, now = conn.execute(
            "SELECT event_id, source_uri, observed_at FROM event_evidence WHERE mapping_id IS NULL"
        ).fetchone()
    assert source == key and query_briefing_tuples(pipeline.cfg)[0][0] == raw
    assert load_event_radar(event_id=event_id)["detail"]["sources"][0]["url"] == raw
    assert event_home_digest.load_home_event_digest(now=now)["highlights"][0]["sources"][0]["url"] == raw
    day = datetime.fromtimestamp(now, daily.REPORT_TZ).date()
    monday = day - timedelta(days=day.weekday())
    with database.get_read_only_connection() as conn:
        for report in (daily.build_daily_report(conn, day, now, workbench=True),
                       event_weekly_report.build_weekly_report(conn, monday, now, workbench=True)):
            assert report["workbench"]["entries"][0]["sources"][0]["url"] == raw
            assert next(item for b in report["blocks"] for item in b["entries"])["sources"][0]["url"] == raw
    with database.get_connection() as conn:
        conn.execute("UPDATE news_cache SET reader_url = ? WHERE link = ?", (raw + "1", key))
        conn.commit()
    assert load_event_radar(event_id=event_id)["detail"]["sources"][0]["url"] == ""
