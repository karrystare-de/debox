"""Ages like `7d`, `12h`, `30m` or `90s` (gc, search, run-history filters, rule freshness)."""

from __future__ import annotations

import re
from datetime import timedelta

from debox.core.errors import DeboxError, ErrorCategory

AGE = re.compile(r"^(\d{1,5})([smhd])$")  # 5 digits: no date arithmetic overflows
AGE_UNITS = {"d": "days", "h": "hours", "m": "minutes", "s": "seconds"}


def parse_age(text: str, field: str) -> timedelta:
    """`7d`, `12h`, `30m`, `90s` as a timedelta."""
    m = AGE.fullmatch(text or "")
    if not m:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            f"{field} {text!r} is not an age",
            "Ages look like 7d, 12h, 30m or 90s (at most 5 digits).",
        )
    return timedelta(**{AGE_UNITS[m[2]]: int(m[1])})
