"""Synthetic publisher titles only. End-to-end checks stop at the public contract."""
import sqlite3
from types import SimpleNamespace

import pytest

import db.database as db
import sse_engine as engine
from core.source_contract import ARTICLE_CLAIM_PREFIX, article_snapshot_digest
from news_projection_support import project_news
from services.publisher_review import WINDOW, _public_link, extend_view, materiality

NOW = 1_800_000_000
FEED = "https://feeds.example/channel"
LINK = "https://www.sse.com.cn/public/synthetic"
TITLE = "示例集团：法院裁定受理破产重整申请"
VERSION = "reader-v1:one"
CFG = {"scoring_strategy_version": VERSION, "blacklist": ["推广"],
       "feeds": [{"url": FEED, "name": "示例来源", "aggregation_threshold": 6.0}]}


@pytest.fixture
def conn(monkeypatch, tmp_path):
    path = tmp_path / "isolated.db"
    monkeypatch.setattr(db, "DB_PATH", str(path))
    monkeypatch.setattr(engine, "load_config", lambda: CFG)
    monkeypatch.setattr(engine, "time", SimpleNamespace(time=lambda: NOW))
    c = sqlite3.connect(path)
    for init in (db._init_publication_metadata, db._init_terminal_decisions,
                 db._init_article_content_caps):
        init(c)
    c.executescript("""
        CREATE TABLE events(event_id, merged_into, merge_state);
        CREATE TABLE backtest_signals(
            id, link, event_id, feed_url, strategy_version, available_at, recorded_at,
            scored_at, revision_key, score_path, score, selected, irrelevance_veto, is_similarity_copy);
        CREATE TABLE backtest_signal_title_bindings(
            ledger_signal_id, claim_key, snapshot_hash, bound_at, binding_source,
            strategy_version, link, event_id);
        CREATE TABLE event_evidence(
            event_id, source_uri, claim_key, claim_text, snapshot_hash, snapshot_text,
            source_type, mapping_id, created_at, observed_at);
        CREATE TABLE news_cache(
            link TEXT PRIMARY KEY, raw_title TEXT, title TEXT, score REAL, tag TEXT, logic TEXT,
            created_at INTEGER, feed_url TEXT, score_path TEXT, strategy_version TEXT, event_id TEXT);
        INSERT INTO events VALUES('event', NULL, 'active');
    """)
    db._init_article_sources(c)
    c.execute("INSERT INTO article_publication_metadata VALUES(?,?,'',?,?,?,?)",
              (LINK, FEED, NOW-60, NOW-120, "datetime", NOW))
    c.execute("""INSERT INTO news_cache VALUES(?,?, '模型改写标题',4,'其他','被拒的生成信息',?,?,
                 'llm_safe_neutral_grounding',?,'event')""", (LINK, TITLE, NOW-120, FEED, VERSION))
    c.execute("""INSERT INTO backtest_signals VALUES(
              1,?,'event',?,?,?,?,?,'base','llm_safe_neutral_grounding',4,0,0,0)""",
              (LINK, FEED, VERSION, NOW-60, NOW-59, NOW-60))
    digest = article_snapshot_digest(TITLE)
    claim = ARTICLE_CLAIM_PREFIX + digest
    c.execute("INSERT INTO backtest_signal_title_bindings VALUES(1,?,?,?,'decision',?,?,'event')",
              (claim, digest, NOW-59, VERSION, LINK))
    c.execute("INSERT INTO event_evidence VALUES('event',?,?,?,?,?,'article',NULL,?,?)",
              (LINK, claim, TITLE, digest, TITLE, NOW-60, NOW-60))
    c.commit()
    yield c
    c.close()


def render(**kwargs):
    return project_news(engine.build_news_source(**kwargs))


def test_only_the_default_shelf_can_offer_a_publisher_title(conn):
    before = list(conn.iterdump())
    page = render()
    item, = page["items"]
    assert item["url"] == LINK and item["title"] == "【原文待核】" + TITLE
    assert "被拒" not in str(page) and "改写" not in str(page)
    assert item["importance_score"] == 4 and item["direction"] == "未判断"
    assert item["event_id"] is None and item["event_version"] is None
    assert (page["fresh_count"], page["fallback_count"]) == (1, 0)
    assert not render(min_score=0)["items"] and not render(feed_url=FEED)["items"]
    assert list(conn.iterdump()) == before


