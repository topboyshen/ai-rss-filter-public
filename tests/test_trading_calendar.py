import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from db import database
from ops import ai_filter_ops_check as monitor
from scripts import check_trading_calendar as checker

CALENDAR = {
    "schema": 1,
    "years": {
        "2026": ["2026-01-01", "2026-01-03"],
        "2027": ["2027-01-01"],
    },
}


def _write(tmp_path, payload, name="trading_calendar.json"):
    path = tmp_path / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_repository_calendar_matches_the_embedded_2026_table():
    payload = json.loads(checker.DEFAULT_FILE.read_text(encoding="utf-8"))
    assert payload["schema"] == 1
    assert set(payload["years"]["2026"]) == database.CHINA_HOLIDAYS_2026


def test_database_loader_reads_the_reviewed_file_and_crosses_the_year(
    tmp_path, monkeypatch
):
    path = _write(tmp_path, CALENDAR)
    monkeypatch.setenv("AI_FILTER_TRADING_CALENDAR", str(path))
    loaded = database._load_trading_calendar()
    assert set(loaded) == {2026, 2027}

    monkeypatch.setattr(database, "CHINA_HOLIDAYS_BY_YEAR", loaded)
    target = database._trading_day_after("2026-12-04", 20)
    assert target.startswith("2027-")
    assert database._is_trading_day_local(target)


