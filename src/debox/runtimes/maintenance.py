"""Runtime maintenance (the runtimes spec, operations table): reset, check, test, fetch, remove
and gc. Like the module's other operations they touch no folder themselves: each is one of
storage's environment operations, or `storage.trash` for a removal (only the runtimes module,
the scope's owner, may trash a runtime), dispatched as a child run.

A change (reset, remove) holds the runtime's change lock and waits for the calls and cursors
using it (`RuntimeChanges`); check and test hold a use lock, as a call does. A removed
runtime's files stay in the tenant's trash until `debox storage gc` empties it."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from debox.contracts import Issue, Status
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.packages import check_packages
from debox.core.params import Params
from debox.core.shell import quoted, word
from debox.core.tenant import TenantContext
from debox.runtime import HandlerContext, Outcome
from debox.runtimes import locks
from debox.runtimes.catalog import RuntimeCatalog, RuntimeRow
from debox.runtimes.common import (
    ARTIFACT_TYPE,
    FEATURES_HELP,
    MODULE_NAME,
    REMOVING,
    RUNTIME_ARG,
    STORE,
    NameParams,
    Names,
    human_size,
    not_being_removed,
    not_found,
    plugins,
    progress,
    summary,
)
from debox.runtimes.configs import RuntimesConfig
from debox.runtimes.handlers import Runtimes, outcome
from debox.runtimes.plugins import wanted
from debox.runtimes.select import AUTO, expired

log = logging.getLogger(__name__)

Keep = Callable[[RuntimeRow], bool]  # a runtime that must stay, seen under its change lock

GC_NOTE = "debox storage gc empties the tenant's trash and frees the disk"


# -- params -----------------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class ResetParams(Params):
    name: str = field(metadata=RUNTIME_ARG)
    dry_run: bool = field(
        default=False, metadata={"help": "Only show what a reset would delete and rebuild."}
    )


@dataclass(frozen=True, kw_only=True)
class PluginTestParams(Params):
    name: str = field(metadata=RUNTIME_ARG)
    plugin: str = field(
        metadata={
            "help": "The plugin whose tests run, e.g. echo (one the runtime has).",
            "positional": True,
        }
    )


@dataclass(frozen=True, kw_only=True)
class FetchParams(Params):
    features: Names = field(default=(), metadata={"help": FEATURES_HELP, "positional": True})
    kit: Names = field(
        default=(), metadata={"help": "Kits, e.g. fixedwidth (debox runtimes plugins --kind kit)."}
    )
    package: Names = field(
        default=(), metadata={"help": "Plain libraries from the index, e.g. 'requests>=2.31'."}
    )

    def __post_init__(self) -> None:
        check_packages(self.package)  # before the run is recorded: a URL may hold a token


@dataclass(frozen=True, kw_only=True)
class RemoveParams(Params):
    name: str = field(metadata=RUNTIME_ARG)
    dry_run: bool = field(default=False, metadata={"help": "Only show what would be removed."})


@dataclass(frozen=True, kw_only=True)
class GcParams(Params):
    dry_run: bool = field(
        default=False, metadata={"help": "Only list what would be removed, each with why."}
    )


# -- handlers ---------------------------------------------------------------------------------


class _Maintenance(Runtimes):
    @contextmanager
    def held(self, cat: RuntimeCatalog, name: str) -> Iterator[RuntimeRow]:
        """Runtime `name`'s row, read again under a use lock, which it holds as a call does:
        no change runs meanwhile. Waits up to `busy_wait_s` for a change to end
        (RUNTIME_BUSY). One removed before the lock was taken is RUNTIME_NOT_FOUND, and the
        lock folder the lock made again goes; one being removed is RUNTIME_BEING_REMOVED."""
        not_being_removed(self.row(cat, name))  # before the lock: a typo makes no lock folder
        where = locks.folder(cast(TenantContext, self.context.tenant), name)
        use = locks.for_use(
            where, wait_s=self.config.busy_wait_s, say=lambda what: progress(name, what)
        )
        with use:
            row = cat.get(name)
            if row is not None:
                yield not_being_removed(row)
                return
        locks.remove(where)  # its lock released first: remove takes the change lock
        raise not_found(cat, name)


class Reset(_Maintenance):
    """Delete a runtime's environment and rebuild it from its runtime.toml.

    Its expiry starts again from the new build."""

    name = "runtimes.reset"
    params_cls = ResetParams
    safety_tier = "S1"
    history_keys = ("name", "status", "dry_run", "fetched")

    def run(self, cat, p):
        row = not_being_removed(self.row(cat, p.name))
        if p.dry_run:
            seen = self.context.dispatch("storage.env_reset", scope=row.scope, dry_run=True)
            return {
                **summary(row),
                "dry_run": True,
                "would_delete": seen.report["would_delete"],
                "note": "a reset deletes these once the calls using the runtime end, then "
                "rebuilds them from its runtime.toml (the features and packages above)",
            }
        changed = self.change(cat, row, "storage.env_reset", dry_run=False)
        done = changed.done
        report = {"dry_run": False, "deleted": done.get("deleted", [])}
        return outcome(changed, report | {"fetched": done.get("fetched", 0)})


class Check(_Maintenance):
    """Run a runtime's self-test: its drivers import and its versions match main's."""

    name = "runtimes.check"
    params_cls = NameParams
    safety_tier = "S0"
    history_keys = ("name", "ok")

    def run(self, cat, p):
        with self.held(cat, p.name) as row:
            got = self.context.dispatch("storage.env_check", scope=row.scope)
        report = {"name": row.name, **{k: v for k, v in got.report.items() if k != "scope"}}
        warnings = tuple(got.warnings)
        if report["ok"]:
            return Outcome(report=report, warnings=warnings)
        if not warnings:  # storage says what failed when it can tell
            warnings = (
                Issue(
                    "CHECK_FAILED",
                    f"runtime {row.name}'s self-test did not pass",
                    f"Rebuild it: debox runtimes reset {row.name}; if that does not help, run "
                    f"a plugin's tests there: debox runtimes test {row.name} PLUGIN",
                ),
            )
        return Outcome(Status.PARTIAL, report=report, warnings=warnings)


class PluginTests(_Maintenance):
    """Run a plugin's tests from the checkout inside a runtime (pytest, not integration)."""

    name = "runtimes.test"
    params_cls = PluginTestParams
    safety_tier = "S1"
    history_keys = ("name", "plugin", "passed")

    def run(self, cat, p):
        with self.held(cat, p.name) as row:
            got = self.context.dispatch("storage.env_test", scope=row.scope, plugin=p.plugin)
        report = {"name": row.name, "plugin": p.plugin}
        report |= {"passed": got.report["passed"], "exit_code": got.report["exit_code"]}
        return Outcome(report=report, warnings=tuple(got.warnings))


