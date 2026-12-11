"""Evidence fidelity: original score, final score, reason stay consistent."""

import json
import time

import pytest

from core.scorer import Scorer
from scoring_explanation import (
    build_score_explanation,
    empty_score_explanation,
)
from scoring_provenance import SAFE_NEUTRAL_CONTRACT_VALUES
from services.news_reading import render_evidence_context
from services.score_fidelity import (
    format_score_fidelity_plain,
    score_fidelity_view,
)
from utils.helpers import FeedEntry


POLLUTED = json.dumps(
    {
        "score": 8.5,
        "tag": "AI算力",
        "logic": "算力需求扩张利好产业链",
        "sentiment": "看多",
    },
    ensure_ascii=False,
)


def _backend(name="primary"):
    from core.scorer import LLMBackend

    return LLMBackend(
        name=name,
        api_key="test",
        base_url="https://example.test/v1",
        model=f"{name}-model",
        priority=1,
    )


def test_score_fidelity_view_keeps_contract_and_grounding_separate():
    grounding = score_fidelity_view(
        score=4.0,
        score_path="llm_safe_neutral_grounding",
        safe_neutral_reason="facts",
        raw_score=8.5,
    )
    contract = score_fidelity_view(
        score=4.0,
        score_path="llm_safe_neutral_contract",
        safe_neutral_reason="contract",
        raw_score=None,
    )
    assert grounding["degrade_class"] == "grounding"
    assert grounding["original_score"] == 8.5
    assert grounding["final_score"] == 4.0
    assert "事实表述" in grounding["degrade_label"]
    assert contract["degrade_class"] == "contract"
    assert contract["original_score"] is None
    assert "输出格式或字段" in contract["degrade_label"]


def test_identical_four_is_not_fabricated_as_original():
    view = score_fidelity_view(
        score=4.0,
        score_path="llm_safe_neutral_grounding",
        safe_neutral_reason="facts",
        raw_score=4.0,
    )
    assert view["original_score"] is None
    assert build_score_explanation(
        raw_score=4.0,
        score=4.0,
        score_path="llm_safe_neutral_grounding",
        score_threshold=7.0,
    ) == empty_score_explanation()


def test_degradation_explanation_records_distinct_original():
    result = build_score_explanation(
        raw_score=8.5,
        score=4.0,
        score_path="llm_safe_neutral_grounding",
        score_threshold=7.0,
    )
    assert result["raw_score"] == 8.5
    assert result["score_adjustment"] == pytest.approx(-4.5)
    assert result["score_margin"] == pytest.approx(-3.0)
    assert result["stage1_stage2_delta"] is None


def test_grounding_exhaustion_preserves_original_model_score(monkeypatch):
    backend = _backend()
    scorer = Scorer()
    scorer.clear_runtime_cache()
    monkeypatch.setattr(scorer, "backends", [backend])
    monkeypatch.setattr(scorer, "_log_llm_call", lambda *_a, **_k: None)
    monkeypatch.setattr(scorer, "_call_llm", lambda *_a, **_k: POLLUTED)

    result = scorer.score_stage1_with_identity(
        "甲行业示例调研，观察样本业务进展",
        "调研记录仅描述甲行业的样本业务。",
        "跨行业 A 股产业提示词",
        {
            "llm_semantic_repair": {"enabled": True},
            "llm_score_cache": {"enabled": False},
            "llm_routing": {"stage1": ["primary"]},
        },
    )
    assert result.model_name == "local_safe_neutral"
    assert result.values == SAFE_NEUTRAL_CONTRACT_VALUES
    assert result.semantic_resolution == "safe_neutral_grounding"
    assert result.neutral_reason == "theme"
    assert result.original_model_score == 8.5


def test_contract_exhaustion_has_no_fabricated_original(monkeypatch):
    backend = _backend()
    scorer = Scorer()
    scorer.clear_runtime_cache()
    monkeypatch.setattr(scorer, "backends", [backend])
    monkeypatch.setattr(scorer, "_log_llm_call", lambda *_a, **_k: None)
    monkeypatch.setattr(scorer, "_call_llm", lambda *_a, **_k: "invalid")

    result = scorer.score_stage1_with_identity(
        "公司日常经营进展",
        "公司公告日常经营信息。",
        "prompt",
        {
            "llm_semantic_repair": {"enabled": True},
            "llm_score_cache": {"enabled": False},
            "llm_routing": {"stage1": ["primary"]},
        },
    )
    assert result.semantic_resolution == "safe_neutral_contract"
    assert result.original_model_score is None


