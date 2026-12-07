"""The runtimes module's operations (the runtimes spec, "The `runtimes` module"): the plugin
catalog, and runtimes made by hand (create, install, uninstall, list, show).

The module never touches a runtime's folder, runs uv or starts a process: every change is a
storage environment operation, dispatched as a child run (the scope `runtimes/<name>`, the
package store `runtimes/store`). Its own record is a row in the runtimes catalog, which it
reads back from storage (`storage.env_status`) after each change. Each change holds the
runtime's change lock (`locks`), so none runs while a call or another change uses it."""

from __future__ import annotations

import difflib
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

from debox.contracts import Issue, Status
from debox.core.checkout import checkout
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.names import SEGMENT, is_reserved, slug
from debox.core.params import Params
from debox.core.tenant import TenantContext
from debox.runtime import Handler, HandlerContext, Outcome, Request
from debox.runtime.planner import debox_version
from debox.runtimes import locks
from debox.runtimes.catalog import MadeBy, RuntimeCatalog, RuntimeRow
from debox.runtimes.configs import RuntimesConfig
from debox.runtimes.plugins import Catalog, normalized, plugin_catalog, wanted

MODULE_NAME = "runtimes"
STORE = f"{MODULE_NAME}/store"  # the package store every runtime installs from
ARTIFACT_TYPE = "runtime"
# Storage refuses these before it changes a runtime's environment, so a runtime that was
# ready stays ready; any other failure may have left it half-changed, so it is broken.
KEEPS = frozenset(
    {"ENV_CONFLICT", "PACKAGES_UNAVAILABLE", "INVALID_PARAMS", "FEATURE_UNKNOWN", "NOT_IN_RUNTIME"}
)

# Several names: on the CLI one word each (FEATURES) or a repeated flag (--kit a --kit b).
Names = tuple[str, ...] | list[str]


def timestamp() -> str:
    """Now, as the catalog records it."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def progress(name: str, what: str) -> None:
    """One line on stderr saying what is done to runtime `name`, and why, or what it waits
    for: `runtime default: installing db[oracle] (first use)`."""
    print(f"runtime {name}: {what}", file=sys.stderr, flush=True)


def _invalid(message: str, hint: str) -> DeboxError:
    return DeboxError(ErrorCategory.INVALID_INPUT, "INVALID_PARAMS", message, hint)


def install_command(name: str, features: Sequence[str]) -> str:
    """The command that installs `features` into runtime `name`, as the CLI parses it."""
    return " ".join(["debox runtimes install", name, *features])


def _expiry(built_at: str | None, days: int | None) -> str | None:
    if built_at is None or days is None:
        return None
    return (datetime.fromisoformat(built_at) + timedelta(days=days)).isoformat()


UNITS = ("B", "KiB", "MiB", "GiB", "TiB")


def human_size(count: int) -> str:
    """Bytes as people read them: 512 B, 3.0 MiB, 1.2 GiB."""
    size, unit = float(count), 0
    while size >= 1024 and unit < len(UNITS) - 1:
        size, unit = size / 1024, unit + 1
    return f"{count} B" if unit == 0 else f"{size:.1f} {UNITS[unit]}"


def failure_code(exc: BaseException) -> str:
    """The code a runtime's row records for a change that failed with `exc`: the error's own
    code, the one its run records for a bug (UNEXPECTED_ERROR), or INTERRUPTED (Ctrl-C)."""
    if isinstance(exc, DeboxError):
        return exc.code
    return "UNEXPECTED_ERROR" if isinstance(exc, Exception) else "INTERRUPTED"


def not_found(cat: RuntimeCatalog, name: str) -> DeboxError:
    near = difflib.get_close_matches(name, [r.name for r in cat.all()], n=1)
    return DeboxError(
        ErrorCategory.NOT_FOUND,
        "RUNTIME_NOT_FOUND",
        f"no runtime {name!r}",
        (f"Did you mean {near[0]}? " if near else "")
        + f"Make it: debox runtimes create {name}; see them all: debox runtimes list",
    )


# -- params -----------------------------------------------------------------------------------

_RUNTIME = {"help": "The runtime's name.", "positional": True, "complete": ARTIFACT_TYPE}
_FEATURES_HELP = "Features to install, e.g. db[oracle] dataset (see debox runtimes plugins)."


@dataclass(frozen=True, kw_only=True)
class NameParams(Params):
    name: str = field(metadata=_RUNTIME)


@dataclass(frozen=True, kw_only=True)
class CreateParams(Params):
    name: str = field(
        metadata={"help": "A new runtime's name (its folder is runtimes/NAME).", "positional": True}
    )
    features: Names = field(default=(), metadata={"help": _FEATURES_HELP})
    expires_after: int | None = field(
        default=None,
        metadata={
            "help": "Days from its last build to its expiry (1 or more; 0: it never expires). "
            "Default: the expire_after_days config, which is no expiry."
        },
    )


@dataclass(frozen=True, kw_only=True)
class ChangeParams(Params):
    name: str = field(metadata=_RUNTIME)
    features: Names = field(default=(), metadata={"help": _FEATURES_HELP, "positional": True})
    kit: Names = field(
        default=(),
        metadata={"help": "Kits, e.g. fixedwidth (debox runtimes plugins --kind kit)."},
    )
    package: Names = field(
        default=(),
        metadata={
            "help": "Plain libraries from the index, e.g. 'requests>=2.31'. They mark nothing "
            "as runnable and are not pinned by the lock."
        },
    )


@dataclass(frozen=True, kw_only=True)
class InstallParams(ChangeParams):
    expires_after: int | None = field(
        default=None,
        metadata={
            "help": "Set its expiry: days from its last build (1 or more), or 0: it never "
            "expires. Default: keep the expiry it has."
        },
    )


@dataclass(frozen=True, kw_only=True)
class PluginsParams(Params):
    kind: Literal["plugin", "kit"] | None = field(
        default=None, metadata={"help": "Only plugins, or only kits."}
    )
    internal: bool = field(
        default=False, metadata={"help": "Also list the plugins only tests use (echo)."}
    )


# -- handlers ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Changed:
    """What `change` did: the runtime's row now, the environment operation's report, the
    warnings to pass on, and the runtime's artifact (None when it could not be registered)."""

    row: RuntimeRow
    done: dict[str, Any]
    warnings: tuple[Issue, ...]
    artifact_id: str | None


