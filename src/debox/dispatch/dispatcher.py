"""The Dispatcher: the single entry point that runs handlers for one tenant.

- Modules register their handlers through a ModuleSpec; handlers start lazily, once.
- Params are parsed into the handler's `params_cls` before `on_handle`.
- Refusals before a handler runs (unknown operation, bad params, archived tenant, ...) come
  back as a failed result and are not recorded: nothing ran.
- Runs are recorded through the injected RunStore; a failing store never fails the run,
  it adds a RUN_NOT_RECORDED warning. Handlers with `recorded = False` are not recorded.
- Unexpected exceptions become INTERNAL with the exception type only: driver messages can
  carry DSNs or bound values.
- A `runs_in="runtime"` operation goes to the executor that one module provides
  (`ModuleSpec.executor`); without one it is refused with NO_EXECUTOR. The run is recorded
  here as usual.
- Worker mode (`grants=`, inside a runtime): runtime operations run in-process, and a child
  call runs only as the ticket allows (`Grants`); anything else is NOT_GRANTED. The ticket's
  own call takes the ticket's run id and caller (its params are parsed as main parsed them)
  and is not recorded here: main records it. Every request carries how main planned the
  call (`Request.planned`), so a runtime fills `to_dir` as the plan did.
- Cursors (fetch_many): a call that leaves a cursor open stays one run, `running` until the
  cursor closes. `next_batch` and `close_cursor` go to the executor and are not runs of their
  own; the step that closes the cursor finishes its run (status, `rows`, `batches`). A cursor
  its owner dropped (`release_cursor`, from a finalizer) is closed at the next safe point: a
  top-level dispatch, `next_batch`, `close_cursor` or `close()`, never inside the GC. An
  executor that ends a cursor on its own (a runtime's idle watch) releases it the same way,
  with the reason, which a later step on that id gets instead of a bare CURSOR_NOT_FOUND.
- `close()` closes open cursors (their effects are applied and their runs finished), then the
  executor, then shuts down every handler whose init ran, newest first.
- A `child_only` operation (storage's temp scopes) runs only as a child dispatch, or for the
  session itself through `session_call`; a top-level call is refused with CHILD_ONLY.
- `in_call()` says whether any Dispatcher is running a call on this thread: a finalizer that
  would dispatch (a released value's temp scope) waits for a safe point while it is true.
- `close_dropped(dispatcher)` closes a Dispatcher whose session was dropped (a finalizer): at
  once outside any call on main's thread, else at the next top-level dispatch of any
  Dispatcher (or when the process exits), never inside another session's call or on another
  thread when the cyclic GC runs there.
"""

from __future__ import annotations

import atexit
import dataclasses
import difflib
import logging
import os
import queue
import sys
import threading
import traceback
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Protocol

from debox.contracts import DispatchResult, Issue, Status
from debox.core.config import ModuleConfig, fields_without_default
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.params import GLOBAL_FLAG_NAMES, Params, global_flag_clashes, parse, sanitize
from debox.core.tenant import (
    TenantContext,
    debox_home,
    tenant_archived,
    tenant_required,
    tenant_statuses,
)
from debox.dispatch.executor import Executor, RuntimeCall, cursor_not_found
from debox.dispatch.grants import Grants, not_granted
from debox.dispatch.handler import (
    Handler,
    HandlerContext,
    Outcome,
    Request,
    RunsIn,
    SafetyTier,
)
from debox.dispatch.module import ModuleSpec
from debox.dispatch.planner import call_of

log = logging.getLogger("debox.dispatcher")

MAX_DEPTH = 8  # child dispatch nesting; deeper means a cycle
SAFETY_TIERS = ("S0", "S1", "S2")
RUNS_IN = ("main", "runtime")
SESSION_CALLER = "session"  # the caller of what a session runs for itself (its temp sweep)
# what run history keeps of every call an executor ran, on top of its handler's own keys: the
# runtime it ran in, what was installed for it, and its ticket's id (never the ticket itself)
EXECUTOR_HISTORY_KEYS = ("runtime", "installed", "ticket_id")
HISTORY_TEXT_MAX = 200  # run history keeps text up to this long (reports can quote much more)
ENDED_KEPT = 256  # why released cursors ended: kept for this many, newest first
# calls running on this thread, in any Dispatcher: a finalizer can run in the middle of one
# (even inside a catalog transaction), so it must not dispatch while this is above zero
_IN_CALL: ContextVar[int] = ContextVar("debox-in-call", default=0)


def in_call() -> bool:
    """Whether a Dispatcher is running a call (or a cursor step) on this thread."""
    return _IN_CALL.get() > 0


_DEBUG = threading.Event()  # set by `python -m debox.worker --debug`


def debugging() -> bool:
    """Whether a bug prints where it happened on stderr: DEBOX_DEBUG=1, or a worker started
    with --debug (a worker's clean environment has no DEBOX_* variable: main passes the flag
    when it runs with DEBOX_DEBUG=1)."""
    return _DEBUG.is_set() or os.environ.get("DEBOX_DEBUG") == "1"


def debug_on() -> None:
    """Print where bugs happen from now on, in this process (`--debug`)."""
    _DEBUG.set()


# dispatchers whose session was dropped in the middle of a call, or on a thread other than
# main's: closing one there would apply its cursors' effects and shut its handlers down
# inside that call, or stall a helper thread
_ORPHANS: queue.SimpleQueue[Dispatcher] = queue.SimpleQueue()


