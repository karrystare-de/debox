"""`debox.session()`: one Dispatcher bound to one tenant for its whole life."""

from __future__ import annotations

import dataclasses
import difflib
import logging
import os
import warnings
import weakref
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from debox import modules
from debox.api import Cursor, Facade, checked, facade_for, facade_groups, wrap
from debox.contracts import DispatchResult, Issue, Status
from debox.core.config import ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.params import describe
from debox.core.tenant import TenantContext, check_name, debox_home, resolve_tenant, tenant_statuses
from debox.dispatch import (
    Dispatcher,
    ModuleSpec,
    NullRunStore,
    OperationInfo,
    close_dropped,
    operation_info,
)

log = logging.getLogger("debox.session")

# Hooks later modules fill in (artifacts, runs): "@last" / "@last-run" -> fn(session, field's
# `complete` type) -> the name or id; and `complete` type -> fn(values, prefix) -> names for
# completion, where `values` are the params typed so far (plus "--tenant" when given) and
# `prefix` the word being typed.
SHORTCUTS: dict[str, Callable[[Session, str | None], str]] = {}


def _report(operation: str, values: Mapping[str, str], **params: Any) -> Mapping[str, Any]:
    """Run an operation quietly for completion, in the `--tenant` typed or the default
    tenant, without recording it or sweeping temp scopes (a Tab press is not the time for
    that; the next real command sweeps): {} if it fails."""
    try:
        with Session(
            resolve_tenant(debox_home(), values.get("--tenant")), record=False, sweep=False
        ) as s:
            res = s.dispatch(operation, **params)
    except DeboxError:
        return {}
    return res.report if res.ok else {}


def _scope_paths(values: Mapping[str, str], prefix: str) -> list[str]:
    """Paths in the typed scope that start with `prefix`; under the typed `dir` when there
    is one, since a name is a path under it (`dir` itself is typed before it is given)."""
    under = values.get("dir", "").strip("/")
    under = "" if under == "." else under
    full = f"{under}/{prefix}" if under else prefix
    report = _report("storage.complete_path", values, scope=values.get("scope"), prefix=full)
    return [n[len(under) + 1 :] if under else n for n in report.get("names", [])]


NAMES: dict[str, Callable[[Mapping[str, str], str], list[str]]] = {
    "tenants": lambda values, prefix: sorted(tenant_statuses(debox_home())),
    "active-tenants": lambda values, prefix: sorted(
        n for n, st in tenant_statuses(debox_home()).items() if st == "active"
    ),
    # Temp scopes are debox's own (a ULID per runtime call): never offered. Runtimes and the
    # store are offered even for write params: `complete` names one type for every scope
    # param, so telling a write param apart needs a new type (and `@last` support).
    "scope": lambda values, prefix: [
        r["name"] for r in _report("storage.list", values).get("scopes", []) if r["kind"] != "temp"
    ],
    "scope_path": lambda values, prefix: (
        _scope_paths(values, prefix) if values.get("scope") else []
    ),
    # an entry of the typed `dir` (files.pack's names): a file or a folder, never a path
    "dir_entry": lambda values, prefix: (
        [n.rstrip("/") for n in _scope_paths(values, prefix)]
        if values.get("scope") and "/" not in prefix
        else []
    ),
    "task": lambda values, prefix: (
        list(_report("storage.show", values, scope=values["scope"]).get("tasks", []))
        if values.get("scope")
        else []
    ),
    "run": lambda values, prefix: [
        r["run_id"] for r in _report("runs.recent", values, limit=20).get("runs", [])
    ],
    "artifact": lambda values, prefix: [
        x
        for r in _report("artifacts.find", values, status="all", limit=200).get("artifacts", [])
        for x in (r["name"], r["id"])
    ],
    "artifact_type": lambda values, prefix: _artifact_types(),
    # from the artifacts, not runtimes.list, which measures every runtime's folder
    "runtime": lambda values, prefix: sorted(
        r["name"]
        for r in _report("artifacts.find", values, type="runtime", limit=500).get("artifacts", [])
    ),
    # active profiles, from their artifacts (as runtimes): completion never starts the vault
    "profile": lambda values, prefix: sorted(
        r["name"]
        for r in _report("artifacts.find", values, type="profile", limit=500).get("artifacts", [])
    ),
    "platform": lambda values, prefix: sorted(
        {p for spec in modules.MODULES for p in spec.connector_configs}
    ),
    "operation": lambda values, prefix: [o.name for o in operations()],
    "trash": lambda values, prefix: [
        r["trash_id"]
        for r in _report("storage.trash_list", values).get("trash", [])
        if r["kind"] != "stranded"
    ],
    # a lake by its alias (storage's `lake` artifacts are named by scope, so not from them)
    "lake": lambda values, prefix: sorted(
        r["alias"] for r in _report("storage.list", values, kind="lake").get("scopes", [])
    ),
    "dropped_table": lambda values, prefix: _dropped_tables(values),
    "lake_table": lambda values, prefix: sorted(
        r["name"]
        for r in _report("artifacts.find", values, type="lake_table", limit=500).get(
            "artifacts", []
        )
    ),
}


