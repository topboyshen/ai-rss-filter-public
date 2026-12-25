import json
import os
import time
from copy import deepcopy
from datetime import datetime, timezone

import pytest

from services import dashboard_snapshots as ds
from services import public_quality as pq


def _now_iso(ts=None):
    return datetime.fromtimestamp(time.time() if ts is None else ts, timezone.utc).isoformat().replace("+00:00", "Z")


def _result():
    return {
        "mode": "realized_market_direction",
        "validation_mode": "historical_association",
        "label": "历史关联验证（毛收益，非交易策略）",
        "history_status": "ready",
        "data_source": "signal_snapshots",
        "note": "历史关联说明",
        "days": 90,
        "requested_days": 90,
        "actual_start_date": "2026-09-24",
        "actual_end_date": "2026-12-20",
        "actual_window_days": 88,
        "strategy_version": "score-v1",
        "mapping_version": "map-v1",
        "selection_policy": "stored_aggregation_threshold",
        "min_score": None,
        "deduped_samples": 42,
        "raw_samples": 50,
        "invalid_samples": 2,
        "unique_signal_days": 18,
        "proxy_coverage": 85.7,
        "mapping_coverage": 85.7,
        "min_statistical_samples": 30,
        "min_independent_result_days": 30,
        "cohort_history": {"current_scored_signals": 42, "current_selected_signals": 12},
        "optimization": {"stage": "insufficient", "stage_label": "调参样本待积累", "recommendation": "保持现行", "auto_apply": False},
        "control_cohort": {"status": "collecting", "ready_for_tuning": False},
        "eligibility_funnel": {"signals": {"selected": 12}, "pairs": {"formal": 10}},
        "buckets": [{
            "bucket": "8.0-8.9", "samples": 12, "avg_score": 8.4,
            "mapping_coverage": 83.3, "direction_win_rate": 55.0,
            "direction_samples": 12, "direction_unique_days": 8,
            "direction_sample_sufficient": False,
            "t1_direction_win_rate": 58.3, "t1_direction_samples": 12,
            "t1_direction_unique_days": 8, "t1_direction_sample_sufficient": False,
            "t1_avg_signal_return_pct": 1.234, "t1_signal_return_samples": 12,
            "t1_signal_return_unique_days": 8,
            "t1_signal_return_sample_sufficient": False,
            "theme_follow_rate": 50.0, "theme_follow_samples": 12,
            "theme_follow_unique_days": 8, "theme_follow_sample_sufficient": False,
            "top_themes": [{"theme": "储能", "count": 4}],
        }],
        "theme_win_rates": {"储能": {
            "count": 8, "t1_win_rate": 60.0, "t1_samples": 8,
            "t1_unique_days": 6, "t1_sample_sufficient": False,
            "t1_avg_signal_return_pct": 0.5, "t1_signal_return_samples": 8,
            "t1_signal_return_unique_days": 6,
            "t1_signal_return_sample_sufficient": False,
            "asset_symbols": ["300750"],
        }},
        "model_version": "private-model-name",
        "article_id": "private-article-id",
        "raw_url": "https://private.invalid/secret",
        "error_detail": "private stack detail",
        "audited_compatibility": {"bridge_preview": {"source_contracts": [{"path": "/private/x"}]}},
        "generated_at": int(time.time()),
    }


def _mapping():
    return {
        "enabled": True,
        "status": "collecting",
        "status_label": "数据积累中",
        "reason": "",
        "days": 90,
        "strategy_version": "score-v1",
        "mapping_version": "map-v1",
        "selected_signals": 12,
        "formal_pairs": 10,
        "directional_pairs": 9,
        "evidence_coverage": 77.8,
        "formal_mapping_coverage": 83.3,
        "unique_events": 8,
        "unique_securities": 7,
        "relation_rows": [{"label": "direct", "pairs": 4, "directional_pairs": 4, "evidence_backed_pairs": 3}],
        "horizons": [{"horizon": "T+1", "due_pairs": 10, "complete_pairs": 6, "directional_complete_pairs": 5, "publishable": False}],
        "optimization": {"stage": "insufficient", "stage_label": "样本不足", "recommendation": "保持现行"},
        "eligibility_funnel": {"signals": {"selected": 12}, "pairs": {"formal": 10}},
        "historical_contracts": [{"strategy_version": "score-v0", "mapping_version": "map-v0", "selected_signals": 20}],
        "data_complete": True,
        "min_mapping_samples": 200,
        "min_independent_events": 20,
        "min_independent_result_days": 30,
        "min_securities": 30,
        "article_title": "private title",
        "raw_error": "private error",
    }