def test_same_article_body_rss_webhook_share_fidelity_text():
    """Acceptance: body note, RSS description, webhook meta stay consistent."""
    from routes.feed_routes import _cached_feed_entry
    from sse_engine import _neutral_evidence_note

    fidelity = format_score_fidelity_plain(
        score_fidelity_view(
            score=4.0,
            score_path="llm_safe_neutral_grounding",
            safe_neutral_reason="facts",
            raw_score=8.5,
        )
    )
    assert "模型原始分 8.5" in fidelity
    assert "最终分 4.0" in fidelity
    assert "事实表述" in fidelity

    entry = {
        "title": "示例药企甲的授权协议生效",
        "raw_title": "示例药企甲的授权协议生效",
        "score": 4.0,
        "importance_score": 4.0,
        "score_path": "llm_safe_neutral_grounding",
        "safe_neutral_reason": "facts",
        "raw_score": 8.5,
        "logic": "来源未显示明确投资催化",
        "tag": "其他",
        "direction": "中性",
    }
    body_note = _neutral_evidence_note(entry)
    evidence = render_evidence_context(entry)
    assert body_note == fidelity
    # Evidence panel keeps numeric fidelity only; reason stays on the card note.
    assert "模型原始分 8.5" in evidence
    assert "最终分 4.0" in evidence
    assert "事实表述未通过现有来源校验" not in evidence

    # Persist-time summary is what RSS/Miniflux/Glance read as description.
    row = (
        "https://example.test/fidelity",
        "[⭐4.0 ⚖️ 其他] 示例药企甲的授权协议生效",
        "示例药企甲的授权协议生效",
        4.0,
        "其他",
        "来源未显示明确投资催化",
        fidelity,  # summary written at persist
        int(time.time()),
    )
    rss_entry = _cached_feed_entry(row, observation=True)
    assert rss_entry.ai_summary == fidelity

    webhook_meta = {
        "score": 4.0,
        "score_path": "llm_safe_neutral_grounding",
        "safe_neutral_reason": "facts",
        "raw_score": 8.5,
        "score_fidelity": fidelity,
    }
    assert webhook_meta["score_fidelity"] == body_note == rss_entry.ai_summary


def test_filtered_persist_writes_fidelity_summary_and_raw_score(tmp_path, monkeypatch):
    from db import database as database_module
    from core import processor
    from core.processor import _EntryContext, _EntryScore, _commit_filtered_entry

    monkeypatch.setattr(database_module, "DB_PATH", str(tmp_path / "fidelity.db"))
    database_module.init_db()

    now = int(time.time())
    entry = FeedEntry("示例药企甲的授权协议生效", "https://example.test/fidelity-persist")
    # FeedEntry is slotted; received_at is optional on process_entry wrappers.
    class _Entry:
        def __init__(self, base):
            self.title = base.title
            self.link = base.link
            self.ai_summary = base.ai_summary
            self._raw_title = base._raw_title
            self.scoring_meta = {}
            self.received_at = now
    entry = _Entry(entry)
    ctx = _EntryContext(
        cfg={
            "cache_rejected_entries": True,
            "scoring_strategy_version": "fidelity-test",
            "threshold": {"pass": 7.0},
        },
        feed_url="https://feeds.example.test/news",
        raw_title="示例药企甲的授权协议生效",
        source_summary="",
        pass_threshold=7.0,
        strategy_version="fidelity-test",
        prompt_name="default",
        entry=entry,
    )
    result = _EntryScore(
        score=4.0,
        tag="其他",
        logic="来源未显示明确投资催化",
        sentiment="⚖️",
        score_path="llm_safe_neutral_grounding",
        neutral_reason="facts",
        selected_model="local_safe_neutral",
        raw_score=8.5,
        original_model_score=8.5,
        score_confidence=0.0,
    )
    meta = {
        "score_path": result.score_path,
        "prompt_key": "default",
        "model_name": result.selected_model,
        "latency_ms": 1,
        "error_type": "",
        "safe_neutral_reason": "facts",
        "source_tier": "",
        "strategy_version": "fidelity-test",
        "stage1_score": 4.0,
        "stage1_model": "local_safe_neutral",
        "stage2_score": None,
        "stage2_model": "",
        "score_confidence": 0.0,
        "review_reason": "",
        "direction": "中性",
        "score_explanation": build_score_explanation(
            raw_score=8.5,
            score=4.0,
            score_path="llm_safe_neutral_grounding",
            score_threshold=7.0,
        ),
    }
    snapshot = {
        "link": entry.link,
        "event_key": entry.link,
        "feed_url": ctx.feed_url,
        "raw_title": ctx.raw_title,
        "event_type": "其他",
        "logic": result.logic,
        "score": 4.0,
        "score_path": result.score_path,
        "direction": "中性",
        "score_confidence": 0.0,
        "strategy_version": "fidelity-test",
        "mapping_version": "asset-map:fidelity",
        "available_at": now,
        "scored_at": now,
        "aggregation_threshold": 1.0,
        "selected": False,
        "is_similarity_copy": False,
        **meta["score_explanation"],
    }
    monkeypatch.setattr(processor, "_bind_entry_persisted_identity", lambda *a, **k: None)
    monkeypatch.setattr(processor, "_set_scoring_meta", lambda *a, **k: None)
    _commit_filtered_entry(ctx, result, meta, now, snapshot)

    with database_module.get_connection() as conn:
        row = conn.execute(
            "SELECT score, raw_score, score_path, safe_neutral_reason, summary "
            "FROM news_cache WHERE link = ?",
            (entry.link,),
        ).fetchone()
    assert row is not None
    assert row["score"] == 4.0
    assert row["raw_score"] == 8.5
    assert row["score_path"] == "llm_safe_neutral_grounding"
    assert row["safe_neutral_reason"] == "facts"
    assert "模型原始分 8.5" in row["summary"]
    assert "最终分 4.0" in row["summary"]
    assert "事实表述" in row["summary"]


