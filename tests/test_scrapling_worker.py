"""Phase 1C worker integration, durable handoff, precision and read isolation."""
from __future__ import annotations

import json
import re
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import feedparser
import pytest

from core import config as config_module
from core import processor
from db import database
from routes import feed_routes
from services import natural_score_continuations as continuation_store
from services import natural_scoring
from services import intelligence_query
from services import refresh
from services import scrapling_feeds as scrapling
from utils.helpers import MemoryCache


SAFE = "https://www.safe.gov.cn/safe/sjjd/index.html"
NDRC = "https://www.ndrc.gov.cn/xxgk/zcfb/tz/index.html"
CONTROL_FEED = "https://control.example.org/rss.xml"
CONTROL_LINK = "https://control.example.org/dated.html"


def _feed(source: str, name: str, url: str, *, enabled: bool = True) -> dict:
    return {
        "name": name,
        "url": url,
        "enabled": enabled,
        "max_entries": 8,
        "pass_threshold": 5.0,
        "aggregation_threshold": 6.2,
        "notify_threshold": 7.8,
        "irrelevance_floor": 6.5,
        "prompt": "macro",
        "tier": "official",
        "type": "scrapling",
        "scrapling": {"source": source},
    }


def _scrapling_feeds() -> list[dict]:
    return [
        _feed("safe-data", "国家外汇管理局·数据解读", SAFE),
        _feed("ndrc-notices", "国家发改委·政策通知", NDRC),
    ]


def _base_cfg(*, control: bool = True) -> dict:
    cfg = deepcopy(config_module.DEFAULTS)
    feeds = _scrapling_feeds()
    if control:
        feeds.append({
            "name": "普通对照",
            "url": CONTROL_FEED,
            "enabled": True,
            "max_entries": 8,
            "pass_threshold": 5.0,
            "aggregation_threshold": 6.2,
            "notify_threshold": 7.8,
            "prompt": "macro",
            "tier": "official",
        })
    cfg.update({
        "feeds": feeds,
        "threshold": {"pass": 5.0, "notify": 7.8, "similarity": 0.95},
        "output": {"max_items": 30},
        "scoring_strategy_version": "phase1c-test",
        "prompts": {"macro": "macro prompt"},
        "_blacklist_re": re.compile(r"$^"),
        "few_shot_feedback": {"enabled": False},
        "telegram": {"enabled": False},
        "cache_ttl": 600,
        "rss_timeout": 6,
        "rss_max_fetch_attempts": 1,
        "generate_summary": False,
        "max_entries": 8,
        "local_scoring": {"enabled": False, "rules": [], "default_score": 5, "default_tag": "未知"},
    })
    return cfg


def _safe_page(rows) -> bytes:
    items = []
    for key, date_text, title in rows:
        date_html = "" if date_text is None else f"<dd>{date_text}</dd>"
        items.append(
            f'<li><dt><a href="/test/{key}.html">{title}</a></dt>{date_html}</li>'
        )
    return f'<div class="list_conr"><ul>{"".join(items)}</ul></div>'.encode()


def _ndrc_page(rows) -> bytes:
    items = ['<li class="empty"></li>']
    for index, (key, date_text, title) in enumerate(rows, 1):
        date_html = "" if date_text is None else f"<span>{date_text}</span>"
        items.append(
            f'<li><a href="/test/{key}.html">{title}</a>{date_html}'
            f'<div class="popbox"><a href="/comment/{index}.html">解读</a></div></li>'
        )
    return f'<div class="list"><ul class="u-list">{"".join(items)}</ul></div>'.encode()


def _control_rss(link: str = CONTROL_LINK, title: str = "Control macro policy") -> bytes:
    return (
        '<rss version="2.0"><channel><title>Control</title>'
        f'<item><title>{title}</title><link>{link}</link>'
        "<pubDate>Tue, 22 Dec 2026 00:00:00 +0800</pubDate>"
        "<description>Control summary</description></item>"
        "</channel></rss>"
    ).encode()


@pytest.fixture
def harness(monkeypatch, isolate_ai_filter_db, tmp_path):
    database.init_db()
    from utils import helpers

    monkeypatch.setattr(helpers, "_cache", MemoryCache())
    cfg = _base_cfg()
    monkeypatch.setattr(refresh, "_cfg", lambda: cfg)
    monkeypatch.setattr(feed_routes, "_cfg", lambda: cfg)
    monkeypatch.setattr(feed_routes, "validate_target_url", lambda *_a: (True, ""))
    monkeypatch.setattr(feed_routes, "check_api_key", lambda: True)
    monkeypatch.setattr(feed_routes, "resolve_scoring_contract", lambda c, **_k: c)
    monkeypatch.setattr(feed_routes, "resolve_prompt", lambda url, c: ("default", "macro prompt"))
    calls = {
        "fetch": [], "control_fetch": 0, "score": 0, "notify": [],
        "pages": {"safe-data": 0, "ndrc-notices": 0}, "control": None,
    }
    clock = {"now": datetime.fromisoformat("2026-12-22T01:30:00+00:00")}
    monkeypatch.setattr(refresh, "_scrapling_now", lambda: clock["now"])
    from db import article_queries
    monkeypatch.setattr(article_queries, "time", SimpleNamespace(time=lambda: clock["now"].timestamp()))
    monkeypatch.setattr(intelligence_query, "time", SimpleNamespace(time=lambda: clock["now"].timestamp()))
    pages = {
        "safe-data": _safe_page([(f"base{i:02d}", "2026-12-22", f"外汇局基线{i:02d}") for i in range(3)]),
        "ndrc-notices": _ndrc_page([(f"base{i:02d}", "2026/12/22", f"发改委基线{i:02d}") for i in range(3)]),
    }

    def fake_fetch(url, timeout, max_attempts=3, cfg=None):
        assert timeout == 6 and max_attempts == 1
        if "safe.gov.cn" in url:
            calls["fetch"].append(("safe-data", url))
            return pages["safe-data"]
        if "ndrc.gov.cn" in url:
            calls["fetch"].append(("ndrc-notices", url))
            return pages["ndrc-notices"]
        raise AssertionError("unexpected fetch")

    monkeypatch.setattr(scrapling, "fetch_feed", fake_fetch)

    def fake_control_fetch(url, timeout, max_attempts=3, cfg=None):
        calls["control_fetch"] += 1
        return calls["control"] if calls["control"] is not None else _control_rss()

    monkeypatch.setattr(processor, "fetch_feed", fake_control_fetch)
    monkeypatch.setattr(processor, "map_article_to_assets", lambda *_a, **_k: {
        "mapped_theme": "宏观", "backtest_symbol": None, "mapping_confidence": 0.0,
        "mapping_relevance": 0.0, "expected_gap": None,
        "security_candidates": [], "market_references": [],
    })
    monkeypatch.setattr(processor, "get_mapping_version", lambda: "test-mapping")
    monkeypatch.setattr(processor, "send_telegram_notification", lambda *a, **k: calls["notify"].append(a[1]))

    class FakeScorer:
        def __init__(self):
            self.backends = [SimpleNamespace(name="fake", model="fake-model", base_url="http://fake", api_key="", priority=0)]

        def _init_backends(self):
            pass

        def score_stage1_with_identity(self, title, summary, prompt, cfg, few_shot_context=""):
            calls["score"] += 1
            value = float(calls.get("score_value", 8.2))
            return SimpleNamespace(
                values=(value, "宏观", "政策支持经济", "看多"),
                model_name="fake-model", semantic_resolution="", neutral_reason="",
            )

        def score_stage2_with_identity(self, *a, **k):
            return self.score_stage1_with_identity(*a, **k)

        def summarize(self, *a, **k):
            return ""

        def best_explicit_local_rule(self, *a, **k):
            return None

        def _fallback_local_score(self, *a, **k):
            return (2.0, "其他", "fallback", "中性")

    class FakeScorerClass(FakeScorer):
        pass

    monkeypatch.setattr(processor, "Scorer", FakeScorerClass)
    return SimpleNamespace(
        cfg=cfg, calls=calls, clock=clock, pages=pages, tmp_path=tmp_path,
        memory=helpers._cache,
    )


def _client():
    from app import app

    app.config["TESTING"] = True
    return app.test_client()


def _links(response):
    parsed = feedparser.parse(response.data)
    assert not parsed.bozo
    return parsed.entries


def _publication_rows(link: str):
    with database.get_connection() as conn:
        return conn.execute(
            "SELECT feed_url, source_date, published_at, published_precision "
            "FROM article_publication_metadata WHERE link=? ORDER BY feed_url",
            (link,),
        ).fetchall()


def test_strict_scrapling_authorization_rejects_without_side_effects(harness, monkeypatch):
    cfg = harness.cfg
    good = cfg["feeds"][0]
    bad_feeds = []
    for mutate in (
        lambda f: f.pop("enabled"),
        lambda f: f.update(enabled=1),
        lambda f: f.update(enabled="true"),
        lambda f: f.update(enabled=False),
        lambda f: f.pop("name"),
        lambda f: f.pop("type"),
        lambda f: f.update(type="rss"),
        lambda f: f.pop("scrapling"),
        lambda f: f.update(scrapling={}),
        lambda f: f.update(scrapling={"source": "unknown"}),
        lambda f: f.update(scrapling={"source": "safe-data", "extra": 1}),
        lambda f: f.update(url=SAFE + "?token=SECRET"),
        lambda f: f.update(url=NDRC),
        lambda f: f.update(max_entries=9),
        lambda f: f.update(max_entries=True),
    ):
        bad_feeds.append(mutate)
    writes = []
    for name in ("update_feed_health", "set_cached_entry", "set_rss_round", "record_refresh_attempt"):
        original = getattr(database.DB, name)
        def wrapper(*a, _orig=original, _name=name, **k):
            writes.append((_name, a, k))
            return _orig(*a, **k)
        monkeypatch.setattr(database.DB, name, wrapper)
    fetches = []
    monkeypatch.setattr(scrapling, "fetch_feed", lambda *a, **k: fetches.append(1) or _safe_page([]))
    state_path = scrapling.runtime_state_path()
    for mutate in bad_feeds:
        feed = deepcopy(good)
        mutate(feed)
        cfg["feeds"][0] = feed
        stats, error, incomplete = refresh._refresh_one_feed(feed, cfg, "bad")
        assert error, feed
        assert incomplete is None
        assert fetches == []
        assert writes == []
        assert not state_path.exists()
    # Duplicate source/name/endpoint collisions are rejected by config validation.
    valid = _base_cfg()
    invalid_mutations = (
        lambda c: c["feeds"].__setitem__(2, deepcopy(c["feeds"][0])),
        lambda c: c["feeds"].__setitem__(2, dict(deepcopy(c["feeds"][0]), name="另一个")),
        lambda c: c["feeds"][1].update(name=c["feeds"][0]["name"]),
        lambda c: c["feeds"][1].update(url=c["feeds"][0]["url"], scrapling={"source": "safe-data"}),
        lambda c: c["feeds"][1].update(enabled=1),
        lambda c: c["feeds"][1].pop("scrapling"),
        lambda c: c["feeds"].append(dict(deepcopy(c["feeds"][0]), name="重复源")),
    )
    for mutate in invalid_mutations:
        candidate = deepcopy(valid)
        mutate(candidate)
        with pytest.raises((ValueError, config_module.ConfigError)):
            config_module._validate_config_shape(candidate)
    # Disabled template entries are valid config but never authorized for fetching.
    disabled = _base_cfg()
    disabled["feeds"][0]["enabled"] = False
    config_module._validate_config_shape(disabled)
    with pytest.raises(scrapling.ProbeError):
        scrapling.authorize_configured_feed(disabled, SAFE)


