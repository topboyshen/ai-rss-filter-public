"""Per-source readiness for /cached_feed after a global collection success.

A completed refresh of the old source set must not mark a source that was
enabled later as "completed with zero items". Readiness uses the round that the
source itself wrote under the active scoring strategy.
"""
import socket
import time
import xml.etree.ElementTree as ET

import pytest

from core import user_feedback
from db import database
from routes import feed_routes, shared
from services import shared_cache

OLD = "https://old.example.invalid/rss"
NEW = "https://new.example.invalid/rss"
LEGACY_NEW = "https://legacy-new.example.invalid/rss"
ARTICLE = "https://new.example.invalid/articles/synthetic"
HEADLINE = "Synthetic new-source item"
EMPTY_ROUND = "<rss><channel><!-- ai-filter-round-complete --></channel></rss>"


@pytest.fixture
def readiness(isolate_ai_filter_db, monkeypatch):
    def reject_network(*_args, **_kwargs):
        pytest.fail("the readiness test must not connect to the network")

    monkeypatch.setattr(socket.socket, "connect", reject_network)
    monkeypatch.setattr(socket.socket, "connect_ex", reject_network)
    monkeypatch.setattr(shared_cache, "_REDIS_URL", "")
    monkeypatch.setattr(feed_routes, "validate_target_url", lambda *_: (True, ""))
    cfg = {
        "threshold": {"pass": 7.0},
        "scoring_strategy_version": "synthetic-contract",
        "feeds": [
            {"url": OLD, "name": "Old source", "aggregation_threshold": 7.0},
            {"url": NEW, "name": "New source", "aggregation_threshold": 7.0},
        ],
    }
    monkeypatch.setattr(feed_routes, "_cfg", lambda: cfg)
    database.init_db()
    from app import app

    app.config["TESTING"] = True

    with app.test_client() as client:
        def get(url=NEW, **params):
            return client.get("/cached_feed", query_string={"url": url, **params})

        yield get, cfg


def _complete_source(url, cfg):
    database.set_rss_round(feed_routes.strategy_cache_key(url, cfg), EMPTY_ROUND)


def _complete_old_source_only(cfg):
    _complete_source(OLD, cfg)
    now = int(time.time())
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
    assert database.get_last_full_refresh_ts() > 0


def _assert_unavailable(response):
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "30"
    assert "no-store" in response.cache_control
    assert response.headers["X-Filter-State"] == "unavailable"
    assert b"synthetic" not in response.data.lower()


def _rss_links(response):
    assert response.status_code == 200
    assert response.mimetype == "application/rss+xml"
    root = ET.fromstring(response.data)
    assert root.tag == "rss"
    return [item.findtext("link") for item in root.findall("channel/item")]


@pytest.mark.parametrize("refresh_running", [False, True])
@pytest.mark.parametrize("preview", [False, True])
def test_new_source_without_its_own_round_is_retryable(readiness, refresh_running, preview):
    get, cfg = readiness
    _complete_old_source_only(cfg)
    shared.set_refresh_running(refresh_running)

    _assert_unavailable(get(preview="true" if preview else "false"))


def test_new_source_alias_without_its_own_round_is_retryable(readiness):
    get, cfg = readiness
    cfg["_runtime_feed_url_aliases"] = {NEW: [LEGACY_NEW]}
    _complete_old_source_only(cfg)

    _assert_unavailable(get(LEGACY_NEW))


def test_new_source_with_its_own_round_returns_valid_empty_rss(readiness):
    get, cfg = readiness
    _complete_old_source_only(cfg)
    _complete_source(NEW, cfg)

    assert _rss_links(get()) == []


def test_old_source_round_does_not_prove_the_new_source_finished(readiness):
    get, cfg = readiness
    _complete_source(OLD, cfg)
    database.record_refresh_attempt(
        {"status": "success", "collection_complete": True, "enabled_sources": 1},
        successful_at=int(time.time()),
    )

    _assert_unavailable(get())
    assert _rss_links(get(OLD)) == []


def test_new_source_readable_entry_is_served_without_a_round(readiness):
    get, cfg = readiness
    _complete_old_source_only(cfg)
    database.set_cached_entry(
        ARTICLE, HEADLINE, HEADLINE, 8.5, "宏观", "synthetic logic",
        "synthetic summary", feed_url=NEW, score_path="llm",
        strategy_version="synthetic-contract", created_at=int(time.time()),
    )

    assert _rss_links(get()) == [ARTICLE]


def test_new_source_round_read_failure_is_retryable(readiness, monkeypatch):
    get, cfg = readiness
    _complete_old_source_only(cfg)

    def unavailable(_cache_key):
        raise RuntimeError("synthetic round read failure")

    monkeypatch.setattr(feed_routes.DB, "get_rss_round", unavailable)

    _assert_unavailable(get())


def test_disabled_new_source_keeps_valid_empty_rss(readiness):
    get, cfg = readiness
    cfg["feeds"][1]["enabled"] = False
    _complete_old_source_only(cfg)

    assert _rss_links(get()) == []


def test_unconfigured_source_keeps_valid_empty_rss(readiness):
    get, cfg = readiness
    _complete_old_source_only(cfg)

    assert _rss_links(get("https://unconfigured.example.invalid/rss")) == []


def _enable_few_shot(monkeypatch):
    profile = {
        "enabled": True,
        "context": "synthetic feedback context",
        "profile_hash": "a" * 64,
        "context_hash": "b" * 64,
        "sample_ids": [1],
        "snapshot": [],
        "profile_payload": {},
    }
    monkeypatch.setattr(user_feedback, "build_few_shot_profile", lambda *_a, **_k: profile)
    return f"synthetic-contract:fb-{'a' * 32}"


def test_round_under_previous_strategy_does_not_mark_source_ready(readiness, monkeypatch):
    get, cfg = readiness
    cfg["few_shot_feedback"] = {"enabled": True}
    _enable_few_shot(monkeypatch)
    _complete_old_source_only(cfg)
    _complete_source(NEW, cfg)  # base strategy key, not the effective one

    _assert_unavailable(get())


def test_round_under_effective_strategy_marks_source_ready(readiness, monkeypatch):
    get, cfg = readiness
    cfg["few_shot_feedback"] = {"enabled": True}
    effective_version = _enable_few_shot(monkeypatch)
    monkeypatch.setattr(
        feed_routes.DB,
        "register_scoring_contract_snapshot",
        lambda *_a, **_k: pytest.fail("readiness must not register a scoring snapshot"),
    )
    _complete_old_source_only(cfg)
    database.set_rss_round(
        feed_routes.strategy_cache_key(NEW, {"scoring_strategy_version": effective_version}),
        EMPTY_ROUND,
    )

    assert _rss_links(get()) == []
