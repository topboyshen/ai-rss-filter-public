"""Synthetic cross-version legacy webhook receipt and queue recovery regressions."""
import hashlib
import json
import os
from pathlib import Path

import pytest

from services import webhook_queue as queue, webhook_receipts as receipts, webhook_tasks as wt
from test_cross_version_webhook_regression import (
    _claim_execute_complete, _counts, _payload, _post_signed,
)
from test_webhook_shared_section_links import CountingScorer, FEED, SECTION, cfg  # noqa: F401

TITLE = "合成甲公司披露季度经营数据"
LONG = "https://news.example.com/story/" + "x" * 2050


def _model(monkeypatch):
    calls = []
    monkeypatch.setattr(wt, "Scorer", lambda: CountingScorer(calls))
    monkeypatch.setattr(wt, "_queue_committed_dashboard_inputs", lambda: None)
    return calls


def _legacy_task(kind):
    if kind == "long_url":
        entry = {"title": TITLE, "url": LONG[:2048], "content": ""}
    else:
        value = ("h" if kind == "hash" else "i") * 135
        key = ("h-" if kind == "hash" else "i-") + value[:128]
        entry = {"title": TITLE, "url": f"{SECTION}?ai_filter_item={key}", "content": ""}
    return {"feed_url": FEED, "entries": [entry]}


@pytest.mark.parametrize("kind", ["long_url", "hash", "id"])
def test_legacy_completed_receipt_replay_and_pretty_alias_do_not_rescore(
    cfg, isolated_spool, monkeypatch, kind,  # noqa: F811
):
    calls = _model(monkeypatch)
    if kind == "long_url":
        body = _payload([{"title": TITLE, "url": LONG}])
    else:
        body = _payload([{"title": TITLE, "url": SECTION, kind: ("h" if kind == "hash" else "i") * 135}])
    old = _legacy_task(kind)
    assert queue._persist_webhook_delivery(old, body)[0] == "stored"
    _claim_execute_complete(queue)
    replay = _post_signed(body)
    check = _post_signed(body, path="/webhook/receipt")
    alias = _post_signed(json.dumps(json.loads(body), indent=2).encode())
    assert replay.status_code == 202 and check.status_code == 200
    assert alias.status_code == 202 and alias.get_json()["status"] == "duplicate"
    assert len(calls) == 1 and _counts()["events"] == 1
    assert _counts()["backtest_signals"] == 1


def test_tracked_section_mixed_batch_replays_exact_previous_receipt(
    cfg, isolated_spool, monkeypatch,  # noqa: F811
):
    # The previous version left the tracked section raw but already preserved
    # long reader URLs. The older, truncated task format cannot describe both.
    calls = _model(monkeypatch)
    tracked = SECTION + "?utm_source=a"
    body = _payload([
        {"title": TITLE, "url": tracked, "hash": "first"},
        {"title": "合成乙公司公告资产交割", "url": LONG},
    ])
    old = wt.normalize_webhook_delivery(body)
    assert old["entries"][1]["reader_url"] == LONG
    old["entries"][0]["url"] = tracked
    assert queue._persist_webhook_delivery(old, body)[0] == "stored"
    _claim_execute_complete(queue)
    for replay in (body, json.dumps(json.loads(body), indent=2).encode()):
        response = _post_signed(replay)
        assert response.status_code == 202 and response.get_json()["status"] == "duplicate"
    assert queue._claim_next_spooled_task() is None
    assert len(calls) == 2

    # The old task lost the upstream hash. The original body must still
    # distinguish an otherwise identical article with a new hash.
    changed = json.loads(body)
    changed["entries"][0]["hash"] = "second"
    response = _post_signed(json.dumps(changed).encode())
    assert response.status_code == 202 and response.get_json()["status"] == "received"
    _claim_execute_complete(queue)
    assert len(calls) == 3 and _counts()["events"] == 3


