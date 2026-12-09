"""Storage operations as handlers; the work is in `scopes`."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any, Literal

from debox.contracts import Issue
from debox.contracts import Status as ResultStatus
from debox.core import jupyter
from debox.core.classification import LEVELS
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import Params
from debox.core.paths import LAKE_TOML, other_tenant_error
from debox.core.tenant import case_insensitive, path_in_other_tenant
from debox.dispatch import SESSION_CALLER, Handler, Outcome, Request
from debox.dispatch.files import IfExists
from debox.storage import copying, envgc, envs, projects, reading, scopes, temp, trash
from debox.storage.catalog import StorageCatalog
from debox.storage.configs import Classification, LakeConfig, ProjectConfig
from debox.storage.fsutil import tree_size
from debox.storage.uv import SubprocessUv, UvRunner

_SCOPE = {"help": "Scope name, e.g. work/2026-q3.", "positional": True, "complete": "scope"}
_PATH = {
    "help": "Path inside the scope, e.g. raw/a.csv.",
    "positional": True,
    "complete": "scope_path",
}
Kind = Literal["folder", "lake", "project", "runtime", "store", "temp"]
Status = Literal["open", "done", "archived"]


@dataclass(frozen=True, kw_only=True)
class ScopeParams(Params):
    scope: str = field(metadata=_SCOPE)


@dataclass(frozen=True, kw_only=True)
class ShowParams(Params):
    scope: str = field(metadata=_SCOPE)
    size: bool = field(
        default=False,
        metadata={
            "help": "Also count its bytes (every file under its folder, child scopes "
            "included); it reads the whole folder, so a big scope takes a while."
        },
    )


@dataclass(frozen=True, kw_only=True)
class CreateParams(Params):
    scope: str = field(metadata=_SCOPE)
    kind: Kind = field(default="folder", metadata={"help": "Fixed once created."})
    lake: LakeConfig | dict[str, Any] | None = field(
        default=None, metadata={"help": "LakeConfig (JSON on the CLI) for a lake."}
    )
    project: ProjectConfig | dict[str, Any] | None = field(
        default=None, metadata={"help": "ProjectConfig (JSON on the CLI) for a project."}
    )
    purpose: str | None = field(default=None, metadata={"help": "What the scope is for."})
    classification: Classification | None = field(
        default=None, metadata={"help": "Data level: public|internal|confidential|restricted."}
    )
    alias: str | None = field(
        default=None, metadata={"help": "Lake schema name (default: last segment)."}
    )


@dataclass(frozen=True, kw_only=True)
class ListParams(Params):
    kind: Literal["folder", "lake", "project", "module", "runtime", "store", "temp"] | None = field(
        default=None, metadata={"help": "Only this kind."}
    )
    status: Status | None = field(default=None, metadata={"help": "Only this status."})
    under: str | None = field(
        default=None, metadata={"help": "Only this scope and its children.", "complete": "scope"}
    )


@dataclass(frozen=True, kw_only=True)
class MarkParams(Params):
    scope: str = field(metadata=_SCOPE)
    status: Status | None = field(default=None, metadata={"help": "New status."})
    alias: str | None = field(default=None, metadata={"help": "New lake alias."})
    classification: Classification | Literal[""] | None = field(
        default=None, metadata={"help": "New level ('' clears it)."}
    )
    purpose: str | None = field(default=None, metadata={"help": "New purpose ('' clears it)."})
    kind: str | None = field(default=None, metadata={"help": "Not changeable; see the error."})


@dataclass(frozen=True, kw_only=True)
class RenameParams(Params):
    scope: str = field(metadata=_SCOPE)
    new: str = field(metadata={"help": "New last segment.", "positional": True})
    dry_run: bool = field(default=False, metadata={"help": "Only show what would move."})


@dataclass(frozen=True, kw_only=True)
class MoveParams(Params):
    scope: str = field(metadata=_SCOPE)
    under: str = field(
        default="",
        metadata={"help": "New parent scope (default: the top level).", "complete": "scope"},
    )
    dry_run: bool = field(default=False, metadata={"help": "Only show what would move."})


@dataclass(frozen=True, kw_only=True)
class EnsureParams(Params):
    module: str = field(metadata={"help": "The calling module's name.", "positional": True})


@dataclass(frozen=True, kw_only=True)
class PathParams(Params):
    scope: str = field(metadata=_SCOPE)
    relative: str = field(
        default="", metadata={"help": "Path inside the scope.", "complete": "scope_path"}
    )
    write: bool = field(
        default=False,
        metadata={
            "help": "A path to write to: the owner in its scope, you in your scopes "
            "(modules write user scopes with write_file)."
        },
    )


@dataclass(frozen=True, kw_only=True)
class CompleteParams(Params):
    scope: str = field(metadata=_SCOPE)
    prefix: str = field(default="", metadata={"help": "What is typed so far."})


@dataclass(frozen=True, kw_only=True)
class MkdirParams(Params):
    scope: str = field(metadata=_SCOPE)
    path: str = field(metadata=_PATH)


@dataclass(frozen=True, kw_only=True)
class WriteFileParams(Params):
    scope: str = field(metadata=_SCOPE)
    path: str = field(metadata=_PATH)
    if_exists: IfExists = field(
        default="fail",
        metadata={"help": "What to do with a file that exists: fail, overwrite or skip."},
    )
    allow_classification: Classification | None = field(
        default=None, metadata={"help": "Write data up to this level into a laxer scope, once."}
    )
    classification: Classification | None = field(
        default=None, metadata={"help": "The value's level (from its producer).", "internal": True}
    )
    from_file: str | None = field(
        default=None, metadata={"help": "Local file whose bytes to write (CLI input)."}
    )
    staged: str | None = field(
        default=None,
        metadata={
            "help": "A file in a temp scope, moved into place (a runtime call's output).",
            "internal": True,
        },
    )
    dry_run: bool = field(
        default=False,
        metadata={
            "help": "Only check where it would go (the scope, the level, --if-exists) and "
            "the source given; write nothing."
        },
    )


@dataclass(frozen=True, kw_only=True)
class WriteFilesParams(Params):
    scope: str = field(metadata=_SCOPE)
    names: tuple[str, ...] = field(
        metadata={
            "help": "Each file's path under `dir` (run history keeps how many, not the names).",
            "unrecorded": True,
        }
    )
    dir: str = field(default="", metadata={"help": "The folder in the scope the names are under."})
    staged: str | None = field(
        default=None,
        metadata={
            "help": "A folder in the caller's temp scope holding each file at its name "
            "(needed unless dry_run).",
            "internal": True,
        },
    )
    if_exists: IfExists = field(
        default="fail",
        metadata={"help": "What to do with a file that exists: fail, overwrite or skip."},
    )
    allow_classification: Classification | None = field(
        default=None, metadata={"help": "Write data up to this level into a laxer scope, once."}
    )
    classification: Classification | None = field(
        default=None, metadata={"help": "The files' level (from their producer).", "internal": True}
    )
    dry_run: bool = field(
        default=False,
        metadata={"help": "Only check every target and say what each write would do."},
    )


@dataclass(frozen=True, kw_only=True)
class TrashParams(Params):
    scope: str = field(metadata=_SCOPE)
    path: str | None = field(
        default=None,
        metadata={
            "help": "File or folder inside the scope (default: the whole scope).",
            "positional": True,
            "complete": "scope_path",
        },
    )
    lake_table: bool = field(
        default=False, metadata={"help": "A lake table (dataset drop only).", "internal": True}
    )
    dry_run: bool = field(default=False, metadata={"help": "Only show what would be trashed."})
    force: bool = field(
        default=False, metadata={"help": "Trash a project even with unsaved work in it."}
    )


@dataclass(frozen=True, kw_only=True)
class RestoreParams(Params):
    trash_id: str = field(
        metadata={
            "help": "Trash id (debox storage trash_list).",
            "positional": True,
            "complete": "trash",
        }
    )
    as_: str | None = field(
        default=None, metadata={"help": "Restore under this last segment instead (a free name)."}
    )
    to: str | None = field(
        default=None,
        metadata={"help": "Restore into this existing scope instead.", "complete": "scope"},
    )
    allow_classification: Classification | None = field(
        default=None, metadata={"help": "Restore data up to this level into a laxer scope, once."}
    )


@dataclass(frozen=True, kw_only=True)
class TrashListParams(Params):
    scope: str | None = field(
        default=None,
        metadata={"help": "Only items from this scope and its children.", "complete": "scope"},
    )


@dataclass(frozen=True, kw_only=True)
class GcParams(Params):
    older_than: str | None = field(
        default=None,
        metadata={"help": "Age like 7d, 12h, 30m or 90s (default: StorageConfig trash_days)."},
    )
    dry_run: bool = field(default=False, metadata={"help": "Only list what would be emptied."})


@dataclass(frozen=True, kw_only=True)
class SearchParams(Params):
    scope: str | None = field(
        default=None, metadata={"help": "Only this scope (default: all).", "complete": "scope"}
    )
    name: str | None = field(
        default=None, metadata={"help": "File name glob (*.csv) or part of it, any case."}
    )
    text: str | None = field(
        default=None, metadata={"help": "Text inside files, any case; shows the lines."}
    )
    limit: int = field(default=200, metadata={"help": "At most this many matches."})
    newer_than: str | None = field(
        default=None, metadata={"help": "Only files changed within this age, e.g. 2d."}
    )
    older_than: str | None = field(
        default=None, metadata={"help": "Only files not changed for this age, e.g. 30d."}
    )
    min_bytes: int | None = field(default=None, metadata={"help": "Only files at least this big."})
    max_bytes: int | None = field(default=None, metadata={"help": "Only files at most this big."})


@dataclass(frozen=True, kw_only=True)
class CopyInParams(Params):
    scope: str = field(metadata=_SCOPE)
    source: str = field(
        metadata={
            "help": "An outside file or folder, or SCOPE:PATH (e.g. raw:2026/a.csv).",
            "positional": True,
        }
    )
    path: str | None = field(
        default=None,
        metadata={
            "help": "Where in the scope (default: the source's name).",
            "complete": "scope_path",
        },
    )
    allow_classification: Classification | None = field(
        default=None, metadata={"help": "Copy data up to this level into a laxer scope, once."}
    )
    if_exists: IfExists = field(
        default="fail",
        metadata={
            "help": "What to do with a file that exists: fail, overwrite (a folder is merged) "
            "or skip (a folder's existing files are kept)."
        },
    )
    mode: Literal["copy", "move"] = field(
        default="copy",
        metadata={
            "help": "copy (the original stays), or move an outside file or folder: renamed "
            "on the same disk, else copied, checked (SHA-256) and the original deleted."
        },
    )
    confirm: bool = field(
        default=False,
        metadata={
            "help": "Copy a large file without asking (a terminal asks above StorageConfig "
            "copy_warn_bytes, 1 GiB)."
        },
    )
    dry_run: bool = field(
        default=False,
        metadata={"help": "Only check, and show what would be copied, its size and the prompt."},
    )


@dataclass(frozen=True, kw_only=True)
class TempCreateParams(Params):
    purpose: str = field(metadata={"help": "What the call is, e.g. `echo.say run <run id>`."})
    session: str = field(metadata={"help": "The calling session's id (Dispatcher.session_id)."})


@dataclass(frozen=True, kw_only=True)
class TempSweepParams(Params):
    session: str = field(metadata={"help": "The sweeping session's id (Dispatcher.session_id)."})
    closing: bool = field(
        default=False, metadata={"help": "The session is closing: its own temp scopes go too."}
    )


class _Storage(Handler):
    module = "storage"
    params_cls = ScopeParams
    safety_tier = "S1"

    def on_handle(self, request: Request) -> Outcome:
        try:
            with StorageCatalog.for_tenant(self.context.tenant) as cat:
                report = self.run(cat, self.context.tenant.files_root, request.params, request)
        except DeboxError as exc:
            left = getattr(exc, WARNINGS, ())
            if not left:
                raise
            return Outcome(
                ResultStatus.FAILED, errors=(Issue.from_error(exc),), warnings=tuple(left)
            )
        warnings = tuple(report.pop(WARNINGS, ()))
        partly = tuple(report.pop(PARTIAL, ()))
        value = report.pop(VALUE, None)
        touched = (report["artifact_id"],) if "artifact_id" in report else ()
        return Outcome(
            ResultStatus.PARTIAL if partly else ResultStatus.SUCCESS,
            report=report,
            warnings=warnings,
            errors=partly,
            artifacts=touched,
            value=value,
        )

    # -- the artifact registry: a scope's artifact id is its scope id --------------------

    def registry(self) -> bool:
        return any(o.name == "artifacts.register" for o in self.context.dispatcher.operations())

    @contextmanager
    def registering(self, cat: StorageCatalog) -> Iterator[Callable[[dict], None] | None]:
        """`register(row)` for scopes made in one storage transaction (None without the
        registry). If the step fails, the artifacts it registered are removed again, so
        the rolled-back scopes leave none behind (best effort: what stays is a warning)."""
        if not self.registry():
            yield None
            return
        done: list[str] = []
        try:
            yield lambda row: self.register(cat, row, done)
        except BaseException as exc:
            left = []
            for aid in done:
                try:
                    self.context.dispatch("artifacts.remove", id=aid)
                except DeboxError:
                    left.append(aid)
            if left and isinstance(exc, DeboxError):
                setattr(exc, WARNINGS, [_left_behind(left)])
            raise

    def register(self, cat: StorageCatalog, row: dict[str, Any], done: list[str]) -> None:
        if row["kind"] not in ARTIFACT_TYPES:
            return
        op, params = _registration(row)
        try:
            res = self.context.dispatch(op, **params)
        except DeboxError as exc:
            if exc.code != "ARTIFACT_EXISTS" or not self.take_over(cat, params):
                raise
            res = self.context.dispatch(op, **params)
        if "note" not in res.report:  # new, not "already registered"
            done.append(row["id"])

    def take_over(self, cat: StorageCatalog, params: dict[str, Any]) -> bool:
        """The name is held by an orphan (doctor's rule: an active storage artifact whose id
        is no scope), left by a crash between the two commits: archive it."""
        got = self.context.dispatch(
            "artifacts.get", type=params["type"], name=params["name"], check=False
        )
        other = got.report if got.ok else {}
        if other.get("module") != "storage" or other.get("status") != "active":
            return False
        if cat.one("SELECT 1 FROM scopes WHERE id = ?", (other["id"],)):
            return False
        op, args = _status(other["id"], "archived")
        self.context.dispatch(op, **args)
        return True

    def sync(self, report: dict[str, Any], steps: list[tuple[str, dict[str, Any]]]) -> None:
        """Artifact updates after the scope change committed: a failure cannot be undone
        here, so it is a warning that artifacts.doctor --repair fixes."""
        failed = []
        for op, params in steps:
            try:
                self.context.dispatch(op, **params)
            except DeboxError as exc:
                failed.append(exc.code)
        if failed:
            report[WARNINGS] = [
                Issue(
                    "ARTIFACT_MISSING",
                    f"the scope changed, but {len(failed)} artifact update(s) failed ({failed[0]})",
                    "Run: debox artifacts doctor --repair",
                )
            ]

    def subtree(self, cat: StorageCatalog, name: str) -> list[dict[str, Any]]:
        return cat.rows(
            "SELECT * FROM scopes WHERE name = ? OR substr(name, 1, ?) = ? ORDER BY name",
            (name, len(name) + 1, name + "/"),
        )

    @staticmethod
    def registered(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The scopes that have an artifact (runtime, store and temp scopes have none here)."""
        return [x for x in rows if x["kind"] in ARTIFACT_TYPES]

    def ancestors(self, cat: StorageCatalog, name: str) -> list[tuple[str, dict[str, Any]]]:
        """Registration of each parent scope (idempotent: they may exist already)."""
        parts = name.split("/")[:-1]
        names = ["/".join(parts[: i + 1]) for i in range(len(parts))]
        return [_registration(cat.one("SELECT * FROM scopes WHERE name = ?", (n,))) for n in names]

    def run(self, cat: StorageCatalog, files: Path, p: Any, r: Request) -> dict[str, Any]:
        raise NotImplementedError

    def reserved(self) -> dict[str, str]:
        """Top-level scope name -> module, for scope-owning modules (from the runtime)."""
        return {
            m.scope or m.name: m.name for m in self.context.dispatcher.modules() if m.owns_scope
        }


