"""A committed ledger verdict stays reusable after its cache row expires.

Cache retention can remove an old document before the next refresh.
Use its persisted verdict for the same link and strategy, even when only
the ledger row remains. A duplicate delivery must not start a new model call.
"""

import importlib
import re

import pytest

from core import processor
from db import database
from tests.test_natural_score_continuation import (  # noqa: F401
    FEED,
    LINK,
    PROMPT,
    TITLE,
    _entry,
    _make_due,
    _record,
    _rows,
    pipeline,
)


def _expire_cache_row(link=LINK):
    with database.get_connection() as connection:
        connection.execute("DELETE FROM news_cache WHERE link=?", (link,))
        connection.commit()


def _score_through_continuation(p):
    """Match the production shape: a deferral, then a completed continuation."""
    assert p.run()[1] == processor.SCORE_DEFERRED_REASON
    _make_due(p.cfg)
    p.control["mode"] = "recovered"
    assert p.resume()["completed"] == 1


def test_expired_cache_reuses_committed_pass_without_model_or_signal(pipeline):  # noqa: F811
    p = pipeline
    _score_through_continuation(p)
    cache, signals = _rows()
    assert len(cache) == len(signals) == 1
    _expire_cache_row()
    paid = len(p.calls)

    result, reason = p.run(persist=False)

    assert reason == "cache"
    assert result is not None and "8.0" in result.title
    assert len(p.calls) == paid
    assert _rows()[1] == signals


def test_expired_cache_tail_does_not_report_missing_cached_verdict(pipeline):  # noqa: F811
    p = pipeline
    _score_through_continuation(p)
    _expire_cache_row()
    paid = len(p.calls)

    item = _entry()
    result, reason = processor._feed_overflow_outcome(
        item, PROMPT, p.cfg, FEED, capture=False,
    )

    assert reason == "cache"
    assert result is not None and "8.0" in result.title
    assert len(p.calls) == paid


def test_expired_cache_keeps_filtered_verdict_filtered(pipeline):  # noqa: F811
    p = pipeline
    _score_through_continuation(p)
    _expire_cache_row()
    with database.get_connection() as connection:
        connection.execute(
            "UPDATE backtest_signals SET score=4.0 WHERE link=?", (LINK,),
        )
        connection.commit()
    paid = len(p.calls)

    result, reason = p.run(persist=False)

    assert (result, reason) == (None, "filtered")
    assert len(p.calls) == paid


@pytest.mark.parametrize("score,path", [(8.0, "unknown"), (8.0, ""), (11.0, "llm")])
def test_unreadable_frozen_verdict_is_an_entry_error_without_scoring(
    pipeline, score, path,  # noqa: F811
):
    p = pipeline
    _score_through_continuation(p)
    _expire_cache_row()
    with database.get_connection() as connection:
        connection.execute(
            "UPDATE backtest_signals SET score=?, score_path=? WHERE link=?",
            (score, path, LINK),
        )
        connection.commit()
    paid = len(p.calls)

    with pytest.raises(ValueError, match="committed score lacks a verifiable verdict"):
        p.run(persist=False)
    assert processor._feed_overflow_outcome(
        _entry(), PROMPT, p.cfg, FEED, capture=False,
    ) == (None, "missing_cached_verdict")
    assert len(p.calls) == paid
    assert _rows()[0] == [] and len(_rows()[1]) == 1


def test_unreadable_ledger_does_not_close_pending_journal(pipeline, monkeypatch):  # noqa: F811
    p = pipeline
    assert p.run()[1] == processor.SCORE_DEFERRED_REASON
    _make_due(p.cfg)
    previous = _record(p.cfg)
    paid = len(p.calls)
    monkeypatch.setattr(
        processor.DB, "get_latest_signal_verdict",
        lambda *_args: {"score_path": "unreadable", "score": 8.0},
    )

    result = p.resume()

    assert result["completed"] == 0 and result["errors"] == 1
    assert _record(p.cfg) == previous and len(p.calls) == paid


def test_rejection_bookkeeping_preserves_only_the_exact_code_digest(monkeypatch):
    config = importlib.import_module("core.config")
    digest = "1d602987fae22e34e1ea211530de013a31b3be7eea2ca31f161e34bea4f70e7d"
    monkeypatch.setattr(config, "_strategy_code_digest", lambda: digest)
    assert config._strategy_code_fingerprint() == "ce4eae8dbd9a"
    monkeypatch.setattr(config, "_strategy_code_digest", lambda: digest[:-1] + "0")
    assert config._strategy_code_fingerprint() == digest[:12]