class Fetch(_Maintenance):
    """Fill the package store ahead of time, e.g. before going offline.

    It fetches what features, kits or packages need, so installing them later needs no
    network."""

    name = "runtimes.fetch"
    params_cls = FetchParams
    safety_tier = "S1"
    history_keys = ("wheels", "fetched")

    def run(self, cat, p):
        found = plugins()
        feats = wanted(found, list(p.features), list(p.kit))
        self.context.dispatch("storage.ensure_module_scope", module=MODULE_NAME)
        self.make_store()
        packages = list(p.package)
        got = self.context.dispatch(
            "storage.env_fetch", store=STORE, features=feats, packages=packages
        ).report
        report = {"features": feats, "packages": packages}
        report |= {k: got[k] for k in ("wheels", "present", "fetched", "downloaded")}
        report["note"] = (
            "no runtime uses these wheels yet: debox runtimes gc keeps them for "
            f"keep_unused_days ({self.config.keep_unused_days}) after this fetch, then deletes "
            "those no runtime installed (debox runtimes install NAME ...)"
        )
        return Outcome(report=report, warnings=found.warnings())


class _Removing(_Maintenance):
    """What remove and gc share: one way to remove a runtime."""

    def remove(
        self, cat: RuntimeCatalog, name: str, *, unless: Keep | None = None
    ) -> tuple[dict[str, Any], tuple[Issue, ...]]:
        """Remove runtime `name` under its change lock, once no call or cursor uses it
        (RUNTIME_BUSY after `busy_wait_s`; nothing is stopped or killed). Its row is marked
        first (broken, REMOVING), so no call picks it; then its scope goes to the trash
        through storage, which also drops it from store.toml's users and clears its test
        logs; then its artifact; then its row, last. A remove that stops part-way, even
        killed, leaves a runtime that remove finds and finishes. Its lock folder goes once
        the lock is released. An empty report when `unless(row)` keeps it: asked under the
        lock before it waits for the calls using it (one a call took since gc listed it is
        kept at once), and again once they ended."""
        trashed: dict[str, Any] | None = None
        with self.change_lock(name) as lock:
            if unless is not None and unless(self.row(cat, name)):
                return {}, ()
            row = self.drained(cat, name, lock)
            if unless is not None and unless(row):
                return {}, ()
            cat.update(name, status="broken", last_error_code=REMOVING)
            try:
                trashed, warnings = self.trash(row)
                artifact_id = self.artifact_of(name)
                if artifact_id is not None:
                    self.context.dispatch("artifacts.remove", id=artifact_id)
                cat.delete(name)
            except BaseException as exc:
                _stopped(cat, row, exc, trashed=trashed is not None)
                raise
        stays = self.drop_lock_folder(locks.folder(cast(TenantContext, self.context.tenant), name))
        size = trashed.get("bytes", 0)
        if trashed:
            note = f"its files ({human_size(size)}) are in the tenant's trash: {GC_NOTE}"
        else:
            note = "its folder was in the tenant's trash already (a remove that stopped): "
            note += GC_NOTE
        note += f". To have it again, make it anew: {_again(row, datetime.now(UTC))}"
        if stays is not None:
            note += f". Its lock folder stays ({stays}); the next debox runtimes gc deletes it"
        report = {
            "name": name,
            "scope": row.scope,
            "dry_run": False,
            "trash_id": trashed.get("trash_id"),
            "bytes": size,
            "store_wheels": trashed.get("store_wheels", 0),
            "test_logs": trashed.get("test_logs", []),
            "artifact_id": artifact_id,
            "note": note,
        }
        return report, warnings

    def trash(self, row: RuntimeRow) -> tuple[dict[str, Any], tuple[Issue, ...]]:
        """storage.trash of the runtime's scope, as its owner: its report and warnings, or
        nothing when an earlier remove that stopped part-way trashed it already."""
        try:
            got = self.context.dispatch("storage.trash", scope=row.scope)
        except DeboxError as exc:
            if exc.code != "SCOPE_NOT_FOUND":
                raise
            return {}, ()
        return dict(got.report), tuple(got.warnings)

    def preview(self, row: RuntimeRow) -> dict[str, Any]:
        """What removing runtime `row` would remove: nothing changes, nothing is locked."""
        seen = self.context.dispatch("storage.trash", check=False, scope=row.scope, dry_run=True)
        if not seen.ok and seen.errors[0].code != "SCOPE_NOT_FOUND":
            seen.raise_for_error()
        trash = seen.report if seen.ok else {}
        return {
            "bytes": trash.get("bytes", 0),
            "store_wheels": trash.get("store_wheels", 0),
            "test_logs": trash.get("test_logs", []),
            "artifact_id": self.artifact_of(row.name),
        }

    def artifact_of(self, name: str) -> str | None:
        """The runtime's active artifact (archived ones stay, as history)."""
        got = self.context.dispatch("artifacts.get", check=False, type=ARTIFACT_TYPE, name=name)
        if not got.ok:
            if got.errors[0].code == "ARTIFACT_NOT_FOUND":
                return None
            got.raise_for_error()
        mine = got.report["module"] == MODULE_NAME and got.report["status"] == "active"
        return got.report["id"] if mine else None

    @staticmethod
    def drop_lock_folder(where: locks.LockFolder) -> str | None:
        """Delete a lock folder whose runtime is gone; one another process holds stays (the
        next runtimes gc tries again), and the reason is logged and returned."""
        why = locks.remove(where)
        if why is not None:
            log.info("runtime %s: its lock folder %s stays: %s", where.name, where.path, why)
        return why