@pytest.mark.parametrize("sql", [
    "DELETE FROM backtest_signals", "UPDATE backtest_signals SET score=5",
    "UPDATE backtest_signals SET selected=1", "UPDATE backtest_signals SET irrelevance_veto=1",
    "UPDATE backtest_signals SET is_similarity_copy=1",
    "UPDATE backtest_signals SET revision_key='repair'",
    "UPDATE backtest_signals SET recorded_at=1800000001",
    "UPDATE backtest_signals SET scored_at=1800000001",
    "UPDATE backtest_signals SET available_at=1800000001",
    "UPDATE backtest_signals SET id=2",
    "UPDATE article_publication_metadata SET published_precision='day'",
    "UPDATE article_publication_metadata SET published_at=first_seen_at+1",
    "UPDATE article_publication_metadata SET first_seen_at=first_seen_at-2800",
    "UPDATE article_publication_metadata SET published_at=first_seen_at-14401",
    "UPDATE backtest_signal_title_bindings SET strategy_version='x'",
    "UPDATE backtest_signal_title_bindings SET event_id='y'",
    "UPDATE backtest_signal_title_bindings SET binding_source='inferred'",
    "UPDATE backtest_signal_title_bindings SET bound_at=1800000001",
    "UPDATE backtest_signal_title_bindings SET snapshot_hash=lower(hex(zeroblob(32)))",
    "UPDATE event_evidence SET source_type='comment'",
    "UPDATE event_evidence SET mapping_id='m'",
    "UPDATE event_evidence SET created_at=created_at+1",
    "UPDATE event_evidence SET observed_at=observed_at+1",
    "UPDATE event_evidence SET claim_text='改写后的原题'",
    "UPDATE event_evidence SET snapshot_text='改写后的原题'",
    "UPDATE news_cache SET raw_title='示例集团：破产重整获得批准'",
    "UPDATE news_cache SET score_path='quality_quarantine'",
    "UPDATE news_cache SET score_path='similarity'", "UPDATE news_cache SET tag='无关'",
    "UPDATE news_cache SET created_at=1800000001",
    "UPDATE events SET merge_state='merged', merged_into='new'",
    "INSERT INTO article_content_caps SELECT link,strategy_version,1,created_at FROM news_cache",
    "INSERT INTO article_sources SELECT link,feed_url,created_at,created_at FROM news_cache",
    """INSERT INTO article_terminal_decisions
       (link,strategy_version,feed_url,terminal_reason,raw_title,first_seen_at,decided_at)
       SELECT link,strategy_version,feed_url,'blacklist',raw_title,created_at,created_at FROM news_cache""",
    "DROP TABLE backtest_signal_title_bindings",
])
def test_every_required_link_and_clock_must_match(conn, sql):
    conn.execute(sql)
    conn.commit()
    assert not render()["items"]


@pytest.mark.parametrize("cfg", [
    {"feeds": []}, {"feeds": [dict(CFG["feeds"][0], enabled=False)]},
    {"blacklist": ["集团"]}, {"blacklist": ["("]}, {"scoring_strategy_version": "next:v2"},
    {"scoring_strategy_version": ""},
])
def test_current_source_controls_are_authoritative(conn, monkeypatch, cfg):
    monkeypatch.setattr(engine, "load_config", lambda: {**CFG, **cfg})
    assert not render()["items"]


@pytest.mark.parametrize("url", [
    "https://user:pwd@www.sse.com.cn/a", "https://localhost/a", "file:///private",
    "https://www.sse.com.cn.evil.example/a", "https://sse.com.cn/a?token=hidden",
    "https://sse.com.cn/a?ai_filter_long_url=123", "https://sse.com.cn/a b", "http://sse.com.cn/a",
    "https://evil-sse.com.cn", "https://127.0.0.1/x", "https://sse.com.cn/a?%73ig=bad",
])
def test_public_destination(url):
    assert not _public_link(url)


