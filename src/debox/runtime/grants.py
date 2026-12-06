"""What a ticket allows inside a runtime, and the run history a runtime sends back.

`Grants` answers one question for the worker-mode Dispatcher: may module `caller` run
`operation` with these params, and how? A runtime operation listed in the ticket's
`children` runs in the runtime; a main-side read listed in `answers` gets the stored report;
a main-side write listed in `deferred` becomes an effect main applies after the call.
Anything else is NOT_GRANTED. Matching is exact on `Call.key()`, except a deferred
`storage.write_file` granted for a folder (`path_under`).

Answers can hold secrets: no `repr` here shows params or reports.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Literal

from debox.contracts import Answer, Call, DeferredGrant, DispatchResult, Ticket
from debox.core.errors import DeboxError, ErrorCategory
from debox.runtime.planner import FOLDER_WRITE, to_json

GrantKind = Literal["child", "answer", "deferred"]
_LOOSE = ("path", "from_file")  # the params a folder grant checks itself


def not_granted(module: str, operation: str) -> DeboxError:
    """The refusal of a call the ticket does not allow; says which plan() must declare it."""
    return DeboxError(
        ErrorCategory.PERMISSION,
        "NOT_GRANTED",
        f"{operation} is not allowed in this runtime call",
        f"`{operation}` was not planned for this call: declare it in `{module}`'s plan() "
        "(planner.ask for a read, planner.child for a runtime operation, planner.defer for "
        "a write). If it is declared, params must match the planned call; a param left out "
        "matches its default.",
    )


def _under(path: Any, folder: str) -> bool:
    """`path` names a file strictly inside `folder`: relative, no `..`, no drive. A path with
    a backslash never matches: Windows reads it as a separator, but POSIX storage keeps it in
    one file name beside the folder, so the path would be inside on one system only."""
    if not isinstance(path, str) or "\\" in path or "\\" in folder:
        return False
    if PureWindowsPath(path).drive:
        return False
    p, f = PurePosixPath(path), PurePosixPath(folder)
    if p.is_absolute() or f.is_absolute() or ".." in p.parts or ".." in f.parts:
        return False
    return len(p.parts) > len(f.parts) and p.parts[: len(f.parts)] == f.parts


def folder_grantable(folder: str) -> bool:
    """Whether a folder grant (`path_under=folder`) can match any file at all: the same rule
    `_under` applies, so a folder that fails it is refused when planned, not at run time."""
    return _under(f"{folder}/x" if folder else "x", folder)


@dataclass(frozen=True, repr=False)
class Grants:
    operation: str  # the ticket's own operation: the only top-level call
    run_id: str
    temp: str  # the call's temp scope; a folder grant may write files staged there
    caller: str | None = None  # who called the operation in main: the top-level call's caller
    children: Mapping[str, Call] = field(default_factory=dict)
    answers: Mapping[str, Answer] = field(default_factory=dict)
    deferred: Mapping[str, DeferredGrant] = field(default_factory=dict)  # exact grants
    folders: tuple[DeferredGrant, ...] = ()  # `path_under` grants
    named: frozenset[tuple[str, str]] = frozenset()  # (module, operation) of every grant

    @classmethod
    def from_ticket(cls, ticket: Ticket) -> Grants:
        deferred = [d for d in ticket.deferred if d.path_under is None]
        calls = [
            *ticket.children,
            *(a.call for a in ticket.answers),
            *(d.call for d in ticket.deferred),
        ]
        return cls(
            operation=ticket.operation,
            run_id=ticket.run_id,
            temp=ticket.temp,
            caller=ticket.caller,
            children={c.key(): c for c in ticket.children},
            answers={a.call.key(): a for a in ticket.answers},
            deferred={d.call.key(): d for d in deferred},
            folders=tuple(d for d in ticket.deferred if d.path_under is not None),
            named=frozenset((c.module, c.operation) for c in calls),
        )

    def __repr__(self) -> str:  # answers can hold secrets: counts only
        return (
            f"Grants(operation={self.operation!r}, children={len(self.children)}, "
            f"answers={len(self.answers)}, deferred={len(self.deferred) + len(self.folders)})"
        )

    @property
    def module(self) -> str:
        """The module of the ticket's own operation."""
        return self.operation.split(".")[0]

    def names(self, caller: str, operation: str) -> bool:
        """Whether any grant is for `operation` called by `caller` (before params count)."""
        return (caller, operation) in self.named

    def match(self, caller: str, operation: str, params: Mapping[str, Any]) -> GrantKind:
        """How the call may run; raises NOT_GRANTED. `params` are `call_of(...).params`."""
        return self.find(caller, operation, params)[0]

    def find(
        self, caller: str, operation: str, params: Mapping[str, Any]
    ) -> tuple[GrantKind, Call | Answer | DeferredGrant]:
        """The grant that allows the call, with its kind; raises NOT_GRANTED."""
        key = Call(caller, operation, params).key()
        if key in self.children:
            return "child", self.children[key]
        if key in self.answers:
            return "answer", self.answers[key]
        if key in self.deferred:
            return "deferred", self.deferred[key]
        for grant in self.folders:
            if self._in_folder(grant, caller, operation, params):
                return "deferred", grant
        raise not_granted(caller, operation)

    def _in_folder(
        self, grant: DeferredGrant, caller: str, operation: str, params: Mapping[str, Any]
    ) -> bool:
        planned = grant.call
        if (caller, operation) != (planned.module, planned.operation) or operation != FOLDER_WRITE:
            return False
        rest = {k: v for k, v in params.items() if k not in _LOOSE}
        if rest != {k: v for k, v in planned.params.items() if k not in _LOOSE}:
            return False
        source = params.get("from_file")
        return _under(params.get("path"), grant.path_under or "") and (
            source is None or self._staged(source)
        )

    def _staged(self, source: Any) -> bool:
        """`source` is a file inside this call's temp scope (links resolved)."""
        if not isinstance(source, str) or not self.temp or not Path(source).is_absolute():
            return False
        try:
            root, staged = Path(self.temp).resolve(), Path(source).resolve()
        except (OSError, ValueError):  # a name no file can have (a NUL byte, a loop)
            return False
        return staged != root and staged.is_relative_to(root)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class BufferedRunStore:
    """Run history inside a runtime: kept in memory and sent back in the result, where main
    records it under the call's run (`RunStore.imported`).

    One record per run: the Dispatcher's `started` fields (params already sanitized with
    `core.params.sanitize`), `status`, `started_at`, `finished_at` and `result`, the
    DispatchResult as run history may keep it (the handler's `history_keys` only)."""

    def __init__(self) -> None:
        self._runs: dict[str, dict[str, Any]] = {}

    def started(
        self,
        *,
        run_id: str,
        operation: str,
        module: str,
        safety_tier: str,
        caller: str | None,
        parent_run_id: str | None,
        environment: str | None,
        params: dict[str, Any],
    ) -> None:
        self._runs[run_id] = {
            "run_id": run_id,
            "operation": operation,
            "module": module,
            "safety_tier": safety_tier,
            "caller": caller,
            "parent_run_id": parent_run_id,
            "environment": environment,
            "params": to_json(params),
            "status": "running",
            "started_at": _now(),
            "finished_at": None,
            "result": None,
        }

    def finished(self, result: DispatchResult) -> None:
        run = self._runs[result.run_id]
        run.update(status=result.status.value, finished_at=_now(), result=to_json(result.to_dict()))

    def cancelled(self, run_id: str, reason: str) -> None:
        self._runs[run_id].update(status="cancelled", finished_at=_now(), reason=reason)

    def imported(self, records: Sequence[Mapping[str, Any]], parent_run_id: str) -> None:
        """Runs from a runtime this one called: kept like its own (a nested executor), each
        under a run kept before it or else under `parent_run_id`, as `RunHistory` does."""
        for r in records:
            parent = r.get("parent_run_id")
            run = {**r, "parent_run_id": parent if parent in self._runs else parent_run_id}
            self._runs[str(r.get("run_id"))] = run

    def records(self) -> tuple[dict[str, Any], ...]:
        return tuple(dict(r) for r in self._runs.values())
