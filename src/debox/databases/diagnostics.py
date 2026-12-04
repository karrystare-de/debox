"""Engine-neutral error diagnosis shared by every database adapter.

Adapters map driver exceptions onto these categories (``DatabaseAdapter.diagnose``);
handlers map the categories onto the shared contract categories and exit codes.
"""

from __future__ import annotations

from dataclasses import dataclass

from debox.contracts import ErrorCategory, Issue

# Category names follow the debox execution contract, with authentication and
# network kept apart because they need different fixes.
NETWORK = "network"
AUTHENTICATION = "authentication"
PERMISSION = "permission"
CONFIGURATION = "invalid_input"
UNSUPPORTED = "unsupported"
EXECUTION = "execution"

CONTRACT_CATEGORY = {
    AUTHENTICATION: ErrorCategory.PERMISSION,
    PERMISSION: ErrorCategory.PERMISSION,
    CONFIGURATION: ErrorCategory.INVALID_INPUT,
    UNSUPPORTED: ErrorCategory.UNSUPPORTED,
    NETWORK: ErrorCategory.EXECUTION,
    EXECUTION: ErrorCategory.EXECUTION,
}


@dataclass(frozen=True)
class Diagnosis:
    """A classified failure. ``message`` must already be scrubbed of secrets."""

    code: str | None
    category: str
    message: str
    hint: str | None

    def as_dict(self) -> dict:
        return {k: v for k, v in vars(self).items() if v is not None}

    def to_issue(self, fallback_code: str, prefix: str = "") -> Issue:
        message = prefix + self.message
        if self.hint:
            message += f" ({self.hint})"
        return Issue(self.code or fallback_code, message, CONTRACT_CATEGORY[self.category])
