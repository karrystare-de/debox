"""Storage operations as handlers; the work is in `scopes`."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import Params
from debox.runtime import Handler, Outcome, Request
from debox.storage import scopes
from debox.storage.catalog import StorageCatalog
from debox.storage.configs import Classification, LakeConfig, ProjectConfig

_SCOPE = {"help": "Scope name, e.g. work/2026-q3.", "positional": True, "complete": "scope"}
Kind = Literal["folder", "lake", "project"]
Status = Literal["open", "done", "archived"]


@dataclass(frozen=True, kw_only=True)
class ScopeParams(Params):
    scope: str = field(metadata=_SCOPE)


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
    kind: Literal["folder", "lake", "project", "module"] | None = field(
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


class _Storage(Handler):
    module = "storage"
    params_cls = ScopeParams
    safety_tier = "S1"

    def on_handle(self, request: Request) -> Outcome:
        with StorageCatalog.for_tenant(self.context.tenant) as cat:
            return Outcome(report=self.run(cat, self.context.tenant.files_root, request.params))

    def run(self, cat: StorageCatalog, files: Path, p: Any) -> dict[str, Any]:
        raise NotImplementedError


class Create(_Storage):
    """Create a scope (folder, lake or project); returns its folder path."""

    name = "storage.create"
    params_cls = CreateParams

    def run(self, cat, files, p):
        return scopes.create(
            cat, files, p.scope, p.kind, p.lake, p.project, p.purpose, p.classification, p.alias
        )


class Show(_Storage):
    """Show one scope with its folder path and child scopes."""

    name = "storage.show"
    safety_tier = "S0"

    def run(self, cat, files, p):
        return scopes.show(cat, files, p.scope)


class ListScopes(_Storage):
    """List scopes with kind, status, classification and last change."""

    name = "storage.list"
    params_cls = ListParams
    safety_tier = "S0"

    def run(self, cat, files, p):
        return {"scopes": scopes.list_scopes(cat, p.kind, p.status, p.under)}


class Mark(_Storage):
    """Set a scope's status, classification or purpose, or a lake's alias."""

    name = "storage.mark"
    params_cls = MarkParams

    def run(self, cat, files, p):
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
        return scopes.mark(cat, files, p.scope, changes)


class Rename(_Storage):
    """Rename a scope's last segment; its folder and child scopes move with it."""

    name = "storage.rename"
    params_cls = RenameParams

    def run(self, cat, files, p):
        if "/" in p.new:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "INVALID_NAME",
                f"{p.new!r} is a path; rename changes only the last segment",
                f"To change the parent, run: debox storage move {p.scope} --under PARENT",
            )
        parent = p.scope.rpartition("/")[0]
        return scopes.relocate(
            cat, files, p.scope, f"{parent}/{p.new}".lstrip("/"), dry_run=p.dry_run
        )


class Move(_Storage):
    """Move a scope under another one (default: the top level); child scopes move with it."""

    name = "storage.move"
    params_cls = MoveParams

    def run(self, cat, files, p):
        last = p.scope.rpartition("/")[2]
        under = p.under.strip("/")
        new = f"{under}/{last}".lstrip("/")
        return scopes.relocate(cat, files, p.scope, new, dry_run=p.dry_run, under=under)


HANDLERS = (Create, Show, ListScopes, Mark, Rename, Move)
