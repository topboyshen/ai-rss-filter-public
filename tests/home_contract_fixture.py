"""Deterministic end-to-end home contract fixture builder.

The builder uses the real worker projection, snapshot writer/reader and the
Flask home route, so frontend tests consume the same shape the backend serves.
It is kept under tests to support both the Python contract test and fixture
regeneration without becoming production code.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch
from zoneinfo import ZoneInfo

from flask import Flask

from services import home_projection, home_snapshots

TZ = ZoneInfo("Asia/Shanghai")
VERSION = "my-ai-filter:home-contract-fixture"
NOW = 1797645600  # 2026-12-19T10:00:00+08:00
GENERATED_AT = "2026-12-19T10:00:00+08:00"
VALID_URL = "https://news.example/Annual%20Report.pdf"
INVALID_URL = "https://news.example/Annual Report.pdf"
ARTIFACT_FILES = {
    "news": "home_news.v1.json",
    "briefing": "home_briefing.v1.json",
    "event_changes": "home_event_changes.v1.json",
}


def _news_source(link: str) -> dict:
    return {
        "fresh_count": 1,
        "fallback_count": 0,
        "entries": [{
            "title": "澄川材料披露储能新线试产进度，量产时间仍待确认",
            "raw_title": "澄川材料披露储能新线试产进度，量产时间仍待确认",
            "score": 8.7,
            "importance_score": 8.7,
            "direction": "看多",
            "link": link,
            "source": "示例市产业通讯",
            "feed_url": "https://feed.example/a",
            "time": int(NOW) - 1800,
            "created_at": int(NOW) - 1800,
            "score_path": "llm",
            "strategy_version": "",
            "event_id": "11111111-1111-4111-8111-111111111111",
            "event_version": 0,
            "_realtime_section": "fresh_strong",
            "_selection_threshold": 7.0,
        }],
    }


def _briefing_source(link: str) -> dict:
    return {
        "period_hours": 24,
        "result": {
            "themes": [{
                "theme": "储能项目进展",
                "theme_display_name": "储能项目进展",
                "direction": "中性",
                "importance": 8.3,
                "source_confirmation": "两条报道分别涉及试产和招标，转载关系未核验。",
                "articles": [{
                    "title": "澄川材料披露储能新线试产进度，量产时间仍待确认",
                    "link": link,
                    "source_name": "示例市产业通讯",
                    "first_seen_at": int(NOW) - 1800,
                }],
            }],
        },
    }


def _event_source(link: str) -> dict:
    return {
        "ingestion_state": "complete",
        "digest": {
            "date": "2026-12-19",
            "week": "2026-12-14",
            "cutoff": int(NOW) - 10,
            "data_state": "ok",
            "data_state_label": "",
            "freshness": {"stale": False},
            "highlights": [{
                "event_id": "11111111-1111-4111-8111-111111111111",
                "title": "澄川材料披露储能新线试产进度，量产时间仍待确认",
                "block": "new",
                "block_label": "新增",
                "correction_kind": "",
                "change": "首次出现",
                "background_note": "",
                "priority": 8.7,
                "latest_at": int(NOW) - 1800,
                "companies": ["澄川材料"],
                "sources": [{
                    "url": link,
                    "publisher": "news.example",
                    "observed_at": int(NOW) - 1920,
                }],
            }],
            "corrections": [],
        },
    }


def projection_sources(link: str) -> dict[str, tuple[str, dict, str | None]]:
    return {
        "news": ("realtime", _news_source(link), "complete"),
        "briefing": ("briefing", _briefing_source(link), None),
        "event_changes": ("event_radar", _event_source(link), "complete"),
    }


def _projected_payloads(version: str, link: str = VALID_URL) -> dict[str, dict]:
    return {
        module: home_projection.project_home_module(
            card, source, generated_at=GENERATED_AT, ingestion_state=ingestion,
        )
        for module, (card, source, ingestion) in projection_sources(link).items()
    }


def _write_artifacts(directory: Path, payloads: dict[str, dict], version: str) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        directory.chmod(0o700)
    for module, payload in payloads.items():
        home_snapshots.write_home_module_snapshot(
            module,
            payload,
            generated_at=GENERATED_AT,
            published_at=GENERATED_AT,
            release_version=version,
            snapshot_html_sha256="c" * 64,
            snapshot_dir=directory,
        )


def _client_get(client):
    with patch.object(home_snapshots, "_clock", lambda: float(NOW)):
        return client.get("/api/v1/home")


def _corrupt_news_artifact(directory: Path) -> None:
    path = directory / ARTIFACT_FILES["news"]
    envelope = json.loads(path.read_text(encoding="utf-8"))
    envelope["module_payload"]["data"]["items"][0]["url"] = INVALID_URL
    envelope["content_sha256"] = home_projection.home_payload_sha256(
        envelope["module_payload"]
    )
    path.write_text(json.dumps(envelope, ensure_ascii=False), encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o600)


def build_fixture_responses(
    directory: Path,
    *,
    version: str = VERSION,
) -> dict[str, dict]:
    """Return real HTTP bodies for all-ready and one-invalid-module cases."""
    from routes import home_routes

    app = Flask(__name__)
    app.config["TESTING"] = True
    app.register_blueprint(home_routes.home_bp)
    client = app.test_client()
    env = {
        "AI_FILTER_ROLE": "worker",
        "AI_FILTER_VERSION": version,
        "AI_FILTER_DASHBOARD_SNAPSHOTS": "1",
        "AI_FILTER_DASHBOARD_SNAPSHOT_DIR": str(directory),
    }
    with patch.dict(os.environ, env, clear=False):
        os.environ.pop("AI_FILTER_DASHBOARD_SNAPSHOT_MAX_AGE_SECONDS", None)
        with patch("db.database.DB_PATH", str(Path(tempfile.gettempdir()) / "home-contract-unused.db")):
            _write_artifacts(directory, _projected_payloads(version), version)
            ready = _client_get(client)
            assert ready.status_code == 200
            ready_body = ready.get_json()
            _corrupt_news_artifact(directory)
            partial = _client_get(client)
            assert partial.status_code == 200
            partial_body = partial.get_json()
    invalid_body = copy.deepcopy(ready_body)
    invalid_body["modules"]["news"]["data"]["items"][0]["url"] = INVALID_URL
    return {
        "ready": {
            "status": ready.status_code,
            "body": ready_body,
            "etag": ready.headers["ETag"],
            "cache_control": ready.headers["Cache-Control"],
        },
        "partial": {
            "status": partial.status_code,
            "body": partial_body,
            "etag": partial.headers["ETag"],
            "cache_control": partial.headers["Cache-Control"],
        },
        "invalid": invalid_body,
    }


def write_fixture_files(target: Path, *, version: str = VERSION) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary) / "snapshots"
        responses = build_fixture_responses(directory, version=version)
    target.mkdir(parents=True, exist_ok=True)
    for name, payload in (
        ("backend-home-ready.json", responses["ready"]["body"]),
        ("backend-home-partial.json", responses["partial"]["body"]),
        ("backend-home-invalid-space-url.json", responses["invalid"]),
    ):
        (target / name).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