def close_dropped(dispatcher: Dispatcher) -> None:
    """Close a Dispatcher whose owner was dropped (call it from a finalizer): now when no call
    runs on this thread and it is main's, else at the next top-level dispatch, or when the
    process exits. The cyclic GC can run on a debox helper thread (a stderr copier), which a
    cursor's close could stall for as long as the source takes."""
    if in_call() or threading.current_thread() is not threading.main_thread():
        _ORPHANS.put(dispatcher)
    else:
        _close_quietly(dispatcher)


def _close_orphans() -> None:
    while True:
        try:
            dispatcher = _ORPHANS.get_nowait()
        except queue.Empty:
            return
        _close_quietly(dispatcher)


def _close_quietly(dispatcher: Dispatcher) -> None:
    """Close and log what closing reported: nobody is left to return it to."""
    for issue in dispatcher.close():
        log.warning("%s: %s", issue.code, issue.message)


atexit.register(_close_orphans)


class RunStore(Protocol):
    """Run history (implemented by the `runs` module). `params` arrive already sanitized
    (secret fields and binds redacted); in-process values never reach the store."""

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
    ) -> None: ...

    def finished(self, result: DispatchResult) -> None: ...

    def cancelled(self, run_id: str, reason: str) -> None: ...

    def imported(self, records: Sequence[Mapping[str, Any]], parent_run_id: str) -> None:
        """Runs that ran in a runtime (records from `BufferedRunStore`, sanitized there),
        recorded under `parent_run_id` as if they had run here."""
        ...


class NullRunStore:
    """Records nothing (tests, tenant commands)."""

    def started(self, **run: Any) -> None:
        pass

    def finished(self, result: DispatchResult) -> None:
        pass

    def cancelled(self, run_id: str, reason: str) -> None:
        pass

    def imported(self, records: Sequence[Mapping[str, Any]], parent_run_id: str) -> None:
        pass


@dataclass(frozen=True)
class OperationInfo:
    name: str
    module: str
    safety_tier: SafetyTier
    help: str
    params_cls: type[Params]
    needs_tenant: bool
    dry_run: bool  # params_cls takes `dry_run`
    hidden: bool = False  # module-only operation
    runs_in: RunsIn = "main"
    returns_value: bool = False  # a fetch: the value (a table) is the result
    opens_cursor: bool = False  # fetch_many: the value is a cursor's first batch
    value_required: str | None = None  # the handler's hint: it needs a value (never the CLI's)
    previews: bool = False  # the value is a preview table shown after the report


def operation_info(h: type[Handler]) -> OperationInfo:
    return OperationInfo(
        h.name,
        h.module,
        h.safety_tier,
        next(iter((h.__doc__ or "").strip().splitlines()), ""),
        h.params_cls,
        h.needs_tenant,
        any(f.name == "dry_run" for f in dataclasses.fields(h.params_cls)),
        h.hidden,
        h.runs_in,
        h.returns_value,
        h.opens_cursor,
        h.value_required,
        h.previews,
    )


@dataclass(frozen=True)
class _CursorRun:
    """An open cursor's run, finished when the cursor closes."""

    run_id: str
    operation: str
    history_keys: tuple[str, ...]
    record: bool
    execution: Mapping[str, Any]  # how the executor ran the call that opened it


def _err(category: ErrorCategory, code: str, message: str, hint: str) -> DeboxError:
    return DeboxError(category, code, message, hint)


def _child_only(cls: type[Handler]) -> DeboxError:
    return _err(
        ErrorCategory.PERMISSION,
        "CHILD_ONLY",
        f"{cls.name} is run by debox itself when it needs to, not called directly",
        f"Nothing to do here. See what you can run: debox {cls.module} --help",
    )


# operations that moved to another name, with the one to use: an old name says where it
# went before any close name is guessed (storage.write_file is close to write_parquet, and
# takes bytes, not a table)
MOVED_OPERATIONS: Mapping[str, str] = MappingProxyType({"storage.write_parquet": "files.write"})
# how to call the new name from Python, where it takes its data first
_CALLED = {"files.write": "s.files.write(table, ...)"}


def moved_hint(operation: str) -> str | None:
    """Where `operation` went, if it moved (`MOVED_OPERATIONS`): the hint the Dispatcher, the
    CLI and the facade give it; None for any other name."""
    to = MOVED_OPERATIONS.get(operation)
    if to is None:
        return None
    called = _CALLED.get(to)
    return f"{operation} moved: use {to}" + (f" ({called})" if called else "")


def missing_value(operation: str, hint: str | None) -> DeboxError:
    """VALUE_REQUIRED: `operation` takes its data as the call's value and has none; `hint`
    is its handler's `value_required`. The CLI refuses with it before prompting (it never
    has a value to give)."""
    return _err(
        ErrorCategory.INVALID_INPUT,
        "VALUE_REQUIRED",
        f"{operation} takes its data as the call's value, and none was given",
        hint or "Pass the data as `value=` from Python.",
    )


def _no_executor(cls: type[Handler] | None) -> DeboxError:
    what = f"{cls.name} runs" if cls else "this operation runs"
    return _err(
        ErrorCategory.UNSUPPORTED,
        "NO_EXECUTOR",
        f"{what} in a runtime, and no module here provides one",
        "Run it from a session that has an executor: use debox.session(), which registers "
        "runtimes (in a test, debox.testing.inline_session).",
    )


