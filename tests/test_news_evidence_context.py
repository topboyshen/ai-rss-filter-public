"""Public news projects only recorded, bounded evidence from prepared entries."""

from copy import deepcopy

import pytest

import db.database as database
import sse_engine
from news_projection_support import project_item, project_news
from scoring_provenance import score_path_reading_label
from test_home_news_reading import NOW, _entry, _source


@pytest.mark.parametrize("raw_title", [None, "", "  ", "<p><br>&nbsp;</p>", "公司发布公告"])
def test_private_source_body_is_not_exposed_regardless_of_title_availability(raw_title):
    entry = _entry("公司发布公告", raw_title=raw_title, summary="private-summary",
                   content="private-content", logic="private-logic", tag="private-tag")
    before = deepcopy(entry)
    item = project_item(entry)
    assert entry == before
    assert item["title"] == "公司发布公告"
    assert "private-" not in str(item)
    assert {"summary", "content", "raw_title", "logic", "tag"}.isdisjoint(item)


@pytest.mark.parametrize("path", [
    "llm_safe_neutral_grounding", "stage2_safe_neutral_grounding",
    "llm_safe_neutral_contract", "stage2_safe_neutral_contract",
    "llm_safe_neutral_initial", "stage2_safe_neutral_initial",
])
@pytest.mark.parametrize("reason,expected", [
    ("facts", "事实表述未通过现有来源校验"),
    ("theme", "主题关联未通过现有来源校验"),
    ("contract", "输出格式或字段未通过校验"),
    ("initial", "初次输出为保守中性，具体原因未记录"),
    ("", "具体原因未完整记录"),
    ("<script>private-rejection-detail</script>", "具体原因未完整记录"),
])
def test_safe_neutral_projection_only_uses_bounded_recorded_reasons(path, reason, expected):
    # Exercise prepared entries without relaxing the public selection policy.
    entry = _entry("公司发布公告", score_path=path, safe_neutral_reason=reason)
    assert score_path_reading_label(path) == "保守中性"
    item = project_item(entry)
    assert f"保守处理说明：{expected}" in item["uncertainty"]
    assert "private-rejection-detail" not in str(item)
    assert {"score_path", "safe_neutral_reason"}.isdisjoint(item)


@pytest.mark.parametrize("path,label", [
    ("llm", "模型评分"), ("stage2", "模型二阶段评分"),
    ("fast_pass", "本地快速规则"), ("local_reject", "本地拒绝规则"),
    ("fallback_local", "系统兜底"), ("similarity", "相似结果复用"),
    ("radar", "雷达路径"), ("parse_error", "处理异常（解析失败）"),
    ("quality_quarantine", "质量隔离"),
    ("insufficient_input", "信息不足（0分）"),
    ("stage2_insufficient_input", "信息不足（0分）"),
    ("unexpected-private-path", "未知路径"), ("", "未知路径"), (None, "未知路径"),
    (" LLM_SAFE_NEUTRAL_INITIAL ", "保守中性"),
    (" STAGE2_SAFE_NEUTRAL_GROUNDING ", "保守中性"),
    (" STAGE2_INSUFFICIENT_INPUT ", "信息不足（0分）"),
])
def test_cached_path_has_bounded_labels_and_never_rewrites_values(path, label):
    entry = _entry("公司发布公告", score_path=path, raw_title="", direction="看空",
                   score=6.8, importance_score=6.8, _realtime_section="fresh_observe")
    before = deepcopy(entry)
    assert score_path_reading_label(path) == label
    item = project_item(entry)
    assert "unexpected-private-path" not in str(item)
    assert "score_path" not in item
    assert item["importance_score"] == 6.8 and item["direction"] == "看空"
    assert entry == before


def test_prepared_news_projection_adds_no_io(monkeypatch):
    import builtins
    import sqlite3
    import socket

    calls = []

    def forbidden(*_args, **_kwargs):
        calls.append(True)
        raise AssertionError("News projection must not perform I/O")

    monkeypatch.setattr(builtins, "open", forbidden)
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(database, "get_direct_equity_mentions_batch", forbidden)
    monkeypatch.setattr(sse_engine, "load_config", forbidden)
    item = project_item(_entry("公司发布公告"))
    assert item["title"] == "公司发布公告"
    assert calls == []


def test_real_event_score_does_not_turn_cached_path_into_its_field_provenance(tmp_path, monkeypatch):
    from test_home_score_contract_labels import _cfg, _database

    _database(tmp_path, monkeypatch, event_priority=9.0, event_direction="看空", cache_direction="中性")
    entries = sse_engine._load_from_db(cfg=_cfg(), strict=True)
    assert len(entries) == 1
    assert entries[0]["score"] == 9.0 and entries[0]["direction"] == "看空"
    assert entries[0]["score_path"] == "llm"
    monkeypatch.setattr(sse_engine, "load_config", _cfg)
    [item] = project_news(sse_engine.build_news_source())["items"]
    assert item["importance_score"] == 9.0 and item["direction"] == "看空"
    assert item["uncertainty"] == "评分来源：当前评分契约"
    assert "score_path" not in item


def test_fresh_source_link_and_scoring_owner_are_not_claimed_to_be_the_same(monkeypatch):
    title = "企业发布投资计划并详细说明项目的建设和实施范围。"
    entries = [
        _entry(title, raw_title="", score=7.5, importance_score=7.5, event_id="",
               score_path="llm", time=NOW - 10, link="https://news.example/fresh-copy"),
        _entry(title, raw_title="", score=8.8, importance_score=8.8, event_id="",
               score_path="llm", time=NOW - 60, source="另一来源", feed_url="https://feed.example/b"),
    ]
    [item] = project_news(_source(monkeypatch, entries))["items"]
    assert item["title"] == title
    assert item["url"] == "https://news.example/fresh-copy"
    assert item["importance_score"] == 7.5
    assert item["uncertainty"] == "评分来源：评分契约未记录，当前有效性未知"
    assert "score_path" not in item
