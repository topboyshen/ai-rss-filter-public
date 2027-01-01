"""All disclosure inputs are synthetic. These tests must not touch a live feed."""
import json
import sqlite3
import uuid
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from scripts.reconcile_szse_disclosures import main
from services import szse_disclosures as source, szse_store as store, szse_sync as worker
from services.szse_review import REVIEW_TERMS, digest, known_links, route

DAY = date(2025, 6, 18)


def _item(number, day=DAY, title="甲公司：重整申请"):
    return {"id": str(uuid.UUID(int=number + 1)), "publishTime": f"{day} 00:00:00",
            "title": title, "secCode": ["000001"], "other": "ignored"}


def _page(total=1, page=1, day=DAY, rows=None):
    if rows is None:
        rows = [_item(i, day) for i in range((page - 1) * source.SIZE, min(total, page * source.SIZE))]
    return json.dumps({"announceCount": total, "data": rows}).encode()


def _none(items):
    return set()


def _known(items):
    return {digest(items[0]["id"])}


def test_generation_is_idempotent_revision_is_append_only_and_link_is_official(tmp_path):
    with store.writer(tmp_path) as db:
        def sync(title, ts):
            data = _page(2, rows=[_item(0, title=title), _item(1)])
            return store.reconcile(db, DAY, lambda *_: data, _known, clock=lambda: ts)

        assert sync("甲公司：普通", 100)["added"] == 2
        assert sync("甲公司：普通", 150)["added"] == 0
        report = sync("甲公司：重整批准", 200)
        assert report["added"] == 0 and report["revised"] == 1 and report["stored"] == 2
        assert report["dispositions"] == {"handled": 1, "review": 1}
        first = next(r for r in store.entries(db, DAY) if r["disposition"] == "handled")
        assert first["first_seen_at"] == 100 and first["observed_at"] == 200
        assert first["revision"] == 2 and first["source_time"] == f"{DAY} 00:00:00"
        assert first["link"] == source.DETAIL + _item(0)["id"] and first["submitted"] is False
        assert "other" not in first
        assert db.execute("SELECT COUNT(*) FROM versions").fetchone()[0] == 3
        assert sync("甲公司：普通", 300)["revised"] == 1


def test_missing_page_restarts_with_head_and_missing_page_only(tmp_path):
    requested = []

    def read(day, p):
        requested.append(p)
        if p == 3:
            raise source.Incomplete("missing_page")
        return _page(114, p)

    with store.writer(tmp_path) as db:
        store.reconcile(db, DAY, lambda *_: _page(), _none)
        note = store.reconcile(db, DAY, read, _none)
        assert requested == [1, 2, 3, 3]
        assert note["stored"] == 1 and note["status"] == "partial"
        assert note["error"] == "missing_page" and note["failed_page"] == 3
        assert note["missing_pages"] == [3] and len(list(store.entries(db, DAY))) == 1
    requested.clear()
    with store.writer(tmp_path) as db:
        result = store.reconcile(db, DAY, lambda d, p: requested.append(p) or _page(114, p), _none)
        assert requested == [1, 3, 1] and result["status"] == "complete"
        assert result["stored"] == 114 and result["added"] == 113
        assert db.execute("SELECT COUNT(*) FROM pages").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM incidents WHERE issue='missing_page'").fetchone()[0] == 2


def test_missing_offline_page_error_recovers_with_original_first_seen(tmp_path):
    folder = tmp_path / DAY.isoformat()
    folder.mkdir()
    (folder / "page-0001.json").write_bytes(_page(51))
    with store.writer(tmp_path / "side") as db:
        reader = source.frozen_reader(tmp_path)
        assert store.reconcile(db, DAY, reader, _none, clock=lambda: 10)["error"] == "missing_page"
        (folder / "page-0002.json").write_bytes(_page(51, 2))
        assert store.reconcile(db, DAY, reader, _none, clock=lambda: 20)["stored"] == 51
        assert sorted(r["first_seen_at"] for r in store.entries(db, DAY)) == [10] * 50 + [20]


@pytest.mark.parametrize("issue", ["total_changed", "duplicate_page", "head_changed"])
def test_never_publish_mixed_generations(tmp_path, issue):
    calls = []

    def read(day, p):
        calls.append(p)
        if p == 2 and issue == "total_changed":
            return _page(52, p)
        if p == 2 and issue == "duplicate_page":
            return _page(51, p, rows=[_item(3)])
        if p == 1 and issue == "head_changed" and len(calls) > 1:
            return _page(51, p, rows=[_item(i + 1) for i in range(50)])
        return _page(51, p)

    with store.writer(tmp_path) as db:
        note = store.reconcile(db, DAY, read, _none)
        assert note["error"] == issue and note["stored"] == 0 and note["status"] == "partial"
        assert note["missing_pages"] == [1, 2]
        assert store.reconcile(db, DAY, lambda d, p: _page(51, p), _none)["stored"] == 51