class RuntimeChanges:
    """The one place a runtime changes (`change`) and is made (`make`), shared by the
    operations below and by `ensure.ensure_runtime`, which makes a runtime ready for a call.
    It needs only `context`: a handler's, or the executor's."""

    context: HandlerContext

    @property
    def config(self) -> RuntimesConfig:
        return cast(RuntimesConfig, self.context.config)  # the Dispatcher checked its class

    def row(self, cat: RuntimeCatalog, name: str) -> RuntimeRow:
        row = cat.get(name)
        if row is None:
            raise not_found(cat, name)
        return row

    def change_lock(self, name: str) -> locks.ChangeLock:
        """Runtime `name`'s change lock: no other change and no new call until it is
        released. Waits up to `busy_wait_s` for another change to end, and later (`drain`)
        for the calls using it (RUNTIME_BUSY), saying on stderr when a wait starts."""
        where = locks.folder(cast(TenantContext, self.context.tenant), name)
        return locks.for_change(
            where, wait_s=self.config.busy_wait_s, say=lambda what: progress(name, what)
        )

    def change(
        self,
        cat: RuntimeCatalog,
        row: RuntimeRow,
        op: str,
        *,
        lock: locks.ChangeLock | None = None,
        artifact_id: str | None = None,
        **params: Any,
    ) -> Changed:
        """Run storage's environment operation `op` on runtime `row`, then read what the
        runtime now holds (`storage.env_status`) into its row, and register its artifact
        when it has none (a create that failed before it could).

        It runs under the runtime's change lock: `lock` when the caller holds it already,
        else taken here. Calls and cursors using the runtime end first (RUNTIME_BUSY after
        `busy_wait_s`), and the row is read again under the lock.

        The row is `building` meanwhile. When `op` fails, however it fails (Ctrl-C too), the
        row keeps its status if storage refused before changing anything (KEEPS), else it is
        `broken`; either way it records the code (`failure_code`). When `op` worked but the
        read-back fails, the runtime is `ready` with what `op` reported, and a RUNTIME_UNREAD
        warning says why the rest is not up to date."""
        if lock is None:
            with self.change_lock(row.name) as taken:
                return self.change(cat, row, op, lock=taken, artifact_id=artifact_id, **params)
        row = self.drained(cat, row.name, lock)
        cat.update(row.name, status="building")
        try:
            done = dict(self.context.dispatch(op, scope=row.scope, **params).report)
        except BaseException as exc:
            code = failure_code(exc)
            kept = code in KEEPS and row.status != "building"
            cat.update(row.name, status=row.status if kept else "broken", last_error_code=code)
            raise
        cat.update(
            row.name,
            status="ready",
            features=done.get("features", row.features),
            packages=done.get("packages", row.packages),
            debox_version=debox_version(),
            last_error_code=None,
        )
        warnings = self.read_back(cat, row)
        if artifact_id is None:
            artifact_id, more = self.artifact(row.name)
            warnings += more
        return Changed(self.row(cat, row.name), done, warnings, artifact_id)

    def drained(self, cat: RuntimeCatalog, name: str, lock: locks.ChangeLock) -> RuntimeRow:
        """Runtime `name`'s row once no call or cursor uses it (RUNTIME_BUSY after
        `busy_wait_s`; `lock` is its change lock, which the caller holds), read again under
        the lock: another process may have changed it, or removed it, meanwhile."""
        lock.drain()
        return self.row(cat, name)

    def read_back(self, cat: RuntimeCatalog, row: RuntimeRow) -> tuple[Issue, ...]:
        try:
            now = self.context.dispatch("storage.env_status", scope=row.scope).report
        except DeboxError as exc:
            return (
                Issue(
                    "RUNTIME_UNREAD",
                    f"runtime {row.name} was changed, but reading it back failed "
                    f"({exc.code}: {exc.message}), so its build time and expiry are not up "
                    "to date",
                    exc.hint,
                ),
            )
        cat.update(
            row.name,
            features=now["features"],
            packages=now["packages"],
            built_at=now["built_at"],
            expires_at=_expiry(now["built_at"], now["expires_after_days"]),
        )
        return ()

    def artifact(self, name: str) -> tuple[str | None, tuple[Issue, ...]]:
        """The runtime's active artifact, registered now when it has none."""
        got = self.context.dispatch("artifacts.get", check=False, type=ARTIFACT_TYPE, name=name)
        if got.ok and got.report["module"] == MODULE_NAME and got.report["status"] == "active":
            return got.report["id"], ()
        try:
            return self.register(name)
        except DeboxError as exc:
            missing = Issue(
                "ARTIFACT_MISSING",
                f"runtime {name} has no artifact, so @last and completion miss it: {exc.message}",
                exc.hint,
            )
            return None, (missing,)

    def register(self, name: str) -> tuple[str, tuple[Issue, ...]]:
        """Register the runtime's artifact. An active one left by a runtime whose row is gone
        (the catalog said there is none) is archived first, with a warning."""
        art = {"type": ARTIFACT_TYPE, "name": name}
        try:
            return self.context.dispatch("artifacts.register", **art).report["id"], ()
        except DeboxError as exc:
            if exc.code != "ARTIFACT_EXISTS":
                raise
            old = self.context.dispatch("artifacts.get", **art).report
            if old["module"] != MODULE_NAME or old["status"] != "active":
                raise
        self.context.dispatch("artifacts.set_status", id=old["id"], status="archived")
        new = self.context.dispatch("artifacts.register", **art).report["id"]
        note = Issue(
            "ARTIFACT_REPLACED",
            f"the runtime artifact {old['id']} named {name!r} belonged to no runtime, so it "
            "was archived",
            f"Nothing to do; it is still there: debox artifacts get {old['id']}",
        )
        return new, (note,)

    def expiry_days(self, given: int | None) -> int | None:
        """A new runtime's expiry: `given` (0: none), else the expire_after_days config
        (0 or None: none, as on the command line)."""
        if given is not None:
            return _days(given)
        days = self.config.expire_after_days
        if days is not None and days < 0:
            raise _invalid(
                f"a runtime expires 1 or more days after its build, not {days}",
                "Set the expire_after_days config to 1 or more days, or to 0 (or leave it "
                "out): no expiry.",
            )
        return days or None

    def make(
        self,
        cat: RuntimeCatalog,
        name: str,
        *,
        lock: locks.ChangeLock,
        made_by: MadeBy,
        made_for: str | None = None,
        features: Sequence[str] = (),
        days: int | None = None,
    ) -> tuple[Changed, tuple[Issue, ...]]:
        """Make runtime `name`, which has no row, under its change lock: the package store if
        it is missing, its scope, its row (`building`), its artifact, then `env_add` with
        `features`. Returns the change and the warnings about what it took over. When it
        fails, the row stays, broken."""
        self.context.dispatch("storage.ensure_module_scope", module=MODULE_NAME)
        self.make_store()
        scope = f"{MODULE_NAME}/{name}"
        adopted = self.make_scope(scope)
        row = RuntimeRow(
            name=name,
            scope=scope,
            status="building",
            made_by=made_by,
            made_for=made_for,
            debox_version=debox_version(),
            created_at=timestamp(),
        )
        cat.add(row)
        try:
            # registered first, so a runtime kept broken is still found (and @last works)
            artifact_id, replaced = self.register(name)
            changed = self.change(
                cat,
                row,
                "storage.env_add",
                lock=lock,
                artifact_id=artifact_id,
                features=list(features),
                packages=[],
                expires_after_days=days,
            )
        except BaseException as exc:  # Ctrl-C too: no row is left building
            if (left := cat.get(name)) is not None and left.status == "building":
                cat.update(name, status="broken", last_error_code=failure_code(exc))
            raise
        return changed, adopted + replaced

    def make_store(self) -> None:
        """The package store, made with the first runtime."""
        seen = self.context.dispatch("storage.show", check=False, scope=STORE)
        if seen.ok:
            return
        if seen.errors[0].code != "SCOPE_NOT_FOUND":
            seen.raise_for_error()
        try:
            self.context.dispatch("storage.create", scope=STORE, kind="store")
        except DeboxError as exc:
            if exc.code != "SCOPE_EXISTS":  # else another create made it meanwhile
                raise

    def make_scope(self, scope: str) -> tuple[Issue, ...]:
        """The runtime's scope. One left by a create that stopped before its catalog row was
        written (the catalog said there is none) is taken over, with a warning."""
        try:
            self.context.dispatch("storage.create", scope=scope, kind=ARTIFACT_TYPE)
            return ()
        except DeboxError as exc:
            if exc.code != "SCOPE_EXISTS":
                raise
            seen = self.context.dispatch("storage.show", check=False, scope=scope)
            if not seen.ok or seen.report.get("kind") != ARTIFACT_TYPE:
                raise
        name = scope.split("/", 1)[1]
        return (
            Issue(
                "RUNTIME_ADOPTED",
                f"{scope} was left by a create that stopped; runtime {name} takes it over, with "
                "what it already holds",
                f"Nothing to do. If it misbehaves, rebuild it: debox runtimes reset {name}",
            ),
        )


