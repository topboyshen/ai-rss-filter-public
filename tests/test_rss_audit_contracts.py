from xml.etree import ElementTree as ET

import pytest
from flask import Flask

from core import digest_engine, processor
from db.database import get_connection
from routes import feed_routes
from services import refresh
from tests.test_natural_score_continuation import FEED, LINK, PROMPT, _make_due, _record, _rows, pipeline  # noqa: F401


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
    cfg = dict(p.cfg, max_entries=1)
    p.control["mode"] = "recovered"
    feed = ("<rss version='2.0'><channel><title>source</title>"
            "<item><title>First</title><link>https://news.invalid/front</link></item>"
            f"<item><title>Company reports stronger demand</title><link>{LINK}</link>"
            "<description>Original publisher context retained.</description></item></channel></rss>")
    monkeypatch.setattr(processor, "_load_feed_bytes", lambda *_a: feed.encode())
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
    _make_due(cfg, LINK)
    resumed = p.resume(cfg)
    assert resumed["completed"] == 1 and resumed["errors"] == 0
    signals = _rows(LINK)[1]
    assert len(signals) == 1
    revisions = _exported_signals(LINK)
    assert revisions == [(signals[0]["id"], signals[0]["score"], signals[0]["selected"])]
    _entries, stats, error, _ = processor.process_feed(
        FEED, PROMPT, cfg=cfg, check_output_cache=False, persist_deferred=True,
    )
    assert error is None and stats["rss_overflow_pending"] == 0
    assert processor.feed_processing_complete(stats)
    assert _exported_signals(LINK) == revisions


def _exported_signals(link):
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT o.ledger_signal_id, o.score, o.selected
            FROM integration_signal_outbox o
            JOIN backtest_signals s ON s.id = o.ledger_signal_id
            WHERE s.link = ? ORDER BY o.seq
        """, (link,))
        return [tuple(row) for row in rows]


@pytest.mark.parametrize("base", ["", "https://example.invalid", "http://127.0.0.1:8000", "http://localhost"])
def test_briefing_rss_requires_configured_external_base(monkeypatch, base):
    from routes import dashboard_routes

    monkeypatch.setenv("PUBLIC_BASE_URL", base)
    monkeypatch.delenv("AI_FILTER_PUBLIC_DASHBOARD_ORIGIN", raising=False)
    app = Flask(__name__)
    app.register_blueprint(dashboard_routes.dash_bp)
    response = app.test_client().get("/briefing?format=rss", headers={"Host": "wrong.example.org"})
    assert response.status_code == 503
    assert response.headers["Cache-Control"] == "no-store"

    monkeypatch.setenv("AI_FILTER_PUBLIC_DASHBOARD_ORIGIN", "https://briefing.example.org")
    monkeypatch.setattr(dashboard_routes, "_get_briefing_articles", lambda **_kw: [])
    monkeypatch.setattr(dashboard_routes, "attach_quant_market_context", lambda result: result)
    response = app.test_client().get("/briefing?format=rss&hours=48")
    assert response.status_code == 200
    assert ET.fromstring(response.data).findtext("channel/link") == (
        "https://briefing.example.org/briefing?format=html&hours=48"
    )
    monkeypatch.setattr(dashboard_routes, "_get_briefing_articles", unavailable)
    response = app.test_client().get("/briefing?format=rss")
    assert response.status_code == 503
