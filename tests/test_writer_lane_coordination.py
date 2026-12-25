"""Continuation ticks share the cross-process refresh/enrichment writer lane."""
import fcntl

import pytest

from services import refresh
from services import score_continuation_worker as worker


class _HeldLock:
    def __init__(self, path):
        self.path = path
        self.handle = None

    def __enter__(self):
        self.handle = self.path.open("a+", encoding="utf-8")
        fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return self

    def __exit__(self, *_exc):
        self.handle.close()


def test_continuation_batch_skips_when_enrichment_or_refresh_holds_lock(
    monkeypatch, tmp_path,
):
    lock_path = tmp_path / "refresh-execution.lock"
    monkeypatch.setenv("AI_FILTER_REFRESH_LOCK", str(lock_path))
    monkeypatch.setattr(
        refresh, "resume_continuations", lambda *_a, **_k: pytest.fail("ran while busy"),
    )
    with _HeldLock(lock_path):
        result = refresh.run_continuations_batch({"scoring_strategy_version": "s"})
    assert result["skipped"] == "refresh_execution_lock_busy"
    assert result["attempted"] == 0 and result["retry_after_seconds"] >= 1
    assert refresh.REFRESH_BUSY == "refresh_busy"

    monkeypatch.setattr(
        refresh, "resume_continuations",
        lambda *_a, **_k: {"attempted": 1, "completed": 0, "deferred": 0,
                           "terminal_unscored": 0, "missing_verdict": 0, "errors": 0},
    )
    result = refresh.run_continuations_batch({"scoring_strategy_version": "s"})
    assert result["attempted"] == 1 and "skipped" not in result


def test_worker_run_once_closes_check_run_race_with_real_lock(monkeypatch, tmp_path):
    lock_path = tmp_path / "refresh-execution.lock"
    monkeypatch.setenv("AI_FILTER_REFRESH_LOCK", str(lock_path))
    monkeypatch.setattr(worker, "_refresh_running", lambda: False)
    monkeypatch.setattr(worker, "_resolve_cfg", lambda: pytest.fail("resolved while busy"))
    monkeypatch.setattr(worker, "_run_batch", lambda _cfg: pytest.fail("ran while busy"))
    with _HeldLock(lock_path):
        result = worker.run_once()
    assert result["skipped"] == "refresh_execution_lock_busy"
    assert 1 <= result["retry_after_seconds"] <= 60

    seen = []
    monkeypatch.setattr(worker, "_resolve_cfg", lambda: {"scoring_strategy_version": "s"})
    monkeypatch.setattr(
        worker, "_run_batch", lambda cfg: seen.append(cfg) or {"attempted": 1, "remaining": {}},
    )
    monkeypatch.setattr(worker, "_publish_live_queue", lambda _cfg: None)
    result = worker.run_once()
    assert result["attempted"] == 1 and seen == [{"scoring_strategy_version": "s"}]


def test_refresh_and_continuation_batch_inside_outer_lock_do_not_self_deadlock(
    monkeypatch, tmp_path,
):
    lock_path = tmp_path / "refresh-execution.lock"
    monkeypatch.setenv("AI_FILTER_REFRESH_LOCK", str(lock_path))
    monkeypatch.setattr(
        refresh, "resume_continuations",
        lambda *_a, **_k: {"attempted": 0, "completed": 0, "deferred": 0,
                           "terminal_unscored": 0, "missing_verdict": 0, "errors": 0},
    )
    with refresh.refresh_execution_lock() as acquired:
        assert acquired is True
        nested = refresh.run_continuations_batch({"scoring_strategy_version": "s"})
    assert nested["errors"] == 0 and "skipped" not in nested
    with _HeldLock(lock_path):
        with refresh.refresh_execution_lock() as acquired:
            assert acquired is False
