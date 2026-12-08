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
    assert "<details>" not in html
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


def test_regulatory_request_keeps_older_denial_visible_in_timeline():
    request = observation("request", "交易所要求甲公司澄清收购传闻", 1_800_000_300)
    old = observation("old", "甲公司否认收购", 1_800_000_100, stance="contradicts")
    request["observations"] = [request.copy(), old]
    timeline = build_workbench_timeline([request], sources_truncated=False, format_time=format_time)
    assert [row["correction_kind"] for row in timeline["entries"]] == ["request", "denial"]
    html = render_timeline(timeline)
    assert "<details>" not in html
    assert html.index(request["claim_text"]) < html.index(old["claim_text"])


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


def test_equal_frozen_titles_group_without_hiding_later_progress(database, client, monkeypatch):
    from core.source_contract import ARTICLE_CLAIM_PREFIX
    from db.event_core import snapshot_digest, upsert_event_evidence

    monkeypatch.setenv("AI_FILTER_EVENT_WORKBENCH", "preview")
    event = daily_fixtures._event(database, "timeline-repeats", "收购进展", at=100)
    initial = "公司拟以1亿元收购乙公司"
    reply = "公司回复问询，收购金额更正为2亿元"
    ids = {}
    with database.get_connection() as conn:
        for name, title, observed, published, stance, current in [
            ("first", initial, 110, 100, "supports", True),
            ("reply", reply, 140, 125, "supports", True),
            ("copy", initial, 150, 100, "supports", True),
            ("opposing", initial, 130, 100, "contradicts", True),
            ("later", initial, 160, 155, "supports", True),
            ("undated", initial, 165, None, "supports", True),
            ("legacy", initial, 170, 100, "supports", False),
        ]:
            prefix = ARTICLE_CLAIM_PREFIX if current else "legacy:"
            ids[name] = upsert_event_evidence(
                conn, event, source_uri=f"https://news.example/{name}",
                claim_key=prefix + snapshot_digest(title), claim_text=title, snapshot_text=title,
                stance=stance, announcement_at=published, observed_at=observed, now=observed,
            )
    response = client.get("/dashboard/events", query_string={"event_id": event, "view": "workbench"})
    assert response.status_code == 200
    html = response.get_data(as_text=True).split('aria-labelledby="workbench-timeline-title"', 1)[1]
    html = html.split("</section>", 1)[0]
    assert html.count("<details>") == 1
    assert "相同标题快照 · 另 1 条来源记录" in html
    before, rest = html.split("<details>")
    folded, after = rest.split("</details>")
    for name, evidence_id in ids.items():
        token = f'data-evidence-id="{evidence_id}"'
        assert html.count(token) == 1
        expected = folded if name == "copy" else before + after
        assert token in expected
        assert f'href="https://news.example/{name}"' in expected
    assert before.index(reply) < before.index(f'data-evidence-id="{ids["first"]}"')
    assert snapshot_digest(initial) not in html


def test_history_retains_its_own_publisher_when_the_same_url_changes_feed():
    from routes.event_radar_routes import _source_view

    original = observation("old", "甲公司拟收购乙公司", 100)
    original["source_name"] = "https://first.example/feed"
    revision = observation("new", "公司回复问询", 130)
    revision["source_name"] = "https://second.example/feed"
    source = _source_view(
        {**revision, "observations": [revision, original]},
        {original["source_name"]: "首条来源", revision["source_name"]: "后续来源"},
    )
    timeline = build_workbench_timeline([source], sources_truncated=False, format_time=format_time)
    assert [(item["evidence_id"], item["publisher"]) for item in timeline["entries"]] == [
        ("new", "后续来源"), ("old", "首条来源"),
    ]
