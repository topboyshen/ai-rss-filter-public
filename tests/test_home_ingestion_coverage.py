"""Fresh homepage snapshots must not hide a partial collection attempt."""
from contextlib import contextmanager
import json
import time

from flask import Flask
import pytest

import sse_engine
from db import database
from routes.home_routes import home_bp
from services import dashboard_snapshots as snapshots, home_snapshots, ingestion_status
from services.home_projection import home_payload_sha256
from services.ingestion_status import describe_refresh_coverage, read_refresh_coverage


def _attempt(status="partial", *, source="华尔街见闻全球"):
    now = int(time.time())
    failed = 0 if status == "success" else 1
    return {"version": 1, "status": status, "started_at": now - 300,
            "finished_at": now - 1, "enabled_sources": 20,
            "succeeded_sources": 20 - failed, "failed_sources": failed,
            "failures": [] if not failed else [{"source": source, "error": "private URL"}]}


@pytest.mark.parametrize("status,state,count", [
    ("partial", "incomplete", "19/20"), ("success", "complete", "20/20"),
])
def test_valid_latest_attempt_has_timestamp_and_separate_completeness(status, state, count):
    actual_state, text = describe_refresh_coverage(_attempt(status))
    assert actual_state == state
    assert count in text and "北京时间；完成时刻" in text
    if status == "partial":
        assert "华尔街见闻全球" in text
        assert "页面快照新鲜不代表采集完整" in text
        assert "private URL" not in text


@pytest.mark.parametrize("changed", [
    {"succeeded_sources": True}, {"enabled_sources": "20"},
    {"succeeded_sources": 20}, {"failed_sources": -1},
    {"status": "success"}, {"status": "unknown"},
    {"finished_at": 0}, {"finished_at": 10**15},
    {"finished_at": "not-a-time"}, {"started_at": 10**15},
    {"started_at": 0}, {"version": 2}, {"status": []},
])
def test_invalid_or_inconsistent_metadata_never_claims_complete(changed):
    state, text = describe_refresh_coverage({**_attempt(), **changed})
    assert state == "unknown"
    assert "状态未知" in text and "20/20" not in text


def test_zero_sources_is_not_successful_collection():
    result = {**_attempt(), "status": "noop", "enabled_sources": 0,
              "succeeded_sources": 0, "failed_sources": 0, "failures": []}
    state, text = describe_refresh_coverage(result)
    assert state == "noop" and "不代表采集完成" in text


def test_failed_collection_without_names_keeps_counts_but_marks_missing_details():
    result = {**_attempt(), "status": "failed", "succeeded_sources": 0,
              "failed_sources": 20, "failures": None}
    state, text = describe_refresh_coverage(result)
    assert state == "incomplete" and "0/20" in text
    assert "异常源：未记录，详情暂不可用" in text


def test_partial_source_distinguishes_missing_rows_and_pending_scoring():
    result = {**_attempt(), "partial_sources": 1, "failed_sources": 0,
              "source_unrecognized_entries": 2, "score_deferred_entries": 3}

    state, text = describe_refresh_coverage(result)

    assert state == "incomplete" and "19/20" in text
    assert "部分完成 1 源" in text and "未识别内容 2 条" in text and "待评分 3 条" in text
    assert "已采待评" in text and "华尔街见闻全球" in text
    assert "抓取／处理失败" not in text


def test_only_partial_sources_remain_usable_but_cannot_claim_complete():
    result = {**_attempt(), "succeeded_sources": 0, "partial_sources": 20,
              "failed_sources": 0, "score_deferred_entries": 20}
    state, text = describe_refresh_coverage(result)
    assert state == "incomplete" and "0/20" in text and "待评分 20 条" in text


@pytest.mark.parametrize("changes", [
    {"partial_sources": True}, {"partial_sources": -1}, {"partial_sources": 21},
    {"source_unrecognized_entries": "1"}, {"score_deferred_entries": -1},
    {"status": "success", "succeeded_sources": 20, "failed_sources": 0,
     "score_deferred_entries": 1},
])
def test_invalid_partial_counters_are_unknown(changes):
    state, text = describe_refresh_coverage({**_attempt(), **changes})
    assert state == "unknown" and "状态未知" in text