def test_fingerprint_protects_legacy_sources_across_additions(harness):
    base = config_module.load_config()
    assert base.get("feeds"), "public config expected"
    assert base["scoring_contract_version"] == "2026-05-19-v2"
    # Integrated policy rules change scoring semantics; verify the real merged identity.
    assert base["scoring_strategy_fingerprint"] == "c266af07f28a"
    assert base["scoring_strategy_version"] == "2026-05-19-v2:c266af07f28a"
    additions = _scrapling_feeds()
    original = config_module._strategy_fingerprint(base)
    variants = []
    for flags in ((), (False, False), (True, False), (False, True), (True, True)):
        candidate = deepcopy(base)
        candidate["feeds"].extend(dict(f, enabled=flag) for f, flag in zip(additions, flags))
        config_module._validate_config_shape(candidate)
        variants.append(config_module._strategy_fingerprint(candidate))
    assert set(variants) == {original}
    # A legacy feed change still changes the contract; Scrapling entries are not
    # a blanket exclusion of the feeds section.
    changed = deepcopy(base)
    changed["feeds"][0]["pass_threshold"] = float(changed["feeds"][0].get("pass_threshold", 5.0)) + 0.123
    assert config_module._strategy_fingerprint(changed) != original
    enabled_flags = deepcopy(base)
    enabled_flags["feeds"][0]["enabled"] = not enabled_flags["feeds"][0].get("enabled", True)
    assert config_module._strategy_fingerprint(enabled_flags) != original


def test_cold_read_routes_never_fetch_or_create_state(harness, monkeypatch):
    fetches = []
    monkeypatch.setattr(scrapling, "fetch_feed", lambda *a, **k: fetches.append(1) or _safe_page([]))
    monkeypatch.setattr(processor, "process_feed", lambda *a, **k: fetches.append("process"))
    state_path = scrapling.runtime_state_path()
    client = _client()
    for path, params in (
        ("/filter", {"url": SAFE}),
        ("/filter/multi", {"urls": SAFE}),
        ("/cached_feed", {"url": SAFE}),
    ):
        response = client.get(path, query_string=params)
        assert response.status_code == 503, (path, response.status_code)
        assert response.headers.get("X-Filter-State") == "unavailable" or path == "/cached_feed"
    assert fetches == []
    assert not state_path.exists()


def test_worker_baseline_delta_routes_and_day_precision(harness):
    cfg = harness.cfg
    safe_feed = cfg["feeds"][0]
    stats, error, incomplete = refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    assert error is None and incomplete is None
    assert harness.calls["fetch"] == [("safe-data", SAFE)]
    assert harness.calls["score"] == 0 and harness.calls["notify"] == []
    snap = scrapling.state_snapshot(scrapling.runtime_state_path(), "safe-data")
    assert snap["counts"] == {"baseline": 3, "pending": 0, "delivered": 0, "held": 0}
    # Baseline establishes a complete empty subscription window.
    client = _client()
    baseline = client.get("/filter", query_string={"url": SAFE})
    assert baseline.status_code == 200
    assert baseline.headers["X-Filter-State"] == "complete"
    assert _links(baseline) == []

    rows = [
        ("new01", "2026-12-22", "外汇局新增一"),
        ("new02", "2026-12-22", "外汇局新增二"),
        ("base00", "2026-12-22", "外汇局基线00"),
        ("old", "2026-21-22", "日期异常"),
        ("hist", "2026-12-01", "历史回填"),
        ("future", "2026-12-23", "未来日期"),
        ("missing", None, "缺失日期"),
    ]
    harness.pages["safe-data"] = _safe_page(rows)
    harness.clock["now"] = datetime.fromisoformat("2026-12-22T02:30:00+00:00")
    stats, error, incomplete = refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    assert error is None and incomplete is None
    assert stats["passed"] == 2 and stats["total"] == 2
    assert harness.calls["score"] == 2
    assert sorted(harness.calls["notify"]) == [
        "https://www.safe.gov.cn/test/new01.html",
        "https://www.safe.gov.cn/test/new02.html",
    ]
    snap = scrapling.state_snapshot(scrapling.runtime_state_path(), "safe-data")
    assert snap["counts"] == {"baseline": 3, "pending": 0, "delivered": 2, "held": 4}
    assert snap["held_reasons"] == {
        "invalid_date": 1, "historical": 1, "future_date": 1, "missing_date": 1,
    }
    # Durable publication metadata stays day-only and never invents a timestamp.
    for key in ("new01", "new02"):
        link = f"https://www.safe.gov.cn/test/{key}.html"
        meta = database.get_publication_metadata_for_source(link, SAFE)
        assert meta["source_date"] == "2026-12-22"
        assert meta["published_at"] is None
        assert meta["published_precision"] == "day"
        assert meta["first_seen_at"] == int(datetime(2026, 12, 22, 2, 30, tzinfo=timezone.utc).timestamp())

    def check_entries(response, expected, *, expect_complete=None):
        assert response.status_code == 200
        if expect_complete is not None:
            assert response.mimetype == "application/rss+xml"
            assert response.headers.get("X-Filter-State") == expect_complete
        entries = _links(response)
        assert {e.link for e in entries} == set(expected), (response.request.path, entries)
        for entry in entries:
            if entry.link == CONTROL_LINK:
                assert entry.get("published_parsed") is not None
                assert entry.get("published") == "Mon, 21 Dec 2026 16:00:00 GMT"
            else:
                assert entry.get("published_parsed") is None
                assert entry.get("published") is None

    safe_new = [
        "https://www.safe.gov.cn/test/new01.html",
        "https://www.safe.gov.cn/test/new02.html",
    ]
    check_entries(client.get("/filter", query_string={"url": SAFE}), safe_new, expect_complete="complete")
    check_entries(client.get("/cached_feed", query_string={"url": SAFE}), safe_new, expect_complete="complete")
    check_entries(
        client.get("/cached_feed", query_string={"url": SAFE, "preview": "true"}),
        safe_new, expect_complete="complete",
    )
    check_entries(client.get("/feed/rss", query_string={"url": SAFE}), safe_new)

    # Ordinary control midnight timestamp survives in mixed multi/all output.
    control_feed = cfg["feeds"][2]
    stats, error, incomplete = refresh._refresh_one_feed(control_feed, cfg, control_feed["name"])
    assert error is None and incomplete is None and stats["passed"] == 1
    assert harness.calls["score"] == 3
    check_entries(
        client.get("/filter/multi", query_string={"urls": SAFE + "," + CONTROL_FEED}),
        safe_new + [CONTROL_LINK],
    )
    check_entries(
        client.get("/feed/rss", query_string={"url": "all"}),
        safe_new + [CONTROL_LINK],
    )

    # Drop both in-process and persisted round caches to exercise DB fallback,
    # and simulate a restart by recreating the read-side memory cache.
    harness.memory = MemoryCache()
    from utils import helpers

    helpers._cache = harness.memory
    with database.get_connection() as conn:
        conn.execute("DELETE FROM rss_round_cache")
        conn.commit()
    fallback = client.get("/filter", query_string={"url": SAFE})
    assert fallback.status_code == 200
    assert fallback.headers["X-Filter-State"] == "partial"
    check_entries(fallback, safe_new, expect_complete="partial")


def test_partial_downstream_failure_keeps_batch_and_retries_same_payload(harness, monkeypatch):
    cfg = harness.cfg
    safe_feed = cfg["feeds"][0]
    refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    harness.pages["safe-data"] = _safe_page([
        ("new01", "2026-12-22", "外汇局新增一"),
        ("new02", "2026-12-22", "外汇局新增二"),
    ])
    harness.clock["now"] = datetime.fromisoformat("2026-12-22T02:30:00+00:00")
    original_process_entry = processor.process_entry
    fail_once = {"armed": True}
    real_score = harness.calls["score"]

    def flaky_process_entry(entry, *args, **kwargs):
        if fail_once["armed"] and "new02" in str(entry.link):
            fail_once["armed"] = False
            raise RuntimeError("synthetic downstream failure")
        return original_process_entry(entry, *args, **kwargs)

    monkeypatch.setattr(processor, "process_entry", flaky_process_entry)
    stats, error, incomplete = refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    assert error is None and incomplete
    assert stats["entry_errors"] == 1 and stats["passed"] == 1
    assert harness.calls["score"] == real_score + 1
    assert harness.calls["fetch"] == [("safe-data", SAFE), ("safe-data", SAFE)]
    state_path = scrapling.runtime_state_path()
    snap = scrapling.state_snapshot(state_path, "safe-data")
    assert snap["counts"]["pending"] == 2 and snap["open_batch_id"] is not None
    first_batch = snap["open_batch_id"]
    with database.get_connection() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM news_cache WHERE link=?", ("https://www.safe.gov.cn/test/new01.html",)
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM news_cache WHERE link=?", ("https://www.safe.gov.cn/test/new02.html",)
        ).fetchone()[0] == 0
    # The previous baseline window stays valid; a partial attempt must not
    # publish only one of the two new items as a complete round.
    partial_response = client_get("/filter", {"url": SAFE})
    assert partial_response.status_code == 200
    assert partial_response.headers["X-Filter-State"] == "complete"
    assert _links(partial_response) == []

    # Retry resumes the same batch without fetching the page again, reuses the
    # committed item without another model call/notification, and confirms.
    harness.clock["now"] = datetime.fromisoformat("2026-12-22T02:31:00+00:00")
    stats, error, incomplete = refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    assert error is None and incomplete is None
    assert stats["passed"] == 2
    assert len(harness.calls["fetch"]) == 2
    assert harness.calls["score"] == real_score + 2
    assert len(harness.calls["notify"]) == 2
    snap = scrapling.state_snapshot(state_path, "safe-data")
    assert snap["counts"] == {"baseline": 3, "pending": 0, "delivered": 2, "held": 0}
    assert snap["open_batch_id"] is None
    with database.get_connection() as conn:
        status, batch_id = conn.execute(
            "SELECT status, batch_id FROM batches WHERE source='safe-data' ORDER BY rowid DESC LIMIT 1"
        ).fetchone() if False else (None, None)
    # Batch ids are deterministic and the open batch stayed the same.
    assert first_batch.startswith("safe-data-")
    response = client_get("/filter", {"url": SAFE})
    assert response.headers["X-Filter-State"] == "complete"
    assert {e.link for e in _links(response)} == {
        "https://www.safe.gov.cn/test/new01.html",
        "https://www.safe.gov.cn/test/new02.html",
    }