def _days(given: int) -> int:
    if given < 0:
        raise _invalid(
            f"a runtime expires 1 or more days after its build, not {given}",
            "Give --expires-after 1 or more days, or 0: it never expires.",
        )
    return given


class _Runtimes(RuntimeChanges, Handler):
    module = MODULE_NAME

    def on_handle(self, request: Request) -> Outcome:
        with RuntimeCatalog.for_tenant(self.context.tenant) as cat:
            got = self.run(cat, request.params)
        return got if isinstance(got, Outcome) else Outcome(report=got)

    def run(self, cat: RuntimeCatalog, p: Any) -> dict[str, Any] | Outcome:
        raise NotImplementedError


def _catalog() -> Catalog:
    """The checkout's processors, internal ones too: a runtime may install any of them."""
    return plugin_catalog(checkout(), internal=True)


class Plugins(Handler):
    """List the plugins and kits a runtime can install, with their features."""

    name = "runtimes.plugins"
    module = MODULE_NAME
    params_cls = PluginsParams
    safety_tier = "S0"

    def on_handle(self, request: Request) -> Outcome:
        p = request.params
        found = plugin_catalog(checkout(), internal=p.internal)
        rows = [
            {
                "feature": feature,
                "kind": info.kind,
                "title": info.title,
                "help": help_,
                "tags": ", ".join(info.tags),
            }
            for info in found
            if p.kind in (None, info.kind)
            for feature, help_ in info.features.items()
        ]
        return Outcome(report={"features": rows}, warnings=found.warnings())


