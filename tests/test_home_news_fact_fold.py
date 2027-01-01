"""Public-sample regression for identical report facts on the home news column.

The two 2026-11-28 headlines below report one fact from two publishers and
belong to two valid active root events.  The worker publishes one news item,
which the read-only homepage API returns.  Stored articles and their event relations
stay intact. The fold affects presentation only.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
import sqlite3
import socket
import uuid

from flask import Flask
import pytest

import db.database as database
import sse_engine


NOW = 1795838400  # 2026-11-28 12:00 +08:00
YICAI_LINK = "https://www.yicai.com/news/103458667.html"
THS_LINK = "https://news.10jqka.com.cn/20261128/c682326768.shtml"
YICAI_TITLE = "意向成交与投融资额超1750亿元 第二十八届高交会今天闭幕"
THS_TITLE = "意向成交与投融资额超1750亿元，第二十八届高交会今天闭幕"
FEED_A = "https://feed.example/yicai"
FEED_B = "https://feed.example/10jqka"
FEED_C = "https://feed.example/other"
CFG = {
    "scoring_strategy_version": "audit-v1",
    "threshold": {"pass": 7.0},
    "feeds": [
        {"name": "第一财经", "url": FEED_A},
        {"name": "同花顺", "url": FEED_B},
        {"name": "其他来源", "url": FEED_C},
    ],
}


@pytest.fixture
def news_db(tmp_path, monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("External network is forbidden")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(sse_engine, "time", SimpleNamespace(time=lambda: NOW))
    monkeypatch.setattr(sse_engine, "load_config", lambda: CFG)
    monkeypatch.setattr(database, "get_direct_equity_mentions_batch", lambda titles: [
        {"raw_title": title, "status": "ok", "reason": "no_match", "mentions": []}
        for title in titles
    ])
    path = tmp_path / "public-sample.sqlite"
    monkeypatch.setattr(database, "DB_PATH", str(path))
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE app_meta (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute("CREATE TABLE news_cache (title TEXT, raw_title TEXT, link TEXT, score REAL, "
                     "tag TEXT, logic TEXT, summary TEXT, created_at INTEGER, feed_url TEXT, "
                     "direction TEXT, event_id TEXT, event_version INTEGER, score_path TEXT, "
                     "strategy_version TEXT)")
        conn.execute("CREATE TABLE events (event_id TEXT PRIMARY KEY, version INTEGER, "
                     "priority REAL, direction TEXT, merged_into TEXT, strategy_version TEXT, "
                     "merge_state TEXT)")
    return path


def _seed(path, key, *, title=None, link=None, feed=FEED_A, age=120, score=8.8,
          event_id=None, version=1, summary="", event_row=True):
    if event_id is None:
        event_id = str(uuid.uuid5(uuid.NAMESPACE_URL, str(key)))
    title = title or f"第{key}号产业进展公告"
    link = link or f"https://news.example/{key}"
    with sqlite3.connect(path) as conn:
        if event_row:
            conn.execute(
                "INSERT OR REPLACE INTO events VALUES (?, ?, ?, '中性', NULL, 'audit-v1', 'active')",
                (event_id, version, score),
            )
        conn.execute(
            "INSERT INTO news_cache VALUES (?, ?, ?, ?, '宏观政策', '', ?, ?, ?, '中性', ?, ?, "
            "'llm', 'audit-v1')",
            (title, title, link, score, summary, NOW - age, feed, event_id, version),
        )
    return event_id


def _add_evidence(path, event_id, link, claim_text, *, observed_at=NOW, claim_key="claim"):
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS event_evidence (event_id TEXT, source_uri TEXT, "
            "claim_text TEXT, observed_at INTEGER, claim_key TEXT)"
        )
        conn.execute(
            "INSERT INTO event_evidence VALUES (?, ?, ?, ?, ?)",
            (event_id, link, claim_text, observed_at, claim_key),
        )


def _build_publish_read(snapshot_dir, monkeypatch):
    """Check the worker's persisted news and the API against each other."""
    from routes.home_routes import home_bp
    from services import dashboard_snapshots as snapshots, home_snapshots

    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOTS", "1")
    monkeypatch.setenv("AI_FILTER_HOME_PROJECTION", "1")
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOT_DIR", str(snapshot_dir))
    monkeypatch.setenv("AI_FILTER_VERSION", "my-ai-filter:test-9478")
    monkeypatch.setenv("AI_FILTER_ROLE", "worker")
    stamp = datetime.fromtimestamp(NOW, timezone.utc).isoformat()
    monkeypatch.setattr(snapshots, "_utc_now", lambda: stamp)
    monkeypatch.setattr(home_snapshots, "_clock", lambda: NOW)
    snapshots._build_one_dashboard_snapshot("realtime", snapshot_dir=snapshot_dir)

    monkeypatch.setenv("AI_FILTER_ROLE", "web")
    stored = home_snapshots.read_home_module_snapshot("news", snapshot_dir=snapshot_dir)
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.register_blueprint(home_bp)
    response = app.test_client().get("/api/v1/home")
    assert response.status_code == 200
    news = response.get_json()["modules"]["news"]
    assert news["state"] == "ready"
    assert news["data"] == stored["module_payload"]["data"]
    return news["data"]["items"]