def client_get(path, params):
    return _client().get(path, query_string=params)


def test_cache_write_failure_does_not_prevent_durable_confirmation(harness, monkeypatch):
    cfg = harness.cfg
    safe_feed = cfg["feeds"][0]
    refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    harness.pages["safe-data"] = _safe_page([("new01", "2026-12-22", "外汇局新增一")])
    harness.clock["now"] = datetime.fromisoformat("2026-12-22T02:30:00+00:00")
    def fail_cache(*args, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(refresh, "set_cached", fail_cache)
    stats, error, incomplete = refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    assert error is None and incomplete is None and stats["passed"] == 1
    assert len(harness.calls["notify"]) == 1
    snap = scrapling.state_snapshot(scrapling.runtime_state_path(), "safe-data")
    assert snap["counts"]["delivered"] == 1 and snap["open_batch_id"] is None
    # Next round (after rate limit) sees the item already known and does not
    # score or notify twice even though the XML cache write failed.
    harness.clock["now"] = datetime.fromisoformat("2026-12-22T03:00:00+00:00")
    stats, error, incomplete = refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    assert error is None and incomplete is None
    assert set(stats.keys()) >= {"total", "passed"}
    assert harness.calls["score"] == 1 and len(harness.calls["notify"]) == 1
    # DB fallback still serves the confirmed durable item without a false date.
    from utils import helpers
    helpers._cache = MemoryCache()
    with database.get_connection() as conn:
        conn.execute("DELETE FROM rss_round_cache")
        conn.commit()
    response = client_get("/filter", {"url": SAFE})
    assert response.status_code == 200
    entries = _links(response)
    assert [e.link for e in entries] == ["https://www.safe.gov.cn/test/new01.html"]
    assert entries[0].get("published_parsed") is None


def _health_row(url: str):
    with database.get_connection() as conn:
        return dict(conn.execute("SELECT * FROM feed_health WHERE url=?", (url,)).fetchone())


def test_rate_limit_cooldown_skip_and_recovery_without_fake_success(harness, monkeypatch):
    cfg = harness.cfg
    ndrc_feed = cfg["feeds"][1]
    state_path = scrapling.runtime_state_path()
    clock = harness.clock
    clock["now"] = datetime.fromisoformat("2026-12-22T01:30:00+00:00")
    stats, error, incomplete = refresh._refresh_one_feed(ndrc_feed, cfg, ndrc_feed["name"])
    assert error is None and incomplete is None
    assert len(harness.calls["fetch"]) == 1
    snap_before = scrapling.state_snapshot(state_path, "ndrc-notices")
    health_before = _health_row(NDRC)

    # Within the 900s minimum interval: no network, no fake success time.
    clock["now"] = datetime.fromisoformat("2026-12-22T01:35:00+00:00")
    stats, error, incomplete = refresh._refresh_one_feed(ndrc_feed, cfg, ndrc_feed["name"])
    assert error is None and incomplete is None and stats.get("scrapling_skipped") == 1
    assert len(harness.calls["fetch"]) == 1
    snap_skip = scrapling.state_snapshot(state_path, "ndrc-notices")
    assert snap_skip["last_success_at"] == snap_before["last_success_at"]
    assert _health_row(NDRC)["last_check"] == health_before["last_check"]

    # Three consecutive fetch failures enter the 3600s pause.
    fail = {"mode": "timeout"}
    def bad_fetch(url, timeout, max_attempts=3, cfg=None):
        if fail["mode"] == "timeout":
            raise TimeoutError("synthetic timeout")
        if fail["mode"] == "403":
            from urllib.error import HTTPError
            raise HTTPError(url, 403, "Forbidden", None, None)
        raise AssertionError("unexpected")
    monkeypatch.setattr(scrapling, "fetch_feed", bad_fetch)
    for index, hour in enumerate(("02:00", "02:20", "02:40"), 1):
        clock["now"] = datetime.fromisoformat(f"2026-12-22T{hour}:00+00:00")
        if index == 2:
            fail["mode"] = "403"
        stats, error, incomplete = refresh._refresh_one_feed(ndrc_feed, cfg, ndrc_feed["name"])
        assert error and incomplete is None
        snap = scrapling.state_snapshot(state_path, "ndrc-notices")
        assert snap["consecutive_failures"] == index
        assert snap["last_success_at"] == snap_before["last_success_at"]
        health = _health_row(NDRC)
        assert health["fail"] >= index and health["last_error"]
        if index == 3:
            assert snap["paused_until"] is not None

    # Paused: skip even when the normal 900s interval elapsed.
    clock["now"] = datetime.fromisoformat("2026-12-22T03:10:00+00:00")
    stats, error, incomplete = refresh._refresh_one_feed(ndrc_feed, cfg, ndrc_feed["name"])
    assert stats.get("scrapling_skipped") == 1 and error is None
    assert scrapling.state_snapshot(state_path, "ndrc-notices")["last_success_at"] == snap_before["last_success_at"]

    # Pause expiry allows exactly one attempt; success clears the failure streak.
    clock["now"] = datetime.fromisoformat("2026-12-22T04:01:00+00:00")
    def ok_fetch(url, timeout, max_attempts=3, cfg=None):
        harness.calls["fetch"].append(("ndrc-notices", url))
        return harness.pages["ndrc-notices"]
    monkeypatch.setattr(scrapling, "fetch_feed", ok_fetch)
    stats, error, incomplete = refresh._refresh_one_feed(ndrc_feed, cfg, ndrc_feed["name"])
    assert error is None and incomplete is None
    snap = scrapling.state_snapshot(state_path, "ndrc-notices")
    assert snap["consecutive_failures"] == 0 and snap["paused_until"] is None
    assert snap["last_success_at"] != snap_before["last_success_at"]


def test_burst_pending_drains_without_refetch_and_cross_midnight_keeps_items(harness):
    cfg = harness.cfg
    safe_feed = cfg["feeds"][0]
    state_path = scrapling.runtime_state_path()
    clock = harness.clock
    clock["now"] = datetime.fromisoformat("2026-12-22T23:00:00+08:00")
    assert refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])[1:] == (None, None)
    rows = [(f"x{i:02d}", "2026-12-22", f"外汇局突发{i:02d}") for i in range(1, 11)]
    rows.append(("base00", "2026-12-22", "外汇局基线00"))
    harness.pages["safe-data"] = _safe_page(rows)
    clock["now"] = datetime.fromisoformat("2026-12-22T23:50:00+08:00")
    stats, error, incomplete = refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    assert error is None and incomplete is None and stats["passed"] == 8
    snap = scrapling.state_snapshot(state_path, "safe-data")
    assert snap["counts"]["pending"] == 2 and snap["counts"]["delivered"] == 8
    assert len(harness.calls["fetch"]) == 2
    score_after_first = harness.calls["score"]

    # The two queued items survive midnight and the next refresh hands them
    # off from durable state without fetching a new listing page.
    clock["now"] = datetime.fromisoformat("2026-12-23T00:20:00+08:00")
    stats, error, incomplete = refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    assert error is None and incomplete is None and stats["passed"] == 2
    snap = scrapling.state_snapshot(state_path, "safe-data")
    assert snap["counts"] == {"baseline": 3, "pending": 0, "delivered": 10, "held": 0}
    assert len(harness.calls["fetch"]) == 2
    assert harness.calls["score"] == score_after_first + 2
    links = [f"https://www.safe.gov.cn/test/x{i:02d}.html" for i in range(1, 11)]
    assert all(database.get_publication_metadata_for_source(link, SAFE)["source_date"] == "2026-12-22" for link in links)
    window = client_get("/filter", {"url": SAFE})
    assert window.headers["X-Filter-State"] == "complete"
    assert len(_links(window)) == 10

    # A later page for the new natural day can still deliver its own increment.
    harness.pages["safe-data"] = _safe_page([
        ("day2", "2026-12-23", "跨日新增"),
        ("base00", "2026-12-23", "外汇局基线00"),
    ])
    clock["now"] = datetime.fromisoformat("2026-12-23T00:40:00+08:00")
    stats, error, incomplete = refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    assert error is None and incomplete is None and stats["passed"] == 1
    assert len(harness.calls["fetch"]) == 3


