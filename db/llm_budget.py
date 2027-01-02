"""UTC-day admission of physical SDK calls across processes sharing the SQLite DB."""
import json
import logging
import math
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)


class BudgetUnavailable(Exception):
    """A call cannot be admitted under the configured limits."""

    def __init__(self, message, retry_at=None):
        super().__init__(message)
        self.retry_at = retry_at


class OptionalBudgetHeld(BudgetUnavailable):
    """Leave space for first verdicts without treating a provider as unavailable."""


def optional_thresholds(control):
    summary = control.get("summary_until_ratio", 1)
    review = control.get("review_until_ratio", 1)
    if (any(type(v) not in (int, float) for v in (summary, review))
            or not 0 < summary <= review <= 1):
        raise BudgetUnavailable("invalid optional model budget thresholds")
    return summary, review


def _protect_first_verdicts(control, optional, now, day, totals, caps):
    if optional not in ("summary", "review"):
        return
    summary, review = optional_thresholds(control)
    threshold = summary if optional == "summary" else review
    # UTC budget day starts at 08:00 in Shanghai. Return unused headroom
    # gradually from local midnight until rollover, never above a hard cap.
    released = max(0, now - day - 16 * 3600) / (8 * 3600)
    share = threshold + (1 - threshold) * released
    if any(limit and total > limit * share for limit, total in zip(caps, totals, strict=True)):
        raise OptionalBudgetHeld("holding capacity for first verdicts", day + 86400)


def warning_threshold(cfg):
    control = (cfg or {}).get("cost_control", {})
    if not isinstance(control, dict):
        raise BudgetUnavailable("invalid daily model budget")
    value = control.get("warn_threshold", 0)
    if value == 0:
        return None
    if (type(value) not in (int, float) or not math.isfinite(value)
            or not 0 < value <= 1):
        raise BudgetUnavailable("invalid daily model budget warning threshold")
    return float(value)


def limits(cfg):
    control = (cfg or {}).get("cost_control", {})
    if not isinstance(control, dict):
        raise BudgetUnavailable("invalid daily model budget")
    values = tuple(control.get(key, 0) for key in ("daily_call_limit", "daily_token_limit", "daily_budget"))
    calls, tokens, cost = values
    if (type(calls) is not int or calls < 0 or type(tokens) is not int or tokens < 0
            or type(cost) not in (int, float) or cost < 0
            or (type(cost) is float and not math.isfinite(cost))):
        raise BudgetUnavailable("invalid daily model budget")
    warning_threshold(cfg)
    optional_thresholds(control)
    return values


def _warn_threshold(day, previous, totals, limits, threshold, *, bootstrap):
    previous_values = (previous[0], previous[1], previous[2]) if previous is not None else (0, 0, 0)
    crossed = []
    for name, old, new, limit in zip(
        ("calls", "tokens", "cost"), previous_values, totals, limits
    ):
        if not limit:
            continue
        old_ratio, new_ratio = old / limit, new / limit
        if new_ratio >= threshold and (bootstrap or old_ratio < threshold):
            crossed.append((name, old_ratio, new_ratio))
    if crossed:
        logger.warning(
            "[LLM] daily model budget warning day=%s threshold=%.2f "
            "calls=%d/%s tokens=%d/%s cost=%.4f/%s ratios=%s",
            day, threshold, totals[0], limits[0] or "off",
            totals[1], limits[1] or "off", totals[2], limits[2] or "off",
            ",".join(f"{name}:{old:.2f}->{new:.2f}" for name, old, new in crossed),
        )


def status(cfg):
    try:
        return "enabled" if any(limits(cfg)) else "disabled"
    except BudgetUnavailable:
        return "invalid"


@dataclass(frozen=True)
class Reservation:
    day: int
    tokens: int
    cost: float


def _require_covered_history(conn, day, token_limit, cost_limit):
    # A call from an unrestricted process may finish after the first
    # reservation. Recheck within the same writer transaction each time.
    # NULL verification is legacy data, even if a budget day was recorded.
    if not (token_limit or cost_limit):
        return
    gap = conn.execute(
        "SELECT 1 FROM llm_call_logs WHERE timestamp>=? AND timestamp<? "
        "AND (budget_day IS NULL OR budget_day=?) AND ("
        "(? AND (budget_day IS NULL OR cost_verified IS NULL) AND usage_status NOT IN ('complete','conflict')) OR "
        "(? AND (cost_verified IS NULL OR (budget_day IS NULL AND cost_verified IS NOT 1)))) LIMIT 1",
        (day, day + 86400, day, bool(token_limit), bool(cost_limit)),
    ).fetchone()
    if gap:
        raise BudgetUnavailable("unverified daily model history", day + 86400)
    # Older writers could settle partial usage at the reservation even when
    # one known component exceeded it. The aggregate ledger cannot identify
    # that reservation, so pause until UTC rollover for inconsistent rows.
    contradiction = conn.execute(
        "SELECT 1 FROM llm_call_logs WHERE timestamp>=? AND timestamp<? "
        "AND (budget_day IS NULL OR budget_day=?) AND ("
        "usage_status='conflict' OR ("
        "usage_status IN ('complete','partial') AND "
        "COALESCE(total_tokens,0) < COALESCE(prompt_tokens,0) + COALESCE(completion_tokens,0) "
        "OR (reported_total_tokens IS NOT NULL AND "
        "reported_total_tokens < prompt_tokens + completion_tokens)"
        ")) LIMIT 1",
        (day, day + 86400, day),
    ).fetchone()
    if contradiction:
        raise BudgetUnavailable("conflicting daily model history", day + 86400)