def _dropped_tables(values: Mapping[str, str]) -> list[str]:
    """The trash items `dataset.restore` takes: dropped lake tables (kind `table`), and a
    stranded item from a lake, which only a drop can have put in the trash. The rule is
    `debox_dataset.manage._dropped`'s; its tests check the two agree."""
    lakes = {r["name"] for r in _report("storage.list", values, kind="lake").get("scopes", [])}
    return [
        r["trash_id"]
        for r in _report("storage.trash_list", values).get("trash", [])
        if r["kind"] == "table" or (r["kind"] == "stranded" and r["scope"] in lakes and r["path"])
    ]


def _last_run(s: Session, complete: str | None) -> str:
    """`@last-run`: the newest top-level run of this tenant, for run-id arguments."""
    if complete != "run":
        raise DeboxError(
            ErrorCategory.NOT_FOUND,
            "NOT_AVAILABLE",
            "@last-run is not available for this argument",
            "@last-run names a run, e.g. debox runs show @last-run; pass the name here.",
        )
    found = s.dispatch("runs.recent", limit=1, top_level=True).raise_for_error()
    if not found.report["runs"]:
        raise DeboxError(
            ErrorCategory.NOT_FOUND,
            "NO_RUNS",
            "no runs are recorded for this tenant yet",
            "Run an operation first; @last-run then names it.",
        )
    return found.report["runs"][0]["run_id"]


SHORTCUTS["@last-run"] = _last_run


def _artifact_types() -> list[str]:
    return sorted({t for spec in modules.MODULES for t in spec.artifact_types})


def _last(s: Session, complete: str | None) -> str:
    """`@last`: the newest active artifact a run touched, of the argument's type. Scope
    arguments take any storage type; `artifact` arguments any type (and get the id)."""
    if complete == "lake":  # an alias, which no artifact holds: a lake's is its scope name
        raise DeboxError(
            ErrorCategory.NOT_FOUND,
            "NOT_AVAILABLE",
            "@last is not available for a lake: it is named by its alias",
            "Pass the lake's alias; list the lakes and their aliases: "
            "debox storage list --kind lake",
        )
    if complete == "scope":
        types = ",".join(next(m.artifact_types for m in modules.MODULES if m.name == "storage"))
    elif complete == "artifact":
        types = None
    elif complete in _artifact_types():
        types = complete
    else:
        raise DeboxError(
            ErrorCategory.NOT_FOUND,
            "NOT_AVAILABLE",
            "@last is not available for this argument",
            "@last names the newest artifact of a type (a scope, a lake, ...); pass the name here.",
        )
    found = s.dispatch("artifacts.recent", type=types, limit=1).raise_for_error()
    if not found.report["artifacts"]:
        raise DeboxError(
            ErrorCategory.NOT_FOUND,
            "NO_ARTIFACTS",
            f"no {types or 'artifact'} was touched by a recent run in this tenant",
            "Make or change one first, or pass the name; list them: debox artifacts find",
        )
    top = found.report["artifacts"][0]
    return top["id"] if complete == "artifact" else top["name"]


SHORTCUTS["@last"] = _last


def operations() -> list[OperationInfo]:
    """Every registered operation, without opening a session (CLI parser, completion)."""
    return sorted(
        (operation_info(h) for spec in modules.MODULES for h in spec.handlers if not h.hidden),
        key=lambda o: o.name,
    )