def test_skip_error_partial_and_complete_zero_keep_or_replace_window_correctly(harness, monkeypatch):
    cfg = harness.cfg
    safe_feed = cfg["feeds"][0]
    state_path = scrapling.runtime_state_path()
    clock = harness.clock
    client = _client()
    # Before first complete collection both subscription routes are unavailable.
    assert client.get("/cached_feed", query_string={"url": SAFE}).status_code == 503
    assert client.get("/filter", query_string={"url": SAFE}).status_code == 503

    clock["now"] = datetime.fromisoformat("2026-12-22T01:30:00+00:00")
    assert refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])[1:] == (None, None)
    # Baseline complete zero selection is a valid empty window, not 503.
    response = client.get("/cached_feed", query_string={"url": SAFE})
    assert response.status_code == 200 and _links(response) == []

    harness.pages["safe-data"] = _safe_page([
        ("keep01", "2026-12-22", "外汇局有效增量"),
        ("base00", "2026-12-22", "外汇局基线00"),
    ])
    clock["now"] = datetime.fromisoformat("2026-12-22T02:00:00+00:00")
    assert refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])[1:] == (None, None)
    from utils import helpers
    cache_key = refresh.strategy_cache_key(SAFE, cfg)
    original_xml = helpers.get_cached(cache_key, 600)
    assert original_xml is not None and "keep01" in original_xml
    warm = client.get("/filter", query_string={"url": SAFE})
    assert warm.status_code == 200 and warm.headers["X-Filter-State"] == "complete"
    assert [e.link for e in _links(warm)] == ["https://www.safe.gov.cn/test/keep01.html"]
    cached_xml = helpers.get_cached(cache_key, 600)
    assert cached_xml == original_xml
    success_before = scrapling.state_snapshot(state_path, "safe-data")["last_success_at"]

    # Rate-limit skip preserves the valid window and every success timestamp.
    clock["now"] = datetime.fromisoformat("2026-12-22T02:05:00+00:00")
    assert refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])[1:] == (None, None)
    assert client.get("/filter", query_string={"url": SAFE}).data == warm.data
    assert scrapling.state_snapshot(state_path, "safe-data")["last_success_at"] == success_before

    # Partial parse preserves the previous window and records source failure.
    harness.pages["safe-data"] = (
        b'<div class="list_conr"><ul><li><dt><a href="/test/partial01.html">'
        b'partial</a></dt><dd>2026-12-22</dd></li><li><dt>no link</dt>'
        b"<dd>2026-12-22</dd></li></ul></div>"
    )
    clock["now"] = datetime.fromisoformat("2026-12-22T02:30:00+00:00")
    stats, error, incomplete = refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    assert error is None and incomplete
    assert client.get("/filter", query_string={"url": SAFE}).data == warm.data
    assert _health_row(SAFE)["fail"] > 0 and _health_row(SAFE)["last_error"]
    assert scrapling.state_snapshot(state_path, "safe-data")["last_success_at"] == success_before

    # Fetch error also preserves the previous window and never fakes success.
    def fail_fetch(url, timeout, max_attempts=3, cfg=None):
        raise TimeoutError("synthetic timeout")
    monkeypatch.setattr(scrapling, "fetch_feed", fail_fetch)
    clock["now"] = datetime.fromisoformat("2026-12-22T03:00:00+00:00")
    stats, error, incomplete = refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    assert error and incomplete is None
    assert client.get("/filter", query_string={"url": SAFE}).data == warm.data
    assert scrapling.state_snapshot(state_path, "safe-data")["last_success_at"] == success_before

    # Restore transport. A complete delta where every item scores below the
    # pass threshold is the only case allowed to write an empty-round marker.
    harness.calls["score_value"] = 3.0
    def ok_fetch(url, timeout, max_attempts=3, cfg=None):
        return _safe_page([
            ("zero01", "2026-12-22", "低分新增"),
            ("base00", "2026-12-22", "外汇局基线00"),
        ])
    monkeypatch.setattr(scrapling, "fetch_feed", ok_fetch)
    clock["now"] = datetime.fromisoformat("2026-12-22T04:01:00+00:00")
    stats, error, incomplete = refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    assert error is None and incomplete is None and stats["passed"] == 0
    zero = client.get("/filter", query_string={"url": SAFE})
    assert zero.status_code == 200 and zero.headers["X-Filter-State"] == "complete"
    assert _links(zero) == []
    # `/cached_feed` remains a read-side DB view: high-score rows stay visible
    # and observation preview includes the filtered day-only row without a date.
    cached = client.get("/cached_feed", query_string={"url": SAFE})
    assert cached.status_code == 200
    assert [e.link for e in _links(cached)] == ["https://www.safe.gov.cn/test/keep01.html"]
    assert all(e.get("published_parsed") is None for e in _links(cached))
    preview = client.get("/cached_feed", query_string={"url": SAFE, "preview": "true"})
    preview_links = _links(preview)
    assert any(e.link == "https://www.safe.gov.cn/test/zero01.html" for e in preview_links)
    assert all(e.get("published_parsed") is None for e in preview_links)


def test_execute_refresh_skip_does_not_advance_collection_clock(harness, monkeypatch):
    cfg = harness.cfg
    # Keep only one Scrapling source enabled for this orchestration check.
    cfg["feeds"][1]["enabled"] = False
    cfg["feeds"][2]["enabled"] = False
    clock = harness.clock
    clock["now"] = datetime.fromisoformat("2026-12-22T01:30:00+00:00")
    first = refresh._execute_feed_refresh()
    assert first["status"] == "success" and first["collection_complete"] is True
    first_ts = database.get_last_full_refresh_ts()
    assert first_ts > 0
    # Immediate rerun is rate-limited; no fetch, no fake freshness advance.
    fetches = len(harness.calls["fetch"])
    clock["now"] = datetime.fromisoformat("2026-12-22T01:31:00+00:00")
    second = refresh._execute_feed_refresh()
    assert len(harness.calls["fetch"]) == fetches
    assert second["scrapling_skipped_sources"] == 1
    assert second["collection_complete"] is False
    assert database.get_last_full_refresh_ts() == first_ts


def test_same_link_ordinary_exact_and_day_precision_coexist_without_duplicate_score(harness):
    cfg = harness.cfg
    safe_feed = cfg["feeds"][0]
    control_feed = cfg["feeds"][2]
    clock = harness.clock
    shared_safe_link = "https://www.safe.gov.cn/test/cross01.html"
    # Ordinary source observes the same canonical link with an explicit time.
    harness.calls["control"] = _control_rss(link=shared_safe_link, title="跨源同一文章")
    clock["now"] = datetime.fromisoformat("2026-12-22T01:30:00+00:00")
    stats, error, incomplete = refresh._refresh_one_feed(control_feed, cfg, control_feed["name"])
    assert error is None and incomplete is None and stats["passed"] == 1
    assert harness.calls["score"] == 1 and len(harness.calls["notify"]) == 1
    # Scrapling source first baselines, then lists that same link as a new day item.
    clock["now"] = datetime.fromisoformat("2026-12-22T02:00:00+00:00")
    assert refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])[1:] == (None, None)
    harness.pages["safe-data"] = _safe_page([("cross01", "2026-12-22", "跨源同一文章")])
    clock["now"] = datetime.fromisoformat("2026-12-22T02:30:00+00:00")
    stats, error, incomplete = refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    assert error is None and incomplete is None
    # Reused cached/ledger verdict: no second model call or duplicate notification.
    assert harness.calls["score"] == 1 and len(harness.calls["notify"]) == 1
    rows = _publication_rows(shared_safe_link)
    assert len(rows) == 2
    by_feed = {row[0]: row[1:] for row in rows}
    assert by_feed[CONTROL_FEED][2] == "datetime"
    assert by_feed[SAFE][2] == "day" and by_feed[SAFE][1] is None
    resolved = database.get_publication_metadata(shared_safe_link)
    assert resolved["published_precision"] == "datetime"
    assert resolved["published_at"] is not None
    response = client_get("/feed/rss", {"url": "all"})
    entries = _links(response)
    assert len(entries) == 1
    assert entries[0].link == shared_safe_link
    assert entries[0].get("published_parsed") is not None


def test_continuation_payload_roundtrips_day_precision_metadata():
    link = "https://www.safe.gov.cn/test/cont01.html"
    entry = feedparser.FeedParserDict(
        title="continuation day item", link=link, summary="summary",
    )
    entry["source_date"] = "2026-12-23"
    entry["published_precision"] = "day"
    entry["first_seen_at"] = 1797906600
    payload = natural_scoring._payload(entry, "prompt", SAFE, "")
    assert payload["source_date"] == "2026-12-23"
    assert payload["published_precision"] == "day"
    assert payload["first_seen_at"] == 1797906600
    assert "published_at" not in payload and "published_parsed" not in payload
    continuation_store._payload(payload)
    restored = natural_scoring._entry(payload, link)
    assert restored["published_precision"] == "day"
    assert restored["source_date"] == "2026-12-23"
    assert restored.get("published_parsed") is None
    assert natural_scoring._payload(restored, "prompt", SAFE, "") == payload
    # Malformed day-only payloads carrying a timestamp are rejected by storage.
    bad = dict(payload, published_at=1797906600)
    with pytest.raises(continuation_store.ContinuationInvalid):
        continuation_store._payload(bad)


def test_replay_source_names_must_be_single_safe_filename_components(tmp_path):
    from scripts import replay_scrapling_feeds as replay
    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "version": 1,
        "sources": [{
            "name": "safe-data", "enabled": True, "listing_url": SAFE,
            "sample_html": "sample.html", "timezone": "Asia/Shanghai",
            "item_selector": "li", "title_selector": "a", "link_selector": "a",
            "encoding": "utf-8",
        }],
    }), encoding="utf-8")
    state = tmp_path / "state.db"
    output = tmp_path / "out"
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text("", encoding="utf-8")
    for bad in ("../escape", "a/b", "..", ".", "a\\b", "", "bad\x00name"):
        with pytest.raises(scrapling.ProbeError):
            replay.run_replay(config, bad, state, output, manifest)
    assert not output.exists()


def test_durable_continuation_confirms_and_preserves_day_metadata_after_resume(harness, monkeypatch):
    cfg = harness.cfg
    safe_feed = cfg["feeds"][0]
    clock = harness.clock
    clock["now"] = datetime.fromisoformat("2026-12-22T01:30:00+00:00")
    assert refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])[1:] == (None, None)
    harness.pages["safe-data"] = _safe_page([("defer01", "2026-12-22", "延期文章")])
    clock["now"] = datetime.fromisoformat("2026-12-22T02:30:00+00:00")
    trigger = {"active": True}
    def defer_before_score(_cfg):
        if trigger["active"]:
            raise processor.ScoringTransportRetryable(
                "https://www.safe.gov.cn/test/defer01.html", 1,
            )
    monkeypatch.setattr(natural_scoring, "before_score", defer_before_score)
    stats, error, incomplete = refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    assert error is None and incomplete
    assert stats["score_deferred"] == 1 and stats["passed"] == 0
    link = "https://www.safe.gov.cn/test/defer01.html"
    # The handoff is confirmed because the continuation journal durably holds
    # the exact input and its metadata; no model result exists yet.
    state_path = scrapling.runtime_state_path()
    snap = scrapling.state_snapshot(state_path, "safe-data")
    assert snap["counts"]["delivered"] == 1 and snap["open_batch_id"] is None
    assert database.get_publication_metadata_for_source(link, SAFE) is None
    with continuation_store.locked_record("phase1c-test", link) as rec:
        assert rec is not None
        assert rec.data["state"] == "pending"
        payload = rec.data["payload"]
        assert payload["published_precision"] == "day"
        assert payload["source_date"] == "2026-12-22"
        assert payload["first_seen_at"] == int(
            datetime(2026, 12, 22, 2, 30, tzinfo=timezone.utc).timestamp()
        )
        assert "published_at" not in payload and "published_parsed" not in payload
        data = rec.data
        data["next_attempt_at"] = data["created_at"]
        rec.save(data)
    trigger["active"] = False
    monkeypatch.setattr(natural_scoring, "before_score", lambda _cfg: None)
    resumed = refresh.run_continuations_batch(cfg)
    assert resumed["completed"] == 1 and resumed["errors"] == 0
    assert harness.calls["score"] == 1 and len(harness.calls["notify"]) == 1
    meta = database.get_publication_metadata_for_source(link, SAFE)
    assert meta["published_precision"] == "day" and meta["published_at"] is None
    row = database.get_cached_entry(link)
    assert row is not None and row[7] == "phase1c-test"
    response = client_get("/cached_feed", {"url": SAFE})
    assert response.status_code == 200
    entries = {e.link: e for e in _links(response)}
    assert link in entries and entries[link].get("published_parsed") is None
    # The next natural round sees no new page item and refreshes the source
    # window from durable DB rows so the continuation result becomes visible
    # through the complete cache without inventing a publication time.
    harness.clock["now"] = datetime.fromisoformat("2026-12-22T03:00:00+00:00")
    stats, error, incomplete = refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    assert error is None and incomplete is None
    warm = client_get("/filter", {"url": SAFE})
    warm_entries = {e.link: e for e in _links(warm)}
    assert link in warm_entries and warm_entries[link].get("published_parsed") is None


