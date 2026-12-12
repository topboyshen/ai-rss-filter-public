"""Skeleton gates for scoring-quality reports. No production labels; synthetic only."""

from __future__ import annotations

import pytest

from services.scoring_quality_report import (
    FORBIDDEN_UMBRELLA_LABELS,
    GOLD_PLAN_TARGET_MAX,
    GOLD_PLAN_TARGET_MIN,
    METRIC_CLASSES,
    assert_sections_separated,
    build_report_skeleton,
    feed_group_from_url,
    refuse_umbrella_label,
    score_bucket,
    wilson95,
)


def test_metric_classes_are_exactly_three():
    assert METRIC_CLASSES == (
        "backtest_calibration",
        "gold_human_agreement",
        "investment_returns",
    )


@pytest.mark.parametrize("label", sorted(FORBIDDEN_UMBRELLA_LABELS))
def test_refuse_umbrella_accuracy_labels(label):
    with pytest.raises(ValueError, match="umbrella label"):
        refuse_umbrella_label(label)
    with pytest.raises(ValueError, match="umbrella label"):
        build_report_skeleton(strategy_version="contract-a", report_label=label)


def test_empty_report_keeps_classes_separate():
    report = build_report_skeleton(strategy_version="contract-a")
    assert_sections_separated(report)
    for name in METRIC_CLASSES:
        assert report["sections"][name]["status"] == "not_computed"
        assert report["sections"][name]["not_accuracy"] is True
    assert report["gold_sampling_plan"]["labeled_count"] == 0
    assert report["gold_sampling_plan"]["target_min"] == GOLD_PLAN_TARGET_MIN
    assert report["gold_sampling_plan"]["target_max"] == GOLD_PLAN_TARGET_MAX
    assert "human_reject" in report["gold_sampling_plan"]["strata"]


def test_unlabeled_gold_pack_cannot_produce_metrics():
    pack = {
        "manifest": {
            "unlabeled": True,
            "status": "candidates",
            "ready_for_metrics": False,
        },
        "items": [{"labels": {}, "strategy_version": "contract-a"}] * 200,
    }
    with pytest.raises(ValueError, match="unlabeled|unfinalized"):
        build_report_skeleton(strategy_version="contract-a", gold_pack=pack)


def test_hand_flipped_ready_flag_still_needs_real_labels():
    """Changing ready/unlabeled flags without human labels must not unlock metrics."""
    items = []
    for index in range(200):
        items.append(
            {
                "strategy_version": "contract-a",
                "labels": {},  # still blank
                "prediction": {"score": 8.0},
            }
        )
    pack = {
        "manifest": {
            "unlabeled": False,
            "status": "finalized",
            "ready_for_metrics": True,
        },
        "items": items,
    }
    with pytest.raises(ValueError, match="missing human labels"):
        build_report_skeleton(strategy_version="contract-a", gold_pack=pack)


def test_backtest_calibration_excludes_similar_from_n_but_reports_share():
    rows = [
        {
            "strategy_version": "contract-a",
            "score": 8.0,
            "score_path": "llm",
            "feed_url": "https://wallstreetcn.com/rss",
            "is_similarity_copy": 0,
            "selected": 1,
            "expiry_window": "t1",
        },
        {
            "strategy_version": "contract-a",
            "score": 8.0,
            "score_path": "similarity",
            "feed_url": "https://wallstreetcn.com/rss",
            "is_similarity_copy": 1,
            "selected": 1,
            "expiry_window": "t1",
        },
        {
            "strategy_version": "contract-a",
            "score": 3.0,
            "score_path": "llm_safe_neutral_grounding",
            "feed_url": "https://www.cls.cn/feed",
            "is_similarity_copy": 0,
            "selected": 0,
            "expiry_window": "unset",
        },
    ]
    report = build_report_skeleton(
        strategy_version="contract-a", backtest_rows=rows
    )
    section = report["sections"]["backtest_calibration"]
    assert section["n"] == 2  # similars excluded from calibration n
    assert section["similar_excluded_from_calibration_n"] == 1
    share = section["similar_share"]
    # tradable/pass-like: two selected (one similar) + mid/high non-selected none
    # selected rows = 2 → similar_share 1/2
    assert share["numerator"] == 1
    assert share["denominator"] == 2
    assert share["wilson95"] is not None
    drill = section["drilldowns"]["score_path_x_feed_group_x_bucket_x_expiry"]
    assert "llm|wallstreet|high|t1" in drill
    assert "llm_safe_neutral_grounding|cls|low|unset" in drill
    # similar row must not appear in calibration drill counts
    assert all("similarity|" not in key for key in drill)


def test_investment_refuses_similar_in_win_rate():
    rows = [
        {
            "strategy_version": "contract-a",
            "is_similarity_copy": 1,
            "selected": 1,
            "settlement_ready": True,
            "direction_hit": True,
            "count_in_win_rate": True,
        }
    ]
    with pytest.raises(ValueError, match="similar"):
        build_report_skeleton(strategy_version="contract-a", investment_rows=rows)


def test_investment_win_rate_excludes_similars_by_default():
    rows = [
        {
            "strategy_version": "contract-a",
            "is_similarity_copy": 0,
            "settlement_ready": True,
            "direction_hit": True,
            "selected": 1,
            "expiry_window": "t1",
        },
        {
            "strategy_version": "contract-a",
            "is_similarity_copy": 1,
            "settlement_ready": True,
            "direction_hit": True,
            "selected": 1,
            "expiry_window": "t1",
        },
    ]
    report = build_report_skeleton(
        strategy_version="contract-a", investment_rows=rows
    )
    section = report["sections"]["investment_returns"]
    assert section["n"] == 1
    assert section["rates"]["direction_hit_rate"]["denominator"] == 1
    assert section["rates"]["direction_hit_rate"]["numerator"] == 1
    assert section["similar_share"]["numerator"] == 1
    assert section["similar_share"]["denominator"] == 2


def test_score_bucket_has_no_hard_cut_at_six():
    assert score_bucket(5.9) == "mid"
    assert score_bucket(6.0) == "mid"
    assert score_bucket(7.4) == "mid"
    assert score_bucket(7.5) == "high"
    assert score_bucket(4.9) == "low"


def test_wilson_empty_and_feed_group_helpers():
    empty = wilson95(0, 0)
    assert empty["estimate"] is None and empty["wilson95"] is None
    full = wilson95(10, 10)
    assert full["estimate"] == 1.0
    assert full["wilson95"][0] > 0.5
    assert feed_group_from_url("https://wallstreetcn.com/live") == "wallstreet"
    assert feed_group_from_url("") == "unknown"


def test_sections_cannot_be_merged_into_one_accuracy_field():
    report = build_report_skeleton(strategy_version="contract-a")
    report_illegal = dict(report)
    report_illegal["准确率"] = 0.85
    with pytest.raises(ValueError, match="umbrella|mixed"):
        assert_sections_separated(report_illegal)
