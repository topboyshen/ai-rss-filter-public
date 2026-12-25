"""A missing historical title blocks display without authorizing a second score."""

import pytest

from core import processor
from db import database
from services import natural_score_continuations as store
from services import refresh
from tests.test_ledger_verdict_reuse import _expire_cache_row
from tests.test_natural_continuation_terminal_outcomes import _real_refresh
from tests.test_natural_score_continuation import (
    FEED, LINK, PROMPT, SUMMARY, TITLE, _entry, _make_due, _record, _rows, pipeline,  # noqa: F401
)

LATER = LINK + "/later-normal"
PAYLOAD = {
    "title": TITLE, "link": LINK, "summary": SUMMARY, "prompt": PROMPT,
    "feed_url": FEED, "few_shot_context": "",
}


def _seed_scored_without_journal(p):
    p.control["mode"] = "recovered"
    result, reason = p.run(persist=False)
    assert result is not None and reason == "scored"
    assert _record(p.cfg) is None
    _expire_cache_row()
    return _rows()[1][0]


def _add_snapshot(base, title, *, observed_at):
    with database.get_connection() as conn:
        database._record_article_evidence(
            conn, event_id=base["event_id"], link=LINK, raw_title=title,
            feed_url=FEED, summary="", announcement_at=None, observed_at=observed_at,
        )
        conn.commit()


def _drop_binding(base):
    """Simulate one legacy decision row created before title bindings existed."""
    with database.get_connection() as conn:
        conn.execute(
            "DELETE FROM backtest_signal_title_bindings WHERE ledger_signal_id = ?",
            (base["id"],),
        )
        conn.commit()


def _binding_rows():
    with database.get_connection() as conn:
        return [
            tuple(row) for row in conn.execute(
                "SELECT ledger_signal_id, claim_key, snapshot_hash, binding_source "
                "FROM backtest_signal_title_bindings ORDER BY ledger_signal_id"
            )
        ]


def _state_counts():
    with database.get_connection() as conn:
        return {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("news_cache", "backtest_signals", "events", "event_evidence", "article_sources")
        }


def _notices(monkeypatch):
    notices = []
    monkeypatch.setattr(
        processor, "send_telegram_notification",
        lambda *args, **kwargs: notices.append((args, kwargs)),
    )
    return notices