class Create(_Storage):
    """Create a scope (folder, lake or project); returns its folder path."""

    name = "storage.create"
    history_keys = ("kind", "scaffold_commit", "adopted", "artifact_id")
    params_cls = CreateParams

    def run(self, cat, files, p, r):
        with self.registering(cat) as register:
            report = scopes.create(
                cat,
                files,
                p.scope,
                p.kind,
                p.lake,
                p.project,
                p.purpose,
                p.classification,
                p.alias,
                caller=r.caller,
                reserved=self.reserved(),
                register=register,
            )
        if register and p.kind in ARTIFACT_TYPES:
            report["artifact_id"] = scopes.get(cat, p.scope)["id"]
        return report


class Show(_Storage):
    """Show one scope: folder path, effective level, child scopes (--size: and its bytes)."""

    name = "storage.show"
    params_cls = ShowParams
    safety_tier = "S0"

    def run(self, cat, files, p, r):
        root = scopes.root_of(self.context.tenant, files, scopes.get(cat, p.scope))
        report = scopes.show(cat, root, p.scope)
        if report["kind"] == "project":
            report.update(projects.show(cat, scopes.folder(files, p.scope), p.scope))
        if p.size:
            report["bytes"] = tree_size(scopes.folder(root, p.scope))
        return report


