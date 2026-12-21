"""Fetch timeout budget and phase diagnostics; slow sources do not stall the round."""
import re
import time
import urllib.error

import pytest

import routes.security as security
import utils.helpers as helpers
from core import processor
from services import refresh
from services.ingestion_status import describe_refresh_coverage

FEED_URL = "https://public.example/rss"
CFG = {"feeds": [{"url": FEED_URL}]}


class _Response:
    def __init__(self, payload=b"<rss><channel><title>ok</title></channel></rss>"):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self, _limit=None):
        return self._payload


def _install_transport(monkeypatch, open_fn):
    monkeypatch.setattr(security, "pin_request_target", lambda *_a, **_k: None)
    monkeypatch.setattr(helpers, "build_opener", lambda *_handlers: open_fn)


def test_full_timeout_consumes_single_source_budget_and_reports_phase(monkeypatch):
    clock = {"now": 100.0, "calls": [], "sleeps": []}

    def monotonic():
        return clock["now"]

    def sleep(seconds):
        clock["sleeps"].append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(time, "monotonic", monotonic)
    monkeypatch.setattr(time, "sleep", sleep)

    class SlowOpener:
        def open(self, _req, timeout):
            clock["calls"].append(timeout)
            helpers.mark_feed_fetch_phase("http")
            clock["now"] += timeout
            raise TimeoutError("timed out")

    _install_transport(monkeypatch, SlowOpener())

    with pytest.raises(TimeoutError) as failure:
        helpers.fetch_feed(FEED_URL, timeout=20, max_attempts=3, cfg=CFG)

    diag = failure.value.ai_filter_fetch_diag
    assert clock["calls"] == [20.0]
    assert clock["sleeps"] == []
    assert diag["kind"] == "timeout"
    assert diag["phase"] == "http"
    assert diag["attempt"] == 1 and diag["max_attempts"] == 3
    assert diag["timeout_seconds"] == 20.0
    assert diag["elapsed_ms"] == 20000


def test_fast_retryable_failure_still_retries_inside_budget(monkeypatch):
    clock = {"now": 100.0, "calls": [], "sleeps": []}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(time, "sleep", lambda seconds: clock["sleeps"].append(seconds))

    class FlakyOpener:
        def __init__(self):
            self.n = 0

        def open(self, _req, timeout):
            self.n += 1
            clock["calls"].append(timeout)
            if self.n == 1:
                raise urllib.error.HTTPError(FEED_URL, 503, "busy", {}, None)
            return _Response()

    _install_transport(monkeypatch, FlakyOpener())
    assert helpers.fetch_feed(FEED_URL, timeout=20, max_attempts=3, cfg=CFG).startswith(b"<rss")
    assert len(clock["calls"]) == 2
    assert len(clock["sleeps"]) == 1


def _process(monkeypatch, raw_or_error):
    health = []
    cfg = {"feeds": [{"url": FEED_URL}], "_blacklist_re": re.compile("never")}
    monkeypatch.setattr(processor, "resolve_scoring_contract", lambda value, **_kw: value)
    monkeypatch.setattr(processor.DB, "update_feed_health", lambda *args: health.append(args))

    def load(*_args):
        if isinstance(raw_or_error, BaseException):
            raise raw_or_error
        return raw_or_error

    monkeypatch.setattr(processor, "_load_feed_bytes", load)
    return processor.process_feed(FEED_URL, "synthetic prompt", "合成来源", cfg, check_output_cache=False), health


def test_process_feed_reports_fetch_timeout_with_phase_not_parse_failure(monkeypatch):
    exc = TimeoutError("timed out")
    exc.ai_filter_fetch_diag = {
        "kind": "timeout", "phase": "http", "attempt": 1, "max_attempts": 3,
        "timeout_seconds": 20, "elapsed_ms": 20000,
    }
    (entries, stats, error, _title), health = _process(monkeypatch, exc)
    assert entries == [] and stats["total"] == 0
    assert error == "RSS获取失败: timeout phase=http attempt=1/3 timeout=20s elapsed=20000ms"
    assert "RSS解析失败" not in error
    assert health[-1][-1] == error


