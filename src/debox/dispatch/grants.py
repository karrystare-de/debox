"""What a ticket allows inside a runtime, and the run history a runtime sends back.

`Grants` answers one question for the worker-mode Dispatcher: may module `caller` run
`operation` with these params, and how? A runtime operation listed in the ticket's
`children` runs in the runtime; a main-side read listed in `answers` gets the stored report;
a main-side write listed in `deferred` becomes an effect main applies after the call.
Anything else is NOT_GRANTED. Matching is exact on `Call.key()`, except that a deferred
`storage.write_file` may be granted for a folder (`path_under`), and that params a defer
allocated (`allocate=`) are main's: they take the allocated ids, whatever the runtime passes.

Deferred grants are single-use: each allows one effect, and a folder grant one per file.
Two identical defers in a plan are two grants, so they allow two identical writes. `use`
takes a grant; `find` and `match` only look. `use` holds a lock from its look to its mark,
so two threads (a plugin dispatching from threads in a runtime) never take one grant twice.

Answers can hold secrets: no `repr` here shows params or reports.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from debox.contracts import Answer, Call, DeferredGrant, DispatchResult, Ticket
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.paths import same_name_key
from debox.dispatch.handler import Planned
from debox.dispatch.wire import FOLDER_WRITE, to_json, under

GrantKind = Literal["child", "answer", "deferred"]
_LOOSE = ("path", "from_file", "staged")  # the params a folder grant checks itself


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


def already_used(module: str, operation: str) -> DeboxError:
    """The refusal of a second write through a deferred grant that allowed one."""
    return DeboxError(
        ErrorCategory.PERMISSION,
        "NOT_GRANTED",
        f"{operation} with these params was already deferred once in this runtime call",
        f"Each deferred grant allows one write (a folder grant one per file), and this one "
        f"was already used. Plan one defer per write in `{module}`'s plan(): call "
        f"planner.defer({operation!r}, ...) once for each write the call makes.",
    )


@dataclass(frozen=True)
class _Slot:
    grant: DeferredGrant
    mark: tuple[int, str]  # (the grant's place in the ticket, the file of a folder grant)


@dataclass(frozen=True, repr=False)
class Grants:
    operation: str  # the ticket's own operation: the only top-level call
    run_id: str
    temp: str  # the call's temp scope; a folder grant may write files staged there
    caller: str | None = None  # who called the operation in main: the top-level call's caller
    children: Mapping[str, Call] = field(default_factory=dict)
    answers: Mapping[str, Answer] = field(default_factory=dict)
    deferred: tuple[DeferredGrant, ...] = ()  # in plan order: exact and `path_under` grants
    named: frozenset[tuple[str, str]] = frozenset()  # (module, operation) of every grant
    planned: Planned | None = None  # how main planned the call: every request carries it
    _used: set[tuple[int, str]] = field(default_factory=set, init=False, compare=False)
    _taking: threading.Lock = field(default_factory=threading.Lock, init=False, compare=False)

    @classmethod
    def from_ticket(cls, ticket: Ticket) -> Grants:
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
            deferred=tuple(ticket.deferred),
            named=frozenset((c.module, c.operation) for c in calls),
            planned=_planned(ticket),
        )

    def __repr__(self) -> str:  # answers can hold secrets: counts only
        return (
            f"Grants(operation={self.operation!r}, children={len(self.children)}, "
            f"answers={len(self.answers)}, deferred={len(self.deferred)})"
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
        """The grant that allows the call, with its kind; raises NOT_GRANTED, also for a
        deferred grant already used. Takes nothing: `use` does."""
        key = Call(caller, operation, params).key()
        if key in self.children:
            return "child", self.children[key]
        if key in self.answers:
            return "answer", self.answers[key]
        return "deferred", self._free(caller, operation, params).grant

    def use(self, caller: str, operation: str, params: Mapping[str, Any]) -> DeferredGrant:
        """Take the deferred grant that allows this write, so it allows no second one. The
        effect is `{**params, **grant.ids}`: allocated params take main's ids. Raises
        NOT_GRANTED."""
        with self._taking:  # from the look to the mark: no other thread takes it between
            slot = self._free(caller, operation, params)
            self._used.add(slot.mark)
        return slot.grant

    def _free(self, caller: str, operation: str, params: Mapping[str, Any]) -> _Slot:
        slots = self._slots(caller, operation, params)
        for slot in slots:
            if slot.mark not in self._used:
                return slot
        raise already_used(caller, operation) if slots else not_granted(caller, operation)

    def _slots(self, caller: str, operation: str, params: Mapping[str, Any]) -> list[_Slot]:
        """Every deferred grant that allows the write, used or not, in plan order."""
        slots = []
        for place, grant in enumerate(self.deferred):
            filled = {**params, **grant.ids}  # allocated params are main's
            if grant.path_under is None:
                if Call(caller, operation, filled).key() == grant.call.key():
                    slots.append(_Slot(grant, (place, "")))
            elif self._in_folder(grant, caller, operation, filled):
                # out/./a.csv is out/a.csv, and A.csv is a.csv where case does not matter
                file = same_name_key(PurePosixPath(filled["path"]).as_posix())
                slots.append(_Slot(grant, (place, file)))
        return slots

    def _in_folder(
        self, grant: DeferredGrant, caller: str, operation: str, params: Mapping[str, Any]
    ) -> bool:
        planned = grant.call
        if (caller, operation) != (planned.module, planned.operation) or operation != FOLDER_WRITE:
            return False
        rest = {k: v for k, v in params.items() if k not in _LOOSE}
        if rest != {k: v for k, v in planned.params.items() if k not in _LOOSE}:
            return False
        sources = [params[k] for k in ("from_file", "staged") if params.get(k) is not None]
        return under(params.get("path"), grant.path_under or "") and all(
            self._staged(source) for source in sources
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


def _planned(ticket: Ticket) -> Planned | None:
    when = ticket.planned_time()
    return None if when is None else Planned(ticket.run_id, when)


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
