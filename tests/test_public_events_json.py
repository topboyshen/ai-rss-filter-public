"""Subprocess checks for the public events reader JSON API (isolated import)."""
import subprocess
import sys
from pathlib import Path


PUBLIC_EVENTS_JSON_SCRIPT = r"""
import json, sys
from pathlib import Path
from contextlib import contextmanager
sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "ops/public_events")]
import public_events as reader

reader.app.testing = True
reader._JSON_CACHE.clear()

class DummyConn:
    def execute(self, *args, **kwargs):
        return self
    def rollback(self):
        pass

@contextmanager
def fake_readonly():
    yield DummyConn()

reader.readonly = fake_readonly

calls = []
def fake_radar(**kwargs):
    calls.append(kwargs)
    event = {
        "event_id": "11111111-1111-4111-8111-111111111111",
        "title": "示例事件标题",
        "event_type": "项目进展",
        "direction": "利多",
        "priority": 8.2,
        "occurred_at": 1797955200,
        "radar_at": 1797954191,
        "source_count": 2,
        "stocks": [{
            "name": "示例公司", "exchange": "SSE", "ticker": "600000",
            "relation_type": "direct", "relation_label": "直接影响",
            "direction": "看多", "mapping_confidence": 0.7, "relevance": 0.9,
            "private_id": "secret-id",
        }],
    }
    detail = {
        "event": event,
        "requested_event_id": kwargs.get("event_id") or event["event_id"],
        "summary": "公开进展摘要",
        "source_count": 2,
        "sources": [{
            "source_name": "secret-feed", "url": "https://example.com/a",
            "claim_text": "来源声明", "excerpt": "公开摘录", "stance": "supports",
            "observed_at": 1797980000, "announcement_at": 1797980000,
            "observation_count": 1, "has_stance_conflict": False,
        }],
        "sources_truncated": False,
        "stocks": [{
            "name": "示例公司", "exchange": "SSE", "ticker": "600000", "industry": "示例行业",
            "best_relevance": 0.9, "best_mapping_confidence": 0.7, "has_direction_conflict": False,
            "relations": [{
                "relation_type": "direct", "relation_label": "直接影响", "direction": "看多",
                "expected_gap": 2.0, "relevance": 0.9, "mapping_confidence": 0.7,
                "name_evidence": True, "rationale": "private rationale",
                "evidence": [{"source_name": "secret-feed", "url": "https://example.com/a", "claim_text": "来源声明", "excerpt": "公开摘录", "stance": "supports", "observed_at": 1797980000, "observation_count": 1}],
            }],
        }],
        "outcomes": [{
            "horizon": "T+1",
            "security": {"name": "示例公司", "exchange": "SSE", "ticker": "600000", "security_id": "private"},
            "mapping": {"relation_type": "direct", "direction": "看多", "rationale": "private rationale"},
            "gross_return": 0.0123, "benchmark_return": 0.003, "excess_return": 0.0093,
            "mfe": 0.02, "mae": -0.01, "direction_hit": True, "data_quality": 1.0,
            "data_status": "complete_close_only", "tradability_status": "trading",
            "suspension_status": "trading", "limit_status": "not_at_limit",
            "sample_size": 10, "independent_trading_days": 10,
            "direction_hit_rate": 0.6, "confidence_interval_low": 0.3,
            "confidence_interval_high": 0.8, "sample_sufficient": False,
            "outcome_id": "private-outcome-id",
        }],
        "outcomes_truncated": False,
        "outcome_contract_state": "complete_close_only",
        "outcome_contract_note": "公开口径说明",
        "similar_events": [{
            "event_id": "22222222-2222-4222-8222-222222222222", "similarity": 0.8,
            "method": "title", "model_version": "private-model",
            "common_securities": ["示例公司"],
            "event": {"event_id": "22222222-2222-4222-8222-222222222222", "title": "历史相似事件", "event_type": "项目进展", "direction": "利多", "priority": 7.1, "occurred_at": 1797000000},
        }],
        "similarities_truncated": False,
    }
    return {
        "events": [event],
        "pagination": {"limit": kwargs.get("limit") or 30, "cursor": "", "next_cursor": None, "has_more": False},
        "tab": "market" if kwargs.get("tab") in ("reaction", "market") else "overview",
        "filters": {"has_stocks": bool(kwargs.get("has_stocks"))},
        "selected_event_id": event["event_id"] if kwargs.get("event_id") else "",
        "detail": detail if kwargs.get("event_id") else None,
        "read_at": 1797981000,
    }

reader.radar.load_event_radar = fake_radar
reader.radar.load_event_stream = lambda **kwargs: {"events": [{"event_id": "11111111-1111-4111-8111-111111111111", "title": "映射事件", "event_type": "项目进展", "direction": "利多", "priority": 8.0, "occurred_at": 1797980000, "source_count": 1, "stocks": [{"name": "示例公司", "exchange": "SSE", "ticker": "600000", "relation_type": "concept", "direction": "看多", "mapping_confidence": 0.5, "relevance": 0.5}]}], "read_at": 1797981000}

with reader.app.test_client() as client:
    response = client.get("/api/v1/radar?scope=all&event_id=11111111-1111-4111-8111-111111111111&tab=reaction&has_stocks=1")
    assert response.status_code == 200, response.get_data(as_text=True)
    data = response.get_json()
    assert data["schema_version"] == 1 and data["tab"] == "reaction"
    body_text = json.dumps(data, ensure_ascii=False)
    for forbidden in ("secret-id", "secret-feed", "private rationale", "private-outcome-id", "private-model"):
        assert forbidden not in body_text, forbidden
    assert data["detail"]["event"]["event_id"] == "11111111-1111-4111-8111-111111111111"
    assert data["detail"]["event"]["radar_at"] == data["events"][0]["radar_at"]
    assert "收录 · 公告日期" in data["events"][0]["occurred_at_label"]
    assert data["detail"]["sources"][0]["publisher"]
    assert data["detail"]["outcomes"][0]["gross_return"] == 0.0123
    assert data["detail"]["similar"]["items"][0]["title"] == "历史相似事件"

    mapped = client.get("/api/v1/radar?scope=mapped&limit=30&has_stocks=1")
    assert mapped.status_code == 200
    assert mapped.get_json()["events"] == []  # concept-only stock is excluded from mapped view
    assert client.get("/api/v1/radar?scope=bad").status_code == 400
    assert client.get("/api/v1/radar?limit=1&limit=2").status_code == 400
    assert client.get("/api/v1/radar?scope=mapped&event_id=11111111-1111-4111-8111-111111111111").status_code == 400
    assert client.post("/api/v1/radar").status_code == 405
    assert client.get("/api/v1/unknown").status_code == 404
    assert client.get("/api/v1/unknown").is_json

    # Missing event becomes a real JSON 404.
    def not_found(**kwargs):
        raise reader.radar.EventRadarNotFoundError("missing")
    reader.radar.load_event_radar = not_found
    missing = client.get("/api/v1/radar?event_id=11111111-1111-4111-8111-111111111111")
    assert missing.status_code == 404 and missing.get_json()["error"] == "event_not_found"

    def unavailable(**kwargs):
        raise reader.radar.EventRadarUnavailableError("down")
    reader.radar.load_event_radar = unavailable
    unavailable_response = client.get("/api/v1/radar?limit=31")
    assert unavailable_response.status_code == 503 and unavailable_response.get_json()["error"] == "temporarily_unavailable"

# Daily / weekly projection uses strict field whitelist and preserves state metadata.
class FakeDate:
    def isoformat(self): return "2026-12-22"
    def __ge__(self, other): return True
    def __lt__(self, other): return False
reader.daily.parse_report_date = lambda value, now: FakeDate()
reader.weekly.parse_report_week = lambda value, now: FakeDate()
reader.daily.build_daily_report = lambda conn, day, now, **kwargs: {
    "date": "2026-12-22", "data_state": "ok", "data_state_label": "", "cutoff": 1797980000,
    "cutoff_label": "截止 2026-12-22 15:00", "generated_at_label": "生成于测试",
    "freshness": {"latest_label": "12-22 14:00", "age_label": "1 小时", "stale": False},
    "partial": False, "is_historical": True, "historical_note": "历史还原说明",
    "coverage_label": "覆盖口径", "notes": ["说明一"],
    "evidence_count": 3, "event_group_count": 2, "duplicate_groups_folded": 0,
    "repeat_event_count": 0, "display_min_priority": 6, "pagination_block": None,
    "pagination_notice": "分页说明", "blocks": [{
        "key": "new", "label": "新增", "total": 1, "hidden_low_priority": 0,
        "hidden_overflow": 0, "empty_label": "", "pagination": {"page": 1, "page_count": 1, "eligible_total": 1, "start_index": 1, "end_index": 1},
        "entries": [{"block": "new", "correction_kind": "", "event_id": "11111111-1111-4111-8111-111111111111", "title": "公开标题", "event_type": "项目进展", "priority": 7.5, "priority_label": "7.5", "change": "新增变化", "sources": [{"source_name": "secret-feed", "url": "https://example.com/a", "claim_text": "来源标题", "stance": "supports", "correction_kind": "", "same_link_previous": "", "published_label": "发布", "observed_label": "入库"}], "sources_more": 0, "report_count": 1, "merged_group_count": 1, "uncertainties": ["待核实"], "next_check": "下次核对", "latest_at": 1797980000, "companies": ["示例公司"], "rule_association_count": 0}],
    }],
    "overview_url": "/dashboard/events/daily?date=2026-12-22",
    "private_note": "private-do-not-export",
}
reader.weekly.build_weekly_report = lambda conn, week, now, **kwargs: {
    **reader.daily.build_daily_report(conn, week, now),
    "week": "2026-12-21", "start_date": "2026-12-21", "end_date": "2026-12-27",
    "prev_week": "2026-12-14", "next_week": None, "min_week": "2026-10-06", "max_week": "2026-12-21",
    "is_current_week": True, "coverage_complete": False,
    "coverage_days": [{"date": "2026-12-21", "evidence_count": 3, "has_evidence": True, "partial": False}],
    "missing_dates": [], "highlights": [], "highlights_label": "本周关注",
}
with reader.app.test_client() as client:
    reader._JSON_CACHE.clear()
    daily = client.get("/api/v1/reports/daily?date=2026-12-22")
    assert daily.status_code == 200, daily.get_data(as_text=True)
    body = daily.get_json()
    assert body["report_type"] == "daily" and body["date"] == "2026-12-22"
    assert body["blocks"][0]["entries"][0]["sources"][0]["publisher"]
    text = json.dumps(body, ensure_ascii=False)
    assert "private-do-not-export" not in text and "secret-feed" not in text and "overview_url" not in text
    weekly = client.get("/api/v1/reports/weekly?week=2026-12-21")
    assert weekly.status_code == 200
    wbody = weekly.get_json()
    assert wbody["report_type"] == "weekly" and wbody["coverage_days"][0]["evidence_count"] == 3
    assert client.get("/api/v1/reports/daily?date=bad").status_code == 400
    assert client.get("/api/v1/reports/daily?block=new").status_code == 400
    assert client.get("/api/v1/reports/daily?date=2026-12-22&extra=1").status_code == 400
    assert client.get("/api/v1/reports/weekly?week=2026-12-21&week=2026-12-14").status_code == 400
reader.daily.build_daily_report = lambda *a, **k: (_ for _ in ()).throw(reader.daily.EventRadarQueryError("bad"))
with reader.app.test_client() as client:
    reader._JSON_CACHE.clear()
    assert client.get("/api/v1/reports/daily").status_code == 400
"""


def test_public_events_json_contract_and_errors():
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", PUBLIC_EVENTS_JSON_SCRIPT],
        cwd=root, check=True, timeout=60,
    )