def _overview():
    return {
        "available": True, "hours": 24, "strategy_version": "score-v1",
        "observed_at": "2026-12-23T00:00:00+00:00",
        "transport_attempts": 10, "transport_succeeded": 8, "transport_failed": 2,
        "validation_attempts": 7,
        "final_paths": {"llm": 3, "stage2": 1, "fallback_local": 1, "fixed_safe_neutral": 2, "not_allowed": 9},
    }


def test_projection_is_strict_whitelist_and_keeps_missing_values():
    payload = pq.build_public_quality_payload(_result(), _mapping(), _overview())
    encoded = json.dumps(payload, ensure_ascii=False)
    assert "private-model-name" not in encoded
    assert "private-article-id" not in encoded
    assert "private.invalid" not in encoded
    assert "private stack" not in encoded
    assert "/private/x" not in encoded
    assert "private title" not in encoded
    assert "private error" not in encoded
    assert payload["overview"]["final_paths"] == {
        "llm": 3, "stage2": 1, "fixed_safe_neutral": 2,
        "fallback_local": 1, "unknown_path": 9,
    }
    assert sum(payload["overview"]["final_paths"].values()) == 16
    assert payload["overview"]["transport_failed"] == 2
    # missing overview fields remain null / section unavailable, never fabricated
    missing = pq.build_public_quality_payload(_result(), _mapping(), {"available": True, "hours": 24, "strategy_version": "other"})
    assert missing["overview"]["available"] is False
    assert missing["overview"]["transport_attempts"] is None
    assert payload["explanation_quality"]["status"] == "not_evaluated"
    assert payload["score_backtest"]["deduped_samples"] == 42
    assert payload["mapping_validation"]["selected_signals"] == 12
    assert "article_title" not in payload["mapping_validation"]
    assert "raw_error" not in payload["mapping_validation"]


def _env(monkeypatch):
    monkeypatch.setenv("AI_FILTER_ROLE", "worker")
    monkeypatch.setenv("AI_FILTER_VERSION", "test-release")
    monkeypatch.setenv("AI_FILTER_REVISION", "rev-1")
    monkeypatch.setenv("AI_FILTER_DASHBOARD_SNAPSHOT_MAX_AGE_SECONDS", "100")


def test_roundtrip_stale_wrong_release_and_corruption(tmp_path, monkeypatch):
    _env(monkeypatch)
    directory = tmp_path / "quality"
    payload = pq.build_public_quality_payload(_result(), _mapping(), _overview())
    generated = _now_iso()
    envelope = pq.write_public_quality_snapshot(
        payload, strategy_version="score-v1", mapping_version="map-v1",
        generated_at=generated, published_at=generated, directory=directory,
    )
    assert envelope["schema"] == 1
    assert os.stat(directory).st_mode & 0o777 == 0o700
    assert os.stat(directory / pq.PUBLIC_QUALITY_FILENAME).st_mode & 0o777 == 0o600
    ok = pq.read_public_quality(directory=directory, expected_release_version="test-release", expected_revision="rev-1", now=time.time())
    assert ok["status"] == 200 and ok["body"]["state"] == "ready"
    assert ok["body"]["score_backtest"]["deduped_samples"] == 42
    stale = pq.read_public_quality(directory=directory, expected_release_version="test-release", expected_revision="rev-1", now=time.time() + 200)
    assert stale["status"] == 200 and stale["body"]["state"] == "stale"
    wrong_rel = pq.read_public_quality(directory=directory, expected_release_version="other", expected_revision="rev-1")
    assert wrong_rel["status"] == 503 and wrong_rel["error"] == "model_quality_unavailable"
    wrong_rev = pq.read_public_quality(directory=directory, expected_release_version="test-release", expected_revision="rev-2")
    assert wrong_rev["status"] == 503
    target = directory / pq.PUBLIC_QUALITY_FILENAME
    raw = target.read_bytes()
    target.write_bytes(raw.replace(b'"deduped_samples":42', b'"deduped_samples":43', 1))
    corrupt = pq.read_public_quality(directory=directory, expected_release_version="test-release", expected_revision="rev-1")
    assert corrupt["status"] == 503
    target.unlink()
    missing = pq.read_public_quality(directory=directory, expected_release_version="test-release", expected_revision="rev-1")
    assert missing["status"] == 503