def _news_client(tmp_path, monkeypatch, *, cards=1):
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOTS", "1")
    monkeypatch.setenv("AI_FILTER_HOME_PROJECTION", "1")
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOT_DIR", str(tmp_path / "snapshots"))
    monkeypatch.setenv("AI_FILTER_VERSION", "my-ai-filter:coverage-test")
    monkeypatch.setenv("AI_FILTER_ROLE", "worker")
    database.init_db()
    feeds = []
    for index in range(cards):
        feed = f"https://example.test/feed/{index}"
        feeds.append({"name": f"发布方{index}", "url": feed})
        title = f"普通公司{index}发布例行公告"
        database.set_cached_entry(
            f"https://example.test/{index}", title, title, 8, "银行", "报告发布",
            feed_url=feed, score_path="llm", strategy_version="test-contract",
        )
    monkeypatch.setattr(sse_engine, "load_config", lambda: {
        "scoring_strategy_version": "test-contract", "threshold": {"pass": 7}, "feeds": feeds,
    })
    app = Flask(__name__)
    app.register_blueprint(home_bp)
    return app.test_client()


def _publish_coverage(tmp_path):
    snapshots._build_one_dashboard_snapshot("realtime")
    assert not (tmp_path / "snapshots" / "realtime.json").exists()
    return tmp_path / "snapshots" / "home_news.v1.json"


def _read_news(client, monkeypatch, *, status=200):
    def forbidden(*_args, **_kwargs):
        pytest.fail("Web must serve only published files")

    with monkeypatch.context() as patch:
        patch.setenv("AI_FILTER_ROLE", "web")
        patch.setattr(database, "get_read_only_connection", forbidden)
        patch.setattr(database, "get_connection", forbidden)
        patch.setattr(sse_engine, "_load_from_db", forbidden)
        response = client.get("/api/v1/home")
    assert response.status_code == status
    return response.get_json()["modules"]["news"]


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("cards", [0, 1, 3, 30])
def test_fresh_or_stale_snapshot_displays_latest_partial_without_live_work(tmp_path, monkeypatch, stale, cards):
    client = _news_client(tmp_path, monkeypatch, cards=cards)
    database.set_app_meta("last_full_refresh", str(int(time.time())))
    database.set_app_meta("last_refresh_result", json.dumps(_attempt()))
    calls = []
    original_connection = database.get_read_only_connection

    @contextmanager
    def counted_read():
        calls.append("connect")
        with original_connection() as conn:
            conn.set_trace_callback(calls.append)
            yield conn

    def counted_coverage():
        # The selector has its own event and issuer reads. Measure coverage alone.
        with monkeypatch.context() as patch:
            patch.setattr(database, "get_read_only_connection", counted_read)
            return read_refresh_coverage()

    monkeypatch.setattr(ingestion_status, "read_refresh_coverage", counted_coverage)
    path = _publish_coverage(tmp_path)
    assert calls.count("connect") == 1
    selects = [statement for statement in calls if statement.startswith("SELECT")]
    assert len(selects) == 1 and "last_refresh_result" in selects[0]
    stored = path.read_bytes()
    if stale:
        now = time.time() + snapshots.snapshot_max_age_seconds() + 1
        monkeypatch.setattr(home_snapshots, "_clock", lambda: now)
    news = _read_news(client, monkeypatch)
    assert news["state"] == ("stale" if stale else "ready")
    assert news["ingestion_state"] == "incomplete"
    assert len(news["data"]["items"]) == min(cards, sse_engine.REALTIME_CARD_LIMIT)
    assert news["data"] == json.loads(stored)["module_payload"]["data"]
    assert path.read_bytes() == stored


