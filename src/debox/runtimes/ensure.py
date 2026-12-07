"""Making a runtime ready for a call (the runtimes spec, "Choosing a runtime", and the
executor's step 3). `ensure_runtime` is what the executor calls before it runs a ticket:

1. It chooses the runtime: the plan's own (`Plan.runtime`, from `planner.use_runtime`), else
   one that has every feature (`select.select`), else `default`.
2. It takes that runtime's change lock, so no other process changes it meanwhile, and looks
   at it again under the lock: a second call that waited for the first one's build finds it
   built and changes nothing. A ready runtime's drift check (`storage.env_status`) runs
   before the lock, so calls that find nothing to change never queue on it just to look;
   under the lock it runs again only when it found drift or the runtime changed meanwhile.
3. It makes the runtime what the call needs, each step one change through storage
   (`RuntimeChanges.change`), with a line on stderr saying what and why:
   - a missing runtime is created (`default` with nothing but debox, `auto-*` with the
     features `default` can't take, a pipeline's own for its pipeline);
   - one left `building` by a process that died, `broken` by a failed change, or past its
     expiry is rebuilt (`env_reset`), and so is one built from another checkout; one whose
     first build storage refused before changing anything is built again (`env_add`); one a
     remove left marked (`REMOVING`) is refused (RUNTIME_BEING_REMOVED), never rebuilt;
   - one built for another debox version, or whose plugins' `pyproject.toml` changed, is
     synced (`env_sync`);
   - what it lacks is installed (`env_add`). When uv can't install that next to what
     `default` holds (ENV_CONFLICT), the features get a runtime of their own, `auto-<hash>`;
     PACKAGES_UNAVAILABLE never makes one.
   Each change first waits for the calls using the runtime to end, saying so on stderr.
   With `auto_install` off nothing is installed into `default` (a `default` the call makes
   holds debox alone), with `auto_create` off no `default` or `auto-*` runtime is made: the
   call fails with FEATURE_MISSING and the command that would. A pipeline's own runtime is
   made and filled either way.
4. It turns the change lock into a use lock (no change can slip in between) and returns the
   runtime with it, in `Ready`. The call keeps the lock while it runs, or hands it to the
   cursor it opens; releasing it lets changes in again.

`foresee` works the same steps out without taking them, for `runtimes explain`."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from debox.contracts import Issue
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.shell import word
from debox.runtime import HandlerContext
from debox.runtime.planner import debox_version
from debox.runtimes.catalog import RuntimeCatalog, RuntimeRow
from debox.runtimes.common import (
    check_name,
    not_being_removed,
    not_found,
    progress,
    timestamp,
)
from debox.runtimes.handlers import KEEPS, RuntimeChanges, install_command
from debox.runtimes.locks import ChangeLock, UseLock
from debox.runtimes.select import auto_name, expired, features_of, fits, lacking, select, units

# selected: chosen as it is, only kept up to date; named: the plan's runtime, which must
# have every feature; default, auto and dedicated (a pipeline's own) are made and filled
Kind = Literal["selected", "named", "default", "auto", "dedicated"]


@dataclass(frozen=True)
class Ready:
    """The runtime a call runs in, held for it: `lock` is the use lock the call (or the cursor
    it opens) keeps until it ends; release it once (`lock.release()`). `installed` is what
    was installed for the call, and `warnings` what the changes on the way warned."""

    row: RuntimeRow
    lock: UseLock
    installed: tuple[str, ...] = ()
    warnings: tuple[Issue, ...] = ()


@dataclass(frozen=True)
class _Target:
    name: str
    kind: Kind
    made_for: str | None = None
    why: str = ""  # what it is made for: "creating it <why>"


@dataclass(frozen=True)
class Foreseen:
    """What `ensure_runtime` would do for a call, worked out without doing it (`runtimes
    explain`): the runtime; `create`, why it would be made ("" when it exists), with
    `create_with`; a rebuild, sync or build `first`, as (verb, why); what it would `install`
    then; the `auto-*` runtime an ENV_CONFLICT would make instead (`conflict`); and the error
    the call would stop with (`refused`; then the rest says how far it would get)."""

    runtime: str
    create: str = ""
    create_with: tuple[str, ...] = ()
    first: tuple[str, str] | None = None
    install: tuple[str, ...] = ()
    conflict: str | None = None
    refused: DeboxError | None = None


def ensure_runtime(
    context: HandlerContext,
    features: Iterable[str],
    *,
    runtime: str | None = None,
    made_for: str | None = None,
) -> Ready:
    """Make a runtime ready for a call that needs `features`, and hold it for the call.
    `runtime` and `made_for` are the plan's own runtime (`Plan.runtime`, `Plan.made_for`):
    with `made_for` it is made and filled for the plan; without, it must have every feature.
    `context` is the runtimes module's (the executor's): every change is its child run."""
    return _Ensure(context, features).run(runtime, made_for)


def foresee(
    context: HandlerContext,
    features: Iterable[str],
    *,
    runtime: str | None = None,
    made_for: str | None = None,
) -> Foreseen:
    """What `ensure_runtime` would do with the same arguments, by the same rules, doing none
    of it: nothing is made, changed, marked or locked. It reads the catalog, and the chosen
    runtime's `storage.env_status` when it would check it for drift."""
    return _Ensure(context, features).foresee(runtime, made_for)