@pytest.mark.parametrize("old_state", ["pending", "completed", "archived"])
@pytest.mark.parametrize("other_url", [SECTION, SECTION + "?utm_source=b"])
def test_old_tracked_receipts_win_over_a_coexisting_normalized_task(
    cfg, isolated_spool, monkeypatch, old_state, other_url,  # noqa: F811
):
    from services import webhook_receipt_archive as archive

    calls = _model(monkeypatch)
    entry = {"title": TITLE, "url": SECTION + "?utm_source=a", "hash": "stable"}
    body = _payload([entry])
    old = wt.normalized_delivery_task(json.loads(body), ignore_section_tracking=False)
    status, first = queue._persist_webhook_delivery(old, body)
    assert status == "stored"
    alias = json.dumps(json.loads(body), indent=2).encode()
    old_alias = _post_signed(alias).get_json()
    assert old_alias["task_digest"] == first["task_digest"]
    if old_state != "pending":
        _claim_execute_complete(queue)
    if old_state == "archived":
        monkeypatch.setenv("WEBHOOK_RECEIPT_ARCHIVE", "1")
        monkeypatch.setattr(archive, "HOT_RECORDS", 1)
        assert queue.archive_completed_receipts()["archived"] == 2

    # The old index used the exact tracking URL. A different spelling can
    # have its own primary whose digest now also matches the old payload.
    other = _payload([dict(entry, url=other_url)])
    current = _post_signed(other).get_json()
    assert current["status"] == "received"
    assert current["task_digest"] != first["task_digest"]
    assert current["task_digest"] == queue._task_digest(wt.normalize_webhook_delivery(body))
    spool = Path(queue._webhook_spool_dir)
    before = {p.name: p.read_bytes() for p in spool.glob("*.json")}
    for raw, expected in ((body, first), (alias, old_alias), (other, current)):
        prior = _post_signed(raw, path="/webhook/receipt").get_json()
        replay = _post_signed(raw)
        assert replay.status_code == 202
        result = replay.get_json()
        assert result["status"] == "duplicate"
        for field in ("task_digest", "delivery_id", "primary_delivery_id", "accepted_at"):
            assert result[field] == prior[field] == expected[field]
        assert result["state"] == prior["state"]
    assert {p.name: p.read_bytes() for p in spool.glob("*.json")} == before
    assert len(calls) == (0 if old_state == "pending" else 1)


def test_legacy_crash_before_receipt_reuses_one_pending_task(cfg, isolated_spool, monkeypatch):  # noqa: F811
    calls = _model(monkeypatch)
    body = _payload([{"title": TITLE, "url": LONG}])
    old = _legacy_task("long_url")
    old_digest = queue._task_digest(old)

    def stop_before_receipt(*_args, **_kwargs):
        raise OSError("synthetic interruption")

    with monkeypatch.context() as patch:
        patch.setattr(queue, "_delivery_receipt", stop_before_receipt)
        with pytest.raises(OSError):
            queue._persist_webhook_delivery(old, body)
    spool = Path(queue._webhook_spool_dir)
    assert len(list(spool.glob("*.json"))) == 1
    current = _post_signed(body)
    assert current.status_code == 202 and len(list(spool.glob("*.json"))) == 1
    _claim_execute_complete(queue)
    assert queue._claim_next_spooled_task() is None
    assert not (spool / f"{old_digest}.json").exists()
    assert _post_signed(body, path="/webhook/receipt").get_json()["state"] == "completed"
    assert len(calls) == 1


def test_legacy_partial_receipt_does_not_block_unrelated_deliveries(cfg, isolated_spool, monkeypatch):  # noqa: F811
    calls = _model(monkeypatch)
    body = _payload([{"title": TITLE, "url": LONG}])
    broken_id = hashlib.sha256(body).hexdigest()
    original = receipts.ReceiptStore._write

    def interrupt(store, path, payload):
        if path.parent == store.directory and path.name == broken_id + ".json" and json.loads(payload)["status"] == "accepted":
            pending = path.with_name(path.name + ".pending")
            descriptor = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload[:1])
                stream.flush()
                os.fsync(stream.fileno())
            raise OSError("synthetic interrupted write")
        return original(store, path, payload)

    with monkeypatch.context() as patch:
        patch.setattr(receipts.ReceiptStore, "_write", interrupt)
        assert _post_signed(body).status_code == 503
    for index in (1, 2):
        other = _payload([{"title": f"unrelated {index}", "url": f"https://example.invalid/short/{index}"}])
        assert _post_signed(other).status_code == 202
    assert len(calls) == 0


