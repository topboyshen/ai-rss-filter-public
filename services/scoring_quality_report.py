"""Scoring-quality evaluation report skeleton.

Three metric classes stay separate forever:
  1. backtest_calibration — how scores distribute / calibrate on frozen signals
  2. gold_human_agreement — human labels vs model predictions (requires finalized gold)
  3. investment_returns — settled market outcomes (T+n), never renamed as 准确率

This module does not call models, does not write production DBs, and does not
invent gold labels. Unlabeled candidate packs cannot produce gold metrics.
Cross-source similar share is reported separately and must never enlarge a
win-rate denominator.
"""

from __future__ import annotations

import math
from typing import Any, Iterable, Mapping

# Canonical class ids — never alias into each other.
METRIC_CLASSES = (
    "backtest_calibration",
    "gold_human_agreement",
    "investment_returns",
)

# Forbidden umbrella labels (Chinese + English) that would mix classes.
FORBIDDEN_UMBRELLA_LABELS = frozenset(
    {
        "准确率",
        "accuracy",
        "model_accuracy",
        "overall_accuracy",
        "综合准确率",
        "模型准确率",
    }
)

SCORE_BUCKETS = ("low", "mid", "high")  # 0–<5, 5–<7.5, 7.5–10; no hard 6.0 cut
EXPIRY_WINDOWS = ("t0_same_day", "t1", "t2", "unset")

# Sampling strata for a 200–500 blind gold plan (targets are planning quotas,
# independent of finalized label counts).
GOLD_PLAN_TARGET_MIN = 200
GOLD_PLAN_TARGET_MAX = 500
GOLD_STRATA_PLAN = {
    "routine": {"target_share": 0.45, "source": "validated_model_response"},
    "boundary": {
        "target_share": 0.30,
        "source": "validated_model_response",
        "notes": "safe-neutral / grounding / contract / insufficient_input / band edges",
    },
    "human_reject": {
        "target_share": 0.25,
        "source": "pre_model_upstream_snapshot",
        "notes": "blacklist/local_reject sampled separately; see docs/pre-model-recall.md",
    },
}


def wilson95(numerator: int, denominator: int) -> dict[str, Any]:
    """Binomial Wilson score interval; empty denominator → null interval."""
    if denominator <= 0:
        return {
            "numerator": int(numerator),
            "denominator": 0,
            "estimate": None,
            "wilson95": None,
        }
    n = int(numerator)
    d = int(denominator)
    if n < 0 or n > d:
        raise ValueError("wilson numerator out of range")
    estimate = n / d
    z = 1.959963984540054
    scale = 1 + z * z / d
    center = (estimate + z * z / (2 * d)) / scale
    radius = (
        z
        * math.sqrt(estimate * (1 - estimate) / d + z * z / (4 * d * d))
        / scale
    )
    return {
        "numerator": n,
        "denominator": d,
        "estimate": estimate,
        "wilson95": [max(0.0, center - radius), min(1.0, center + radius)],
    }


def score_bucket(score: Any) -> str:
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        return "invalid"
    if not math.isfinite(score):
        return "invalid"
    if score >= 7.5:
        return "high"
    if score >= 5:
        return "mid"
    if score >= 0:
        return "low"
    return "invalid"


def feed_group_from_url(feed_url: str) -> str:
    """Coarse feed_group for drill-downs. Design convention until config locks names.

    Not a production identity field. Unknown hosts → other.
    """
    url = (feed_url or "").lower()
    if "wallstreet" in url or "wscn" in url:
        return "wallstreet"
    if "cls.cn" in url or "cls/" in url or "财联社" in url:
        return "cls"
    if "jin10" in url or "金十" in url:
        return "jin10"
    if "eastmoney" in url or "东方财富" in url:
        return "eastmoney"
    if not url.strip():
        return "unknown"
    return "other"


def drilldown_key(
    *,
    score_path: str,
    feed_group: str,
    score_bucket_name: str,
    expiry_window: str,
) -> str:
    path = score_path or "unknown"
    group = feed_group or "unknown"
    bucket = score_bucket_name or "invalid"
    window = expiry_window if expiry_window in EXPIRY_WINDOWS else "unset"
    return f"{path}|{group}|{bucket}|{window}"


def _assert_metric_class(metric_class: str) -> None:
    if metric_class not in METRIC_CLASSES:
        raise ValueError(f"unknown metric class: {metric_class}")


def refuse_umbrella_label(label: str) -> None:
    """Call before attaching a human-facing metric name to a mixed or single class."""
    if (label or "").strip().lower() in {x.lower() for x in FORBIDDEN_UMBRELLA_LABELS}:
        raise ValueError(
            "refused: umbrella label mixes or misnames metric classes; "
            "use backtest_calibration / gold_human_agreement / investment_returns"
        )


