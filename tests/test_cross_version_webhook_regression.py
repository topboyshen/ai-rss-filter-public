"""Minimal cross-version signed delivery, queue, restart and negative regression."""
from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
import subprocess
import sys
import time

from services import webhook_queue as queue
from webhook_spool_support import _clear_owner_memory
from test_webhook_shared_section_links import (
    CountingScorer, FEED, SECRET, SECTION, _cache_rows, _evidence_rows,
    _score, cfg,  # noqa: F401 - imported pytest fixtures
)

REAL_LINK = "https://wallstreetcn.com/livenews/3176652"


def _counts():
    from db import database
    with database.get_connection() as connection:
        return {
            table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("news_cache", "events", "event_evidence", "backtest_signals")
        }


def _payload(entries):
    return json.dumps({"feed": {"feed_url": FEED, "id": 7, "user_id": 3}, "entries": entries}).encode()


def _signature(body):
    return hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


def _app():
    import app as app_module
    app_module.app.config["TESTING"] = True
    return app_module.app


def _post_signed(body, *, signature=None, path="/webhook"):
    headers = {"Content-Type": "application/json"}
    if signature is not None:
        headers["X-Miniflux-Signature"] = signature
    else:
        headers["X-Miniflux-Signature"] = _signature(body)
    with _app().test_client() as client:
        return client.post(path, data=body, headers=headers)


def _legacy_entries():
    return [
        {"id": 701, "hash": "hash-legacy-701", "url": SECTION,
         "title": "合成甲公司披露季度经营数据", "content": "旧版合成正文"},
        {"id": 702, "hash": "hash-legacy-702", "url": SECTION,
         "title": "合成乙公司公告资产交割", "content": "旧版合成正文"},
    ]


def _claim_execute_complete(webhook, *, complete=True):
    claimed = webhook._claim_next_spooled_task(now=time.time() + 1)
    assert claimed is not None
    path, envelope = claimed
    assert webhook._execute_claimed_spooled_task(path, envelope) is True
    if complete:
        assert webhook._complete_spooled_task(path, envelope["digest"], envelope["owner"]) is True
        assert not path.exists()
    return path, envelope


def _clear_process_memory(webhook):
    _clear_owner_memory(webhook)


def test_real_app_signature_hook_and_invalid_signatures_never_enqueue(cfg, isolated_spool):  # noqa: F811
    import app as app_module

    assert app_module._gate_webhook in app_module.app.before_request_funcs.get(None, ())
    assert _app() is app_module.app
    body = _payload(_legacy_entries())
    for signature in ("", "wrong", "0" * 64, "not-hex", "sha256=" + "0" * 64):
        response = _post_signed(body, signature=signature)
        assert response.status_code == 401, (signature, response.status_code)
    assert list(isolated_spool._webhook_spool_dir.glob("*.json")) == []