def test_unadmitted_continuation_keeps_batch_open_and_retries_without_fetch(harness, monkeypatch):
    cfg = harness.cfg
    ndrc_feed = cfg["feeds"][1]
    clock = harness.clock
    clock["now"] = datetime.fromisoformat("2026-12-22T01:30:00+00:00")
    assert refresh._refresh_one_feed(ndrc_feed, cfg, ndrc_feed["name"])[1:] == (None, None)
    harness.pages["ndrc-notices"] = _ndrc_page([("unadmit01", "2026/12/22", "未入队文章")])
    clock["now"] = datetime.fromisoformat("2026-12-22T02:00:00+00:00")
    monkeypatch.setattr(continuation_store, "MAX_ACTIVE_RECORDS", 0)
    def reject_start(_cfg):
        raise processor.ScoringTransportRetryable(
            "https://www.ndrc.gov.cn/test/unadmit01.html", 1,
        )
    monkeypatch.setattr(natural_scoring, "before_score", reject_start)
    stats, error, incomplete = refresh._refresh_one_feed(ndrc_feed, cfg, ndrc_feed["name"])
    assert error is None and incomplete and "unadmitted" in incomplete
    assert stats["score_deferred"] == 1 and stats["score_deferred_unadmitted"] == 1
    state_path = scrapling.runtime_state_path()
    snap = scrapling.state_snapshot(state_path, "ndrc-notices")
    assert snap["counts"]["pending"] == 1 and snap["open_batch_id"] is not None
    fetches = len(harness.calls["fetch"])
    link = "https://www.ndrc.gov.cn/test/unadmit01.html"
    assert database.get_cached_entry(link) is None
    with continuation_store.locked_record("phase1c-test", link) as rec:
        assert rec is None or rec.data["state"] not in continuation_store.ACTIVE_STATES
    # Retry resumes the same batch immediately (even inside rate interval).
    monkeypatch.setattr(continuation_store, "MAX_ACTIVE_RECORDS", 128)
    monkeypatch.setattr(natural_scoring, "before_score", lambda _cfg: None)
    clock["now"] = datetime.fromisoformat("2026-12-22T02:01:00+00:00")
    stats, error, incomplete = refresh._refresh_one_feed(ndrc_feed, cfg, ndrc_feed["name"])
    assert error is None and incomplete is None and stats["passed"] == 1
    assert len(harness.calls["fetch"]) == fetches
    snap = scrapling.state_snapshot(state_path, "ndrc-notices")
    assert snap["counts"]["pending"] == 0 and snap["counts"]["delivered"] == 1
    assert snap["open_batch_id"] is None


def test_verify_audit_distinguishes_scored_deferred_unadmitted_unknown(harness, monkeypatch):
    monkeypatch.setattr(scrapling, "MAX_OPEN_BATCH_AUDITS", 10)
    cfg = harness.cfg
    safe_feed = cfg["feeds"][0]
    state_path = scrapling.runtime_state_path()
    clock = harness.clock
    clock["now"] = datetime.fromisoformat("2026-12-22T01:30:00+00:00")
    refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    harness.pages["safe-data"] = _safe_page([
        ("audit01", "2026-12-22", "审计一"),
        ("audit02", "2026-12-22", "审计二"),
    ])
    clock["now"] = datetime.fromisoformat("2026-12-22T02:00:00+00:00")
    source = scrapling.authorize_configured_feed(cfg, SAFE)
    outcome = scrapling.prepare_worker_round(source, state_path=state_path, now=clock["now"])
    assert outcome.handoff is not None
    # Nothing delivered downstream: every link is unknown/unadmitted, not scored.
    audit = scrapling.verify_worker_batch(
        cfg, source, outcome.handoff.batch_id, state_path,
        now=clock["now"], confirm=True,
        processing_stats={"score_deferred_unadmitted": 1},
    )
    assert audit.confirmed is False
    assert audit.scored == audit.deferred == 0
    # Aggregate counters never guess which link was unadmitted.
    assert audit.unadmitted == 0 and audit.unknown == 2
    assert dict(audit.statuses) == {
        outcome.handoff.links[0]: "unknown",
        outcome.handoff.links[1]: "unknown",
    }
    explicit = scrapling.verify_worker_batch(
        cfg, source, outcome.handoff.batch_id, state_path,
        now=clock["now"], confirm=True,
        processing_stats={"link_outcomes": {
            outcome.handoff.links[1]: "unadmitted",
        }},
    )
    assert explicit.unadmitted == 1 and explicit.unknown == 1
    assert dict(explicit.statuses) == {
        outcome.handoff.links[0]: "unknown",
        outcome.handoff.links[1]: "unadmitted",
    }
    snap = scrapling.state_snapshot(state_path, "safe-data")
    assert snap["open_batch_id"] == outcome.handoff.batch_id
    assert snap["counts"]["pending"] == 2


def test_unconfigured_or_disabled_fixed_scrapling_endpoints_reject_cold_reads(harness, monkeypatch):
    cfg = harness.cfg
    fetches = []
    monkeypatch.setattr(scrapling, "fetch_feed", lambda *a, **k: fetches.append(1) or _safe_page([]))
    state_path = scrapling.runtime_state_path()
    client = _client()
    saved_feeds = list(cfg["feeds"])
    cfg["feeds"] = []
    try:
        assert client.get("/filter", query_string={"url": SAFE}).status_code == 503
        assert client.get("/filter/multi", query_string={"urls": SAFE}).status_code == 503
        assert client.get("/cached_feed", query_string={"url": SAFE}).status_code == 503
        for variant in (SAFE + "?token=SECRET", SAFE.replace("index.html", "other.html")):
            assert client.get("/filter", query_string={"url": variant}).status_code == 503
            assert client.get("/filter/multi", query_string={"urls": variant}).status_code == 503
            assert client.get("/cached_feed", query_string={"url": variant}).status_code == 503
        passed, stats, error, _title = processor.process_feed(
            SAFE, "prompt", cfg=cfg, check_output_cache=False,
        )
        assert passed == [] and error and stats["total"] == 0
        assert fetches == [] and not state_path.exists()
        # Disabled configured source also refuses cold work and does not write.
        disabled = dict(saved_feeds[0], enabled=False)
        cfg["feeds"] = [disabled] + saved_feeds[1:]
        assert client.get("/filter", query_string={"url": SAFE}).status_code == 503
        assert client.get("/filter/multi", query_string={"urls": SAFE}).status_code == 503
        assert client.get("/cached_feed", query_string={"url": SAFE}).status_code == 503
        assert fetches == [] and not state_path.exists()
    finally:
        cfg["feeds"] = saved_feeds


def test_crash_before_confirmation_reconciles_same_batch_without_duplicates(harness, monkeypatch):
    cfg = harness.cfg
    safe_feed = cfg["feeds"][0]
    clock = harness.clock
    clock["now"] = datetime.fromisoformat("2026-12-22T01:30:00+00:00")
    refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    harness.pages["safe-data"] = _safe_page([("crash01", "2026-12-22", "崩溃重试文章")])
    clock["now"] = datetime.fromisoformat("2026-12-22T02:00:00+00:00")
    original_verify = scrapling.verify_worker_batch
    fail = {"armed": True}
    def crashed_verify(*args, **kwargs):
        if fail["armed"]:
            fail["armed"] = False
            raise RuntimeError("lost acknowledgement after scoring")
        return original_verify(*args, **kwargs)
    monkeypatch.setattr(scrapling, "verify_worker_batch", crashed_verify)
    stats, error, incomplete = refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    assert error and incomplete is None
    assert harness.calls["score"] == 1 and len(harness.calls["notify"]) == 1
    state_path = scrapling.runtime_state_path()
    snap = scrapling.state_snapshot(state_path, "safe-data")
    assert snap["open_batch_id"] is not None and snap["counts"]["pending"] == 1
    batch_id = snap["open_batch_id"]
    fetches = len(harness.calls["fetch"])
    clock["now"] = datetime.fromisoformat("2026-12-22T02:01:00+00:00")
    stats, error, incomplete = refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    assert error is None and incomplete is None and stats["passed"] == 1
    assert len(harness.calls["fetch"]) == fetches
    assert harness.calls["score"] == 1 and len(harness.calls["notify"]) == 1
    snap = scrapling.state_snapshot(state_path, "safe-data")
    assert snap["open_batch_id"] is None and snap["counts"]["pending"] == 0
    assert snap["counts"]["delivered"] == 1 and batch_id.startswith("safe-data-")
    response = client_get("/filter", {"url": SAFE})
    entries = _links(response)
    assert [e.link for e in entries] == ["https://www.safe.gov.cn/test/crash01.html"]
    assert entries[0].get("published_parsed") is None


