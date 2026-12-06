"""The planner: what main works out before a call runs in a runtime.

Main runs a runtime operation's `plan(params, planner)` hook and collects four things into a
`Plan`: the features the runtime must install, answers to questions asked now (`ask`,
`profile`), child calls the runtime may run (`child`) and writes to apply later (`defer`).
`Plan.ticket(...)` turns it into the single-use `Ticket` handed to the runtime.

Secrets: `profile` fetches a connection's secret as an `Answer` for the ticket. No `repr`
here shows answers, params or reports, and error messages never carry values. Explain mode
(`Planner.for_explain`) plans without fetching secrets and without side effects.
"""

from __future__ import annotations

import dataclasses
import types
import typing
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import PurePath
from typing import Any

from debox.contracts import Answer, Call, DeferredGrant, Ticket
from debox.core.config import check_type
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.params import Params, parse
from debox.runtime.handler import Handler, HandlerContext

FOLDER_WRITE = "storage.write_file"  # the one operation a `path_under` grant can allow


def to_json(value: Any, what: str = "a value") -> Any:
    """`value` with JSON types only: mappings, lists (from tuples and sorted sets), paths as
    text. Any other type than None, bool, int, float and str is refused with NOT_JSON, naming
    the type (never the value, which may be sensitive); `what` says where it was found."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Mapping):
        return {str(k): to_json(v, what) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):  # sorted: the same call always has the same key
        return sorted((to_json(v, what) for v in value), key=repr)
    if isinstance(value, (list, tuple)):
        return [to_json(v, what) for v in value]
    if isinstance(value, PurePath):
        return str(value)
    raise DeboxError(
        ErrorCategory.INVALID_INPUT,
        "NOT_JSON",
        f"{what} holds a {type(value).__name__}, which JSON cannot carry",
        "Reports and params that cross to a runtime hold JSON values only: text, numbers, "
        "booleans, None, lists and dicts (paths become text). Convert dates, decimals and "
        "bytes to text first.",
    )


def fields_to_json(obj: Any) -> dict[str, Any]:
    """Every field of a dataclass instance (Params, a Config), defaults too, as JSON values."""
    return to_json(dataclasses.asdict(obj))


def fields_from_json(cls: type, data: Mapping[str, Any]) -> dict[str, Any]:
    """The inverse of `fields_to_json` for dataclass `cls`: lists back to the tuples and sets
    its fields declare, text back to paths, objects back to nested dataclasses. Unknown keys
    and values that fit nothing pass through, so `parse` reports them."""
    hints = typing.get_type_hints(cls)
    return {k: _revive(v, hints[k]) if k in hints else v for k, v in data.items()}


def _revive(value: Any, annotation: Any) -> Any:
    if check_type(value, annotation):
        return value
    union = typing.get_origin(annotation) in (typing.Union, types.UnionType)
    for a in typing.get_args(annotation) if union else (annotation,):
        origin, args = typing.get_origin(a) or a, typing.get_args(a)
        if isinstance(value, list) and origin in (tuple, list, set, frozenset):
            if origin is tuple and args and args[-1] is not Ellipsis:
                if len(args) != len(value):
                    continue
                items = [_revive(v, t) for v, t in zip(value, args, strict=True)]
            else:
                items = [_revive(v, args[0]) for v in value] if args else value
            candidate = origin(items)
        elif isinstance(value, dict) and dataclasses.is_dataclass(origin):
            try:
                candidate = origin(**fields_from_json(origin, value))
            except (TypeError, DeboxError):  # not this dataclass: try the next type
                continue
        elif isinstance(value, str) and isinstance(origin, type) and issubclass(origin, PurePath):
            candidate = origin(value)
        else:
            continue
        if check_type(candidate, a):
            return candidate
    return value


def ticket_params(params: Params, caller: str | None) -> dict[str, Any]:
    """The params a ticket carries, for the runtime to parse them as main did: every field
    as JSON, except the internal fields of a top-level call (`caller` None). Only a calling
    module can set those, so they hold their defaults, and a top-level parse refuses them."""
    data = fields_to_json(params)
    if caller is None:
        internal = {f.name for f in dataclasses.fields(params) if f.metadata.get("internal")}
        data = {k: v for k, v in data.items() if k not in internal}
    return data


def call_of(caller: str, operation: str, params: Params) -> Call:
    """The `Call` for `operation` made by module `caller`, with every param (defaults too) as
    JSON values. Planning and run-time grants both build calls with this, so they match."""
    return Call(caller, operation, fields_to_json(params))


def _debox_version() -> str:
    try:
        return version("debox")
    except PackageNotFoundError:  # a source tree without install
        return "0.0.0"


@dataclass(frozen=True)
class Plan:
    features: tuple[str, ...]
    answers: tuple[Answer, ...] = field(repr=False)
    children: tuple[Call, ...]
    deferred: tuple[DeferredGrant, ...] = field(repr=False)
    staged: tuple[str, ...] = ()  # files copied into the temp scope, by their path there
    runtime: str | None = None
    made_for: str | None = None
    tenant: str = ""
    environment: str = ""
    run_id: str = ""
    temp: str = ""

    def __repr__(self) -> str:  # answers can hold secrets: counts only
        return (
            f"Plan(features={self.features!r}, answers={len(self.answers)}, "
            f"children={len(self.children)}, deferred={len(self.deferred)})"
        )

    def ticket(
        self,
        *,
        operation: str,
        params: Mapping[str, Any],
        configs: Mapping[str, Mapping[str, Any]],
        value_in: str | None,
        caller: str | None = None,
    ) -> Ticket:
        return Ticket(
            ticket_id=new_id(),
            debox_version=_debox_version(),
            plugin_versions={},  # filled by the runtimes module (Task 14)
            tenant=self.tenant,
            environment=self.environment,
            run_id=self.run_id,
            operation=operation,
            params=params,
            configs=configs,
            features=self.features,
            answers=self.answers,
            children=self.children,
            deferred=self.deferred,
            temp=self.temp,
            value_in=value_in,
            runtime=self.runtime,
            caller=caller,
        )


@dataclass
class _State:
    features: dict[str, None] = field(default_factory=dict)  # ordered set
    answers: dict[str, Answer] = field(default_factory=dict)  # by Call.key()
    children: dict[str, Call] = field(default_factory=dict)
    deferred: list[DeferredGrant] = field(default_factory=list)
    staged: list[str] = field(default_factory=list)
    runtime: str | None = None
    made_for: str | None = None
    profiles: set[str] = field(default_factory=set)
    chain: list[str] = field(default_factory=list)  # operations being planned, outermost first


class Planner:
    """Collects a call's needs. `context` is the planned handler's own context: questions are
    asked as its module, so permission checks see the plugin, not main."""

    def __init__(
        self,
        context: HandlerContext,
        *,
        run_id: str,
        temp_scope: str | None,
        dry_run: bool = False,
        explain: bool = False,
    ) -> None:
        self.context = context
        self.run_id = run_id
        self.temp_scope = temp_scope
        self.dry_run = dry_run or explain  # explaining must not change anything either
        self.explain = explain
        self._state = _State()

    @classmethod
    def for_explain(cls, context: HandlerContext) -> Planner:
        return cls(context, run_id="", temp_scope=None, explain=True)

    def __repr__(self) -> str:
        return f"Planner(module={self.context.module!r}, run_id={self.run_id!r})"

    # -- building a plan ---------------------------------------------------------------

    def plan(self, handler: type[Handler], params: Params) -> Plan:
        """Plan one call: base feature, profile fields, then the handler's own `plan` hook."""
        self._plan_handler(handler, params)
        return self.finish()

    def finish(self) -> Plan:
        s = self._state
        tenant = self.context.tenant
        return Plan(
            features=tuple(s.features),
            answers=tuple(s.answers.values()),
            children=tuple(s.children.values()),
            deferred=tuple(s.deferred),
            staged=tuple(s.staged),
            runtime=s.runtime,
            made_for=s.made_for,
            tenant=tenant.name if tenant else "",
            environment=(tenant.environment or "") if tenant else "",
            run_id=self.run_id,
            temp=self.temp_scope or "",
        )

    def _plan_handler(self, handler: type[Handler], params: Params) -> None:
        chain = self._state.chain
        if handler.name in chain:
            loop = " → ".join([*chain[chain.index(handler.name) :], handler.name])
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "PLAN_CYCLE",
                f"planning {handler.name} loops back to itself",
                f"{loop}: remove the child call that loops.",
            )
        chain.append(handler.name)
        try:
            self.feature(handler.module)
            for f in dataclasses.fields(params):
                value = getattr(params, f.name)
                if f.metadata.get("complete") == "profile" and value is not None:
                    self.profile(value)
            handler.plan(params, self)
        finally:
            chain.pop()

    def _for_module(self, module: str) -> Planner:
        """A planner for a child's module that adds to this plan."""
        sub = Planner(
            self.context.dispatcher.context_for(module),
            run_id=self.run_id,
            temp_scope=self.temp_scope,
            dry_run=self.dry_run,
            explain=self.explain,
        )
        sub._state = self._state
        return sub

    # -- what a plan() hook may do -----------------------------------------------------

    def feature(self, name: str) -> None:
        self._state.features.setdefault(name, None)

    def profile(self, name: str) -> Mapping[str, Any]:
        """Resolve a connection profile (and fetch its secret, except when explaining); adds
        the `<module>[<platform>]` feature. Returns the profile's report (never the secret)."""
        report = self.ask("vault.resolve", name=name)
        if name in self._state.profiles:
            return report
        platform = report.get("platform")
        owners = [s for s in self.context.dispatcher.modules() if platform in s.connector_configs]
        if not owners:
            owned = sorted(
                {p for s in self.context.dispatcher.modules() for p in s.connector_configs}
            )
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "PROFILE_PLATFORM_UNOWNED",
                f"profile {name!r} has platform {platform!r}, which no installed plugin provides",
                "Install or enable the plugin that provides this platform, or fix the "
                "profile's platform."
                + (f" Platforms available: {', '.join(owned)}." if owned else ""),
            )
        for spec in owners:
            self.feature(f"{spec.name}[{platform}]")
        if not self.explain:
            self.ask("vault.secret", name=name)
        self._state.profiles.add(name)
        return report

    def ask(self, operation: str, **params: Any) -> Mapping[str, Any]:
        """Run `operation` now, as the plugin's module, and keep its report in the ticket."""
        _, parsed = self._parse(operation, params, main_side="ask")
        if getattr(parsed, "write", False) is True and self.dry_run:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "PLAN_WRITE_IN_DRY_RUN",
                f"{operation} would write, which a dry run or explain must not do",
                "Plan the write with `defer` instead, or leave `write=True` out of the ask.",
            )
        # stored as JSON values (a Path becomes text), as the ticket and the runtime see it
        report = to_json(
            self.context.dispatch(operation, **params).report, f"the report of {operation}"
        )
        call = call_of(self.context.module, operation, parsed)
        self._state.answers[call.key()] = Answer(call, report)
        return report

    def child(self, operation: str, **params: Any) -> None:
        """Allow the runtime to run `operation` itself, and plan it (features, profiles and
        questions) as part of this call."""
        cls, parsed = self._parse(operation, params)
        if cls.runs_in == "main":
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "NOT_A_RUNTIME_OPERATION",
                f"{operation} runs in main, so a runtime cannot run it as a child",
                "Use `ask` to run it now in main, or `defer` it as an effect.",
            )
        call = call_of(self.context.module, operation, parsed)
        self._state.children.setdefault(call.key(), call)
        self._for_module(cls.module)._plan_handler(cls, parsed)

    def defer(
        self,
        operation: str,
        *,
        path_under: str | None = None,
        allocate: Sequence[str] = (),
        **params: Any,
    ) -> Mapping[str, str]:
        """Allow the runtime to run `operation` later; returns ids it was allocated. In dry
        run nothing is recorded, but ids are still returned. `path_under` grants a folder
        instead of one path, for `storage.write_file` only."""
        _, parsed = self._parse(operation, params, main_side="defer")
        if path_under is not None and operation != FOLDER_WRITE:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "PATH_UNDER_NOT_SUPPORTED",
                f"path_under= cannot grant {operation}: a runtime could never match it",
                f"A folder grant allows only {FOLDER_WRITE}. Defer {operation} with its exact "
                f"params, or defer {FOLDER_WRITE} with path_under= for files named at run time.",
            )
        ids = {name: new_id() for name in allocate}
        if not self.dry_run:
            call = call_of(self.context.module, operation, parsed)
            self._state.deferred.append(DeferredGrant(call, path_under, ids))
        return ids

    def fetch_targets(self, params: Any) -> None:
        """Plan where a fetch with `to=` writes its rows: `dataset.write` as a child."""
        from debox.runtime.files import plan_fetch_targets

        plan_fetch_targets(self, params)

    def download_targets(self, params: Any, *, now: datetime | None = None) -> str:
        """Plan where a download writes (`FileTarget`): the scope's classification and a
        folder grant for the filled `to_dir`, which is returned. `now` (default: the local
        time) fills `{date}` and `{time}`; tests pass it to be exact."""
        from debox.runtime.files import plan_download_targets

        return plan_download_targets(self, params, now=now or datetime.now().astimezone())

    def stage(self, path: str) -> str:
        """Copy an outside file into the call's temp scope; returns its path there."""
        from debox.runtime.files import plan_stage

        inside = plan_stage(self, path)
        if not self.dry_run:
            self._state.staged.append(inside)
        return inside

    def use_runtime(self, name: str, *, made_for: str | None = None) -> None:
        """Name a runtime of its own for this call (pipelines)."""
        self._state.runtime = name
        self._state.made_for = made_for

    def _parse(
        self, operation: str, raw: dict[str, Any], *, main_side: str | None = None
    ) -> tuple[type[Handler], Params]:
        """The handler and parsed params of a call the plan declares. `main_side` names the
        planner verb that only takes main-side operations (ask, defer)."""
        cls = self.context.dispatcher.handler_for(operation)
        parsed = parse(cls.params_cls, raw, caller=self.context.module)
        if main_side and cls.runs_in == "runtime":
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "NOT_A_MAIN_OPERATION",
                f"{operation} runs in a runtime, so `{main_side}` can never be granted it",
                f"Use `planner.child({operation!r}, ...)` to let the runtime run it itself.",
            )
        return cls, parsed