def test_invalidation_marker_blocks_and_restores(tmp_path, monkeypatch):
    _env(monkeypatch)
    directory = tmp_path / "quality"
    generated = _now_iso()
    pq.write_public_quality_snapshot(
        pq.build_public_quality_payload(_result(), _mapping(), _overview()),
        strategy_version="score-v1", mapping_version="map-v1",
        generated_at=generated, published_at=generated, directory=directory,
    )
    snapshots = tmp_path / "snapshots"
    monkeypatch.setenv("AI_FILTER_PUBLIC_QUALITY_DIR", str(directory))
    with ds.model_quality_feedback_invalidation(snapshot_dir=snapshots, db_path=tmp_path / "cache.db"):
        blocked = pq.read_public_quality(directory=directory, expected_release_version="test-release", expected_revision="rev-1")
        assert blocked["status"] == 503 and blocked["reason"] == "invalidated"
    restored = pq.read_public_quality(directory=directory, expected_release_version="test-release", expected_revision="rev-1")
    assert restored["status"] == 200
    with ds.model_quality_feedback_invalidation(snapshot_dir=snapshots, db_path=tmp_path / "cache.db") as receipt:
        receipt.keep_invalidated()
    kept = pq.read_public_quality(directory=directory, expected_release_version="test-release", expected_revision="rev-1")
    assert kept["status"] == 503 and kept["reason"] == "invalidated"


# ---- H3: public path classification reconciles every recognized path -------

from scoring_provenance import (  # noqa: E402
    PUBLIC_OVERVIEW_PATH_CATEGORY,
    RECOGNIZED_SCORE_PATHS,
    classify_public_overview_paths,
    mask_unqualified_quality_metrics,
    metric_sample_sufficient,
)
from services import model_quality_overview as overview  # noqa: E402


def _populated_paths():
    paths = {
        "llm": 11, "stage2": 4,
        "llm_safe_neutral_contract": 3, "llm_safe_neutral_grounding": 2,
        "llm_safe_neutral_initial": 1, "stage2_safe_neutral_contract": 1,
        "stage2_safe_neutral_grounding": 1, "stage2_safe_neutral_initial": 1,
        "insufficient_input": 5, "stage2_insufficient_input": 2,
        "local_reject": 6, "market_flash_rule": 3,
        "stage2_market_flash_rule": 1, "fast_pass": 2,
        "fallback_local": 1, "parse_error": 1, "quality_quarantine": 1,
        "radar": 1, "similarity": 2, "brand_new_private_path": 7,
    }
    return paths


def test_public_overview_paths_map_real_names_exclusively_and_count_unknown():
    assert set(PUBLIC_OVERVIEW_PATH_CATEGORY) == set(RECOGNIZED_SCORE_PATHS)
    raw = _populated_paths()
    mapped = classify_public_overview_paths(raw)
    assert sum(mapped.values()) == sum(raw.values())
    assert mapped["llm"] == 11 and mapped["stage2"] == 4
    assert mapped["fixed_safe_neutral"] == 9
    assert mapped["insufficient_input"] == 7
    assert mapped["local_reject"] == 6
    assert mapped["market_flash"] == 4
    assert mapped["fast_pass"] == 2
    assert mapped["unknown_path"] == 7
    assert "brand_new_private_path" not in mapped
    assert set(mapped) <= {
        "llm", "stage2", "fixed_safe_neutral", "insufficient_input",
        "local_reject", "market_flash", "fast_pass", "fallback_local",
        "parse_error", "quality_quarantine", "radar", "similarity",
        "unknown_path",
    }