def test_ops_loader_and_preflight_cover_the_next_year(tmp_path, monkeypatch):
    path = _write(tmp_path, CALENDAR)
    monkeypatch.setenv("AI_FILTER_TRADING_CALENDAR", str(path))
    loaded = monitor._load_calendar_file()
    assert set(loaded) == {2026, 2027}

    monkeypatch.setattr(monitor, "_CHINA_HOLIDAYS_BY_YEAR", loaded)
    now = int(datetime(2026, 12, 2, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
    assert monitor.check_trading_calendar(None, now).ok is True

    monkeypatch.setattr(monitor, "_CHINA_HOLIDAYS_BY_YEAR", {2026: set()})
    result = monitor.check_trading_calendar(None, now)
    assert result.ok is False and "2027" in result.detail


def test_validator_accepts_a_covered_year_and_rejects_a_gap(tmp_path, capsys):
    covered = _write(tmp_path, CALENDAR, "covered.json")
    assert checker.main(["--file", str(covered), "--today", "2026-12-02"]) == 0
    assert json.loads(capsys.readouterr().out)["horizon_covered"] is True

    gap = _write(
        tmp_path, {"schema": 1, "years": {"2026": ["2026-01-01"]}}, "gap.json"
    )
    assert checker.main(["--file", str(gap), "--today", "2026-12-02"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False

    assert checker.main(
        [
            "--file", str(gap), "--today", "2026-11-28",
            "--require-year", "2027",
        ]
    ) == 1


@pytest.mark.parametrize(
    "payload",
    [
        {"schema": 1, "years": {"26": ["2026-01-01"]}},
        {"schema": 1, "years": {"2026": ["2027-01-01"]}},
        {"schema": 1, "years": {"2026": ["2026-01-01", "2026-01-01"]}},
        {"schema": 1, "years": {"2026": ["not-a-date"]}},
        {"schema": 1, "years": {"2026": []}},
        {"schema": 2, "years": {"2026": ["2026-01-01"]}},
    ],
)
def test_validator_rejects_malformed_calendars(tmp_path, payload):
    path = _write(tmp_path, payload)
    assert checker.main(["--file", str(path)]) == 1


@pytest.mark.parametrize(
    "payload",
    [
        {"schema": 1, "years": {}},
        {"schema": 1, "years": {"2026": []}},
        {"schema": 1, "years": {"2026": ["2027-01-01"]}},
        {"schema": 1, "years": {"2026": ["bad"]}},
        {"schema": 1, "years": []},
    ],
)
def test_database_and_ops_loaders_reject_malformed_files(
    tmp_path, monkeypatch, payload
):
    path = _write(tmp_path, payload)
    monkeypatch.setenv("AI_FILTER_TRADING_CALENDAR", str(path))
    monkeypatch.setattr(database, "_trading_calendar_paths", lambda: iter([str(path)]))
    monkeypatch.setattr(monitor, "_calendar_paths", lambda: iter([path]))
    assert database._load_trading_calendar() == {}
    assert monitor._load_calendar_file() == {}


def test_loaders_reject_invalid_json(tmp_path, monkeypatch):
    path = tmp_path / "broken.json"
    path.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(database, "_trading_calendar_paths", lambda: iter([str(path)]))
    monkeypatch.setattr(monitor, "_calendar_paths", lambda: iter([path]))
    assert database._load_trading_calendar() == {}
    assert monitor._load_calendar_file() == {}


def test_calendar_paths_prefer_the_environment(tmp_path, monkeypatch):
    path = _write(tmp_path, CALENDAR)
    monkeypatch.setenv("AI_FILTER_TRADING_CALENDAR", str(path))
    assert str(next(database._trading_calendar_paths())) == str(path)
    assert str(next(monitor._calendar_paths())) == str(path)


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"years": []},
        {"schema": 1, "years": {"2026": "not-a-list"}},
    ],
)
def test_loaders_reject_wrong_shapes(tmp_path, monkeypatch, payload):
    path = _write(tmp_path, payload)
    monkeypatch.setattr(database, "_trading_calendar_paths", lambda: iter([str(path)]))
    monkeypatch.setattr(monitor, "_calendar_paths", lambda: iter([path]))
    assert database._load_trading_calendar() == {}
    assert monitor._load_calendar_file() == {}


def test_calendar_paths_include_repo_and_host_fallbacks(monkeypatch):
    monkeypatch.delenv("AI_FILTER_TRADING_CALENDAR", raising=False)
    db_paths = list(database._trading_calendar_paths())
    ops_paths = [str(path) for path in monitor._calendar_paths()]
    assert any(path.endswith("config/trading_calendar.json") for path in db_paths)
    assert "/app/config/trading_calendar.json" in db_paths
    assert any(path.endswith("config/trading_calendar.json") for path in ops_paths)


def test_database_loader_skips_a_missing_file(tmp_path, monkeypatch):
    missing = tmp_path / "missing.json"
    monkeypatch.setattr(database, "_trading_calendar_paths", lambda: iter([str(missing)]))
    assert database._load_trading_calendar() == {}


@pytest.mark.parametrize("bad_date", ["2026-02-30", "2026-13-01"])
def test_loaders_reject_impossible_dates(tmp_path, monkeypatch, bad_date):
    path = _write(tmp_path, {"schema": 1, "years": {"2026": [bad_date]}})
    monkeypatch.setattr(database, "_trading_calendar_paths", lambda: iter([str(path)]))
    monkeypatch.setattr(monitor, "_calendar_paths", lambda: iter([path]))
    assert database._load_trading_calendar() == {}
    assert monitor._load_calendar_file() == {}

# Closures from 国务院办公厅 国办发明电〔2026〕10号 (2026-11-05),
# https://www.gov.cn/zhengce/content/202611/content_7085101.htm
# Weekend dates inside a holiday block are listed to match the notice;
# they are no-ops because weekends are always closed.
OFFICIAL_2027_CLOSURES = [
    "2027-01-01",
    "2027-01-02",
    "2027-01-03",
    "2027-02-05",
    "2027-02-06",
    "2027-02-07",
    "2027-02-08",
    "2027-02-09",
    "2027-02-10",
    "2027-02-11",
    "2027-02-12",
    "2027-02-13",
    "2027-04-03",
    "2027-04-04",
    "2027-04-05",
    "2027-05-01",
    "2027-05-02",
    "2027-05-03",
    "2027-05-04",
    "2027-05-05",
    "2027-06-09",
    "2027-09-15",
    "2027-10-01",
    "2027-10-02",
    "2027-10-03",
    "2027-10-04",
    "2027-10-05",
    "2027-10-06",
    "2027-10-07",
]

OFFICIAL_2027_WEEKDAY_CLOSURES = [
    "2027-01-01",
    "2027-02-05",
    "2027-02-08",
    "2027-02-09",
    "2027-02-10",
    "2027-02-11",
    "2027-02-12",
    "2027-04-05",
    "2027-05-03",
    "2027-05-04",
    "2027-05-05",
    "2027-06-09",
    "2027-09-15",
    "2027-10-01",
    "2027-10-04",
    "2027-10-05",
    "2027-10-06",
    "2027-10-07",
]

# First weekday session after each official holiday block.
OFFICIAL_2027_REOPEN_WEEKDAYS = [
    "2027-01-04",
    "2027-02-15",
    "2027-04-06",
    "2027-05-06",
    "2027-06-10",
    "2027-09-16",
    "2027-10-08",
]


def test_repository_calendar_includes_official_2027_dates():
    payload = json.loads(checker.DEFAULT_FILE.read_text(encoding="utf-8"))
    assert payload["schema"] == 1
    assert "国办发明电〔2026〕10号" in payload.get("source", "")
    assert payload["years"]["2027"] == OFFICIAL_2027_CLOSURES
    assert set(payload["years"]["2026"]) == database.CHINA_HOLIDAYS_2026


def test_committed_calendar_classifies_official_2027_sessions():
    assert 2027 in database.CHINA_HOLIDAYS_BY_YEAR
    assert 2028 not in database.CHINA_HOLIDAYS_BY_YEAR
    assert set(database.CHINA_HOLIDAYS_BY_YEAR[2027]) == set(OFFICIAL_2027_CLOSURES)
    for day in OFFICIAL_2027_WEEKDAY_CLOSURES:
        assert database._is_trading_day_local(day) is False, day
    for day in OFFICIAL_2027_REOPEN_WEEKDAYS:
        assert database._is_trading_day_local(day) is True, day
    # Civil 调休 makeup days are weekends; A-share sessions stay closed.
    for day in (
        "2027-01-31",
        "2027-02-14",
        "2027-05-08",
        "2027-09-26",
        "2027-10-09",
    ):
        assert database._is_trading_day_local(day) is False, day


def test_unsupported_year_after_2027_remains_fail_closed():
    with pytest.raises(ValueError, match="交易日历尚未配置 2028"):
        database._is_trading_day_local("2028-01-04")


def test_validator_covers_2027_on_the_current_horizon_and_flags_2028():
    assert checker.main(["--today", "2026-12-06", "--require-year", "2027"]) == 0
    assert checker.main(["--today", "2027-12-01", "--require-year", "2027"]) == 0
    assert checker.main(["--today", "2027-12-02", "--require-year", "2028"]) == 1
