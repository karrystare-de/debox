"""debox.contracts: versioned result contracts."""

from debox.contracts.issue import Issue
from debox.contracts.result import RESULT_SCHEMA_VERSION, DispatchResult, ExecutionResult, Status
from debox.core.errors import ErrorCategory

__all__ = [
    "RESULT_SCHEMA_VERSION",
    "DispatchResult",
    "ErrorCategory",
    "ExecutionResult",
    "Issue",
    "Status",
]