class Create(_Runtimes):
    """Make a runtime by hand, with the features it should run."""

    name = "runtimes.create"
    params_cls = CreateParams
    safety_tier = "S1"
    history_keys = ("name", "status", "artifact_id")

    def run(self, cat, p):
        check_name(p.name)
        days = self.expiry_days(p.expires_after)
        if cat.get(p.name) is not None:
            raise _exists(p.name)
        found = _catalog()
        feats = wanted(found, list(p.features), ())
        with self.change_lock(p.name) as lock:
            if cat.get(p.name) is not None:  # made meanwhile, by another process
                raise _exists(p.name)
            try:
                changed, taken = self.make(
                    cat, p.name, lock=lock, made_by="manual", features=feats, days=days
                )
            except DeboxError as exc:
                if cat.get(p.name) is not None:  # kept, broken
                    exc.hint = _finish_hint(exc.hint, p.name, feats, days)
                raise
        report = {
            **_summary(changed.row),
            "artifact_id": changed.artifact_id,
            "fetched": changed.done.get("fetched", 0),
        }
        warnings = found.warnings() + taken + changed.warnings
        return Outcome(report=report, warnings=warnings, artifacts=(changed.artifact_id,))


def _exists(name: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.CONFLICT,
        "RUNTIME_EXISTS",
        f"runtime {name!r} already exists",
        f"Install into it: debox runtimes install {name} FEATURE; or pick another name.",
    )