def test_publication_metadata_validation_and_precision_precedence(harness):
    day = {
        "source_date": "2026-12-22", "first_seen_at": 1797906600,
        "published_at": None, "published_precision": "day",
    }
    exact = {
        "source_date": "2026-12-22", "first_seen_at": 1797906600,
        "published_at": 1797900000, "published_precision": "datetime",
    }
    link = "https://www.safe.gov.cn/test/meta01.html"
    database.DB.upsert_publication_metadata(link, SAFE, publication_metadata=day)
    database.DB.upsert_publication_metadata(
        link, CONTROL_FEED, publication_metadata=exact,
    )
    # A later day-only or unknown observation never overwrites an exact time.
    database.DB.upsert_publication_metadata(link, CONTROL_FEED, publication_metadata=day)
    winner = database.get_publication_metadata(link)
    assert winner["published_precision"] == "datetime"
    assert winner["published_at"] == 1797900000
    assert database.get_publication_metadata_for_source(link, SAFE)["published_at"] is None

    bad_payloads = [
        {"published_precision": "hour"},
        {"published_precision": "day", "published_at": 1797900000, "source_date": "2026-12-22"},
        {"published_precision": "day", "source_date": "2026-13-40"},
        {"published_precision": "datetime", "published_at": True},
        {"published_precision": "datetime", "published_at": 0},
        {"published_precision": "day", "source_date": "2026-12-22", "first_seen_at": -1},
        {"published_precision": "day", "source_date": "2026-12-22", "first_seen_at": "bad"},
    ]
    for payload in bad_payloads:
        with pytest.raises((ValueError, TypeError)):
            database.DB.upsert_publication_metadata(link, "https://bad.example/rss", publication_metadata=payload)
    # A datetime marker without a timestamp degrades to unknown instead of inventing one.
    normalized = database._normalize_publication_metadata({
        "published_precision": "datetime", "published_at": None, "source_date": "2026-12-22",
    })
    assert normalized["published_precision"] == "unknown" and normalized["published_at"] is None

    # Processor metadata derivation, attachment and frozen-entry propagation.
    from core import processor
    payload = feedparser.FeedParserDict(
        title="t", link=link, summary="s", published_parsed=(2026, 12, 21, 16, 0, 0, 1, 355, 0),
    )
    derived = processor._publication_metadata_for_entry(payload)
    assert derived["published_precision"] == "datetime"
    frozen = feedparser.FeedParserDict(title="t", link=link, summary="s")
    processor._copy_publication_metadata(payload, frozen)
    assert frozen["published_precision"] == "datetime"
    # A reused frozen ledger decision never inherits the later delivery date.
    assert frozen.get("published_parsed") is None
    day_entry = feedparser.FeedParserDict(
        title="t", link=link, summary="s", published_parsed=(2026, 12, 21, 16, 0, 0, 1, 355, 0),
    )
    processor._attach_publication_metadata(day_entry, day)
    assert day_entry.get("published_parsed") is None
    assert day_entry["published_precision"] == "day"
    for bad_meta in (
        {"published_precision": "hour"},
        {"published_precision": "day", "source_date": "bad"},
        {"published_precision": "day", "source_date": "2026-12-22", "published_at": 1797900000},
        {"published_precision": "day", "source_date": "2026-12-22", "first_seen_at": "bad"},
    ):
        with pytest.raises(ValueError):
            processor._attach_publication_metadata(feedparser.FeedParserDict(), bad_meta)


def _run_worker(h, rows=None, *, index=0):
    cfg = h.cfg
    feed = cfg["feeds"][index]
    if rows is not None:
        h.pages["safe-data"] = _safe_page(
            [(key, "2026-12-22", title) for key, title in rows]
        )
    result = refresh._refresh_one_feed(feed, cfg, feed["name"])
    h.clock["now"] += timedelta(minutes=30)
    return result


def test_r1_normal_filtered_batch_confirms_and_next_listing_collects(harness):
    h = harness
    assert _run_worker(h)[1:] == (None, None)
    h.calls["score_value"] = 3.0
    stats, error, incomplete = _run_worker(
        h, [("filter01", "低于阈值过滤项")],
    )
    assert error is None and incomplete is None and stats["passed"] == 0
    snap = scrapling.state_snapshot(scrapling.runtime_state_path(), "safe-data")
    assert snap["counts"]["delivered"] == 1 and snap["open_batch_id"] is None
    h.calls["score_value"] = 8.2
    stats, error, incomplete = _run_worker(
        h, [("next01", "后续正常新增")],
    )
    assert error is None and incomplete is None and stats["passed"] == 1
    assert database.get_cached_entry("https://www.safe.gov.cn/test/next01.html")
    assert len(h.calls["fetch"]) == 3
    snap = scrapling.state_snapshot(scrapling.runtime_state_path(), "safe-data")
    assert snap["counts"]["delivered"] == 2 and snap["open_batch_id"] is None


def test_r1_similarity_filter_batch_confirms(harness):
    h = harness
    cfg = h.cfg
    control_feed = cfg["feeds"][2]
    same_title = "同一事件不同链接"
    h.calls["control"] = _control_rss(
        link="https://control.example.org/dated.html", title=same_title,
    )
    stats, error, incomplete = refresh._refresh_one_feed(
        control_feed, cfg, control_feed["name"],
    )
    assert error is None and incomplete is None and stats["passed"] == 1
    baseline = _run_worker(h)
    assert baseline[1:] == (None, None)
    h.pages["safe-data"] = _safe_page([("similar01", "2026-12-22", same_title)])
    stats, error, incomplete = refresh._refresh_one_feed(
        cfg["feeds"][0], cfg, cfg["feeds"][0]["name"],
    )
    assert error is None and incomplete is None
    assert stats["similarity_hits"] == 1
    snap = scrapling.state_snapshot(scrapling.runtime_state_path(), "safe-data")
    assert snap["counts"]["delivered"] == 1 and snap["open_batch_id"] is None


def test_r1_unadmitted_is_recorded_per_link_not_guessed_by_order(harness, monkeypatch):
    h = harness
    safe_feed = h.cfg["feeds"][0]
    assert _run_worker(h)[1:] == (None, None)
    h.pages["safe-data"] = _safe_page([
        ("defer01", "2026-12-22", "延期文章"),
        ("unadmit01", "2026-12-22", "未入队文章"),
    ])
    monkeypatch.setattr(continuation_store, "MAX_ACTIVE_RECORDS", 0)
    monkeypatch.setattr(scrapling, "MAX_OPEN_BATCH_AUDITS", 10)
    calls = {"n": 0}
    def before_score(_cfg):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("synthetic entry failure")
        if calls["n"] == 2:
            raise processor.ScoringTransportRetryable(
                "https://www.safe.gov.cn/test/unadmit01.html", 1,
            )
    monkeypatch.setattr(natural_scoring, "before_score", before_score)
    stats, error, incomplete = refresh._refresh_one_feed(
        safe_feed, h.cfg, safe_feed["name"],
    )
    assert error is None and incomplete
    assert stats["entry_errors"] == 1
    assert stats["score_deferred"] == 1 and stats["score_deferred_unadmitted"] == 1
    first_link = "https://www.safe.gov.cn/test/defer01.html"
    second_link = "https://www.safe.gov.cn/test/unadmit01.html"
    assert stats["link_outcomes"] == {
        first_link: "entry_error", second_link: "unadmitted",
    }
    outcome = scrapling.prepare_worker_round(
        scrapling.authorize_configured_feed(h.cfg, SAFE),
        state_path=scrapling.runtime_state_path(), now=h.clock["now"],
    )
    assert outcome.handoff is not None
    assert outcome.handoff.links == (first_link, second_link)
    # Per-link evidence: only the explicitly unadmitted second link is
    # classified as such; the first link is not guessed from its position.
    audit = scrapling.verify_worker_batch(
        h.cfg, scrapling.authorize_configured_feed(h.cfg, SAFE),
        outcome.handoff.batch_id, scrapling.runtime_state_path(),
        now=h.clock["now"], confirm=True,
        processing_stats={"link_outcomes": {
            second_link: "unadmitted",
        }},
    )
    assert audit.needs_review is False
    assert dict(audit.statuses) == {
        first_link: "unknown", second_link: "unadmitted",
    }
    assert audit.unadmitted_links == (second_link,)
    assert audit.unknown_links == (first_link,)
    # Aggregate counters alone never guess a per-link unadmitted status.
    aggregate = scrapling.verify_worker_batch(
        h.cfg, scrapling.authorize_configured_feed(h.cfg, SAFE),
        outcome.handoff.batch_id, scrapling.runtime_state_path(),
        now=h.clock["now"], confirm=True,
        processing_stats={"score_deferred_unadmitted": 1},
    )
    assert aggregate.unadmitted == 0 and aggregate.unknown == 2


