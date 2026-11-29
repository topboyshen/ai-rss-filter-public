"""UTC-day admission of physical SDK calls across processes sharing the SQLite DB."""
import json
import math
import time
from dataclasses import dataclass


class BudgetUnavailable(Exception):
    """A call cannot be admitted under the configured limits."""

    def __init__(self, message, retry_at=None):
        super().__init__(message)
        self.retry_at = retry_at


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
    return values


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


def reserve(cfg, request, output_cap, estimate_cost):
    """Reserve before dispatch. Partial usage or a crash keeps the reservation."""
    call_limit, token_limit, cost_limit = limits(cfg)
    if not any((call_limit, token_limit, cost_limit)):
        return None
    tokens, cost = 0, 0.0
    if token_limit or cost_limit:
        if output_cap is None:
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
        day = int(time.time()) // 86400 * 86400
        # Bootstrap a limit enabled mid-day from all previously recorded calls.
        row = conn.execute("SELECT calls, tokens, cost FROM llm_daily_budget WHERE day=?", (day,)).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(total_tokens),0), COALESCE(SUM(estimated_cost),0) "
                "FROM llm_call_logs WHERE timestamp>=? AND timestamp<? AND (budget_day IS NULL OR budget_day=?)",
                (day, day + 86400, day),
            ).fetchone()
        totals = (row[0] + 1, row[1] + tokens, row[2] + cost)
        if any(limit and total > limit for limit, total in zip((call_limit, token_limit, cost_limit), totals)):
            raise BudgetUnavailable("daily model budget exhausted", day + 86400)
        conn.execute("INSERT OR REPLACE INTO llm_daily_budget(day,calls,tokens,cost) VALUES(?,?,?,?)",
                     (day, *totals))
        conn.commit()
    return Reservation(day, tokens, cost)


def cancel_undispatched(reservation):
    """Return one committed reservation when its caller never entered the SDK."""
    from db.database import get_connection
    with get_connection() as conn:
        conn.execute("UPDATE llm_daily_budget SET calls=calls-1, tokens=tokens-?, cost=MAX(0,cost-?) "
                     "WHERE day=?", (reservation.tokens, reservation.cost, reservation.day))
        conn.commit()


def account(conn, timestamp, reservation, usage_status, total_tokens, estimated_cost):
    """Update the same ledger in the transaction that records the SDK attempt."""
    if reservation is None:
        # The limit may have been enabled while this unrestricted call ran.
        day, calls, tokens, cost = timestamp // 86400 * 86400, 1, total_tokens, estimated_cost
    else:
        day, calls = reservation.day, 0
        if usage_status == "complete":
            tokens = total_tokens - reservation.tokens
            cost = estimated_cost - reservation.cost if estimated_cost > 0 else 0
        else:
            tokens = max(0, total_tokens - reservation.tokens)
            cost = max(0, estimated_cost - reservation.cost)
    conn.execute("UPDATE llm_daily_budget SET calls=calls+?, tokens=tokens+?, cost=MAX(0,cost+?) WHERE day=?",
                 (calls, tokens, cost, day))