def test_overview_public_json_and_rendered_page_preserve_totals(monkeypatch):
    raw = _populated_paths()
    snapshot = {
        "available": True, "hours": 24, "strategy_version": "score-v1",
        "transport": [], "validation": [], "final_paths": raw,
        "observed_at": "2026-12-23T00:00:00+00:00",
    }
    monkeypatch.setattr(overview, "process_role", lambda: "worker")
    monkeypatch.setattr(overview, "score_quality_snapshot", lambda *_a: snapshot)
    collected = overview.collect_processing_overview("score-v1")
    assert sum(collected["final_paths"].values()) == sum(raw.values()) == 56
    assert "brand_new_private_path" not in json.dumps(collected)
    payload = pq.build_public_quality_payload(_result(), _mapping(), collected)
    assert payload["overview"]["final_paths"] == collected["final_paths"]
    assert sum(payload["overview"]["final_paths"].values()) == 56
    html = overview.render_quality_overview({
        "strategy_version": "score-v1",
        "mapping_version": "map-v1",
        "cohort_history": {
            "current_version": "score-v1", "current_mapping_version": "map-v1",
            "current_scored_signals": 1, "current_selected_signals": 0,
        },
        "_processing_overview": collected,
    })
    assert "基础评分记录 56 条" in html
    assert "未知路径 7" in html
    assert "二阶段模型结果 4" in html
    assert "保守中性 9" in html
    assert "信息不足（0分）7" in html
    assert "本地拒绝规则 6" in html
    assert "行情快讯规则 4" in html
    assert "brand_new_private_path" not in html


# ---- H4: per-metric eligibility hides insufficient values ------------------

def _quality_bucket(*, direction_samples, direction_days, direction_flag,
                    return_samples, return_days, return_flag,
                    theme_samples, theme_days, theme_flag,
                    value=97.5, fill_flag=True):
    row = {
        "bucket": "9.0+", "samples": 30, "avg_score": 9.2,
        "direction_win_rate": value, "direction_samples": direction_samples,
        "direction_unique_days": direction_days,
        "direction_win_rate_ci95": {"lower": 1.0, "upper": 2.0},
        "asset_t1_direction_win_rate": value,
        "asset_t1_direction_samples": direction_samples,
        "asset_t1_direction_unique_days": direction_days,
        "asset_t1_direction_win_rate_ci95": {"lower": 1.0, "upper": 2.0},
        "t1_avg_signal_return_pct": value,
        "t1_signal_return_samples": return_samples,
        "t1_signal_return_unique_days": return_days,
        "t1_avg_excess_return_pct": value,
        "t1_excess_return_samples": return_samples,
        "t1_excess_return_unique_days": return_days,
        "theme_follow_rate": value,
        "theme_follow_samples": theme_samples,
        "theme_follow_unique_days": theme_days,
    }
    if fill_flag:
        row.update({
            "direction_sample_sufficient": direction_flag,
            "asset_t1_direction_sample_sufficient": direction_flag,
            "t1_signal_return_sample_sufficient": return_flag,
            "t1_excess_return_sample_sufficient": return_flag,
            "theme_follow_sample_sufficient": theme_flag,
        })
    return row


