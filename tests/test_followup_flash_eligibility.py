"""Synthetic cross-source market flash eligibility regression."""
from copy import deepcopy
import re
from unittest.mock import Mock

import feedparser
import pytest

from core import processor
from core.config import DEFAULTS, _validate_config_shape
from db.integration_outbox import is_exportable_score_path
from scoring_provenance import (
    FORMAL_SIGNAL_SCORE_PATHS,
    MARKET_FLASH_VALUES,
    SEMANTIC_RESOLUTION_MARKET_FLASH,
)
from services.intelligence_query import query_briefing_tuples
from tests.test_selection_chain_acceptance import FEED, _cfg, _FixedScorer


@pytest.mark.parametrize("flash", [True,False], ids=["market-flash", "same-score-llm"])
def test_flash_cache_selection(database, monkeypatch, flash):
    second = "https://example.invalid/secondary"
    link = "https://example.invalid/flash"
    cfg = deepcopy(DEFAULTS)
    cfg.update(_cfg(5.0, 6.0))
    cfg["feeds"][0].update(name="A", enabled=True)
    cfg["feeds"].append(dict(cfg["feeds"][0], name="B", url=second,
                             pass_threshold=3.0, aggregation_threshold=3.0))
    _validate_config_shape(cfg)
    cfg["_blacklist_re"] = re.compile("$^")
    thresholds = database.get_feed_thresholds(cfg, second)
    assert thresholds["aggregation"] == thresholds["pass"] == 3.0
    scorer = (_FixedScorer(MARKET_FLASH_VALUES, SEMANTIC_RESOLUTION_MARKET_FLASH,
                           "local_market_flash_rule") if flash else
              _FixedScorer((3.0,"产业","事件披露","⚖️")))
    checked = Mock(wraps=scorer.score_stage1_with_identity)
    scorer.score_stage1_with_identity = checked
    monkeypatch.setattr(processor, "send_telegram_notification", Mock())
    def run(source):
        entry = feedparser.FeedParserDict(title="科创50指数跌超6%。", link=link, summary="")
        return processor.process_entry(entry, [], "demo", cfg, scorer=scorer, feed_url=source)
    assert run(FEED) == (None, "filtered")
    assert run(second)[1] == "cache"
    assert checked.call_count == 1
    with database.get_connection() as conn:
        rows = [tuple(r) for r in conn.execute(
            "SELECT score_path, score, signal_stage, selected FROM backtest_signals "
            "WHERE link=? ORDER BY id", (link,))]
        export = [r[0] for r in conn.execute(
            "SELECT o.selected FROM integration_signal_outbox o "
            "JOIN backtest_signals b ON b.id=o.ledger_signal_id WHERE b.link=? ORDER BY o.seq",
            (link,))]
    path = rows[-1][0]
    highlighted = any(r[0] == link for r in query_briefing_tuples(cfg, feed_url=second))
    print("thresholds", thresholds, "ledger", rows,"outbox",export,
          "formal",path in FORMAL_SIGNAL_SCORE_PATHS,"briefing_source",highlighted)
    assert (path in FORMAL_SIGNAL_SCORE_PATHS) == is_exportable_score_path(path) == (not flash)
    assert export == ([] if flash else [0,1])
    assert [r[-1] for r in rows] == ([0] if flash else [0,1])