def _check_dimensions(day, previous, limits):
    """Unsettled reservations have no log. Bind their coverage on the daily row."""
    names = ("calls", "tokens", "cost")
    current = ",".join(key for key, value in zip(names, limits, strict=True) if value)
    if previous is not None:
        held = previous["limit_dimensions"]
        # Older writers always counted calls, even when only a token or
        # money cap was set. They do not attest any other reservation.
        if held != current and not (held is None and current == "calls"):
            raise BudgetUnavailable("daily limit dimensions changed", day + 86400)
    return current


def reserve(cfg, request, output_cap, estimate_cost, *, optional=None):
    """Reserve before dispatch. Partial usage or a crash keeps the reservation."""
    call_limit, token_limit, cost_limit = limits(cfg)
    if not any((call_limit, token_limit, cost_limit)):
        return None
    tokens, cost = 0, 0.0
    if token_limit or cost_limit:
        if type(output_cap) is not int or output_cap <= 0:
            raise BudgetUnavailable("model has no enforceable output cap")
        # Conservative request-side estimate in UTF-8 bytes, including schema
        # and request options. Providers can apply their own hidden templates.
        input_tokens = len(json.dumps(request, ensure_ascii=False).encode("utf-8"))
        tokens = input_tokens + output_cap
        usage = {"prompt_tokens": input_tokens, "completion_tokens": output_cap}
        cost = estimate_cost(request["model"], usage, cfg)
        if not math.isfinite(cost) or cost < 0:
            raise BudgetUnavailable("invalid model price")
        if cost_limit and cost == 0 and not (call_limit and token_limit):
            raise BudgetUnavailable("zero model price requires call and token limits")

    from db.database import get_connection
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        now = int(time.time())
        day = now // 86400 * 86400
        # Bootstrap a limit enabled mid-day from all previously recorded calls.
        previous = conn.execute(
            "SELECT calls, tokens, cost, limit_dimensions FROM llm_daily_budget WHERE day=?", (day,)
        ).fetchone()
        row = previous
        if row is None:
            row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(total_tokens),0), COALESCE(SUM(estimated_cost),0) "
                "FROM llm_call_logs WHERE timestamp>=? AND timestamp<? AND (budget_day IS NULL OR budget_day=?)",
                (day, day + 86400, day),
            ).fetchone()
        totals = (row[0] + 1, row[1] + tokens, row[2] + cost)
        if any(limit and total > limit for limit, total in zip((call_limit, token_limit, cost_limit), totals)):
            raise BudgetUnavailable("daily model budget exhausted", day + 86400)
        _protect_first_verdicts(
            cfg["cost_control"], optional, now, day, totals, (call_limit, token_limit, cost_limit),
        )
        threshold = warning_threshold(cfg)
        if threshold is not None:
            _warn_threshold(
                day, row, totals, (call_limit, token_limit, cost_limit), threshold,
                bootstrap=previous is None,
            )
        dimensions = _check_dimensions(day, previous, (call_limit, token_limit, cost_limit))
        _require_covered_history(conn, day, token_limit, cost_limit)
        conn.execute(
            "INSERT OR REPLACE INTO llm_daily_budget(day,calls,tokens,cost,limit_dimensions) VALUES(?,?,?,?,?)",
            (day, *totals, dimensions),
        )
        conn.commit()
    return Reservation(day, tokens, cost)


def cancel_undispatched(reservation):
    """Return one committed reservation when its caller never entered the SDK."""
    from db.database import get_connection
    with get_connection() as conn:
        conn.execute("UPDATE llm_daily_budget SET calls=calls-1, tokens=tokens-?, cost=MAX(0,cost-?) "
                     "WHERE day=?", (reservation.tokens, reservation.cost, reservation.day))
        conn.commit()


def account(conn, timestamp, reservation, usage_status, total_tokens, estimated_cost, *, cost_verified):
    """Update the same ledger in the transaction that records the SDK attempt."""
    if reservation is None:
        # The limit may have been enabled while this unrestricted call ran.
        day, calls, tokens, cost = timestamp // 86400 * 86400, 1, total_tokens, estimated_cost
    else:
        day, calls = reservation.day, 0
        if usage_status == "complete":
            tokens = total_tokens - reservation.tokens
        else:
            tokens = max(0, total_tokens - reservation.tokens)
        # The provider can return a different model. Even with complete
        # token counts, a partial price cannot justify a refund.
        cost = estimated_cost - reservation.cost
        if usage_status != "complete" or not cost_verified or estimated_cost <= 0:
            cost = max(0, cost)
    conn.execute("UPDATE llm_daily_budget SET calls=calls+?, tokens=tokens+?, cost=MAX(0,cost+?) WHERE day=?",
                 (calls, tokens, cost, day))
