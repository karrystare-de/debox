"""Storage operations as handlers; the work is in `scopes`."""

from __future__ import annotations

import difflib
import json
import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from debox.core import jupyter
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import Params
from debox.core.tenant import path_in_other_tenant
from debox.runtime import Handler, Outcome, Request
from debox.storage import projects, reading, scopes, trash
from debox.storage.catalog import StorageCatalog
from debox.storage.configs import Classification, LakeConfig, ProjectConfig

_SCOPE = {"help": "Scope name, e.g. work/2026-q3.", "positional": True, "complete": "scope"}
_PATH = {
    "help": "Path inside the scope, e.g. raw/a.csv.",
    "positional": True,
    "complete": "scope_path",
}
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
            "(modules write user scopes with write_file / write_parquet)."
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
class WriteParams(Params):
    scope: str = field(metadata=_SCOPE)
    path: str = field(metadata=_PATH)
    overwrite: bool = field(default=False, metadata={"help": "Replace an existing file."})
    allow_classification: Classification | None = field(
        default=None, metadata={"help": "Write data up to this level into a laxer scope, once."}
    )
    classification: Classification | None = field(
        default=None, metadata={"help": "The value's level (from its producer).", "internal": True}
    )


@dataclass(frozen=True, kw_only=True)
class WriteFileParams(WriteParams):
    from_file: str | None = field(
        default=None, metadata={"help": "Local file whose bytes to write (CLI input)."}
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
        metadata={"help": "Age like 7d, 12h or 30m (default: StorageConfig trash_days)."},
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
    overwrite: bool = field(
        default=False, metadata={"help": "Replace existing files (a folder is merged)."}
    )


class _Storage(Handler):
    module = "storage"
    params_cls = ScopeParams
    safety_tier = "S1"

    def on_handle(self, request: Request) -> Outcome:
        with StorageCatalog.for_tenant(self.context.tenant) as cat:
            report = self.run(cat, self.context.tenant.files_root, request.params, request)
            return Outcome(report=report)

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
    history_keys = ("kind", "scaffold_commit", "adopted")
    params_cls = CreateParams

    def run(self, cat, files, p, r):
        return scopes.create(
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
        )


class Show(_Storage):
    """Show one scope with its folder path and child scopes."""

    name = "storage.show"
    safety_tier = "S0"

    def run(self, cat, files, p, r):
        report = scopes.show(cat, files, p.scope)
        if report["kind"] == "project":
            report.update(projects.show(cat, scopes.folder(files, p.scope), p.scope))
        return report


class ListScopes(_Storage):
    """List scopes with kind, status, classification and last change."""

    name = "storage.list"
    params_cls = ListParams
    safety_tier = "S0"

    def run(self, cat, files, p, r):
        return {"scopes": scopes.list_scopes(cat, p.kind, p.status, p.under)}


class Mark(_Storage):
    """Set a scope's status, classification or purpose, or a lake's alias."""

    name = "storage.mark"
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
        return scopes.mark(cat, files, p.scope, changes, caller=r.caller)


class Rename(_Storage):
    """Rename a scope's last segment; its folder and child scopes move with it."""

    name = "storage.rename"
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
        return scopes.relocate(
            cat,
            files,
            p.scope,
            f"{parent}/{p.new}".lstrip("/"),
            dry_run=p.dry_run,
            caller=r.caller,
            reserved=self.reserved(),
        )


class Move(_Storage):
    """Move a scope under another one (default: the top level); child scopes move with it."""

    name = "storage.move"
    params_cls = MoveParams

    def run(self, cat, files, p, r):
        last = p.scope.rpartition("/")[2]
        under = p.under.strip("/")
        new = f"{under}/{last}".lstrip("/")
        return scopes.relocate(
            cat,
            files,
            p.scope,
            new,
            dry_run=p.dry_run,
            under=under,
            caller=r.caller,
            reserved=self.reserved(),
        )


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
        return scopes.ensure_module_scope(cat, files, p.module, name)


class ResolvePath(_Storage):
    """A path inside a scope; write=True: owners in their scope, users in user scopes."""

    name = "storage.path"
    params_cls = PathParams
    safety_tier = "S0"

    def run(self, cat, files, p, r):
        t = self.context.tenant
        if p.write:
            path, _ = scopes.gate(cat, t, files, p.scope, p.relative, r.caller, write_path=True)
        else:
            scopes.get(cat, p.scope)
            path, _ = scopes.resolve(t, files, p.scope, p.relative)
        return {"path": str(path)}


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
        path, _ = scopes.gate(cat, self.context.tenant, files, p.scope, p.path, r.caller)
        return scopes.mkdir(files, path)


class _Write(_Storage):
    takes_value = True

    def run(self, cat, files, p, r):
        writer, report = self.prepare(p, r)
        path, name = scopes.gate(cat, self.context.tenant, files, p.scope, p.path, r.caller)
        if path == scopes.folder(files, p.scope):
            raise _invalid(
                f"{p.path!r} is the scope folder itself",
                "Give a file name inside the scope, e.g. raw/data.parquet.",
            )
        level = p.classification or "internal"  # a user's own value counts as internal
        override = scopes.check_classification(cat, name, level, p.allow_classification)
        overwrote = scopes.write_atomic(files, path, p.overwrite, writer)
        report.update(path=str(path), bytes=path.stat().st_size, overwrote=overwrote)
        if override:
            report["classification_override"] = override
        return report

    def prepare(self, p: Any, r: Request) -> tuple[Callable[[Path], None], dict[str, Any]]:
        raise NotImplementedError


class WriteFile(_Write):
    """Write bytes to a file in a scope (atomic; refuses owned scopes and lakes)."""

    name = "storage.write_file"
    params_cls = WriteFileParams

    def prepare(self, p, r):
        data = r.value
        if data is None and p.from_file:
            src = Path(p.from_file).expanduser()
            t = self.context.tenant
            if path_in_other_tenant(t.root.parent.parent, t, src):
                raise DeboxError(
                    ErrorCategory.PERMISSION,
                    "OTHER_TENANT_PATH",
                    f"{p.from_file} is in another tenant's folder",
                    f"Open a session for that tenant; this one is {t.name!r}.",
                )
            if not src.is_file():
                raise DeboxError(
                    ErrorCategory.NOT_FOUND,
                    "FILE_NOT_FOUND",
                    f"no file {p.from_file}",
                    "Check the --from-file path.",
                )
            return (lambda tmp: shutil.copyfile(src, tmp)), {}
        if isinstance(data, str):
            raise _invalid("the value is text, not bytes", "Pass value=text.encode('utf-8').")
        if not isinstance(data, bytes | bytearray | memoryview):
            raise _invalid(
                "write_file needs bytes",
                "Pass value=b'...' from Python, or --from-file PATH on the CLI.",
            )
        return (lambda tmp: tmp.write_bytes(data)), {}


class WriteParquet(_Write):
    """Write an Arrow table or batch stream as Parquet (atomic; streams batches)."""

    name = "storage.write_parquet"
    params_cls = WriteParams

    def prepare(self, p, r):
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError:
            raise DeboxError(
                ErrorCategory.UNSUPPORTED,
                "NOT_INSTALLED",
                "pyarrow is not installed",
                "Run: uv sync --extra data",
            ) from None
        if not hasattr(r.value, "__arrow_c_stream__"):
            raise _invalid(
                "write_parquet needs an Arrow table or record batch reader",
                "Call it from Python with value=table (pyarrow, polars or any Arrow stream); "
                "on the CLI write a file instead: debox storage write_file SCOPE PATH "
                "--from-file FILE",
            )
        value = r.value
        if isinstance(value, pa.Table):
            reader = value.to_reader()
        elif isinstance(value, pa.RecordBatchReader):
            reader = value  # as is: a producer's own error type survives
        else:  # polars and other Arrow streams
            reader = pa.RecordBatchReader.from_stream(value)
        report = {"rows": 0}

        def write(tmp: Path) -> None:
            with pq.ParquetWriter(tmp, reader.schema) as w:
                batches = iter(reader)
                while True:
                    try:
                        batch = next(batches)
                    except StopIteration:
                        break
                    except Exception as exc:  # the producer's error; its text may hold data
                        raise DeboxError(
                            ErrorCategory.INVALID_INPUT,
                            "VALUE_STREAM_FAILED",
                            f"reading the value failed ({type(exc).__name__})",
                            "The value's data source failed while reading; fix or re-run "
                            "what produced it, then retry.",
                        ) from None
                    w.write_batch(batch)
                    report["rows"] += batch.num_rows

        return write, report


class Trash(_Storage):
    """Move a file, folder or whole scope to the trash; prints the restore command."""

    name = "storage.trash"
    history_keys = ("trash_id", "kind", "bytes", "dry_run")
    params_cls = TrashParams

    def run(self, cat, files, p, r):
        return trash.trash(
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


class Restore(_Storage):
    """Put a trashed item back where it was (or under --as NAME)."""

    name = "storage.restore"
    history_keys = ("trash_id", "kind")
    params_cls = RestoreParams

    def run(self, cat, files, p, r):
        return trash.restore(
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
        return trash.gc(cat, self.context.tenant, older, p.dry_run)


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
    """Copy a file or folder from another scope or from outside into a scope."""

    name = "storage.copy_in"
    history_keys = ("files", "bytes", "classification")
    params_cls = CopyInParams

    def run(self, cat, files, p, r):
        return reading.copy_in(
            cat,
            self.context.tenant,
            files,
            p.scope,
            p.source,
            p.path,
            p.allow_classification,
            caller=r.caller,
            max_bytes=self.context.config.max_unpack_bytes,
            overwrite=p.overwrite,
        )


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
                    "secrets need the vault module, which is not available yet",
                    "Remove [tool.debox.secrets] from pyproject.toml to run without them.",
                )
            # Contract (vault, Task 14): report = names only; value = {VAR: secret}, which the
            # dispatcher never records.
            got = self.context.dispatch("vault.secret_env", names=dict(secrets)).value
            env.update(projects.check_secret_env(got or {}, secrets))
        return env

    def uv(self) -> str:
        uv = projects.find_uv()
        if uv is None:
            raise DeboxError(
                ErrorCategory.UNSUPPORTED, "NOT_INSTALLED", "uv is not installed", projects.UV_HINT
            )
        return uv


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


def _invalid(message: str, hint: str) -> DeboxError:
    return DeboxError(ErrorCategory.INVALID_INPUT, "INVALID_PARAMS", message, hint)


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
    WriteParquet,
    Trash,
    Restore,
    TrashList,
    Gc,
    Search,
    CopyIn,
    ApproveSecrets,
    Run,
    ProjectNotebook,
)
