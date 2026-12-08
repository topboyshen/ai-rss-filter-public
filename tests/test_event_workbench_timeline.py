from pathlib import Path

from jinja2 import Environment, FileSystemLoader

from services.event_workbench_timeline import build_workbench_timeline
import test_event_daily_report as daily_fixtures
from test_event_possible_same_display import TITLE_A, TITLE_B, _seed_pair


database = daily_fixtures.database
client = daily_fixtures.client


def format_time(value):
    return {"iso": str(value or ""), "label": str(value or "时间未知")}


def observation(evidence_id, claim, seen, *, published=None, stance="supports"):
    return {
        "evidence_id": evidence_id,
        "claim_text": claim,
        "observed_at": seen,
        "announcement_at": published,
        "version": 1,
        "stance": stance,
        "url": "https://example.org/disclosure",
        "claim_label": "发布方标题",
    }


def render_timeline(timeline):
    templates = Path(__file__).resolve().parents[1] / "templates"
    env = Environment(loader=FileSystemLoader(templates), autoescape=True)
    return env.get_template("event_workbench_timeline.html").render(timeline=timeline)


def test_timeline_keeps_observations_and_denial_under_their_own_dates():
    old = observation("first", "甲公司拟收购乙公司", 1_800_000_100)
    revised = observation(
        "second", "甲公司否认收购计划", 1_800_000_300,
        published=1_800_000_120, stance="contradicts",
    )
    source = {
        **revised, "observations": [revised, old], "has_stance_conflict": True,
        "observations_truncated": True,
    }
    other = {
        **observation("third", old["claim_text"], 1_800_000_220, published=1_800_000_210),
        "url": "https://other.example.org/report",
    }
    timeline = build_workbench_timeline(
        [other, source], sources_truncated=False, format_time=format_time,
    )

    assert [item["evidence_id"] for item in timeline["entries"]] == ["second", "third", "first"]
    assert timeline["entries"][2]["published"]["iso"] == ""
    html = render_timeline(timeline)
    assert html.index(revised["claim_text"]) < html.index("<details>")
    assert "更正／否认线索" in html
    assert html.count(old["claim_text"]) == 2
    assert html.count('data-evidence-id="second"') == 1
    assert html.count("来源发布") == 2
    assert "同一来源链接留有不同立场" in html
    assert "来源或历史观察已截断" in html
    assert 'href="https://other.example.org/report"' in html
    assert 'href="https://example.org/disclosure"' in html


def test_empty_timeline_preserves_truncation_notice():
    timeline = build_workbench_timeline([], sources_truncated=True, format_time=format_time)
    html = render_timeline(timeline)
    assert "尚无可展示的来源记录" in html
    assert "来源或历史观察已截断" in html


def test_regulatory_request_keeps_older_denial_visible_in_summary():
    request = observation("request", "交易所要求甲公司澄清收购传闻", 1_800_000_300)
    old = observation("old", "甲公司否认收购", 1_800_000_100, stance="contradicts")
    request["observations"] = [request.copy(), old]
    timeline = build_workbench_timeline([request], sources_truncated=False, format_time=format_time)
    assert [row["correction_kind"] for row in timeline["entries"]] == ["request", "denial"]
    assert "含 1 条更正／否认线索</summary>" in render_timeline(timeline)


def test_only_confirmed_identity_shares_a_timeline(database, client, monkeypatch):
    monkeypatch.setenv("AI_FILTER_EVENT_WORKBENCH", "preview")
    event_a, event_b = _seed_pair(database)

    def selected_timeline():
        response = client.get("/dashboard/events", query_string={
            "event_id": event_a, "view": "workbench",
        })
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        return html.split('aria-labelledby="workbench-timeline-title"', 1)[1].split("</section>", 1)[0]

    timeline = selected_timeline()
    assert TITLE_A in timeline
    assert TITLE_B not in timeline
    daily_fixtures._merge(database, event_b, event_a, at=daily_fixtures._ts(5, 13))
    timeline = selected_timeline()
    assert TITLE_A in timeline
    assert TITLE_B in timeline
