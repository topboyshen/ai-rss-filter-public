"""Synthetic news, identities and labels only."""

import csv
from datetime import date
import json
import sys

import pytest

from scripts import import_quality_review as cli
from services import dashboard_snapshots, model_quality_card, model_quality_overview, public_quality
from services.quality_review import FILENAME, MAX_SIZE, load_review, project, review_lines, valid_projection
from test_public_quality import _result, _mapping, _overview
from test_score_gold_set import reviewed_fixture, pack_fixture

DAY = date(2024, 2, 1)


def _csv(path, rows):
    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    return path


@pytest.fixture
def sample(tmp_path, monkeypatch):
    rows = [{
        "编号": str(i), "原链接": f"https://private.invalid/{i}",
        "盲标": label, "首次收录": f"2024-01-0{i+1} 10:12:23",
        "原版30分钟内": "未见", "原版可见检查数": 0,
        "新版30分钟内": "可见", "新版可见检查数": 3, "判定理由": "private decision",
    } for i, label in enumerate(["重要", "一般", "信息不足"])]
    audit = [{"编号": "a", "原始链接": "private", "收录北京时间": "2024-01-04 11:12:23",
              "原题绑定": "bound", "原答复留存": "无", "原题照抄": "通过", "错误断言": "事件"}]
    blind = _csv(tmp_path / "blind.csv", rows)
    tests = _csv(tmp_path / "audit.csv", audit)
    monkeypatch.setattr(sys, "argv", ["import", "--directory", str(tmp_path), "--reviewed-on",
                                      DAY.isoformat(), "--blind", str(blind), "--audit", str(tests)])
    cli.main()
    return blind, tests


def test_worker_shares_one_anonymous_projection(tmp_path, sample, monkeypatch):
    artifact = tmp_path / FILENAME
    assert artifact.stat().st_mode & 0o777 == 0o600
    assert "private" not in artifact.read_text()
    source = _result()
    monkeypatch.setattr(dashboard_snapshots, "_database_path", lambda: tmp_path / "synthetic.db")
    monkeypatch.setattr(model_quality_card, "load_research", lambda *a, **kw: (source, _mapping()))
    monkeypatch.setattr(model_quality_overview, "collect_processing_overview", lambda _: _overview())
    monkeypatch.setattr(model_quality_card, "render_research",
                        lambda view, *_a, **_kw: model_quality_overview.render_quality_overview(view))
    card = dashboard_snapshots._render_model_quality_card()
    assert "_review_data" not in source
    report = card.public_quality["explanation_quality"]
    assert report["status"] == "partial" and "human" not in report
    assert report["audit"]["false_claims_accepted"] == 0
    assert report["blind"] == dict(start="2024-01-01", end="2024-01-03", important=1, events=3,
                                   missed_before=1, missed_after=0)
    assert "private" not in card.html and "原版有 1 件，回放候选有 0 件" in card.html
    assert "分层样本未加权" in card.html and "2024-01-04" in card.html
    report["blind"]["detail"] = "private"
    with pytest.raises(public_quality.PublicQualityValidationError):
        public_quality._validate_payload(card.public_quality)


def test_human_requires_finalization_and_exact_version(tmp_path):
    path = tmp_path / "gold.json"
    path.write_text(json.dumps(pack_fixture()))
    with pytest.raises(ValueError):
        cli.publish(tmp_path, DAY, gold=path)
    path.write_text(json.dumps(reviewed_fixture()))
    cli.publish(tmp_path, DAY, gold=path)
    data = load_review(tmp_path)
    assert "synthetic_" not in json.dumps(data)
    other = project(data, "contract-b")
    assert valid_projection(other) and other["other_contract"] and "human" not in other
    report = project(data, "contract-a")
    assert valid_projection(report) and report["status"] == "human_reviewed"
    assert report["human"] == {"reviewed": 200, "supported": 200}
    assert "200/200" in "".join(review_lines(report))
    assert not valid_projection(dict(report, note="synthetic_private"))
    assert not valid_projection(dict(report, human={"reviewed": 1, "supported": 1}))


@pytest.mark.parametrize(("i", "old", "new"), [
    (0, "重要", "unknown"), (0, "一般", ""), (0, "invalid/1", "invalid/0"),
    (0, "可见,3", "可见,0"), (0, "可见,3", "可见,9"), (1, "bound", "unbound"),
    (1, "事件", "unknown"), (1, "原答复留存", "原题绑定"), (1, "2024-01-04", "2024-03-04"),
])
def test_bad_source_cannot_overwrite_a_good_batch(tmp_path, sample, i, old, new):
    before = (tmp_path / FILENAME).read_bytes()
    source = sample[i]
    source.write_text(source.read_text().replace(old, new))
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2 and (tmp_path / FILENAME).read_bytes() == before


@pytest.mark.parametrize("invalid", [
    {"schema": True}, {"reviewed_on": "invalid"}, {"blind": {"events": 4}},
    {"url": "private"}, {"human": {}}, {"human": dict(strategy_version="", reviewed=220, supported=1)},
    {"blind.important": 0}, {"blind.events": 0}, {"blind.missed_after": -1},
    {"blind.missed_before": 2}, {"blind.missed_before": False}, {"audit.cases": 100001},
])
def test_bad_aggregate_is_isolated(tmp_path, sample, invalid):
    data = load_review(tmp_path)
    for key, value in invalid.items():
        section, _, field = key.partition(".")
        if field:
            data[section][field] = value
        else:
            data[key] = value
    report = project(data, "v1")
    assert valid_projection(report) and report["status"] == "unavailable"
    assert "private" not in str(report) and "blind" not in report


def test_unsafe_input_and_missing_batch(tmp_path):
    empty = project(load_review(tmp_path), "v1")
    assert valid_projection(empty) and empty["status"] == "not_evaluated"
    assert not valid_projection(None)
    for day in (DAY, date.max):
        with pytest.raises(ValueError):
            cli.publish(tmp_path, day)
    path = tmp_path / FILENAME
    path.symlink_to(tmp_path / "absent")
    assert load_review(tmp_path) == {}
    path.unlink()
    for raw in (b"x" * (MAX_SIZE + 1), b"{", b"[]"):
        path.write_bytes(raw)
        assert load_review(tmp_path) == {}
    path.write_bytes(b'{"a":1}')
    path.chmod(0o660)
    assert load_review(tmp_path) == {}