def test_contract_tag_joiners_normalize_without_loosening_taxonomy():
    """AI+网安 becomes AI网安; foreign punctuation and overlong tags still fail."""
    from core.scorer import Scorer

    ok, reason = Scorer._parse_score_result_with_detail(
        '{"score":8.0,"tag":"AI+网安","logic":"来源显示相关催化事件成立","sentiment":"看多"}'
    )
    assert reason == ""
    assert ok[1] == "AI网安"

    slash, slash_reason = Scorer._parse_score_result_with_detail(
        '{"score":7.5,"tag":"AI/半导体","logic":"来源显示相关催化事件成立","sentiment":"中性"}'
    )
    assert slash_reason == ""
    assert slash[1] == "AI半导体"

    bad, bad_reason = Scorer._parse_score_result_with_detail(
        '{"score":8.0,"tag":"AI@网安","logic":"来源显示相关催化事件成立","sentiment":"看多"}'
    )
    assert bad_reason == "invalid_tag"
    assert bad[0] < 0

    overlong, overlong_reason = Scorer._parse_score_result_with_detail(
        '{"score":8.0,"tag":"ABCDEFGHIJ+K","logic":"来源显示相关催化事件成立","sentiment":"看多"}'
    )
    assert overlong_reason == "invalid_tag"


def test_market_facts_exclude_product_codes_but_still_reject_invented_amounts():
    """X4567/Y-321 are not market facts; invented 54321卡 still fails grounding."""
    from core.scorer import (
        _numeric_fact_occurrences,
        _score_grounding_verdict,
    )

    title = "甲厂：示例GPU X4567计划为样例智算集群实现12345卡交付"
    facts = [fact for fact, _start, _end in _numeric_fact_occurrences(title)]
    assert ("arabic", "4567", "") not in facts
    assert ("arabic", "12345", "卡") in facts
    assert _numeric_fact_occurrences("Y-321被攻破") == []

    grounded_logic = (
        "甲厂示例GPU X4567计划为样例智算集群实现12345卡交付"
    )
    assert _score_grounding_verdict(
        (8.5, "AI算力", grounded_logic, "📈"), title, ""
    ) == ("", "")

    invented = _score_grounding_verdict(
        (8.5, "AI算力", "实现54321卡交付", "📈"), title, ""
    )
    assert invented == ("ungrounded_score_facts", "numeric_fact_failure")

    # Relaxing fact checks would accept a wrong amount with matching unit text.
    wrong_amount = _score_grounding_verdict(
        (8.5, "AI算力", "甲厂实现54321卡交付", "📈"), title, ""
    )
    assert wrong_amount[0] == "ungrounded_score_facts"


def test_slice1_outlet_consistency_still_shares_fidelity_text():
    """Slice-2 must not drift body/RSS/webhook fidelity copy apart."""
    from services.score_fidelity import format_score_fidelity_plain, score_fidelity_view

    view = score_fidelity_view(
        score=4.0,
        score_path="llm_safe_neutral_grounding",
        safe_neutral_reason="facts",
        raw_score=8.5,
    )
    plain = format_score_fidelity_plain(view)
    assert "模型原始分 8.5" in plain
    assert "最终分 4.0" in plain
    assert view["degrade_class"] == "grounding"

    contract = score_fidelity_view(
        score=4.0,
        score_path="llm_safe_neutral_contract",
        safe_neutral_reason="contract",
        raw_score=None,
    )
    assert contract["degrade_class"] == "contract"
    assert "输出格式或字段" in format_score_fidelity_plain(contract)