@pytest.mark.parametrize("title", [
    "示例集团：预计年度净亏损18亿元", "甲公司：收购乙公司资产交割完成",
    "示例股份：控股股东拟协议转让5%股份", "示范市新补贴措施正式实施",
    "示例集团：拟投资建设30亿元产业项目", "示例芯片生产线实现量产",
    "示例公司：劳动纠纷被立案调查", "示例交易所：决定终止上市",
])
def test_concrete_actions(title):
    assert materiality(title)


@pytest.mark.parametrize("title", [
    "传闻某某集团启动重大资产重组", "收购能否为行业带来转折？", "示范年报业绩说明会",
    "上周盘点：示例公司破产重整", "一家企业净利润达到70亿元",
    "某公司股东大会批准重大资产重组议案", "芯片分析师看好一季度量产前景",
])
def test_no_roundups_or_generic_numbers(title):
    assert not materiality(title)


def card(i, age, *, source="A", score=6, review=False, title=None):
    title = title or (f"第{i}家公司：被立案调查" if review else f"第{i}家公司介绍")
    return dict(title=title, raw_title=title, link=f"https://example.com/{i}", source=source,
                _publisher_review=review, importance_score=4 if review else score, time=NOW-age,
                _realtime_section="fresh_strong" if score >= 8.5 else "fresh_observe")


def select(entries, more=(), reviews=()):
    return extend_view(entries, list(more), list(reviews), NOW,
                       bucket=lambda x: x["source"], cap=2, limit=15)


def test_retain_high_priority_without_bumping_the_lead_or_freshest():
    lead, other, important = card(1, 1), card(2, 720), card(3, 1800, score=8)
    existing, carried = select([lead, other], [important])
    assert existing == [lead] and carried == [important]
    for earlier in [card(4, 60), card(5, 1200, score=8.5), card(6, 900, score=8),
                    card(7, 850, title="示例公司：破产重整已获批准")]:
        assert select([lead, earlier], [important])[1] == []
    assert select([lead, other], [card(3, WINDOW+1, score=8)])[1] == []


def test_page_and_publisher_caps_and_duplicate_titles():
    cards = [card(i, 3600, source=str(i), score=9 if i == 1 else 6) for i in range(15)]
    checks = [card(99+i, 1800, source=z, review=True) for i, z in enumerate("AAABCD")]
    kept, added = select(cards, reviews=checks)
    assert len(kept) + len(added) == 15 and len(added) == 2
    assert kept[:2] == cards[:2] and len({e["source"] for e in added}) == 2
    assert select([dict(cards[0], raw_title=checks[0]["title"])], reviews=checks[:1])[1] == []
    assert select([dict(cards[0], event_id="m")], reviews=[dict(checks[0], _origin_event="m")])[1] == []
    assert select([cards[0]], reviews=[card(19, -1, review=True)])[1] == []


def test_missing_event_is_not_evidence(conn):
    conn.execute("DELETE FROM events")
    conn.commit()
    assert not render()["items"]


@pytest.mark.parametrize("other,repeated", [
    ("甲集团：签订示例项目合同，金额2.35亿美元", True),
    ("甲集团：拟签订示例项目合同，金额2.35亿美元", False),
    ("甲集团：终止签署示例项目合同，金额2.35亿美元", False),
    ("甲集团：签订示例项目合同，金额2.35亿元", False),
    ("乙集团：签订示例项目合同，金额2.35亿美元", False),
    ("甲集团：签订示例项目合同，金额12.35亿美元", False),
])
def test_repeat_signed_deals_are_not_an_excuse_to_merge_stages(other, repeated):
    lead = card(1, 600, title=other)
    check = card(2, 800, review=True, title="甲集团：签署2.35亿美元项目合同")
    assert bool(select([lead], reviews=[check])[1]) is not repeated


def test_artificial_markup_is_not_a_publisher_title(conn):
    title = TITLE + "<img>"
    digest = article_snapshot_digest(title)
    claim = ARTICLE_CLAIM_PREFIX + digest
    conn.execute("UPDATE news_cache SET raw_title=?", (title,))
    conn.execute("UPDATE backtest_signal_title_bindings SET snapshot_hash=?,claim_key=?", (digest, claim))
    conn.execute("UPDATE event_evidence SET claim_text=?,snapshot_text=?,snapshot_hash=?,claim_key=?",
                 (title, title, digest, claim))
    conn.commit()
    assert not render()["items"]
