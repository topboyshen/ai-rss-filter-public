import json
from pathlib import Path

import pytest

from scripts.check_continuation_cutover import main
from scripts import independent_drain_inventory as inventory
from services import natural_score_continuations as store
from services.webhook_receipts import ReceiptStore


def check(capsys, directory: Path, *, limit=8192, expected=1):
    assert main(["--directory", str(directory), "--target-limit", str(limit)]) == expected
    output = capsys.readouterr().out
    assert "sensitive" not in output
    return json.loads(output)


def test_quiescent_lock_inventory_flags_descriptor_and_scan_limits(tmp_path, capsys, monkeypatch):
    locks = tmp_path / ".locks"
    locks.mkdir(mode=0o700)
    for index in range(3):
        (locks / f"{index:064x}.lock").touch(mode=0o600)
    monkeypatch.setattr(inventory.resource, "getrlimit", lambda kind: (5, 4096))
    result = check(capsys, tmp_path)
    assert result["blockers"] == ["insufficient_lock_descriptors"]
    budget = result["lock_descriptors"]
    assert (budget["soft"], budget["hard"], budget["additional_slots"]) == (5, 4096, 8)
    assert budget["shortfall"] == budget["used_below_soft"] + 3
    assert result["journal_scan"] == {"minimum_units": 6, "shared_limit": 24000}
    monkeypatch.setattr(inventory.resource, "getrlimit", lambda kind: (inventory.resource.RLIM_INFINITY,) * 2)
    monkeypatch.setattr(inventory, "MAX_FILES", 6)
    result = check(capsys, tmp_path)
    assert result["blockers"] == ["inventory_file_budget"]
    assert result["lock_descriptors"]["soft"] is None and result["lock_descriptors"]["shortfall"] == 0
    assert result["journal_scan"] == {"minimum_units": 6, "shared_limit": 6}
    assert len(list(locks.iterdir())) == 3