def _finish_hint(hint: str | None, name: str, features: Sequence[str], days: int | None) -> str:
    """A failed create's hint: storage's fix, then the install command that finishes the
    runtime kept broken, with the expiry it asked for (which was not set)."""
    finish = install_command(name, features)
    if days is not None:
        finish += f" --expires-after {days}"
    note = f" Its expiry ({days} days) was not set." if days else ""
    return (
        f"{hint or ''} Runtime {name} is kept, marked broken.{note} Once that is fixed, "
        f"finish it with: {finish}"
    ).strip()


NAME_RULE = (
    "NAME is the runtime's folder, runtimes/NAME: up to 100 of a-z, 0-9, '_', '.' and '-', "
    "starting with a letter or digit; not 'store' (the package store's) and no Windows "
    "device name (con, nul, aux, com1...)"
)


def check_name(name: str) -> None:
    """A runtime's name is its scope's last segment, so it follows storage's segment rule;
    checked before anything is made."""
    if SEGMENT.fullmatch(name) and not is_reserved(name) and name != "store":
        return
    if name.lower() == "store":
        why = "it is the package store's name"
    elif is_reserved(name):
        why = "it is a Windows device name"
    else:
        why = "it breaks the rule"
    fix = slug(name)
    usable = SEGMENT.fullmatch(fix) and not is_reserved(fix) and fix not in ("store", name)
    raise DeboxError(
        ErrorCategory.INVALID_INPUT,
        "INVALID_NAME",
        f"{name!r} can't name a runtime: {why}",
        f"{NAME_RULE}; "
        + (
            f"try {fix!r}: debox runtimes create {fix}"
            if usable
            else "e.g. debox runtimes create dev"
        ),
    )


def _summary(row: RuntimeRow) -> dict[str, Any]:
    keep = ("name", "scope", "status", "features", "packages", "built_at", "expires_at")
    return {k: v for k, v in row.to_dict().items() if k in keep}


def _outcome(changed: Changed, report: dict[str, Any], warnings: tuple[Issue, ...] = ()) -> Outcome:
    """A change's outcome: the runtime now, `report`, and its artifact (so @last finds it)."""
    art = changed.artifact_id
    return Outcome(
        report={**_summary(changed.row), **report, "artifact_id": art},
        warnings=warnings + changed.warnings,
        artifacts=(art,) if art else (),
    )


class Install(_Runtimes):
    """Install features, kits or plain libraries into a runtime, or set its expiry."""

    name = "runtimes.install"
    params_cls = InstallParams
    safety_tier = "S1"
    history_keys = ("name", "status", "fetched")

    def run(self, cat, p):
        days = None if p.expires_after is None else _days(p.expires_after)  # None: keep it
        row = self.row(cat, p.name)
        found = _catalog()
        feats = wanted(found, list(p.features), list(p.kit))
        changed = self.change(
            cat,
            row,
            "storage.env_add",
            features=feats,
            packages=list(p.package),
            expires_after_days=days,
        )
        done = changed.done
        report = {"added": done.get("added", []), "fetched": done.get("fetched", 0)}
        report |= {"note": done["note"]} if "note" in done else {}
        return _outcome(changed, report, found.warnings())