class Session:
    """Runs operations for one tenant (or none: then only tenant commands work).

    Module facades are attributes: `session.tenant.create(name="acme")`. `sweep=False` skips
    the temp-scope sweep on open and close (shell completion); the next session sweeps."""

    def __init__(
        self,
        context: TenantContext | None,
        configs: Mapping[str, ModuleConfig] | None = None,
        *,
        record: bool = True,
        sweep: bool = True,
        _modules: Sequence[ModuleSpec] | None = None,
    ) -> None:
        # `_modules`: registered instead of debox.modules (debox.testing.inline_session)
        specs = tuple(modules.MODULES if _modules is None else _modules)
        configs = dict(configs or {})
        names = [s.name for s in specs]
        for key in configs:
            if key not in names:
                near = difflib.get_close_matches(key, names, n=1)
                raise DeboxError(
                    ErrorCategory.INVALID_INPUT,
                    "INVALID_CONFIG",
                    f"no module named {key!r} takes a config",
                    (f"Did you mean `{near[0]}`? " if near else "")
                    + f"Modules: {', '.join(names)}.",
                )
        self.context = context
        # runs are recorded in the tenant's history; a session without a tenant has none
        history = next((s.run_store for s in specs if s.run_store), None)
        store = history(context) if history and context and record else NullRunStore()
        self.dispatcher = Dispatcher(context, configs, store)
        # closes the dispatcher when a session not used with `with` is dropped; never inside
        # another session's call, where the cyclic GC can run it (close_dropped)
        self._finalizer = weakref.finalize(self, close_dropped, self.dispatcher)
        # A facade's methods hold the session (they call self.run): the session holds its
        # facades weakly, built on first use, so it is in no reference cycle and goes as soon
        # as nothing names it (a cursor names it while it is open).
        self._groups: dict[str, ModuleSpec] = {}
        # a Facade, or what the module's facade hook made of it (`s.dataset`)
        self._facades: weakref.WeakValueDictionary[str, Any] = weakref.WeakValueDictionary()
        for spec in specs:
            self.dispatcher.register(spec)
            groups = facade_groups(spec)
            clash = sorted(set(groups) & set(dir(Session)))
            if clash:
                raise DeboxError(
                    ErrorCategory.INTERNAL,
                    "FACADE_NAME_CLASH",
                    f"command group {clash[0]!r} of module {spec.name!r} hides a Session attribute",
                    f"Rename the `{clash[0]}.*` operations.",
                )
            self._groups.update(dict.fromkeys(groups, spec))
        self._ops: dict[str, OperationInfo] = {o.name: o for o in self.dispatcher.operations()}
        self._sweeps = sweep  # completion opens sessions that leave the sweep to the next one
        self._sweep(closing=False)

    # -- running ----------------------------------------------------------------------

    def operations(self) -> list[OperationInfo]:
        return [o for o in self._ops.values() if not o.hidden]

    def dispatch(
        self, operation: str, /, value: Any = None, *, from_cli: bool = False, **params: Any
    ) -> DispatchResult:
        """Like Dispatcher.dispatch (never raises), after resolving `@last` shortcuts."""
        try:
            params = self._shortcuts(operation, params)
        except DeboxError as exc:
            return DispatchResult(
                new_id(), operation, Status.FAILED, errors=(Issue.from_error(exc),)
            )
        return self.dispatcher.dispatch(operation, value, from_cli=from_cli, **params)

    def run(self, operation: str, /, value: Any = None, **params: Any) -> Any:
        """Run an operation; raise OperationError (code, message, hint) if it fails.

        A report comes back as `Item` or `Rows` (`Previewed` for an operation that previews:
        the report, then its table). A fetch returns its value instead: a
        `pyarrow.Table`, or for `fetch_many` a `Cursor` holding the first batch. A fetch
        that wrote its rows (`fetch_all(to=...)`) has no value: its report comes back."""
        result = checked(self.dispatch(operation, value, **params), stacklevel=3)
        info = self._ops.get(operation)
        if info is None or not info.returns_value:
            return wrap(result, previews=info is not None and info.previews)
        if info.opens_cursor:
            return Cursor(self.dispatcher, result, owner=self)  # it keeps the session alive
        return wrap(result) if result.value is None else result.value

    def _shortcuts(self, operation: str, params: dict[str, Any]) -> dict[str, Any]:
        info = self._ops.get(operation)
        if info is None:
            return params
        fields = {f.name: f for f in describe(info.params_cls)}
        out = dict(params)
        for key, value in params.items():
            if key in fields and value in ("@last", "@last-run"):
                resolve = SHORTCUTS.get(value)
                if resolve is None:
                    raise DeboxError(
                        ErrorCategory.NOT_FOUND,
                        "NOT_AVAILABLE",
                        f"{value} is not available yet",
                        "@last and @last-run are available once runs/artifacts exist; "
                        "pass the name instead.",
                    )
                out[key] = resolve(self, fields[key].complete)
        for f in fields.values():  # explain's params: resolved as the operation's own call
            inner, of = out.get(f.name), out.get(f.params_of or "")
            if f.params_of and isinstance(inner, Mapping) and isinstance(of, str):
                out[f.name] = self._shortcuts(of, dict(inner))
        return out

    # -- facades and lifecycle --------------------------------------------------------

    def __getattr__(self, name: str) -> Facade | Any:
        groups: dict[str, ModuleSpec] = self.__dict__.get("_groups", {})
        if name in groups:
            facades = self.__dict__["_facades"]
            facade = facades.get(name)
            if facade is None:
                facade = facades[name] = facade_for(groups[name], self.run)[name]
            return facade
        near = difflib.get_close_matches(name, list(groups), n=1)
        raise AttributeError(
            f"session has no {name!r}"
            + (f"; did you mean {near[0]!r}?" if near else "")
            + f" (groups: {', '.join(sorted(groups))})"
        )

    def __dir__(self) -> list[str]:
        return [*super().__dir__(), *self._groups]

    def __repr__(self) -> str:
        t = self.context
        where = f"tenant={t.name!r}, environment={t.environment!r}" if t else "no tenant"
        return f"<debox session: {where}; groups: {', '.join(sorted(self._groups))}>"

    def close(self) -> None:
        """Close open cursors (their effects are applied), discard this session's temp
        scopes, then close the Dispatcher. A session dropped without close() only closes its
        Dispatcher; the next session's sweep takes its temp scopes."""
        if not self._finalizer.alive:
            return
        try:
            for issue in self.dispatcher.close_cursors():
                log.warning("%s: %s", issue.code, issue.message)
            self._sweep(closing=True)
        finally:
            if self._finalizer.detach() is not None:  # closed here and now, even in a call
                for issue in self.dispatcher.close():
                    log.warning("%s: %s", issue.code, issue.message)

    def _sweep(self, closing: bool) -> None:
        """Discard the temp scopes of sessions that are gone, and this session's own when
        it closes (the design, "Temp scopes"). Its first sweep takes the session's
        lock, which storage holds until it shuts down with this session."""
        if not self._sweeps or self.context is None or "storage.temp_sweep" not in self._ops:
            return
        res = self.dispatcher.session_call(
            "storage.temp_sweep", session=self.dispatcher.session_id, closing=closing
        )
        # Quiet: what stays is storage.doctor's to list, with the fix, not every command's
        # to print; a sweep that failed leaves the session working and shows in a debug log.
        for issue in (*res.errors, *res.warnings):
            log.debug("temp sweep: %s: %s (%s)", issue.code, issue.message, issue.hint)

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def session(
    tenant: str | None = None, environment: str | None = None, **configs: ModuleConfig
) -> Session:
    """Open a session. The tenant is `tenant`, else DEBOX_TENANT, else the only tenant;
    the environment is `environment`, else DEBOX_ENVIRONMENT.

    With no tenant chosen and none to pick, the session runs tenant commands only; other
    operations then fail with TENANT_REQUIRED and a hint. `configs` are per-module
    configs keyed by module name."""
    environment = environment or os.environ.get("DEBOX_ENVIRONMENT") or None
    if environment is not None:
        check_name(environment, "environment")
    try:
        context = resolve_tenant(debox_home(), tenant)
    except DeboxError as exc:
        if exc.code != "TENANT_REQUIRED":
            raise
        context = None
    if environment is not None:
        if context is None:
            warnings.warn(
                f"environment {environment!r} is ignored: no tenant is chosen "
                "(pass a tenant or set DEBOX_TENANT)",
                stacklevel=2,
            )
        else:
            context = dataclasses.replace(context, environment=environment)
    return Session(context, configs)
