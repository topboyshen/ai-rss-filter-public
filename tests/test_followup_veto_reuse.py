"""Synthetic explicit-irrelevance veto persistence and reuse regression."""
import re

import feedparser
from xml.etree.ElementTree import fromstring
from unittest.mock import Mock
from core import processor as p
from tests.test_selection_chain_acceptance import FEED, _cfg, _FixedScorer

def test_irrelevant_veto_survives_expiry(database,monkeypatch):
    low="https://feeds.example.test/secondary"
    link="https://example.invalid/veto"
    cfg=_cfg(5.0,6.0)
    cfg.update(_blacklist_re=re.compile("$^"))
    cfg["feeds"].append(dict(cfg["feeds"][0], url=low,pass_threshold=4.5))
    scorer=_FixedScorer((5.7,"其他","与A股无关","⚖️"))
    track=Mock(wraps=scorer.score_stage1_with_identity)
    scorer.score_stage1_with_identity=track
    sent=Mock()
    monkeypatch.setattr(p,"send_telegram_notification",sent)
    def entry():
        return feedparser.FeedParserDict(title="社区举办趣味跑步活动",link=link,summary="")
    def run(source):
        return p.process_entry(entry(),[],"prompt",cfg,scorer=scorer,feed_url=source)
    assert run(FEED)==(None,"filtered")
    assert run(low)==(None,"filtered")
    with database.get_connection() as conn:
        row=conn.execute("SELECT score,tag,logic FROM news_cache WHERE link=?",(link,)).fetchone()
        assert tuple(row)==(4.9,"其他","与A股无关")
        conn.execute("DELETE FROM news_cache WHERE link=?",(link,))
        conn.commit()
    assert run(FEED)==(None,"filtered")
    output,reason=run(low)
    tail=p._feed_overflow_outcome(entry(),"prompt",cfg,low,capture=False)
    xml=p.build_rss_xml([output] if output else [],"demo",low,low,cfg)
    with database.get_connection() as conn:
        ledger=[tuple(r) for r in conn.execute("SELECT score,score_path,selected FROM backtest_signals WHERE link=?",(link,))]
        signals=[tuple(r) for r in conn.execute("SELECT o.selected FROM integration_signal_outbox o JOIN backtest_signals s ON s.id=o.ledger_signal_id WHERE s.link=?",(link,))]
    print("warm=filtered expired=",reason,"tail=",tail[1],"RSS=",fromstring(xml).findtext("channel/item/title"),"ledger=",ledger,"outbox=",signals,"scorer=",track.call_count,"notify=",sent.call_count)
    assert track.call_count==1 and not sent.called and ledger==[(4.9,"llm",0)]
    assert (output,reason)==(None,"filtered") and tail==(None,"filtered")


def test_missing_cache_logic_cannot_bypass_ledger_veto_or_promote(database,monkeypatch):
    from services.intelligence_query import query_briefing_tuples, query_feed_tuples
    low="https://feeds.example.test/secondary-veto"
    link="https://example.invalid/veto-missing-logic"
    cfg=_cfg(5.0,6.0)
    cfg.update(_blacklist_re=re.compile("$^"))
    cfg["feeds"].append(dict(cfg["feeds"][0], url=low, pass_threshold=4.5, aggregation_threshold=4.5))
    scorer=_FixedScorer((5.7,"其他","与A股无关","⚖️"))
    monkeypatch.setattr(p,"send_telegram_notification",Mock())
    def run(source):
        entry=feedparser.FeedParserDict(title="社区举办趣味跑步活动",link=link,summary="")
        return p.process_entry(entry,[],"prompt",cfg,scorer=scorer,feed_url=source)
    assert run(FEED)==(None,"filtered")
    with database.get_connection() as conn:
        conn.execute("UPDATE news_cache SET logic='' WHERE link=?",(link,))
        conn.commit()
    assert run(low)==(None,"filtered")
    with database.get_connection() as conn:
        ledger=[tuple(r) for r in conn.execute(
            "SELECT irrelevance_veto, selected FROM backtest_signals WHERE link=?",(link,)
        )]
        outbox=[r[0] for r in conn.execute(
            "SELECT selected FROM integration_signal_outbox"
        )]
    assert ledger == [(1, 0)] and outbox == [0]
    assert scorer.calls == 1
    assert {row["feed_url"] for row in database.get_article_sources(link)} == {FEED, low}
    assert not query_briefing_tuples(cfg, feed_url=low)
    assert not query_feed_tuples(cfg, feed_url=FEED, preview=True)
    assert not query_feed_tuples(cfg, feed_url=low, preview=True)
    assert not database.get_recent_entries(cfg=cfg)


def test_repeated_cache_write_keeps_frozen_veto_reason(database,monkeypatch):
    link="https://example.invalid/veto-cache-reason"
    cfg=_cfg(5.0,6.0)
    cfg.update(_blacklist_re=re.compile("$^"))
    scorer=_FixedScorer((5.7,"其他","与A股无关","⚖️"))
    monkeypatch.setattr(p,"send_telegram_notification",Mock())
    assert p.process_entry(
        feedparser.FeedParserDict(title="社区举办趣味跑步活动",link=link,summary=""),
        [],"prompt",cfg,scorer=scorer,feed_url=FEED,
    )==(None,"filtered")
    database.set_cached_entry(
        link, "标题", "社区举办趣味跑步活动", 4.9, "其他", "有一定关联",
        strategy_version=cfg["scoring_strategy_version"], score_path="llm",
    )
    with database.get_connection() as conn:
        assert conn.execute("SELECT logic FROM news_cache WHERE link=?",(link,)).fetchone()[0]=="与A股无关"


def test_preview_respects_only_latest_matching_strategy_veto(database):
    from services.intelligence_query import query_feed_tuples

    link = "https://example.invalid/veto-revision"
    cfg = _cfg(5.0, 6.0)
    strategy = cfg["scoring_strategy_version"]
    database.set_cached_entry(
        link, "标题", "公告原始标题", 5.2, "其他", "正常新闻",
        feed_url=FEED, strategy_version=strategy, score_path="llm",
    )

    def preview():
        return [row[0] for row in query_feed_tuples(cfg, feed_url=FEED, preview=True)]

    def append(key, version, at, reason):
        with database.get_connection() as conn:
            conn.execute(
                "INSERT INTO backtest_signals (signal_key, link, available_at, scored_at, "
                "recorded_at, score, strategy_version, aggregation_threshold, veto_logic) "
                "VALUES (?, ?, ?, ?, ?, 5.2, ?, 6, ?)",
                (key, link, at, at, at, version, reason),
            )
            conn.commit()

    append("other", strategy + "-other", 30, "与A股无关")
    assert preview() == [link]
    append("veto", strategy, 20, "与A股无关")
    append("older", strategy, 10, "")
    assert preview() == []
    append("revision", strategy, 20, "")
    assert preview() == [link]
