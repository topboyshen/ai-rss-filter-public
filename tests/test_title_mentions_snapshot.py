"""Title-mention failures are independent of worker news snapshot availability."""

import sqlite3
import time

from flask import Flask
import pytest

import db.database as database
from services import dashboard_snapshots as snapshots
from services import home_snapshots, news_mentions
import sse_engine


@pytest.fixture
def mention_snapshot_env(tmp_path, monkeypatch):
    directory = tmp_path / "dashboard_snapshots"
    database_path = tmp_path / "cache.db"
    with sqlite3.connect(database_path) as conn:
        conn.execute("CREATE TABLE app_meta (k TEXT PRIMARY KEY, v TEXT)")
    monkeypatch.setenv("AI_FILTER_ROLE", "worker")
    monkeypatch.setenv("AI_FILTER_HOME_PROJECTION", "1")
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOTS", "1")
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOT_DIR", str(directory))
    monkeypatch.setenv("AI_FILTER_VERSION", "my-ai-filter:title-mentions-test")
    monkeypatch.setattr(database, "DB_PATH", str(database_path))
    from routes.home_routes import home_bp

    app = Flask(__name__)
    app.config["TESTING"] = True
    app.register_blueprint(home_bp)
    return app, directory, database_path


def test_worker_publishes_news_when_master_fails_and_web_reads_without_lookup(
    mention_snapshot_env, monkeypatch,
):
    app, directory, database_path = mention_snapshot_env
    title = "圣诺生物：子公司收到检查通知"
    feed_url = "https://feed.example/a"
    monkeypatch.setattr(sse_engine, "load_config", lambda: {
        "threshold": {"pass": 7},
        "feeds": [{"name": "测试来源", "url": feed_url, "enabled": True}],
    })
    loader_calls, master_calls = [], []

    def load_news(**kwargs):
        loader_calls.append(kwargs)
        return [{
            "title": title, "raw_title": title, "score": 8.8,
            "importance_score": 8.8, "direction": "中性",
            "link": "https://news.example/article", "source": "测试来源",
            "feed_url": feed_url, "time": int(time.time()) - 60,
        }]

    def fail_master_read(*_args, **_kwargs):
        master_calls.append(True)
        raise sqlite3.OperationalError("private-path: security master unavailable")

    monkeypatch.setattr(sse_engine, "_load_from_db", load_news)
    monkeypatch.setattr(database, "_equity_mention_index", fail_master_read)
    snapshots._build_one_dashboard_snapshot(
        "realtime", snapshot_dir=directory, db_path=database_path,
    )

    assert loader_calls == [
        {"limit": 30, "min_score": None, "feed_url": None,
         "cfg": sse_engine.load_config(), "strict": True},
    ]
    assert master_calls == [True]
    stored = home_snapshots.read_home_module_snapshot("news", snapshot_dir=directory)
    [item] = stored["module_payload"]["data"]["items"]
    assert item["title"] == title
    assert "private-path" not in str(stored)
    assert "_title_equity_mentions" not in item

    monkeypatch.setenv("AI_FILTER_ROLE", "web")
    calls = []

    def forbidden(*_args, **_kwargs):
        calls.append(True)
        raise AssertionError("Web snapshot reads must not resolve company mentions")

    monkeypatch.setattr(sse_engine, "_load_from_db", forbidden)
    monkeypatch.setattr(news_mentions, "attach_title_mentions", forbidden)
    monkeypatch.setattr(database, "get_direct_equity_mentions_batch", forbidden)
    monkeypatch.setattr(sse_engine, "build_news_source", forbidden)
    response = app.test_client().get("/api/v1/home")

    assert response.status_code == 200
    news = response.get_json()["modules"]["news"]
    assert news["state"] == "ready"
    assert news == stored["module_payload"]
    assert calls == []