@dataclass(frozen=True)
class _Look:
    """A drift check that found none, made before the change lock, and the runtime's row as
    it was then: it stands under the lock while the row is the same."""

    key: tuple[Any, ...]
    status: Mapping[str, Any]


def _key(row: RuntimeRow) -> tuple[Any, ...]:
    """What a change of the runtime changes in its row (not `last_used_at`: every call sets
    it, so another call running in it would void the look)."""
    return (row.scope, row.status, row.built_at, row.debox_version, row.features, row.packages)


class _Ensure(RuntimeChanges):
    def __init__(self, context: HandlerContext, features: Iterable[str]) -> None:
        self.context = context
        self.needed = features_of(units(features))  # INVALID_PARAMS for a malformed one
        self.warnings: list[Issue] = []
        self.looked: _Look | None = None

    def run(self, runtime: str | None, made_for: str | None) -> Ready:
        now = datetime.now(UTC)
        with RuntimeCatalog.for_tenant(self.context.tenant) as cat:
            for row in cat.all():  # past its expiry: never chosen again until rebuilt
                if row.status == "ready" and row.expires_at and expired(row, now):
                    cat.mark_expired(row.name, row.expires_at)
            target = self.first(cat, runtime, made_for, now)
            while True:  # a chosen runtime that changed meanwhile, then a conflict: twice at most
                got = self.attempt(cat, target, now)
                if isinstance(got, Ready):
                    return got
                target = got

    def foresee(self, runtime: str | None, made_for: str | None) -> Foreseen:
        now = datetime.now(UTC)
        with RuntimeCatalog.for_tenant(self.context.tenant) as cat:
            target: _Target | None = None
            try:
                target = self.first(cat, runtime, made_for, now)
                return self.foreseen(cat, target, cat.get(target.name), now)
            except DeboxError as exc:
                name = target.name if target is not None else runtime or self.config.default
                return Foreseen(name, refused=exc)

    def foreseen(
        self, cat: RuntimeCatalog, target: _Target, row: RuntimeRow | None, now: datetime
    ) -> Foreseen:
        """`attempt` and `prepare` for `target`, as far as a call would get, read only; an
        error the call would stop with is raised."""
        conflict = auto_name(self.needed) if target.kind == "default" else None
        if row is None:
            if target.kind == "named":
                raise not_found(cat, target.name)
            if not self.config.auto_create and target.kind != "dedicated":
                raise _missing(target, self.needed, exists=False, flag="auto_create")
            made_with = () if target.kind == "default" else self.needed
            todo = lacking(self.needed, made_with)
            self.may_install(target, todo)
            return Foreseen(
                target.name,
                create=target.why,
                create_with=made_with,
                install=todo,
                conflict=conflict if todo else None,
            )
        not_being_removed(row)
        todo = lacking(self.needed, row.features)
        self.may_install(target, todo)
        step: tuple[str, str] | None = None
        if row.status == "building":  # its builder may still run: the call waits for it
            step = ("rebuild", "a change of it stopped part-way (or runs: the call waits)")
        elif (renew := self.renewal(row, now)) != ("", ""):
            step = ("rebuild", renew[0]) if renew[0] else ("sync", renew[1])
        elif row.status == "broken":  # a first build storage refused: built again
            step = ("build", f"its first build was refused ({row.last_error_code})")
        return Foreseen(target.name, first=step, install=todo, conflict=conflict if todo else None)

    def first(
        self, cat: RuntimeCatalog, runtime: str | None, made_for: str | None, now: datetime
    ) -> _Target:
        if runtime is not None:
            check_name(runtime)
            if made_for is None:
                return _Target(runtime, "named")
            return _Target(runtime, "dedicated", made_for, f"for {made_for}")
        default = self.config.default
        choice = select(frozenset(self.needed), cat.all(), default=default, now=now)
        return self.default() if choice.name == default else _Target(choice.name, "selected")

    def default(self) -> _Target:
        check_name(self.config.default)
        return _Target(self.config.default, "default", why="with debox only (first runtime call)")

    def auto(self, conflicted: str) -> _Target:
        said = ", ".join(self.needed)
        why = f"for {said}, which runtime {conflicted} can't take (ENV_CONFLICT)"
        return _Target(auto_name(self.needed), "auto", why=why)

    def attempt(self, cat: RuntimeCatalog, target: _Target, now: datetime) -> Ready | _Target:
        """Make `target` ready under its change lock and hold it, or say which runtime to
        try instead. One a remove left marked (REMOVING) is refused: only remove finishes it;
        a selected one that was marked since it was chosen gives way to `default`."""
        before = cat.get(target.name)
        if target.kind == "named" and before is None:
            raise not_found(cat, target.name)  # before its lock: a typo leaves no lock folder
        if before is not None and target.kind != "selected":
            not_being_removed(before)  # before its lock, which a running remove holds
        self.look(cat, target.name, now)
        gate = self.change_lock(target.name)
        try:
            row = cat.get(target.name)
            if target.kind == "selected" and not (
                row is not None and fits(row, units(self.needed), now, debox_version())
            ):
                gate.release()
                return self.default()  # it changed since it was chosen
            if row is not None:
                not_being_removed(row)
            installed = self.prepare(cat, target, row, gate, now)
            use = gate.downgrade()
        except DeboxError as exc:
            gate.release()
            if exc.code == "ENV_CONFLICT" and target.kind == "default":
                return self.auto(target.name)
            raise
        except BaseException:
            gate.release()
            raise
        try:
            cat.update(target.name, last_used_at=timestamp())
            return Ready(self.row(cat, target.name), use, installed, tuple(self.warnings))
        except BaseException:
            use.release()
            raise

    def prepare(
        self,
        cat: RuntimeCatalog,
        target: _Target,
        row: RuntimeRow | None,
        gate: ChangeLock,
        now: datetime,
    ) -> tuple[str, ...]:
        """Create, rebuild or sync the runtime as it needs, then install what it lacks.
        Returns what was installed."""
        made_with: tuple[str, ...] = ()
        if row is None:
            if target.kind == "named":
                raise not_found(cat, target.name)
            if not self.config.auto_create and target.kind != "dedicated":
                raise _missing(target, self.needed, exists=False, flag="auto_create")
            progress(target.name, f"creating it {target.why}")
            # default starts with debox alone (the spec); the others are made for these
            # features, in one build: a clash among them leaves it broken and never built,
            # and the next such call tries that build again (`needs`)
            made_with = () if target.kind == "default" else self.needed
            made_by = "pipeline" if target.kind == "dedicated" else "auto"
            changed, taken = self.make(
                cat,
                target.name,
                lock=gate,
                made_by=made_by,
                made_for=target.made_for,
                features=made_with,
                days=self.expiry_days(None),
            )
            self.warnings += [*taken, *changed.warnings]
            row = changed.row
        else:
            self.may_install(target, lacking(self.needed, row.features))
            self.renew(cat, row, gate, now)
            row = self.row(cat, row.name)
        todo = lacking(self.needed, row.features)
        self.may_install(target, todo)
        if todo or row.status == "broken":  # broken still: a first build storage refused
            gate.drain()  # said only once the runtime can be changed
            if todo:
                progress(target.name, f"installing {', '.join(todo)} (first use)")
            else:
                why = f"its first build was refused ({row.last_error_code})"
                progress(target.name, f"building it, as {why}")
            changed = self.change(
                cat,
                row,
                "storage.env_add",
                lock=gate,
                features=list(todo),
                packages=[],
                expires_after_days=None,
            )
            self.warnings += changed.warnings
        return (*made_with, *todo)

    def may_install(self, target: _Target, todo: tuple[str, ...]) -> None:
        """FEATURE_MISSING when the call may not install `todo` itself: into the plan's named
        runtime, or into `default` with auto_install off. `auto-*` and pipeline runtimes are
        made for their features and get them either way; a selected one lacks nothing."""
        if not todo:
            return
        if target.kind == "named":
            raise _missing(target, todo, exists=True, flag=None)
        if target.kind == "default" and not self.config.auto_install:
            raise _missing(target, todo, exists=True, flag="auto_install")

    def renew(self, cat: RuntimeCatalog, row: RuntimeRow, gate: ChangeLock, now: datetime) -> None:
        """Rebuild (`env_reset`) or sync (`env_sync`) the runtime when it needs it."""
        rebuild, sync = self.needs(cat, row, now)
        if not (rebuild or sync):
            return
        gate.drain()  # said only once the runtime can be changed
        if rebuild:
            progress(row.name, f"rebuilding it, as {rebuild}")
            done = self.change(cat, row, "storage.env_reset", lock=gate, dry_run=False)
        else:
            progress(row.name, f"syncing it, as {sync}")
            done = self.change(cat, row, "storage.env_sync", lock=gate)
        self.warnings += done.warnings

    def look(self, cat: RuntimeCatalog, name: str, now: datetime) -> None:
        """Check a ready runtime for drift before its change lock. Only a look that finds no
        drift is kept: drift is looked at again under the lock (another call may have synced
        it meanwhile), and a failed look leaves the check to the lock's."""
        self.looked = None
        row = cat.get(name)
        if row is None or row.status != "ready" or expired(row, now):
            return
        status = self.context.dispatch("storage.env_status", check=False, scope=row.scope)
        if status.ok and status.report["built"] and not status.report["stale"]:
            self.looked = _Look(_key(row), status.report)

    def status(self, row: RuntimeRow) -> Mapping[str, Any]:
        """The runtime's env_status: the look before the lock while the row is the same,
        else a fresh one."""
        if self.looked is not None and self.looked.key == _key(row):
            return self.looked.status
        return self.context.dispatch("storage.env_status", scope=row.scope).raise_for_error().report

    def needs(self, cat: RuntimeCatalog, row: RuntimeRow, now: datetime) -> tuple[str, str]:
        """Why the runtime must be rebuilt, else why it must be synced ("" for neither).
        Under the change lock, a row still `building` has lost its builder (its process
        died): it is marked broken (INTERRUPTED) here, then rebuilt."""
        if row.status == "building":
            cat.update(row.name, status="broken", last_error_code="INTERRUPTED")
            return "an earlier change of it was interrupted", ""
        return self.renewal(row, now)

    def renewal(self, row: RuntimeRow, now: datetime) -> tuple[str, str]:
        """`needs` for a runtime that is not `building`, read only (it reads env_status). A
        broken one that was never built, whose build storage refused before it changed
        anything (KEEPS), is not rebuilt: `prepare` runs that build again."""
        if row.status == "broken" and row.built_at is None and row.last_error_code in KEEPS:
            return "", ""
        if row.status == "broken":
            return f"its last change failed ({row.last_error_code or 'UNEXPECTED_ERROR'})", ""
        if expired(row, now):
            return "it expired" + (f" on {row.expires_at[:10]}" if row.expires_at else ""), ""
        return behind(row, self.status(row))


