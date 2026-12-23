"""C batch: confirmed policy-action semantics change the strategy contract."""

import importlib
import time

from core import processor
from db import database
from services import natural_score_continuations as store
from services import natural_scoring
from tests.test_selection_chain_acceptance import (
    FEED,
    _FixedScorer,
    _SummaryFeedEntry,
    _briefing_row,
    _cfg,
    _ledger_rows,
    _outbox_rows,
    _telegram_outbox_count,
)

OLD = "policy-action:old-strategy"
NEW = "policy-action:new-strategy"
TITLE = "央行召开货币政策会议决定全面降准0.5个百分点"
ACTION_SUMMARY = "决定全面降准0.5个百分点"


def _strategy_cfg(strategy, *, telegram=False, notify_threshold=9.0):
    cfg = _cfg(4.8, 6.5, telegram=telegram, notify_threshold=notify_threshold)
    cfg["scoring_strategy_version"] = strategy
    return cfg


def _payload(link):
    return {
        "title": TITLE, "link": link, "summary": ACTION_SUMMARY,
        "prompt": "prompt", "feed_url": FEED, "few_shot_context": "",
    }


def test_policy_action_semantics_use_new_strategy_identity(tmp_path, monkeypatch):
    config = importlib.import_module("core.config")
    baseline_digest = "b69af3316a7960b065c01f45f6e985d73ce10d6ed4373586048fbf40bd962637"
    candidate_digest = config._strategy_code_digest()
    assert candidate_digest != baseline_digest
    assert config._strategy_code_fingerprint() == candidate_digest[:12]
    assert config._strategy_code_fingerprint() != "23367c0cabf5"

    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        "prompts:\n  default: Example\n"
        "threshold:\n  pass: 7.0\n"
        "llm_routing:\n  stage1: [first]\n  stage2: [first]\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "CONFIG_PATH", str(config_file))
    actual_version = config.load_config()["scoring_strategy_version"]
    monkeypatch.setattr(config, "_strategy_code_digest", lambda: baseline_digest)
    baseline_version = config.load_config()["scoring_strategy_version"]
    monkeypatch.setattr(config, "_strategy_code_digest", lambda: candidate_digest)
    candidate_version = config.load_config()["scoring_strategy_version"]
    assert candidate_version == actual_version
    assert baseline_version != candidate_version
    assert len(actual_version) == 12


def test_strategy_switch_scores_new_verdict_once_and_keeps_old_ledger():
    database.init_db()
    link = "https://example.test/strategy-switch/cache-ledger"
    old_scorer = _FixedScorer((5.0, "货币政策", "会议召开", "⚖️"))
    old_result, old_reason = processor.process_entry(
        _SummaryFeedEntry(TITLE, link, ACTION_SUMMARY),
        [], "prompt", _strategy_cfg(OLD), scorer=old_scorer, feed_url=FEED,
    )
    assert old_result is not None and old_scorer.calls == 1
    old_ledger = _ledger_rows(link)
    old_outbox = _outbox_rows(link)
    assert len(old_ledger) == len(old_outbox) == 1
    assert old_ledger[0]["score"] == 5.0 and old_ledger[0]["selected"] == 0
    with database.get_connection() as conn:
        old_cache = conn.execute(
            "SELECT score, strategy_version FROM news_cache WHERE link = ?", (link,),
        ).fetchone()
    assert tuple(old_cache) == (5.0, OLD)

    new_scorer = _FixedScorer((7.0, "货币政策", "会议召开", "⚖️"))
    new_result, new_reason = processor.process_entry(
        _SummaryFeedEntry(TITLE, link, ACTION_SUMMARY),
        [], "prompt", _strategy_cfg(NEW, telegram=True, notify_threshold=6.5),
        scorer=new_scorer, feed_url=FEED,
    )
    assert new_result is not None and new_scorer.calls == 1
    ledger = _ledger_rows(link)
    outbox = _outbox_rows(link)
    assert len(ledger) == 2 and len(outbox) == 2
    assert [row["score"] for row in ledger] == [5.0, 7.0]
    assert [row["selected"] for row in ledger] == [0, 1]
    assert [row["selected"] for row in outbox] == [0, 1]
    assert outbox[-1]["score"] == 7.0
    assert _telegram_outbox_count(link, NEW) == 1
    with database.get_connection() as conn:
        new_cache = conn.execute(
            "SELECT score, strategy_version FROM news_cache WHERE link = ?", (link,),
        ).fetchone()
    assert tuple(new_cache) == (7.0, NEW)

    # Duplicate new-strategy delivery hits cache; no second call or outbox row.
    cached_result, cached_reason = processor.process_entry(
        _SummaryFeedEntry(TITLE, link, ACTION_SUMMARY),
        [], "prompt", _strategy_cfg(NEW, telegram=True, notify_threshold=6.5),
        scorer=new_scorer, feed_url=FEED,
    )
    assert cached_reason == "cache" and cached_result is not None
    assert new_scorer.calls == 1 and _ledger_rows(link) == ledger and _outbox_rows(link) == outbox
    assert _telegram_outbox_count(link, NEW) == 1
    assert _telegram_outbox_count(link, OLD) == 0

    # Cache expiry reuses the frozen new-strategy ledger verdict only.
    with database.get_connection() as conn:
        conn.execute("DELETE FROM news_cache WHERE link = ?", (link,))
        conn.commit()
    reused, reused_reason = processor.process_entry(
        _SummaryFeedEntry(TITLE, link, ACTION_SUMMARY),
        [], "prompt", _strategy_cfg(NEW, telegram=True, notify_threshold=6.5),
        scorer=new_scorer, feed_url=FEED,
    )
    assert reused_reason == "cache" and reused is not None and "7.0" in reused.title
    assert new_scorer.calls == 1 and _ledger_rows(link) == ledger and _outbox_rows(link) == outbox
    assert _telegram_outbox_count(link, NEW) == 1


