"""Startup limits shared by Miniflux observation and controlled drain readers."""
from __future__ import annotations

import os
import re

ROW_LIMIT_ENV = "WEBHOOK_OUTBOX_MAX_ROWS"
DEFAULT_ROWS = 5_000
MAX_CONFIGURED_ROWS = 49_152
CAPACITY_BYTES = 256 * 1024**2


def configured_rows() -> int:
    """Accept only the same canonical ASCII decimal form as the sender."""
    raw = os.environ.get(ROW_LIMIT_ENV)
    if raw is None:
        return DEFAULT_ROWS
    if not re.fullmatch(r"[1-9][0-9]{3,4}", raw) or not DEFAULT_ROWS <= int(raw) <= MAX_CONFIGURED_ROWS:
        raise ValueError(f"{ROW_LIMIT_ENV} must be a decimal integer from {DEFAULT_ROWS} to {MAX_CONFIGURED_ROWS}")
    return int(raw)


# All SQL and validation in one process must use the same immutable limit.
SENDER_ROWS = configured_rows()