def test_call_log_diagnostics_preserve_only_the_audited_strategy_digest(monkeypatch):
    config = importlib.import_module("core.config")
    audited = "3a623484ef69b4289a8b01fad3013b3caa4a01bcab3636574ab4c3d2bfecb635"
    monkeypatch.setattr(config, "_strategy_code_digest", lambda: audited)
    assert config._strategy_code_fingerprint() == "c31cba59e76e"

    unrelated = audited[:-1] + "0"
    monkeypatch.setattr(config, "_strategy_code_digest", lambda: unrelated)
    assert config._strategy_code_fingerprint() == unrelated[:12]


def test_ledger_repair_keeps_running_strategy_and_active_journal(
    pipeline, tmp_path, monkeypatch,  # noqa: F811
):
    p = pipeline
    config = importlib.import_module("core.config")
    config_file = tmp_path / "config.yaml"
    initial = "scoring_strategy_version: manual-v1\nprompts:\n  default: Initial prompt\n"
    config_file.write_text(initial, encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", str(config_file))
    baseline = "c31cba59e76e480ada2509c121b63122c3d13b8d9dedcd82684dd7772adf5156"
    ledger_fix = "67d30998ea693b91ad80b3217d5cd09a87ca34c222ca6a2fa73337cd251c54ff"
    monkeypatch.setattr(config, "_strategy_code_digest", lambda: baseline)
    previous = config.load_config()["scoring_strategy_version"]
    p.cfg["scoring_strategy_version"] = previous
    assert p.run()[1] == processor.SCORE_DEFERRED_REASON
    _make_due(p.cfg)

    monkeypatch.setattr(config, "_strategy_code_digest", lambda: ledger_fix)
    p.cfg["scoring_strategy_version"] = config.load_config()["scoring_strategy_version"]
    assert p.cfg["scoring_strategy_version"] == previous
    p.control["mode"] = "recovered"
    assert p.resume()["completed"] == 1
    _expire_cache_row()
    paid = len(p.calls)
    assert p.run(persist=False)[1] == "cache"
    assert len(p.calls) == paid and len(_rows()[1]) == 1

    config_file.write_text(initial.replace("Initial prompt", "Different prompt"), encoding="utf-8")
    assert config.load_config()["scoring_strategy_version"] != previous
    config_file.write_text(initial, encoding="utf-8")
    monkeypatch.setattr(config, "_strategy_code_digest", lambda: ledger_fix[:-1] + "0")
    assert config.load_config()["scoring_strategy_version"] != previous


@pytest.mark.parametrize("path,expected", [
    ("parse_error", "filtered"),
    ("quality_quarantine", "filtered"),
    ("llm_safe_neutral_grounding", "filtered"),
    ("similarity", "similarity"),
])
def test_expired_cache_preserves_non_passing_ledger_paths(
    pipeline, path, expected,  # noqa: F811
):
    p = pipeline
    _score_through_continuation(p)
    _expire_cache_row()
    with database.get_connection() as connection:
        connection.execute(
            "UPDATE backtest_signals SET score_path=? WHERE link=?", (path, LINK),
        )
        connection.commit()
    paid = len(p.calls)

    result, reason = p.run(persist=False)

    assert (result, reason) == (None, expected)
    assert len(p.calls) == paid


def _feed_xml(target_first):
    filler = "".join(
        f"<item><title>filler {number}</title>"
        f"<link>https://article.invalid/filler-{number}</link></item>"
        for number in range(5)
    )
    target = f"<item><title>{TITLE}</title><link>{LINK}</link></item>"
    items = target + filler if target_first else filler + target
    return (
        "<rss version='2.0'><channel><title>test source</title>"
        f"{items}</channel></rss>"
    ).encode()


@pytest.mark.parametrize("target_first", [True, False])
def test_refresh_reuses_ledger_pass_in_head_or_overflow(
    pipeline, monkeypatch, target_first,  # noqa: F811
):
    p = pipeline
    _score_through_continuation(p)
    _expire_cache_row()
    paid = len(p.calls)
    monkeypatch.setattr(processor, "resolve_scoring_contract", lambda cfg, **_kw: cfg)
    monkeypatch.setattr(processor, "Scorer", lambda: p.scorer)
    monkeypatch.setattr(
        processor, "_load_feed_bytes", lambda *_args, **_kwargs: _feed_xml(target_first),
    )
    monkeypatch.setattr(processor, "_repair_cached_feed_origins", lambda *_a: {})
    p.cfg.update({
        "_blacklist_re": re.compile("filler"),
        "max_entries": 5,
        "feeds": [{"url": FEED, "tier": "primary_news"}],
    })

    for _ in range(2):
        passed, stats, error, _title = processor.process_feed(
            FEED, PROMPT, cfg=p.cfg, check_output_cache=False,
        )
        assert error is None
        assert stats["entry_errors"] == 0
        assert stats["passed"] == 1
        assert stats["blacklist_hits"] == 5
        assert stats["api_calls"] == 0
        assert [entry.link for entry in passed] == [LINK]
        assert "8.0" in passed[0].title
        assert len(_rows()[1]) == 1
    assert len(p.calls) == paid