def test_cutover_counts_only_observed_growth_without_raising_target_capacity(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("AI_FILTER_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(inventory, "BASE_JOURNAL_CAPACITY", 2)
    monkeypatch.setattr(inventory, "MAX_FILES", 11)
    directory = store.journal_directory()
    for index in range(3):
        link = f"https://example.invalid/{index}"
        payload = dict(title="synthetic", summary="", prompt="test", feed_url="https://example.invalid/feed")
        assert store.enqueue("v1", link, payload) == "stored"
        with store.locked_record("v1", link) as record:
            record.save(record.data | {"state": "completed"})
    result = check(capsys, directory, expected=0)
    assert result["journal_scan"] == {"minimum_units": 15, "shared_limit": 16}
    assert check(capsys, directory, limit=3)["blockers"] == ["target_capacity"]
    monkeypatch.setattr(inventory, "MAX_FILES", 10)
    assert check(capsys, directory)["blockers"] == ["inventory_file_budget"]


def test_cutover_inventory_is_read_only_and_blocks_active_work(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("AI_FILTER_DB_PATH", str(tmp_path / "test.db"))
    directory = store.journal_directory()
    assert check(capsys, directory)["blockers"] == ["inventory_unavailable"]
    assert not directory.exists()
    directory.mkdir(mode=0o750)
    before = directory.stat()
    assert check(capsys, directory, expected=0)["total"] == 0
    assert directory.stat().st_mode == before.st_mode and not list(directory.iterdir())

    link = "https://example.invalid/sensitive"
    payload = dict(title="sensitive", summary="", prompt="test", feed_url="https://example.invalid/feed")
    assert store.enqueue("v1", link, payload) == "stored"
    assert check(capsys, directory)["active"] == 1
    with store.locked_record("v1", link) as record:
        record.save(record.data | {"state": "commit_pending", "frozen_result": {"flag": True}})
    assert check(capsys, directory)["states"]["commit_pending"] == 1
    with store.locked_record("v1", link) as record:
        record.save(record.data | {"state": "completed"})
    assert check(capsys, directory, limit=1)["blockers"] == ["target_capacity"]
    assert check(capsys, directory, expected=0)["states"]["completed"] == 1
    quarantine = directory / ".quarantine"
    quarantine.mkdir()
    (quarantine / "sensitive.json").write_bytes(b"corrupt")
    assert check(capsys, directory)["blockers"] == ["review_quarantine"]


@pytest.mark.parametrize("kind", ["corrupt", "link", "bad_limit", "busy_locks"])
def test_cutover_invalid_inventory_never_reports_empty_success(tmp_path, capsys, kind):
    path = tmp_path / "sensitive"
    if kind == "link":
        path.symlink_to(tmp_path, target_is_directory=True)
    else:
        path.mkdir()
    if kind == "corrupt":
        (path / "sensitive.json").write_text("sensitive")
    if kind == "busy_locks":
        (path / ".locks").mkdir()
        (path / ".locks" / "sensitive.lock").touch()
    result = check(capsys, path, limit=0 if kind == "bad_limit" else 1)
    assert not result["ok"]


@pytest.fixture
def inventories(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_FILTER_DB_PATH", str(tmp_path / "sample.db"))
    journal, spool = store.journal_directory(), tmp_path / "sensitive"
    journal.mkdir(mode=0o700)
    spool.mkdir(mode=0o700)
    return journal, spool


def inspect_both(inventories, capsys, expected=1):
    directory, spool = inventories
    args = ["--directory", str(directory), "--spool-directory", str(spool)]
    assert main(args) == expected
    output = capsys.readouterr().out
    assert "sensitive" not in output
    return json.loads(output)


def test_frozen_rollback_gate_stays_closed_after_original_strategy_is_restored(inventories, capsys):
    link = "https://example.invalid/sensitive"
    payload = dict(title="sensitive", summary="", prompt="test", feed_url="https://example.invalid/feed")
    assert store.enqueue("old", link, payload) == "stored"
    with store.locked_record("old", link) as record:
        record.save(record.data | {"state": "commit_pending", "frozen_result": {"score": 9}})
        due = record.data["next_attempt_at"]
    assert store.pending("new", now=due) == store.pending("old", now=due) == []
    result = inspect_both(inventories, capsys)
    assert result["manual_review"] == result["active"] == result["states"]["commit_pending"] == 1
    assert result["blockers"] == ["drain_active_before_strategy_change", "review_frozen_results"]
    assert result["spool"]["ok"]
    with store.locked_record("old", link) as record:
        assert record.data["frozen_result"] == {"score": 9}
        with pytest.raises(store.ContinuationInvalid):
            record.save(record.data | {"state": "completed"})


@pytest.mark.parametrize("item,blocker", [
    ("sensitive.json", "pending"),
    ("inflight/sensitive.json", "inflight"),
    ("dead-letter/sensitive.terminal-pending.json", "dead_letter"),
    (".quarantine/sensitive", "quarantined"),
    (".tmp-sensitive", "unconfirmed"),
    ("receipts/alias-intents/sensitive.json.pending", "unconfirmed"),
    ("receipts/tasks/sensitive.json.pending", "unconfirmed"),
])
def test_webhook_spool_requires_drained_and_confirmed_work(inventories, capsys, item, blocker):
    _, spool = inventories
    path = spool / item
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"sensitive")
    result = inspect_both(inventories, capsys)
    assert result["blockers"] == ["spool_" + blocker]
    assert result["spool"][blocker] == 1
    assert path.read_bytes() == b"sensitive"


def test_webhook_gate_resolves_aliases_but_keeps_orphan_acceptance_blocking(inventories, capsys):
    _, spool = inventories
    receipts = ReceiptStore(spool)
    task = {"feed_url": "https://example.invalid/sensitive", "entries": []}
    primary, _ = receipts.accept(b"sensitive", task, strategy="sensitive", revision="r1")
    alias, _ = receipts.accept(b"sensitive-alias", task, strategy="sensitive", revision="r1")
    assert inspect_both(inventories, capsys)["blockers"] == ["spool_accepted"]
    receipts.update_status(primary["delivery_id"], status="completed")
    before = {path: path.read_bytes() for path in spool.rglob("*") if path.is_file()}
    result = inspect_both(inventories, capsys, expected=0)
    assert result["spool"]["receipts"] == 2 and result["spool"]["accepted"] == 0
    assert {path: path.read_bytes() for path in spool.rglob("*") if path.is_file()} == before
    (receipts.intents / (alias["delivery_id"] + ".json")).unlink()
    assert inspect_both(inventories, capsys)["blockers"] == ["inventory_unavailable"]


@pytest.mark.parametrize("problem", ["missing", "same", "linked", "locked", "invalid", "fifo"])
def test_spool_missing_unsafe_or_busy_never_passes(inventories, capsys, problem):
    directory, spool = inventories
    if problem == "locked":
        with store._lock(spool / ".lock"):
            assert inspect_both(inventories, capsys)["blockers"] == ["inventory_unavailable"]
        assert inspect_both(inventories, capsys, expected=0)["ok"]
        return
    if problem == "missing":
        spool.rmdir()
    if problem == "same":
        inventories = directory, directory
    if problem == "linked":
        (spool / "inflight").symlink_to(directory, target_is_directory=True)
    if problem in {"invalid", "fifo"}:
        import os

        (spool / "receipts").mkdir()
        path = spool / "receipts" / ("a" * 64 + ".json")
        if problem == "fifo":
            os.mkfifo(path)
        else:
            path.write_bytes(b"sensitive")
            path.chmod(0o600)
    assert inspect_both(inventories, capsys)["blockers"] == ["inventory_unavailable"]