@pytest.mark.parametrize(("raw", "issue"), [
    (b"<html>", "invalid_json"), (b"{}", "missing_data"), (b"[]", "missing_data"),
    (b"x" * (source.MAX_BYTES + 1), "oversized_page"),
    (_page(False), "invalid_total"), (_page(-1), "invalid_total"), (_page(10001), "invalid_total"),
    (_page(2, rows=[_item(1)]), "short_page"), (_page(2, rows=[_item(1)] * 2), "duplicate_id"),
    (_page(1, day=DAY + timedelta(days=1)), "wrong_day"),
    (_page(rows=[dict(_item(0), id="https://example.org")]), "invalid_id"),
    (_page(rows=[dict(_item(0), id="1" * 36)]), "invalid_id"),
    (_page(rows=[dict(_item(0), publishTime="")]), "invalid_time"),
    (_page(rows=[dict(_item(0), title="  ")]), "invalid_title"),
    (_page(rows=[dict(_item(0), secCode=["abc"])]), "invalid_issuer"),
    (_page(rows=[None]), "invalid_entry"),
])
def test_malformed_pages_are_not_empty_days(raw, issue):
    with pytest.raises(source.Incomplete, match=issue):
        source.decode_page(raw, DAY, 1)


def test_empty_day_is_distinct_from_a_failed_fetch(tmp_path):
    with store.writer(tmp_path) as db:
        note = store.reconcile(db, DAY, lambda *_: _page(0), _none)
        assert note["status"] == "complete" and note["expected"] == note["stored"] == 0
        note = store.reconcile(db, DAY, Mock(side_effect=source.Incomplete("network")), _none)
        assert note["status"] == "partial" and note["error"] == "network"
        assert note["verified"] is not None and note["missing_pages"] == [1]


def test_poll_head_incremental_and_periodic_full_even_when_head_unchanged(tmp_path):
    requested = []

    def read(day, page):
        requested.append(page)
        return _page(51, page)

    with store.writer(tmp_path) as db:
        store.reconcile(db, DAY, read, _none, clock=lambda: 10)
        assert requested == [1, 2, 1]
        requested.clear()
        note = store.reconcile(db, DAY, read, _known, clock=lambda: 20, full_interval=60)
        assert requested == [1] and note["dispositions"]["handled"] == 1
        assert note["checked"] == 20 and note["verified"] == 10
        requested.clear()
        store.reconcile(db, DAY, read, _none, clock=lambda: 70, full_interval=60)
        assert requested == [1, 2, 1]


def test_known_evidence_is_exact_and_read_only(tmp_path):
    path = tmp_path / "test.db"
    connection = sqlite3.connect(path)
    for name in ("article_publication_metadata", "article_sources", "news_cache", "article_terminal_decisions"):
        connection.execute(f"CREATE TABLE {name}(link TEXT PRIMARY KEY)")
    connection.execute("INSERT INTO article_sources VALUES(?)", (source.DETAIL + _item(0)["id"],))
    connection.execute("INSERT INTO news_cache VALUES(?)", ("https://example.org/?" + _item(1)["id"],))
    connection.commit()
    connection.close()
    old = path.read_bytes()
    assert known_links(path, [_item(0), _item(1)]) == {digest(_item(0)["id"])}
    assert path.read_bytes() == old
    with store.writer(tmp_path) as db:
        result = store.reconcile(db, DAY, lambda *_: _page(), lambda items: known_links(tmp_path / "absent", items))
        assert result["dispositions"] == {"unknown": 1}
        assert not (tmp_path / "absent").exists()


def test_attachment_bundles_are_narrow_and_no_inferred_merge_for_unrelated_stages():
    def group(i, text, code="000001", day=DAY):
        return route({"id": str(i), "title": text, "codes": [code], "source_time": str(day)}, set())["group"]

    assert len(REVIEW_TERMS) == len(set(REVIEW_TERMS)) == 46
    assert group(0, "关于收到要约收购报告书摘要") == group(1, "要约收购报告书摘要")
    assert group(0, "要约收购报告书摘要") != group(1, "要约收购报告书摘要修订")
    assert group(0, "重整计划执行完毕") == group(1, "重整计划的执行情况的监督报告")
    assert group(0, "重整计划执行完毕") != group(1, "重整计划执行完毕", "000002")
    assert group(0, "重整计划执行完毕") != group(1, "重整计划执行完毕", day=DAY + timedelta(days=1))
    assert group(0, "可能终止上市") != group(1, "签订重整协议")
    assert group(0, "重整计划草案") != group(1, "重整计划获批")
    assert group(0, "向特定对象发行股票问询函回复") != group(1, "向特定对象发行股票第二轮问询函回复")


