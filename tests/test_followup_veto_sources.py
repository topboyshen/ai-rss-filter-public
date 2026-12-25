"""Synthetic explicit-veto source-change regression without live data."""
import re
from unittest.mock import Mock
from xml.etree.ElementTree import fromstring
import pytest
from core import processor as p
from tests.test_selection_chain_acceptance import FEED, _cfg, _FixedScorer


@pytest.mark.parametrize("veto", [True,False],ids=["explicit-veto","plain-low-score"])
@pytest.mark.parametrize("keep", [True,False],ids=["expiry","no-reject-cache"])
def test_source_change(database,monkeypatch,veto,keep):
    secondary="https://feeds.example.test/secondary"
    link="https://example.invalid/veto"
    cfg=_cfg(5.0,6.0)
    cfg.update(_blacklist_re=re.compile("$^"),cache_rejected_entries=keep,max_entries=5)
    cfg["feeds"].append(dict(cfg["feeds"][0],url=secondary,pass_threshold=4.5))
    scorer=_FixedScorer((4.9,"其他","与A股无关" if veto else "有一定关联","⚖️"))
    scorer.backends=[Mock(name="fake",model="fake",priority=1)]
    track=Mock(wraps=scorer.score_stage1_with_identity)
    scorer.score_stage1_with_identity=track
    sent=Mock()
    monkeypatch.setattr(p,"send_telegram_notification",sent)
    xml=f"<rss version='2.0'><channel><title>demo</title><item><title>社区举办趣味跑步活动</title><link>{link}</link></item></channel></rss>".encode()
    monkeypatch.setattr(p,"_load_feed_bytes",lambda *a,**k:xml)
    monkeypatch.setattr(p,"Scorer",lambda:scorer)
    def read(feed):
        entries,stats,error,_=p.process_feed(feed,"prompt",cfg=cfg,check_output_cache=False)
        assert not error and stats["entry_errors"]==0
        return [item.findtext("title") for item in fromstring(p.build_rss_xml(entries,"demo",feed,feed,cfg)).findall("channel/item")]
    assert read(FEED)==[]
    if keep:
        warm=read(secondary)
        assert len(warm)==int(not veto)
        with database.get_connection() as conn:
            assert conn.execute("DELETE FROM news_cache WHERE link=?",(link,)).rowcount==1
            conn.commit()
    else:
        warm=None
    assert read(FEED)==[]
    cold=read(secondary)
    with database.get_connection() as conn:
        ledger=[tuple(r) for r in conn.execute("SELECT score,score_path,selected FROM backtest_signals WHERE link=?",(link,))]
    print("veto",veto,"keep",keep,"warm",warm,"cold",cold,"model_calls",track.call_count,"notified",sent.call_count,"ledger",ledger)
    assert track.call_count==1 and not sent.called and ledger==[(4.9,"llm",0)]
    assert len(cold)==int(not veto)