def test_signed_legacy_delivery_queue_restart_duplicate_and_candidate_negative(
    cfg, isolated_spool, monkeypatch  # noqa: F811
):
    calls = []
    monkeypatch.setattr("services.webhook_tasks.Scorer", lambda: CountingScorer(calls))
    old_entries = _legacy_entries()
    old_body = _payload(old_entries)
    old_task = __import__("services.webhook_tasks", fromlist=["normalize_webhook_delivery"]).normalize_webhook_delivery(old_body)
    old_links = [entry["url"] for entry in old_task["entries"]]
    assert old_links == [
        SECTION + "?ai_filter_item=h-hash-legacy-701",
        SECTION + "?ai_filter_item=h-hash-legacy-702",
    ]
    first = _post_signed(old_body)
    assert first.status_code == 202 and first.get_json()["status"] == "received"
    delivery_id = first.get_json()["delivery_id"]
    assert delivery_id == hashlib.sha256(old_body).hexdigest()
    spool = Path(isolated_spool._webhook_spool_dir)
    queued = sorted(path.name for path in spool.glob("*.json"))
    assert len(queued) == 1
    assert first.get_json()["state"] == "accepted"

    # Restart before claim: durable receipt and pending queue survive process memory loss.
    _clear_process_memory(isolated_spool)
    _claim_execute_complete(isolated_spool)
    assert len(calls) == 2
    baseline = _counts()
    assert baseline["news_cache"] == baseline["events"] == 2
    assert len(_cache_rows()) == 2 and len(_evidence_rows()) == 2
    completed = _post_signed(old_body, path="/webhook/receipt").get_json()
    assert completed["state"] == "completed" and completed["delivery_id"] == delivery_id
    # A separate interpreter observes the durable completed receipt.
    probe = subprocess.run(
        [sys.executable, "-I", "-B", "-c",
         "import json,os,sys; sys.path.insert(0, os.getcwd()); "
         "from services.webhook_receipts import ReceiptStore; "
         "s=ReceiptStore(sys.argv[1]).load(sys.argv[2]); "
         "print(json.dumps({'state': s['status'], 'digest': s['task_digest']}))",
         str(spool), delivery_id],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=30,
    )
    assert probe.returncode == 0, probe.stderr
    seen = json.loads(probe.stdout)
    assert seen["state"] == "completed" and seen["digest"] == queue._task_digest(old_task)

    # Compatible refresh: changed raw body/content keeps legacy identities.
    compat_entries = [dict(entry, content=entry["content"] + "。兼容刷新。") for entry in old_entries]
    compat_body = _payload(compat_entries)
    compat_task = __import__("services.webhook_tasks", fromlist=["normalize_webhook_delivery"]).normalize_webhook_delivery(compat_body)
    assert [entry["url"] for entry in compat_task["entries"]] == old_links
    compat = _post_signed(compat_body)
    assert compat.status_code == 202 and compat.get_json()["status"] == "received"
    _claim_execute_complete(isolated_spool)
    assert len(calls) == 2  # no extra scoring for the compatible refresh
    assert _counts() == baseline

    # Restart after completion and replay: duplicate receipt, no rescore, no new pending task.
    _clear_process_memory(isolated_spool)
    queued_before_duplicate = sorted(path.name for path in spool.glob("*.json"))
    duplicate = _post_signed(old_body)
    assert duplicate.status_code == 202 and duplicate.get_json()["status"] == "duplicate"
    assert duplicate.get_json()["state"] == "completed"
    assert sorted(path.name for path in spool.glob("*.json")) == queued_before_duplicate

    # Interruption after progress checkpoint but before completion: restart resumes without rescoring.
    interrupted_body = _payload([dict(old_entries[0], id=801, hash="hash-interrupt-801",
                                      title="合成丙公司中断恢复条目", content="合成中断正文")])
    interrupted = _post_signed(interrupted_body)
    assert interrupted.status_code == 202
    _clear_process_memory(isolated_spool)
    path, envelope = _claim_execute_complete(isolated_spool, complete=False)
    assert len(calls) == 3 and path.exists()
    _clear_process_memory(isolated_spool)
    replay_claim = isolated_spool._claim_next_spooled_task(now=time.time() + 1000)
    assert replay_claim is not None
    path, envelope = replay_claim
    assert isolated_spool._execute_claimed_spooled_task(path, envelope) is True
    assert len(calls) == 3  # already processed cursor was not scored twice
    assert isolated_spool._complete_spooled_task(path, envelope["digest"], envelope["owner"]) is True

    # Negative control: candidate entries change the legacy identity fields.
    candidate_entries = [
        dict(entry, id=entry["id"] + 100, hash=entry["hash"] + "-candidate")
        for entry in old_entries
    ]
    candidate_body = _payload(candidate_entries)
    candidate_task = __import__("services.webhook_tasks", fromlist=["normalize_webhook_delivery"]).normalize_webhook_delivery(candidate_body)
    candidate_links = [entry["url"] for entry in candidate_task["entries"]]
    assert all(new != old for new, old in zip(candidate_links, old_links))
    candidate = _post_signed(candidate_body)
    assert candidate.status_code == 202 and candidate.get_json()["status"] == "received"
    _claim_execute_complete(isolated_spool)
    assert len(calls) == 5  # the synthetic identity break is detectable
    after = _counts()
    assert after["news_cache"] == after["events"] == 5
    assert len(_cache_rows()) == 5 and len(_evidence_rows()) == 5
    assert after["backtest_signals"] > baseline["backtest_signals"]
    assert list(spool.glob("*.json")) == []