class ListScopes(_Storage):
    """List scopes with kind, status, classification, effective level and last change."""

    name = "storage.list"
    params_cls = ListParams
    safety_tier = "S0"

    def run(self, cat, files, p, r):
        return {"scopes": scopes.list_scopes(cat, p.kind, p.status, p.under)}


class Mark(_Storage):
    """Set a scope's status, classification or purpose, or a lake's alias."""

    name = "storage.mark"
    history_keys = ("artifact_id",)
    params_cls = MarkParams

    def run(self, cat, files, p, r):
        if p.kind is not None:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "KIND_FIXED",
                "a scope's kind is set when it is created and never changes",
                "Create a new scope of that kind (debox storage create NAME --kind lake) and "
                "move the data in.",
            )
        keys = ("status", "alias", "classification", "purpose")
        changes = {k: getattr(p, k) for k in keys if getattr(p, k) is not None}
        for k in ("classification", "purpose"):  # '' clears an optional field
            if changes.get(k) == "":
                changes[k] = None
        if not changes:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "INVALID_PARAMS",
                "nothing to change",
                "Pass --status, --alias, --classification or --purpose.",
            )
        report = scopes.mark(cat, files, p.scope, changes, caller=r.caller)
        if self.registry() and report["kind"] in ARTIFACT_TYPES:
            steps = []
            if "classification" in changes:
                level = {"id": report["id"], "level": report["classification"]}
                steps.append(("artifacts.set_classification", level))
            if "purpose" in changes:
                text = {"id": report["id"], "text": report["purpose"] or ""}
                steps.append(("artifacts.describe", text))
            self.sync(report, steps)
            report["artifact_id"] = report["id"]
        return report


class Rename(_Storage):
    """Rename a scope's last segment; its folder and child scopes move with it."""

    name = "storage.rename"
    history_keys = ("count", "dry_run", "artifact_id")
    params_cls = RenameParams

    def run(self, cat, files, p, r):
        if "/" in p.new:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "INVALID_NAME",
                f"{p.new!r} is a path; rename changes only the last segment",
                f"To change the parent, run: debox storage move {p.scope} --under PARENT",
            )
        parent = p.scope.rpartition("/")[0]
        report = scopes.relocate(
            cat,
            files,
            p.scope,
            f"{parent}/{p.new}".lstrip("/"),
            dry_run=p.dry_run,
            caller=r.caller,
            reserved=self.reserved(),
        )
        return self.follow(cat, report)

    def follow(self, cat: StorageCatalog, report: dict[str, Any]) -> dict[str, Any]:
        """The moved scopes' artifacts take the new names; new parents are registered."""
        if report.get("dry_run") or not self.registry():
            return report
        rows = self.registered(self.subtree(cat, report["to"]))
        steps = self.ancestors(cat, report["to"])
        steps += [("artifacts.rename", {"id": x["id"], "name": x["name"]}) for x in rows]
        self.sync(report, steps)
        return {**report, **({"artifact_id": rows[0]["id"]} if rows else {})}


class Move(Rename):
    """Move a scope under another one (default: the top level); child scopes move with it."""

    name = "storage.move"
    params_cls = MoveParams

    def run(self, cat, files, p, r):
        last = p.scope.rpartition("/")[2]
        under = p.under.strip("/")
        new = f"{under}/{last}".lstrip("/")
        report = scopes.relocate(
            cat,
            files,
            p.scope,
            new,
            dry_run=p.dry_run,
            under=under,
            caller=r.caller,
            reserved=self.reserved(),
        )
        return self.follow(cat, report)


class EnsureModuleScope(_Storage):
    """Create the calling module's own scope files/<module>/ (modules only, idempotent)."""

    name = "storage.ensure_module_scope"
    params_cls = EnsureParams
    hidden = True

    def run(self, cat, files, p, r):
        if r.caller != p.module:
            raise DeboxError(
                ErrorCategory.PERMISSION,
                "SCOPE_OWNED",
                f"only {p.module} can create its scope",
                "A module creates its scope from on_init with "
                "context.dispatch('storage.ensure_module_scope', module=<its name>); "
                "for your own folders run: debox storage create NAME",
            )
        name = {m: s for s, m in self.reserved().items()}.get(p.module)
        with self.registering(cat) as register:
            return scopes.ensure_module_scope(cat, files, p.module, name, register)


class ResolvePath(_Storage):
    """A path inside a scope; write=True: owners in their scope, users in user scopes.

    A read path also says the deepest scope holding it (`scope`), that scope's `kind`, the
    `level` of what can be read there (the strictest of that scope and every child scope
    under the path), and `scope_level`, the holding scope's own (what a read of one folder's
    files, never its child scopes', holds)."""

    name = "storage.path"
    params_cls = PathParams
    safety_tier = "S0"

    def run(self, cat, files, p, r):
        t = self.context.tenant
        if p.write:
            path, _ = scopes.gate(cat, t, files, p.scope, p.relative, r.caller, write_path=True)
            return {"path": str(path)}
        row = scopes.get(cat, p.scope)
        path, name = scopes.resolve(t, scopes.root_of(t, files, row), p.scope, p.relative)
        if row["kind"] == "temp":  # one flat folder of its own: no child scopes or levels
            name = p.scope
        holder = scopes.deepest_scope(cat, name)
        if holder is None:  # e.g. a scope folder linked to files/ itself
            raise scopes._outside(p.relative)
        return {
            "path": str(path),
            "scope": holder,
            "kind": scopes.get(cat, holder)["kind"],
            "level": scopes.level_under(cat, name),
            "scope_level": scopes.scope_level(cat, holder),
        }


class CompletePath(_Storage):
    """Entries under a path in a scope, for shell completion."""

    name = "storage.complete_path"
    params_cls = CompleteParams
    safety_tier = "S0"
    hidden = True

    def run(self, cat, files, p, r):
        scopes.get(cat, p.scope)
        return {"names": scopes.list_entries(self.context.tenant, files, p.scope, p.prefix)}


class Mkdir(_Storage):
    """Make a folder (and its parents) inside a scope."""

    name = "storage.mkdir"
    params_cls = MkdirParams

    def run(self, cat, files, p, r):
        scopes.check_names(p.path)
        path, _ = scopes.gate(cat, self.context.tenant, files, p.scope, p.path, r.caller)
        return scopes.mkdir(files, path)


# what a dry run says a write would do
_WOULD = {"written": "would_write", "overwritten": "would_overwrite", "skipped": "would_skip"}


def _dry_run(
    files: Path,
    path: Path,
    p: WriteFileParams,
    report: dict[str, Any],
    override: dict[str, str] | None,
) -> dict[str, Any]:
    """A write's report once its checks passed, with nothing written: the action it would
    take (`if_exists` decides it, and fails, as the write does); a skip says what is there."""
    action = scopes.write_action(path, p.if_exists)
    report.update(
        path=str(path),
        scope=p.scope,
        rel_path=path.relative_to(scopes.folder(files, p.scope)).as_posix(),
        action=_WOULD[action],
        dry_run=True,
    )
    if action == "skipped":
        report.update(size=path.stat().st_size, sha256=scopes.sha256_of(path))
    if override:
        report["classification_override"] = override
    return report


