"""End-to-end display acceptance for active possible-same edges.

The same two synthetic events are used for the daily report, weekly report and
radar detail.  Recording the edge makes them appear as one event-layer group;
retracting it makes the peer disappear again.  Display folds never change the
stored event ids.
"""

from __future__ import annotations

from test_event_daily_report import (
    _report,
    _report_event,
    _ts,
    client as _client_fixture,
    database as _database_fixture,
)
from db.event_possible_same import (
    init_event_possible_same_schema,
    retract_possible_same,
)
from services.event_possible_same_qualify import record_possible_same

# Imported pytest fixtures keep their markers and are discovered by these names.
database = _database_fixture
client = _client_fixture

TITLE_A = "AI攻破密码？OpenAI、Anthropic齐发警告"
TITLE_B = "OpenAI和Anthropic罕见联合确认“攻破密码学底层，研究成果已封存”，给出“后量子转移”6个月大限"


def _seed_pair(database):
    event_a = _report_event(
        database,
        "possible-same-a",
        TITLE_A,
        "https://news.example.test/possible-same-a",
        at=_ts(5, 9),
        priority=8.2,
    )
    event_b = _report_event(
        database,
        "possible-same-b",
        TITLE_B,
        "https://news.example.test/possible-same-b",
        at=_ts(5, 10),
        priority=8.1,
    )
    with database.get_connection() as conn:
        init_event_possible_same_schema(conn)
        result, key = record_possible_same(
            conn,
            event_a,
            event_b,
            actor="display-test",
            now=_ts(5, 11),
        )
    assert result.qualified, result.rejection_reason
    assert key is not None
    return event_a, event_b


def _retract(database, event_a, event_b):
    with database.get_connection() as conn:
        retract_possible_same(
            conn,
            event_a,
            event_b,
            actor="display-test",
            now=_ts(5, 13),
        )


def _event_layer_entries(report):
    return [
        entry
        for block in report["blocks"]
        for entry in block["entries"]
        if entry.get("event_possible_same_titles")
    ]


def test_daily_report_shows_and_hides_event_layer_group(database):
    event_a, event_b = _seed_pair(database)
    report = _report(5, _ts(5, 12))
    assert report["event_possible_same_groups_folded"] == 1
    entries = _event_layer_entries(report)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["event_possible_same_note"] == "事件层可能同一事件（不是已确认的事件身份）"
    assert entry["event_possible_same_event_ids"] == [
        event_b if entry["event_id"] == event_a else event_a
    ]
    assert entry["event_possible_same_titles"] == [
        TITLE_B if entry["event_id"] == event_a else TITLE_A
    ]
    assert entry["event_possible_same_count"] == 2

    _retract(database, event_a, event_b)
    report = _report(5, _ts(5, 14))
    assert report.get("event_possible_same_groups_folded", 0) == 0
    assert _event_layer_entries(report) == []
    titles = [
        entry["title"]
        for block in report["blocks"]
        for entry in block["entries"]
    ]
    assert TITLE_A in titles and TITLE_B in titles


def test_weekly_report_shows_and_hides_event_layer_group(database):
    from services.event_weekly_report import load_weekly_report

    event_a, event_b = _seed_pair(database)
    report = load_weekly_report("2026-10-05", now=_ts(5, 12))
    assert report["event_possible_same_groups_folded"] == 1
    entries = _event_layer_entries(report)
    assert len(entries) == 1
    assert entries[0]["event_possible_same_count"] == 2

    _retract(database, event_a, event_b)
    report = load_weekly_report("2026-10-05", now=_ts(5, 14))
    assert report.get("event_possible_same_groups_folded", 0) == 0
    assert _event_layer_entries(report) == []


def test_weekly_cache_marker_tracks_relation_changes(database):
    from services.event_weekly_report import _data_marker

    before = _data_marker(True)
    event_a, event_b = _seed_pair(database)
    after_record = _data_marker(True)
    assert after_record != before
    _retract(database, event_a, event_b)
    after_retract = _data_marker(True)
    assert after_retract != after_record


def test_radar_detail_shows_and_hides_event_layer_peer(database, client):
    event_a, event_b = _seed_pair(database)
    response = client.get(
        "/dashboard/events",
        query_string={"event_id": event_a, "tab": "similar"},
    )
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "事件层可能同一事件（未确认身份）" in html
    assert "事件层可能同一事件，不是已确认的事件身份。" in html
    assert TITLE_B in html

    _retract(database, event_a, event_b)
    response = client.get(
        "/dashboard/events",
        query_string={"event_id": event_a, "tab": "similar"},
    )
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "事件层可能同一事件（未确认身份）" not in html
