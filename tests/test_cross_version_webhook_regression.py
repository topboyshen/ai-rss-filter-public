"""Minimal cross-version signed delivery, refresh, restart and negative regression."""
from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

from flask import Flask

from db import database
from routes.webhook_routes import webhook_bp
from services import webhook_queue, webhook_receipts, webhook_tasks
from test_webhook_shared_section_links import (
    FEED, SECRET, SECTION, _cache_rows, _evidence_rows,
    _score, cfg,  # noqa: F401 - imported pytest fixtures
)


def _counts():
    with database.get_connection() as connection:
        return {
            table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("news_cache", "events", "event_evidence", "backtest_signals")
        }


def _payload(entries):
    return json.dumps({"feed": {"feed_url": FEED}, "entries": entries}).encode()


def _post_signed(app, body):
    signature = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    with app.test_client() as client:
        response = client.post(
            "/webhook", data=body,
            headers={"X-Miniflux-Signature": signature, "Content-Type": "application/json"},
        )
    assert response.status_code == 202, response.get_data(as_text=True)
    return response.get_json()


def _app():
    app = Flask(__name__)
    app.register_blueprint(webhook_bp)
    return app


def _legacy_entries():
    return [
        {"id": 701, "hash": "hash-legacy-701", "url": SECTION,
         "title": "合成甲公司披露季度经营数据", "content": "旧版合成正文"},
        {"id": 702, "hash": "hash-legacy-702", "url": SECTION,
         "title": "合成乙公司公告资产交割", "content": "旧版合成正文"},
    ]


def test_signed_legacy_refresh_restart_duplicate_and_candidate_negative(
    cfg, isolated_spool, monkeypatch  # noqa: F811
):
    calls = []
    app = _app()
    old_entries = _legacy_entries()
    old_body = _payload(old_entries)
    old_task = webhook_tasks.normalize_webhook_delivery(old_body)
    old_links = [entry["url"] for entry in old_task["entries"]]
    assert old_links == [
        SECTION + "?ai_filter_item=h-hash-legacy-701",
        SECTION + "?ai_filter_item=h-hash-legacy-702",
    ]
    first = _post_signed(app, old_body)
    assert first["status"] == "received"
    delivery_id = first["delivery_id"]
    spool = Path(webhook_queue._webhook_spool_dir)
    queued_before = sorted(path.name for path in spool.glob("*.json"))
    assert len(queued_before) == 1

    _score(old_task, monkeypatch, calls)
    assert len(calls) == 2
    baseline = _counts()
    assert baseline["news_cache"] == baseline["events"] == 2
    assert len(_cache_rows()) == 2 and len(_evidence_rows()) == 2

    # Compatible refresh: different raw body/content, same legacy identities.
    compat_entries = [dict(entry, content=entry["content"] + "。兼容刷新。") for entry in old_entries]
    compat_body = _payload(compat_entries)
    compat_task = webhook_tasks.normalize_webhook_delivery(compat_body)
    assert [entry["url"] for entry in compat_task["entries"]] == old_links
    compat = _post_signed(_app(), compat_body)
    assert compat["status"] == "received" and compat["delivery_id"] == hashlib.sha256(compat_body).hexdigest()
    _score(compat_task, monkeypatch, calls)
    assert len(calls) == 2  # no extra scoring for the compatible refresh
    assert _counts() == baseline
    assert [entry["url"] for entry in compat_task["entries"]] == old_links

    # Simulated process restart: fresh receipt store, database handle and Flask app.
    store = webhook_receipts.ReceiptStore(spool)
    stored = store.load(delivery_id)
    assert stored is not None and stored["task_digest"] == webhook_queue._task_digest(old_task)
    database.init_db()
    queued_before_duplicate = sorted(path.name for path in spool.glob("*.json"))
    duplicate = _post_signed(_app(), old_body)
    assert duplicate["status"] == "duplicate"
    assert duplicate["delivery_id"] == delivery_id
    assert sorted(path.name for path in spool.glob("*.json")) == queued_before_duplicate
    _score(old_task, monkeypatch, calls)
    assert len(calls) == 2 and _counts() == baseline

    # Negative control: candidate entries change the legacy identity fields.
    candidate_entries = [
        dict(entry, id=entry["id"] + 100, hash=entry["hash"] + "-candidate")
        for entry in old_entries
    ]
    candidate_body = _payload(candidate_entries)
    candidate_task = webhook_tasks.normalize_webhook_delivery(candidate_body)
    candidate_links = [entry["url"] for entry in candidate_task["entries"]]
    assert all(new != old for new, old in zip(candidate_links, old_links))
    candidate = _post_signed(_app(), candidate_body)
    assert candidate["status"] == "received"
    _score(candidate_task, monkeypatch, calls)
    assert len(calls) == 4  # the synthetic identity break is detectable
    after = _counts()
    assert after["news_cache"] == after["events"] == 4
    assert len(_cache_rows()) == 4 and len(_evidence_rows()) == 4
    assert after["backtest_signals"] > baseline["backtest_signals"]