def empty_class_section(metric_class: str) -> dict[str, Any]:
    _assert_metric_class(metric_class)
    return {
        "metric_class": metric_class,
        "status": "not_computed",
        "n": 0,
        "class_distribution": {},
        "rates": {},
        "drilldowns": {},
        "similar_share": None,
        "limitations": [],
        "not_accuracy": True,
    }


def build_report_skeleton(
    *,
    strategy_version: str,
    gold_pack: Mapping[str, Any] | None = None,
    backtest_rows: Iterable[Mapping[str, Any]] | None = None,
    investment_rows: Iterable[Mapping[str, Any]] | None = None,
    report_label: str | None = None,
) -> dict[str, Any]:
    """Assemble a typed report. Missing inputs stay not_computed — never fabricated.

    similar_share is attached only under backtest_calibration / investment_returns
    as a separate field; it is never folded into a win-rate numerator/denominator.
    """
    if report_label:
        refuse_umbrella_label(report_label)
    if not strategy_version:
        raise ValueError("strategy_version required")

    sections = {name: empty_class_section(name) for name in METRIC_CLASSES}

    if gold_pack is not None:
        sections["gold_human_agreement"] = _gold_section(gold_pack, strategy_version)

    if backtest_rows is not None:
        sections["backtest_calibration"] = _backtest_calibration_section(
            list(backtest_rows), strategy_version
        )

    if investment_rows is not None:
        sections["investment_returns"] = _investment_returns_section(
            list(investment_rows), strategy_version
        )

    return {
        "schema": "scoring-quality-report-v0",
        "strategy_version": strategy_version,
        "metric_classes": list(METRIC_CLASSES),
        "sections": sections,
        "gold_sampling_plan": {
            "target_min": GOLD_PLAN_TARGET_MIN,
            "target_max": GOLD_PLAN_TARGET_MAX,
            "strata": dict(GOLD_STRATA_PLAN),
            "human_labels_required": True,
            "labeled_count": sections["gold_human_agreement"]["n"],
        },
        "forbidden_umbrella_labels": sorted(FORBIDDEN_UMBRELLA_LABELS),
        "rules": [
            "never call any single class 准确率 / accuracy",
            "never mix the three sections into one headline rate",
            "never use cross-source similar rows to enlarge win rate",
            "never treat unlabeled gold candidates as gold metrics",
            "no hard pass/fail cut at score 6.0 in calibration reports",
        ],
    }


def _require_finalized_gold(pack: Mapping[str, Any]) -> None:
    manifest = pack.get("manifest") or {}
    if (
        manifest.get("unlabeled") is not False
        or manifest.get("status") != "finalized"
        or manifest.get("ready_for_metrics") is not True
    ):
        raise ValueError("gold set is unlabeled or unfinalized; metrics forbidden")
    items = pack.get("items") or []
    if not (GOLD_PLAN_TARGET_MIN <= len(items) <= GOLD_PLAN_TARGET_MAX):
        raise ValueError("Gold requires 200–500 finalized labeled items")
    for item in items:
        labels = item.get("labels") or {}
        if any(labels.get(field) is None for field in labels) or not labels:
            raise ValueError("gold item missing human labels")


def _gold_section(pack: Mapping[str, Any], strategy_version: str) -> dict[str, Any]:
    _require_finalized_gold(pack)
    items = list(pack["items"])
    if any(item.get("strategy_version") != strategy_version for item in items):
        raise ValueError("cannot pool strategy versions in gold metrics")
    # Skeleton: distribution + placeholder agreement rate only when labels exist.
    bands = {}
    for item in items:
        band = (item.get("labels") or {}).get("score_band") or "unknown"
        bands[band] = bands.get(band, 0) + 1
    high_pred = [
        item
        for item in items
        if score_bucket((item.get("prediction") or {}).get("score")) == "high"
    ]
    high_agree = sum(
        1
        for item in high_pred
        if (item.get("labels") or {}).get("score_band") == "high"
    )
    return {
        "metric_class": "gold_human_agreement",
        "status": "skeleton_ok",
        "n": len(items),
        "class_distribution": bands,
        "rates": {
            "high_band_agreement": wilson95(high_agree, len(high_pred)),
        },
        "drilldowns": {},
        "similar_share": None,
        "limitations": [
            "descriptive human agreement only; not investment returns",
            "quota sample; Wilson intervals are conditional descriptions",
        ],
        "not_accuracy": True,
        "not_investment_accuracy": True,
    }


def _row_is_similar(row: Mapping[str, Any]) -> bool:
    value = row.get("is_similarity_copy")
    return bool(value) and value != 0