def test_strategy_switch_terminalizes_old_pending_and_preserves_frozen_write():
    database.init_db()
    pending_link = "https://example.test/strategy-switch/pending"
    frozen_link = "https://example.test/strategy-switch/frozen"
    assert store.enqueue(OLD, pending_link, _payload(pending_link), initial_attempts=0) == "stored"
    assert store.enqueue(OLD, frozen_link, _payload(frozen_link), initial_attempts=1) == "stored"
    with store.locked_record(OLD, frozen_link) as record:
        record.save(record.data | {
            "state": "commit_pending", "frozen_result": {"score": 7.0},
            "attempts": 1, "updated_at": time.time(),
        })
    calls = []

    def run_entry(*args, **kwargs):
        calls.append((args, kwargs))
        return None, "scored"

    summary = natural_scoring.resume_continuations(
        _strategy_cfg(NEW), run_entry=run_entry,
    )

    assert calls == [] and summary["attempted"] == 0
    with store.locked_record(OLD, pending_link) as record:
        assert record is not None and record.data["state"] == "contract_changed"
        assert "payload" not in record.data
    with store.locked_record(OLD, frozen_link) as record:
        assert record is not None and record.data["state"] == "commit_pending"
        assert record.data["manual_review"] == "contract_changed"
        assert record.data["frozen_result"] == {"score": 7.0}
        assert record.data["payload"]["link"] == frozen_link


def test_old_strategy_isolation_does_not_block_new_strategy_decision():
    database.init_db()
    link = "https://example.test/strategy-switch/isolated"
    assert store.record_missing_verdict(OLD, link, "ambiguous_title") == "stored"
    scorer = _FixedScorer((7.0, "货币政策", "会议召开", "⚖️"))
    result, reason = processor.process_entry(
        _SummaryFeedEntry(TITLE, link, ACTION_SUMMARY),
        [], "prompt", _strategy_cfg(NEW), scorer=scorer, feed_url=FEED,
    )
    assert result is not None and scorer.calls == 1
    with store.locked_record(OLD, link) as record:
        assert record is not None and store.is_missing_verdict(record.data)
    ledger = _ledger_rows(link)
    assert len(ledger) == 1 and ledger[0]["selected"] == 1 and ledger[0]["score"] == 7.0
    with database.get_connection() as conn:
        row = conn.execute(
            "SELECT strategy_version FROM backtest_signals WHERE link = ?", (link,),
        ).fetchone()
    assert row[0] == NEW


def test_old_strategy_cap_marker_does_not_block_new_strategy_briefing():
    database.init_db()
    link = "https://example.test/strategy-switch/cap-marker"
    old_capped_title = "央行召开货币政策会议，市场预期降准0.5个百分点"
    old_scorer = _FixedScorer((7.0, "货币政策", "会议召开", "⚖️"))
    old_result, _ = processor.process_entry(
        _SummaryFeedEntry(old_capped_title, link),
        [], "prompt", _strategy_cfg(OLD), scorer=old_scorer, feed_url=FEED,
    )
    assert old_result is not None and old_scorer.calls == 1
    assert _ledger_rows(link)[0]["score"] == 5.0
    assert _briefing_row(_strategy_cfg(OLD), link) is None
    with database.get_connection() as conn:
        marker = conn.execute(
            "SELECT capped FROM article_content_caps "
            "WHERE link = ? AND strategy_version = ?", (link, OLD),
        ).fetchone()
    assert marker is not None and marker[0] == 1

    new_scorer = _FixedScorer((7.0, "货币政策", "会议召开", "⚖️"))
    new_result, _ = processor.process_entry(
        _SummaryFeedEntry(TITLE, link, ACTION_SUMMARY),
        [], "prompt", _strategy_cfg(NEW), scorer=new_scorer, feed_url=FEED,
    )
    assert new_result is not None and new_scorer.calls == 1
    assert [row["score"] for row in _ledger_rows(link)] == [5.0, 7.0]
    assert [row["selected"] for row in _ledger_rows(link)] == [0, 1]
    assert _briefing_row(_strategy_cfg(NEW), link) is not None
    with database.get_connection() as conn:
        rows = conn.execute(
            "SELECT strategy_version, capped FROM article_content_caps WHERE link = ?",
            (link,),
        ).fetchall()
    assert {tuple(row) for row in rows} == {(OLD, 1)}