def test_new_partial_replaces_complete_when_next_still_fresh_snapshot_is_published(tmp_path, monkeypatch):
    client = _news_client(tmp_path, monkeypatch)
    database.set_app_meta("last_refresh_result", json.dumps(_attempt("success")))
    _publish_coverage(tmp_path)
    first = _read_news(client, monkeypatch)
    assert first["ingestion_state"] == "complete"
    database.set_app_meta("last_refresh_result", json.dumps(_attempt()))
    # File-only Web cannot observe metadata until the worker publishes it.
    assert _read_news(client, monkeypatch) == first
    _publish_coverage(tmp_path)
    second = _read_news(client, monkeypatch)
    assert second["state"] == "ready"
    assert second["ingestion_state"] == "incomplete"
    assert second["data"] == first["data"]


@pytest.mark.parametrize("raw", [None, "broken-json", "[]", "{}", "x" * 64_001])
def test_missing_or_corrupt_attempt_keeps_news_with_unknown_coverage(tmp_path, monkeypatch, raw):
    client = _news_client(tmp_path, monkeypatch)
    if raw is not None:
        database.set_app_meta("last_refresh_result", raw)
    _publish_coverage(tmp_path)
    news = _read_news(client, monkeypatch)
    assert news["state"] == "ready"
    assert news["ingestion_state"] == "unknown"
    assert news["data"]["items"][0]["title"] == "普通公司0发布例行公告"


def test_coverage_read_failure_keeps_news_and_source_markup_is_never_published(tmp_path, monkeypatch):
    client = _news_client(tmp_path, monkeypatch)
    database.set_app_meta("last_refresh_result", json.dumps(_attempt(source='<img src=x onerror="alert(1)">')))
    path = _publish_coverage(tmp_path)
    first = _read_news(client, monkeypatch)
    assert first["ingestion_state"] == "incomplete"
    assert "<img" not in path.read_text() and "onerror" not in json.dumps(first)

    def failed_read():
        raise OSError("database unavailable")

    def unavailable_coverage():
        with monkeypatch.context() as patch:
            patch.setattr(database, "get_read_only_connection", failed_read)
            return read_refresh_coverage()

    monkeypatch.setattr(ingestion_status, "read_refresh_coverage", unavailable_coverage)
    _publish_coverage(tmp_path)
    news = _read_news(client, monkeypatch)
    assert news["ingestion_state"] == "unknown"
    assert news["data"] == first["data"]
    assert news["data"]["items"][0]["title"] == "普通公司0发布例行公告"


def test_missing_database_is_not_created(tmp_path, monkeypatch):
    path = tmp_path / "absent.db"
    monkeypatch.setattr(database, "DB_PATH", str(path))
    assert read_refresh_coverage()[0] == "unknown"
    assert not path.exists()


@pytest.mark.parametrize("invalid", ["missing", "invalid", "duplicate"])
def test_invalid_published_coverage_is_unavailable_without_web_database(tmp_path, monkeypatch, invalid):
    client = _news_client(tmp_path, monkeypatch)
    database.set_app_meta("last_refresh_result", json.dumps(_attempt("success")))
    path = _publish_coverage(tmp_path)
    artifact = json.loads(path.read_bytes())
    payload = artifact["module_payload"]
    if invalid == "missing":
        del payload["ingestion_state"]
    elif invalid == "invalid":
        payload["ingestion_state"] = "invalid"
    artifact["content_sha256"] = home_payload_sha256(payload)
    raw = json.dumps(artifact)
    if invalid == "duplicate":
        raw = raw.replace(
            '"ingestion_state": "complete"',
            '"ingestion_state": "unknown", "ingestion_state": "complete"',
        )
    path.write_text(raw)
    news = _read_news(client, monkeypatch, status=503)
    assert news["state"] == "unavailable" and news["ingestion_state"] is None
    assert path.read_text() == raw