class Remove(_Removing):
    """Remove a runtime into the tenant's trash; debox storage gc frees the disk.

    Its artifact and its record go too. The default runtime can only be reset."""

    name = "runtimes.remove"
    params_cls = RemoveParams
    safety_tier = "S2"
    history_keys = ("name", "dry_run", "trash_id", "bytes")

    def run(self, cat, p):
        if p.name == self.config.default:
            raise _default_only(p.name)
        row = self.row(cat, p.name)
        if not p.dry_run:
            report, warnings = self.remove(cat, row.name)
            return Outcome(report=report, warnings=warnings)
        seen = self.preview(row)
        note = f"removing it moves its files ({human_size(seen['bytes'])}) to the tenant's "
        note += f"trash, once the calls using it end; {GC_NOTE}"
        return {"name": row.name, "scope": row.scope, "dry_run": True, **seen, "note": note}


def _stopped(cat: RuntimeCatalog, row: RuntimeRow, exc: BaseException, *, trashed: bool) -> None:
    """A remove of runtime `row` (its row before the remove) that failed. Storage refused the
    trash on purpose (it puts back what it moved): the runtime is put back as it was. Anything
    else proves nothing: a bug's error (UNEXPECTED_ERROR, an INTERNAL one) or Ctrl-C may come
    after its folder moved, and so may any failure once it is in the trash. It stays marked
    (broken, REMOVING), as a killed remove leaves it: calls refuse it and only remove or gc
    act on it. The failure's code is the remove's own (its error, its run); the hint says to
    run the remove again."""
    if not trashed and _refused(exc):
        cat.update(row.name, status=row.status, last_error_code=row.last_error_code)
        return
    if isinstance(exc, DeboxError):
        exc.hint = (
            f"{exc.hint or ''} Runtime {row.name} may be in the trash already; once that is "
            f"fixed, finish removing it: debox runtimes remove {row.name}"
        ).strip()