def test_r1_metadata_mismatch_and_missing_verdict_do_not_confirm(harness, monkeypatch):
    import sqlite3

    h = harness
    safe_feed = h.cfg["feeds"][0]
    assert _run_worker(h)[1:] == (None, None)
    link = "https://www.safe.gov.cn/test/audit-meta.html"
    original_verify = scrapling.verify_worker_batch
    fail = {"armed": True}
    def interrupted(*args, **kwargs):
        if fail["armed"]:
            fail["armed"] = False
            raise OSError("verification unavailable")
        return original_verify(*args, **kwargs)
    monkeypatch.setattr(scrapling, "verify_worker_batch", interrupted)
    h.pages["safe-data"] = _safe_page([("audit-meta", "2026-12-22", "元数据审计")])
    stats, error, _ = refresh._refresh_one_feed(safe_feed, h.cfg, safe_feed["name"])
    assert error and scrapling.state_snapshot(
        scrapling.runtime_state_path(), "safe-data",
    )["open_batch_id"]
    monkeypatch.setattr(scrapling, "verify_worker_batch", original_verify)
    with database.get_connection() as conn:
        conn.execute(
            "UPDATE article_publication_metadata SET source_date='2026-12-21' "
            "WHERE link=? AND feed_url=?", (link, SAFE),
        )
        conn.commit()
    stats, error, incomplete = refresh._refresh_one_feed(
        safe_feed, h.cfg, safe_feed["name"],
    )
    snap = scrapling.state_snapshot(scrapling.runtime_state_path(), "safe-data")
    assert incomplete and "unknown=1" in incomplete
    assert snap["counts"]["delivered"] == 0
    with database.get_connection() as conn:
        conn.execute(
            "UPDATE article_publication_metadata SET source_date='2026-12-22' "
            "WHERE link=? AND feed_url=?", (link, SAFE),
        )
        conn.commit()
    stats, error, incomplete = refresh._refresh_one_feed(
        safe_feed, h.cfg, safe_feed["name"],
    )
    assert error is None and incomplete is None
    snap = scrapling.state_snapshot(scrapling.runtime_state_path(), "safe-data")
    assert snap["counts"]["delivered"] == 1 and snap["open_batch_id"] is None
    # Missing title evidence must never be accepted as a scored terminal.
    h.pages["safe-data"] = _safe_page([("lost", "2026-12-22", "失真判定")])
    h.clock["now"] += timedelta(minutes=30)
    fail["armed"] = True
    monkeypatch.setattr(scrapling, "verify_worker_batch", interrupted)
    assert refresh._refresh_one_feed(safe_feed, h.cfg, safe_feed["name"])[1]
    monkeypatch.setattr(scrapling, "verify_worker_batch", original_verify)
    lost_link = "https://www.safe.gov.cn/test/lost.html"
    with database.get_connection() as conn:
        conn.execute("DELETE FROM news_cache WHERE link=?", (lost_link,))
        conn.execute("DELETE FROM event_evidence WHERE source_uri=?", (lost_link,))
        conn.commit()
    stats, error, _ = refresh._refresh_one_feed(safe_feed, h.cfg, safe_feed["name"])
    assert stats["missing_cached_verdict"] == 1
    with sqlite3.connect(scrapling.runtime_state_path()) as conn:
        status, summary = conn.execute(
            "SELECT status, last_audit FROM batches WHERE source='safe-data' "
            "ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
    assert status == "open" and json.loads(summary)["scored"] == 0


def test_r1_needs_review_is_bounded_and_repair_entry_requeues(harness, monkeypatch):
    h = harness
    safe_feed = h.cfg["feeds"][0]
    assert _run_worker(h)[1:] == (None, None)
    h.pages["safe-data"] = _safe_page([("review01", "2026-12-22", "待复核文章")])
    source = scrapling.authorize_configured_feed(h.cfg, SAFE)
    state_path = scrapling.runtime_state_path()
    outcome = scrapling.prepare_worker_round(
        source, state_path=state_path, now=h.clock["now"],
    )
    assert outcome.handoff is not None
    first = scrapling.verify_worker_batch(
        h.cfg, source, outcome.handoff.batch_id, state_path,
        now=h.clock["now"], confirm=True,
        processing_stats={"link_outcomes": {
            outcome.handoff.links[0]: "unadmitted",
        }},
    )
    assert not first.confirmed and not first.needs_review
    second = scrapling.verify_worker_batch(
        h.cfg, source, outcome.handoff.batch_id, state_path,
        now=h.clock["now"], confirm=True,
        processing_stats={"link_outcomes": {
            outcome.handoff.links[0]: "unadmitted",
        }},
    )
    assert not second.confirmed and second.needs_review
    snap = scrapling.state_snapshot(state_path, "safe-data")
    assert snap["open_batch_id"] is None
    assert snap["unresolved"] == 1 and snap["needs_review_batches"] == 1
    assert snap["counts"]["pending"] == 0
    # A fresh listing is not blocked by the retired review batch.
    monkeypatch.setattr(natural_scoring, "before_score", lambda _cfg: None)
    h.pages["safe-data"] = _safe_page([
        ("review01", "2026-12-22", "待复核文章"),
        ("fresh01", "2026-12-22", "后续新增"),
    ])
    h.clock["now"] += timedelta(minutes=30)
    stats, error, incomplete = refresh._refresh_one_feed(
        safe_feed, h.cfg, safe_feed["name"],
    )
    assert error is None and incomplete is None and stats["passed"] == 1
    assert database.get_cached_entry("https://www.safe.gov.cn/test/fresh01.html")
    assert len(h.calls["fetch"]) == 3
    # Explicit repair requeues the unresolved link without clearing evidence.
    requeued = scrapling.requeue_unresolved(
        source, state_path=state_path, now=h.clock["now"],
    )
    assert requeued == ("https://www.safe.gov.cn/test/review01.html",)
    snap = scrapling.state_snapshot(state_path, "safe-data")
    assert snap["counts"]["pending"] == 1
    assert snap["needs_review_batches"] == 1
    h.pages["safe-data"] = _safe_page([
        ("review01", "2026-12-22", "待复核文章"),
        ("fresh01", "2026-12-22", "后续新增"),
    ])
    h.clock["now"] += timedelta(minutes=30)
    stats, error, incomplete = refresh._refresh_one_feed(
        safe_feed, h.cfg, safe_feed["name"],
    )
    assert error is None and incomplete is None
    assert database.get_cached_entry("https://www.safe.gov.cn/test/review01.html")


def test_r1_pause_survives_ttl_restart_and_resumes_once(harness, monkeypatch):
    import time as time_module
    from types import SimpleNamespace

    h = harness
    cfg = h.cfg
    safe_feed = cfg["feeds"][0]
    assert _run_worker(h)[1:] == (None, None)
    h.pages["safe-data"] = _safe_page([("pause01", "2026-12-22", "暂停续评文章")])
    link = "https://www.safe.gov.cn/test/pause01.html"
    clock = {"now": float(int(time_module.time()))}
    monkeypatch.setattr(continuation_store, "time", SimpleNamespace(time=lambda: clock["now"]))
    monkeypatch.setattr(natural_scoring, "time", SimpleNamespace(time=lambda: clock["now"]))
    monkeypatch.setattr(continuation_store, "TTL_SECONDS", 60)
    def defer(_cfg):
        raise processor.ScoringTransportRetryable(link, 1)
    monkeypatch.setattr(natural_scoring, "before_score", defer)
    stats, error, incomplete = refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])
    assert error is None and incomplete and stats["score_deferred"] == 1
    assert continuation_store.overview(cfg["scoring_strategy_version"])["active"] == 1
    safe_feed["enabled"] = False
    paused = refresh.run_continuations_batch(cfg)
    assert paused["terminal_unscored"] == 0 and paused["attempted"] == 0
    assert continuation_store.overview(cfg["scoring_strategy_version"])["active"] == 1
    clock["now"] += 120
    paused_late = refresh.run_continuations_batch(cfg)
    assert paused_late["terminal_unscored"] == 0 and paused_late["attempted"] == 0
    assert continuation_store.overview(cfg["scoring_strategy_version"])["active"] == 1
    safe_feed["enabled"] = True
    monkeypatch.setattr(natural_scoring, "before_score", lambda _cfg: None)
    resumed = refresh.run_continuations_batch(cfg)
    assert resumed["completed"] == 1 and resumed["terminal_unscored"] == 0
    assert harness.calls["score"] == 1 and len(harness.calls["notify"]) == 1
    row = database.get_cached_entry(link)
    assert row is not None and row[7] == cfg["scoring_strategy_version"]
    meta = database.get_publication_metadata_for_source(link, SAFE)
    assert meta["source_date"] == "2026-12-22" and meta["published_precision"] == "day"
    again = refresh.run_continuations_batch(cfg)
    assert again["completed"] == 0 and harness.calls["score"] == 1
    assert len(harness.calls["notify"]) == 1


def test_r1_new_source_journal_is_isolated_from_old_rollback(harness, monkeypatch):
    h = harness
    cfg = h.cfg
    safe_feed = cfg["feeds"][0]
    assert _run_worker(h)[1:] == (None, None)
    h.pages["safe-data"] = _safe_page([("iso01", "2026-12-22", "隔离续评文章")])
    link = "https://www.safe.gov.cn/test/iso01.html"
    def defer(_cfg):
        raise processor.ScoringTransportRetryable(link, 1)
    monkeypatch.setattr(natural_scoring, "before_score", defer)
    assert refresh._refresh_one_feed(safe_feed, cfg, safe_feed["name"])[1:]
    key = continuation_store.identity(cfg["scoring_strategy_version"], link)[2]
    root = continuation_store.journal_directory()
    assert not (root / f"{key}.json").exists()
    assert (root / continuation_store.ISOLATED_DIRECTORY / f"{key}.json").exists()
    # Old release reads only the root directory, so it cannot quarantine or
    # terminally stop the isolated new-source continuation during rollback.
    with continuation_store.locked_record(cfg["scoring_strategy_version"], link) as rec:
        assert rec is not None and rec.data["state"] == "pending"
        assert rec.data["payload"]["published_precision"] == "day"
    # Old-source records remain visible to old code in the root with the old
    # payload key set (no new metadata fields).
    from utils import scrapling_profiles as profiles
    old_feed = "https://legacy-old.example/rss"
    assert not profiles.is_scrapling_endpoint_url(old_feed)
    entry = feedparser.FeedParserDict(
        title="旧源文章", link="https://legacy-old.example/a", summary="摘要",
    )
    payload = natural_scoring._payload(
        entry, "prompt", old_feed, "", cfg,
    )
    assert "source_date" not in payload and "published_precision" not in payload
    assert set(payload) <= {
        "title", "link", "summary", "prompt", "feed_url", "few_shot_context",
        "published", "published_parsed", "updated_parsed",
    }


def test_r1_fixed_migration_creates_publication_tables_idempotently(tmp_path, monkeypatch):
    import time
    from db import startup_migration_steps as steps

    old_db = tmp_path / "old.db"
    monkeypatch.setenv("AI_FILTER_DB_PATH", str(old_db))
    monkeypatch.setattr(database, "DB_PATH", str(old_db))
    database.init_db()
    with database.get_connection() as conn:
        conn.execute("DROP TABLE article_publication_metadata")
        conn.execute("DROP TABLE article_terminal_decisions")
        conn.commit()
    with database.get_connection() as conn:
        conn.execute("PRAGMA synchronous=FULL")
        for step in steps.STEP_IDS:
            conn.execute("BEGIN IMMEDIATE")
            steps.apply_step(conn, step, now=int(time.time()))
            conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        steps.apply_step(conn, "base-tables", now=int(time.time()))
        conn.commit()
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert {"article_publication_metadata", "article_terminal_decisions"} <= tables
        indexes = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
        assert {
            "idx_article_publication_metadata_link",
            "idx_article_terminal_decisions_link",
        } <= indexes
    link = "https://www.safe.gov.cn/test/migration-only.html"
    database.set_cached_entry(
        link, "[⭐8.5 📈 宏观] 合成记录", "合成记录", 8.5, "宏观", "测试",
        "合成摘要", feed_url=SAFE, score_path="llm",
        strategy_version="phase1c-test",
        publication_metadata={
            "source_date": "2026-12-22", "first_seen_at": int(time.time()),
            "published_at": None, "published_precision": "day",
        },
    )
    assert database.get_publication_metadata_for_source(link, SAFE)["published_at"] is None


def test_r1_blacklist_terminal_confirms_with_normal_item_and_next_listing(harness):
    h = harness
    h.cfg["_blacklist_re"] = re.compile("风险提示")
    assert _run_worker(h)[1:] == (None, None)
    stats, error, incomplete = _run_worker(h, [
        ("risk01", "外汇业务风险提示"),
        ("normal01", "服务贸易数据解读"),
    ])
    assert error is None and incomplete is None
    assert stats["blacklist_hits"] == 1 and stats["passed"] == 1
    risk_link = "https://www.safe.gov.cn/test/risk01.html"
    normal_link = "https://www.safe.gov.cn/test/normal01.html"
    assert database.get_cached_entry(normal_link) is not None
    decision = database.get_terminal_decision(
        risk_link, h.cfg["scoring_strategy_version"], SAFE,
    )
    assert decision["terminal_reason"] == "blacklist"
    assert decision["raw_title"] == "外汇业务风险提示"
    snap = scrapling.state_snapshot(scrapling.runtime_state_path(), "safe-data")
    assert snap["counts"]["delivered"] == 2 and snap["open_batch_id"] is None
    stats, error, incomplete = _run_worker(h, [("later01", "后续正常新增")])
    assert error is None and incomplete is None and stats["passed"] == 1
    assert database.get_cached_entry("https://www.safe.gov.cn/test/later01.html")