@pytest.mark.parametrize("source", [
    "http://internal.invalid/feed?api_key=synthetic-secret",
    "https://synthetic-user:synthetic-secret@internal.invalid/feed",
    "//internal.invalid/feed?token=synthetic-secret",
    "redis://internal.invalid:6379/0",
    "API_KEY=synthetic-secret",
    "api key=synthetic-secret",
    "Authorization: Bearer synthetic-secret",
    "Cookie: session=synthetic-secret",
    "密钥：synthetic-secret",
    "https%3A%2F%2Finternal.invalid%2Ffeed%3Fapi_key%3Dsynthetic-secret",
    "internal.invalid/feed?access_token=synthetic-secret",
    "华尔街见闻全球 " + "名" * 210 + " api_key=synthetic-secret",
])
def test_private_source_labels_never_reach_public_response(tmp_path, monkeypatch, source):
    client = _news_client(tmp_path, monkeypatch)
    database.set_app_meta("last_refresh_result", json.dumps(_attempt(source=source)))
    state, text = read_refresh_coverage()
    assert state == "incomplete" and "19/20" in text and "来源名不可公开，详情暂不可用" in text
    _assert_private_source_hidden(client, tmp_path, monkeypatch, text)


def _assert_private_source_hidden(client, tmp_path, monkeypatch, text):
    path = _publish_coverage(tmp_path)
    news = _read_news(client, monkeypatch)
    assert news["ingestion_state"] == "incomplete"
    assert news["data"]["items"][0]["title"] == "普通公司0发布例行公告"
    for body in (text, path.read_text(), json.dumps(news)):
        assert "synthetic-secret" not in body and "internal.invalid" not in body


def test_private_fallback_does_not_hide_safe_publisher_names(tmp_path, monkeypatch):
    client = _news_client(tmp_path, monkeypatch)
    attempt = {**_attempt(), "succeeded_sources": 18, "failed_sources": 2,
               "failures": [{"source": "华尔街见闻全球"},
                            {"source": "http://internal.invalid?api_key=synthetic-secret"}]}
    database.set_app_meta("last_refresh_result", json.dumps(attempt))
    state, text = read_refresh_coverage()
    assert state == "incomplete" and "18/20" in text and "华尔街见闻全球（另有来源名不可公开）" in text
    _assert_private_source_hidden(client, tmp_path, monkeypatch, text)


