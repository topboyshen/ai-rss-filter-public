"""Run all P2 display surfaces against the same isolated SQLite records."""

import socket
from pathlib import Path

import pytest
from flask import Flask

import db.database as database
import routes.event_radar_routes as radar
import sse_engine
from db.event_core import resolve_or_create_event, upsert_event_evidence
from routes.browser_auth import DashboardAuth
from services import dashboard_snapshots

NOW = 1795838400
FEEDS = ["https://feeds.example.test/a", "https://feeds.example.test/b"]
STRATEGY = "audit-v1"


def _seed_event(key, title, summary, feed, score):
    link = f"https://news.example.test/{key}"
    with database.get_connection() as conn:
        event_id = resolve_or_create_event(
            conn,
            {"p2_test": key},
            title=title,
            event_type="policy",
            direction="中性",
            priority=score,
            occurred_at=NOW - 120,
            strategy_version=STRATEGY,
            model_version="synthetic-v1",
            now=NOW - 120,
        )
        version = conn.execute(
            "SELECT version FROM events WHERE event_id = ?", (event_id,)
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO news_cache "
            "(title, raw_title, link, score, tag, logic, summary, created_at, feed_url, "
            "direction, event_id, event_version, score_path, strategy_version) "
            "VALUES (?, ?, ?, ?, '宏观政策', '', ?, ?, ?, '中性', ?, ?, 'llm', ?)",
            (
                title,
                title,
                link,
                score,
                summary,
                NOW - 120,
                feed,
                event_id,
                version,
                STRATEGY,
            ),
        )
        upsert_event_evidence(
            conn,
            event_id,
            source_uri=link,
            source_name=feed,
            claim_key=f"p2:{key}",
            claim_text=summary,
            reliability=0.9,
            observed_at=NOW - 120,
            now=NOW - 120,
        )
        conn.commit()
    return event_id, link, title, summary


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("甲公司获得21.20亿元订单", "甲公司获得22.20亿元订单"),
        ("甲公司：乙公司将收购丙公司全部股权", "甲公司、乙公司将收购丙公司全部股权"),
        (
            "海岛储能项目合同金额21.20亿元【拟签约】",
            "海岛储能项目合同金额21.20亿元【已签约】",
        ),
    ],
    ids=["amount", "subject", "stage"],
)
def test_realtime_snapshot_web_and_radar_share_one_fixture(
    left, right, tmp_path, monkeypatch
):
    def reject_network(*_args, **_kwargs):
        raise AssertionError("The synthetic fixture must stay offline")

    monkeypatch.setattr(socket.socket, "connect", reject_network)
    monkeypatch.setattr(sse_engine.time, "time", lambda: NOW)
    monkeypatch.setattr(
        sse_engine,
        "load_config",
        lambda: {
            "scoring_strategy_version": STRATEGY,
            "threshold": {"pass": 7.0},
            "feeds": [
                {"name": f"合成来源 {index}", "url": url}
                for index, url in enumerate(FEEDS)
            ],
        },
    )
    monkeypatch.setattr(
        radar, "get_dashboard_auth", lambda: DashboardAuth(kind="header")
    )
    database.init_db()

    common_fact = "第十八届科技展今天闭幕，意向成交额超1750亿元"
    copies = [
        _seed_event(
            "copy-a",
            "意向成交额超1750亿元 第十八届科技展今天闭幕",
            common_fact,
            FEEDS[0],
            9.0,
        ),
        _seed_event(
            "copy-b",
            "意向成交额超1750亿元，第十八届科技展今天闭幕",
            common_fact,
            FEEDS[1],
            8.9,
        ),
    ]
    conflicts = [
        _seed_event("conflict-a", left, left, FEEDS[0], 8.8),
        _seed_event("conflict-b", right, right, FEEDS[1], 8.7),
    ]

    app = Flask(
        __name__, template_folder=str(Path(__file__).resolve().parents[1] / "templates")
    )
    app.config["TESTING"] = True
    from routes.dashboard_routes import glance_sse_widget

    app.add_url_rule("/glance-sse", view_func=glance_sse_widget)
    app.register_blueprint(radar.event_radar_bp)
    client = app.test_client()

    snapshot_dir = tmp_path / "snapshots"
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOTS", "1")
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOT_DIR", str(snapshot_dir))
    monkeypatch.setenv("AI_FILTER_VERSION", "my-ai-filter:test-p2")
    monkeypatch.setenv("AI_FILTER_ROLE", "worker")

    live = client.get("/glance-sse")
    assert live.status_code == 200
    assert "X-Card-Snapshot-State" not in live.headers
    built = dashboard_snapshots._build_one_dashboard_snapshot(
        "realtime", snapshot_dir=snapshot_dir
    )
    persisted = dashboard_snapshots.read_dashboard_snapshot(
        "realtime", snapshot_dir=snapshot_dir
    )
    assert persisted is not None
    assert persisted["html"] == built["html"]

    monkeypatch.setenv("AI_FILTER_ROLE", "web")
    web = client.get("/glance-sse")
    assert web.status_code == 200
    assert web.headers["X-Card-Snapshot-State"] == "ready"
    shown_copies = []
    for html in (
        live.get_data(as_text=True),
        persisted["html"],
        web.get_data(as_text=True),
    ):
        assert html.count("<article") == 3
        selected = [
            key
            for key, link, title, _ in copies
            if f'href="{link}"' in html and title in html
        ]
        assert len(selected) == 1
        shown_copies.append(selected[0])
        for _, link, title, _ in conflicts:
            assert f'href="{link}"' in html
            assert title in html
    assert len(set(shown_copies)) == 1

    for event_id, link, _, summary in copies + conflicts:
        response = client.get(
            "/dashboard/events", query_string={"event_id": event_id, "tab": "overview"}
        )
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert f'href="{link}"' in html
        assert summary in html

    with database.get_connection() as conn:
        assert {
            tuple(row)
            for row in conn.execute(
                "SELECT event_id, merge_state, merged_into FROM events"
            )
        } == {(event_id, "active", None) for event_id, _, _, _ in copies + conflicts}