class WriteFile(_Storage):
    """Write bytes to a file in a scope (atomic; refuses owned scopes and lakes)."""

    name = "storage.write_file"
    params_cls = WriteFileParams
    takes_value = True
    history_keys = ("action", "dry_run")  # a dry run's child run reads apart from the write

    def run(self, cat, files, p, r):
        scopes.check_names(p.path)
        writer, report = self.prepare(p, r, cat)
        path, name = scopes.gate(cat, self.context.tenant, files, p.scope, p.path, r.caller)
        if path == scopes.folder(files, p.scope):
            raise _invalid(
                f"{p.path!r} is the scope folder itself",
                "Give a file name inside the scope, e.g. raw/data.parquet.",
            )
        level = p.classification or "internal"  # a user's own value counts as internal
        override = scopes.check_classification(cat, name, level, p.allow_classification)
        if p.dry_run:
            return _dry_run(files, path, p, report, override)
        restore = getattr(writer, "restore", None)  # a staged file goes back if the write fails
        action = scopes.write_atomic(files, path, p.if_exists, writer, restore)
        if action == "skipped":  # say what is there, not what was refused
            report["sha256"] = scopes.sha256_of(path)
        report.update(
            path=str(path),
            scope=p.scope,
            rel_path=path.relative_to(scopes.folder(files, p.scope)).as_posix(),
            size=path.stat().st_size,
            action=action,
        )
        if override:
            report["classification_override"] = override
        return report

    def prepare(
        self, p: WriteFileParams, r: Request, cat: StorageCatalog
    ) -> tuple[Callable[[Path], None] | None, dict[str, Any]]:
        """The writer of the bytes and the report so far; checking the source given. A dry
        run with no source has no writer."""
        data = r.value
        if p.staged is not None:
            return self.move_staged(cat, p, r)
        if p.dry_run and data is None and not p.from_file:
            return None, {}  # no source: the dry run checks the target alone

        if data is None and p.from_file:
            src = Path(p.from_file).expanduser()
            t = self.context.tenant
            if path_in_other_tenant(t.root.parent.parent, t, src):
                raise other_tenant_error(p.from_file, t.name)
            if not src.is_file():
                raise DeboxError(
                    ErrorCategory.NOT_FOUND,
                    "FILE_NOT_FOUND",
                    f"no file {p.from_file}",
                    "Check the --from-file path.",
                )
            report: dict[str, Any] = {"source": src.name}

            def copy(tmp: Path) -> None:  # one pass: the hash is of the bytes written
                digest = hashlib.sha256()
                with open(src, "rb") as fi, open(tmp, "wb") as fo:
                    while chunk := fi.read(1 << 20):
                        digest.update(chunk)
                        fo.write(chunk)
                report["sha256"] = digest.hexdigest()

            return copy, report
        if isinstance(data, str):
            raise _invalid("the value is text, not bytes", "Pass value=text.encode('utf-8').")
        if not isinstance(data, bytes | bytearray | memoryview):
            raise _invalid(
                "write_file needs bytes",
                "Pass value=b'...' from Python, or --from-file PATH on the CLI.",
            )
        report = {}

        def write(tmp: Path) -> None:
            tmp.write_bytes(data)
            report["sha256"] = hashlib.sha256(data).hexdigest()

        return write, report

    def move_staged(self, cat, p, r):
        """Hash `p.staged`, then move it to where write_atomic stages the write (it is
        replaced into place from there). A file outside every temp scope is NOT_STAGED."""
        if r.value is not None or p.from_file:
            raise _invalid(
                "`staged` cannot be combined with a value or from_file",
                "Give one source: staged=PATH, from_file=PATH or a value.",
            )
        session = self.context.dispatcher.session_id
        src = scopes.staged_file(cat, self.context.tenant, p.staged, session)
        report: dict[str, Any] = {"source": src.name}
        return _MoveStaged(src, report), report


class _MoveStaged:
    """The writer of a staged write: hashes the staged file (unless not `digest`) and moves
    it to the staging path. `restore` moves it back when the write fails after that."""

    def __init__(self, src: Path, report: dict[str, Any], *, digest: bool = True) -> None:
        self.src, self.report, self.digest = src, report, digest

    def __call__(self, tmp: Path) -> None:
        if self.digest:
            self.report["sha256"] = scopes.sha256_of(self.src)
        try:
            os.replace(self.src, tmp)
        except OSError as exc:
            raise scopes.move_error(exc, "the staged file", "the scope's folder") or exc from exc

    def restore(self, tmp: Path) -> None:
        os.replace(tmp, self.src)


@dataclass
class _Target:
    """One file of a write_files call: its name (under `dir`), its path in the scope as
    given (`rel`: `dir/name`, what the reports list), where it goes, and the action the
    checks found."""

    name: str
    rel: str
    path: Path
    action: str


class WriteFiles(_Storage):
    """Write many staged files into a scope in one call (modules only: files.unpack).

    Every target is checked before the first write, as write_file checks one: the scope
    (an owned scope or a lake is refused, a link out of the scope too), the level,
    `if_exists` and a file on the way (NOT_A_FOLDER), and every name (INVALID_NAME, as
    write_file); two names for one file are refused, and each staged file must be inside
    `staged`. Then each file is moved into place as
    write_file moves one. A failure once a file is written is PARTIAL: the files written
    stay, listed in `written`, for the person to keep or trash (A8). Run history keeps the
    counts, never the names (`names` is `unrecorded`)."""

    name = "storage.write_files"
    params_cls = WriteFilesParams
    hidden = True
    history_keys = ("written_count", "skipped_count", "bytes", "dry_run")

    def run(self, cat, files, p, r):
        if p.staged is None and not p.dry_run:
            raise _invalid(
                "`staged` is needed to write: the folder holding the files",
                "Stage the files in the call's temp scope at their names and pass "
                "staged=FOLDER, or pass dry_run=True to only check the targets.",
            )
        targets, override = self.targets(cat, files, p, r)
        sources = self.sources(cat, p, targets)
        if p.dry_run:
            report = _files_report(
                p,
                [t.rel for t in targets if t.action != "skipped"],
                [t.rel for t in targets if t.action == "skipped"],
                override,
            )
            report["actions"] = {t.rel: _WOULD[t.action] for t in targets}
            return report
        return self.write(files, p, targets, sources, override)

    def targets(
        self, cat: StorageCatalog, files: Path, p: WriteFilesParams, r: Request
    ) -> tuple[list[_Target], dict[str, str] | None]:
        """Every target checked, in order, with the override of the laxest scope: each file
        has the one level, so the laxest target says the most."""
        base = scopes.folder(files, p.scope)
        place = _Places(self, cat, files, p, r)
        targets: list[_Target] = []
        given: dict[str, str] = {}  # real name under files/ -> the path given for it
        override = None
        for name in p.names:
            rel = f"{p.dir.rstrip('/')}/{name}" if p.dir else name
            try:
                scopes.check_names(rel)
                path, real, got = place(rel)
                if not name or path == base:
                    raise _invalid(
                        f"{rel!r} is the folder `dir` names, not a file in it",
                        "Give each file's path under `dir`, e.g. data/a.csv.",
                    )
                action = scopes.write_action(path, p.if_exists, many=True)
            except DeboxError as exc:
                raise _naming(exc, rel) from None
            if real in given:
                raise _invalid(
                    f"{given[real]!r} and {rel!r} are one file in {p.scope}",
                    "Give each file once; where case does not matter, a.csv and A.CSV are one.",
                )
            given[real] = rel
            override = _laxest(override, got)
            targets.append(_Target(name, rel, path, action))
        _file_and_folder(given)
        return targets, override

    def sources(
        self, cat: StorageCatalog, p: WriteFilesParams, targets: list[_Target]
    ) -> dict[str, Path]:
        """The staged file of each target to write (none for a skip), checked before the
        first write; none without `staged` (a dry run)."""
        if p.staged is None:
            return {}
        session = self.context.dispatcher.session_id
        folder = scopes.staged_folder(cat, self.context.tenant, p.staged, session)
        return {t.rel: scopes.staged_in(folder, t.name) for t in targets if t.action != "skipped"}

    def write(
        self,
        files: Path,
        p: WriteFilesParams,
        targets: list[_Target],
        sources: dict[str, Path],
        override: dict[str, str] | None,
    ) -> dict[str, Any]:
        """Each staged file moved into place, as write_file moves one."""
        written: list[str] = []
        skipped = [t.rel for t in targets if t.action == "skipped"]
        size = 0
        problem = None
        for t in (t for t in targets if t.action != "skipped"):
            mover = _MoveStaged(sources[t.rel], {}, digest=False)
            try:
                action = scopes.write_atomic(
                    files, t.path, p.if_exists, mover, mover.restore, many=True
                )
            except (DeboxError, OSError) as exc:
                error = _write_error(exc, t.rel)
                if not written:
                    raise error from None
                problem = _partly(error, p.scope, len(written))
                break
            if action == "skipped":  # a file came meanwhile: if_exists="skip" keeps it
                skipped.append(t.rel)
            else:
                written.append(t.rel)
                size += t.path.stat().st_size
        report = _files_report(p, written, skipped, override)
        report["bytes"] = size
        if problem is not None:
            report[PARTIAL] = [problem]
        return report


