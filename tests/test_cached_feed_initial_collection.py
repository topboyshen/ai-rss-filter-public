"""Cold subscription HTTP contract using isolated storage and synthetic input."""
import socket
import time
import xml.etree.ElementTree as ET

import pytest

from db import database
from routes import feed_routes, shared
from services import refresh_state, shared_cache

FEED = "https://subscription.example.invalid/rss"
ARTICLE = "https://subscription.example.invalid/articles/synthetic"
HEADLINE = "Synthetic subscribed item"


@pytest.fixture
def subscription(isolate_ai_filter_db, monkeypatch):
    def reject_network(*_args, **_kwargs):
        pytest.fail("the subscription test must not connect to the network")

    monkeypatch.setattr(socket.socket, "connect", reject_network)
    monkeypatch.setattr(socket.socket, "connect_ex", reject_network)
    monkeypatch.setattr(shared_cache, "_REDIS_URL", "")
    monkeypatch.setattr(refresh_state, "_refresh_running", False)
    monkeypatch.setattr(feed_routes, "validate_target_url", lambda *_: (True, ""))
    cfg = {
        "threshold": {"pass": 7.0},
        "scoring_strategy_version": "synthetic-contract",
        "feeds": [{"url": FEED, "name": "Synthetic feed", "aggregation_threshold": 7.0}],
    }
    monkeypatch.setattr(feed_routes, "_cfg", lambda: cfg)
    database.init_db()
    from app import app

    app.config["TESTING"] = True

    with app.test_client() as client:
        yield lambda: client.get("/cached_feed", query_string={"url": FEED})


def _complete_collection(*, with_article):
    now = int(time.time())
    if with_article:
        database.set_cached_entry(
            ARTICLE, HEADLINE, HEADLINE, 8.5, "宏观", "synthetic logic",
            "synthetic summary", feed_url=FEED, score_path="llm",
            strategy_version="synthetic-contract", created_at=now,
        )
    database.record_refresh_attempt(
        {
            "status": "success",
            "collection_complete": True,
            "enabled_sources": 1,
            "succeeded_sources": 1,
            "finished_at": now,
        },
        successful_at=now,
    )
    # Production writes a round for every completed source, including a
    # zero-selection one. Readiness reads that source-level evidence.
    database.set_rss_round(
        feed_routes.strategy_cache_key(FEED, feed_routes._cfg()),
        "<rss><channel><!-- ai-filter-round-complete --></channel></rss>",
    )
    shared.set_refresh_running(False)


def _rss_links(response):
    assert response.status_code == 200
    assert response.mimetype == "application/rss+xml"
    root = ET.fromstring(response.data)
    assert root.tag == "rss"
    return [item.findtext("link") for item in root.findall("channel/item")]


def test_uncached_subscription_during_first_collection_is_retryable(subscription):
    assert database.get_last_full_refresh_ts() == 0
    shared.set_refresh_running(True)

    response = subscription()

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "30"
    assert "no-store" in response.cache_control


def test_subscription_returns_article_after_first_success(subscription):
    shared.set_refresh_running(True)
    _complete_collection(with_article=True)

    assert _rss_links(subscription()) == [ARTICLE]


def test_warm_subscription_serves_cached_article_while_refresh_runs(subscription):
    _complete_collection(with_article=True)
    shared.set_refresh_running(True)

    assert _rss_links(subscription()) == [ARTICLE]


def test_successful_empty_collection_is_a_valid_empty_subscription(subscription):
    shared.set_refresh_running(True)
    _complete_collection(with_article=False)

    assert _rss_links(subscription()) == []

def test_cache_read_outage_proves_503_header_path_exists(subscription, monkeypatch):
    def unavailable(*_args, **_kwargs):
        raise RuntimeError("synthetic read failure")

    monkeypatch.setattr(feed_routes.DB, "get_entries_for_cached_rss", unavailable)
    response = subscription()
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "30"
    assert "no-store" in response.cache_control
    assert response.mimetype == "text/plain"


def test_before_first_collection_begins_is_not_a_successful_empty_feed(subscription):
    assert database.get_last_full_refresh_ts() == 0

    response = subscription()

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "30"
    assert "no-store" in response.cache_control


def test_warm_cache_stays_available_during_the_first_collection(subscription):
    _complete_collection(with_article=True)
    database.set_last_full_refresh_ts(0)
    shared.set_refresh_running(True)

    assert _rss_links(subscription()) == [ARTICLE]


def test_source_round_can_finish_before_the_rest_of_the_first_refresh(subscription):
    cfg = feed_routes._cfg()
    legacy_url = "https://legacy.example.invalid/rss"
    cfg["_runtime_feed_url_aliases"] = {FEED: [legacy_url]}
    strategy_key = feed_routes.strategy_cache_key(FEED, cfg)
    database.set_rss_round(
        strategy_key, "<rss><channel><!-- ai-filter-round-complete --></channel></rss>"
    )
    assert database.get_last_full_refresh_ts() == 0
    shared.set_refresh_running(True)

    assert _rss_links(subscription()) == []
    response = __import__("app").app.test_client().get("/cached_feed", query_string={"url": legacy_url})
    assert _rss_links(response) == []


def test_disabled_source_still_returns_valid_empty_rss(subscription):
    feed_routes._cfg()["feeds"][0]["enabled"] = False

    assert _rss_links(subscription()) == []


def test_readiness_failure_does_not_return_a_successful_empty_feed(subscription, monkeypatch):
    def unavailable(*_args, **_kwargs):
        raise RuntimeError("synthetic readiness read error")

    monkeypatch.setattr(feed_routes.DB, "get_rss_round", unavailable)
    response = subscription()

    assert response.status_code == 503
    assert "no-store" in response.cache_control