def test_real_refresh_writer_url_fallback_is_not_a_public_publisher_name(tmp_path, monkeypatch):
    from services import refresh

    client = _news_client(tmp_path, monkeypatch)
    private_url = "http://internal.invalid/feed?api_key=synthetic-secret"
    cfg = {"feeds": [{"url": private_url}, {"url": "https://example.test/news", "name": "正常发布方"}]}
    monkeypatch.setattr(refresh, "_cfg", lambda: cfg)
    monkeypatch.setattr(refresh, "resolve_scoring_contract", lambda value, **_kwargs: value)
    monkeypatch.setattr(
        refresh, "resolve_prompt", lambda *_args, **_kwargs: ("default", "prompt")
    )
    monkeypatch.setattr(refresh, "process_feed", lambda url, *_args, **_kwargs: (
        [], {"total": 0, "passed": 0, "api_calls": 0},
        "upstream unavailable" if url == private_url else None, None,
    ))
    monkeypatch.setattr(refresh, "flush_stats", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(refresh, "cleanup_old_entries", lambda *_args, **_kwargs: None)
    attempt = refresh._execute_feed_refresh()
    assert attempt["status"] == "partial"
    assert attempt["failures"][0]["source"] == private_url
    assert json.loads(database.get_app_meta("last_refresh_result"))["failures"][0]["source"] == private_url
    state, text = read_refresh_coverage()
    assert state == "incomplete" and "最近采集：1/2" in text and "来源名不可公开" in text
    _assert_private_source_hidden(client, tmp_path, monkeypatch, text)


def test_overflow_only_partial_is_described_as_collected_pending_not_fetch_failure():
    result = {
        **_attempt(),
        "succeeded_sources": 14, "partial_sources": 6, "failed_sources": 0,
        "rss_overflow_pending": 88, "rss_overflow_unadmitted": 0,
        "failures": [
            {"source": name, "error": "采集或评分未完整完成: rss_overflow_pending=8, rss_overflow_unadmitted=0"}
            for name in ("同花顺7x24", "36氪快讯", "华尔街见闻·实时", "格隆汇",
                         "华尔街见闻·A股实时", "上交所公告")
        ],
        "score_continuations": {
            "attempted": 0, "completed": 0, "deferred": 0, "errors": 0,
            "terminal_unscored": 0,
            "remaining": {"active": 88, "due": 88, "total": 3614, "terminal": 3526},
        },
    }
    state, text = describe_refresh_coverage(result)
    assert state == "incomplete"
    assert "部分完成 6 源" in text and "超出本轮评分上限 88 条" in text
    assert "待续作 88 条" in text and "已采待评" in text
    assert "上轮有条目延后评分（上轮结束时待续评 88 条）" in text
    assert "仍有条目待评分或续评" not in text
    assert "部分完成来源：同花顺7x24" in text
    assert "抓取/解析失败" not in text and "异常源" not in text
    assert "上轮结束时" in text


def test_fetch_failure_and_processing_failure_are_not_called_pending():
    fetch_attempt = {
        **_attempt(), "succeeded_sources": 19, "partial_sources": 0, "failed_sources": 1,
        "failures": [{"source": "格隆汇", "error": "RSS获取失败: timeout phase=http attempt=1/3"}],
    }
    state, text = describe_refresh_coverage(fetch_attempt)
    assert state == "incomplete" and "抓取/解析失败 1 源" in text and "异常源：格隆汇" in text
    assert "已采待评" not in text

    processing_attempt = {
        **_attempt(), "succeeded_sources": 19, "partial_sources": 0, "failed_sources": 1,
        "failures": [{"source": "合成来源", "error": "条目处理全部失败: 1/1; ValueError"}],
    }
    state, text = describe_refresh_coverage(processing_attempt)
    assert state == "incomplete" and "条目处理失败 1 源" in text
    assert "抓取/解析失败" not in text and "已采待评" not in text


def test_zero_active_does_not_clear_historical_partial():
    result = {
        **_attempt(), "succeeded_sources": 19, "partial_sources": 1, "failed_sources": 0,
        "score_deferred_entries": 1,
        "failures": [{"source": "合成来源", "error": "采集或评分未完整完成: score_deferred=1"}],
        "score_continuations": {
            "attempted": 0, "completed": 0, "deferred": 0, "errors": 0,
            "terminal_unscored": 0,
            "remaining": {"active": 0, "due": 0, "total": 1, "terminal": 0},
        },
    }
    state, text = describe_refresh_coverage(result)
    assert state == "incomplete"
    assert "待评分 1 条" in text and "已采待评" in text
    assert "上轮有条目延后评分" in text
    assert "上轮结束时待续评" not in text
    assert "仍有条目待评分或续评" not in text
    assert "采集完整度" not in text


def test_mixed_failed_and_deferred_has_no_contradictory_absence_claim():
    attempt = {
        **_attempt(), "succeeded_sources": 18, "partial_sources": 1, "failed_sources": 1,
        "rss_overflow_pending": 1, "rss_overflow_unadmitted": 0,
        "failures": [
            {"source": "A", "error": "RSS获取失败: timeout phase=http"},
            {"source": "B", "error": "采集或评分未完整完成: rss_overflow_pending=1"},
        ],
        "score_continuations": {
            "attempted": 0, "completed": 0, "deferred": 0, "errors": 0,
            "terminal_unscored": 0,
            "remaining": {"active": 1, "due": 1, "total": 1, "terminal": 0},
        },
    }
    state, text = describe_refresh_coverage(attempt)
    assert state == "incomplete"
    assert "抓取/解析失败 1 源" in text
    assert "上轮有条目延后评分" in text
    assert "上轮结束时待续评 1 条" in text
    assert "未记录抓取/解析失败" not in text
