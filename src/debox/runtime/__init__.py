"""Handler dispatch runtime.

Project rule: everything beyond unit tests and direct library calls runs through the
Dispatcher, so it can see and manage what is active. Handlers have an explicit
lifecycle (init, handle, shutdown) and an observable state.
"""

from debox.runtime.dispatcher import (
    ActiveRun,
    Dispatcher,
    DispatcherClosedError,
    DispatchResult,
    HandlerInfo,
)
from debox.runtime.handler import (
    Handler,
    HandlerContext,
    HandlerError,
    HandlerState,
    HandlerStateError,
    Outcome,
    Request,
)

__all__ = [
    "ActiveRun",
    "DispatchResult",
    "Dispatcher",
    "DispatcherClosedError",
    "Handler",
    "HandlerContext",
    "HandlerError",
    "HandlerInfo",
    "HandlerState",
    "HandlerStateError",
    "Outcome",
    "Request",
]
