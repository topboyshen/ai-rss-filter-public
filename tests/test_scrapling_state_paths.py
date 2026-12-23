"""Repository-owned regressions independent of the private acceptance kit."""
from contextlib import closing
from datetime import datetime
import json
import os
import sqlite3

import pytest

from services import scrapling_feeds as feeds


def _config(directory):
    path = directory / "sources.json"
    source = {
        "name": "safe-data", "enabled": True,
        "listing_url": "https://s.example.org/news/", "sample_html": "offline.html",
        "timezone": "Asia/Shanghai", "item_selector": "li",
        "title_selector": "a", "link_selector": "a",
        "listing_date_selector": "span", "listing_date_format": "%Y-%m-%d",
    }
    path.write_text(json.dumps({"version": 1, "sources": [source]}), encoding="utf-8")
    return path


def _rows_page(ids):
    rows = "".join(
        f'<li><a href="/{i}.html">Title {i}</a><span>2026-12-22</span></li>'
        for i in ids
    )
    return f"<ul>{rows}</ul>".encode()


def _process(config, state, ids):
    out = []
    result = feeds.process_round(
        config, "safe-data", _rows_page(ids),
        now=datetime.fromisoformat("2026-12-22T02:00:00+00:00"),
        state_path=state,
        write_batch=lambda key, data: out.append((key, data)),
    )
    return result, out


@pytest.mark.parametrize(
    "filename", ["state.db", "state#195.db", "state?195.db", "state%20195.db"],
)
def test_literal_state_filename(tmp_path, filename):
    config = _config(tmp_path)
    state = tmp_path / filename
    assert _process(config, state, [0])[0].status == "baseline"
    result, out = _process(config, state, range(11))
    assert result.status == "delta" and len(out) == 1
    with closing(sqlite3.connect(str(state))) as database:
        counts = dict(database.execute("SELECT state, COUNT(*) FROM items GROUP BY state"))
    assert counts == {"baseline": 1, "delivered": 8, "pending": 2}
    snapshot = feeds.state_snapshot(state, "safe-data")["counts"]
    assert (result.pending_after_ack, snapshot["pending"], snapshot["delivered"]) == (2, 2, 8)
    assert not (tmp_path / "state").exists()


def test_fixed_scrapling_fetch_endpoint_caps_downloads_at_two_mib(monkeypatch):
    from utils import helpers

    monkeypatch.setenv("AI_FILTER_MAX_FEED_BYTES", str(8 * 1024 * 1024))
    limits = []

    def fake_fetch_once(target_url, headers, policy_cfg, max_feed_bytes,
                        attempt_timeout, deadline=None):
        limits.append((target_url, max_feed_bytes))
        return b"<rss/>"

    monkeypatch.setattr(helpers, "_fetch_once", fake_fetch_once)
    fixed = "https://www.safe.gov.cn/safe/sjjd/index.html"
    ordinary = "https://ordinary.example.org/rss.xml"
    assert helpers.fetch_feed(fixed, 6, max_attempts=1, cfg={"feeds": [{"url": fixed}]}) == b"<rss/>"
    assert helpers.fetch_feed(ordinary, 6, max_attempts=1, cfg={"feeds": [{"url": ordinary}]}) == b"<rss/>"
    assert limits == [(fixed, 2 * 1024 * 1024), (ordinary, 8 * 1024 * 1024)]
    assert os.environ["AI_FILTER_MAX_FEED_BYTES"] == str(8 * 1024 * 1024)
