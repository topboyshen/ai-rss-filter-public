"""Regression coverage for the post-deploy P0-A/P0-B review findings."""

import json
import sqlite3
from pathlib import Path

from core import processor
from db import database
from scripts import check_continuation_cutover as cut
from scripts import independent_drain_inventory as drain
from services import natural_score_continuations as store
from services import overflow_reconciliation as rec
from services import refresh
from tests.test_frozen_title_missing_verdict import (
    _add_snapshot, _expire_cache_row, _record, _rows, LINK, FEED, PAYLOAD, pipeline,  # noqa: F401
)
from tests.test_natural_continuation_terminal_outcomes import _real_refresh
from tests.test_overflow_reconciliation import _capped


def _add(tracker, suffix):
    tracker.record_unadmitted(tracker.strategy, LINK + suffix, FEED, "overflow_journal_full")


def _first(strategy="s"):
    tracker = rec.RoundTracker(strategy)
    _add(tracker, "/A")
    assert tracker.flush()["registry"]["total"] == 1
    return rec._state_path()


def test_state_is_outside_journal_and_inventory_accepts_it(pipeline):  # noqa: F811
    store._private_directory(store.journal_directory())
    assert cut.inspect_journal(store.journal_directory(), 8192)["ok"]
    drain._journal(drain.Reader(5), store.journal_directory())
    state_path = _first()
    assert state_path.parent != store.journal_directory()
    assert state_path.parent.parent == store.journal_directory().parent
    tracker = rec.RoundTracker("s")
    tracker.note_event("s", LINK + "/A", "completed")
    assert tracker.flush()["registry"]["unknown"] == 0
    assert cut.inspect_journal(store.journal_directory(), 8192)["ok"]
    drain._journal(drain.Reader(5), store.journal_directory())


def test_invalid_state_degrades_without_blocking_refresh(monkeypatch, pipeline):  # noqa: F811
    _real_refresh(monkeypatch, pipeline)
    path = _first(pipeline.cfg["scoring_strategy_version"])
    data = json.loads(path.read_bytes())
    del next(iter(data["records"].values()))["status"]
    path.write_text(json.dumps(data), encoding="utf-8")
    saved = path.read_bytes()
    result = refresh._execute_feed_refresh()
    assert result["source_entries"] == 1
    summary = result["overflow_reconciliation"]
    assert summary["state_persisted"] is False
    assert summary["tracking_complete"] is False
    assert summary["state_read_status"] == "invalid_state"
    assert path.read_bytes() == saved


