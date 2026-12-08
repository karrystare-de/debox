"""The planner: what main works out before a call runs in a runtime.

Main runs a runtime operation's `plan(params, planner)` hook and collects four things into a
`Plan`: the features the runtime must install, answers to questions asked now (`ask`,
`profile`), child calls the runtime may run (`child`) and writes to apply later (`defer`).
`Plan.ticket(...)` turns it into the single-use `Ticket` handed to the runtime.

A plan has one time, `planned_at` (main's local time, fixed when planning starts): it fills
`{date}` and `{time}` in `download_targets`, and the ticket carries it, so the runtime fills
the same folder however long after midnight it runs (`files.planned_dir`).

Secrets: `profile` fetches a connection's secret as an `Answer` for the ticket. No `repr`
here shows answers, params or reports, and error messages never carry values. Explain mode
(`Planner.for_explain`) plans without fetching secrets and without side effects: what it
leaves out of the plan, it names instead (`Plan.would_ask`, `Plan.would_defer`), so
`runtimes explain` can say what the call would be granted.
"""

from __future__ import annotations

import dataclasses
import difflib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from debox.contracts import Answer, Call, DeferredGrant, Ticket
from debox.core.config import Classification
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.params import Params, parse
from debox.core.tenant import tenant_archived
from debox.dispatch.connectors import platform_owners
from debox.dispatch.files import (
    FileTarget,
    LakeTarget,
    check_folder,
    plan_download_targets,
    plan_fetch_targets,
    plan_stage,
)
from debox.dispatch.handler import Handler, HandlerContext
from debox.dispatch.wire import FOLDER_WRITE, fields_to_json, to_json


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


def debox_version() -> str:
    """The installed debox version: the ticket carries main's, and the worker compares it
    with its own (RUNTIME_STALE)."""
    try:
        return version("debox")
    except PackageNotFoundError:  # a source tree without install
        return "0.0.0"


def _plugin_versions(*operations: str) -> dict[str, str]:
    """Main's version of each plugin the ticket's calls name, the modules the worker loads
    for it: it checks them against its own (RUNTIME_STALE). A module with no `debox-<name>`
    distribution (a managing module: debox's own version covers it) is left out."""
    versions: dict[str, str] = {}
    for name in dict.fromkeys(op.split(".")[0] for op in operations):
        try:
            versions[name] = version(f"debox-{name}")
        except PackageNotFoundError:
            continue
    return versions