class Dispatcher:
    def __init__(
        self,
        tenant: TenantContext | None,
        configs: Mapping[str, ModuleConfig],
        run_store: RunStore,
        *,
        grants: Grants | None = None,
    ) -> None:
        self.tenant = tenant
        self.session_id = new_id()
        self._configs = dict(configs)
        self._store = run_store
        self._grants = grants  # worker mode: inside a runtime, for one ticket
        self._executor: Executor | None = None
        self._lock = threading.RLock()
        self._specs: dict[str, ModuleSpec] = {}
        self._ops: dict[str, type[Handler]] = {}
        self._ready: dict[str, Handler] = {}
        self._started: list[Handler] = []  # every handler whose init ran, in start order
        self._failed: dict[str, Handler] = {}  # last failed init per operation
        self._cursors: dict[str, _CursorRun] = {}  # open cursors (fetch_many) by id
        # cursors their owner dropped (or their executor ended), closed at the next safe
        # point (a finalizer only queues), with why when the executor gave a reason
        self._released: queue.SimpleQueue[tuple[str, Issue | None]] = queue.SimpleQueue()
        self._ended: OrderedDict[str, Issue] = OrderedDict()  # why: what a later step gets
        self._runs: ContextVar[tuple[str, ...]] = ContextVar(f"debox-runs-{id(self)}", default=())
        self._closed = False

    # -- registry ---------------------------------------------------------------------

    def register(self, spec: ModuleSpec) -> None:
        with self._lock:
            if spec.name == SESSION_CALLER:  # a module by that name could act as the session
                raise _err(
                    ErrorCategory.INTERNAL,
                    "MODULE_NAME_RESERVED",
                    f"no module may be named {SESSION_CALLER!r}",
                    f"`{SESSION_CALLER}` is the caller of what a session runs for itself "
                    "(its temp sweep); give the module another name.",
                )
            if spec.name in self._specs:
                raise _err(
                    ErrorCategory.INTERNAL,
                    "MODULE_EXISTS",
                    f"module {spec.name!r} is already registered",
                    "Register each module once per dispatcher.",
                )
            if spec.executor is not None:
                holder = self.executor_module()
                if holder is not None:
                    raise _err(
                        ErrorCategory.INTERNAL,
                        "EXECUTOR_EXISTS",
                        f"module {spec.name!r} provides an executor, but {holder!r} already does",
                        f"Only one module may provide the executor; `{holder}` already has it. "
                        f"Remove it from `{spec.name}`.",
                    )
            _check_connector_defaults(spec)
            cfg = self._configs.get(spec.name)
            if cfg is not None and not isinstance(cfg, spec.config_cls):
                raise _err(
                    ErrorCategory.INVALID_INPUT,
                    "INVALID_CONFIG",
                    f"config for module {spec.name!r} is a {type(cfg).__name__}",
                    f"Pass a {spec.config_cls.__name__} for module `{spec.name}`.",
                )
            names = set()
            for h in spec.handlers:
                if getattr(h, "module", None) != spec.name:
                    raise _err(
                        ErrorCategory.INTERNAL,
                        "HANDLER_MODULE_MISMATCH",
                        f"handler {h.__name__} has module {getattr(h, 'module', None)!r}",
                        f"Set `module = {spec.name!r}` on {h.__name__}.",
                    )
                if getattr(h, "safety_tier", None) not in SAFETY_TIERS:
                    raise _err(
                        ErrorCategory.INTERNAL,
                        "INVALID_SAFETY_TIER",
                        f"handler {h.__name__} has safety_tier {getattr(h, 'safety_tier', None)!r}",
                        f"Set `safety_tier` to one of: {', '.join(SAFETY_TIERS)}.",
                    )
                if getattr(h, "runs_in", None) not in RUNS_IN:
                    raise _err(
                        ErrorCategory.INTERNAL,
                        "INVALID_RUNS_IN",
                        f"handler {h.__name__} has runs_in {getattr(h, 'runs_in', None)!r}",
                        f"Set `runs_in` to one of: {', '.join(RUNS_IN)}.",
                    )
                clash = global_flag_clashes(h.params_cls)
                if clash:
                    flag = "--" + clash[0].rstrip("_")
                    raise _err(
                        ErrorCategory.INTERNAL,
                        "PARAM_NAME_RESERVED",
                        f"{h.name} has a param `{clash[0]}`, which the CLI would read as its "
                        f"global {flag} flag",
                        f"Rename `{clash[0]}` in {h.params_cls.__name__} (e.g. "
                        f"`{clash[0].rstrip('_')}_name`). The CLI keeps "
                        + ", ".join("--" + n for n in GLOBAL_FLAG_NAMES)
                        + "; only an option block (a Config field) may share one of these "
                        "names, and the CLI shows it as --<name>-opts.",
                    )
                if h.name in self._ops or h.name in names:
                    raise _err(
                        ErrorCategory.INTERNAL,
                        "OPERATION_EXISTS",
                        f"operation {h.name!r} is already registered",
                        "Give each handler a unique `<module>.<operation>` name.",
                    )
                names.add(h.name)
            self._specs[spec.name] = spec
            self._ops.update({h.name: h for h in spec.handlers})

    def modules(self) -> list[ModuleSpec]:
        """Every registered module's spec (storage reads `owns_scope` from it)."""
        with self._lock:
            return list(self._specs.values())

    def executor_module(self) -> str | None:
        """The name of the module whose spec provides the executor, if any."""
        with self._lock:
            return next((s.name for s in self._specs.values() if s.executor is not None), None)

    def handler_for(self, operation: str) -> type[Handler]:
        """The handler class of `operation`; raises UNKNOWN_OPERATION (with a suggestion),
        or NOT_GRANTED in worker mode."""
        self._check_open()
        cls = self._ops.get(operation)
        if cls is None:
            raise self._unknown(operation, None)
        return cls

    def _context_for(self, module: str) -> HandlerContext:
        """A context for `module` (its config, this tenant), for planning on its behalf.
        Private to debox.dispatch (the planner and the executor): a context dispatches as its
        module, so handing one out would let any code act as any module."""
        with self._lock:
            spec = self._specs.get(module)
            if spec is None:
                near = difflib.get_close_matches(module, sorted(self._specs), n=1)
                raise _err(
                    ErrorCategory.NOT_FOUND,
                    "UNKNOWN_MODULE",
                    f"unknown module {module!r}",
                    (f"Did you mean `{near[0]}`? " if near else "")
                    + f"Modules: {', '.join(sorted(self._specs)) or '(none registered)'}.",
                )
            config = self._configs.get(module) or spec.config_cls()
        return HandlerContext(self.tenant, config, module, self)

    def operations(self) -> list[OperationInfo]:
        """Every registered operation with its one-line help (for the CLI and completion)."""
        with self._lock:
            return [operation_info(h) for _, h in sorted(self._ops.items())]

    # -- dispatch ---------------------------------------------------------------------

    def dispatch(
        self, operation: str, /, value: Any = None, *, from_cli: bool = False, **raw: Any
    ) -> DispatchResult:
        """Run `operation` with keyword params. `value` is in-process input (e.g. an Arrow
        table) that is never recorded. Never raises DeboxError: failures are in the result.

        Top-level calls have no caller; only child dispatch (`HandlerContext.dispatch`, from
        the context a handler was given) sets one, and nothing public makes a context for
        another module, so a caller cannot be forged from outside a handler."""
        if self._grants is None and not self._runs.get():  # top level: a safe point
            if not in_call():  # another dispatcher's call is not one
                _close_orphans()
            self._drain()
        return self._dispatch(operation, value, None, None, from_cli, raw)

    def session_call(self, operation: str, /, **raw: Any) -> DispatchResult:
        """Run a child-only operation for the session itself (its temp sweep), with the
        caller `session`. Anything else is refused: call `dispatch` for it. Never raises."""
        cls = self._ops.get(operation)
        if cls is not None and not cls.child_only:
            err = _err(
                ErrorCategory.INTERNAL,
                "NOT_CHILD_ONLY",
                f"{operation} is not a child-only operation",
                "session_call runs child-only operations only; run it with dispatch().",
            )
            return DispatchResult(
                new_id(), operation, Status.FAILED, errors=(Issue.from_error(err),)
            )
        return self._child(SESSION_CALLER, operation, None, raw)

    def _dispatch(
        self,
        operation: str,
        value: Any,
        caller: str | None,
        parent_run_id: str | None,
        from_cli: bool,
        raw: dict[str, Any],
    ) -> DispatchResult:
        ticket_call = self._grants is not None and caller is None  # main records this run
        run_id = self._grants.run_id if ticket_call else new_id()
        runs = self._runs.get()
        try:
            cls = self._preflight(operation, depth=len(runs), caller=caller)
            if ticket_call:
                self._ticket_call(cls, operation)
                caller = self._grants.caller  # as main called it: parsed and seen the same
            elif self._grants is not None:
                self._granted(cls, caller, operation, None)  # before params: a clearer refusal
            if cls.child_only and caller is None:
                raise _child_only(cls)
            params = parse(cls.params_cls, raw, from_cli=from_cli, caller=caller)
            if cls.value_required and value is None and caller is None and self._grants is None:
                raise missing_value(cls.name, cls.value_required)
            if self._grants is not None and not ticket_call:
                self._granted(cls, caller, operation, params)
        except DeboxError as exc:
            return DispatchResult(run_id, operation, Status.FAILED, errors=(Issue.from_error(exc),))
        planned = self._grants.planned if self._grants is not None else None
        request = Request(run_id, operation, params, value, caller, parent_run_id, planned)
        record = cls.recorded and not ticket_call
        note = None
        if record:
            note = self._record(
                "started",
                run_id=run_id,
                operation=operation,
                module=cls.module,
                safety_tier=cls.safety_tier,
                caller=caller,
                parent_run_id=parent_run_id,
                environment=self.tenant.environment if self.tenant else None,
                params=sanitize(params),
            )
        token = self._runs.set((*runs, run_id))
        calling = _IN_CALL.set(_IN_CALL.get() + 1)
        try:
            try:
                outcome = self._run(cls, request)
                if not isinstance(outcome, Outcome):
                    raise TypeError("on_handle must return an Outcome")
            except DeboxError as exc:
                outcome = Outcome(Status.FAILED, errors=(Issue.from_error(exc),))
            except Exception as exc:  # a bug in a handler: report the type only
                outcome = Outcome(Status.FAILED, errors=(unexpected(exc, operation, run_id),))
            executed = cls.runs_in == "runtime" and self._grants is None
            if executed and cls.opens_cursor:
                outcome = _cursor_outcome(outcome, outcome.cursor or run_id)
            execution = _execution(outcome) if executed else {}
            result = _result(run_id, operation, outcome, execution)
            keys = cls.history_keys
            if executed and outcome.cursor is not None:  # its run goes on until it closes
                with self._lock:
                    self._cursors[outcome.cursor] = _CursorRun(
                        run_id, operation, keys, record, execution
                    )
            elif record:
                note = self._finish(result, keys, execution) or note
            if note:
                result = dataclasses.replace(result, warnings=(*result.warnings, note))
            return result
        except BaseException as exc:  # Ctrl-C, SIGTERM: the run did not finish
            if record:
                self._record("cancelled", run_id, type(exc).__name__)
            raise
        finally:
            _IN_CALL.reset(calling)
            self._runs.reset(token)

    def _child(
        self, module: str, operation: str, value: Any, params: dict[str, Any]
    ) -> DispatchResult:
        runs = self._runs.get()
        parent = runs[-1] if runs else None
        return self._dispatch(operation, value, module, parent, False, params)

    def _run(self, cls: type[Handler], request: Request) -> Outcome:
        if cls.runs_in == "runtime" and self._grants is None:
            call = RuntimeCall(request, cls, dict(self._configs))
            return self._executor_for_call().execute(call)
        return self._acquire(cls).handle(request)

    def _executor_for_call(self) -> Executor:
        """The executor, built on the first runtime call from its module's context."""
        with self._lock:
            self._check_open()
            if self._executor is None:
                module = self.executor_module()
                if module is None:  # preflight checked; only a racing registry gets here
                    raise _no_executor(None)
                self._executor = self._specs[module].executor(self._context_for(module))
            return self._executor

    def _ticket_call(self, cls: type[Handler], operation: str) -> None:
        """Worker mode: the only top-level call is the ticket's own runtime operation (a
        main-side stand-in never runs as one)."""
        grants = self._grants
        if operation != grants.operation or cls.runs_in != "runtime":
            raise not_granted(grants.module, operation)

    def _granted(
        self, cls: type[Handler], caller: str, operation: str, params: Params | None
    ) -> None:
        """Worker mode: refuse a child call the ticket does not allow (NOT_GRANTED). A child
        runs a runtime handler only as a granted `child`, and a main-side stand-in only as a
        granted answer or deferred write. Without params, only the name is checked."""
        grants = self._grants
        if params is None:
            if not grants.names(caller, operation):
                raise not_granted(caller, operation)
        else:
            call = call_of(caller, operation, params)
            kind = grants.match(call.module, call.operation, call.params)
            if (kind == "child") != (cls.runs_in == "runtime"):
                raise not_granted(caller, operation)

    def _check_open(self) -> None:
        if self._closed:
            raise _err(
                ErrorCategory.INTERNAL,
                "DISPATCHER_CLOSED",
                "this dispatcher has been closed",
                "Open a new session.",
            )

    def _preflight(self, operation: str, depth: int, caller: str | None = None) -> type[Handler]:
        self._check_open()
        cls = self._ops.get(operation)
        if cls is None:
            raise self._unknown(operation, caller)
        if cls.needs_tenant and self.tenant is None:
            raise tenant_required(sorted(tenant_statuses(debox_home())))
        if cls.needs_tenant and self.tenant.archived and cls.safety_tier != "S0":
            raise tenant_archived(self.tenant.name, operation)
        if depth > MAX_DEPTH:
            raise _err(
                ErrorCategory.INTERNAL,
                "DISPATCH_TOO_DEEP",
                f"{operation}: child dispatch nested deeper than {MAX_DEPTH}",
                "An operation probably calls itself in a cycle; check its child dispatches.",
            )
        if cls.runs_in == "runtime" and self._grants is None and self.executor_module() is None:
            raise _no_executor(cls)
        return cls

    def _unknown(self, operation: str, caller: str | None) -> DeboxError:
        if self._grants is not None:  # a runtime has only what the ticket needs
            return not_granted(caller or self._grants.module, operation)
        moved = moved_hint(operation)
        if moved is not None:
            return _err(
                ErrorCategory.NOT_FOUND,
                "UNKNOWN_OPERATION",
                f"unknown operation {operation!r}",
                moved,
            )
        mod = operation.split(".")[0]
        names = sorted(self._ops)
        mods = sorted({n.split(".")[0] for n in names})
        ops = [n for n in names if n.split(".")[0] == mod]
        # within the module first, then over every full name ("bb.child", "echo")
        near = difflib.get_close_matches(operation, ops, n=1) or difflib.get_close_matches(
            operation, names, n=1
        )
        listing = (
            f"Operations in `{mod}`: {', '.join(ops)}."
            if ops
            else f"Modules: {', '.join(mods) or '(none registered)'}."
        )
        return _err(
            ErrorCategory.NOT_FOUND,
            "UNKNOWN_OPERATION",
            f"unknown operation {operation!r}",
            (f"Did you mean `{near[0]}`? " if near else "") + listing,
        )

    def _acquire(self, cls: type[Handler]) -> Handler:
        """The handler for `cls`, initialized on first use. A failed init is retried on the
        next dispatch with a fresh instance; the failed one is still shut down at close()."""
        # shortcut: one dispatcher lock is held during on_init, so a slow init blocks other
        # threads, and an init that waits on a thread which dispatches deadlocks; upgrade to
        # per-operation init locks when sessions are used from several threads.
        with self._lock:
            self._check_open()  # close() may have run since preflight
            handler = self._ready.get(cls.name)
            if handler is not None:
                return handler
            failed = self._failed.pop(cls.name, None)
            if failed is not None:  # retry: release the previous failed attempt first
                self._started.remove(failed)
                try:
                    failed.shutdown()
                except Exception as exc:
                    log.warning("shutdown of failed %s: %s", cls.name, type(exc).__name__)
            config = self._configs.get(cls.module)
            if config is None:
                config = self._specs[cls.module].config_cls()
            handler = cls()
            self._started.append(handler)
            try:
                handler.init(HandlerContext(self.tenant, config, cls.module, self))
            except DeboxError:
                self._failed[cls.name] = handler
                raise
            except Exception as exc:
                self._failed[cls.name] = handler
                _debug_trace(exc, cls.name, "init")
                raise _err(
                    ErrorCategory.INTERNAL,
                    "HANDLER_INIT_FAILED",
                    f"{type(exc).__name__} while starting {cls.name}",
                    "Check the module's config and drivers (debox doctor), then retry.",
                ) from exc
            self._ready[cls.name] = handler
            return handler

    def _record(self, event: str, *args: Any, **kwargs: Any) -> Issue | None:
        """Write one run event; a failure becomes a note on the result, never an error."""
        try:
            getattr(self._store, event)(*args, **kwargs)
            return None
        except Exception as exc:  # history must never break the run itself
            why = exc.code if isinstance(exc, DeboxError) else type(exc).__name__
            log.warning("run history: %s failed (%s)", event, why)
            hint = (
                "Another debox process is writing the run history; later runs are recorded "
                "once it is free (see them with: debox runs list)."
                if why == "CATALOG_BUSY"
                else "Check free disk space and permissions of the tenant's catalogs folder; "
                "debox doctor checks the run history."
            )
            return Issue(
                "RUN_NOT_RECORDED",
                f"the operation ran, but its run history was not saved ({why})",
                hint,
            )

    def record_imported(
        self, records: Sequence[Mapping[str, Any]], parent_run_id: str
    ) -> Issue | None:
        """Record runs that ran in a runtime under `parent_run_id`; a failing store gives a
        RUN_NOT_RECORDED note instead of an error."""
        if not records:
            return None
        return self._record("imported", [dict(r) for r in records], parent_run_id)

    def _finish(
        self,
        result: DispatchResult,
        history_keys: tuple[str, ...],
        execution: Mapping[str, Any],
    ) -> Issue | None:
        kept = _for_history(result, history_keys, execution)
        failed = self._record("finished", kept)
        if failed:  # once more: a short lock should not leave the row `running`
            failed = self._record("finished", kept)
        return failed

    # -- cursors ----------------------------------------------------------------------

    def next_batch(self, cursor_id: str, size: int | None = None) -> DispatchResult:
        """The next batch of an open cursor (its id is its fetch_many run's id): up to
        `size` rows, default the cursor's own size, in `value`. Not a run of its own: the
        batch that empties the cursor closes it and finishes its run. Never raises."""
        self._drain()
        return self._cursor_step(cursor_id, size, close=False)

    def close_cursor(self, cursor_id: str) -> DispatchResult:
        """Close an open cursor: its source is cancelled, its effects applied and its run
        finished. Never raises; an id that is not open gives CURSOR_NOT_FOUND."""
        self._drain()
        return self._cursor_step(cursor_id, None, close=True)

    def release_cursor(self, cursor_id: str, reason: Issue | None = None) -> None:
        """A cursor's owner dropped it, or its executor ended it on its own: close it at the
        next safe point (a top-level dispatch, `next_batch`, `close_cursor` or `close()`).
        Only queues the id, so it is safe in a finalizer, which can run in the middle of
        anything (the cyclic GC), and on any thread (a runtime's idle watch). `reason` (a
        CURSOR_NOT_FOUND issue saying why) is what a later step on the id gets."""
        self._released.put((cursor_id, reason))

    def _drain(self) -> None:
        """Close the cursors released since the last safe point; log what their closes
        reported (codes and safe messages: there is no caller to return them to)."""
        for cursor_id, issue in self._close_released():
            log.warning(
                "released cursor %s closed with %s: %s; see: debox runs show %s",
                cursor_id,
                issue.code,
                issue.message,
                cursor_id,
            )

    def _close_released(self) -> list[tuple[str, Issue]]:
        problems: list[tuple[str, Issue]] = []
        while True:
            try:
                cursor_id, reason = self._released.get_nowait()
            except queue.Empty:
                return problems
            closed = self._close_open(cursor_id)
            if closed is None:  # closed already (its last batch, its owner, the session)
                continue
            if reason is not None:
                self._remember(cursor_id, reason)
            problems += [(cursor_id, issue) for issue in _problems(closed)]

    def _remember(self, cursor_id: str, reason: Issue) -> None:
        with self._lock:
            self._ended[cursor_id] = reason
            while len(self._ended) > ENDED_KEPT:
                self._ended.popitem(last=False)

    def _close_open(self, cursor_id: str) -> DispatchResult | None:
        """Close the cursor if it is still open: what its close gave, or None when it was not
        open (a safe point's close of a cursor that closed meanwhile reports nothing)."""
        with self._lock:  # a close takes the cursor at once: no second close finishes its run
            cursor = self._cursors.pop(cursor_id, None)
        return None if cursor is None else self._step_open(cursor, cursor_id, None, close=True)

    def _cursor_step(self, cursor_id: str, size: int | None, close: bool) -> DispatchResult:
        with self._lock:  # a close takes the cursor at once: no second close finishes its run
            cursor = self._cursors.pop(cursor_id, None) if close else self._cursors.get(cursor_id)
        if cursor is None:
            with self._lock:  # why it ended, when its executor said
                why = self._ended.get(cursor_id) or Issue.from_error(cursor_not_found(cursor_id))
            step = "close_cursor" if close else "next_batch"
            return DispatchResult(new_id(), step, Status.FAILED, errors=(why,))
        return self._step_open(cursor, cursor_id, size, close)

    def _step_open(
        self, cursor: _CursorRun, cursor_id: str, size: int | None, close: bool
    ) -> DispatchResult:
        """One step of cursor `cursor`, open when it was looked up (a close has taken it out
        of the open cursors already, so no second close finishes its run)."""
        step = "close_cursor" if close else "next_batch"
        if size is not None and (type(size) is not int or size < 1):
            err = _err(
                ErrorCategory.INVALID_INPUT,
                "INVALID_PARAMS",
                f"{step}: `size` must be a whole number of 1 or more",
                "Pass size=1 or more, or leave it out for the cursor's own size.",
            )
            return DispatchResult(
                cursor.run_id, cursor.operation, Status.FAILED, errors=(Issue.from_error(err),)
            )
        token = self._runs.set((cursor.run_id,))  # effects are recorded under the cursor's run
        calling = _IN_CALL.set(_IN_CALL.get() + 1)
        try:
            outcome = self._executor_step(cursor, cursor_id, size, close)
        except BaseException as exc:  # Ctrl-C: the executor abandoned the cursor
            with self._lock:
                self._cursors.pop(cursor_id, None)
            if cursor.record:
                self._record("cancelled", cursor.run_id, type(exc).__name__)
            raise
        finally:
            _IN_CALL.reset(calling)
            self._runs.reset(token)
        stepped = _cursor_outcome(outcome, cursor_id)
        result = _result(cursor.run_id, cursor.operation, stepped, cursor.execution)
        if not close:
            if outcome.cursor is not None:
                return result
            with self._lock:  # the batch closed it; a close that took it finishes the run
                if self._cursors.pop(cursor_id, None) is None:
                    return result
        note = (
            self._finish(result, cursor.history_keys, cursor.execution) if cursor.record else None
        )
        if note:
            result = dataclasses.replace(result, warnings=(*result.warnings, note))
        return result

    def _executor_step(
        self, cursor: _CursorRun, cursor_id: str, size: int | None, close: bool
    ) -> Outcome:
        """One step of an open cursor in the executor; a failure closes the cursor."""
        executor = self._executor
        try:
            if executor is None:  # only a cursor opened through it is ever open
                raise cursor_not_found(cursor_id)
            if close:
                return executor.close_cursor(cursor_id)
            return executor.next_batch(cursor_id, size)
        except DeboxError as exc:
            return Outcome(Status.FAILED, errors=(Issue.from_error(exc),))
        except Exception as exc:  # a bug in the executor: report the type only
            return Outcome(
                Status.FAILED, errors=(unexpected(exc, cursor.operation, cursor.run_id),)
            )

    def close_cursors(self) -> list[Issue]:
        """Close every open cursor now (a session closing: their temp scopes can go after
        this); what their closes reported. `close()` does this too."""
        return self._close_cursors()

    def _close_cursors(self) -> list[Issue]:
        """Close every cursor still open (closing the dispatcher), released ones first; what
        their closes reported, errors and warnings, becomes problems."""
        problems = [issue for _, issue in self._close_released()]
        interrupted: BaseException | None = None
        with self._lock:
            open_ids = list(self._cursors)
        for cursor_id in open_ids:
            try:
                closed = self._close_open(cursor_id)
                problems += _problems(closed) if closed is not None else ()
            except BaseException as exc:  # Ctrl-C: still close the rest, then re-raise
                interrupted = interrupted or exc
        if interrupted is not None:
            raise interrupted
        return problems

    # -- shutdown ---------------------------------------------------------------------

    def close(self) -> list[Issue]:
        """Close open cursors, then the executor, then shut down every started handler,
        newest first. Idempotent; returns problems."""
        problems: list[Issue] = []
        interrupted: BaseException | None = None
        try:  # while still open: closing a cursor applies its effects through here
            problems += self._close_cursors()
        except BaseException as exc:  # Ctrl-C: still close the rest, then re-raise
            interrupted = exc
        with self._lock:
            self._closed = True
            executor, self._executor = self._executor, None
            handlers, self._started = self._started[::-1], []
            self._ready.clear()
            self._failed.clear()
            self._cursors.clear()
        if executor is not None:
            try:
                executor.close()
            except Exception as exc:
                problems.append(
                    Issue(
                        "SHUTDOWN_FAILED",
                        f"executor: {type(exc).__name__} during shutdown",
                        "Runtime processes may still run; restart the process if they stay.",
                        ErrorCategory.INTERNAL,
                    )
                )
            except BaseException as exc:  # Ctrl-C: still shut down the handlers, then re-raise
                interrupted = interrupted or exc
        for h in handlers:
            try:
                h.shutdown()
            except Exception as exc:
                problems.append(
                    Issue(
                        "SHUTDOWN_FAILED",
                        f"{h.name}: {type(exc).__name__} during shutdown",
                        "Resources may still be open; restart the process if files stay locked.",
                        ErrorCategory.INTERNAL,
                    )
                )
            except BaseException as exc:  # Ctrl-C: still shut down the rest, then re-raise
                interrupted = interrupted or exc
        if interrupted is not None:
            raise interrupted
        return problems

    def __enter__(self) -> Dispatcher:
        return self

    def __exit__(self, *exc_info: object) -> None:
        for issue in self.close():
            log.warning("%s", issue.message)


