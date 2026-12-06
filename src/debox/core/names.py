"""Shared name rules."""

from __future__ import annotations

import re

# Device names Windows refuses as file or folder names, with or without an extension.
WINDOWS_RESERVED = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)


def is_reserved(segment: str) -> bool:
    return re.split(r"[.]", segment.lower(), maxsplit=1)[0] in WINDOWS_RESERVED