def _local_now() -> datetime:
    """Now, in main's local time zone, with its UTC offset."""
    return datetime.now().astimezone()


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
    planned_at: datetime | None = None  # when it was planned, main's local time
    profiles: tuple[str, ...] = ()  # the connection profiles it planned, by name
    # explain only, never in a ticket: the secret answers it did not fetch and the writes it
    # did not defer, which the call would be granted
    would_ask: tuple[Call, ...] = field(default=(), repr=False)
    would_defer: tuple[DeferredGrant, ...] = field(default=(), repr=False)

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
            debox_version=debox_version(),
            plugin_versions=_plugin_versions(
                operation,
                *(c.operation for c in self.children),
                *(a.call.operation for a in self.answers),
                *(d.call.operation for d in self.deferred),
            ),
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
            planned_at=None if self.planned_at is None else self.planned_at.isoformat(),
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
    would_ask: dict[str, Call] = field(default_factory=dict)  # explain: by Call.key()
    would_defer: list[DeferredGrant] = field(default_factory=list)  # explain
    chain: list[str] = field(default_factory=list)  # operations being planned, outermost first
    # one time per plan; looked up at call time, so a test can stand in for the clock
    planned_at: datetime = field(default_factory=lambda: _local_now())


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
        self.call_dry_run = dry_run  # the call's own: explaining one names no write
        self._state = _State()

    @classmethod
    def for_explain(cls, context: HandlerContext, *, dry_run: bool = False) -> Planner:
        """A planner that explains a call (`dry_run`: the call is a dry run itself)."""
        return cls(context, run_id="", temp_scope=None, dry_run=dry_run, explain=True)

    def __repr__(self) -> str:
        return f"Planner(module={self.context.module!r}, run_id={self.run_id!r})"

    @property
    def planned_at(self) -> datetime:
        """The plan's one time: main's local time when planning started, with its UTC
        offset. Every placeholder this plan fills uses it, and the ticket carries it."""
        return self._state.planned_at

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
            planned_at=s.planned_at,
            profiles=tuple(sorted(s.profiles)),
            would_ask=tuple(s.would_ask.values()),
            would_defer=tuple(s.would_defer),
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
            self.context.dispatcher._context_for(module),
            run_id=self.run_id,
            temp_scope=self.temp_scope,
            dry_run=self.call_dry_run,
            explain=self.explain,
        )
        sub._state = self._state
        return sub

    # -- what a plan() hook may do -----------------------------------------------------

    def feature(self, name: str) -> None:
        self._state.features.setdefault(name, None)

    def profile(self, name: str) -> Mapping[str, Any]:
        """Resolve a connection profile and fetch its secret; adds the `<module>[<platform>]`
        feature. Returns the profile's report (never the secret). Explaining, the secret is
        named (`would_ask`), never fetched."""
        report = self.ask("vault.resolve", name=name)
        if name in self._state.profiles:
            return report
        owners = platform_owners(self.context.dispatcher.modules(), report.get("platform"), name)
        platform = report["platform"]
        for spec in owners:
            self.feature(f"{spec.name}[{platform}]")
        _, parsed = self._parse("vault.secret", {"name": name}, main_side="ask")
        if self.explain:
            call = call_of(self.context.module, "vault.secret", parsed)
            self._state.would_ask.setdefault(call.key(), call)
        else:  # the planner's own read: whatever tier the vault gives it
            self._answer("vault.secret", {"name": name}, parsed)
        self._state.profiles.add(name)
        return report

    def ask(self, operation: str, **params: Any) -> Mapping[str, Any]:
        """Run read-only (S0) `operation` now, as the plugin's module, and keep its report
        in the ticket. A write is planned with `defer`, never asked."""
        cls, parsed = self._parse(operation, params, main_side="ask")
        if cls.safety_tier != "S0":
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "ASK_NOT_READ_ONLY",
                f"{operation} is {cls.safety_tier}, so it may change something, and `ask` "
                "would run it now, while planning",
                f"`ask` runs read-only (S0) operations only. Plan it with "
                f"`planner.defer({operation!r}, ...)`: main runs it after the call, and never "
                "in a dry run.",
            )
        if getattr(parsed, "write", False) is True and self.dry_run:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "PLAN_WRITE_IN_DRY_RUN",
                f"{operation} would write, which a dry run or explain must not do",
                "Plan the write with `defer` instead, or leave `write=True` out of the ask.",
            )
        return self._answer(operation, params, parsed)

    def _answer(self, operation: str, params: dict[str, Any], parsed: Params) -> Mapping[str, Any]:
        """Run `operation` now, as the plugin's module, and keep its report in the ticket."""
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
        self._check_archived(cls)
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
        """Allow the runtime to run `operation` later, once (defer twice for two writes).
        `allocate` names params of `operation` that main fills with a new id each, now: the
        grant and the effect main applies carry them, and the runtime gets them back in the
        deferred write's answer (it leaves them out). Returns those ids. In dry run nothing
        is recorded, but ids are still returned. `path_under` grants a folder instead of one
        path, for `storage.write_file` only."""
        ids = self._allocate(operation, allocate, params)
        cls, parsed = self._parse(operation, {**params, **ids}, main_side="defer")
        self._check_archived(cls)
        if path_under is not None and operation != FOLDER_WRITE:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "PATH_UNDER_NOT_SUPPORTED",
                f"path_under= cannot grant {operation}: a runtime could never match it",
                f"A folder grant allows only {FOLDER_WRITE}. Defer {operation} with its exact "
                f"params, or defer {FOLDER_WRITE} with path_under= for files named at run time.",
            )
        if path_under is not None:
            check_folder(path_under, "path_under")
        grant = DeferredGrant(call_of(self.context.module, operation, parsed), path_under, ids)
        if self.explain and not self.call_dry_run:  # what the call would be granted
            self._state.would_defer.append(grant)
        elif not self.dry_run:
            self._state.deferred.append(grant)
        return ids

    def fetch_targets(
        self,
        params: LakeTarget,
        *,
        classification: Classification | None = None,
        level_from: str | None = None,
    ) -> None:
        """Plan where a fetch with `to=` writes its rows: `dataset.write` as a child, told
        the rows' level (`classification`; None: internal) and what set it (`level_from`)."""
        plan_fetch_targets(self, params, classification=classification, level_from=level_from)

    def download_targets(
        self,
        params: FileTarget,
        *,
        classification: Classification,
    ) -> str:
        """Plan where a download writes: a folder grant for the filled `to_dir`, which is
        returned, for files of the source's `classification` (storage checks it against
        the scope's in main). `{date}` and `{time}` take the plan's time (`planned_at`),
        which the ticket carries: in the runtime, `files.planned_dir` fills the same folder.
        (A test sets the plan's clock by patching `planner._local_now`.)"""
        return plan_download_targets(
            self, params, classification=classification, now=self.planned_at
        )

    def stage(self, path: str) -> str:
        """Copy an outside file into the call's temp scope; returns its path there."""
        inside = plan_stage(self, path)
        if not self.dry_run:
            self._state.staged.append(inside)
        return inside

    def use_runtime(self, name: str, *, made_for: str | None = None) -> None:
        """Name a runtime of its own for this call (pipelines)."""
        self._state.runtime = name
        self._state.made_for = made_for

    def _allocate(
        self, operation: str, names: Sequence[str], params: Mapping[str, Any]
    ) -> dict[str, str]:
        """A new id for each name, which must be a param of `operation` the plan leaves to
        main (not given in `params`); INVALID_ALLOCATE otherwise."""
        fields = [
            f.name
            for f in dataclasses.fields(self.context.dispatcher.handler_for(operation).params_cls)
        ]
        for name in names:
            if name not in fields:
                near = difflib.get_close_matches(name, fields, n=1)
                raise DeboxError(
                    ErrorCategory.INVALID_INPUT,
                    "INVALID_ALLOCATE",
                    f"allocate= names `{name}`, which is not a param of {operation}",
                    (f"Did you mean `{near[0]}`? " if near else "")
                    + f"allocate= names params of the deferred operation, each filled with a "
                    f"new id: {', '.join(fields)}.",
                )
            if name in params:
                raise DeboxError(
                    ErrorCategory.INVALID_INPUT,
                    "INVALID_ALLOCATE",
                    f"`{name}` is both given and allocated for {operation}",
                    f"Leave `{name}` out of the params: allocate= fills it with a new id.",
                )
        return {name: new_id() for name in names}

    def _check_archived(self, cls: type[Handler]) -> None:
        """A call the plan declares carries its own tier: on an archived tenant, a child or a
        deferred write that is not S0 is refused now, as the dispatcher refuses a call, so
        a read never reaches a runtime that would change the tenant."""
        tenant = self.context.tenant
        if cls.needs_tenant and tenant is not None and tenant.archived and cls.safety_tier != "S0":
            raise tenant_archived(tenant.name, cls.name)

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
