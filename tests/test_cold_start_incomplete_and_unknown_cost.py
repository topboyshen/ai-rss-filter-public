"""Cold RSS must say "retry" while unfinished, and cost must never invent 0.

Offline: no network, no model.  Covers the cold-start RSS contract on /filter
and /filter/multi plus the cost telemetry contract (unknown != 0).
"""
import socket
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import feedparser
import pytest
from jinja2 import Template

from core.scorer import LLMBackend, Scorer
from db import database
from test_filter_multi_source_fallback import A, _get, _row, _xml, multi_client  # noqa: F401
from test_feed_deferred_completeness import real_cold_feed  # noqa: F401


@pytest.fixture(autouse=True)
def forbid_network(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("must not contact feeds or models")

    monkeypatch.setattr(socket.socket, "connect", forbidden)


@pytest.fixture(autouse=True)
def default_pricing_unknown(monkeypatch):
    monkeypatch.setattr(database, "_configured_pricing_known", lambda _model: False)


# ---------------------------------------------------------------- cold RSS --

def test_single_cold_incomplete_without_entries_is_503_with_retry_after(real_cold_feed):  # noqa: F811
    client, state, _cfg = real_cold_feed
    state.pending_links.add("https://news.example/one")  # every item pending
    response = client.get("/filter", query_string={"url": A})
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "30"
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Filter-State"] == "unavailable"
    assert b"<item" not in response.data  # not a plausible empty feed
    assert state.cache_writes == []


def test_single_cold_incomplete_recovers_to_200_complete_and_caches(real_cold_feed):  # noqa: F811
    client, state, _cfg = real_cold_feed
    state.pending_links.add("https://news.example/one")
    assert client.get("/filter", query_string={"url": A}).status_code == 503
    state.pending_links.clear()
    recovered = client.get("/filter", query_string={"url": A})
    assert recovered.status_code == 200
    assert recovered.headers["X-Filter-State"] == "complete"
    assert len(feedparser.parse(recovered.data).entries) == 2
    assert len(state.cache_writes) == 1


def test_single_cold_incomplete_with_entries_stays_partial_200(real_cold_feed):  # noqa: F811
    client, state, _cfg = real_cold_feed  # one of two items pending
    response = client.get("/filter", query_string={"url": A})
    assert response.status_code == 200
    assert response.headers["X-Filter-State"] == "partial"
    assert "Retry-After" not in response.headers
    assert len(feedparser.parse(response.data).entries) == 1


def test_single_cold_complete_empty_source_is_still_200_empty(multi_client, monkeypatch):  # noqa: F811
    client, state = multi_client
    state.cold[A] = ([], {"total": 0, "passed": 0, "cache_hits": 0, "similarity_hits": 0,
                          "blacklist_hits": 0, "api_calls": 0}, None, "source")
    monkeypatch.setattr(feed_routes_module(), "_cached_rss_has_item_dates", lambda _x: True)
    monkeypatch.setattr(feed_routes_module().DB, "log_request", lambda **_kw: None)
    monkeypatch.setattr(feed_routes_module(), "flush_stats", lambda *_a: None)
    response = client.get("/filter", query_string={"url": A})
    assert response.status_code == 200
    assert response.headers["X-Filter-State"] == "complete"
    assert feedparser.parse(response.data).entries == []


def feed_routes_module():
    import routes.feed_routes as feed_routes
    return feed_routes


def test_multi_cold_incomplete_without_entries_is_503_then_recovers(real_cold_feed):  # noqa: F811
    client, state, _cfg = real_cold_feed
    state.pending_links.add("https://news.example/one")
    response = _get(client, (A,))
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "30"
    assert response.headers["Cache-Control"] == "no-store"
    assert b"<item" not in response.data
    assert state.cache_writes == []
    state.pending_links.clear()
    recovered = _get(client, (A,))
    assert recovered.status_code == 200
    assert recovered.headers["X-Filter-Multi-State"] == "complete"


def test_multi_cold_incomplete_with_entries_stays_partial_200(real_cold_feed):  # noqa: F811
    client, state, _cfg = real_cold_feed
    response = _get(client, (A,))
    assert response.status_code == 200
    assert response.headers["X-Filter-Multi-State"] == "partial"
    assert len(feedparser.parse(response.data).entries) == 1


def test_multi_cold_complete_empty_is_still_200(multi_client):  # noqa: F811
    client, state = multi_client
    state.cold[A] = ([], {"total": 0}, None, "source")
    response = _get(client, (A,))
    assert response.status_code == 200
    assert response.headers["X-Filter-Multi-State"] == "complete"


# -------------------------------------------------------------------- cost --

SCORE_CFG_PRICES = {
    "mock-zero-a": {"input_per_million": 0, "output_per_million": 0},
    "mock-zero-b": {"input_per_million": 0, "output_per_million": 0},
    "mock-paid": {"input_per_million": 1.0, "output_per_million": 2.0},
}


def _backend(name):
    usage = SimpleNamespace(prompt_tokens=1_000_000, completion_tokens=500_000,
                            total_tokens=1_500_000)
    backend = LLMBackend(name=name, model=name, api_key="", base_url="",
                         rate_limit=0, structured_output_mode="json_schema")
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="x"))],
        usage=usage, model=name,
    )
    backend.client = SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create=lambda **_kw: response)))
    return backend