def behind(row: RuntimeRow, status: Mapping[str, Any]) -> tuple[str, str]:
    """Why a ready runtime, unexpired, must be rebuilt, else why it must be synced ("" for
    neither), from its row and its `storage.env_status` (`runtimes doctor` says it too)."""
    stale = status["stale"]
    if "source" in stale:
        return "it was built from another checkout", ""
    why = []
    if row.debox_version != (main := debox_version()):
        why.append(f"it was built for debox {row.debox_version} (main: {main})")
    if changed := sorted(k for k in stale if k != "source"):  # plugins/<name>/pyproject.toml
        why.append(f"{', '.join(changed)} changed")
    if not status["built"]:
        why.append("its environment is missing")
    return "", "; ".join(why)


def _missing(
    target: _Target, todo: tuple[str, ...], *, exists: bool, flag: str | None
) -> DeboxError:
    """FEATURE_MISSING, ending with the command that fixes it (the CLI parses it as is)."""
    said = ", ".join(todo)
    if exists:
        message = f"runtime {target.name} lacks {said}"
        fix = f"Install {'it' if len(todo) == 1 else 'them'}: {install_command(target.name, todo)}"
    else:
        message = f"runtime {target.name} does not exist; it would be made {target.why}"
        made = ["debox runtimes create", target.name, *(f"--features {word(f)}" for f in todo)]
        fix = f"Make it: {' '.join(made)}"
    if flag == "auto_install":
        why = "auto_install is off in the runtimes config, so a call installs nothing itself."
    elif flag == "auto_create":
        why = "auto_create is off in the runtimes config, so a call makes no runtime itself."
    else:
        why = f"The call's plan names runtime {target.name}, so nothing is installed for it."
    return DeboxError(ErrorCategory.NOT_FOUND, "FEATURE_MISSING", message, f"{why} {fix}")