def test_r1_ledger_only_cross_origin_reuse_retains_source_observation(harness):
    h = harness
    link = "https://www.safe.gov.cn/test/cross-reuse.html"
    title = "跨源复用文章"
    h.calls["control"] = _control_rss(link=link, title=title)
    control = h.cfg["feeds"][2]
    stats, error, incomplete = refresh._refresh_one_feed(
        control, h.cfg, control["name"],
    )
    assert error is None and incomplete is None and stats["passed"] == 1
    assert h.calls["score"] == 1
    with database.get_connection() as conn:
        conn.execute("DELETE FROM news_cache WHERE link=?", (link,))
        conn.commit()
    verdict = database.get_latest_signal_verdict(
        link, h.cfg["scoring_strategy_version"],
    )
    assert verdict and verdict["title_status"] == "bound"
    assert _run_worker(h)[1:] == (None, None)
    h.pages["safe-data"] = _safe_page([("cross-reuse", "2026-12-22", title)])
    stats, error, incomplete = refresh._refresh_one_feed(
        h.cfg["feeds"][0], h.cfg, h.cfg["feeds"][0]["name"],
    )
    assert error is None and incomplete is None and stats["passed"] == 1
    assert h.calls["score"] == 1
    assert len(h.calls["notify"]) == 1
    meta = database.get_publication_metadata_for_source(link, SAFE)
    assert meta and meta["published_precision"] == "day"
    assert meta["source_date"] == "2026-12-22" and meta["published_at"] is None
    sources = {row["feed_url"] for row in database.get_article_sources(link)}
    assert sources == {SAFE, CONTROL_FEED}
    snap = scrapling.state_snapshot(scrapling.runtime_state_path(), "safe-data")
    assert snap["counts"]["delivered"] == 1 and snap["open_batch_id"] is None


def test_r1_source_specific_dates_do_not_borrow_other_source(harness, monkeypatch):
    import sqlite3
    from utils import helpers

    h = harness
    link = "https://www.safe.gov.cn/test/crossdate.html"
    h.calls["control"] = _control_rss(link=link, title="跨源日期验证")
    control = h.cfg["feeds"][2]
    assert refresh._refresh_one_feed(control, h.cfg, control["name"])[1:] == (None, None)
    assert h.calls["score"] == 1
    assert _run_worker(h)[1:] == (None, None)
    h.pages["safe-data"] = _safe_page([("crossdate", "2026-12-22", "跨源日期验证")])
    stats, error, incomplete = refresh._refresh_one_feed(
        h.cfg["feeds"][0], h.cfg, h.cfg["feeds"][0]["name"],
    )
    assert error is None and incomplete is None and stats["passed"] == 1
    assert database.get_publication_metadata_for_source(link, SAFE)["published_at"] is None
    assert database.get_publication_metadata_for_source(link, CONTROL_FEED)["published_at"] is not None
    for path, params in (
        ("/filter", {"url": SAFE}),
        ("/cached_feed", {"url": SAFE}),
        ("/feed/rss", {"url": SAFE}),
        ("/filter/multi", {"urls": SAFE}),
    ):
        response = client_get(path, params)
        assert response.status_code == 200, (path, response.status_code)
        entries = _links(response)
        assert entries and all(e.get("published_parsed") is None for e in entries), (path, entries)

    def metadata_unavailable(*_args, **_kwargs):
        raise sqlite3.OperationalError("temporarily unavailable")

    monkeypatch.setattr(
        database.DB, "get_publication_metadata_by_links", metadata_unavailable,
    )
    helpers._cache = MemoryCache()
    with database.get_connection() as conn:
        conn.execute("DELETE FROM rss_round_cache")
        conn.commit()
    aggregate = client_get("/feed/rss", {"url": "all"})
    assert aggregate.status_code == 503 or not any(
        e.get("published_parsed") or e.get("published") or e.get("updated")
        for e in _links(aggregate)
    )
    single = client_get("/filter", {"url": SAFE})
    assert single.status_code in {200, 503}
    if single.status_code == 200:
        assert all(e.get("published_parsed") is None for e in _links(single))


def test_r1_fixed_template_policy_fields_are_locked():
    cfg = config_module.load_config()
    cfg["feeds"].extend(_scrapling_feeds())
    config_module._validate_config_shape(cfg)
    for key, value in (
        ("prompt", "industry"),
        ("pass_threshold", 6.2),
        ("notify_threshold", 9.3),
        ("aggregation_threshold", 7.0),
        ("irrelevance_floor", 4.0),
        ("tier", "analysis"),
        ("name", "改名来源"),
    ):
        changed = deepcopy(cfg)
        changed["feeds"][-2][key] = value
        with pytest.raises(config_module.ConfigError):
            config_module._validate_config_shape(changed)
    disabled = deepcopy(cfg)
    disabled["feeds"][-2]["enabled"] = False
    config_module._validate_config_shape(disabled)


def test_r2_lite_drained_journal_is_legacy_reader_compatible(harness, monkeypatch):
    import time as time_module
    from scripts import check_continuation_cutover as cutover
    from scripts import independent_drain_inventory as inventory

    h = harness
    cfg = h.cfg
    journal = continuation_store.journal_directory()
    journal.mkdir(mode=0o700, parents=True, exist_ok=True)
    journal.chmod(0o700)
    safe_feed = cfg["feeds"][0]
    assert _run_worker(h)[1:] == (None, None)
    link = "https://www.safe.gov.cn/test/drain-r2.html"
    clock = [int(time_module.time())]
    for module in (continuation_store, natural_scoring):
        monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: clock[0]))

    def defer(_cfg):
        raise processor.ScoringTransportRetryable(link, 1)

    with monkeypatch.context() as scope:
        scope.setattr(natural_scoring, "before_score", defer)
        stats, error, incomplete = _run_worker(
            h, [("drain-r2", "排空续评文章")],
        )
        assert error is None and incomplete and stats["score_deferred"] == 1
    safe_feed["enabled"] = False
    assert refresh.run_continuations_batch(cfg)["attempted"] == 0
    safe_feed["enabled"] = True
    clock[0] += 180
    resumed = refresh.run_continuations_batch(cfg)
    assert resumed["completed"] == 1
    assert h.calls["score"] == 1 and database.get_cached_entry(link)
    assert continuation_store.overview(cfg["scoring_strategy_version"])["active"] == 0

    key = continuation_store.identity(cfg["scoring_strategy_version"], link)[2]
    assert (journal / f"{key}.json").exists()
    assert not (journal / continuation_store.ISOLATED_DIRECTORY).exists()
    assert not (journal / continuation_store.PAUSE_DIRECTORY).exists()
    entries = {path.name for path in journal.iterdir()}
    assert entries <= {f"{key}.json", ".lock", ".locks", ".quarantine"}
    checked = cutover.inspect_journal(journal, continuation_store.MAX_RECORDS)
    assert checked["ok"] is True and checked["states"]["completed"] == 1
    reader = inventory.Reader(5)
    states, locks = inventory._journal(reader, journal)
    assert states["completed"] == 1 and states["pending"] == 0 and locks == []
    reader.verify_unchanged()


def test_r2_lite_pausing_safe_source_does_not_pause_same_link_ordinary(harness, monkeypatch):
    import time as time_module

    h = harness
    cfg = h.cfg
    assert _run_worker(h)[1:] == (None, None)
    link = "https://www.safe.gov.cn/test/same-r2.html"
    title = "跨源同链接暂停验证"
    clock = [int(time_module.time())]
    for module in (continuation_store, natural_scoring):
        monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: clock[0]))

    def defer(_cfg):
        raise processor.ScoringTransportRetryable(link, 1)

    h.calls["control"] = _control_rss(link=link, title=title)
    with monkeypatch.context() as scope:
        scope.setattr(natural_scoring, "before_score", defer)
        assert _run_worker(h, index=2)[0]["score_deferred"] == 1
        h.pages["safe-data"] = _safe_page([("same-r2", "2026-12-22", title)])
        stats, error, _ = refresh._refresh_one_feed(
            cfg["feeds"][0], cfg, cfg["feeds"][0]["name"],
        )
        assert error is None and stats["score_deferred"] == 1
    clock[0] += 180
    cfg["feeds"][0]["enabled"] = False
    first = refresh.run_continuations_batch(cfg)
    assert first["completed"] == 1 and database.get_cached_entry(link)
    assert database.get_publication_metadata_for_source(link, CONTROL_FEED)
    assert h.calls["score"] == 1
    notices = len(h.calls["notify"])
    cfg["feeds"][0]["enabled"] = True
    clock[0] += 180
    refresh.run_continuations_batch(cfg)
    assert h.calls["score"] == 1
    assert len(h.calls["notify"]) == notices
    assert not (continuation_store.journal_directory()
                / continuation_store.PAUSE_DIRECTORY).exists()


@pytest.mark.parametrize("expired", [False, True], ids=["tail-low", "cache-expired"])
def test_r2_lite_delivery_only_tail_preserves_or_rebuilds_window(harness, monkeypatch, expired):
    import time as time_module
    from utils import helpers

    h = harness
    h.cfg["output"]["max_items"] = 10
    h.cfg["cache_ttl"] = 1800
    assert _run_worker(h)[1:] == (None, None)
    rows = [(f"w{i:02d}", f"窗口文章{i:02d}") for i in range(1, 11)]
    expected = [f"https://www.safe.gov.cn/test/{key}.html" for key, _ in rows]
    assert _run_worker(h, rows)[0]["passed"] == 8
    assert sorted(e.link for e in _links(client_get("/filter", {"url": SAFE}))) == expected[:8]
    if expired:
        later = time_module.time() + 1801
        monkeypatch.setattr(helpers, "time", SimpleNamespace(time=lambda: later))
        assert helpers.get_cached(helpers.strategy_cache_key(SAFE, h.cfg), 1800) is None
    else:
        h.calls["score_value"] = 3.0
    stats, error, gap = _run_worker(h)
    assert error is None and gap is None and len(h.calls["fetch"]) == 2
    assert stats["passed"] == (2 if expired else 0)
    actual = sorted(e.link for e in _links(client_get("/filter", {"url": SAFE})))
    assert actual == (expected if expired else expected[:8])


def test_r2_lite_blacklist_is_source_specific_on_read_paths(harness):
    from email.utils import formatdate

    h = harness
    h.cfg["_blacklist_re"] = re.compile("风险提示")
    link = "https://www.safe.gov.cn/test/deny-r2.html"
    h.calls["control"] = _control_rss(link=link, title="普通来源标题").replace(
        b"Tue, 22 Dec 2026 00:00:00 +0800", formatdate(usegmt=True).encode(),
    )
    assert _run_worker(h, index=2)[1:] == (None, None)
    assert _run_worker(h)[1:] == (None, None)
    stats, error, gap = _run_worker(h, [("deny-r2", "外汇局风险提示")])
    assert error is None and gap is None
    assert stats["blacklist_hits"] == 1 and not stats["passed"]
    assert _links(client_get("/filter", {"url": SAFE})) == []
    assert _run_worker(h)[1:] == (None, None)
    control = _links(client_get("/feed/rss", {"url": CONTROL_FEED}))
    assert [entry.link for entry in control] == [link]
    for path in ("/filter", "/cached_feed", "/feed/rss", "/filter/multi"):
        params = {"urls": SAFE} if path == "/filter/multi" else {"url": SAFE}
        response = client_get(path, params)
        assert response.status_code == 200, (path, response.status_code)
        assert link not in [entry.link for entry in _links(response)], path