@pytest.mark.parametrize("samples,days,flag,visible", [
    (1, 1, False, False),
    (1, 1, True, False),  # explicit flag conflicts with insufficient counts
    (30, 29, False, False),
    (30, 30, True, True),
    (30, 30, False, False),
    (29, 30, False, False),
])
def test_public_quality_hides_ineligible_metric_values_and_keeps_counts(
    samples, days, flag, visible,
):
    result = _result()
    result["buckets"] = [_quality_bucket(
        direction_samples=samples, direction_days=days, direction_flag=flag,
        return_samples=samples, return_days=days, return_flag=flag,
        theme_samples=samples, theme_days=days, theme_flag=flag,
    )]
    result["theme_win_rates"] = {"储能": {
        "count": 8, "t1_win_rate": 97.5, "t1_samples": samples,
        "t1_unique_days": days, "t1_sample_sufficient": flag,
        "t1_avg_signal_return_pct": 97.5,
        "t1_signal_return_samples": samples,
        "t1_signal_return_unique_days": days,
        "t1_signal_return_sample_sufficient": flag,
    }}
    payload = pq.build_public_quality_payload(result, _mapping(), _overview())
    bucket = payload["score_backtest"]["buckets"][0]
    theme = payload["score_backtest"]["theme_win_rates"]["储能"]
    expected = 97.5 if visible else None
    assert bucket["direction_win_rate"] == expected
    assert bucket["asset_t1_direction_win_rate"] == expected
    assert bucket["t1_avg_signal_return_pct"] == expected
    assert bucket["t1_avg_excess_return_pct"] == expected
    assert bucket["theme_follow_rate"] == expected
    assert theme["t1_win_rate"] == expected
    assert theme["t1_avg_signal_return_pct"] == expected
    assert bucket["direction_samples"] == samples
    assert bucket["direction_unique_days"] == days
    assert bucket["asset_t1_direction_samples"] == samples
    assert bucket["asset_t1_direction_unique_days"] == days
    assert bucket["t1_signal_return_samples"] == samples
    assert bucket["t1_signal_return_unique_days"] == days
    assert bucket["theme_follow_samples"] == samples
    assert bucket["theme_follow_unique_days"] == days
    assert bucket["t1_signal_return_sample_sufficient"] is flag
    assert bucket["asset_t1_direction_sample_sufficient"] is flag
    assert bucket["theme_follow_sample_sufficient"] is flag
    assert theme["t1_signal_return_samples"] == samples
    assert theme["t1_signal_return_unique_days"] == days


def test_public_quality_missing_eligibility_fails_closed():
    result = _result()
    result["buckets"] = [_quality_bucket(
        direction_samples=30, direction_days=30, direction_flag=True,
        return_samples=30, return_days=30, return_flag=True,
        theme_samples=30, theme_days=30, theme_flag=True,
        fill_flag=False,
    )]
    result["theme_win_rates"] = {"储能": {
        "count": 8, "t1_win_rate": 97.5, "t1_samples": 30,
        "t1_unique_days": 30, "t1_avg_signal_return_pct": 97.5,
        "t1_signal_return_samples": 30, "t1_signal_return_unique_days": 30,
    }}
    payload = pq.build_public_quality_payload(result, _mapping(), _overview())
    bucket = payload["score_backtest"]["buckets"][0]
    theme = payload["score_backtest"]["theme_win_rates"]["储能"]
    assert bucket["direction_win_rate"] is None
    assert bucket["asset_t1_direction_win_rate"] is None
    assert bucket["t1_avg_signal_return_pct"] is None
    assert bucket["theme_follow_rate"] is None
    assert theme["t1_win_rate"] is None
    assert theme["t1_avg_signal_return_pct"] is None
    assert bucket["direction_samples"] == bucket["t1_signal_return_samples"] == 30
    assert bucket["theme_follow_unique_days"] == 30


def test_public_quality_keeps_qualified_real_zero_values():
    result = _result()
    result["buckets"] = [_quality_bucket(
        direction_samples=30, direction_days=30, direction_flag=True,
        return_samples=30, return_days=30, return_flag=True,
        theme_samples=30, theme_days=30, theme_flag=True,
        value=0.0,
    )]
    result["theme_win_rates"] = {"储能": {
        "count": 8, "t1_win_rate": 0.0, "t1_samples": 30,
        "t1_unique_days": 30, "t1_sample_sufficient": True,
        "t1_avg_signal_return_pct": 0.0,
        "t1_signal_return_samples": 30,
        "t1_signal_return_unique_days": 30,
        "t1_signal_return_sample_sufficient": True,
    }}
    payload = pq.build_public_quality_payload(result, _mapping(), _overview())
    bucket = payload["score_backtest"]["buckets"][0]
    theme = payload["score_backtest"]["theme_win_rates"]["储能"]
    assert bucket["direction_win_rate"] == 0.0
    assert bucket["asset_t1_direction_win_rate"] == 0.0
    assert bucket["t1_avg_signal_return_pct"] == 0.0
    assert bucket["theme_follow_rate"] == 0.0
    assert theme["t1_win_rate"] == 0.0
    assert theme["t1_avg_signal_return_pct"] == 0.0


