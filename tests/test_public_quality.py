import json
import os
import time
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
            "t1_direction_win_rate": 58.3, "t1_direction_samples": 12,
            "top_themes": [{"theme": "储能", "count": 4}],
        }],
        "theme_win_rates": {"储能": {"count": 8, "t1_win_rate": 60.0, "asset_symbols": ["300750"]}},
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
    assert payload["overview"]["final_paths"] == {"llm": 3, "stage2": 1, "fallback_local": 1, "fixed_safe_neutral": 2}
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