def test_transient_state_read_preserves_old_file(monkeypatch):
    path = _first()
    saved = path.read_bytes()
    tracker = rec.RoundTracker("s")
    _add(tracker, "/B")
    original = Path.read_bytes

    def fail(target):
        if target == path:
            raise OSError("synthetic read failure")
        return original(target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", fail)
        summary = tracker.flush()
    assert summary["state_persisted"] is False
    assert summary["state_read_status"] == "read_failed"
    assert path.read_bytes() == saved


def test_tracker_flush_failure_does_not_block_refresh(monkeypatch, pipeline):  # noqa: F811
    _real_refresh(monkeypatch, pipeline)
    monkeypatch.setattr(rec, "safe_flush", lambda tracker: rec._DegradedTracker(
        tracker.strategy, "flush_failed",
    ).flush())
    result = refresh._execute_feed_refresh()
    assert result["source_entries"] == 1
    assert result["overflow_reconciliation"]["tracking_complete"] is False


def test_capacity_bound_trims_updated_and_new_records(monkeypatch):
    monkeypatch.setattr(rec, "MAX_RECORDS", 2)
    tracker = rec.RoundTracker("s")
    _add(tracker, "/A")
    _add(tracker, "/B")
    assert tracker.flush()["registry"]["total"] == 2
    tracker = rec.RoundTracker("s")
    _add(tracker, "/C")
    _add(tracker, "/D")
    tracker.note_event("s", LINK + "/A", "completed")
    summary = tracker.flush()
    assert summary["state_persisted"] is True
    assert summary["registry"]["total"] <= 2
    assert len(json.loads(rec._state_path().read_bytes())["records"]) <= 2


def test_capacity_bound_holds_at_real_limit():
    assert rec.MAX_RECORDS == 1024
    _first()
    tracker = rec.RoundTracker("s")
    for index in range(1024):
        _add(tracker, f"/{index}")
    tracker.note_event("s", LINK + "/A", "completed")
    summary = tracker.flush()
    assert summary["state_persisted"] is True
    assert len(json.loads(rec._state_path().read_bytes())["records"]) <= 1024


def test_overview_is_strategy_scoped(pipeline):  # noqa: F811
    _first("s1")
    assert rec.overview("s1")["total"] == 1
    scoped = rec.overview("s2")
    assert scoped["total"] == scoped["recovered"] == scoped["unknown"] == 0
    assert scoped["global_total"] == 1


def test_head_busy_is_counted_once_from_final_durability(monkeypatch, pipeline):  # noqa: F811
    _real_refresh(monkeypatch, pipeline)

    def busy(*_args, **_kwargs):
        raise store.ContinuationBusy("synthetic busy")

    monkeypatch.setattr(store, "locked_record", busy)
    result = refresh._execute_feed_refresh()
    assert result["score_deferred_unadmitted"] == 1
    summary = result["overflow_reconciliation"]
    assert summary["unadmitted_occurrences"] == summary["unique_identities"] == 1
    assert summary["by_reason"] == {"head_storage_busy": 1}


def test_disabled_feed_terminal_is_not_reported_as_recovered(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    _capped(monkeypatch, p)
    strategy = p.cfg["scoring_strategy_version"]
    monkeypatch.setattr(store, "MAX_ACTIVE_RECORDS", 0)
    assert refresh._execute_feed_refresh()["rss_overflow_unadmitted"] == 1
    monkeypatch.setattr(store, "MAX_ACTIVE_RECORDS", 128)
    assert refresh._execute_feed_refresh()["rss_overflow_admitted_pending"] == 1
    from tests.test_natural_score_continuation import _make_due
    _make_due(p.cfg)
    p.cfg["feeds"] = []
    result = refresh.run_continuations_batch(p.cfg)
    assert result["terminal_unscored"] == 1
    assert _record(p.cfg)["state"] == "contract_changed"
    overview = rec.overview(strategy)
    assert overview["recovered"] == 0
    assert overview["terminal"] == 1
    assert overview["admitted_pending"] == 0


def test_completed_record_repeats_missing_verdict_without_duplicate_error(monkeypatch, pipeline):  # noqa: F811
    from tests.test_ledger_verdict_reuse import _score_through_continuation

    p = pipeline
    _score_through_continuation(p)
    base = _rows()[1][0]
    _expire_cache_row()
    _add_snapshot(base, "other historical title", observed_at=base["available_at"])
    before = _record(p.cfg)
    assert before["state"] == "completed"
    paid = len(p.calls)
    for _ in range(2):
        assert p.run(persist=True) == (None, "missing_cached_verdict")
    assert _record(p.cfg) == before and len(p.calls) == paid
    with database.get_connection() as connection:
        number = connection.execute(
            "SELECT COUNT(*) FROM news_processing_logs "
            "WHERE error_type='CommittedVerdictUnavailable'",
        ).fetchone()[0]
    assert number == 1


def test_commit_pending_lost_ack_isolated_with_frozen_result(monkeypatch, pipeline):  # noqa: F811
    from tests.test_natural_score_continuation import _make_due, _rows as rows
    from tests.test_ledger_verdict_reuse import _expire_cache_row as expire

    p = pipeline
    assert p.run()[1] == processor.SCORE_DEFERRED_REASON
    p.control["mode"] = "recovered"
    _make_due(p.cfg)
    real_write = processor.DB.set_cached_entry

    def lost_ack(*args, **kwargs):
        real_write(*args, **kwargs)
        raise sqlite3.OperationalError("lost ack after synthetic commit")

    with monkeypatch.context() as patch:
        patch.setattr(processor.DB, "set_cached_entry", lost_ack)
        assert p.resume()["errors"] == 1
    before = _record(p.cfg)
    assert before["state"] == "commit_pending" and before["frozen_result"]
    base = rows()[1][0]
    expire()
    _add_snapshot(base, "other historical title", observed_at=base["available_at"])
    processor._transport_retry_counts.clear()
    processor._transport_pending_writes.clear()
    p.scorer.clear_runtime_cache()
    _make_due(p.cfg)
    paid = len(p.calls)
    one = p.resume()
    saved = _record(p.cfg)
    assert one["terminal_unscored"] == 1 and one["errors"] == 0
    assert saved["state"] == "commit_pending"
    assert saved["manual_review"] == "contract_changed"
    assert saved["stop_reason"] == "missing_cached_verdict"
    assert saved["stop_detail"] == "ambiguous_title"
    assert saved["frozen_result"] == before["frozen_result"]
    assert saved["payload"] == before["payload"]
    p.scorer.clear_runtime_cache()
    two = p.resume()
    assert two["attempted"] == 0
    assert _record(p.cfg) == saved and len(p.calls) == paid


def test_missing_verdict_record_uses_rollback_safe_representation(pipeline):  # noqa: F811
    strategy = pipeline.cfg["scoring_strategy_version"]
    assert store.record_missing_verdict(strategy, LINK, "ambiguous_title") == "stored"
    raw = json.loads((store.journal_directory() / (
        store.identity(strategy, LINK)[2] + ".json"
    )).read_bytes())
    assert raw["state"] == "invalid"
    assert "payload" not in raw and "frozen_result" not in raw
    assert raw["stop_reason"] == "missing_cached_verdict"
    assert raw["stop_detail"] == "ambiguous_title"
    assert store.pending(strategy) == []
    overview = store.overview(strategy)
    assert overview["missing_verdict"] == 1
    assert overview["terminal"] == 1


def test_missing_verdict_persistence_failure_keeps_pending_and_reports_error(monkeypatch, pipeline):  # noqa: F811
    from tests.test_frozen_title_missing_verdict import _seed_scored_without_journal
    from tests.test_natural_score_continuation import _make_due

    p = pipeline
    base = _seed_scored_without_journal(p)
    _add_snapshot(base, "second historical publisher headline", observed_at=base["available_at"])
    strategy = p.cfg["scoring_strategy_version"]
    assert store.enqueue(strategy, LINK, PAYLOAD, initial_attempts=0) == "stored"
    _make_due(p.cfg)

    def fail(*_args, **_kwargs):
        raise OSError("synthetic isolation write failure")

    with monkeypatch.context() as patch:
        patch.setattr(store, "stop_record", fail)
        first = p.resume()
    assert first["errors"] == 1 and first["missing_verdict"] == 0
    pending = _record(p.cfg)
    assert pending["state"] == "pending" and "payload" in pending
    assert not pending.get("manual_review")
    second = p.resume()
    assert second["missing_verdict"] == 1 and second["errors"] == 0
    assert _record(p.cfg)["stop_reason"] == "missing_cached_verdict"


def test_audited_postdeploy_digest_keeps_baseline_fingerprint(monkeypatch):
    config = __import__("importlib").import_module("core.config")
    digest = "2d934cc16c289592663a894054515e138c3a179f4ef6168fa7f16efae5a6d206"
    monkeypatch.setattr(config, "_strategy_code_digest", lambda: digest)
    assert config._strategy_code_fingerprint() == "23367c0cabf5"
    near = digest[:-1] + "0"
    monkeypatch.setattr(config, "_strategy_code_digest", lambda: near)
    assert config._strategy_code_fingerprint() == near[:12]


def test_code_mapping_does_not_hide_scoring_config_changes(tmp_path, monkeypatch):
    config = __import__("importlib").import_module("core.config")
    digest = "2d934cc16c289592663a894054515e138c3a179f4ef6168fa7f16efae5a6d206"
    monkeypatch.setattr(config, "_strategy_code_digest", lambda: digest)
    config_file = tmp_path / "config.yml"
    monkeypatch.setattr(config, "CONFIG_PATH", str(config_file))
    base = (
        "prompts:\n  default: Example\n"
        "threshold:\n  pass: 7.0\n"
        "llm_routing:\n  stage1: [first]\n  stage2: [first]\n"
    )
    config_file.write_text(base, encoding="utf-8")
    original = config.load_config()["scoring_strategy_version"]
    for changed in (
        base.replace("Example", "Changed prompt"),
        base.replace("pass: 7.0", "pass: 8.5"),
        base.replace("stage2: [first]", "stage2: [second]"),
    ):
        config_file.write_text(changed, encoding="utf-8")
        assert config.load_config()["scoring_strategy_version"] != original


def test_tracker_start_and_close_failures_do_not_block_refresh(monkeypatch, pipeline):  # noqa: F811
    _real_refresh(monkeypatch, pipeline)

    def broken_init(self, strategy, *, now=None):
        raise RuntimeError("synthetic tracker start failure")

    with monkeypatch.context() as patch:
        patch.setattr(rec.RoundTracker, "__init__", broken_init)
        result = refresh._execute_feed_refresh()
    assert result["source_entries"] == 1
    assert result["overflow_reconciliation"]["tracking_complete"] is False

    def broken_close(tracker):
        raise RuntimeError("synthetic tracker close failure")

    with monkeypatch.context() as patch:
        patch.setattr(rec, "close", broken_close)
        result = refresh._execute_feed_refresh()
    assert result["source_entries"] == 1
