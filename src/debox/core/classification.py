"""Data classification: the levels, the strictest of several, and the check every write into
a scope makes (storage's writes, the vault's profiles, dataset's lake tables).

A place (a scope, a lake) holds data up to a level; data stricter than that is refused with
CLASSIFICATION_BLOCKED unless the call passes `allow_classification` at or above the data's
level, which is then recorded as the call's override.
"""

from __future__ import annotations

from debox.core.config import Classification
from debox.core.errors import DeboxError, ErrorCategory

LEVELS: tuple[Classification, ...] = ("public", "internal", "confidential", "restricted")
DEFAULT_LEVEL: Classification = "internal"  # data nobody classified


def strictest(*levels: Classification | None) -> Classification:
    """The strictest of `levels`, None skipped; `internal` when none is left."""
    given = [level for level in levels if level is not None]
    return max(given, key=LEVELS.index) if given else DEFAULT_LEVEL


def check_classification(
    value: Classification,
    target: Classification,
    allow: Classification | None,
    *,
    scope: str,
) -> dict[str, str] | None:
    """Whether data at level `value` may be written where data up to `target` is held: None
    when it fits, the override to record when `allow` covers it, CLASSIFICATION_BLOCKED
    otherwise. `scope` names the place in the message and in the hint's fix."""
    if LEVELS.index(value) <= LEVELS.index(target):
        return None
    if allow and LEVELS.index(allow) >= LEVELS.index(value):
        return {"value": value, "scope": target, "allowed": allow}
    raise DeboxError(
        ErrorCategory.PERMISSION,
        "CLASSIFICATION_BLOCKED",
        f"the data is {value}; {scope} holds data up to {target}",
        f"Pass allow_classification={value} (--allow-classification {value}) for this write, "
        f"or raise the scope: debox storage mark {scope} --classification {value}",
    )
