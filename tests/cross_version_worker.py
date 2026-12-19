"""Subprocess worker for real cross-process durable webhook regression tests.

Used only with synthetic records, a temporary database and synthetic feed data.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sys
import time
from types import SimpleNamespace

ROOT = Path(os.environ.get("AI_FILTER_SOURCE_ROOT") or Path(__file__).resolve().parents[1]).resolve()
if str(ROOT) in sys.path:
    sys.path.remove(str(ROOT))
sys.path.insert(0, str(ROOT))

from core import processor  # noqa: E402
from db import database  # noqa: E402
from services import webhook_queue, webhook_tasks  # noqa: E402
from services import webhook_receipts as receipts_module  # noqa: E402

FEED = os.environ.get("FEED_URL", "http://127.0.0.1:1200/cls/telegraph")
STRATEGY = "shared-section:fixed-contract"
SECRET = os.environ["MINIFLUX_WEBHOOK_SECRET"]
SCORE_LOG = os.environ["SCORE_LOG"]
NOTIFY_LOG = os.environ["NOTIFY_LOG"]


def _append(path, text):
    fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    try:
        os.write(fd, (text + "\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)


class RecordingScorer:
    def score_stage1_with_identity(self, title, *_a, **_k):
        _append(SCORE_LOG, title)
        return SimpleNamespace(
            values=(3.0, "电报", "与持仓无关的普通快讯", "⚖️"),
            model_name="fake-stage1", semantic_resolution="")

    def score_stage2_with_identity(self, *_a, **_k):
        raise AssertionError("stage 2 must not run")

    def _fallback_local_score(self, *_a, **_k):
        raise AssertionError("local fallback must not run")


def configure():
    database.init_db()
    processor.find_similar_article = lambda *_a, **_k: (None, 0)
    processor.map_article_to_assets = lambda _article: {
        "mapped_theme": "", "backtest_symbol": None, "mapping_confidence": 0.0,
        "security_candidates": [], "market_references": []}
    processor.get_mapping_version = lambda: "mapping:test"
    processor.send_telegram_notification = lambda *_a, **_k: _append(NOTIFY_LOG, "OUTBOUND")
    cfg = {
        "_blacklist_re": re.compile(r"$^"),
        "threshold": {"pass": 6.0, "notify": 99.0, "similarity": 0.9},
        "scoring_strategy_version": STRATEGY,
        "few_shot_feedback": {"enabled": False},
        "generate_summary": False,
        "feeds": [{"url": FEED, "name": "合成电报", "pass_threshold": 6.0,
                   "aggregation_threshold": 6.0}],
    }
    webhook_tasks._cfg = lambda: cfg
    webhook_tasks.resolve_scoring_contract = lambda c, **_k: c
    webhook_tasks.resolve_prompt = lambda *_a: ("industry", "fixed prompt")
    webhook_tasks._find_notify_threshold = lambda *_a: 99.0
    webhook_tasks.Scorer = lambda: RecordingScorer()


def ingest(body_path, signature=None):
    import app as app_module
    body = Path(body_path).read_bytes()
    signature = signature if signature is not None else hmac.new(
        SECRET.encode(), body, hashlib.sha256).hexdigest()
    with app_module.app.test_client() as client:
        response = client.post("/webhook", data=body, headers={
            "X-Miniflux-Signature": signature, "Content-Type": "application/json"})
    print(json.dumps({"status_code": response.status_code, "json": response.get_json(),
                      "delivery_id": hashlib.sha256(body).hexdigest()}, sort_keys=True))


def claim(time_offset=5000.0):
    claimed = webhook_queue._claim_next_spooled_task(now=time.time() + time_offset)
    if claimed is None:
        raise RuntimeError("no queued task")
    return claimed


def work(mode, offset=5000.0):
    if mode == "claim_crash":
        claim(time_offset=offset)
        os._exit(9)
    if mode == "progress_crash":
        original = webhook_queue._persist_claim_progress
        crashed = [False]
        def persist(*args, **kwargs):
            ok = original(*args, **kwargs)
            if ok and not crashed[0]:
                crashed[0] = True
                os._exit(9)
            return ok
        webhook_queue._persist_claim_progress = persist
        path, envelope = claim(time_offset=offset)
        webhook_queue._execute_claimed_spooled_task(path, envelope)
        raise RuntimeError("expected progress crash")
    path, envelope = claim(time_offset=offset)
    result = webhook_queue._execute_claimed_spooled_task(path, envelope)
    if result is not True:
        raise RuntimeError("execute did not finish: " + repr(result))
    if mode == "before_complete_crash":
        os._exit(9)
    if mode != "complete":
        raise RuntimeError("unknown worker mode")
    if webhook_queue._complete_spooled_task(path, envelope["digest"], envelope["owner"]) is not True:
        raise RuntimeError("completion failed")
    print(json.dumps({"completed": True, "next_entry_index": envelope.get("next_entry_index"),
                      "attempts": envelope.get("attempts")}, sort_keys=True))


def inspect():
    spool = Path(os.environ["WEBHOOK_SPOOL_DIR"])
    statuses = []
    for path in sorted((spool / "receipts").glob("*.json")):
        if not path.stem.isalnum():
            continue
        value = receipts_module.ReceiptStore(spool).load(path.stem)
        statuses.append({"delivery_id": path.stem, "status": value.get("status")})
    print(json.dumps({"receipts": statuses,
                      "pending": len(list(spool.glob("*.json"))),
                      "inflight": len(list((spool / "inflight").glob("*.json"))),
                      "dead_letter": len(list((spool / "dead-letter").glob("*.json")))},
                     sort_keys=True))


def main():
    configure()
    mode = sys.argv[1]
    if mode == "ingest":
        ingest(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None)
    elif mode == "inspect":
        inspect()
    else:
        work(mode, float(sys.argv[2]) if len(sys.argv) > 2 else 5000.0)


if __name__ == "__main__":
    main()