def test_metric_threshold_helper_requires_both_counts():
    assert metric_sample_sufficient(30, 30)
    assert not metric_sample_sufficient(30, 29)
    assert not metric_sample_sufficient(29, 30)
    assert not metric_sample_sufficient(1, 1)
    assert not metric_sample_sufficient(True, 30)
    masked = mask_unqualified_quality_metrics({
        "direction_win_rate": 98.0, "direction_samples": 30,
        "direction_unique_days": 24, "direction_sample_sufficient": False,
        "direction_win_rate_ci95": {"lower": 1, "upper": 2},
    })
    assert masked["direction_win_rate"] is None
    assert masked["direction_win_rate_ci95"] is None
    assert masked["direction_samples"] == 30
    assert masked["direction_unique_days"] == 24


def test_ledger_public_payload_and_totals_reconcile_without_selection_drift(
    isolate_ai_filter_db, monkeypatch,
):
    from db import database
    from db.score_quality import read_score_quality

    database.init_db()
    strategy = "classification:fixture"
    mapping = "map:fixture"
    now = int(time.time())
    samples = [
        ("u1", "llm", 1, 8.0),
        ("u2", "llm", 0, 4.0),
        ("u3", "stage2", 1, 7.5),
        ("u4", "llm_safe_neutral_contract", 0, 4.0),
        ("u5", "stage2_safe_neutral_grounding", 0, 4.0),
        ("u6", "insufficient_input", 0, 0.0),
        ("u7", "stage2_insufficient_input", 0, 0.0),
        ("u8", "local_reject", 0, 2.0),
        ("u9", "market_flash_rule", 0, 3.0),
        ("u10", "stage2_market_flash_rule", 0, 3.0),
        ("u11", "fast_pass", 0, 8.0),
        ("u12", "unmapped_internal_path", 0, 5.0),
    ]
    with database.get_connection() as conn:
        for index, (link, score_path, selected, score) in enumerate(samples):
            conn.execute(
                "INSERT INTO backtest_signals ("
                "signal_key, link, available_at, scored_at, recorded_at, score, "
                "direction, strategy_version, mapping_version, score_path, "
                "aggregation_threshold, selected, is_similarity_copy, signal_stage"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'base')",
                (
                    f"fixture-signal-{index}", link, now, now, now, score,
                    "中性", strategy, mapping, score_path, 6.0, selected,
                ),
            )
        conn.commit()
    with database.get_connection() as conn:
        before = [tuple(row) for row in conn.execute(
            "SELECT signal_key, link, selected, score_path, strategy_version "
            "FROM backtest_signals ORDER BY signal_key"
        )]

    raw = read_score_quality(24, strategy)
    assert sum(raw["final_paths"].values()) == 12
    assert raw["final_paths"]["stage2_insufficient_input"] == 1

    monkeypatch.setattr(overview, "process_role", lambda: "worker")
    collected = overview.collect_processing_overview(strategy)
    assert collected["available"] is True
    assert sum(collected["final_paths"].values()) == 12
    assert collected["final_paths"] == {
        "llm": 2, "stage2": 1, "fixed_safe_neutral": 2,
        "insufficient_input": 2, "local_reject": 1, "market_flash": 2,
        "fast_pass": 1, "unknown_path": 1,
    }
    payload = pq.build_public_quality_payload(
        {"strategy_version": strategy, "mapping_version": mapping},
        {"strategy_version": strategy, "mapping_version": mapping, "data_complete": True},
        collected,
    )
    assert payload["overview"]["final_paths"] == collected["final_paths"]
    encoded = json.dumps(payload)
    for internal in ("stage2_insufficient_input", "unmapped_internal_path",
                     "llm_safe_neutral_contract", "stage2_safe_neutral_grounding"):
        assert internal not in encoded
    html = overview.render_quality_overview({
        "strategy_version": strategy, "mapping_version": mapping,
        "_processing_overview": collected,
    })
    assert "基础评分记录 12 条" in html
    assert "信息不足（0分）2" in html and "未知路径 1" in html
    assert "unmapped_internal_path" not in html

    with database.get_connection() as conn:
        after = [tuple(row) for row in conn.execute(
            "SELECT signal_key, link, selected, score_path, strategy_version "
            "FROM backtest_signals ORDER BY signal_key"
        )]
        selected = [tuple(row) for row in conn.execute(
            "SELECT signal_key, link FROM backtest_signals "
            "WHERE selected = 1 ORDER BY signal_key"
        )]
    assert after == before
    assert selected == [("fixture-signal-0", "u1"), ("fixture-signal-2", "u3")]
    assert "quality-overview-total" not in html  # server HTML stays structural