def _refused(exc: BaseException) -> bool:
    """Whether storage refused on purpose: a DeboxError it raised, which changed nothing. A
    bug's error is INTERNAL (the dispatcher's UNEXPECTED_ERROR)."""
    return isinstance(exc, DeboxError) and exc.category is not ErrorCategory.INTERNAL


def _again(row: RuntimeRow, now: datetime) -> str:
    """The commands that make runtime `row` again, with its features, its expiry and its
    packages, then which days the expiry is: a removed runtime's scope is the runtimes
    module's, so storage restore refuses it."""
    make = [f"debox runtimes create {row.name}", *(f"--features {word(f)}" for f in row.features)]
    expiry = _expiry_days(row, now)
    if expiry is not None:
        make.append(f"--expires-after {expiry[0]}")
    said = " ".join(make)
    if row.packages:
        said += f"; then debox runtimes install {row.name} "
        said += " ".join(f"--package {quoted(p)}" for p in row.packages)
    if expiry is not None:
        said += f" (--expires-after {expiry[0]}: {expiry[1]})"
    return said


def _expiry_days(row: RuntimeRow, now: datetime) -> tuple[int, str] | None:
    """The days runtime `row` expires after, and which days they are. Its expiry counts from
    its build, so the days it was made with are the gap between the two; a row that keeps no
    build time gives the days it had left, rounded up. None: no expiry, or none left."""
    if row.expires_at is None:
        return None
    ends = _aware(row.expires_at)
    if row.built_at is not None:
        made = ends - _aware(row.built_at)
        if made > timedelta(0) and made % timedelta(days=1) == timedelta(0):
            return made.days, "the days it was made with"
    left = math.ceil((ends - now) / timedelta(days=1))
    return (left, "the days it had left, rounded up") if left > 0 else None


