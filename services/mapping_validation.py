"""Prospective validity audit for event-to-A-share equity mappings.

Only signal/mapping pairs captured by ``backtest_signal_securities`` and V5
endpoint-price outcomes are eligible.  Older outcomes remain useful in event
detail views, but are intentionally excluded because their real-equity mapping
set was not frozen at signal time.
"""

from __future__ import annotations

import math
import sqlite3
import statistics
import time
import uuid
from collections import defaultdict
from datetime import datetime, time as datetime_time
from typing import Any, Iterable

from db import database
from services.event_outcomes import (
    MARKET_BENCHMARK_SYMBOL,
    OUTCOME_DATA_VERSION_PREFIX,
    OUTCOME_HORIZON_DAYS,
    OUTCOME_METHOD_VERSION,
    _canonical_roots,
    _canonical_uuid,
    baseline_trade_date,
    direction_hit_for_return,
    horizon_trade_date,
    is_completed_close_price,
    is_current_outcome_contract,
    normalize_mapping_relation,
)
from services.backtest_policy import wilson_interval
from services.mapping_validation_html import (
    _render_mapping_contract_ledger as _render_mapping_contract_ledger,
    render_mapping_validation_compact_html,
    render_mapping_validation_html,
)
from services.mapping_validation_policy import (
    _MIN_MAPPING_SAMPLES,
    _MIN_INDEPENDENT_EVENTS,
    _MIN_INDEPENDENT_RESULT_DAYS,
    _MIN_SECURITIES,
    _mapping_optimization_state,
    _market_date,
)
from scoring_provenance import FORMAL_SIGNAL_SCORE_PATHS
from utils.beijing_time import BEIJING_TZ as _MARKET_TZ


_MARKET_CLOSE = datetime_time(15, 0)
_FORMAL_RELATIONS = ("direct", "upstream", "downstream", "ecosystem")
_ALL_RELATIONS = (*_FORMAL_RELATIONS, "concept")
_RELATION_LABELS = {
    "direct": "直接影响",
    "upstream": "上游",
    "downstream": "下游",
    "ecosystem": "生态关联",
    "concept": "概念候选（排除）",
}


