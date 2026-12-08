"""Opt-in reading views over synthetic event evidence."""

import pytest

from services import event_daily_report as daily
from services import event_weekly_report as weekly
from test_event_daily_report import _evidence, _event, _report_event, _ts


@pytest.fixture
def database():
    import db.database as db

    db.init_db()
    return db


@pytest.mark.parametrize("load", [daily.load_daily_report, weekly.load_weekly_report])
def test_corrections_selected_before_page_cutoff_and_pending_kept_separate(database, load, monkeypatch):
    monkeypatch.setattr(daily, "MAX_ITEMS_PER_BLOCK", 2)
    for i in range(3):
        _report_event(database, f"request-{i}", f"交易所要求甲{i}公司说明计划",
                      f"https://test.example/r{i}", at=_ts(5, 9), priority=9)
    denials = []
    for i in range(7):
        denials.append(_report_event(database, f"denial-{i}", f"乙{i}公司否认获得订单",
                                     f"https://test.example/d{i}", at=_ts(5, 10, i), priority=2))
    _report_event(database, "plan", "甲公司拟建设生产线", "https://test.example/p",
                  at=_ts(5, 11), priority=10)

    report = load("2026-10-05", now=_ts(12, 0), workbench=True)
    summary = report["workbench"]
    assert [item["event_id"] for item in summary["entries"]] == list(reversed(denials))[:5]
    assert summary["pending_count"] == 1
    assert (summary["more_corrections"], summary["mobile_more_corrections"]) == (2, 4)
    assert summary["correction_url"].endswith("2026-10-05&view=workbench&block=corrections-after-5&page=1")
    for shown, expected in [(5, denials[1::-1]), (3, denials[3::-1])]:
        block = f"corrections-after-{shown}"
        overflow = load("2026-10-05", now=_ts(12, 0), workbench=True, block=block, page=1)["workbench"]
        assert overflow["total"] == len(expected)
        assert [item["event_id"] for item in overflow["entries"]] == expected[:2]
        assert [item["sources"][0]["url"] for item in overflow["entries"]] == [
            f"https://test.example/d{denials.index(event_id)}" for event_id in expected[:2]
        ]
        if shown == 3:
            assert overflow["next_url"].endswith("block=corrections-after-3&page=2")
            last = load("2026-10-05", now=_ts(12, 0), workbench=True, block=block, page=2)["workbench"]
            assert [item["event_id"] for item in last["entries"]] == expected[2:]
            assert not last["next_url"]
            assert last["previous_url"] == summary["mobile_correction_url"]
        else:
            assert not overflow["next_url"]
        with pytest.raises(daily.EventRadarQueryError):
            load("2026-10-05", now=_ts(12, 0), workbench=True, block=block, page=99)
    assert all(item["current"] == item["sources"][0]["claim_text"] for item in summary["entries"])
    assert "workbench" not in load("2026-10-05", now=_ts(12, 0))


@pytest.mark.parametrize("load", [daily.load_daily_report, weekly.load_weekly_report])
def test_same_initial_headline_cannot_join_different_followup_records(database, load):
    for n in (10, 20):
        event = _report_event(database, str(n), "甲公司公布项目安排", f"https://test.example/{n}",
                              at=_ts(5, 8))
        _evidence(database, event, f"https://test.example/{n}/update",
                  f"甲公司项目金额为{n}亿元", at=_ts(5, 11))
    report = load("2026-10-05", now=_ts(12, 0), workbench=True)
    entries = report.pop("workbench")["entries"]
    # The expanded report under the new summary still has the original groups,
    # counts, paging links and cards.
    assert report == load("2026-10-05", now=_ts(12, 0))
    assert len(entries) == len({item["event_id"] for item in entries}) == 2
    for item in entries:
        assert item["initial"] == "甲公司公布项目安排"
        assert item["initial_source"]["claim_text"] == item["initial"]
        assert item["sources"][0]["url"] == item["initial_source"]["url"] + "/update"
        assert item["current"] == item["sources"][0]["claim_text"]