def unexpected(exc: BaseException, operation: str, run_id: str) -> Issue:
    """A bug's error, safe to persist: the exception type only (driver messages can carry
    DSNs or bound values), and its trace on stderr with DEBOX_DEBUG=1."""
    _debug_trace(exc, operation, run_id)
    return Issue(
        "UNEXPECTED_ERROR",
        f"{type(exc).__name__} in {operation}",
        f"This is a bug in debox; report it with run id {run_id}.",
        ErrorCategory.INTERNAL,
    )


def _problems(closed: DispatchResult) -> tuple[Issue, ...]:
    """What closing a cursor reported: its errors, then its warnings."""
    return (*closed.errors, *closed.warnings)


def _cursor_outcome(outcome: Outcome, cursor_id: str) -> Outcome:
    """A cursor call's outcome with the cursor's id and whether it is done (closed)."""
    report = {**outcome.report, "cursor": cursor_id, "done": outcome.cursor is None}
    return dataclasses.replace(outcome, report=report)


def _debug_trace(exc: BaseException, operation: str, run_id: str) -> None:
    """With DEBOX_DEBUG=1, print where an unexpected error happened: file:line and function
    names only, never the exception message or locals (they can carry secrets)."""
    if not debugging():
        return
    lines = [f"debox: {type(exc).__name__} in {operation} (run {run_id})"]
    lines += [
        f"  {f.filename}:{f.lineno} in {f.name}" for f in traceback.extract_tb(exc.__traceback__)
    ]
    print("\n".join(lines), file=sys.stderr)