class _Places:
    """Where each file of a write_files call goes: its path, its real name under files/ and
    its level's override, from the gate and the level check. Both judge a file by its folder
    (the scope holding it, its owner, a link on the way, another tenant), so they run once
    per folder: once per file took 4 ms on Windows, 8 s for 2,000 files. A file takes the
    whole gate where its own name could change the answer: when that name is a scope's (a
    lake or a nested scope, its folder there or deleted by hand), when the file is itself a
    link, or when its last name is not a plain one (`..`, a drive, a backslash, a trailing
    dot or space that Windows drops). So a call refuses exactly what write_file would for
    each name. Names are checked before (`scopes.check_names`), so a last name that
    Windows changes (a trailing dot or space, a stream) never comes here.

    shortcut: the scope set and each folder's gate and level results are taken once per
    call, so a scope created, deleted, re-levelled or made a lake while a long call stages
    its files is not seen; its files go where the call's start judged them. Upgrade if
    another writer can change scopes during a call: take a cheap fingerprint of the scopes
    (a hash of every row's name, kind, status, classification and owner, one query) here,
    compare it again just before the moves, and re-gate every file if it changed."""

    def __init__(
        self,
        handler: WriteFiles,
        cat: StorageCatalog,
        files: Path,
        p: WriteFilesParams,
        r: Request,
    ) -> None:
        self.handler, self.cat, self.files, self.p, self.r = handler, cat, files, p, r
        self.level = p.classification or "internal"  # a user's own value counts as internal
        self.lower = case_insensitive(files)
        self.folders: dict[str, tuple[Path, str, dict[str, str] | None]] = {}
        # every scope's name, read once: the gate looks a name up row by row
        self.scopes = {row["name"] for row in cat.rows("SELECT name FROM scopes")}

    def __call__(self, rel: str) -> tuple[Path, str, dict[str, str] | None]:
        parent, _, leaf = rel.rpartition("/")
        if _plain(rel, leaf):
            if parent not in self.folders:
                self.folders[parent] = self.whole(parent)
            where, real, got = self.folders[parent]
            path, name = where / leaf, f"{real}/{leaf.lower() if self.lower else leaf}"
            if not (name in self.scopes or os.path.islink(path) or os.path.isjunction(path)):
                return path, name, got
        return self.whole(rel)

    def whole(self, rel: str) -> tuple[Path, str, dict[str, str] | None]:
        """The gate and the level check of `rel` itself."""
        p, tenant = self.p, self.handler.context.tenant
        path, real = scopes.gate(self.cat, tenant, self.files, p.scope, rel, self.r.caller)
        got = scopes.check_classification(self.cat, real, self.level, p.allow_classification)
        return path, real, got


def _plain(rel: str, leaf: str) -> bool:
    """Whether `leaf`, the last name of the relative path `rel` (its names checked), is a
    plain file name in its folder, as the gate would find it."""
    return not (rel.startswith("/") or PureWindowsPath(rel).anchor or leaf in ("", ".", ".."))


def _files_report(
    p: WriteFilesParams, written: list[str], skipped: list[str], override: dict[str, str] | None
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "scope": p.scope,
        "written": written,
        "skipped": skipped,
        "written_count": len(written),
        "skipped_count": len(skipped),
    }
    if override:
        report["classification_override"] = override
    if p.dry_run:
        report["dry_run"] = True
    return report


def _laxest(kept: dict[str, str] | None, got: dict[str, str] | None) -> dict[str, str] | None:
    if got is None:
        return kept
    if kept is None or LEVELS.index(got["scope"]) < LEVELS.index(kept["scope"]):
        return got
    return kept


def _file_and_folder(given: dict[str, str]) -> None:
    """INVALID_PARAMS when one name is a file and a folder of another (`x` and `x/a.csv`)."""
    folders: dict[str, str] = {}
    for real, rel in given.items():
        parts = real.split("/")
        for i in range(1, len(parts)):
            folders.setdefault("/".join(parts[:i]), rel)
    for real, rel in given.items():
        if real in folders:
            raise _invalid(
                f"{rel!r} is a file and a folder: {folders[real]!r} is in it",
                "Give each path once, either as a file or as a folder of others.",
            )


def _naming(exc: DeboxError, rel: str) -> DeboxError:
    """`exc` about one file of many, its message starting with the file's path in the scope
    (`d/c.csv: c.csv already exists`; quoted when it holds a control character)."""
    shown = rel if rel.isprintable() else repr(rel)
    if exc.message.startswith(shown):
        return exc
    return DeboxError(exc.category, exc.code, f"{shown}: {exc.message}", exc.hint)


def _write_error(exc: DeboxError | OSError, rel: str) -> DeboxError:
    if isinstance(exc, DeboxError):
        return _naming(exc, rel)
    return DeboxError(
        ErrorCategory.RESOURCE,
        "WRITE_FAILED",
        f"{rel} could not be written ({exc.strerror or type(exc).__name__})",
        "Check the disk has room and the folder can be written to.",
    )


def _partly(exc: DeboxError, scope: str, done: int) -> Issue:
    """The error that stopped a batch once files were written, with what to do about them
    (A8: nothing is deleted on its own)."""
    were = "1 file before it was" if done == 1 else f"{done} files before it were"
    return Issue(
        exc.code,
        f"{exc.message}; {were} written",
        f"Trash them with debox storage trash {scope} PATH (each path in `written`), or keep "
        "them and run the call again with --if-exists skip (if_exists='skip') once the cause "
        f"is fixed. {exc.hint or ''}".rstrip(),
        exc.category,
    )


class Trash(_Storage):
    """Move a file, folder or whole scope to the trash (its artifacts are archived); prints
    the restore command."""

    name = "storage.trash"
    history_keys = ("trash_id", "kind", "bytes", "dry_run", "artifact_id")
    params_cls = TrashParams

    def run(self, cat, files, p, r):
        whole = p.path is None and not p.dry_run and self.registry()
        rows = self.registered(self.subtree(cat, p.scope)) if whole else []
        report = trash.trash(
            cat,
            self.context.tenant,
            files,
            p.scope,
            p.path,
            lake_table=p.lake_table,
            dry_run=p.dry_run,
            force=p.force,
            caller=r.caller,
        )
        if rows:  # the trashed scopes' artifacts are archived until restore or gc
            self.sync(report, [_status(x["id"], "archived") for x in rows])
            report["artifact_id"] = rows[0]["id"]
        # a runtime (only its owner trashes one) leaves the store's users and its test logs
        runtimes = [s["name"] for s in report.get("scopes", ()) if s["kind"] == "runtime"]
        if runtimes:
            tenant = self.context.tenant
            more, left = envgc.forget(cat, tenant, files, runtimes, dry_run=p.dry_run)
            report.update(more)
            report[WARNINGS] = [*report.get(WARNINGS, ()), *left]
        return report


class Restore(_Storage):
    """Put a trashed item back where it was (or under --as NAME); a scope's artifacts are
    set active again, whatever status they had."""

    name = "storage.restore"
    history_keys = ("trash_id", "kind", "artifact_id")
    params_cls = RestoreParams

    def run(self, cat, files, p, r):
        report = trash.restore(
            cat,
            self.context.tenant,
            files,
            p.trash_id,
            p.as_,
            p.to,
            p.allow_classification,
            caller=r.caller,
            reserved=self.reserved(),
        )
        if report["kind"] != "scope" or not self.registry():
            return report
        rows = self.registered(self.subtree(cat, report["scope"]))
        steps = self.ancestors(cat, report["scope"])
        for x in rows:  # renamed first: its old name may belong to a newer scope by now
            steps += [("artifacts.rename", _named(x)), _status(x["id"], "active")]
        self.sync(report, steps)
        return {**report, **({"artifact_id": rows[0]["id"]} if rows else {})}


class TrashList(_Storage):
    """List the trash: ids, where things came from, sizes, ages and the total."""

    name = "storage.trash_list"
    params_cls = TrashListParams
    safety_tier = "S0"

    def run(self, cat, files, p, r):
        return trash.trash_list(cat, self.context.tenant, p.scope)