@pytest.mark.parametrize(("status", "issue"), [(429, "rate_limited"), (302, "http_302"), (500, "http_500")])
def test_network_bounded_fixed_origin_no_redirect_or_immediate_429_retry(tmp_path, status, issue):
    calls = []

    def read(req):
        calls.append(req)
        assert str(req.url) == source.ENDPOINT
        assert json.loads(req.content)["seDate"] == [str(DAY)] * 2
        assert "Authorization" not in req.headers
        return httpx.Response(status, headers={"Location": "https://example.org"})

    with httpx.Client(transport=httpx.MockTransport(read)) as client, store.writer(tmp_path) as db:
        note = store.reconcile(db, DAY, source.Catalogue(client, interval=0), _none)
        assert note["error"] == issue
        assert len(calls) == (1 if status == 429 else 2)


def test_stream_limits_and_budget():
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=_page()))) as client:
        assert source.Catalogue(client, interval=0)(DAY, 1) == _page()
        with pytest.raises(source.Incomplete, match="time_budget"):
            source.Catalogue(client, seconds=0)(DAY, 1)
    data = b"x" * (source.MAX_BYTES + 1)
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=data))) as client:
        with pytest.raises(source.Incomplete, match="oversized_page"):
            source.Catalogue(client)(DAY, 1)