def _backtest_calibration_section(
    rows: list[Mapping[str, Any]], strategy_version: str
) -> dict[str, Any]:
    """Calibration = score/path/bucket distributions on non-similar base rows.

    Does not compute market win rates. similar_share is separate.
    """
    scoped = [
        row
        for row in rows
        if (row.get("strategy_version") or "") == strategy_version
        or strategy_version == "*"
    ]
    if strategy_version != "*" and not scoped and rows:
        # Explicit empty rather than silently pooling other contracts.
        scoped = []
    non_similar = [row for row in scoped if not _row_is_similar(row)]
    similar = [row for row in scoped if _row_is_similar(row)]
    bucket_counts: dict[str, int] = {}
    path_counts: dict[str, int] = {}
    drill: dict[str, int] = {}
    for row in non_similar:
        bucket = score_bucket(row.get("score"))
        bucket_counts[bucket] = bucket_counts.get(bucket, 0) + 1
        path = str(row.get("score_path") or "unknown")
        path_counts[path] = path_counts.get(path, 0) + 1
        key = drilldown_key(
            score_path=path,
            feed_group=str(
                row.get("feed_group")
                or feed_group_from_url(str(row.get("feed_url") or ""))
            ),
            score_bucket_name=bucket,
            expiry_window=str(row.get("expiry_window") or "unset"),
        )
        drill[key] = drill.get(key, 0) + 1
    tradable_or_pass = [
        row
        for row in scoped
        if row.get("selected") in (1, True)
        or score_bucket(row.get("score")) in {"mid", "high"}
    ]
    similar_among = sum(1 for row in tradable_or_pass if _row_is_similar(row))
    return {
        "metric_class": "backtest_calibration",
        "status": "skeleton_ok" if scoped else "not_computed",
        "n": len(non_similar),
        "class_distribution": {
            "score_bucket": bucket_counts,
            "score_path": path_counts,
        },
        "rates": {},  # calibration curves filled by a later implementation
        "drilldowns": {
            "score_path_x_feed_group_x_bucket_x_expiry": drill,
        },
        "similar_share": wilson95(similar_among, len(tradable_or_pass)),
        "similar_excluded_from_calibration_n": len(similar),
        "limitations": [
            "distribution/calibration only; not human agreement; not returns",
            "no hard cut at 6.0",
            "similar_share is separate and must not enlarge win rate",
        ],
        "not_accuracy": True,
    }


def _investment_returns_section(
    rows: list[Mapping[str, Any]], strategy_version: str
) -> dict[str, Any]:
    """Settled return metrics. Similar copies never enter the win-rate denominator."""
    scoped = [
        row
        for row in rows
        if (row.get("strategy_version") or "") == strategy_version
        or strategy_version == "*"
    ]
    eligible = [
        row
        for row in scoped
        if not _row_is_similar(row) and row.get("settlement_ready") is True
    ]
    hits = sum(1 for row in eligible if row.get("direction_hit") is True)
    similar_pass = [
        row
        for row in scoped
        if row.get("selected") in (1, True) or row.get("passed") in (1, True)
    ]
    similar_n = sum(1 for row in similar_pass if _row_is_similar(row))
    # Guard: if caller accidentally included similars in win tally fields, refuse.
    if any(_row_is_similar(row) and row.get("count_in_win_rate") is True for row in scoped):
        raise ValueError(
            "refused: similar/cross-source rows cannot count_in_win_rate"
        )
    return {
        "metric_class": "investment_returns",
        "status": "skeleton_ok" if scoped else "not_computed",
        "n": len(eligible),
        "class_distribution": {
            "expiry_window": _count_by(eligible, "expiry_window"),
        },
        "rates": {
            "direction_hit_rate": wilson95(hits, len(eligible)),
        },
        "drilldowns": {},
        "similar_share": wilson95(similar_n, len(similar_pass)),
        "limitations": [
            "market settlement metric; not gold human agreement",
            "similar copies excluded from win-rate denominator",
        ],
        "not_accuracy": True,
        "not_gold_agreement": True,
    }


def _count_by(rows: list[Mapping[str, Any]], field: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for row in rows:
        key = str(row.get(field) or "unset")
        out[key] = out.get(key, 0) + 1
    return out


def assert_sections_separated(report: Mapping[str, Any]) -> None:
    """Hard guard used by tests and callers before publishing a report."""
    sections = report.get("sections") or {}
    if set(sections) != set(METRIC_CLASSES):
        raise ValueError("report must contain exactly the three metric classes")
    for name, section in sections.items():
        if section.get("metric_class") != name:
            raise ValueError("metric_class field mismatch")
        if section.get("not_accuracy") is not True:
            raise ValueError("each section must declare not_accuracy")
        if name == "gold_human_agreement" and section.get("status") not in {
            "not_computed",
            "skeleton_ok",
        }:
            # gold may only be computed from finalized packs (enforced earlier)
            pass
    # No top-level mixed rate
    for banned in FORBIDDEN_UMBRELLA_LABELS:
        if banned in report:
            raise ValueError(f"refused mixed umbrella field: {banned}")