def _disjoint_payload(kind, suffix):
    if kind == "url":
        entry = {"title": TITLE, "url": LONG + suffix}
    else:
        entry = {"title": TITLE, "url": SECTION, kind: "h" * 128 + suffix}
    return _payload([entry])


def _prefix_payload(kind):
    if kind == "url":
        return _payload([{"title": TITLE, "url": LONG[:2048]}])
    return _disjoint_payload(kind, "")


def _disjoint_old_task(kind):
    if kind == "url":
        entry = {"title": TITLE, "url": LONG[:2048], "content": ""}
    else:
        key = ("h-" if kind == "hash" else "i-") + "h" * 128
        entry = {"title": TITLE, "url": f"{SECTION}?ai_filter_item={key}", "content": ""}
    return {"feed_url": FEED, "entries": [entry]}


@pytest.mark.parametrize("kind", ["url", "hash", "id"])
@pytest.mark.parametrize("phase", ["new_only", "old_completed", "old_pending", "old_prefix"])
def test_disjoint_long_identities_never_reuse_another_delivery(
    cfg, isolated_spool, monkeypatch, kind, phase,  # noqa: F811
):
    calls = _model(monkeypatch)
    first = _prefix_payload(kind) if phase == "old_prefix" else _disjoint_payload(kind, "first")
    second = _disjoint_payload(kind, "second")
    assert wt.normalize_webhook_delivery(first) != wt.normalize_webhook_delivery(second)
    if phase != "new_only":
        assert queue._persist_webhook_delivery(_disjoint_old_task(kind), first)[0] == "stored"
    if phase in {"old_completed", "old_prefix"}:
        _claim_execute_complete(queue)
    if phase == "new_only":
        assert _post_signed(first).status_code == 202
        _claim_execute_complete(queue)
    response = _post_signed(second)
    assert response.status_code == 202
    if phase != "old_pending":
        _claim_execute_complete(queue)
    else:
        _claim_execute_complete(queue)
        _claim_execute_complete(queue)
    assert len(calls) == 2 and _counts()["events"] == 2


@pytest.mark.parametrize("kind", ["url", "hash", "id"])
@pytest.mark.parametrize("phase", ["completed", "pending", "before_receipt"])
def test_legacy_truncation_cannot_issue_a_receipt_for_the_exact_prefix(
    cfg, isolated_spool, monkeypatch, kind, phase,  # noqa: F811
):
    calls = _model(monkeypatch)
    original = _disjoint_payload(kind, "suffix")
    prefix = _prefix_payload(kind)
    old = _disjoint_old_task(kind)
    assert old == wt.normalize_webhook_delivery(prefix) != wt.normalize_webhook_delivery(original)
    if phase == "before_receipt":
        def interrupt(*_args, **_kwargs):
            raise OSError("synthetic interruption")

        with monkeypatch.context() as patch:
            patch.setattr(queue, "_delivery_receipt", interrupt)
            with pytest.raises(OSError):
                queue._persist_webhook_delivery(old, original)
    else:
        assert queue._persist_webhook_delivery(old, original)[0] == "stored"
        if phase == "completed":
            _claim_execute_complete(queue)
    response = _post_signed(prefix)
    assert response.status_code == 503 and response.get_json()["error"] == "delivery_identity_conflict"
    assert queue.lookup_delivery_receipt(prefix) is None
    if phase != "completed":
        _claim_execute_complete(queue)
    assert queue.lookup_delivery_receipt(original)["state"] == "completed"
    assert queue.lookup_delivery_receipt(prefix) is None
    assert len(calls) == 1