def _chunks(values: list[str], size: int = 400) -> Iterable[list[str]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _direction_sign(value: object) -> int | None:
    direction = str(value or "").strip().casefold()
    if direction in {"看多", "bullish", "positive", "up"}:
        return 1
    if direction in {"看空", "bearish", "negative", "down"}:
        return -1
    return None


def _quote_symbol(exchange: object, ticker: object) -> str:
    prefix = {"SSE": "sh", "SZSE": "sz", "BSE": "bj"}.get(
        str(exchange or "").upper()
    )
    ticker_value = str(ticker or "")
    if prefix and len(ticker_value) == 6 and ticker_value.isdigit():
        return prefix + ticker_value
    return ""


def _market_close_timestamp(trade_date: str) -> int | None:
    try:
        day = datetime.strptime(str(trade_date), "%Y-%m-%d").date()
        return int(datetime.combine(day, _MARKET_CLOSE, tzinfo=_MARKET_TZ).timestamp())
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _revision_timestamp(revision: dict[str, Any]) -> int | None:
    try:
        source_ts = int(revision.get("source_ts") or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    return source_ts if source_ts > 0 else _market_close_timestamp(
        str(revision.get("trade_date") or "")
    )


def _empty_result(
    *,
    days: int,
    generated_at: int,
    started_at: int | None = None,
    enabled: bool = False,
    reason: str = "",
) -> dict[str, Any]:
    return {
        "enabled": enabled,
        "status": "collecting" if enabled else "not_initialized",
        "status_label": "数据积累中" if enabled else "尚未初始化",
        "reason": reason,
        "days": days,
        "generated_at": generated_at,
        "started_at": started_at,
        "actual_start_date": None,
        "actual_end_date": None,
        "strategy_version": "",
        "mapping_version": "",
        "outcome_method_version": OUTCOME_METHOD_VERSION,
        "selected_signals": 0,
        "ledger_selected_signals": 0,
        "ledger_contract_count": 0,
        "archived_contract_selected_signals": 0,
        "historical_contract_count": 0,
        "historical_contracts_truncated": 0,
        "historical_contracts": [],
        "data_complete": False,
        "evidence_read_failed": False,
        "outcome_read_failed": False,
        "frozen_signals": 0,
        "unfrozen_selected_signals": 0,
        "mapped_signals": 0,
        "formal_mapping_coverage": None,
        "formal_pairs": 0,
        "directional_pairs": 0,
        "unique_events": 0,
        "unique_securities": 0,
        "evidence_backed_pairs": 0,
        "evidence_coverage": None,
        "concept_pairs_excluded": 0,
        "eligibility_funnel": {
            "scope": "current_exact_contract",
            "signals": {
                "selected": 0,
                "valid_frozen_mapping": 0,
                "without_valid_frozen_mapping": 0,
                "formal_mapped": 0,
                "concept_only": 0,
                "without_formal_mapping": 0,
            },
            "pairs": {
                "formal": 0,
                "directional": 0,
                "evidence_backed": 0,
                "concept_excluded": 0,
            },
            "outcomes": [],
            "note": (
                "信号、映射对与事件结果是不同计量单位；资格过滤不代表删除数据。"
            ),
        },
        "legacy_v4_outcomes_excluded": 0,
        "relation_rows": [],
        "horizons": [],
        "min_mapping_samples": _MIN_MAPPING_SAMPLES,
        "min_independent_events": _MIN_INDEPENDENT_EVENTS,
        "min_independent_result_days": _MIN_INDEPENDENT_RESULT_DAYS,
        "min_securities": _MIN_SECURITIES,
        "ci_method": "event_level_wilson_not_result_day_cluster_robust",
        "optimization": _mapping_optimization_state([], None),
    }


def _validated_outcome(
    row: dict[str, Any],
    revisions: dict[str, dict[str, Any]],
    *,
    evaluation_at: int,
) -> dict[str, Any] | None:
    if not is_current_outcome_contract(
        security_id=row.get("security_id"),
        method_version=row.get("method_version"),
        horizon=row.get("horizon"),
        benchmark_security_id=row.get("benchmark_security_id"),
        data_version=row.get("data_version"),
        signal_available_at=row.get("signal_available_at"),
        baseline_at=row.get("baseline_at"),
    ):
        return None
    if str(row.get("observation_state") or "") != "complete":
        return None
    try:
        if (
            int(row["ledger_available_at"]) != int(row["signal_available_at"])
            or int(row["frozen_available_at"]) != int(row["signal_available_at"])
            or int(row["ledger_selected"]) != 1
            or int(row["ledger_similarity_copy"]) != 0
            or int(row["mapping_revision"]) != int(row["frozen_mapping_revision"])
            or int(row["measured_at"]) > int(evaluation_at)
            or int(row["created_at"]) > int(evaluation_at)
        ):
            return None
        quality = float(row["data_quality"])
        if not math.isfinite(quality) or not 0.0 <= quality <= 1.0:
            return None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None

    data_version = str(row.get("data_version") or "")
    revision_ids = data_version[len(OUTCOME_DATA_VERSION_PREFIX) :].split(":")
    if len(revision_ids) != 4:
        return None
    referenced = [revisions.get(item) for item in revision_ids]
    if any(item is None for item in referenced):
        return None
    asset_baseline, asset_measured, market_baseline, market_measured = referenced

    try:
        offset = int(str(row["horizon"]).removeprefix("T+"))
        expected_baseline_date = baseline_trade_date(int(row["signal_available_at"]))
        expected_measured_date = (
            None
            if expected_baseline_date is None
            else horizon_trade_date(expected_baseline_date, offset)
        )
    except (TypeError, ValueError, OverflowError):
        return None
    if (
        expected_baseline_date is None
        or expected_measured_date is None
        or _market_date(row.get("baseline_at")) != expected_baseline_date
        or _market_date(row.get("measured_at")) != expected_measured_date
    ):
        return None
    asset_symbol = _quote_symbol(row.get("exchange"), row.get("ticker"))
    roles = (
        (asset_symbol, expected_baseline_date),
        (asset_symbol, expected_measured_date),
        (MARKET_BENCHMARK_SYMBOL, expected_baseline_date),
        (MARKET_BENCHMARK_SYMBOL, expected_measured_date),
    )
    if not asset_symbol or any(
        str(revision["symbol"]).casefold() != symbol
        or not is_completed_close_price(
            revision, trade_date, evaluation_at=int(row["created_at"]), timestamp_key="source_ts"
        )
        for revision, (symbol, trade_date) in zip(referenced, roles)
    ):
        return None
    timestamps = [_revision_timestamp(revision) for revision in referenced]
    try:
        recorded_at = [int(revision["recorded_at"]) for revision in referenced]
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if (
        any(
            value <= 0
            or value > min(int(evaluation_at), int(row["created_at"]))
            for value in recorded_at
        )
        or int(timestamps[0]) != int(row["baseline_at"])
        or int(timestamps[1]) != int(row["measured_at"])
        or int(timestamps[2]) <= int(row["signal_available_at"])
    ):
        return None
    try:
        asset_base = float(asset_baseline["close_price"])
        asset_target = float(asset_measured["close_price"])
        market_base = float(market_baseline["close_price"])
        market_target = float(market_measured["close_price"])
        if min(asset_base, asset_target, market_base, market_target) <= 0:
            return None
        gross = asset_target / asset_base - 1.0
        market = market_target / market_base - 1.0
        excess = gross - market
        stored = (
            float(row["baseline_price"]),
            float(row["gross_return"]),
            float(row["benchmark_return"]),
            float(row["excess_return"]),
        )
    except (KeyError, TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None
    calculated = (asset_base, gross, market, excess)
    if not all(
        math.isfinite(actual)
        and math.isclose(actual, expected, rel_tol=1e-10, abs_tol=1e-12)
        for actual, expected in zip(stored, calculated)
    ):
        return None
    expected_hit = direction_hit_for_return(str(row.get("mapping_direction") or ""), gross)
    stored_hit = row.get("direction_hit")
    if expected_hit is None:
        if stored_hit is not None:
            return None
    else:
        try:
            if stored_hit is None or int(stored_hit) != int(expected_hit):
                return None
        except (TypeError, ValueError, OverflowError):
            return None
    sign = _direction_sign(row.get("mapping_direction"))
    return {
        "gross_return": gross,
        "excess_return": excess,
        "signed_excess": None if sign is None else sign * excess,
        "measured_date": expected_measured_date,
    }


def _runtime_mapping_contract() -> tuple[str, str] | None:
    """Resolve the live contract without inferring it from historical rows."""
    try:
        from core.asset_mapping import get_mapping_version
        from core.config import config
        from core.user_feedback import resolve_scoring_contract

        runtime_cfg = resolve_scoring_contract(
            config.cfg, register_snapshot=False
        )
        strategy_version = str(
            runtime_cfg.get("scoring_strategy_version") or ""
        ).strip()
        mapping_version = str(get_mapping_version() or "").strip()
    except (AttributeError, OSError, TypeError, ValueError):
        return None
    if not strategy_version or not mapping_version:
        return None
    return strategy_version, mapping_version


def _contract_key(row: dict[str, Any] | Any) -> tuple[str, str]:
    return (
        str(row.get("strategy_version") or ""),
        str(row.get("signal_mapping_version") or ""),
    )


def _valid_frozen_mapping_row(
    row: dict[str, Any], roots: dict[str, str]
) -> tuple[bool, str | None]:
    relation = normalize_mapping_relation(row.get("relation_type"))
    event_id = str(row.get("mapping_event_id") or "")
    try:
        exact = (
            bool(row.get("mapping_id"))
            and relation in _ALL_RELATIONS
            and str(row.get("asset_type") or "").casefold() == "equity"
            and int(row.get("frozen_available_at") or 0) == int(row["available_at"])
            and int(row.get("captured_at") or 0) == int(row["recorded_at"])
            and int(row.get("mapping_created_at") or 0) <= int(row["captured_at"])
            and str(row.get("mapping_version") or "")
            == str(row.get("signal_mapping_version") or "")
            and event_id in roots
            and _canonical_uuid(event_id)
            and str(row.get("signal_event_id") or "") == event_id
            and str(row.get("frozen_event_id") or "") == event_id
            and str(row.get("frozen_security_id") or "")
            == str(row.get("security_id") or "")
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        exact = False
    return exact, relation


def _summarize_mapping_contract(
    *,
    contract: tuple[str, str],
    signal_rows: list[dict[str, Any]],
    signal_has_snapshot: set[int],
    signal_has_formal: set[int],
    pairs: dict[tuple[str, str, str], dict[str, Any]],
    evidence_pair_keys: set[tuple[int, str]],
    outcome_by_pair_horizon: dict[tuple[int, str, str], dict[str, Any]],
    generated_at: int,
    reference_only: bool,
    data_complete: bool,
) -> dict[str, Any]:
    selected_signal_ids = {int(row["ledger_signal_id"]) for row in signal_rows}
    formal_pairs = [
        row for row in pairs.values() if row["normalized_relation"] in _FORMAL_RELATIONS
    ]
    concept_pairs = [
        row for row in pairs.values() if row["normalized_relation"] == "concept"
    ]
    relation_counts: dict[str, dict[str, int]] = {
        relation: {"pairs": 0, "directional_pairs": 0, "evidence_backed_pairs": 0}
        for relation in _ALL_RELATIONS
    }
    for row in pairs.values():
        relation = str(row["normalized_relation"])
        relation_counts[relation]["pairs"] += 1
        if _direction_sign(row.get("mapping_direction")) is not None:
            relation_counts[relation]["directional_pairs"] += 1
        identity = (int(row["ledger_signal_id"]), str(row["mapping_id"]))
        if identity in evidence_pair_keys:
            relation_counts[relation]["evidence_backed_pairs"] += 1

    horizon_rows: list[dict[str, Any]] = []
    for offset in OUTCOME_HORIZON_DAYS:
        horizon = f"T+{offset}"
        due = 0
        complete = 0
        directional_complete = 0
        completed_events: set[str] = set()
        completed_securities: set[str] = set()
        result_days: set[str] = set()
        event_signed_excess: dict[str, list[float]] = defaultdict(list)
        for pair in formal_pairs:
            baseline_date = baseline_trade_date(int(pair["available_at"]))
            measured_date = (
                None if baseline_date is None else horizon_trade_date(baseline_date, offset)
            )
            due_at = None if measured_date is None else _market_close_timestamp(measured_date)
            if due_at is not None and generated_at >= due_at:
                due += 1
            outcome = outcome_by_pair_horizon.get(
                (int(pair["ledger_signal_id"]), str(pair["mapping_id"]), horizon)
            )
            if outcome is None:
                continue
            complete += 1
            signed_excess = outcome.get("signed_excess")
            if (
                _direction_sign(pair.get("mapping_direction")) is None
                or not isinstance(signed_excess, (int, float))
            ):
                continue
            directional_complete += 1
            root = str(pair["root_event_id"])
            completed_events.add(root)
            completed_securities.add(str(pair["security_id"]))
            result_days.add(str(outcome["measured_date"]))
            event_signed_excess[root].append(float(signed_excess))
        event_values = [sum(values) / len(values) for values in event_signed_excess.values()]
        hits = sum(value > 0 for value in event_values)
        publishable = (
            data_complete
            and
            directional_complete >= _MIN_MAPPING_SAMPLES
            and len(completed_events) >= _MIN_INDEPENDENT_EVENTS
            and len(result_days) >= _MIN_INDEPENDENT_RESULT_DAYS
            and len(completed_securities) >= _MIN_SECURITIES
        )
        horizon_rows.append(
            {
                "horizon": horizon,
                "due_pairs": due,
                "complete_pairs": complete,
                "missing_due_pairs": max(0, due - complete),
                "directional_complete_pairs": directional_complete,
                "independent_events": len(completed_events),
                "independent_result_days": len(result_days),
                "unique_securities": len(completed_securities),
                "event_level_samples": len(event_values),
                "event_level_hits": hits,
                "publishable": publishable,
                "excess_hit_rate": (
                    round(hits / len(event_values) * 100.0, 1)
                    if publishable and event_values
                    else None
                ),
                "excess_hit_rate_ci95": (
                    wilson_interval(hits, len(event_values)) if publishable else None
                ),
                "mean_signed_excess": (
                    round(statistics.fmean(event_values) * 100.0, 3)
                    if publishable and event_values
                    else None
                ),
                "median_signed_excess": (
                    round(statistics.median(event_values) * 100.0, 3)
                    if publishable and event_values
                    else None
                ),
            }
        )

    evidence_backed = sum(
        (int(row["ledger_signal_id"]), str(row["mapping_id"])) in evidence_pair_keys
        for row in formal_pairs
    )
    evidence_coverage_raw = (
        evidence_backed / len(formal_pairs) * 100.0 if formal_pairs else None
    )
    selected_times = [int(row["available_at"]) for row in signal_rows]
    mature = data_complete and any(row["publishable"] for row in horizon_rows)
    return {
        "strategy_version": contract[0],
        "mapping_version": contract[1],
        "reference_only": reference_only,
        "status": "threshold_met" if mature else "collecting" if data_complete else "data_failed",
        "status_label": (
            "已达统计门槛" if mature else "样本积累中" if data_complete else "后验读取失败"
        ),
        "data_complete": data_complete,
        "actual_start_date": _market_date(min(selected_times)) if selected_times else None,
        "actual_end_date": _market_date(max(selected_times)) if selected_times else None,
        "selected_signals": len(selected_signal_ids),
        "frozen_signals": len(signal_has_snapshot),
        "unfrozen_selected_signals": len(selected_signal_ids - signal_has_snapshot),
        "mapped_signals": len(signal_has_formal),
        "formal_mapping_coverage": (
            round(len(signal_has_formal) / len(selected_signal_ids) * 100.0, 1)
            if selected_signal_ids
            else None
        ),
        "formal_pairs": len(formal_pairs),
        "directional_pairs": sum(
            _direction_sign(row.get("mapping_direction")) is not None
            for row in formal_pairs
        ),
        "unique_events": len({str(row["root_event_id"]) for row in formal_pairs}),
        "unique_securities": len({str(row["security_id"]) for row in formal_pairs}),
        "evidence_backed_pairs": evidence_backed,
        "evidence_coverage": (
            round(evidence_coverage_raw, 1)
            if evidence_coverage_raw is not None
            else None
        ),
        "concept_pairs_excluded": len(concept_pairs),
        "eligibility_funnel": {
            "scope": "historical_exact_contract" if reference_only else "current_exact_contract",
            "signals": {
                "selected": len(selected_signal_ids),
                "valid_frozen_mapping": len(signal_has_snapshot),
                "without_valid_frozen_mapping": len(
                    selected_signal_ids - signal_has_snapshot
                ),
                "formal_mapped": len(signal_has_formal),
                "concept_only": len(signal_has_snapshot - signal_has_formal),
                "without_formal_mapping": len(
                    selected_signal_ids - signal_has_formal
                ),
            },
            "pairs": {
                "formal": len(formal_pairs),
                "directional": sum(
                    _direction_sign(row.get("mapping_direction")) is not None
                    for row in formal_pairs
                ),
                "evidence_backed": evidence_backed,
                "concept_excluded": len(concept_pairs),
            },
            "outcomes": [
                {
                    "horizon": row["horizon"],
                    "due_pairs": int(row["due_pairs"]),
                    "complete_pairs": int(row["complete_pairs"]),
                    "directional_complete_pairs": int(
                        row["directional_complete_pairs"]
                    ),
                    "independent_events": int(row["independent_events"]),
                    "independent_result_days": int(
                        row["independent_result_days"]
                    ),
                }
                for row in horizon_rows
            ],
            "note": (
                "信号、映射对与事件结果是不同计量单位；资格过滤不代表删除数据。"
            ),
        },
        "relation_rows": [
            {
                "relation": relation,
                "label": _RELATION_LABELS[relation],
                **relation_counts[relation],
            }
            for relation in _ALL_RELATIONS
            if relation_counts[relation]["pairs"] > 0
        ],
        "horizons": horizon_rows,
    }


def run_mapping_validation(
    days: int = 90,
    *,
    now: int | None = None,
    current_contract: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """Run posterior validation on event to security mappings.

    Validates whether frozen point-in-time asset mappings show directionally
    consistent price movements relative to the broad benchmark (CSI 300).
    Only direct/upstream/downstream/ecosystem equity relationships are validated.

    Args:
        days: Lookback window in calendar days (default: 90).
        now: Override current timestamp (default: None = system time).
        horizon: Price observation offset (default: 1 = T+1). Must be in {1,3,5,20}.
        min_score: Optional score threshold filter (default: None = stored threshold).

    Returns:
        dict with validation_status, direction_match_rate, settled_samples,
        unique_events, unique_result_days, unique_securities, evidence_coverage.

    See Also:
        docs/model-quality.md, services/event_outcomes.py
    """

    """Aggregate the live contract and bounded per-contract historical references."""
    bounded_days = max(1, min(365, int(days)))
    generated_at = int(time.time() if now is None else now)
    cutoff = generated_at - bounded_days * 86400
    required_tables = {
        "app_meta",
        "backtest_signals",
        "backtest_signal_securities",
        "events",
        "event_securities",
        "event_evidence",
        "event_outcomes",
        "securities",
        "future_price_revisions",
    }
    try:
        with database.db_lock:
            with database.get_read_only_connection() as conn:
                conn.execute("BEGIN")
                try:
                    present = {
                        str(row[0])
                        for row in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table'"
                        ).fetchall()
                    }
                    marker = (
                        conn.execute(
                            "SELECT v FROM app_meta WHERE k = 'mapping_validation_started_at'"
                        ).fetchone()
                        if "app_meta" in present
                        else None
                    )
                    if marker is None or not required_tables.issubset(present):
                        return _empty_result(
                            days=bounded_days,
                            generated_at=generated_at,
                            reason="prospective_mapping_ledger_unavailable",
                        )
                    try:
                        started_at = int(str(marker[0]))
                    except (TypeError, ValueError):
                        return _empty_result(
                            days=bounded_days,
                            generated_at=generated_at,
                            reason="invalid_mapping_validation_marker",
                        )
                    effective_cutoff = max(cutoff, started_at)
                    formal_paths = tuple(sorted(FORMAL_SIGNAL_SCORE_PATHS))
                    formal_placeholders = ",".join("?" for _ in formal_paths)
                    rows = conn.execute(
                        "WITH ranked AS (SELECT signal.*, ROW_NUMBER() OVER ("
                        "PARTITION BY signal.link, signal.strategy_version, signal.mapping_version "
                        "ORDER BY signal.available_at DESC, signal.id DESC) signal_rank "
                        "FROM backtest_signals AS signal) "
                        "SELECT signal.id AS ledger_signal_id, signal.event_id AS signal_event_id, "
                        "signal.event_version, signal.available_at, signal.recorded_at, "
                        "signal.strategy_version, signal.mapping_version AS signal_mapping_version, "
                        "frozen.mapping_id, frozen.event_id AS frozen_event_id, "
                        "frozen.security_id AS frozen_security_id, "
                        "frozen.mapping_revision, frozen.signal_available_at AS frozen_available_at, "
                        "frozen.captured_at, mapping.event_id AS mapping_event_id, "
                        "mapping.security_id, mapping.relation_type, "
                        "mapping.direction AS mapping_direction, mapping.mapping_version, "
                        "mapping.created_at AS mapping_created_at, security.exchange, "
                        "security.ticker, security.asset_type "
                        "FROM ranked AS signal "
                        "LEFT JOIN backtest_signal_securities AS frozen "
                        "ON frozen.ledger_signal_id = signal.id "
                        "LEFT JOIN event_securities AS mapping ON mapping.mapping_id = frozen.mapping_id "
                        "AND mapping.event_id = frozen.event_id "
                        "AND mapping.security_id = frozen.security_id "
                        "AND mapping.revision = frozen.mapping_revision "
                        "LEFT JOIN securities AS security ON security.security_id = frozen.security_id "
                        "WHERE signal.signal_rank = 1 AND signal.selected = 1 "
                        "AND signal.is_similarity_copy = 0 AND signal.event_version >= 1 "
                        "AND LOWER(TRIM(COALESCE(signal.score_path, ''))) IN ("
                        f"{formal_placeholders}) "
                        "AND signal.available_at >= ? ORDER BY signal.available_at, signal.id",
                        (*formal_paths, effective_cutoff),
                    ).fetchall()
                    event_rows = conn.execute(
                        "SELECT event_id, merged_into FROM events"
                    ).fetchall()
                    legacy_v4 = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM event_outcomes WHERE is_current = 1 "
                            "AND observation_state = 'complete' "
                            "AND method_version = 'a-share-event-ohlc-v4'"
                        ).fetchone()[0]
                    )
                finally:
                    conn.rollback()
    except (sqlite3.DatabaseError, OSError):
        return _empty_result(
            days=bounded_days,
            generated_at=generated_at,
            reason="mapping_validation_read_failed",
        )

    base = _empty_result(
        days=bounded_days,
        generated_at=generated_at,
        started_at=started_at,
        enabled=True,
    )
    base["legacy_v4_outcomes_excluded"] = legacy_v4
    base["data_complete"] = True
    if current_contract is None:
        contract = _runtime_mapping_contract()
    else:
        try:
            contract = (
                str(current_contract[0] or "").strip(),
                str(current_contract[1] or "").strip(),
            )
        except (IndexError, TypeError):
            contract = None
        if contract is not None and (not contract[0] or not contract[1]):
            contract = None
    if contract is None:
        base["enabled"] = False
        base["status"] = "data_failed"
        base["status_label"] = "当前契约不可用"
        base["data_complete"] = False
        base["reason"] = "current_mapping_contract_unavailable"
        return base
    base["strategy_version"], base["mapping_version"] = contract
    if not rows:
        return base

    signal_rows: dict[int, dict[str, Any]] = {}
    for raw in rows:
        item = dict(raw)
        signal_rows[int(item["ledger_signal_id"])] = item
    signal_rows_by_contract: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in signal_rows.values():
        signal_rows_by_contract[_contract_key(row)].append(row)
    ledger_contracts = set(signal_rows_by_contract)
    roots = _canonical_roots(event_rows)
    valid_rows_by_contract: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    snapshot_ids_by_contract: dict[tuple[str, str], set[int]] = defaultdict(set)
    formal_ids_by_contract: dict[tuple[str, str], set[int]] = defaultdict(set)
    for raw in rows:
        row = dict(raw)
        row_contract = _contract_key(row)
        exact, relation = _valid_frozen_mapping_row(row, roots)
        if not exact:
            continue
        ledger_id = int(row["ledger_signal_id"])
        snapshot_ids_by_contract[row_contract].add(ledger_id)
        if relation in _FORMAL_RELATIONS:
            formal_ids_by_contract[row_contract].add(ledger_id)
        mapping_event_id = str(row["mapping_event_id"])
        row["root_event_id"] = roots.get(mapping_event_id, mapping_event_id)
        row["normalized_relation"] = relation
        valid_rows_by_contract[row_contract].append(row)

    pairs_by_contract: dict[
        tuple[str, str], dict[tuple[str, str, str], dict[str, Any]]
    ] = {}
    for row_contract, valid_rows in valid_rows_by_contract.items():
        contract_pairs: dict[tuple[str, str, str], dict[str, Any]] = {}
        for row in valid_rows:
            pair_key = (
                str(row["root_event_id"]),
                str(row["security_id"]),
                str(row["normalized_relation"]),
            )
            previous = contract_pairs.get(pair_key)
            if previous is None or (
                int(row["available_at"]), int(row["ledger_signal_id"])
            ) < (
                int(previous["available_at"]), int(previous["ledger_signal_id"])
            ):
                contract_pairs[pair_key] = row
        pairs_by_contract[row_contract] = contract_pairs
    all_formal_pairs = [
        row
        for contract_pairs in pairs_by_contract.values()
        for row in contract_pairs.values()
        if row["normalized_relation"] in _FORMAL_RELATIONS
    ]

    evidence_pair_keys: set[tuple[int, str]] = set()
    evidence_read_failed = False
    mapping_ids = sorted({str(row["mapping_id"]) for row in all_formal_pairs})
    if mapping_ids:
        try:
            with database.db_lock:
                with database.get_read_only_connection() as conn:
                    conn.execute("BEGIN")
                    try:
                        pairs_by_mapping_revision: dict[
                            tuple[str, int], list[dict[str, Any]]
                        ] = defaultdict(list)
                        for pair in all_formal_pairs:
                            pairs_by_mapping_revision[
                                (str(pair["mapping_id"]), int(pair["mapping_revision"]))
                            ].append(pair)
                        for chunk in _chunks(mapping_ids):
                            placeholders = ",".join("?" for _ in chunk)
                            evidence_rows = conn.execute(
                                "SELECT mapping_id, mapping_revision, observed_at, created_at, "
                                "updated_at, stance "
                                "FROM event_evidence WHERE mapping_id IN ("
                                + placeholders
                                + ")",
                                tuple(chunk),
                            ).fetchall()
                            for evidence in evidence_rows:
                                key = (
                                    str(evidence["mapping_id"]),
                                    int(evidence["mapping_revision"]),
                                )
                                if str(evidence["stance"]) != "supports":
                                    continue
                                for pair in pairs_by_mapping_revision.get(key, []):
                                    if (
                                        int(evidence["observed_at"]) <= int(pair["available_at"])
                                        and int(evidence["created_at"]) <= int(pair["captured_at"])
                                        and int(evidence["updated_at"]) <= int(pair["captured_at"])
                                    ):
                                        evidence_pair_keys.add(
                                            (
                                                int(pair["ledger_signal_id"]),
                                                str(pair["mapping_id"]),
                                            )
                                        )
                    finally:
                        conn.rollback()
        except (sqlite3.DatabaseError, OSError):
            evidence_pair_keys.clear()
            evidence_read_failed = True

    pair_lookup = {
        (int(row["ledger_signal_id"]), str(row["mapping_id"])): row
        for row in all_formal_pairs
    }
    outcome_rows: list[dict[str, Any]] = []
    revisions: dict[str, dict[str, Any]] = {}
    outcome_read_failed = False
    if pair_lookup:
        try:
            with database.db_lock:
                with database.get_read_only_connection() as conn:
                    conn.execute("BEGIN")
                    try:
                        ledger_ids = sorted({key[0] for key in pair_lookup})
                        for start in range(0, len(ledger_ids), 300):
                            batch = ledger_ids[start : start + 300]
                            placeholders = ",".join("?" for _ in batch)
                            fetched = conn.execute(
                                "SELECT outcome.*, ledger.available_at AS ledger_available_at, "
                                "ledger.selected AS ledger_selected, "
                                "ledger.is_similarity_copy AS ledger_similarity_copy, "
                                "frozen.signal_available_at AS frozen_available_at, "
                                "frozen.mapping_revision AS frozen_mapping_revision, "
                                "mapping.direction AS mapping_direction, "
                                "security.exchange, security.ticker "
                                "FROM event_outcomes AS outcome "
                                "JOIN backtest_signals AS ledger ON ledger.id = outcome.signal_ledger_id "
                                "JOIN backtest_signal_securities AS frozen "
                                "ON frozen.ledger_signal_id = outcome.signal_ledger_id "
                                "AND frozen.mapping_id = outcome.mapping_id "
                                "AND frozen.event_id = outcome.event_id "
                                "AND frozen.security_id = outcome.security_id "
                                "AND frozen.mapping_revision = outcome.mapping_revision "
                                "JOIN event_securities AS mapping ON mapping.mapping_id = outcome.mapping_id "
                                "AND mapping.event_id = outcome.event_id "
                                "AND mapping.security_id = outcome.security_id "
                                "AND mapping.revision = outcome.mapping_revision "
                                "JOIN securities AS security ON security.security_id = outcome.security_id "
                                "WHERE outcome.is_current = 1 AND outcome.observation_state = 'complete' "
                                "AND outcome.method_version = ? AND outcome.signal_ledger_id IN ("
                                + placeholders
                                + ")",
                                (OUTCOME_METHOD_VERSION, *batch),
                            ).fetchall()
                            outcome_rows.extend(dict(row) for row in fetched)
                        revision_ids: set[str] = set()
                        for row in outcome_rows:
                            value = str(row.get("data_version") or "")
                            if value.startswith(OUTCOME_DATA_VERSION_PREFIX):
                                parts = value[len(OUTCOME_DATA_VERSION_PREFIX) :].split(":")
                                if len(parts) == 4:
                                    try:
                                        canonical = [str(uuid.UUID(part)) for part in parts]
                                    except (TypeError, ValueError, AttributeError):
                                        continue
                                    if canonical == parts:
                                        revision_ids.update(parts)
                        for chunk in _chunks(sorted(revision_ids)):
                            placeholders = ",".join("?" for _ in chunk)
                            price_rows = conn.execute(
                                "SELECT revision_id, symbol, trade_date, close_price, source_ts, "
                                "recorded_at "
                                "FROM future_price_revisions WHERE revision_id IN ("
                                + placeholders
                                + ")",
                                tuple(chunk),
                            ).fetchall()
                            revisions.update(
                                {str(row["revision_id"]): dict(row) for row in price_rows}
                            )
                    finally:
                        conn.rollback()
        except (sqlite3.DatabaseError, OSError):
            outcome_rows = []
            revisions = {}
            outcome_read_failed = True

    outcome_by_pair_horizon: dict[tuple[int, str, str], dict[str, Any]] = {}
    for row in outcome_rows:
        pair_key = (int(row["signal_ledger_id"]), str(row["mapping_id"]))
        if pair_key not in pair_lookup:
            continue
        validated = _validated_outcome(
            row, revisions, evaluation_at=generated_at
        )
        if validated is not None:
            outcome_by_pair_horizon[(pair_key[0], pair_key[1], str(row["horizon"]))] = validated

    data_complete = not evidence_read_failed and not outcome_read_failed
    current_summary = _summarize_mapping_contract(
        contract=contract,
        signal_rows=signal_rows_by_contract.get(contract, []),
        signal_has_snapshot=snapshot_ids_by_contract.get(contract, set()),
        signal_has_formal=formal_ids_by_contract.get(contract, set()),
        pairs=pairs_by_contract.get(contract, {}),
        evidence_pair_keys=evidence_pair_keys,
        outcome_by_pair_horizon=outcome_by_pair_horizon,
        generated_at=generated_at,
        reference_only=False,
        data_complete=data_complete,
    )
    historical_keys = sorted(
        (item for item in ledger_contracts if item != contract),
        key=lambda item: max(
            int(row["available_at"]) for row in signal_rows_by_contract[item]
        ),
        reverse=True,
    )
    displayed_history = historical_keys[:8]
    historical_contracts = [
        _summarize_mapping_contract(
            contract=item,
            signal_rows=signal_rows_by_contract[item],
            signal_has_snapshot=snapshot_ids_by_contract.get(item, set()),
            signal_has_formal=formal_ids_by_contract.get(item, set()),
            pairs=pairs_by_contract.get(item, {}),
            evidence_pair_keys=evidence_pair_keys,
            outcome_by_pair_horizon=outcome_by_pair_horizon,
            generated_at=generated_at,
            reference_only=True,
            data_complete=data_complete,
        )
        for item in displayed_history
    ]
    current_optimization = _mapping_optimization_state(
        current_summary["horizons"], current_summary["evidence_coverage"]
    )
    if not data_complete:
        current_optimization.update(
            {
                "stage": "data_failed",
                "stage_label": "数据读取失败",
                "recommendation": "停止发布后验结论与映射策略候选，待只读数据链路恢复。",
            }
        )
    base.update(current_summary)
    base.update(
        {
            "status_label": (
                "已达统计门槛"
                if current_summary["status"] == "threshold_met"
                else "数据积累中"
                if current_summary["status"] == "collecting"
                else "后验读取失败"
            ),
            "data_complete": data_complete,
            "evidence_read_failed": evidence_read_failed,
            "outcome_read_failed": outcome_read_failed,
            "ledger_selected_signals": len(signal_rows),
            "ledger_contract_count": len(ledger_contracts),
            "archived_contract_selected_signals": max(
                0, len(signal_rows) - int(current_summary["selected_signals"])
            ),
            "historical_contract_count": len(historical_keys),
            "historical_contracts_truncated": max(
                0, len(historical_keys) - len(displayed_history)
            ),
            "historical_contracts": historical_contracts,
            "optimization": current_optimization,
        }
    )
    return base


__all__ = [
    "render_mapping_validation_compact_html",
    "render_mapping_validation_html",
    "run_mapping_validation",
]