class Gc(_Storage):
    """Empty trash items older than --older-than (default: trash_days from the config)."""

    name = "storage.gc"
    history_keys = ("total_bytes", "dry_run")
    params_cls = GcParams

    def run(self, cat, files, p, r):
        older = p.older_than if p.older_than is not None else f"{self.context.config.trash_days}d"
        snaps = {
            x["id"]: json.loads(x["snapshot"])
            for x in cat.rows("SELECT id, snapshot FROM trash WHERE kind = 'scope'")
        }
        report = trash.gc(cat, self.context.tenant, older, p.dry_run)
        if p.dry_run or not self.registry():
            return report
        gone = self.registered(
            [x for i in report["emptied"] for x in snaps.get(i["trash_id"], {}).get("scopes", [])]
        )
        self.sync(report, [("artifacts.remove", {"id": x["id"]}) for x in gone])
        return report


class Search(_Storage):
    """Find files by name and text across scopes (all of them, lakes too); text matches
    show their lines."""

    name = "storage.search"
    history_keys = ("truncated",)
    params_cls = SearchParams
    safety_tier = "S0"

    def run(self, cat, files, p, r):
        return reading.search(
            cat,
            self.context.tenant,
            files,
            p.scope,
            p.name,
            p.text,
            p.limit,
            newer_than=p.newer_than,
            older_than=p.older_than,
            min_bytes=p.min_bytes,
            max_bytes=p.max_bytes,
        )


class CopyIn(_Storage):
    """Copy (or move) a file or folder from another scope or from outside into a scope."""

    name = "storage.copy_in"
    history_keys = ("files", "bytes", "classification", "mode")
    params_cls = CopyInParams

    def run(self, cat, files, p, r):
        done = copying.copy_in(
            cat,
            self.context.tenant,
            files,
            p.scope,
            p.source,
            p.path,
            p.allow_classification,
            caller=r.caller,
            max_bytes=self.context.config.max_copy_bytes,
            warn_bytes=self.context.config.copy_warn_bytes,
            if_exists=p.if_exists,
            mode=p.mode,
            confirm=p.confirm,
            dry_run=p.dry_run,
        )
        report = done.report
        if done.kept is not None:  # the copy is in place, its original could not go
            report[PARTIAL] = [done.kept]
        if done.warnings:
            report[WARNINGS] = list(done.warnings)
        return report


class _Temp(_Storage):
    """Temp scopes, for the executor and the session only (the design, "Temp
    scopes"). Each handler holds the lock of every session it served until it shuts down
    with that session, so a sweep elsewhere sees the session is open."""

    hidden = True
    child_only = True
    safety_tier = "S0"  # a call's scratch: fetches still run on an archived tenant
    recorded = False  # bookkeeping of the call that needs it, not a run of its own

    def on_init(self, context):
        self._sessions: dict[str, Path] = {}
        self._holding = threading.Lock()

    def hold(self, session: str) -> None:
        with self._holding:
            if session not in self._sessions:
                self._sessions[session] = temp.hold(self.context.tenant, session)

    def own_session(self, session: str) -> str:
        """`session`, when it is this Dispatcher's: a session makes, discards and sweeps
        its own temp scopes only, and holds no other session's lock."""
        mine = self.context.dispatcher.session_id
        if temp.check_session(session) != mine:
            raise scopes.not_this_session(f"session {session} is not this session ({mine})")
        return session

    def on_shutdown(self):
        for path in getattr(self, "_sessions", {}).values():  # a partial init holds none
            temp.release(path)
        self._sessions = {}


class TempCreate(_Temp):
    """Make a temp scope for one runtime call (the executor)."""

    name = "storage.temp_create"
    params_cls = TempCreateParams

    def run(self, cat, files, p, r):
        self.hold(self.own_session(p.session))
        return temp.create(cat, self.context.tenant, p.purpose, p.session, r.caller)


class TempDiscard(_Temp):
    """Remove a temp scope, folder and row (the module it was made for)."""

    name = "storage.temp_discard"

    def run(self, cat, files, p, r):
        row = cat.one("SELECT * FROM scopes WHERE name = ?", (p.scope,))
        if row is None:
            return {"scope": p.scope, "discarded": False, "note": "it was gone already"}
        temp.check_use(
            row,
            r.caller,
            self.context.dispatcher.session_id,
            f"temp_discard removes temp scopes only; trash a scope with: debox storage "
            f"trash {p.scope}",
        )
        problem = temp.discard(cat, self.context.tenant, row)
        report: dict[str, Any] = {"scope": p.scope, "discarded": problem is None}
        if problem is not None:
            report[WARNINGS] = [problem]
        return report


class TempSweep(_Temp):
    """Discard the temp scopes of sessions that are gone, and the session's own when it
    closes (the session, when it opens and closes)."""

    name = "storage.temp_sweep"
    params_cls = TempSweepParams

    def run(self, cat, files, p, r):
        if r.caller != SESSION_CALLER:
            raise DeboxError(
                ErrorCategory.PERMISSION,
                "SESSION_ONLY",
                f"the temp sweep runs for the session itself, not for the {r.caller} module",
                "Nothing to do: a session sweeps when it opens and closes. To see what was "
                "left behind, run: debox doctor",
            )
        self.hold(self.own_session(p.session))
        report, problems = temp.sweep(cat, self.context.tenant, p.session, p.closing)
        if problems:
            report[WARNINGS] = problems
        return report


class Doctor(_Storage):
    """Check storage: temp scopes that could not be removed, and lakes whose lake.toml is
    out of step with the scope, each with the fix."""

    name = "storage.doctor"
    params_cls = Params
    safety_tier = "S0"

    def run(self, cat, files, p, r):
        rows = temp.failed(cat, self.context.tenant)
        by_fix: dict[str, list[str]] = {}
        for row in rows:
            name = row["scope"]  # a name debox never gives is quoted: it can hold anything
            by_fix.setdefault(row["fix"], []).append(name if row["path"] else repr(name))
        drifted = scopes.lake_toml_drift(cat, files)
        report: dict[str, Any] = {"temp_discard_failed": rows, "lake_toml_drift": drifted}
        # one warning per fix, naming the temp scopes it is for; one per drifted lake
        report[WARNINGS] = [
            Issue(
                "TEMP_DISCARD_FAILED",
                f"{len(names)} temp scope(s) could not be removed: {', '.join(names)}",
                fix,
            )
            for fix, names in by_fix.items()
        ] + [
            Issue(
                "LAKE_TOML_DRIFT",
                f"{lake['scope']}/{LAKE_TOML} is missing or does not match the lake's scope",
                f"Rewrite it: debox storage mark {lake['scope']} --alias {lake['alias']}",
            )
            for lake in drifted
        ]
        return report


@dataclass(frozen=True, kw_only=True)
class ApproveParams(Params):
    scope: str = field(metadata=_SCOPE)
    confirm: bool = field(
        default=False, metadata={"help": "Approve without the prompt (needed off a terminal)."}
    )


@dataclass(frozen=True, kw_only=True)
class RunParams(Params):
    scope: str = field(metadata=_SCOPE)
    task: str | None = field(
        default=None,
        metadata={
            "help": "A task from [tool.debox.tasks] in pyproject.toml (asked when left out).",
            "positional": True,
            "complete": "task",
        },
    )
    args: list[str] = field(
        default_factory=list,
        # secret: arguments can carry passwords; run history stores them redacted
        metadata={"help": 'Extra arguments for the task, e.g. ["--day", "1"].', "secret": True},
    )


@dataclass(frozen=True, kw_only=True)
class NotebookParams(Params):
    scope: str = field(metadata=_SCOPE)
    port: int | None = field(default=None, metadata={"help": "Port (default: a free one)."})
    wait: bool = field(default=False, metadata={"help": "Run in the foreground until Ctrl-C."})
    stop: bool = field(default=False, metadata={"help": "Stop the project's notebook servers."})


