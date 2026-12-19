"""Minimal cross-version signed delivery, queue, restart and negative regression."""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import tarfile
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


BASE_SHA = "2575e188dab20db112223790076bb5edd5c5250e"


def _extract_baseline_source(tmp_path):
    """Materialize the real public baseline from this checkout's Git history."""
    root = Path(__file__).resolve().parents[1]
    archive = subprocess.run(["git", "-C", str(root), "archive", BASE_SHA],
                             capture_output=True, check=True, timeout=60)
    destination = tmp_path / "baseline-2575e18"
    destination.mkdir(mode=0o700)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as bundle:
        for member in bundle.getmembers():
            target = (destination / member.name).resolve()
            assert target.is_relative_to(destination.resolve()), "unsafe baseline archive member"
        bundle.extractall(destination)
    return destination


def _run_worker(env, *args, expect=0):
    script = Path(__file__).with_name("cross_version_worker.py")
    cwd = Path(env.get("AI_FILTER_SOURCE_ROOT", Path(__file__).resolve().parents[1]))
    result = subprocess.run([sys.executable, "-B", str(script), *args],
                            cwd=cwd, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == expect, (result.returncode, result.stdout, result.stderr)
    return result.stdout.strip()



def _baseline_write_and_candidate_recover(tmp_path, baseline_env, env, old_entries,
                                          scores, notifications, queued_files, inflight_files, inspect):
    old_body = _payload(old_entries)
    old_delivery = hashlib.sha256(old_body).hexdigest()
    # Real 2575e18 baseline app writes the accepted receipt and pending queue.
    first_path = tmp_path / "first.json"
    first_path.write_bytes(old_body)
    first = json.loads(_run_worker(baseline_env, "ingest", str(first_path)))
    assert first["status_code"] == 202 and first["json"]["status"] == "received"
    assert first["delivery_id"] == old_delivery
    assert len(queued_files()) == 1 and scores() == 0 and notifications() == 0
    observed = inspect()
    assert observed["pending"] == 1
    accepted = [row for row in observed["receipts"] if row["delivery_id"] == old_delivery]
    assert len(accepted) == 1 and accepted[0]["status"] == "accepted"
    # Baseline process claims and exits abruptly; candidate process takes over.
    _run_worker(baseline_env, "claim_crash", "60", expect=9)
    assert len(inflight_files()) == 1 and scores() == 0
    _run_worker(env, "complete", "10000")
    observed = inspect()
    assert observed["pending"] == observed["inflight"] == observed["dead_letter"] == 0
    completed = [row for row in observed["receipts"] if row["delivery_id"] == old_delivery]
    assert len(completed) == 1 and completed[0]["status"] == "completed"
    assert len(observed["receipts"]) == 1
    assert scores() == 2
    return old_delivery


def test_baseline_process_ingest_and_candidate_process_takeover_with_interruptions(tmp_path, cfg):  # noqa: F811
    from db import database
    baseline_source = _extract_baseline_source(tmp_path)
    db_path = str(database.DB_PATH)
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    score_log = tmp_path / "scores.log"
    notify_log = tmp_path / "notifications.log"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1", "AI_FILTER_DB_PATH": db_path,
        "MINIFLUX_WEBHOOK_SECRET": SECRET, "WEBHOOK_SPOOL_DIR": str(spool),
        "SCORE_LOG": str(score_log), "NOTIFY_LOG": str(notify_log), "FEED_URL": FEED,
    }
    baseline_env = {**env, "AI_FILTER_SOURCE_ROOT": str(baseline_source)}
    def scores():
        return len(score_log.read_text().splitlines()) if score_log.exists() else 0
    def notifications():
        return len(notify_log.read_text().splitlines()) if notify_log.exists() else 0
    def ingest(entries, name):
        body = _payload(entries)
        path = tmp_path / (name + ".json")
        path.write_bytes(body)
        payload = json.loads(_run_worker(env, "ingest", str(path)))
        return payload, path
    def queued_files():
        return sorted(spool.glob("*.json"))
    def inflight_files():
        return sorted((spool / "inflight").glob("*.json"))
    def inspect():
        return json.loads(_run_worker(env, "inspect"))

    old_entries = _legacy_entries()
    _baseline_write_and_candidate_recover(tmp_path, baseline_env, env, old_entries,
                                           scores, notifications, queued_files, inflight_files, inspect)
    baseline = _counts()
    assert baseline["news_cache"] == baseline["events"] == 2
    assert len(_cache_rows()) == len(_evidence_rows()) == 2

    # Completed duplicate in a separate candidate process does not enqueue or rescore.
    duplicated, _ = ingest(old_entries, "duplicate")
    assert duplicated["status_code"] == 202 and duplicated["json"]["status"] == "duplicate"
    assert queued_files() == [] and scores() == 2 and _counts() == baseline

    # Compatible refresh keeps identity and does not rescore.
    compatible_entries = [dict(entry, content=entry["content"] + "。兼容刷新。") for entry in old_entries]
    refreshed, _ = ingest(compatible_entries, "compatible")
    assert refreshed["status_code"] == 202 and refreshed["json"]["status"] == "received"
    _run_worker(env, "complete")
    assert scores() == 2 and _counts() == baseline

    # Interrupt after first business write + durable progress checkpoint.
    interrupted_entries = [
        dict(old_entries[0], id=811, hash="hash-interrupt-811", title="合成中断甲公司披露", content="合成中断正文甲"),
        dict(old_entries[1], id=812, hash="hash-interrupt-812", title="合成中断乙公司公告", content="合成中断正文乙"),
    ]
    _ingest_payload, _ = ingest(interrupted_entries, "interrupted")
    before = scores()
    _run_worker(env, "progress_crash", "5000", expect=9)
    assert scores() == before + 1 and len(inflight_files()) == 1
    _run_worker(env, "complete", "10000")
    assert scores() == before + 2 and queued_files() == [] and inflight_files() == []
    after_progress = _counts()
    assert after_progress["news_cache"] == baseline["news_cache"] + 2
    assert after_progress["events"] == baseline["events"] + 2
    assert len(_cache_rows()) == len(_evidence_rows()) == 4

    # Interrupt after all business writes/checkpoints, before completion receipt.
    final_entries = [dict(old_entries[0], id=821, hash="hash-final-821", title="合成完成前中断", content="合成完成前正文")]
    ingest(final_entries, "before_complete")
    before = scores()
    _run_worker(env, "before_complete_crash", "5000", expect=9)
    assert scores() == before + 1 and len(inflight_files()) == 1
    _run_worker(env, "complete", "10000")
    assert scores() == before + 1
    after_complete = _counts()
    assert after_complete["news_cache"] == after_progress["news_cache"] + 1
    assert after_complete["events"] == after_progress["events"] + 1

    # Candidate identity drift must score as a distinct delivery.
    changed_entries = [dict(entry, id=entry["id"] + 100, hash=entry["hash"] + "-candidate")
                       for entry in old_entries]
    ingest(changed_entries, "changed")
    before = scores()
    _run_worker(env, "complete")
    assert scores() == before + 2
    final_counts = _counts()
    assert final_counts["news_cache"] == after_complete["news_cache"] + 2
    assert final_counts["events"] == after_complete["events"] + 2
    assert final_counts["backtest_signals"] >= after_complete["backtest_signals"]
    assert len(_cache_rows()) == len(_evidence_rows()) == final_counts["news_cache"]

    # Invalid signature in a fresh process never enqueues or changes scoring/storage.
    bad_path = tmp_path / "bad-signature.json"
    bad_path.write_bytes(_payload(old_entries))
    before_receipts = inspect()
    bad = json.loads(_run_worker(env, "ingest", str(bad_path), "0" * 64))
    assert bad["status_code"] == 401
    assert inspect() == before_receipts and scores() == before + 2
    assert notifications() == 0
    assert all(receipt["status"] == "completed" for receipt in inspect()["receipts"])