def test_ambiguous_title_returns_missing_verdict_without_mutation(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    notices = _notices(monkeypatch)
    base = _seed_scored_without_journal(p)
    _drop_binding(base)
    _add_snapshot(base, "second historical publisher headline", observed_at=base["available_at"])
    notices.clear()
    paid, rows, counts = len(p.calls), _rows(), _state_counts()

    assert p.run(persist=False) == (None, "missing_cached_verdict")
    assert p.run(persist=False) == (None, "missing_cached_verdict")

    assert len(p.calls) == paid and _rows() == rows
    assert _state_counts() == counts and notices == []
    assert _record(p.cfg) is None


def test_bound_decision_reuses_exact_title_despite_extra_snapshots_and_restart(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    notices = _notices(monkeypatch)
    base = _seed_scored_without_journal(p)
    bindings = _binding_rows()
    assert len(bindings) == 1 and bindings[0][0] == base["id"]
    assert bindings[0][1].endswith(bindings[0][2])
    assert bindings[0][3] == "decision"
    _add_snapshot(base, "second historical publisher headline", observed_at=base["available_at"])
    _add_snapshot(base, "later future publisher headline", observed_at=base["available_at"] + 50)
    notices.clear()
    paid, rows, counts = len(p.calls), _rows(), _state_counts()
    processor._transport_retry_counts.clear()
    processor._transport_pending_writes.clear()
    p.scorer.clear_runtime_cache()

    for _ in range(2):
        result, reason = p.run(persist=False)
        assert reason == "cache" and result is not None
        assert result._raw_title == TITLE and TITLE in result.title
        assert "second historical" not in result.title
        assert "later future" not in result.title
    assert len(p.calls) == paid and _rows() == rows and _state_counts() == counts
    assert _binding_rows() == bindings and notices == []
    assert _record(p.cfg) is None


def test_bound_pending_continuation_reuses_without_tombstone(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    notices = _notices(monkeypatch)
    base = _seed_scored_without_journal(p)
    _add_snapshot(base, "second historical publisher headline", observed_at=base["available_at"])
    strategy = p.cfg["scoring_strategy_version"]
    assert store.enqueue(strategy, LINK, PAYLOAD, initial_attempts=0) == "stored"
    _make_due(p.cfg)
    notices.clear()
    paid, rows = len(p.calls), _rows()

    completed = p.resume()

    assert completed["attempted"] == completed["completed"] == 1
    assert completed["missing_verdict"] == completed["terminal_unscored"] == completed["errors"] == 0
    saved = _record(p.cfg)
    assert saved["state"] == "completed" and "stop_reason" not in saved
    assert saved["attempts"] == 0 and "payload" not in saved
    assert len(p.calls) == paid and _rows() == rows and notices == []
    repeated, reason = p.run(persist=False)
    assert reason == "cache" and repeated._raw_title == TITLE
    assert len(p.calls) == paid and _rows() == rows and notices == []


@pytest.mark.parametrize("path,score,expected", [
    ("llm_safe_neutral_grounding", 8.0, "filtered"),
    ("similarity", 8.0, "similarity"),
    ("llm", 4.0, "filtered"),
])
def test_ambiguous_rejection_needs_no_title_for_ordinary_feeds(
    pipeline, path, score, expected,  # noqa: F811
):
    from utils.scrapling_profiles import FIXED_SOURCES

    p = pipeline
    base = _seed_scored_without_journal(p)
    _drop_binding(base)
    _add_snapshot(base, "another historical title", observed_at=base["available_at"])
    with database.get_connection() as conn:
        conn.execute(
            "UPDATE backtest_signals SET score_path=?, score=?, selected=0 WHERE link=?",
            (path, score, LINK),
        )
        conn.commit()
    verdict = database.get_latest_signal_verdict(LINK, p.cfg["scoring_strategy_version"])
    assert verdict["title_status"] == "ambiguous_title"
    paid, rows = len(p.calls), _rows()

    assert p.run(persist=False) == (None, expected)
    assert processor._reuse_feed_tail_entry(_entry(), p.cfg, FEED) == (None, expected)
    # A worker must still leave the batch unconfirmed on ambiguous evidence.
    worker = FIXED_SOURCES["safe-data"]["listing_url"]
    assert processor._reuse_feed_tail_entry(_entry(), p.cfg, worker) == (
        None, "missing_cached_verdict",
    )
    assert len(p.calls) == paid and _rows() == rows
    assert _record(p.cfg) is None


def test_ambiguous_title_pending_continuation_is_tombstoned_and_restart_safe(
    monkeypatch, pipeline, caplog,  # noqa: F811
):
    p = pipeline
    notices = _notices(monkeypatch)
    base = _seed_scored_without_journal(p)
    _drop_binding(base)
    _add_snapshot(base, "second historical publisher headline", observed_at=base["available_at"])
    strategy = p.cfg["scoring_strategy_version"]
    assert store.enqueue(strategy, LINK, PAYLOAD, initial_attempts=0) == "stored"
    _make_due(p.cfg)
    notices.clear()
    paid, rows = len(p.calls), _rows()

    with caplog.at_level("WARNING"):
        first = p.resume()

    assert first["attempted"] == 1 and first["missing_verdict"] == 1
    assert first["terminal_unscored"] == 1 and first["completed"] == first["errors"] == 0
    saved = _record(p.cfg)
    assert saved["state"] == "invalid" and "payload" not in saved
    assert saved["stop_reason"] == "missing_cached_verdict"
    assert saved["stop_detail"] == "ambiguous_title"
    assert saved["attempts"] == 0
    assert len(p.calls) == paid and _rows() == rows and notices == []
    assert "ambiguous_title" in caplog.text and LINK not in caplog.text
    with database.get_connection() as conn:
        row = conn.execute(
            "SELECT state, outcome, error_type, result_returned FROM news_processing_logs "
            "ORDER BY finished_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
    assert tuple(row) == ("error", "error", "CommittedVerdictUnavailable", 0)

    processor._transport_retry_counts.clear()
    processor._transport_pending_writes.clear()
    p.scorer.clear_runtime_cache()
    second = p.resume()
    assert second["attempted"] == second["missing_verdict"] == second["terminal_unscored"] == 0
    assert _record(p.cfg) == saved
    assert len(p.calls) == paid and _rows() == rows and notices == []


def test_unique_frozen_title_reused_when_later_future_snapshot_exists(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    base = _seed_scored_without_journal(p)
    _add_snapshot(base, "later future headline", observed_at=base["available_at"] + 100)
    paid, rows = len(p.calls), _rows()

    result, reason = p.run(persist=False)

    assert reason == "cache" and result is not None
    assert result._raw_title == TITLE and TITLE in result.title
    assert "later future headline" not in result.title
    assert len(p.calls) == paid and _rows() == rows


def test_future_only_snapshot_is_missing_verdict(monkeypatch, pipeline):  # noqa: F811
    p = pipeline
    base = _seed_scored_without_journal(p)
    _add_snapshot(base, "future only headline", observed_at=base["available_at"] + 100)
    with database.get_connection() as conn:
        conn.execute(
            "DELETE FROM event_evidence WHERE source_uri=? AND claim_text=?",
            (LINK, TITLE),
        )
        conn.commit()
    notices = _notices(monkeypatch)
    notices.clear()
    paid, rows = len(p.calls), _rows()

    assert p.run(persist=False) == (None, "missing_cached_verdict")
    assert len(p.calls) == paid and _rows() == rows and notices == []


def test_missing_verdict_first_entry_does_not_block_later_entry_or_repeat_effect(
    monkeypatch, pipeline,  # noqa: F811
):
    p = pipeline
    notices = _notices(monkeypatch)
    base = _seed_scored_without_journal(p)
    _drop_binding(base)
    _add_snapshot(base, "second historical publisher headline", observed_at=base["available_at"])
    p.control["mode"] = "recovered"
    stats, _, _, items, _ = _real_refresh(monkeypatch, p)
    p.cfg["threshold"]["notify"] = 7.0
    items[:] = [
        _entry(),
        _entry(link=LATER, title="second normal publisher demand", summary="second summary"),
    ]
    notices.clear()
    paid = len(p.calls)
    before_counts = _state_counts()
    result = refresh._execute_feed_refresh()

    assert result["status"] == "partial" and result["entry_errors"] == 1
    assert result["missing_cached_verdict"] == 1
    assert result["succeeded_sources"] == 0 and result["partial_sources"] == 1
    assert stats[-1]["missing_cached_verdict"] == 1
    assert stats[-1]["passed"] == 1 and stats[-1]["entry_errors"] == 1
    isolated = _record(p.cfg)
    assert isolated["state"] == "invalid"
    assert isolated["stop_reason"] == "missing_cached_verdict"
    cache, signals = _rows(LATER)
    assert len(cache) == len(signals) == 1
    assert len(_rows()[1]) == 1 and _rows()[0] == []
    assert len(p.calls) == paid + 1 and len(notices) == 1
    assert result["collection_complete"] is False
    after_counts = _state_counts()
    assert after_counts["news_cache"] == before_counts["news_cache"] + 1
    assert after_counts["backtest_signals"] == before_counts["backtest_signals"] + 1
    assert after_counts["events"] >= before_counts["events"]
    assert after_counts["event_evidence"] >= before_counts["event_evidence"]

    processor._transport_retry_counts.clear()
    processor._transport_pending_writes.clear()
    p.scorer.clear_runtime_cache()
    with database.get_connection() as connection:
        failed_before = connection.execute(
            "SELECT COUNT(*) FROM news_processing_logs WHERE error_type=?",
            ("CommittedVerdictUnavailable",),
        ).fetchone()[0]
    second = refresh._execute_feed_refresh()
    assert second["entry_errors"] == second["missing_cached_verdict"] == 1
    assert stats[-1]["passed"] == 1 and second["status"] == "partial"
    assert len(p.calls) == paid + 1 and len(notices) == 1
    assert len(_rows(LATER)[1]) == 1 and len(_rows()[1]) == 1
    with database.get_connection() as connection:
        failed_after = connection.execute(
            "SELECT COUNT(*) FROM news_processing_logs WHERE error_type=?",
            ("CommittedVerdictUnavailable",),
        ).fetchone()[0]
    assert failed_after == failed_before == 1
