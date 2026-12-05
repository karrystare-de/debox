"""``runs.*`` operations: read the run history and retry a run. Local only (S0)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from debox.contracts import ErrorCategory
from debox.runtime import Handler, HandlerError, Outcome, Request

from .store import RunStore, hashed_paths

if TYPE_CHECKING:
    from debox.runtime import Dispatcher

MAX_LIMIT = 500


class RunsHandler(Handler):
    safety_tier = "S0"

    def __init__(self, store: RunStore) -> None:
        super().__init__()
        self._store = store


class ListHandler(RunsHandler):
    name = "runs.list"

    def on_handle(self, request: Request) -> Outcome:
        params = request.params
        _only(params, {"failed", "operation", "limit"}, self.name)
        limit = params.get("limit", 50)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
            raise _invalid("INVALID_PARAMS", f"limit must be an integer from 1 to {MAX_LIMIT}")
        runs = self._store.recent(
            failed=bool(params.get("failed")), operation=params.get("operation"), limit=limit
        )
        return Outcome(metrics={"runs": len(runs)}, report={"runs": runs})


class ShowHandler(RunsHandler):
    name = "runs.show"

    def on_handle(self, request: Request) -> Outcome:
        _only(request.params, {"run_id"}, self.name)
        run = self._store.get(_run_id(request.params))
        if run is None:
            raise _invalid("RUN_NOT_FOUND", "No such run.")
        return Outcome(report=run)


class RetryHandler(RunsHandler):
    """Dispatch a run's stored params again, linked by ``attempt_of``.

    Hashed values (binds, secrets) are not stored, so they must be supplied again in
    ``params``, which is merged over the stored params.
    """

    name = "runs.retry"

    def __init__(self, store: RunStore, dispatcher: Dispatcher) -> None:
        super().__init__(store)
        self._dispatcher = dispatcher

    def on_handle(self, request: Request) -> Outcome:
        _only(request.params, {"run_id", "params"}, self.name)
        run = self._store.get(_run_id(request.params))
        if run is None:
            raise _invalid("RUN_NOT_FOUND", "No such run.")
        if run["operation"].startswith("runs."):
            raise _invalid("NOT_RETRYABLE", "Run-history operations are not retried.")
        if run["status"] == "running":
            raise _invalid("NOT_RETRYABLE", "The run is still running.")
        supplied = request.params.get("params", {})
        if not isinstance(supplied, Mapping):
            raise _invalid("INVALID_PARAMS", "params must be a mapping")
        merged = _merge(run["params"], supplied)
        missing = [".".join(p) for p in hashed_paths(merged)]
        if missing:
            raise _invalid(
                "RETRY_NEEDS_VALUES",
                "These values were not stored and must be supplied again: " + ", ".join(missing),
            )
        child = self._dispatcher.dispatch(run["operation"], merged, attempt_of=run["run_id"])
        result = child.result
        return Outcome(
            status=result.status,
            target=result.target,
            metrics=dict(result.metrics),
            warnings=result.warnings,
            errors=result.errors,
            artifacts=result.artifacts,
            report={
                "attempt_of": run["run_id"],
                "retry_run_id": result.run_id,
                "status": result.status.value,
                "report": dict(child.report),
            },
        )


def register(dispatcher: Dispatcher, store: RunStore) -> None:
    dispatcher.register(ListHandler.name, lambda: ListHandler(store), safety_tier="S0")
    dispatcher.register(ShowHandler.name, lambda: ShowHandler(store), safety_tier="S0")
    # A retry runs another operation; its own tier is that operation's, recorded on the child.
    dispatcher.register(RetryHandler.name, lambda: RetryHandler(store, dispatcher))


def _merge(stored: Any, supplied: Any) -> Any:
    if isinstance(stored, Mapping) and isinstance(supplied, Mapping):
        return {**stored, **{k: _merge(stored.get(k), v) for k, v in supplied.items()}}
    return supplied


def _run_id(params: Mapping[str, Any]) -> str:
    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise _invalid("MISSING_PARAMS", "run_id is required")
    return run_id


def _only(params: Mapping[str, Any], allowed: set[str], name: str) -> None:
    unknown = set(params) - allowed
    if unknown:
        raise _invalid("UNKNOWN_PARAMS", f"{name} does not accept: {', '.join(sorted(unknown))}")


def _invalid(code: str, message: str) -> HandlerError:
    return HandlerError(ErrorCategory.INVALID_INPUT, code, message)
