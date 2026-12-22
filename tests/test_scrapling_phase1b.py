"""Offline review of the incremental adapter after source recovery.

The first group uses prior review excerpts adapted for explicit writers.
The two supplemental groups are independent regressions written by Codex.
All network requests use local stubs.
"""
from __future__ import annotations

from datetime import datetime
import html as html_module
import json
import sqlite3
import threading

import feedparser
import pytest

from scripts import replay_scrapling_feeds as replay
from services import scrapling_feeds as feeds


def _now(text="2026-12-22T02:00:00+00:00"):
    return datetime.fromisoformat(text)


def _safe_mapping(**overrides):
    mapping = {
        "name": "safe-data",
        "listing_url": "https://s.example.org/list/index.html",
        "sample_html": "sample.html",
        "encoding": "utf-8",
        "timezone": "Asia/Shanghai",
        "item_selector": "div.list_conr > ul > li",
        "title_selector": ":scope > dt > a",
        "link_selector": ":scope > dt > a",
        "time_selector": "",
        "enabled": True,
        "listing_date_selector": ":scope > dd",
        "listing_date_format": "%Y-%m-%d",
    }
    mapping.update(overrides)
    return mapping


def _ndrc_mapping(**overrides):
    mapping = _safe_mapping(
        name="ndrc-notices",
        listing_url="https://n.example.org/list/index.html",
        item_selector="div.list > ul.u-list > li:not(.empty)",
        title_selector=":scope > a",
        link_selector=":scope > a",
        listing_date_selector=":scope > span",
        listing_date_format="%Y/%m/%d",
    )
    mapping.update(overrides)
    return mapping