def _default_only(name: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.PERMISSION,
        "DEFAULT_RESET_ONLY",
        f"runtime {name} is the default runtime, which calls use when no other fits: it can "
        "only be reset",
        f"Rebuild it from its runtime.toml: debox runtimes reset {name}; drop features from it: "
        f"debox runtimes uninstall {name} FEATURE",
    )


class GcRules:
    """Which runtimes gc removes, and why (`runtimes doctor` names them before it does).
    Mixed into a runtimes handler: it reads the module's config and asks artifacts."""

    config: RuntimesConfig
    context: HandlerContext

    def why(self, row: RuntimeRow, now: datetime) -> str | None:
        """Why gc removes runtime `row`, or None: it stays. Raises when a pipeline's runtime
        can't be judged (`orphaned`)."""
        if row.name == self.config.default:
            return None  # rebuilt when it expires, never removed (nor marked: remove refuses it)
        if row.last_error_code == REMOVING:  # someone asked for it: finished as remove would
            return "a remove that did not finish"
        if row.made_by == "pipeline":
            return self.orphaned(row)  # rebuilt when it expires, as long as its pipeline is
        if expired(row, now):
            return f"expired ({row.expires_at})" if row.expires_at else "expired"
        if row.made_by == "auto" and row.name.startswith(AUTO):
            last = row.last_used_at or row.built_at or row.created_at
            days = (now - _aware(last)).days
            keep = self.config.keep_unused_days
            if days >= keep:
                return f"unused for {days} days (keep_unused_days {keep})"
        return None

    def orphaned(self, row: RuntimeRow) -> str | None:
        """Why a pipeline's runtime goes: its pipeline (`made_for`, `pipeline:<name>`) is no
        artifact any more. One whose pipeline can't be named stays, and so does one whose
        pipeline is archived (it can be restored). A lookup that fails otherwise raises: gc
        can't tell, so the caller keeps it with a warning."""
        kind, sep, name = (row.made_for or "").partition(":")
        if not sep or not kind or not name:
            return None
        got = self.context.dispatch("artifacts.get", check=False, type=kind, name=name)
        if got.ok:
            return None
        if got.errors[0].code != "ARTIFACT_NOT_FOUND":
            got.raise_for_error()
        return f"its {kind} {name} is gone"