def test_process_feed_reports_bad_xml_as_parse_failure(monkeypatch):
    (entries, _stats, error, _title), _health = _process(monkeypatch, b"<html>not a feed")
    assert entries == []
    assert error.startswith("RSS解析失败:")


def test_process_feed_reports_adapter_parse_error_as_parse_failure(monkeypatch):
    (entries, _stats, error, _title), _health = _process(
        monkeypatch, ValueError("CSRC detail response could not be parsed")
    )
    assert entries == []
    assert error == "RSS解析失败: CSRC detail response could not be parsed"


def test_slow_source_failure_does_not_skip_other_sources_in_round(monkeypatch):
    cfg = {
        "feeds": [{"url": "https://slow.invalid/rss", "name": "慢源"},
                  {"url": "https://fast.invalid/rss", "name": "正常源"}],
        "scoring_strategy_version": "synthetic",
        "output": {"max_items": 0},
    }
    called = []
    recorded = []
    monkeypatch.setattr(refresh, "_cfg", lambda: cfg)
    monkeypatch.setattr(refresh, "resolve_scoring_contract", lambda value, **_kw: value)
    monkeypatch.setattr(refresh, "resolve_prompt", lambda *_a, **_kw: ("default", "prompt"))
    monkeypatch.setattr(refresh, "flush_stats", lambda *_a, **_kw: None)
    monkeypatch.setattr(refresh, "cleanup_old_entries", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        refresh.DB, "record_refresh_attempt",
        lambda result, successful_at=None: recorded.append((result, successful_at)),
    )

    def fake_process_feed(url, *_args, **_kwargs):
        called.append(url)
        if url.startswith("https://slow."):
            return [], {"total": 0, "passed": 0, "api_calls": 0}, (
                "RSS获取失败: timeout phase=http attempt=1/3 timeout=20s elapsed=20000ms"
            ), None
        return [], {"total": 1, "passed": 1, "api_calls": 0}, None, None

    monkeypatch.setattr(refresh, "process_feed", fake_process_feed)
    result = refresh._execute_feed_refresh()
    assert called == ["https://slow.invalid/rss", "https://fast.invalid/rss"]
    assert result["status"] == "partial"
    assert result["succeeded_sources"] == 1 and result["failed_sources"] == 1
    state, text = describe_refresh_coverage(result)
    assert state == "incomplete" and "抓取/解析失败 1 源" in text
    assert "慢源" in text
    assert recorded == [(result, None)]


def test_consecutive_timeouts_are_bounded_and_next_natural_fetch_recovers(monkeypatch):
    clock = {"now": 100.0, "calls": [], "sleeps": [], "mode": "slow"}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(time, "sleep", lambda seconds: clock["sleeps"].append(seconds))

    class ControlledOpener:
        def open(self, _req, timeout):
            clock["calls"].append(timeout)
            if clock["mode"] == "slow":
                helpers.mark_feed_fetch_phase("http")
                clock["now"] += timeout
                raise TimeoutError("timed out")
            return _Response()

    _install_transport(monkeypatch, ControlledOpener())
    for _ in range(2):
        with pytest.raises(TimeoutError) as failure:
            helpers.fetch_feed(FEED_URL, timeout=20, max_attempts=3, cfg=CFG)
        assert failure.value.ai_filter_fetch_diag["attempt"] == 1
    assert len(clock["calls"]) == 2 and clock["sleeps"] == []
    clock["mode"] = "ok"
    assert helpers.fetch_feed(FEED_URL, timeout=20, max_attempts=3, cfg=CFG).startswith(b"<rss")
    assert len(clock["calls"]) == 3 and clock["sleeps"] == []


def test_body_read_timeout_reports_body_phase(monkeypatch):
    clock = {"now": 100.0, "calls": []}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    class SlowBody:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self, _limit=None):
            clock["now"] += 20.0
            raise TimeoutError("read timed out")

    class Opener:
        def open(self, _req, timeout):
            clock["calls"].append(timeout)
            return SlowBody()

    _install_transport(monkeypatch, Opener())
    with pytest.raises(TimeoutError) as failure:
        helpers.fetch_feed(FEED_URL, timeout=20, max_attempts=3, cfg=CFG)
    assert failure.value.ai_filter_fetch_diag["phase"] == "body"
    assert len(clock["calls"]) == 1
