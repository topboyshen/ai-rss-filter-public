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

    def sleep(seconds):
        clock["sleeps"].append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(time, "sleep", sleep)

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

    def sleep(seconds):
        clock["sleeps"].append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(time, "sleep", sleep)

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


def test_open_and_body_share_one_deadline(monkeypatch):
    clock = {"now": 100.0, "calls": [], "sleeps": []}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])

    def sleep(seconds):
        clock["sleeps"].append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(time, "sleep", sleep)

    class SlowStagedResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self, _limit=None):
            clock["now"] += 19.0
            return b"<rss/>"

    class Opener:
        def open(self, _req, timeout):
            clock["calls"].append(timeout)
            clock["now"] += 19.0
            return SlowStagedResponse()

    _install_transport(monkeypatch, Opener())
    with pytest.raises(TimeoutError) as failure:
        helpers.fetch_feed(FEED_URL, timeout=20, max_attempts=3, cfg=CFG)
    assert failure.value.ai_filter_fetch_diag["phase"] == "body"
    assert clock["calls"] == [20.0]
    assert clock.get("sleeps", []) == []


def test_backoff_that_does_not_fit_remaining_budget_is_not_waited(monkeypatch):
    clock = {"now": 100.0, "calls": [], "sleeps": []}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])

    def sleep(seconds):
        clock["sleeps"].append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(time, "sleep", sleep)

    class NearDeadlineOpener:
        def open(self, _req, timeout):
            clock["calls"].append(timeout)
            clock["now"] += 19.9
            raise urllib.error.HTTPError(FEED_URL, 503, "busy", {}, None)

    _install_transport(monkeypatch, NearDeadlineOpener())
    with pytest.raises(urllib.error.HTTPError) as failure:
        helpers.fetch_feed(FEED_URL, timeout=20, max_attempts=3, backoff_base=2.0, cfg=CFG)
    assert len(clock["calls"]) == 1
    assert clock["sleeps"] == []
    assert failure.value.ai_filter_fetch_diag["attempt"] == 1
    assert failure.value.ai_filter_fetch_diag["elapsed_ms"] == 19900


def test_socketpair_slow_headers_and_body_respects_total_budget(monkeypatch):
    import http.client
    import socket
    import threading

    client, server = socket.socketpair()

    def serve():
        try:
            server.settimeout(2)
            time.sleep(0.32)
            server.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\n")
            time.sleep(0.32)
            server.sendall(b"<rss>")
        except OSError:
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()

    class SocketPairOpener:
        def open(self, _req, timeout):
            response = http.client.HTTPResponse(client)
            response.begin()
            return response

    _install_transport(monkeypatch, SocketPairOpener())
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            helpers.fetch_feed(FEED_URL, timeout=0.5, max_attempts=1, cfg=CFG)
        elapsed = time.monotonic() - started
        assert elapsed < 0.68, elapsed
    finally:
        thread.join(timeout=1)
        for sock in (client, server):
            try:
                sock.close()
            except OSError:
                pass


def test_deadline_socket_enforces_cumulative_headers_and_body_time():
    import http.client
    import socket
    import threading

    from routes.security import _DeadlineSocket

    client, server = socket.socketpair()

    def serve():
        try:
            time.sleep(0.32)
            server.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\n")
            time.sleep(0.32)
            server.sendall(b"<rss>")
        except OSError:
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    started = time.monotonic()
    deadline = started + 0.5
    sock = _DeadlineSocket(client, deadline)
    response = http.client.HTTPResponse(sock)
    try:
        with pytest.raises(TimeoutError):
            response.begin()
            response.read(5)
        elapsed = time.monotonic() - started
        assert elapsed < 0.68, elapsed
    finally:
        response.close()
        sock.close()
        thread.join(timeout=1)
        try:
            server.close()
        except OSError:
            pass


def test_multi_address_connect_shares_remaining_deadline(monkeypatch):
    from routes import security

    clock = {"now": 100.0, "timeouts": []}

    class FakeSocket:
        def __init__(self, *_args):
            self.timeout = None

        def settimeout(self, value):
            self.timeout = value
            clock["timeouts"].append(value)

        def connect(self, _destination):
            clock["now"] += min(19.5, self.timeout or 19.5)
            if clock["now"] >= 120.0:
                raise TimeoutError("timed out")
            raise OSError("first address failed")

        def close(self):
            pass

    monkeypatch.setattr(security.socket, "socket", lambda *_a: FakeSocket())
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])
    with pytest.raises(OSError):
        security._connect_pinned_addresses(
            ("192.0.2.1", "192.0.2.2"), 443, 20.0, deadline=120.0
        )
    assert len(clock["timeouts"]) == 2
    assert clock["timeouts"][0] == 20.0
    assert 0 < clock["timeouts"][1] <= 0.5
    assert clock["now"] <= 120.0


def test_deadline_socket_proxy_caps_every_io_method(monkeypatch):
    from routes.security import _DeadlineSocket

    clock = {"now": 100.0, "timeouts": [], "closed": False, "advance": 0.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])

    class FakeSocket:
        def gettimeout(self):
            return 5.0

        def settimeout(self, value):
            clock["timeouts"].append(value)

        def connect(self, address):
            clock["now"] += clock["advance"]
            return address

        def sendall(self, data):
            clock["now"] += clock["advance"]
            return None

        def send(self, data):
            clock["now"] += clock["advance"]
            return len(data)

        def recv(self, size, flags=0):
            clock["now"] += clock["advance"]
            return b"x"[:size]

        def recv_into(self, buffer, nbytes=0, flags=0):
            clock["now"] += clock["advance"]
            buffer[0] = ord("x")
            return 1

        def makefile(self, *args, **kwargs):
            return b"file"

        def fileno(self):
            return 42

        def close(self):
            clock["closed"] = True

    fake = FakeSocket()
    sock = _DeadlineSocket(fake, 105.0)
    assert sock.gettimeout() == 5.0
    sock.settimeout(None)
    sock.settimeout(3.0)
    assert sock.fileno() == 42
    assert sock.connect(("192.0.2.1", 80)) == ("192.0.2.1", 80)
    sock.sendall(b"a")
    assert sock.send(b"b") == 1
    assert sock.recv(1) == b"x"
    buf = bytearray(1)
    assert sock.recv_into(buf) == 1
    assert sock.recv_into(buf, 1) == 1
    assert sock.recv_into(buf, 0, 1) == 1
    assert sock.makefile("w") == b"file"
    raw = sock.makefile("rb", buffering=0)
    assert raw.readinto(buf) == 1
    raw.close()
    buffered = sock.makefile("rb")
    buffered.close()
    sock.close()
    assert clock["closed"] is True
    clock["advance"] = 10.0
    with pytest.raises(TimeoutError):
        sock.recv(1)