class Gc(GcRules, _Removing):
    """Remove expired, unused and orphaned runtimes, and the wheels no runtime uses.

    Expired: not default or pipeline runtimes, which are rebuilt. Unused: auto-* runtimes
    unused for keep_unused_days. Orphaned: the runtimes of pipelines that are gone. It also
    finishes a remove that stopped part-way. Wheels: once their last fetch is
    keep_unused_days old. A busy runtime is skipped, with a warning."""

    name = "runtimes.gc"
    params_cls = GcParams
    safety_tier = "S1"
    history_keys = ("dry_run", "removed", "bytes")

    def run(self, cat, p):
        now = datetime.now(UTC)
        doomed, unknown = self.doomed(cat, now)
        if p.dry_run:
            items = [_item("runtime", r.name, why, self.preview(r)["bytes"]) for r, why in doomed]
            wheels, kept, warnings = self.wheels(dry_run=True, gone=[r.scope for r, _ in doomed])
            report = {"dry_run": True, "items": items + wheels, "kept": kept}
            warnings = (*unknown, *warnings)
            return self.done(report, warnings, partial=bool(warnings))
        items, warnings, skipped = [], list(unknown), bool(unknown)
        for r, why in doomed:
            try:  # looked at again under its lock: one used or rebuilt meanwhile stays
                got, more = self.remove(
                    cat, r.name, unless=lambda seen: self.why(seen, now) is None
                )
            except DeboxError as exc:  # a busy one first of all: gc goes on
                if exc.code == "RUNTIME_NOT_FOUND":  # another remove did it meanwhile
                    continue
                skipped = True
                message = f"runtime {r.name} was not removed ({why}): {exc.message}"
                warnings.append(Issue(exc.code, message, exc.hint))
                continue
            if got:
                items.append(_item("runtime", r.name, why, got["bytes"]))
                warnings += more
        wheels, kept, left = self.wheels(dry_run=False, gone=[])
        self.drop_leftovers(cat)
        report: dict[str, Any] = {"dry_run": False, "items": items + wheels, "kept": kept}
        if items:
            report["note"] = f"the runtimes' files are in the tenant's trash: {GC_NOTE}"
        return self.done(report, (*warnings, *left), partial=skipped or bool(left))

    @staticmethod
    def done(report: dict[str, Any], warnings: tuple | list, *, partial: bool) -> Outcome:
        report["bytes"] = sum(i["bytes"] for i in report["items"])
        if not report["dry_run"]:
            report["removed"] = len(report["items"])
        status = Status.PARTIAL if partial else Status.SUCCESS
        return Outcome(status, report=report, warnings=tuple(warnings))

    def doomed(
        self, cat: RuntimeCatalog, now: datetime
    ) -> tuple[list[tuple[RuntimeRow, str]], list[Issue]]:
        """The runtimes gc removes, each with why, and a warning for each it can't judge (its
        pipeline could not be looked up): those stay."""
        found, unknown = [], []
        for r in cat.all():
            try:
                why = self.why(r, now)
            except DeboxError as exc:
                message = f"runtime {r.name} is kept: whether its {_made_for(r)} is gone is "
                unknown.append(Issue(exc.code, message + f"unknown ({exc.message})", exc.hint))
                continue
            if why is not None:
                found.append((r, why))
        return found, unknown

    def wheels(
        self, *, dry_run: bool, gone: list[str]
    ) -> tuple[list[dict], list[dict], tuple[Issue, ...]]:
        """The store's wheels no runtime uses: those whose last fetch is keep_unused_days old
        (deleted, unless a dry run), those kept as they were fetched since, each with why,
        and the warnings."""
        try:
            got = self.context.dispatch(
                "storage.env_gc_store",
                dry_run=dry_run,
                gone=gone,
                keep_days=self.config.keep_unused_days,
            )
        except DeboxError as exc:
            if exc.code == "STORE_NOT_FOUND":  # no runtime was ever made
                return [], [], ()
            issue = Issue(exc.code, f"the package store was not cleaned: {exc.message}", exc.hint)
            return [], [], (issue,)

        def said(key: str) -> list[dict]:
            return [_item("wheel", w["wheel"], w["reason"], w["bytes"]) for w in got.report[key]]

        return said("wheels"), said("kept"), tuple(got.warnings)

    def drop_leftovers(self, cat: RuntimeCatalog) -> None:
        """The lock folders of runtimes that are gone (a remove left one someone held)."""
        for where in locks.folders(cast(TenantContext, self.context.tenant)):
            if cat.get(where.name) is None:
                self.drop_lock_folder(where)


def _made_for(row: RuntimeRow) -> str:
    """`pipeline:sales` as people say it: pipeline sales."""
    return (row.made_for or "").replace(":", " ", 1)


def _item(kind: str, name: str, reason: str, size: int) -> dict[str, Any]:
    return {"kind": kind, "name": name, "reason": reason, "bytes": size}


def _aware(stamp: str) -> datetime:
    at = datetime.fromisoformat(stamp)
    return at if at.tzinfo else at.replace(tzinfo=UTC)


HANDLERS = (Reset, Check, PluginTests, Fetch, Remove, Gc)