def test_cli_replay_and_retry(tmp_path, capsys):
    h = tmp_path / "handled"
    h.write_text(digest(_item(0)["id"]) + "\n")
    opts = ["--offline", str(tmp_path), "--date", str(DAY), "--store", str(tmp_path / "state"),
            "--handled", str(h), "--list", "review"]
    assert main(opts) == 1 and json.loads(capsys.readouterr().out)[0]["error"] == "missing_page"
    (tmp_path / str(DAY)).mkdir()
    (tmp_path / str(DAY) / "page-0001.json").write_bytes(_page(2))
    assert main(opts) == 0
    result, = json.loads(capsys.readouterr().out)
    assert result["stored"] == 2 and result["items"][0]["id"] == _item(1)["id"]
    assert main(opts) == 0 and json.loads(capsys.readouterr().out)[0]["added"] == 0
    path = tmp_path / "state" / "catalogue.sqlite3"
    original = path.read_bytes()
    assert main(["--saved", "--date", str(DAY), "--store", str(path.parent), "--list", "review"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["items"] == result["items"]
    assert original == path.read_bytes()
    with pytest.raises(source.Incomplete, match="no_saved_day"):
        main(["--saved", "--date", "2025-05-01", "--store", str(path.parent)])
    with pytest.raises(source.Incomplete, match="no_saved_catalogue"):
        main(["--saved", "--date", str(DAY), "--store", str(tmp_path / "absent")])


def test_single_writer_and_prior_nonempty_day(tmp_path):
    with store.writer(tmp_path) as db:
        with pytest.raises(source.Incomplete, match="writer_busy"), store.writer(tmp_path):
            pass
        old = DAY - timedelta(days=3)
        store.reconcile(db, old, lambda *_: _page(day=old), _none)
        assert worker.window(db, DAY) == [DAY, DAY + timedelta(days=1), DAY - timedelta(days=1), old]


def test_worker_only_opt_in_nonblocking_and_recovers_from_failure(tmp_path, monkeypatch):
    monkeypatch.delenv("AI_FILTER_SZSE_CATALOGUE", raising=False)
    monkeypatch.setenv("AI_FILTER_ROLE", "worker")
    monkeypatch.setenv("AI_FILTER_DB_PATH", str(tmp_path / "test.db"))
    assert not worker.start_if_enabled()
    monkeypatch.setenv("AI_FILTER_SZSE_CATALOGUE", "1")
    monkeypatch.setenv("AI_FILTER_ROLE", "web")
    assert not worker.start_if_enabled()
    monkeypatch.setenv("AI_FILTER_ROLE", "worker")
    thread = Mock()
    monkeypatch.setattr(worker.threading, "Thread", thread)
    assert worker.start_if_enabled() and not worker.start_if_enabled()
    thread.return_value.start.assert_called_once()
    monkeypatch.setattr(worker, "sync", Mock(side_effect=OSError()))
    worker._run(Path("unused"))
    thread.return_value.start.side_effect = RuntimeError()
    assert not worker.start_if_enabled() and not worker._running.locked()


def test_moved_id_cannot_silently_shrink_a_verified_day(tmp_path):
    with store.writer(tmp_path) as db:
        store.reconcile(db, DAY, lambda *_: _page(), _none)
        tomorrow = DAY + timedelta(days=1)
        note = store.reconcile(db, tomorrow, lambda *_: _page(day=tomorrow), _none)
        assert note["error"] == "id_day_conflict"
        assert store.summary(db, DAY)["stored"] == 1
        assert store.summary(db, tomorrow)["stored"] == 0
        assert db.execute("SELECT COUNT(*) FROM versions").fetchone()[0] == 1
        store.reconcile(db, DAY, lambda *_: _page(0), _none)
        moved = store.reconcile(db, tomorrow, lambda *_: _page(day=tomorrow), _none)
        assert moved["revised"] == 1 and moved["added"] == 0


def test_good_pages_after_a_gap_are_preserved(tmp_path):
    requests = []

    def fetch(day, page):
        requests.append(page)
        if page == 2 and len(requests) < 4:
            raise source.Incomplete("missing_page")
        return _page(110, page)

    with store.writer(tmp_path) as db:
        assert store.reconcile(db, DAY, fetch, _none)["missing_pages"] == [2]
        assert requests == [1, 2, 2, 3]
        assert store.reconcile(db, DAY, fetch, _none)["stored"] == 110
        assert requests[4:] == [1, 2, 1]


def test_secondary_title_checks_do_not_relabel_or_double_count_existing_cases(tmp_path, capsys):
    h = tmp_path / "known"
    h.write_text(digest(_item(0)["id"]) + "\n")
    rows = [_item(i, title=title) for i, title in enumerate([
        "甲公司：收到行政处罚决定书", "乙公司：立案调查及债务逾期",
        "丙公司：收到立案告知书", "丁公司：债务逾期和部分银行账户被冻结",
        "戊公司：控股子公司重大诉讼进展", "己公司：股东部分股份司法拍卖流拍",
        "庚公司：普通公告",
    ])]
    (tmp_path / str(DAY)).mkdir()
    (tmp_path / str(DAY) / "page-0001.json").write_bytes(_page(len(rows), rows=rows))
    opts = ["--date", str(DAY), "--store", str(tmp_path / "state")]
    assert main([*opts, "--offline", str(tmp_path), "--handled", str(h), "--list", "secondary"]) == 0
    note, = json.loads(capsys.readouterr().out)
    assert note["dispositions"] == {"catalogued": 5, "handled": 1, "review": 1}
    checks = {r["id"]: r["secondary_reasons"] for r in note["items"]}
    assert len(checks) == 4
    assert checks[rows[2]["id"]] == ["立案文书"]
    assert checks[rows[3]["id"]] == ["逾期", "账户冻结"]
    assert all(not r["submitted"] for r in note["items"])
    assert main([*opts, "--saved", "--list", "review"]) == 0
    result, = json.loads(capsys.readouterr().out)
    assert [r["id"] for r in result["items"]] == [rows[1]["id"]]


def test_reader_first_page_only_keeps_verified_public_fields(tmp_path, monkeypatch):
    from flask import Flask
    from routes import public_reading_routes as api
    from services import disclosure_digest as digest
    from datetime import datetime

    app = Flask(__name__)
    app.register_blueprint(api.public_reading_bp)
    directory = tmp_path / "reader"
    raw = b'{"events":[]}'
    monkeypatch.setenv("AI_FILTER_HOME_SNAPSHOT_DIR", str(directory))
    monkeypatch.setenv("AI_FILTER_HOME_PROJECTION", "1")
    monkeypatch.setattr(api, "_fetch_events", lambda *args: (200, raw, {}))
    day = datetime.now(source.BEIJING).date()
    with store.writer(tmp_path / "local") as db:
        assert digest.attach(raw) == raw
        store.reconcile(db, day, lambda *_: _page(2, day=day), _known)
        digest.publish(db)
        client = app.test_client()
        url = "/api/v1/radar"
        response = client.get(url + "?scope=mapped").get_json()
        review = response["disclosure_review"]
        assert review["items"] == [{"day": day.isoformat(), "id": _item(1)["id"], "title": _item(1)["title"]}]
        assert not review["partial"] and not review["truncated"]
        assert digest.attach(raw, clock=lambda: review["checked"] + 86401) == raw
        for query in ("?event_id=x", "?cursor=x"):
            assert client.get(url + query).data == raw
        monkeypatch.setattr(digest, "LIMIT", 1)
        store.reconcile(db, day, lambda *_: _page(2, day=day), _none)
        store.reconcile(db, day, lambda *_: b"{}", _none)
        digest.publish(db)
        report = client.get(url).get_json()["disclosure_review"]
        assert report["partial"] and report["truncated"] and len(report["items"]) == 1
        report["items"][0]["id"] = "https://invalid.example/"
        for invalid in (report, dict(report, private="ignored"), dict(report, checked=True)):
            (directory / digest.FILE).write_text(json.dumps(invalid))
            assert client.get(url).data == raw
