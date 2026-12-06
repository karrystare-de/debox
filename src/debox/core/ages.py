"""Ages like `7d`, `12h` or `30m` (gc, search and run-history filters)."""

from __future__ import annotations

import re
from datetime import timedelta

from debox.core.errors import DeboxError, ErrorCategory

AGE = re.compile(r"^(\d{1,5})([dhm])$")  # 5 digits: no date arithmetic overflows
AGE_UNITS = {"d": "days", "h": "hours", "m": "minutes"}


def parse_age(text: str, field: str) -> timedelta:
    """`7d`, `12h`, `30m` as a timedelta."""
    m = AGE.fullmatch(text or "")
    if not m:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            f"{field} {text!r} is not an age",
            "Ages look like 7d, 12h or 30m (at most 5 digits).",
        )
    return timedelta(**{AGE_UNITS[m[2]]: int(m[1])})