def _rows():
    with database.get_connection() as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute("SELECT * FROM llm_call_logs ORDER BY id")]


@pytest.mark.parametrize("model,known", [
    ("mock-zero-a", True),
    ("mock-zero-b", True),
    ("not-in-config", False),
])
def test_configured_zero_is_known_and_missing_price_is_unknown(model, known, monkeypatch):
    monkeypatch.setattr(
        database, "_configured_pricing_known", lambda name: name in SCORE_CFG_PRICES
    )
    database.init_db()
    Scorer()._call_llm_result(_backend(model), [], 100, cfg={"llm_pricing": SCORE_CFG_PRICES})
    row, = _rows()
    assert row["total_tokens"] == 1_500_000 and row["usage_status"] == "complete"
    if known:
        assert row["estimated_cost"] == 0.0
        assert row["cost_known"] == 1
    else:
        assert row["estimated_cost"] is None
        assert row["cost_known"] == 0


def test_configured_zero_cost_is_counted_as_known(monkeypatch):
    monkeypatch.setattr(database, "_configured_pricing_known", lambda _model: True)
    database.init_db()
    database.log_llm_call(
        "score", "b", "mock-zero-b", 1, 1, 2, 0.0, 5, True,
        usage_status="complete",
    )
    row, = _rows()
    assert row["estimated_cost"] == 0.0 and row["cost_known"] == 1
    stats = database.get_llm_cost_stats(hours=1, all_strategies=True)
    assert stats["cost_status"] == "known"
    assert stats["estimated_cost"] == 0.0
    assert (stats["priced_calls"], stats["unpriced_calls"]) == (1, 0)


def test_priced_call_logs_real_cost():
    database.init_db()
    Scorer()._call_llm_result(_backend("mock-paid"), [], 100,
                              cfg={"llm_pricing": SCORE_CFG_PRICES})
    row, = _rows()
    assert row["estimated_cost"] == pytest.approx(1.0 + 1.0)  # 1M*1 + 0.5M*2


def _insert(cost, tokens, model="m", purpose="score", success=1):
    with database.get_connection() as conn:
        conn.execute(
            "INSERT INTO llm_call_logs (timestamp, purpose, model_name, total_tokens, "
            "estimated_cost, success, usage_status) VALUES (?,?,?,?,?,?,'complete')",
            (int(time.time()) - 60, purpose, model, tokens, cost, success),
        )
        conn.commit()


def test_cost_stats_report_unknown_not_zero_for_null_and_legacy_zero_with_tokens():
    database.init_db()
    _insert(None, 100, "mock-zero-a")
    _insert(0.0, 200, "mock-zero-a")   # legacy placeholder price, tokens consumed
    stats = database.get_llm_cost_stats(hours=1, all_strategies=True)
    assert stats["calls"] == 2 and stats["total_tokens"] == 300
    assert stats["cost_status"] == "unknown"
    assert stats["estimated_cost"] is None            # NOT 0.0
    assert (stats["priced_calls"], stats["unpriced_calls"]) == (0, 2)
    assert stats["by_model"] == [("mock-zero-a", 2, 300, None)]
    assert stats["by_purpose"] == [("score", 2, 300, None)]


