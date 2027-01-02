"""Keep a reported close separate from evidence of an executable opening price."""

from __future__ import annotations

import math
from typing import Any


def tradable_open(row: dict[str, Any]) -> float | None:
    if row.get("suspension_state") == "suspended" or row.get("tradability_state") in (
        "suspended", "missing_open",
    ):
        return None
    # Live Tencent quotes use "open", daily records use "open_price".
    value = row.get("open_price", row.get("open"))
    if isinstance(value, bool):
        return None
    try:
        price = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return price if math.isfinite(price) and price > 0 else None


def checked_tradability(row: dict[str, Any]) -> dict[str, Any]:
    """Downgrade unsupported trading claims without altering raw price fields.

    A vendor may carry yesterday's close on a zero bar. That is not an
    independent suspension notice. Preserve explicitly confirmed suspensions.
    """
    if row.get("tradability_state") not in ("trading_ohlc", "limit_price_close"):
        return row
    if tradable_open(row) is not None:
        return row
    suspended = row.get("suspension_state") == "suspended"
    return {
        **row,
        "suspension_state": "suspended" if suspended else "unknown",
        "limit_state": "not_applicable" if suspended else "unknown",
        "tradability_state": "suspended" if suspended else "missing_open",
    }