def test_public_quality_rejects_bare_win_rate_aliases_and_keeps_prefixed_fields():
    for alias, value in (
        ("win_rate", 91.2),
        ("win_rate_ci95", {"lower": 20.7, "upper": 100.0}),
    ):
        result = _result()
        row = {
            "bucket": "9.0+", "samples": 1, "unique_days": 1,
            "sample_sufficient": True, alias: value,
            "t1_win_rate": 0.0, "t1_samples": 30, "t1_unique_days": 30,
            "t1_sample_sufficient": True,
            "clustered_t2_win_rate": 75.0, "clustered_t2_samples": 30,
            "clustered_t2_unique_days": 30, "clustered_t2_sample_sufficient": True,
            "asset_win_rate_ci95": {"lower": 0.0, "upper": 0.0},
            "asset_samples": 30, "asset_unique_days": 30,
            "asset_sample_sufficient": True,
        }
        result["buckets"] = [row]
        result["theme_win_rates"] = {"储能": dict(row)}
        payload = pq.build_public_quality_payload(result, _mapping(), _overview())
        bucket = payload["score_backtest"]["buckets"][0]
        theme = payload["score_backtest"]["theme_win_rates"]["储能"]
        assert alias not in bucket and alias not in theme
        assert bucket["samples"] == bucket["unique_days"] == 1
        assert bucket["sample_sufficient"] is True
        assert bucket["t1_win_rate"] == 0.0
        assert bucket["clustered_t2_win_rate"] == 75.0
        assert theme["t1_win_rate"] == 0.0
        assert theme["clustered_t2_win_rate"] == 75.0
        assert theme["asset_win_rate_ci95"] == {"lower": 0.0, "upper": 0.0}


def test_mask_quality_metrics_handles_aliases_conflicts_and_public_copy():
    from scoring_provenance import mask_public_quality_metrics, mask_unqualified_quality_metrics

    visible = mask_unqualified_quality_metrics({
        "sample_sufficient": True, "samples": 30, "unique_days": 30,
        "win_rate": 0.0, "win_rate_ci95": {"lower": 0.0, "upper": 0.0},
    })
    assert visible["win_rate"] == 0.0
    assert visible["win_rate_ci95"] == {"lower": 0.0, "upper": 0.0}

    cases = [
        {"win_rate": 91.2, "samples": 1, "unique_days": 1},
        {"win_rate": 91.2, "sample_sufficient": False, "samples": 30, "unique_days": 30},
        {"win_rate": 91.2, "sample_sufficient": True, "samples": 1, "unique_days": 1},
        {"win_rate": 91.2, "sample_sufficient": True, "samples": 30},
        {"win_rate_ci95": {"lower": 20.7, "upper": 100.0},
         "sample_sufficient": True, "samples": 30, "unique_days": 29},
        {"direction_win_rate": 98.0, "direction_sample_sufficient": True,
         "direction_samples": 30, "direction_unique_days": 29},
        {"theme_follow_rate": 88.0, "theme_follow_sample_sufficient": True,
         "theme_follow_samples": 30, "theme_follow_unique_days": 1},
        {"t1_avg_signal_return_pct": 1.2,
         "t1_signal_return_sample_sufficient": True,
         "t1_signal_return_samples": 1, "t1_signal_return_unique_days": 1},
    ]
    for row in cases:
        masked = mask_unqualified_quality_metrics(row)
        for key in row:
            if key in {
                "win_rate", "win_rate_ci95", "direction_win_rate",
                "theme_follow_rate", "t1_avg_signal_return_pct",
            }:
                assert masked[key] is None, key

    raw = {
        "buckets": [{
            "direction_win_rate": 98.0, "direction_samples": 30,
            "direction_unique_days": 29, "direction_sample_sufficient": True,
        }],
        "sample_sufficient": False, "samples": 1, "unique_days": 1,
        "win_rate": 91.2,
    }
    copied = mask_public_quality_metrics(raw)
    assert raw["buckets"][0]["direction_win_rate"] == 98.0
    assert raw["win_rate"] == 91.2
    assert copied["buckets"][0]["direction_win_rate"] is None
    assert copied["win_rate"] is None
    assert copied["buckets"][0]["direction_samples"] == 30
    assert copied is not raw and copied["buckets"][0] is not raw["buckets"][0]