def _write_config(tmp_path, mappings, name="sources.yaml"):
    path = tmp_path / name
    path.write_text(
        json.dumps({"version": 1, "sources": mappings}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def _safe_page(rows):
    items = []
    for row in rows:
        href, date_text, title = row
        date_html = "" if date_text is None else f"<dd>{date_text}</dd>"
        title_html = html_module.escape(title)
        items.append(f'<li><dt><a href="{href}">{title_html}</a></dt>{date_html}</li>')
    return f'<div class="list_conr"><ul>{"".join(items)}</ul></div>'.encode()


def _ndrc_page(rows):
    items = ['<li class="empty"></li>']
    for index, row in enumerate(rows, 1):
        href, date_text, title = row
        title_html = html_module.escape(title)
        items.append(
            f'<li><a href="{href}">{title_html}</a><span>{date_text}</span>'
            f'<div class="popbox"><a href="/comment/{index}.html">相关解读</a>'
            "</div></li>"
        )
    return f'<div class="list"><ul class="u-list">{"".join(items)}</ul></div>'.encode()


def _baseline_page(ids=("b01",), date_text="2026-12-22"):
    return _safe_page([(f"/test/{key}.html", date_text, f"合成演练 {key} & 示例") for key in ids])


def _state_path(tmp_path):
    return tmp_path / "state.db"


def _snapshot(tmp_path):
    return feeds.state_snapshot(_state_path(tmp_path), "safe-data")


def _collector():
    outputs = []

    def write_batch(batch_id, rss):
        outputs.append((batch_id, rss))

    return outputs, write_batch


@pytest.mark.parametrize(
    "bad_href",
    [
        "https://s.example.org/test/bad.html?token=SECRET_VALUE",
        "https://s.example.org/test/bad.html?sig=SECRET_VALUE",
        "https://s.example.org/test/bad.html?signature=SECRET_VALUE",
        "https://s.example.org/test/bad.html?api_key=SECRET_VALUE",
        "https://s.example.org/test/bad.html?auth_token=SECRET_VALUE",
        "https://user:SECRET_VALUE@s.example.org/test/bad.html",
    ],
)
def test_sensitive_links_rejected_without_leaking_values(tmp_path, bad_href):
    config = _write_config(tmp_path, [_safe_mapping()])
    state = _state_path(tmp_path)
    feeds.process_round(
        config, "safe-data", _baseline_page(("b01",)), now=_now(), state_path=state
    )
    page = _safe_page([
        ("/test/b01.html", "2026-12-22", "旧文"),
        (bad_href, "2026-12-22", "敏感链接"),
    ])
    result = feeds.process_round(
        config, "safe-data", page,
        now=_now("2026-12-22T03:00:00+00:00"), state_path=state,
    )
    assert result.status == "partial"
    assert result.matched == 2 and result.unrecognized == 1 and result.rss is None
    snap = _snapshot(tmp_path)
    assert snap["counts"] == {
        "baseline": 1, "pending": 0, "delivered": 0, "held": 0
    }
    assert b"SECRET_VALUE" not in state.read_bytes()
    assert "SECRET_VALUE" not in result.report_row().__repr__()


def test_same_day_tracking_duplicates_and_held_reasons(tmp_path):
    config = _write_config(tmp_path, [_safe_mapping()])
    state = _state_path(tmp_path)
    feeds.process_round(
        config, "safe-data", _baseline_page(("b01",)), now=_now(), state_path=state
    )
    rows = [
        ("/test/new01.html", "2026-12-22", "新增一"),
        ("/test/new01.html?utm_source=repeat", "2026-12-22", "重复"),
        ("/test/new02.html", None, "缺日"),
        ("/test/new03.html", "not-a-date", "无效日"),
        ("/test/new04.html", "2026-12-23", "未来日"),
        ("/test/new05.html", "2026-11-09", "历史回填"),
        ("/test/b01.html", "2026-12-22", "旧文"),
    ]
    output, writer = _collector()
    result = feeds.process_round(
        config, "safe-data", _safe_page(rows),
        now=_now("2026-12-22T03:00:00+00:00"), state_path=state,
        write_batch=writer,
    )
    assert output == [(result.batch_id, result.rss)]
    assert result.status == "delta"
    assert result.matched == 7 and result.duplicate == 1 and result.unrecognized == 0
    assert result.held_historical == 1 and result.pending_after_ack == 0
    parsed = feedparser.parse(result.rss)
    assert [entry.link for entry in parsed.entries] == [
        "https://s.example.org/test/new01.html"
    ]
    assert parsed.entries[0].get("published") is None
    snap = _snapshot(tmp_path)
    assert snap["held_reasons"] == {
        "historical": 1, "missing_date": 1, "invalid_date": 1, "future_date": 1
    }
    assert snap["counts"] == {"baseline": 1, "pending": 0, "delivered": 1, "held": 4}
    held_only = feeds.process_round(
        config, "safe-data",
        _safe_page([("/test/late2.html", "2026-11-09", "历史回填二")]),
        now=_now("2026-12-22T03:30:00+00:00"), state_path=state,
    )
    assert held_only.status == "held"
    assert held_only.held_historical == 1 and held_only.rss is None
    assert held_only.pending_after_ack == 0


def test_listing_date_wins_over_url_and_day_only_never_infers_pubdate(tmp_path):
    config = _write_config(tmp_path, [_ndrc_mapping()])
    state = _state_path(tmp_path)
    baseline = _ndrc_page([("/test/20261221/b01.html", "2026/12/22", "政策 b01")])
    first = feeds.process_round(
        config, "ndrc-notices", baseline, now=_now(), state_path=state
    )
    assert first.status == "baseline"
    page = _ndrc_page([
        ("/test/20261221/new01.html", "2026/12/22", "政策 new01"),
        ("/test/20261221/b01.html", "2026/12/22", "政策 b01"),
    ])
    output, writer = _collector()
    result = feeds.process_round(
        config, "ndrc-notices", page,
        now=_now("2026-12-22T02:30:00+00:00"), state_path=state,
        write_batch=writer,
    )
    assert output == [(result.batch_id, result.rss)]
    assert result.status == "delta"
    parsed = feedparser.parse(result.rss)
    assert len(parsed.entries) == 1
    assert parsed.entries[0].link == (
        "https://n.example.org/test/20261221/new01.html"
    )
    assert parsed.entries[0].get("published") is None
    conn = sqlite3.connect(state)
    try:
        row = conn.execute(
            "SELECT source_date, date_status, first_seen_at, published_at "
            "FROM items WHERE source=? AND link=?",
            (
                "ndrc-notices",
                "https://n.example.org/test/20261221/new01.html",
            ),
        ).fetchone()
    finally:
        conn.close()
    assert row == (
        "2026-12-22", "ok", "2026-12-22T02:30:00+00:00", None
    )
    old_today_url = _ndrc_page([
        ("/test/20261222/old.html", "2026/11/09", "旧文伪装"),
        ("/test/20261221/b01.html", "2026/12/22", "政策 b01"),
    ])
    held = feeds.process_round(
        config, "ndrc-notices", old_today_url,
        now=_now("2026-12-22T03:00:00+00:00"), state_path=state,
    )
    assert held.status == "held" and held.held_historical == 1 and held.rss is None


def test_burst_delivers_eight_then_two_then_zero_across_restart(tmp_path):
    config = _write_config(tmp_path, [_safe_mapping()])
    state = _state_path(tmp_path)
    feeds.process_round(
        config, "safe-data", _baseline_page(("b01",)), now=_now(), state_path=state
    )
    rows = [
        (f"/test/x{index:02d}.html", "2026-12-22", f"突发 x{index:02d}")
        for index in range(1, 11)
    ] + [("/test/b01.html", "2026-12-22", "旧文")]
    outputs = []
    first = feeds.process_round(
        config, "safe-data", _safe_page(rows),
        now=_now("2026-12-22T03:30:00+00:00"), state_path=state,
        write_batch=lambda batch_id, rss: outputs.append((batch_id, rss)),
    )
    assert first.status == "delta" and first.pending_after_ack == 2
    assert len(feedparser.parse(first.rss).entries) == 8
    assert [entry.link.rsplit("/", 1)[-1] for entry in feedparser.parse(first.rss).entries] == [
        f"x{index:02d}.html" for index in range(1, 9)
    ]
    snap = _snapshot(tmp_path)
    assert snap["counts"]["pending"] == 2 and snap["open_batch_id"] is None
    second = feeds.process_round(
        config, "safe-data", _safe_page(rows),
        now=_now("2026-12-22T04:00:00+00:00"), state_path=state,
        write_batch=lambda batch_id, rss: outputs.append((batch_id, rss)),
    )
    assert second.status == "delta" and second.pending_after_ack == 0
    assert second.batch_id != first.batch_id
    entries = feedparser.parse(second.rss).entries
    assert [entry.link.rsplit("/", 1)[-1] for entry in entries] == ["x09.html", "x10.html"]
    assert all(entry.get("published") is None for entry in entries)
    third = feeds.process_round(
        config, "safe-data", _safe_page(rows),
        now=_now("2026-12-22T04:30:00+00:00"), state_path=state,
    )
    assert third.status == "unchanged" and third.rss is None
    assert len(outputs) == 2
    snap = _snapshot(tmp_path)
    assert snap["counts"] == {"baseline": 1, "pending": 0, "delivered": 10, "held": 0}


def test_writer_failure_and_post_write_crash_retry_same_batch(tmp_path, monkeypatch):
    config = _write_config(tmp_path, [_safe_mapping()])
    state = _state_path(tmp_path)
    feeds.process_round(
        config, "safe-data", _baseline_page(("b01",)), now=_now(), state_path=state
    )
    page = _safe_page([
        ("/test/n01.html", "2026-12-22", "新增一"),
        ("/test/n02.html", "2026-12-22", "新增二"),
    ])
    attempted = []

    def failing_write(batch_id, rss):
        attempted.append(batch_id)
        raise OSError("disk full")

    with pytest.raises(OSError):
        feeds.process_round(
            config, "safe-data", page,
            now=_now("2026-12-22T03:00:00+00:00"), state_path=state,
            write_batch=failing_write,
        )
    snap = _snapshot(tmp_path)
    assert snap["counts"]["pending"] == 2
    assert snap["open_batch_id"] is not None
    assert snap["open_batch_id"] == attempted[0]
    output, writer = _collector()
    retry = feeds.process_round(
        config, "safe-data", page,
        now=_now("2026-12-22T03:10:00+00:00"), state_path=state,
        write_batch=writer,
    )
    assert output == [(retry.batch_id, retry.rss)]
    assert retry.status == "delta" and retry.batch_id == attempted[0]
    assert retry.pending_after_ack == 0
    snap = _snapshot(tmp_path)
    assert snap["counts"]["pending"] == 0 and snap["open_batch_id"] is None

    next_page = _safe_page([
        ("/test/n03.html", "2026-12-22", "新增三"),
        ("/test/n01.html", "2026-12-22", "已有"),
    ])
    real_ack = feeds._acknowledge_batch
    ack_calls = []

    def flaky_ack(*args, **kwargs):
        ack_calls.append(args)
        if len(ack_calls) == 1:
            raise RuntimeError("simulated crash after write")
        return real_ack(*args, **kwargs)

    monkeypatch.setattr(feeds, "_acknowledge_batch", flaky_ack)
    written = []
    with pytest.raises(RuntimeError):
        feeds.process_round(
            config, "safe-data", next_page,
            now=_now("2026-12-22T04:00:00+00:00"), state_path=state,
            write_batch=lambda batch_id, rss: written.append((batch_id, rss)),
        )
    assert len(written) == 1
    snap = _snapshot(tmp_path)
    assert snap["counts"]["pending"] == 1
    assert snap["open_batch_id"] == written[0][0]
    retry2 = feeds.process_round(
        config, "safe-data", next_page,
        now=_now("2026-12-22T04:10:00+00:00"), state_path=state,
        write_batch=lambda batch_id, rss: written.append((batch_id, rss)),
    )
    assert retry2.batch_id == written[0][0]
    assert written[1][0] == written[0][0]
    assert retry2.pending_after_ack == 0
    assert feeds.process_round(
        config, "safe-data", next_page,
        now=_now("2026-12-22T04:20:00+00:00"), state_path=state,
    ).status == "unchanged"


def test_partial_empty_and_all_invalid_do_not_advance_state(tmp_path):
    config = _write_config(tmp_path, [_safe_mapping()])
    state = _state_path(tmp_path)
    feeds.process_round(
        config, "safe-data", _baseline_page(("b01",)), now=_now(), state_path=state
    )
    partial_page = _safe_page([
        ("/test/recover.html", "2026-12-22", "恢复项"),
        ("https://outside.example.org/test/bad.html", "2026-12-22", "越域"),
        ("/test/b01.html", "2026-12-22", "旧文"),
    ])
    partial = feeds.process_round(
        config, "safe-data", partial_page,
        now=_now("2026-12-22T03:00:00+00:00"), state_path=state,
    )
    assert partial.status == "partial"
    assert partial.matched == 3 and partial.unrecognized == 1 and partial.duplicate == 0
    assert partial.rss is None
    snap = _snapshot(tmp_path)
    assert snap["counts"] == {"baseline": 1, "pending": 0, "delivered": 0, "held": 0}
    output, writer = _collector()
    recover = feeds.process_round(
        config, "safe-data",
        _safe_page([
            ("/test/recover.html", "2026-12-22", "恢复项"),
            ("/test/b01.html", "2026-12-22", "旧文"),
        ]),
        now=_now("2026-12-22T03:30:00+00:00"), state_path=state,
        write_batch=writer,
    )
    assert output == [(recover.batch_id, recover.rss)]
    assert recover.status == "delta"
    assert [entry.link for entry in feedparser.parse(recover.rss).entries] == [
        "https://s.example.org/test/recover.html"
    ]
    empty = feeds.process_round(
        config, "safe-data", b"<html><body></body></html>",
        now=_now("2026-12-22T04:00:00+00:00"), state_path=state,
    )
    assert empty.status == "error" and empty.matched == 0 and empty.rss is None
    all_bad = feeds.process_round(
        config, "safe-data",
        _safe_page([("https://outside.example.org/x.html", "2026-12-22", "坏行")]),
        now=_now("2026-12-22T04:10:00+00:00"), state_path=state,
    )
    assert all_bad.status == "error"
    assert all_bad.unrecognized == 1 and all_bad.rss is None
    snap = _snapshot(tmp_path)
    assert snap["counts"]["delivered"] == 1


def test_run_live_round_combines_schedule_and_round(tmp_path, monkeypatch):
    config = _write_config(tmp_path, [_safe_mapping()])
    state = _state_path(tmp_path)
    payloads = [_baseline_page(("b01",))]

    def fake_fetch(*args, **kwargs):
        return payloads.pop(0)

    monkeypatch.setattr(feeds, "fetch_feed", fake_fetch)
    now = _now("2026-12-22T01:00:00+00:00")
    first = feeds.run_live_round(
        config, "safe-data", state_path=state, now=now,
        random_source=lambda: 0, policy=feeds.RateLimitPolicy(0, 0, 3, 60),
    )
    assert first.status == "baseline"
    payloads.append(_safe_page([
        ("/test/live-new.html", "2026-12-22", "实时新增"),
        ("/test/b01.html", "2026-12-22", "旧文"),
    ]))
    output, writer = _collector()
    second = feeds.run_live_round(
        config, "safe-data", state_path=state, now=now,
        random_source=lambda: 0, policy=feeds.RateLimitPolicy(0, 0, 3, 60),
        write_batch=writer,
    )
    assert output == [(second.batch_id, second.rss)]
    assert second.status == "delta" and second.rss


def test_corrupt_state_raises_without_writing_output(tmp_path):
    config = _write_config(tmp_path, [_safe_mapping()])
    state = _state_path(tmp_path)
    state.write_bytes(b"not a sqlite database")
    before = state.read_bytes()
    written = []
    with pytest.raises(feeds.ProbeError, match="state file invalid"):
        feeds.process_round(
            config, "safe-data", _baseline_page(),
            now=_now(), state_path=state,
            write_batch=lambda batch_id, rss: written.append((batch_id, rss)),
        )
    assert written == []
    assert state.read_bytes() == before
    dump = tmp_path / "broken.sqlite"
    conn = sqlite3.connect(dump)
    conn.execute("CREATE TABLE unrelated (id INTEGER)")
    conn.execute("PRAGMA user_version=1")
    conn.commit()
    conn.close()
    with pytest.raises(feeds.ProbeError, match="state file invalid"):
        feeds.process_round(
            config, "safe-data", _baseline_page(),
            now=_now(), state_path=dump,
        )


def test_concurrent_runs_deliver_once(tmp_path):
    config = _write_config(tmp_path, [_safe_mapping()])
    state = _state_path(tmp_path)
    feeds.process_round(
        config, "safe-data", _baseline_page(("b01",)), now=_now(), state_path=state
    )
    page = _safe_page([
        ("/test/c01.html", "2026-12-22", "并发新增"),
        ("/test/b01.html", "2026-12-22", "旧文"),
    ])
    barrier = threading.Barrier(2)
    outputs = []
    results = []
    errors = []
    guard = threading.Lock()

    def worker():
        try:
            barrier.wait(timeout=5)
            result = feeds.process_round(
                config, "safe-data", page,
                now=_now("2026-12-22T03:00:00+00:00"), state_path=state,
                write_batch=lambda batch_id, rss: outputs.append((batch_id, rss)),
            )
            with guard:
                results.append(result)
        except Exception as exc:  # pragma: no cover - diagnostic path
            with guard:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert errors == []
    assert len(outputs) == 1
    assert sorted(result.status for result in results) == ["delta", "unchanged"]
    assert _snapshot(tmp_path)["counts"]["delivered"] == 1


def test_replay_cli_is_local_only_and_reports_missing_samples(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        feeds, "fetch_feed", lambda *a, **k: pytest.fail("replay must not fetch")
    )
    config = _write_config(tmp_path, [_safe_mapping()])
    sample_dir = tmp_path / "samples"
    sample_dir.mkdir()
    base = sample_dir / "01.html"
    base.write_bytes(_baseline_page(("b01",)))
    delta = sample_dir / "02.html"
    delta.write_bytes(_safe_page([
        ("/test/c01.html", "2026-12-22", "新增"),
        ("/test/b01.html", "2026-12-22", "旧文"),
    ]))
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(
        "\n".join([
            json.dumps({"at": "2026-12-22T01:00:00+00:00", "html": "samples/01.html"}),
            json.dumps({"at": "2026-12-22T02:00:00+00:00", "html": "samples/02.html"}),
        ]) + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    state = tmp_path / "state.db"
    code = replay.main([
        "--config", str(config), "--source", "safe-data",
        "--state", str(state), "--output-dir", str(out),
        "--manifest", str(manifest),
    ])
    assert code == 0
    rows = [json.loads(line) for line in (out / "report.jsonl").read_text().splitlines()]
    assert [row["status"] for row in rows] == ["baseline", "delta"]
    assert sorted(path.name for path in (out / "rss").iterdir()) == ["safe-data-02.xml"]
    capsys.readouterr()
    missing = tmp_path / "missing.jsonl"
    missing.write_text(json.dumps({"at": "2026-12-22T01:00:00+00:00", "html": "nope.html"}))
    code = replay.main([
        "--config", str(config), "--source", "safe-data",
        "--state", str(tmp_path / "state2.db"), "--output-dir", str(tmp_path / "out2"),
        "--manifest", str(missing),
    ])
    assert code == 1
    assert "sample could not be read" in capsys.readouterr().err


def test_replay_concurrent_same_source_uses_atomic_output_lock(tmp_path, monkeypatch):
    config = _write_config(tmp_path, [_safe_mapping()])
    state = _state_path(tmp_path)
    feeds.process_round(
        config, "safe-data", _baseline_page(("b01",)), now=_now(), state_path=state
    )
    html_path = tmp_path / "page.html"
    html_path.write_text(
        _safe_page([
            ("/test/b01.html", "2026-12-22", "旧文"),
            *[(f"/test/x{i:02d}.html", "2026-12-22", f"突发 x{i:02d}")
              for i in range(1, 11)],
        ]).decode(),
        encoding="utf-8",
    )
    manifest = tmp_path / "rounds.jsonl"
    manifest.write_text(
        json.dumps({"at": _now().isoformat(), "html": "page.html"}) + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    barrier = threading.Barrier(2)
    original_check = replay._report_has_source

    def synchronized_check(*args, **kwargs):
        result = original_check(*args, **kwargs)
        try:
            barrier.wait(timeout=1.0)
        except threading.BrokenBarrierError:
            pass
        return result

    monkeypatch.setattr(replay, "_report_has_source", synchronized_check)

    def run(_):
        try:
            return replay.run_replay(config, "safe-data", state, out, manifest)
        except feeds.ProbeError:
            return 0

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, range(2)))
    assert sum(results) >= 1
    snap = _snapshot(tmp_path)["counts"]
    import xml.etree.ElementTree as ET
    links = [
        node.text
        for path in (out / "rss").glob("*.xml")
        for node in ET.parse(path).findall("channel/item/link")
    ]
    assert snap["delivered"] == len(set(links)) == len(links) == 8
    assert snap["delivered"] + snap["pending"] == 10


def test_replay_existing_output_retry_is_idempotent_or_conflicts_safely(
    tmp_path, monkeypatch
):
    config = _write_config(tmp_path, [_safe_mapping()])
    manifest = tmp_path / "rounds.jsonl"
    page_path = tmp_path / "page.html"
    page_path.write_text(
        _safe_page([
            ("/test/b01.html", "2026-12-22", "旧文"),
            ("/test/n01.html", "2026-12-22", "新增"),
        ]).decode(),
        encoding="utf-8",
    )
    manifest.write_text(
        json.dumps({"at": _now().isoformat(), "html": "page.html"}) + "\n",
        encoding="utf-8",
    )
    # a) crash after file write, before ack -> retry same batch/file succeeds.
    state_a, out_a = tmp_path / "state-a.db", tmp_path / "out-a"
    feeds.process_round(
        config, "safe-data", _baseline_page(("b01",)), now=_now(), state_path=state_a
    )
    real_ack = feeds._acknowledge_batch
    monkeypatch.setattr(
        feeds, "_acknowledge_batch",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("crash before ack")),
    )
    with pytest.raises(RuntimeError):
        replay.run_replay(config, "safe-data", state_a, out_a, manifest)
    xml_path = out_a / "rss" / "safe-data-01.xml"
    first_bytes = xml_path.read_bytes()
    assert not (out_a / "report.jsonl").exists()
    monkeypatch.setattr(feeds, "_acknowledge_batch", real_ack)
    assert replay.run_replay(config, "safe-data", state_a, out_a, manifest) == 1
    assert xml_path.read_bytes() == first_bytes
    assert feeds.state_snapshot(state_a, "safe-data")["counts"]["delivered"] == 1
    # b) crash after ack, before report -> retry refuses to overwrite report gap.
    state_b, out_b = tmp_path / "state-b.db", tmp_path / "out-b"
    feeds.process_round(
        config, "safe-data", _baseline_page(("b01",)), now=_now(), state_path=state_b
    )
    real_report = replay._write_report_row
    calls = {"n": 0}

    def flaky_report(path, row):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("report write failed")
        return real_report(path, row)

    monkeypatch.setattr(replay, "_write_report_row", flaky_report)
    with pytest.raises(OSError):
        replay.run_replay(config, "safe-data", state_b, out_b, manifest)
    xml_b = out_b / "rss" / "safe-data-01.xml"
    printed = xml_b.read_bytes()
    assert feeds.state_snapshot(state_b, "safe-data")["counts"]["delivered"] == 1
    monkeypatch.setattr(replay, "_write_report_row", real_report)
    with pytest.raises(feeds.ProbeError, match="RSS output conflict"):
        replay.run_replay(config, "safe-data", state_b, out_b, manifest)
    assert xml_b.read_bytes() == printed
    # c) pre-existing different file for the round prevents ack.
    state_c, out_c = tmp_path / "state-c.db", tmp_path / "out-c"
    feeds.process_round(
        config, "safe-data", _baseline_page(("b01",)), now=_now(), state_path=state_c
    )
    rss_dir = out_c / "rss"
    rss_dir.mkdir(parents=True)
    (rss_dir / "safe-data-01.xml").write_bytes(b"existing different file")
    with pytest.raises(feeds.ProbeError, match="RSS output conflict"):
        replay.run_replay(config, "safe-data", state_c, out_c, manifest)
    assert (rss_dir / "safe-data-01.xml").read_bytes() == (
        b"existing different file"
    )
    assert feeds.state_snapshot(state_c, "safe-data")["counts"]["pending"] == 1


@pytest.mark.parametrize("entry", [feeds.attempt_live_fetch, feeds.run_live_round])
def test_explicit_empty_replay_fetcher_never_uses_default(tmp_path, monkeypatch, entry):
    """An exhausted callable replay queue is still the selected transport."""
    config = _write_config(tmp_path, [_safe_mapping()])
    calls = []

    class ReplayQueue(list):
        def __call__(self, url, *args, **kwargs):
            calls.append("replay")
            if not self:
                raise TimeoutError("synthetic replay exhausted")
            return self.pop(0)

    def default_stub(*args, **kwargs):
        calls.append("default")
        raise TimeoutError("synthetic default")

    monkeypatch.setattr(feeds, "fetch_feed", default_stub)
    result = entry(
        config, "safe-data", now=_now(), state_path=tmp_path / "isolated.db",
        fetch_fn=ReplayQueue(), random_source=lambda: 0,
    )
    assert calls == ["replay"]
    assert result.status == "error"
    assert result.error_category == "timeout"


# New independent checks for incremental behavior after recovery.
def _start_review(tmp_path, **settings):
    config = _write_config(tmp_path, [_safe_mapping(**settings)])
    state = _state_path(tmp_path)
    observed, writer = _collector()

    def process(page, *, when=None, sink=writer):
        return feeds.process_round(
            config, "safe-data", page, now=when or _now(), state_path=state, write_batch=sink,
        )

    assert process(_baseline_page()).status == "baseline"
    assert observed == []
    return process, observed


def test_review_rss_coverage_and_identity(tmp_path):
    from services.publisher_feeds import publisher_source_coverage

    process, observed = _start_review(tmp_path)
    result = process(_baseline_page(("b01", "b02", "b02")))
    assert observed == [(result.batch_id, result.rss)]
    parsed = feedparser.parse(result.rss)
    assert not parsed.bozo and len(parsed.entries) == 1
    item = parsed.entries[0]
    assert item.link == item.id == "https://s.example.org/test/b02.html"
    assert "published" not in item
    assert result.duplicate == 1
    assert publisher_source_coverage(parsed)["source_unrecognized"] == result.unrecognized == 0


def test_review_failed_decode_preserves_successful_state(tmp_path):
    process, observed = _start_review(tmp_path)
    before = _snapshot(tmp_path)
    result = process(b"\xff\xfe\xff")
    assert result.status == "error"
    assert observed == [] and _snapshot(tmp_path) == before


def test_review_first_page_baselines_all_links(tmp_path):
    config = _write_config(tmp_path, [_safe_mapping()])
    ids = tuple(f"id-{i}" for i in range(20))
    observed, write = _collector()
    for keys, expected in [(ids, "baseline"), (ids[::-1], "unchanged")]:
        result = feeds.process_round(
            config, "safe-data", _baseline_page(keys), now=_now(),
            state_path=_state_path(tmp_path), write_batch=write,
        )
        assert result.status == expected and result.matched == 20
    assert _snapshot(tmp_path)["counts"]["baseline"] == 20 and not observed


def test_review_partial_page_keeps_pending_items(tmp_path):
    process, observed = _start_review(tmp_path)
    ids = tuple(f"n{i}" for i in range(10))
    assert process(_baseline_page(ids)).pending_after_ack == 2
    before = _snapshot(tmp_path)
    mixed = _safe_page([
        ("/new", "2026-12-22", "New"),
        ("https://other.example.org/not-in-list", "2026-12-22", "Foreign"),
    ])
    result = process(mixed)
    assert result.status == "partial" and result.unrecognized == 1
    assert result.pending_after_ack == 2 and len(observed) == 1
    assert _snapshot(tmp_path) == before


def test_review_pending_delivery_survives_midnight(tmp_path):
    process, observed = _start_review(tmp_path)
    assert process(_baseline_page(tuple(f"n{i}" for i in range(10)))).pending_after_ack == 2
    after = process(_baseline_page(), when=_now("2026-12-22T16:00:01+00:00"))
    assert after.pending_after_ack == 0 and len(observed) == 2
    assert [e.link.rsplit("/", 1)[-1] for e in feedparser.parse(after.rss).entries] == [
        "n8.html", "n9.html",
    ]
    assert _snapshot(tmp_path)["counts"]["delivered"] == 10


def test_review_writer_required_to_confirm(tmp_path):
    process, observed = _start_review(tmp_path)
    with pytest.raises(feeds.ProbeError, match="write_batch is required"):
        process(_baseline_page(("fresh",)), sink=None)
    before = _snapshot(tmp_path)
    assert before["counts"]["delivered"] == 0 and before["counts"]["pending"] == 1
    result = process(_baseline_page())
    assert result.batch_id == before["open_batch_id"]
    assert observed == [(result.batch_id, result.rss)] and result.pending_after_ack == 0


@pytest.mark.parametrize("key", ["token", "signature"])
def test_review_reject_sensitive_listing_before_state_or_fetch(tmp_path, key):
    url = f"https://s.example.org/list/index.html?{key}=SYNTHETIC_ONLY"
    config = _write_config(tmp_path, [_safe_mapping(listing_url=url)])
    state = _state_path(tmp_path)
    with pytest.raises(feeds.ProbeError, match="listing URL is not allowed") as failure:
        feeds.run_live_round(config, "safe-data", state_path=state, now=_now(),
                             fetch_fn=lambda *a, **kw: pytest.fail("unexpected download"))
    assert "SYNTHETIC_ONLY" not in str(failure.value)
    assert not state.exists()
    with pytest.raises(feeds.ProbeError, match="listing URL is not allowed"):
        feeds.process_round(config, "safe-data", _baseline_page(), state_path=state, now=_now())
    assert not state.exists()


def test_review_binding_includes_host_path_and_query(tmp_path):
    process, observed = _start_review(tmp_path)
    with pytest.raises(feeds.ProbeError, match="write_batch is required"):
        process(_baseline_page(("pending",)), sink=None)
    before = _snapshot(tmp_path)
    for endpoint in (
        "https://s.example.org/list/other.html",
        "https://n.example.org/list/index.html",
        "https://s.example.org/list/index.html?page=2",
    ):
        _write_config(tmp_path, [_safe_mapping(listing_url=endpoint)])
        with pytest.raises(feeds.ProbeError, match="source endpoint mismatch"):
            process(_baseline_page(("other",)))
        assert not observed and _snapshot(tmp_path) == before
    _write_config(tmp_path, [_safe_mapping()])
    assert process(_baseline_page()).batch_id == before["open_batch_id"]


def test_review_version_one_state_cannot_silently_rebaseline(tmp_path):
    state = _state_path(tmp_path)
    with sqlite3.connect(state) as db:
        db.execute("PRAGMA user_version=1")
        db.execute("CREATE TABLE source_state(source TEXT PRIMARY KEY)")
    prior = state.read_bytes()
    config = _write_config(tmp_path, [_safe_mapping()])
    with pytest.raises(feeds.ProbeError, match="state file invalid"):
        feeds.process_round(config, "safe-data", _baseline_page(), state_path=state, now=_now())
    assert state.read_bytes() == prior


@pytest.mark.parametrize("fmt", ["", "%Y-%m-%d"])
def test_review_date_only_remains_without_clock(tmp_path, fmt):
    process, observed = _start_review(tmp_path, time_selector=":scope > dd", time_format=fmt)
    process(_baseline_page(("new",)))
    assert b"<pubDate>" not in observed[0][1]
    with sqlite3.connect(_state_path(tmp_path)) as db:
        assert db.execute("SELECT source_date, published_at FROM items WHERE state='delivered'").fetchone() == (
            "2026-12-22", None,
        )


def test_review_explicit_midnight_is_not_a_missing_timestamp(tmp_path):
    process, observed = _start_review(
        tmp_path, time_selector=":scope > dt > time", time_format="%Y-%m-%d %H:%M",
    )
    page = _baseline_page(("midnight",)).replace(
        b"</dt>", b"<time>2026-12-22 00:00</time></dt>"
    )
    process(page)
    parsed = feedparser.parse(observed[0][1])
    assert parsed.entries[0].published_parsed[:6] == (2026, 12, 21, 16, 0, 0)


# Codex supplemental regressions for the recovered transport. All requests are simulated.
@pytest.fixture
def offline_fetch_only(monkeypatch):
    def reject_network(*args, **kwargs):
        pytest.fail("unexpected real transport")

    monkeypatch.setattr(feeds, "fetch_feed", reject_network)
    return reject_network


def _crawl_at(tmp_path, seconds, fetch_fn, *, name="safe-data", download_only=False, jitter=0):
    from datetime import timedelta

    entry = feeds.attempt_live_fetch if download_only else feeds.run_live_round
    return entry(
        tmp_path / "sources.yaml", name, state_path=_state_path(tmp_path),
        now=_now() + timedelta(seconds=seconds), random_source=lambda: jitter,
        fetch_fn=fetch_fn,
    )


def _timeout_fetch(*args, **kwargs):
    raise TimeoutError("simulated timeout")


def _page_fetch(*args, **kwargs):
    return _baseline_page()


def test_offline_legacy_disabled_never_touch_state(tmp_path, offline_fetch_only):
    legacy = _safe_mapping()
    del legacy["enabled"]
    for mapping in (legacy, _safe_mapping(enabled=False)):
        config = _write_config(tmp_path, [mapping])
        for entry in (feeds.attempt_live_fetch, feeds.run_live_round):
            with pytest.raises(feeds.ProbeError, match="not enabled"):
                entry(config, "safe-data", now=_now(), state_path=_state_path(tmp_path))
        with pytest.raises(feeds.ProbeError, match="not enabled"):
            feeds.process_round(
                config, "safe-data", _baseline_page(), now=_now(), state_path=_state_path(tmp_path)
            )
        assert not list(tmp_path.glob("state.db*"))


def test_offline_unknown_ambiguous_or_unmatched_source_never_fetches(tmp_path, offline_fetch_only):
    safe = _safe_mapping()
    ndrc = _ndrc_mapping()
    cases = [
        ([], "safe-data", None),
        ([safe], "missing", None),
        ([safe], None, None),
        ([safe, _ndrc_mapping(name="safe-data")], "safe-data", None),
        ([safe, _safe_mapping(name="mirror")], "safe-data", None),
        ([safe, ndrc], "safe-data", ndrc["listing_url"]),
        ([safe], None, ndrc["listing_url"]),
    ]
    for mappings, name, target in cases:
        config = _write_config(tmp_path, mappings)
        with pytest.raises(feeds.ProbeError):
            feeds.run_live_round(
                config, name, target_url=target, state_path=_state_path(tmp_path), now=_now()
            )
        assert not list(tmp_path.glob("state.db*"))


def test_offline_single_endpoint_budget_and_jitter(tmp_path, offline_fetch_only):
    safe = _safe_mapping()
    _write_config(tmp_path, [safe, _ndrc_mapping()])
    calls = []

    def observe(url, timeout, *, max_attempts, cfg):
        calls.append((url, timeout, max_attempts, cfg))
        return _baseline_page()

    first = _crawl_at(tmp_path, 0, observe, download_only=True, jitter=0.5)
    assert first.attempted and first.payload == _baseline_page()
    early = _crawl_at(tmp_path, 929, observe, download_only=True)
    assert early.status == "skipped" and not early.attempted
    assert _crawl_at(tmp_path, 930, observe, download_only=True).attempted
    url = safe["listing_url"]
    assert calls == [(url, 6, 1, {"feeds": [{"url": url}]})] * 2


def test_offline_transport_pause_reopens_once_then_recovers(tmp_path, offline_fetch_only):
    _write_config(tmp_path, [_safe_mapping()])
    for number, offset in enumerate((0, 900, 1800), 1):
        result = _crawl_at(tmp_path, offset, _timeout_fetch)
        assert result.status == "error" and result.error_category == "timeout"
        assert _snapshot(tmp_path)["consecutive_failures"] == number
    assert _crawl_at(tmp_path, 5399, offline_fetch_only).status == "skipped"
    assert _crawl_at(tmp_path, 5400, _timeout_fetch).status == "error"
    assert _crawl_at(tmp_path, 5400, offline_fetch_only).status == "skipped"
    assert _crawl_at(tmp_path, 8999, offline_fetch_only).status == "skipped"
    assert _crawl_at(tmp_path, 9000, _page_fetch).status == "baseline"
    snap = _snapshot(tmp_path)
    assert snap["consecutive_failures"] == 0 and snap["paused_until"] is None


def test_offline_error_categories_per_source(tmp_path, offline_fetch_only):
    from urllib.error import HTTPError

    from utils.helpers import mark_feed_fetch_phase, mark_feed_fetch_status

    def fake(url, *args, **kwargs):
        if category.startswith("http_"):
            raise HTTPError(url, int(category[-3:]), "synthetic private detail", None, None)
        if category == "dns_rejected":
            mark_feed_fetch_phase("dns")
            raise PermissionError("synthetic private detail")
        if category == "redirect_rejected":
            mark_feed_fetch_status(302)
            raise PermissionError("synthetic private detail")
        return b"x" * (2 * 1024 * 1024 + 1)

    def other_page(*args, **kwargs):
        return _ndrc_page([("/item.html", "2026/12/22", "second source")])

    for category in ("http_403", "http_429", "dns_rejected", "redirect_rejected", "size_limit"):
        case = tmp_path / category
        case.mkdir()
        _write_config(case, [_safe_mapping(), _ndrc_mapping()])
        result = _crawl_at(case, 0, fake)
        assert result.status == "error" and result.error_category == category
        assert "synthetic private detail" not in repr(result)
        assert _crawl_at(case, 0, other_page, name="ndrc-notices").status == "baseline"
        assert _snapshot(case)["consecutive_failures"] == 1
        other = feeds.state_snapshot(_state_path(case), "ndrc-notices")
        assert other["consecutive_failures"] == 0 and other["baseline_established"]


def test_offline_disabled_source_resumes_with_existing_baseline(tmp_path, offline_fetch_only):
    config = _write_config(tmp_path, [_safe_mapping(), _ndrc_mapping()])
    outputs, writer = _collector()

    def process(name, page):
        return feeds.process_round(
            config, name, page, now=_now(), state_path=_state_path(tmp_path), write_batch=writer
        )

    assert process("safe-data", _baseline_page()).status == "baseline"
    assert process("ndrc-notices", _ndrc_page([("/a", "2026/12/22", "A")])).status == "baseline"
    saved = _snapshot(tmp_path)
    _write_config(tmp_path, [_safe_mapping(enabled=False), _ndrc_mapping()])
    with pytest.raises(feeds.ProbeError, match="not enabled"):
        process("safe-data", _baseline_page(("b01", "new")))
    assert process("ndrc-notices", _ndrc_page([("/b", "2026/12/22", "B")])).status == "delta"
    assert saved == _snapshot(tmp_path)
    _write_config(tmp_path, [_safe_mapping(), _ndrc_mapping()])
    assert process("safe-data", _baseline_page(("b01", "new"))).status == "delta"
    assert process("safe-data", _baseline_page(("b01", "new"))).status == "unchanged"
    assert [feedparser.parse(xml).entries[0].link for _, xml in outputs] == [
        "https://n.example.org/b", "https://s.example.org/test/new.html"
    ]


def test_offline_empty_rounds_and_timeout_share_failure_counter(tmp_path, offline_fetch_only):
    _write_config(tmp_path, [_safe_mapping()])
    assert _crawl_at(tmp_path, 0, _page_fetch).status == "baseline"
    success = _snapshot(tmp_path)["last_success_at"]

    def empty(*args, **kwargs):
        return b"<html></html>"

    for i, fetch in enumerate((empty, _timeout_fetch, empty), 1):
        assert _crawl_at(tmp_path, 900 * i, fetch).status == "error"
        snapshot = _snapshot(tmp_path)
        assert snapshot["consecutive_failures"] == i and snapshot["last_success_at"] == success
    assert _crawl_at(tmp_path, 3600, offline_fetch_only).status == "skipped"
    assert _crawl_at(tmp_path, 6300, _page_fetch).status == "unchanged"
    assert _snapshot(tmp_path)["consecutive_failures"] == 0


def test_offline_download_without_parsing_preserves_failures(tmp_path, offline_fetch_only):
    _write_config(tmp_path, [_safe_mapping()])
    assert _crawl_at(tmp_path, 0, _timeout_fetch).status == "error"
    assert _crawl_at(tmp_path, 900, _page_fetch, download_only=True).status == "success"
    snapshot = _snapshot(tmp_path)
    assert snapshot["consecutive_failures"] == 1
    assert snapshot["last_success_at"] is None and not snapshot["baseline_established"]
    assert _crawl_at(tmp_path, 900, offline_fetch_only).status == "skipped"


def test_offline_partial_rounds_preserve_last_success_and_back_off(tmp_path, offline_fetch_only):
    _write_config(tmp_path, [_safe_mapping()])
    assert _crawl_at(tmp_path, 0, _page_fetch).status == "baseline"
    saved = _snapshot(tmp_path)

    def partial(*args, **kwargs):
        return _safe_page([
            ("/new", "2026-12-22", "new"),
            ("https://other.example.org/test", "2026-12-22", "out of scope"),
        ])

    for i in range(1, 4):
        result = _crawl_at(tmp_path, i * 900, partial)
        assert result.status == "partial" and result.unrecognized == 1 and result.rss is None
        current = _snapshot(tmp_path)
        assert current["last_success_at"] == saved["last_success_at"]
        assert current["counts"] == saved["counts"] and current["consecutive_failures"] == i
    assert _crawl_at(tmp_path, 3600, offline_fetch_only).status == "skipped"


def test_offline_public_query_kept_in_channel_and_guid(tmp_path):
    url = "https://s.example.org/list/index.html?page=1&id=7"
    config = _write_config(tmp_path, [_safe_mapping(listing_url=url)])
    outputs, writer = _collector()
    for page in (_baseline_page(), _safe_page([("/test?id=8", "2026-12-22", "new")])):
        feeds.process_round(
            config, "safe-data", page, now=_now(), state_path=_state_path(tmp_path), write_batch=writer
        )
    assert len(outputs) == 1
    data = feedparser.parse(outputs[0][1])
    assert not data.bozo and data.feed.link == url
    assert data.entries[0].link == data.entries[0].id == "https://s.example.org/test?id=8"


def test_offline_worker_and_disabled_adapter_do_not_import_scrapling(tmp_path):
    from pathlib import Path
    import subprocess
    import sys

    root = Path(feeds.__file__).resolve().parents[1]
    config = _write_config(tmp_path, [_safe_mapping(enabled=False)])
    program = """
from datetime import datetime, timezone
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])

class BlockScrapling:
    def find_spec(self, fullname, path, target=None):
        if fullname.split(".")[0] == "scrapling":
            raise AssertionError("unexpected Scrapling import")

sys.meta_path.insert(0, BlockScrapling())
import worker_main
from services import scrapling_feeds
def forbidden(*args, **kwargs):
    raise AssertionError("unexpected fetch")
scrapling_feeds.fetch_feed = forbidden
try:
    scrapling_feeds.attempt_live_fetch(
        sys.argv[2], "safe-data", state_path=Path("disabled.db"),
        now=datetime.now(timezone.utc),
    )
except scrapling_feeds.ProbeError as exc:
    assert "not enabled" in str(exc)
else:
    raise AssertionError("disabled source accepted")
assert not list(Path(".").glob("disabled.db*"))
assert "scrapling" not in sys.modules
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", program, str(root), str(config)],
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path), "TMPDIR": str(tmp_path), "LANG": "C.UTF-8",
            "AI_FILTER_DB_PATH": str(tmp_path / "app.db"),
            "AI_FILTER_CONFIG_PATH": str(root / "config.yaml"),
        },
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