def test_cost_stats_partial_sums_only_priced_calls():
    database.init_db()
    _insert(0.5, 100, "mock-paid")
    _insert(None, 100, "mock-zero-a")
    stats = database.get_llm_cost_stats(hours=1, all_strategies=True)
    assert stats["cost_status"] == "partial"
    assert stats["estimated_cost"] == pytest.approx(0.5)
    assert (stats["priced_calls"], stats["unpriced_calls"]) == (1, 1)
    by_model = {row[0]: row[3] for row in stats["by_model"]}
    assert by_model == {"mock-paid": 0.5, "mock-zero-a": None}


def test_cost_stats_all_priced_and_empty_window_are_known():
    database.init_db()
    empty = database.get_llm_cost_stats(hours=1, all_strategies=True)
    assert empty["cost_status"] == "known" and empty["calls"] == 0
    _insert(0.25, 100, "mock-paid")
    stats = database.get_llm_cost_stats(hours=1, all_strategies=True)
    assert stats["cost_status"] == "known" and stats["estimated_cost"] == pytest.approx(0.25)


@pytest.mark.parametrize("cost,tokens,status,success,expected", [
    (None, (1, 1, 2), "complete", True, None),
    (0.0, (1, 1, 2), "complete", True, None),       # placeholder price, tokens used
    (0.0, (0, 0, 2), "complete", True, None),
    (0.0, (1, 1, 2), "complete", False, None),
    (0.0, (0, 0, 0), "unavailable", True, None),    # answer returned, usage missing
    (0.0, (0, 0, 0), "partial", True, None),
    (float("nan"), (1, 1, 2), "complete", True, None),
    (-1.0, (1, 1, 2), "complete", True, None),
    (0.0, (0, 0, 0), "unavailable", False, 0.0),    # failed dispatch, nothing returned
    (0.0, (0, 0, 0), "complete", True, 0.0),        # provider reported zero usage
    (0.0, (0, 0, 0), "legacy", True, 0.0),
    (0.0123, (1, 1, 2), "complete", True, 0.0123),
    (0.0123, (1, 0, 0), "partial", True, 0.0123),
])
def test_log_llm_call_cost_storage_rule(cost, tokens, status, success, expected):
    database.init_db()
    database.log_llm_call("score", "b", "m", *tokens, cost, 5, success, usage_status=status)
    row, = _rows()
    if expected is None:
        assert row["estimated_cost"] is None
    else:
        assert row["estimated_cost"] == pytest.approx(expected)


def _render_cost_card(stats):
    source = (Path(__file__).parents[1] / "templates" / "dashboard.html").read_text()
    start = source.index('<div class="card-label">滚动近24小时 LLM 估算费用</div>')
    end = source.index('\n        </div>', start)
    return Template(source[start:end]).render(llm_cost_stats=stats)


def test_dashboard_shows_unmeasured_not_zero_when_cost_unknown():
    database.init_db()
    _insert(None, 100, "mock-zero-a")
    stats = database.get_llm_cost_stats(hours=1, all_strategies=True)
    html = _render_cost_card(stats)
    assert "未测量" in html
    assert "0.0000" not in html
    assert "1 次调用单价未测量，未计入" in html


def test_dashboard_partial_cost_is_marked_lower_bound():
    html = _render_cost_card({
        "calls": 2, "total_tokens": 200, "estimated_cost": 0.5, "cost_status": "partial",
        "priced_calls": 1, "unpriced_calls": 1,
    })
    assert "0.5000+" in html and "1 次调用单价未测量" in html


def test_multi_resolved_cache_plus_failed_source_keeps_partial_200(multi_client):  # noqa: F811
    """An empty-but-resolved cache is not a cold start; only a true cold miss is 503."""
    client, state = multi_client
    state.cache[A] = _xml()
    state.cold["https://example.com/b"] = ([], {}, "upstream timeout", "B")
    response = _get(client)
    assert response.status_code == 200
    assert response.headers["X-Filter-Multi-State"] == "partial"
    assert state.cache_writes == []


def test_multi_all_sources_cold_and_failed_is_503_with_retry_after(multi_client):  # noqa: F811
    client, state = multi_client
    state.cold[A] = ([], {}, "upstream timeout", "A")
    state.cold["https://example.com/b"] = ([], {"entry_errors": 1}, None, "B")
    response = _get(client)
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "30"
    assert state.cache_writes == []