class Uninstall(_Runtimes):
    """Uninstall features, kits or plain libraries from a runtime."""

    name = "runtimes.uninstall"
    params_cls = ChangeParams
    safety_tier = "S1"
    history_keys = ("name", "status")

    def run(self, cat, p):
        row = self.row(cat, p.name)
        feats = normalized(list(p.features), list(p.kit))
        pkgs = list(p.package)
        if not feats and not pkgs:
            raise _invalid(
                "nothing to uninstall",
                f"Name features, kits or packages: debox runtimes uninstall {p.name} db[oracle] "
                "(--kit KIT, --package PKG). See what it holds: "
                f"debox runtimes show {p.name}",
            )
        changed = self.change(cat, row, "storage.env_remove", features=feats, packages=pkgs)
        return _outcome(changed, {"removed": changed.done.get("removed", [])})


class ListRuntimes(_Runtimes):
    """List runtimes: status, features, packages, size on disk, when built and last used."""

    name = "runtimes.list"
    safety_tier = "S0"

    def run(self, cat, p):
        rows, warnings = [], []
        for r in cat.all():
            size, issue = self.size(r)
            warnings += [issue] if issue else []
            rows.append(
                {
                    "name": r.name,
                    "status": r.status,
                    "features": ", ".join(r.features),
                    "packages": ", ".join(r.packages),
                    "size": None if size is None else human_size(size),
                    "bytes": size,
                    "made_by": r.made_by,
                    "built_at": r.built_at,
                    "expires_at": r.expires_at,
                    "last_used_at": r.last_used_at,
                    "last_error_code": r.last_error_code,
                }
            )
        return Outcome(report={"runtimes": rows}, warnings=tuple(warnings))

    def size(self, row: RuntimeRow) -> tuple[int | None, Issue | None]:
        """The runtime's bytes on disk, as storage measures its scope (one walk of the
        folder per runtime, its venv included); None, with why, when storage can't say."""
        seen = self.context.dispatch("storage.show", check=False, scope=row.scope, size=True)
        if seen.ok:
            return int(seen.report["bytes"]), None
        why = seen.errors[0]
        return None, Issue(
            "SIZE_UNKNOWN",
            f"runtime {row.name}'s size is unknown: {why.code}: {why.message}",
            why.hint or f"See what is wrong: debox runtimes check {row.name}",
        )


RECENT_RUNS = 10  # the runs `runtimes show` lists


class Show(_Runtimes):
    """Show a runtime: its definition, installed versions, unpinned packages and the last
    runs that ran in it."""

    name = "runtimes.show"
    params_cls = NameParams
    safety_tier = "S0"
    history_keys = ("name", "status")

    def run(self, cat, p):
        row = self.row(cat, p.name)
        report = row.to_dict()
        report["recent_runs"], warnings = self.recent_runs(row.name)
        try:
            now = self.context.dispatch("storage.env_status", scope=row.scope).report
        except DeboxError as exc:  # the row still says what the module knows
            warnings += (Issue.from_error(exc),)
            return Outcome(Status.PARTIAL, report=report, warnings=warnings)
        loose = set(now["not_pinned"])
        report.update(
            built=now["built"],
            features=now["features"],
            packages=[
                {"package": s, "lock": "not pinned" if s in loose else "pinned"}
                for s in now["packages"]
            ],
            installed=[{"name": n, "version": v} for n, v in now["installed"].items()],
            expires_after_days=now["expires_after_days"],
            python=now["python"],
            source=now["source"],
            stale=now["stale"],
        )
        if now["stale"]:
            said = ", ".join(sorted(now["stale"]))
            warnings += (
                Issue(
                    "RUNTIME_STALE",
                    f"runtime {row.name} does not match the checkout: {said}",
                    f"Rebuild it: debox runtimes reset {row.name}",
                ),
            )
        return Outcome(report=report, warnings=warnings)

    def recent_runs(self, name: str) -> tuple[list[dict[str, Any]], tuple[Issue, ...]]:
        """The last RECENT_RUNS runs that ran in runtime `name` (their history records
        `runtime`, as the executor's do), newest first, from the runs module."""
        got = self.context.dispatch(
            "runs.list", check=False, where=f"runtime={name}", all=True, limit=RECENT_RUNS
        )
        if not got.ok:
            return [], tuple(got.errors)
        keep = ("run_id", "operation", "status", "started")
        return [{k: r[k] for k in keep} for r in got.report["runs"]], ()


HANDLERS = (Plugins, Create, Install, Uninstall, ListRuntimes, Show)