def test_weekly_baseline_and_latest_evidence_as_of_cutoff(database):
    event = _event(database, "project", "甲公司下周才宣布终止方案", at=_ts(4, 8))
    initial = "甲公司公布收购方案"
    request = "交易所要求甲公司说明收购安排"
    reply = "甲公司公告已提交回复"
    for day, title in [(4, initial), (5, request), (7, reply), (9, request), (12, "甲公司终止方案")]:
        _evidence(database, event, f"https://test.example/day-{day}", title, at=_ts(day, 8))
    item, = weekly.load_weekly_report("2026-10-05", now=_ts(12, 12), workbench=True)["workbench"]["entries"]
    assert item["title"] == item["current"] == reply
    assert item["initial"] == initial and item["initial_label"] == "期初已有记录"
    assert item["initial_source"]["url"].endswith("/day-4")
    assert item["sources"][0]["url"].endswith("/day-7")
    assert "等待当事方的澄清或回复" not in item["next_check"]
    assert "终止" not in str(item)


def test_workbench_week_defaults_to_current_beijing_week_and_keeps_legacy_default(database):
    now = _ts(12, 0)  # Monday at midnight in Beijing.
    assert weekly.load_weekly_report(now=now, workbench=True)["week"] == "2026-10-12"
    assert weekly.load_weekly_report(now=now)["week"] == "2026-10-05"
    assert weekly.load_weekly_report("2026-10-05", now=now, workbench=True)["week"] == "2026-10-05"


def test_daily_repost_does_not_replace_a_more_recent_distinct_claim(database):
    event = _report_event(database, "project", "甲公司报告项目启动", "https://test.example/day",
                          at=_ts(5, 8))
    _evidence(database, event, "https://test.example/change", "甲公司公布项目验收结果", at=_ts(5, 10))
    _evidence(database, event, "https://test.example/copy", "甲公司报告项目启动", at=_ts(5, 12))
    item, = daily.load_daily_report("2026-10-05", now=_ts(5, 13), workbench=True)["workbench"]["entries"]
    assert item["current"] == "甲公司公布项目验收结果"
    assert item["sources"][0]["url"].endswith("/change")


@pytest.mark.parametrize("load", [daily.load_daily_report, weekly.load_weekly_report])
def test_latest_fact_and_an_earlier_correction_on_the_same_link_both_have_evidence(database, load):
    url = "https://test.example/notice"
    event = _report_event(database, "change", "甲公司否认已中标", url, at=_ts(5, 8), priority=2)
    _evidence(database, event, url, "甲公司公告已终止投标", at=_ts(5, 10))
    item, = load("2026-10-05", now=_ts(12, 0), workbench=True)["workbench"]["entries"]
    assert item["current"] == item["sources"][0]["claim_text"] == "甲公司公告已终止投标"
    assert item["correction_kind"] == "denial"
    assert item["correction_source"]["claim_text"] == "甲公司否认已中标"
    assert item["correction_source"]["url"] == item["sources"][0]["url"] == url
    assert item["correction_source"]["observed_label"] != item["sources"][0]["observed_label"]


@pytest.mark.parametrize("load", [daily.load_daily_report, weekly.load_weekly_report])
def test_matching_plan_stage_moves_ahead_of_ordinary_reports_with_both_sources(database, load):
    for key, before, after in [("equal", "21", "21"), ("mismatch", "11", "12")]:
        event = _report_event(database, key, f"甲公司储能项目拟签约，金额{before}亿元",
                              f"https://test.example/{key}/plan", at=_ts(5, 8), priority=6)
        _evidence(database, event, f"https://test.example/{key}/sign",
                  f"甲公司储能项目已签约，金额{after}亿元", at=_ts(5, 9))
    _report_event(database, "ordinary", "乙公司发布产业观察", "https://test.example/ordinary",
                  at=_ts(5, 13), priority=10)
    summary = load("2026-10-05", now=_ts(12, 0), workbench=True)["workbench"]
    assert summary["pending_count"] == 1
    plan, ordinary = summary["entries"]
    assert ordinary["title"] == "乙公司发布产业观察"
    assert plan["block"] == "advanced"
    assert plan["initial_source"]["claim_text"] == "甲公司储能项目拟签约，金额21亿元"
    assert plan["sources"][0]["claim_text"] == "甲公司储能项目已签约，金额21亿元"
