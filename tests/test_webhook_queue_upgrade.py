"""Read the claimed task and receipt written by the pre-extraction webhook worker."""

import json
from pathlib import Path

from tests.test_webhook_durable_delivery import (
    delivery,  # noqa: F401
    process_stage,
    raw_body,
    receipt,
    signed_post,
)
from tests.test_webhook_durable_spool import isolated_spool  # noqa: F401


def restore_old_claim(directory):
    # Captured immediately after a signed delivery and a worker claim at 6477793.
    # The primary receipt has an ordered header: restore the original bytes.
    fixture = Path(__file__).parent / "fixtures" / "webhook_spool_v1_claimed.json"
    image = json.loads(fixture.read_text(encoding="utf-8"))
    directory.mkdir(mode=0o700)
    for name in image["directories"]:
        (directory / name).mkdir(mode=0o700)
    for name, text in image["files"].items():
        path = directory / name
        path.touch(mode=0o600)
        path.write_bytes(text.encode("utf-8"))


def test_old_claim_and_receipt_survive_duplicate_expiry_and_worker_restarts(tmp_path, monkeypatch, delivery):  # noqa: F811
    from services import webhook_queue as queue

    spool = tmp_path / "subprocess-spool"
    restore_old_claim(spool)
    monkeypatch.setattr(queue, "_webhook_spool_dir", spool)
    claim_path, = (spool / "inflight").glob("*.json")
    original = claim_path.read_bytes()
    old = json.loads(original)
    body = raw_body()

    duplicate = signed_post(delivery, body)
    assert duplicate.status_code == 202
    accepted = receipt(duplicate, body)
    assert accepted["status"] == "duplicate"
    assert accepted["task_digest"] == old["digest"]
    assert accepted["accepted_at"] == old["receipt_context"]["accepted_at"]
    query = signed_post(delivery, body, "/webhook/receipt")
    assert query.status_code == 200
    assert receipt(query, body)["delivery_id"] == accepted["delivery_id"]
    assert queue._claim_next_spooled_task(now=old["lease_until"] - 1) is None
    assert claim_path.read_bytes() == original
    assert not list(spool.glob("*.json"))

    # The new worker reclaims the expired lease, executes its only entry and
    # exits after writing the completion receipt but before unlinking the task.
    worker = process_stage(tmp_path, "complete_unlink_exit", 74)
    assert worker["retained_queue"] and worker["calls"] == 1
    recovered = json.loads(claim_path.read_bytes())
    assert recovered["owner"] != old["owner"]
    assert recovered["attempts"] == old["attempts"] + 1
    assert recovered["next_entry_index"] == len(old["task"]["entries"])

    restarted = process_stage(tmp_path, "read_completed", 0)
    assert restarted["calls"] == 0
    assert not claim_path.exists()
    final = receipt(signed_post(delivery, body), body, "completed")
    assert final["status"] == "duplicate"
    assert final["task_digest"] == accepted["task_digest"]
    assert final["completion"]["finished_at"] == restarted["finished_at"]
    assert delivery.calls == []