class _Project(_Storage):
    """Shared: the project's row, folder, settings and its clean environment."""

    def project(self, cat: StorageCatalog, files: Path, scope: str) -> tuple[dict, Path]:
        row = scopes.get(cat, scope)
        if row["kind"] != "project":
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "NOT_A_PROJECT",
                f"{scope} is a {row['kind']}, not a project",
                "Create one: debox storage create NAME --kind project",
            )
        state = cat.one("SELECT * FROM project_state WHERE scope = ?", (scope,)) or {}
        return {**row, "approved": projects.approvals(state.get("approved_secrets"))}, (
            scopes.folder(files, scope)
        )

    def env(self, row: dict, root: Path, settings: dict[str, dict[str, str]]) -> dict[str, str]:
        """Clean env + the project's env + its approved secrets from the vault."""
        secrets = settings["secrets"]
        changed = sorted(k for k, v in secrets.items() if row["approved"].get(k) != v)
        if changed:
            raise DeboxError(
                ErrorCategory.PERMISSION,
                "SECRET_NOT_APPROVED",
                f"{row['name']} uses secrets not approved as they are now: {', '.join(changed)}",
                f"Review pyproject.toml, then run: debox storage approve_secrets {row['name']}",
            )
        env = {**projects.base_env(projects.temp_dir(self.context.tenant, row["id"]))}
        env.update(settings["env"])
        if secrets:
            ops = {o.name for o in self.context.dispatcher.operations()}
            if "vault.secret_env" not in ops:
                raise DeboxError(
                    ErrorCategory.UNSUPPORTED,
                    "NOT_AVAILABLE",
                    "secrets need the vault module, which this session has not registered",
                    "Run it in a session with the vault (debox.session() has it), or remove "
                    "[tool.debox.secrets] from pyproject.toml to run without them.",
                )
            # Contract (vault, Task 17a): report = names only; value = {VAR: text}, which the
            # dispatcher never records.
            got = self.context.dispatch("vault.secret_env", names=dict(secrets)).value
            env.update(projects.check_secret_env(got or {}, secrets))
        return env

    def uv(self) -> str:
        return _uv_exe()


class ApproveSecrets(_Project):
    """Approve the secrets a project's pyproject.toml asks for (asks in a terminal)."""

    name = "storage.approve_secrets"
    params_cls = ApproveParams

    def run(self, cat, files, p, r):
        row, root = self.project(cat, files, p.scope)
        wanted = projects.settings(root)["secrets"]
        previous = row["approved"]
        if not p.confirm:
            if not projects.interactive():
                raise DeboxError(
                    ErrorCategory.PERMISSION,
                    "CONFIRM_REQUIRED",
                    "approving secrets needs a confirmation",
                    f"Run it in a terminal to be asked, or pass --confirm (confirm=True): "
                    f"debox storage approve_secrets {p.scope} --confirm",
                )
            lines = [f"  {k} -> vault profile {v}" for k, v in sorted(wanted.items())]
            print(
                f"{p.scope} asks for these secrets (its pyproject.toml, project code):",
                *(lines or ["  (none)"]),
                sep="\n",
                file=sys.stderr,
            )
            if projects.ask("Approve them? [y/N] ").lower() not in ("y", "yes"):
                raise DeboxError(
                    ErrorCategory.PERMISSION,
                    "NOT_APPROVED",
                    "the secrets were not approved",
                    "Nothing changed; answer y to approve.",
                )
        cat.execute(
            "UPDATE project_state SET approved_secrets = ? WHERE scope = ?",
            (json.dumps(wanted, sort_keys=True), p.scope),
        )
        return {
            "scope": p.scope,
            "previous": previous,
            "approved": wanted,
            "added": sorted(k for k in wanted if previous.get(k) != wanted[k]),
            "removed": sorted(k for k in previous if k not in wanted),
        }


class Run(_Project):
    """Run a project task in the project's uv environment with a clean environment."""

    name = "storage.run"
    history_keys = ("task", "exit_code")
    params_cls = RunParams

    def run(self, cat, files, p, r):
        row, root = self.project(cat, files, p.scope)
        settings = projects.settings(root)
        tasks = settings["tasks"]
        task = p.task or self.pick(p.scope, sorted(tasks))
        if task not in tasks:
            near = difflib.get_close_matches(task, list(tasks), n=1)
            raise DeboxError(
                ErrorCategory.NOT_FOUND,
                "TASK_NOT_FOUND",
                f"{p.scope} has no task {task!r}",
                (f"Did you mean `{near[0]}`? " if near else "")
                + f"Tasks: {', '.join(sorted(tasks)) or '(none)'}; add them under "
                "[tool.debox.tasks] in pyproject.toml.",
            )
        uv = self.uv()
        env = self.env(row, root, settings)
        argv = [uv, "run", "--project", str(root), *projects.split(tasks[task]), *p.args]
        code = projects.spawn(argv, cwd=root, env=env)
        if code != 0:
            raise DeboxError(
                ErrorCategory.EXTERNAL,
                "TASK_FAILED",
                f"task {task} of {p.scope} exited with code {code}",
                "Its output is above; fix the task and run it again.",
            )
        return {"scope": p.scope, "task": task, "argv": argv[1:], "exit_code": code}

    def pick(self, scope: str, tasks: list[str]) -> str:
        """Ask for the task in a terminal (numbered); elsewhere say which there are."""
        listing = ", ".join(tasks) or "(none: add them under [tool.debox.tasks])"
        if not tasks or not projects.interactive():
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "TASK_REQUIRED",
                f"which task of {scope}?",
                f"Pass one: debox storage run {scope} TASK. Tasks: {listing}.",
            )
        for i, t in enumerate(tasks, 1):
            print(f"  {i}) {t}", file=sys.stderr)
        answer = projects.ask("task: ")
        if answer.isdigit() and 1 <= int(answer) <= len(tasks):
            return tasks[int(answer) - 1]
        return answer


class ProjectNotebook(_Project):
    """Start JupyterLab in a project's own uv environment (clean env, no debox)."""

    name = "storage.notebook"
    params_cls = NotebookParams

    def run(self, cat, files, p, r):
        row, root = self.project(cat, files, p.scope)
        runtime = projects.notebook_runtime(self.context.tenant, row["id"])
        running = jupyter.servers(runtime)
        if p.stop:
            for info in running:
                jupyter.shutdown(info)
            return {"stopped": [jupyter.public(i) for i in running]}
        if running and not p.wait:
            return {**jupyter.public(running[0]), "note": "already running"}
        uv = self.uv()
        env = self.env(row, root, projects.settings(root))
        argv = [uv, "run", "--project", str(root), "--with", "jupyterlab", "jupyter", "lab"]
        argv += [f"--ServerApp.root_dir={root}"] + ([] if p.wait else ["--no-browser"])
        if p.port is not None:
            argv += [f"--port={p.port}", "--ServerApp.port_retries=0"]
        info = jupyter.start(argv, cwd=root, env=env, runtime=runtime, wait=p.wait)
        if p.wait:
            return info
        if sys.stderr.isatty():  # the token goes to the terminal, never into results
            print(f"open: {jupyter.full_url(info)}", file=sys.stderr)
        return {**jupyter.public(info), "log": info["log"]}


# -- runtime environments (envs.py): for the runtimes module only ---------------------------

_RUNTIME = {"help": "The runtime's scope, e.g. runtimes/dev.", "positional": True,
            "complete": "scope"}  # fmt: skip
_FEATURES = {"help": 'Plugins with their extras, e.g. ["echo", "db[oracle]"].'}
_PACKAGES = {"help": 'Plain libraries from the index, e.g. ["requests>=2.31"].'}


@dataclass(frozen=True, kw_only=True)
class EnvFetchParams(Params):
    store: str = field(metadata={"help": f"The package store's scope ({scopes.STORE_NAME}).",
                                 "positional": True, "complete": "scope"})  # fmt: skip
    features: list[str] = field(default_factory=list, metadata=_FEATURES)
    packages: list[str] = field(default_factory=list, metadata=_PACKAGES)
    runtime: str | None = field(
        default=None,
        metadata={
            "help": "The runtime they are for: store.toml lists it as a user.",
            "complete": "scope",
        },
    )
    refresh: bool = field(
        default=False,
        metadata={
            "help": "Resolve from the index first (newer releases of packages without an "
            "exact version), not from the store."
        },
    )


@dataclass(frozen=True, kw_only=True)
class EnvAddParams(Params):
    scope: str = field(metadata=_RUNTIME)
    features: list[str] = field(default_factory=list, metadata=_FEATURES)
    packages: list[str] = field(default_factory=list, metadata=_PACKAGES)
    expires_after_days: int | None = field(
        default=None,
        metadata={
            "help": "Set the runtime's expiry in days (1 or more), from its last build; 0 "
            "clears it. Default: keep it."
        },
    )


@dataclass(frozen=True, kw_only=True)
class EnvRemoveParams(Params):
    scope: str = field(metadata=_RUNTIME)
    features: list[str] = field(default_factory=list, metadata=_FEATURES)
    packages: list[str] = field(default_factory=list, metadata=_PACKAGES)