def _for_history(
    result: DispatchResult, keys: tuple[str, ...], execution: Mapping[str, Any]
) -> DispatchResult:
    """The result as run history may keep it: only the handler's `history_keys` of the
    report and how an executor ran it (`execution`: its values, even where the handler's
    report has a key of the same name), and only short scalars (reports can quote file
    lines, paths and values)."""

    def short(v: Any) -> bool:
        return (
            v is None
            or isinstance(v, bool | int | float)
            or (isinstance(v, str) and len(v) <= HISTORY_TEXT_MAX)
        )

    report = {k: result.report[k] for k in keys if k in result.report and short(result.report[k])}
    report |= {k: v for k, v in execution.items() if short(v)}
    metrics = {k: v for k, v in result.metrics.items() if isinstance(v, bool | int | float)}
    return dataclasses.replace(result, report=report, metrics=metrics)


def _execution(outcome: Outcome) -> dict[str, Any]:
    """How the executor ran the call: its `EXECUTOR_HISTORY_KEYS`, nothing else."""
    return {k: outcome.execution[k] for k in EXECUTOR_HISTORY_KEYS if k in outcome.execution}


def _result(
    run_id: str, operation: str, o: Outcome, execution: Mapping[str, Any] | None = None
) -> DispatchResult:
    errors = o.errors
    if o.status is Status.FAILED and not errors:
        errors = (
            Issue(
                "FAILED_WITHOUT_ERROR",
                f"{operation} failed without saying why",
                f"This is a bug in debox; report it with run id {run_id}.",
                ErrorCategory.INTERNAL,
            ),
        )
    # never over a key of the handler's own: history has the executor's value
    added = {k: v for k, v in (execution or {}).items() if k not in o.report}
    return DispatchResult(
        run_id,
        operation,
        o.status,
        report={**o.report, **added},
        warnings=o.warnings,
        errors=errors,
        metrics=o.metrics,
        value=o.value,
        classification=o.classification,
        artifacts=o.artifacts,
        executor_keys=tuple(added),
    )


def _check_connector_defaults(spec: ModuleSpec) -> None:
    """Every connector config field has a default: a profile's `connector` values are tuning
    knobs it may leave out, and connection details (host, service) go in its settings."""
    for platform, cls in spec.connector_configs.items():
        missing = fields_without_default(cls)
        if missing:
            raise _err(
                ErrorCategory.INTERNAL,
                "CONNECTOR_FIELD_WITHOUT_DEFAULT",
                f"module {spec.name!r}, platform {platform!r}: {cls.__name__} has no default "
                "for " + ", ".join(f"`{m}`" for m in missing),
                "Give each connector field a default: a profile may leave every connector "
                "value out. Put connection details (host, service, user) in the profile's "
                "settings instead.",
            )
