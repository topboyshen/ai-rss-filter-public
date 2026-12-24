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