@dataclass(frozen=True, kw_only=True)
class EnvScopeParams(Params):
    scope: str = field(metadata=_RUNTIME)


@dataclass(frozen=True, kw_only=True)
class EnvResetParams(Params):
    scope: str = field(metadata=_RUNTIME)
    dry_run: bool = field(default=False, metadata={"help": "Only show what would be deleted."})


@dataclass(frozen=True, kw_only=True)
class EnvTestParams(Params):
    scope: str = field(metadata=_RUNTIME)
    plugin: str = field(metadata={"help": "The plugin whose tests run, e.g. echo."})


@dataclass(frozen=True, kw_only=True)
class EnvGcStoreParams(Params):
    dry_run: bool = field(
        default=False, metadata={"help": "Only list the wheels it would delete, with their size."}
    )
    gone: list[str] = field(
        default_factory=list,
        metadata={
            "help": "With --dry-run: runtime scopes to count as removed already (the ones "
            "runtimes gc would remove first).",
            "complete": "scope",
        },
    )
    keep_days: int = field(
        default=30,
        metadata={
            "help": "Keep a wheel no runtime uses while its last fetch is fewer than this many "
            "days ago (runtimes gc passes keep_unused_days); 0 keeps none."
        },
    )


@dataclass(frozen=True, kw_only=True)
class EnvSpawnParams(Params):
    scope: str = field(metadata=_RUNTIME)
    argv: list[str] = field(metadata={"help": 'Arguments for its Python: ["-m", "debox.worker"].'})
    temp: str = field(metadata={"help": "The call's temp scope (made for the runtimes module)."})


class _Env(_Storage):
    """Runtime environments: hidden, and for the runtimes module only (the design,
    "Environment operations"). The work is in `envs.EnvOps`."""

    hidden = True
    params_cls = EnvScopeParams
    callers: tuple[str, ...] = (scopes.ENV_OWNER,)

    def run(self, cat, files, p, r):
        if r.caller not in self.callers:
            raise envs.not_for(self.name, r.caller)
        ops = envs.EnvOps(cat, self.context.tenant, files, self.runner, self.context.dispatch)
        report = self.env(ops, p)
        if ops.warnings:
            report[WARNINGS] = ops.warnings
        return report

    def env(self, ops: envs.EnvOps, p: Any) -> dict[str, Any]:
        raise NotImplementedError

    def runner(self) -> UvRunner:
        """The configured runner (a test's fake), else uv from PATH."""
        return self.context.config.uv or SubprocessUv(_uv_exe())


class EnvFetch(_Env):
    """Download what runtimes need into the package store: the lock's versions, checked
    against their hashes. The only operation that downloads packages for runtimes."""

    name = "storage.env_fetch"
    params_cls = EnvFetchParams
    # storage itself, too: its env_add, env_remove, env_sync, env_reset and env_test fetch
    # what they need as a child run
    callers = (scopes.ENV_OWNER, "storage")
    history_keys = ("store", "runtime", "refresh", "wheels", "present", "fetched")

    def env(self, ops, p):
        return ops.fetch(p.store, p.features, p.packages, p.runtime, p.refresh)


class EnvAdd(_Env):
    """Install features and packages in a runtime, offline from the package store."""

    name = "storage.env_add"
    params_cls = EnvAddParams
    history_keys = ("scope", "fetched")

    def env(self, ops, p):
        return ops.add(p.scope, p.features, p.packages, p.expires_after_days)


class EnvRemove(_Env):
    """Remove features and packages from a runtime."""

    name = "storage.env_remove"
    params_cls = EnvRemoveParams
    history_keys = ("scope",)

    def env(self, ops, p):
        return ops.remove(p.scope, p.features, p.packages)


class EnvSync(_Env):
    """Bring a runtime in line with its runtime.toml and the checkout, offline."""

    name = "storage.env_sync"
    history_keys = ("scope", "fetched")

    def env(self, ops, p):
        return ops.sync(p.scope)


class EnvReset(_Env):
    """Delete everything in a runtime but runtime.toml, then rebuild it from that."""

    name = "storage.env_reset"
    params_cls = EnvResetParams
    history_keys = ("scope", "dry_run", "fetched")

    def env(self, ops, p):
        return ops.reset(p.scope, p.dry_run)


class EnvStatus(_Env):
    """What a runtime is, from its files alone: definition, staleness, the versions its lock
    installs and the hand-added packages the workspace lock does not pin. Starts nothing."""

    name = "storage.env_status"
    safety_tier = "S0"
    history_keys = ("scope", "built")

    def env(self, ops, p):
        return ops.status(p.scope)


class EnvCheck(_Env):
    """The worker's self-test in a runtime: imports, and versions against main's."""

    name = "storage.env_check"
    safety_tier = "S0"
    history_keys = ("scope", "ok", "python", "debox")

    def env(self, ops, p):
        return ops.check(p.scope)


class EnvTest(_Env):
    """Run a plugin's tests from the checkout inside a runtime (not integration)."""

    name = "storage.env_test"
    params_cls = EnvTestParams
    history_keys = ("scope", "plugin", "exit_code", "passed")

    def env(self, ops, p):
        return ops.test(p.scope, p.plugin)


class EnvGcStore(_Env):
    """Delete the package store's wheels no runtime uses (runtimes gc).

    --dry-run lists them with their size."""

    name = "storage.env_gc_store"
    params_cls = EnvGcStoreParams
    history_keys = ("dry_run", "bytes", "removed")

    def env(self, ops, p):
        return ops.gc_store(p.dry_run, p.gone, p.keep_days)


class EnvSpawn(_Env):
    """Start a process in a runtime; its handle (a subprocess.Popen whose kill() ends it and
    what it started) is the value. Its stdin, stdout and stderr are pipes: read stderr too."""

    name = "storage.env_spawn"
    params_cls = EnvSpawnParams
    safety_tier = "S0"
    history_keys = ("scope", "pid")

    def env(self, ops, p):
        report, proc = ops.spawn(p.scope, p.argv, p.temp, self.context.dispatcher.session_id)
        return {**report, VALUE: proc}


def _uv_exe() -> str:
    uv = projects.find_uv()
    if uv is None:
        raise DeboxError(
            ErrorCategory.UNSUPPORTED, "NOT_INSTALLED", "uv is not installed", projects.UV_HINT
        )
    return uv


def _invalid(message: str, hint: str) -> DeboxError:
    return DeboxError(ErrorCategory.INVALID_INPUT, "INVALID_PARAMS", message, hint)


WARNINGS = "_warnings"  # popped from the report (or a failed run's error) into warnings
VALUE = "_value"  # popped from the report into the result's in-process value (env_spawn)
PARTIAL = "_partial"  # issues popped from the report into errors: the run is PARTIAL


def _left_behind(ids: list[str]) -> Issue:
    return Issue(
        "ARTIFACT_ORPHANED",
        f"the scope was undone, but {len(ids)} of its artifacts could not be removed",
        "Run: debox artifacts doctor --repair",
    )


ARTIFACT_TYPES = {
    "folder": "scope",
    "module": "scope",
    "project": "project",
    "lake": "lake",
}  # runtime scopes are registered by the runtimes module; store and temp are no artifacts


def _registration(row: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    return "artifacts.register", {
        "type": ARTIFACT_TYPES[row["kind"]],
        "name": row["name"],
        "id": row["id"],
        "description": row["purpose"],
        "classification": row["classification"],
    }


def _status(artifact_id: str, status: str) -> tuple[str, dict[str, Any]]:
    return "artifacts.set_status", {"id": artifact_id, "status": status}


def _named(row: dict[str, Any]) -> dict[str, Any]:
    return {"id": row["id"], "name": row["name"]}


HANDLERS = (
    Create,
    Show,
    ListScopes,
    Mark,
    Rename,
    Move,
    EnsureModuleScope,
    CompletePath,
    ResolvePath,
    Mkdir,
    WriteFile,
    WriteFiles,
    Trash,
    Restore,
    TrashList,
    Gc,
    Search,
    CopyIn,
    TempCreate,
    TempDiscard,
    TempSweep,
    Doctor,
    ApproveSecrets,
    Run,
    ProjectNotebook,
    EnvFetch,
    EnvAdd,
    EnvRemove,
    EnvSync,
    EnvReset,
    EnvCheck,
    EnvTest,
    EnvSpawn,
    EnvStatus,
    EnvGcStore,
)