def test_score_backtest_json_returns_masked_copy_and_preserves_cached_result(monkeypatch):
    import app as app_module
    import routes.security as security
    from services import model_quality_card

    with security._rate_limit_lock:
        security._rate_limit_store.clear()
    result = _result()
    result["buckets"] = [_quality_bucket(
        direction_samples=1, direction_days=1, direction_flag=True,
        return_samples=30, return_days=30, return_flag=True,
        theme_samples=30, theme_days=30, theme_flag=True,
        value=97.5,
    )]
    result["theme_win_rates"] = {"储能": {
        "count": 8, "t1_win_rate": 91.2, "t1_samples": 1,
        "t1_unique_days": 1, "t1_sample_sufficient": True,
        "t1_avg_signal_return_pct": 0.0,
        "t1_signal_return_samples": 30,
        "t1_signal_return_unique_days": 30,
        "t1_signal_return_sample_sufficient": True,
        "win_rate": 99.9, "win_rate_ci95": {"lower": 20.7, "upper": 100.0},
        "sample_sufficient": True, "samples": 1, "unique_days": 1,
    }}
    mapping = _mapping()
    before = deepcopy(result)
    public = pq.build_public_quality_payload(result, mapping, _overview())
    monkeypatch.setattr(model_quality_card, "load_research", lambda days, min_score: (result, mapping))

    response = app_module.app.test_client().get("/score-backtest?format=json")
    assert response.status_code == 200
    payload = response.get_json()
    bucket = payload["buckets"][0]
    theme = payload["theme_win_rates"]["储能"]
    public_bucket = public["score_backtest"]["buckets"][0]
    public_theme = public["score_backtest"]["theme_win_rates"]["储能"]

    assert bucket["direction_win_rate"] is None
    assert bucket["asset_t1_direction_win_rate"] is None
    assert bucket["direction_samples"] == 1
    assert bucket["direction_sample_sufficient"] is True
    assert bucket["t1_avg_signal_return_pct"] == 97.5
    assert theme["t1_win_rate"] is None
    assert theme["win_rate"] is None
    assert theme["win_rate_ci95"] is None
    assert theme["t1_avg_signal_return_pct"] == 0.0
    for key in ("direction_win_rate", "direction_samples", "direction_sample_sufficient",
                "t1_avg_signal_return_pct", "theme_follow_rate"):
        assert bucket[key] == public_bucket[key]
    for key in ("t1_win_rate", "t1_avg_signal_return_pct", "t1_samples", "t1_unique_days"):
        assert theme[key] == public_theme[key]
    assert result == before
    assert result["buckets"][0]["direction_win_rate"] == 97.5
    assert result["theme_win_rates"]["储能"]["t1_win_rate"] == 91.2
    assert result["theme_win_rates"]["储能"]["win_rate"] == 99.9


def test_integrated_selection_digest_and_threshold_are_versioned(monkeypatch):
    import importlib

    config = importlib.import_module("core.config")
    actual = config._strategy_code_digest()
    assert actual == "8e8e9c9c6e867f9d1df56a7957b1649f3b588474dbc8a9ec60baa84b2b19c369"
    assert config._strategy_code_fingerprint() == "8e8e9c9c6e86"
    assert config._strategy_fingerprint({"threshold": {"pass": 7}}) == "390c67b6ef0f"
    near = actual[:-1] + ("0" if actual[-1] != "0" else "1")
    monkeypatch.setattr(config, "_strategy_code_digest", lambda: near)
    assert config._strategy_code_fingerprint() == near[:12]
    assert config._strategy_code_fingerprint() != "23367c0cabf5"