def test_public_gaojiaohui_headlines_publish_one_home_card(news_db, tmp_path, monkeypatch):
    yicai = _seed(news_db, "yicai-gaojiaohui", title=YICAI_TITLE, link=YICAI_LINK,
                  feed=FEED_A, age=300, score=8.9)
    ths = _seed(news_db, "ths-gaojiaohui", title=THS_TITLE, link=THS_LINK,
                feed=FEED_B, age=120, score=8.7)
    items = _build_publish_read(tmp_path / "snapshots", monkeypatch)

    assert yicai != ths
    [item] = items
    assert (item["title"], item["url"], item["source"], item["importance_score"]) in {
        (YICAI_TITLE, YICAI_LINK, "第一财经", 8.9),
        (THS_TITLE, THS_LINK, "同花顺", 8.7),
    }

    with sqlite3.connect(news_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM news_cache").fetchone()[0] == 2
        assert conn.execute(
            "SELECT COUNT(*) FROM events WHERE merge_state='active' AND merged_into IS NULL"
        ).fetchone()[0] == 2
        assert {row[0] for row in conn.execute("SELECT link FROM news_cache")} == {
            YICAI_LINK, THS_LINK,
        }


def test_folded_copy_releases_a_card_slot_for_the_next_event(news_db, tmp_path, monkeypatch):
    _seed(news_db, "yicai-gaojiaohui", title=YICAI_TITLE, link=YICAI_LINK,
          feed=FEED_A, age=300, score=8.9)
    _seed(news_db, "ths-gaojiaohui", title=THS_TITLE, link=THS_LINK,
          feed=FEED_B, age=120, score=8.7)
    _seed(news_db, "independent", title="央行开展中期借贷便利操作", feed=FEED_C,
          age=60, score=8.6)
    items = _build_publish_read(tmp_path / "snapshots", monkeypatch)

    assert len(items) == 2
    assert "央行开展中期借贷便利操作" in {item["title"] for item in items}
    assert len({YICAI_TITLE, THS_TITLE} & {item["title"] for item in items}) == 1


def test_many_punctuation_variants_do_not_starve_the_remaining_candidate(
    news_db, tmp_path, monkeypatch,
):
    for index in range(40):
        separator = " " if index % 2 else "，"
        _seed(
            news_db, f"copy-{index}",
            title=f"意向成交与投融资额超1750亿元{separator}第二十八届高交会今天闭幕",
            feed=FEED_A, age=3600 + index, score=9.0,
        )
    _seed(news_db, "backfill", title="央行开展中期借贷便利操作", feed=FEED_A,
          age=10, score=7.6)
    items = _build_publish_read(tmp_path / "snapshots", monkeypatch)

    assert len(items) == 2
    assert "央行开展中期借贷便利操作" in {item["title"] for item in items}


def test_subject_separator_change_keeps_two_home_cards(news_db, tmp_path, monkeypatch):
    """A colon and an enumeration comma name different subjects, not a reprint."""
    left = "甲公司：乙公司将收购丙公司全部股权"
    right = "甲公司、乙公司将收购丙公司全部股权"
    _seed(news_db, "colon-subject", title=left, feed=FEED_A, age=120, score=8.9)
    _seed(news_db, "enumeration-subject", title=right, feed=FEED_B, age=120, score=8.8)
    items = _build_publish_read(tmp_path / "snapshots", monkeypatch)

    assert len(items) == 2
    assert {item["title"] for item in items} == {left, right}
    assert {item["url"] for item in items} == {
        "https://news.example/colon-subject", "https://news.example/enumeration-subject",
    }


def test_same_title_with_conflicting_observed_bodies_keeps_two_cards(
    news_db, tmp_path, monkeypatch,
):
    """Observed summaries that name different companies and amounts conflict."""
    left = "甲公司发布公告 披露储能项目签约细节"
    right = "甲公司发布公告，披露储能项目签约细节"
    _seed(news_db, "contract-a", title=left, feed=FEED_A, age=600, score=8.9,
          summary="甲公司与乙公司签订储能项目合同，合同金额21.20亿元。")
    _seed(news_db, "contract-b", title=right, feed=FEED_B, age=300, score=8.8,
          summary="甲公司与丙公司签订储能项目合同，合同金额22.20亿元。")
    items = _build_publish_read(tmp_path / "snapshots", monkeypatch)

    assert len(items) == 2
    assert {item["title"] for item in items} == {left, right}
    assert {item["url"] for item in items} == {
        "https://news.example/contract-a", "https://news.example/contract-b",
    }


def test_missing_body_is_not_evidence_of_the_same_fact(news_db, tmp_path, monkeypatch):
    left = "甲公司发布公告 披露储能项目签约细节"
    right = "甲公司发布公告，披露储能项目签约细节"
    _seed(news_db, "observed-body", title=left, feed=FEED_A, age=600, score=8.9,
          summary="甲公司与乙公司签订储能项目合同，合同金额21.20亿元。")
    _seed(news_db, "missing-body", title=right, feed=FEED_B, age=300, score=8.8)
    items = _build_publish_read(tmp_path / "snapshots", monkeypatch)

    assert len(items) == 2
    assert {item["title"] for item in items} == {left, right}


SHARED_TITLE = "甲公司发布公告 披露储能项目签约细节"
LEFT_BODY = "甲公司与乙公司签订储能项目合同，合同金额21.20亿元。"
RIGHT_BODY = "甲公司与丙公司签订储能项目合同，合同金额22.20亿元。"


def test_identical_title_with_conflicting_bodies_and_active_roots_keeps_two_cards(
    news_db, tmp_path, monkeypatch,
):
    _seed(news_db, "root-a", title=SHARED_TITLE, feed=FEED_A, age=600, score=8.9,
          summary=LEFT_BODY)
    _seed(news_db, "root-b", title=SHARED_TITLE, feed=FEED_B, age=300, score=8.8,
          summary=RIGHT_BODY)
    items = _build_publish_read(tmp_path / "snapshots", monkeypatch)

    assert len(items) == 2
    assert {item["url"] for item in items} == {
        "https://news.example/root-a", "https://news.example/root-b",
    }


@pytest.mark.parametrize(("left_id", "right_id"), [("", ""), ("ghost-left", "ghost-right")])
def test_legacy_rows_keep_conflicting_bodies_without_resolvable_event_ids(
    news_db, tmp_path, monkeypatch, left_id, right_id,
):
    """The second dedupe layer must read the same row's private summary."""
    _seed(news_db, "legacy-a", title=SHARED_TITLE, feed=FEED_A, age=600, score=8.9,
          summary=LEFT_BODY, event_id=left_id, event_row=False)
    _seed(news_db, "legacy-b", title=SHARED_TITLE, feed=FEED_B, age=300, score=8.8,
          summary=RIGHT_BODY, event_id=right_id, event_row=False)
    items = _build_publish_read(tmp_path / "snapshots", monkeypatch)

    assert len(items) == 2
    assert [item["title"] for item in items] == [SHARED_TITLE, SHARED_TITLE]
    assert {item["url"] for item in items} == {
        "https://news.example/legacy-a", "https://news.example/legacy-b",
    }
    for private in ("乙公司", "丙公司", "21.20亿元", "22.20亿元"):
        assert private not in str(items)
    with sqlite3.connect(news_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM news_cache").fetchone()[0] == 2


@pytest.mark.parametrize("summary", ["", "两地项目持续推进，签约细节详见企业披露。"])
def test_source_claim_conflict_overrides_inconclusive_summary(
    news_db, tmp_path, monkeypatch, summary,
):
    """Stored per-source claims decide when summaries cannot tell the rows apart."""
    left = "甲公司发布公告 披露储能项目签约细节"
    right = "甲公司发布公告，披露储能项目签约细节"
    left_id = _seed(news_db, "claim-a", title=left, feed=FEED_A, age=600, score=8.9,
                    summary=summary)
    right_id = _seed(news_db, "claim-b", title=right, feed=FEED_B, age=300, score=8.8,
                     summary=summary)
    _add_evidence(news_db, left_id, "https://news.example/claim-a", left)
    _add_evidence(news_db, right_id, "https://news.example/claim-b", right)
    _add_evidence(news_db, left_id, "https://news.example/claim-a",
                  "甲公司与乙公司签订储能项目合同，合同金额21.20亿元。")
    _add_evidence(news_db, right_id, "https://news.example/claim-b",
                  "甲公司与丙公司签订储能项目合同，合同金额22.20亿元。")
    items = _build_publish_read(tmp_path / "snapshots", monkeypatch)

    assert len(items) == 2
    assert {item["title"] for item in items} == {left, right}
    for private in ("乙公司", "丙公司", "21.20亿元", "22.20亿元"):
        assert private not in str(items)


def test_public_pair_folds_when_source_claims_are_equal(news_db, tmp_path, monkeypatch):
    left_id = _seed(news_db, "yicai-gaojiaohui", title=YICAI_TITLE, link=YICAI_LINK,
                    feed=FEED_A, age=300, score=8.9)
    right_id = _seed(news_db, "ths-gaojiaohui", title=THS_TITLE, link=THS_LINK,
                     feed=FEED_B, age=120, score=8.7)
    _add_evidence(news_db, left_id, YICAI_LINK, YICAI_TITLE)
    _add_evidence(news_db, right_id, THS_LINK, THS_TITLE)
    items = _build_publish_read(tmp_path / "snapshots", monkeypatch)

    assert len(items) == 1


def test_repeated_source_claims_do_not_multiply_candidates(news_db, tmp_path, monkeypatch):
    left_id = _seed(news_db, "claim-many-a", title="甲公司发布公告 披露储能项目签约细节",
                    feed=FEED_A, age=600, score=8.9)
    right_id = _seed(news_db, "claim-many-b", title="甲公司发布公告，披露储能项目签约细节",
                     feed=FEED_B, age=300, score=8.8)
    _add_evidence(news_db, left_id, "https://news.example/claim-many-a",
                  "甲公司发布公告 披露储能项目签约细节")
    _add_evidence(news_db, right_id, "https://news.example/claim-many-b",
                  "甲公司发布公告，披露储能项目签约细节")
    for index in range(6):
        _add_evidence(news_db, left_id, "https://news.example/claim-many-a",
                      f"甲公司与乙公司签订储能项目合同，合同金额21.20亿元。{index}",
                      observed_at=NOW - index, claim_key=f"a{index}")
        _add_evidence(news_db, right_id, "https://news.example/claim-many-b",
                      f"甲公司与丙公司签订储能项目合同，合同金额22.20亿元。{index}",
                      observed_at=NOW - index, claim_key=f"b{index}")
    candidates = sse_engine._load_from_db(limit=30, cfg=CFG, strict=True)
    assert len(candidates) == 2
    items = _build_publish_read(tmp_path / "snapshots", monkeypatch)
    assert len(items) == 2


EN_ALL_SUBSIDIARIES = "The subsidiaries, which are insolvent, will be sold."
EN_INSOLVENT_ONLY = "The subsidiaries which are insolvent will be sold."


def test_english_restrictive_clause_in_title_keeps_two_cards(news_db, tmp_path, monkeypatch):
    _seed(news_db, "title-all", title=EN_ALL_SUBSIDIARIES, feed=FEED_A, age=250, score=8.9)
    _seed(news_db, "title-subset", title=EN_INSOLVENT_ONLY, feed=FEED_B, age=100, score=8.8)
    items = _build_publish_read(tmp_path / "snapshots", monkeypatch)

    assert len(items) == 2
    assert {item["title"] for item in items} == {EN_ALL_SUBSIDIARIES, EN_INSOLVENT_ONLY}


def test_english_restrictive_clause_in_summary_keeps_two_cards(news_db, tmp_path, monkeypatch):
    title = "集团公布旗下子公司的后续处置安排"
    _seed(news_db, "summary-all", title=title, feed=FEED_A, age=250, score=8.9,
          summary=EN_ALL_SUBSIDIARIES)
    _seed(news_db, "summary-subset", title=title, feed=FEED_B, age=100, score=8.8,
          summary=EN_INSOLVENT_ONLY)
    items = _build_publish_read(tmp_path / "snapshots", monkeypatch)

    assert len(items) == 2
    assert EN_ALL_SUBSIDIARIES not in str(items) and EN_INSOLVENT_ONLY not in str(items)


def test_english_restrictive_clause_in_source_claim_keeps_two_cards(
    news_db, tmp_path, monkeypatch,
):
    title = "集团公布旗下子公司的后续处置安排"
    left_id = _seed(news_db, "claim-all", title=title, feed=FEED_A, age=250, score=8.9)
    right_id = _seed(news_db, "claim-subset", title=title, feed=FEED_B, age=100, score=8.8)
    _add_evidence(news_db, left_id, "https://news.example/claim-all", EN_ALL_SUBSIDIARIES)
    _add_evidence(news_db, right_id, "https://news.example/claim-subset", EN_INSOLVENT_ONLY)
    items = _build_publish_read(tmp_path / "snapshots", monkeypatch)

    assert len(items) == 2
    assert EN_ALL_SUBSIDIARIES not in str(items) and EN_INSOLVENT_ONLY not in str(items)


@pytest.mark.parametrize(("left", "right"), [
    ("甲公司获得21.20亿元订单", "甲公司获得22.20亿元订单"),
    ("甲公司数量为21.2", "甲公司数量为2.12"),
    ("海岛储能项目合同金额21.20亿元【拟签约】",
     "海岛储能项目合同金额21.20亿元【已签约】"),
    ("甲公司获得1,750亿元订单", "甲公司获得1 750亿元订单"),
])
def test_distinct_facts_keep_separate_home_cards(news_db, tmp_path, monkeypatch, left, right):
    _seed(news_db, "left", title=left, feed=FEED_A, age=120, score=8.9)
    _seed(news_db, "right", title=right, feed=FEED_B, age=120, score=8.8)
    items = _build_publish_read(tmp_path / "snapshots", monkeypatch)

    assert len(items) == 2
    assert {item["title"] for item in items} == {left, right}


def test_optional_event_sidebar_keeps_the_measured_distinctions():
    """The existing sidebar rule already folds this copy and keeps these facts."""
    from services.event_home_digest import _headline_slot_key

    assert _headline_slot_key(YICAI_TITLE) == _headline_slot_key(THS_TITLE)
    for left, right in (
        ("甲公司获得21.20亿元订单", "甲公司获得22.20亿元订单"),
        ("甲公司数量为21.2", "甲公司数量为2.12"),
        ("海岛储能项目合同金额21.20亿元【拟签约】",
         "海岛储能项目合同金额21.20亿元【已签约】"),
    ):
        assert _headline_slot_key(left) != _headline_slot_key(right)


def test_same_event_latest_title_and_link_are_not_masked(news_db, tmp_path, monkeypatch):
    event_id = _seed(
        news_db, "staged", title="甲公司储能项目拟签约，金额21.2亿元",
        link="https://news.example/planned", feed=FEED_A, age=3600, score=9.2,
    )
    _seed(
        news_db, "staged", title="甲公司储能项目已签约，金额21.2亿元",
        link="https://news.example/completed", feed=FEED_B, age=60, score=8.7,
        event_id=event_id,
    )
    items = _build_publish_read(tmp_path / "snapshots", monkeypatch)

    [item] = items
    assert item["event_id"] == event_id
    assert item["title"] == "甲公司储能项目已签约，金额21.2亿元"
    assert item["url"] == "https://news.example/completed"
