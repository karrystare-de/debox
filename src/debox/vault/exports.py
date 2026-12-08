"""`vault export` and `vault import`: the active profiles with their secrets, in a file encrypted
with a passphrase (`portable`), and back.

- Export writes a new file atomically (staged beside it, then moved into place), never over a
  file and never inside a git worktree: an export holds secrets, and git holds source only. A
  child call without `path` (backup) gets the encrypted bytes as the call's value, which no run
  keeps; a top-level call must name a file.
- Import plans every profile before it writes any (main's rule). A profile whose platform no
  plugin provides, or whose values the vault would refuse, is refused on its own and the rest
  import (PARTIAL). A name that exists is a conflict: without `on_conflict` nothing is written.
  Each profile goes in through `vault.add`'s own path (row, secret, artifact, undone together),
  so an import never leaves half a profile. `dry_run` writes nothing at all.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal, cast

from debox.contracts import Issue, Status
from debox.core.config import Classification
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.params import Params
from debox.dispatch import Outcome, Request
from debox.vault import portable, profiles
from debox.vault.catalog import ProfileRow, VaultCatalog
from debox.vault.handlers import VaultHandler, add_hint

_PASSPHRASE_HELP = "The passphrase it is encrypted with (- types it hidden); never kept."


@dataclass(frozen=True, kw_only=True)
class ExportParams(Params):
    # path first: a terminal asks for the file, then the passphrase (twice: a typo would seal
    # the export with a passphrase nobody knows)
    path: str | None = field(
        default=None,
        metadata={
            "help": "A new file to write, outside any git worktree, e.g. ~/vault.dbxvault.",
            "ask": True,
        },
    )
    passphrase: str = field(metadata={"help": _PASSPHRASE_HELP, "secret": True, "confirm": True})


class Export(VaultHandler):
    """Export the active profiles, with their secrets, to a new file encrypted with a passphrase."""

    name = "vault.export"
    params_cls = ExportParams
    safety_tier = "S1"
    history_keys = ("path", "profiles")

    def on_handle(self, request: Request) -> Outcome:
        p = request.params
        _check_passphrase(p.passphrase)
        if p.path is None and request.caller is None:  # only a module can use the bytes
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "EXPORT_PATH_REQUIRED",
                "an export needs a file to write",
                "Name a new file: debox vault export --path FILE (in Python: path=...).",
            )
        target = None if p.path is None else new_file(p.path)  # refused before any secret
        with VaultCatalog.for_tenant(self.context.tenant) as cat:
            entries = [self.entry(row) for row in cat.all()]
        plaintext = portable.document(entries, exported_at=profiles.timestamp())
        blob = portable.seal(plaintext, p.passphrase)
        needs = [e.name for e in entries if e.needs_secret]
        report = {
            "path": None if target is None else str(target),
            "profiles": len(entries),
            "needs_secret": needs,
        }
        warnings = needs_secret(needs, "were exported")
        if target is not None:
            write_new(target, blob)
            blob = None
        # the value is the encrypted export, for a child: the dispatcher never records it
        return Outcome(
            report=report, warnings=warnings, metrics={"profiles": len(entries)}, value=blob
        )

    def entry(self, row: ProfileRow) -> portable.Entry:
        """A profile as exported: with its secret, or marked as needing one when its store
        entry is gone."""
        secret = self.store.get(self.service, row.id) if row.has_secret else None
        return portable.Entry(
            id=row.id,
            name=row.name,
            platform=row.platform,
            tag=row.environment,
            settings=row.settings,
            connector=row.connector,
            classification=row.classification,
            secret=secret,
            needs_secret=row.has_secret and secret is None,
        )


def _check_passphrase(passphrase: str) -> None:
    if passphrase == "":
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            "a passphrase cannot be empty",
            "Give one: --passphrase - (typed hidden; in Python: passphrase=...).",
        )


def needs_secret(names: Sequence[str], what: str) -> tuple[Issue, ...]:
    """NEEDS_SECRET: profiles that need their secret set again, with the command for each."""
    if not names:
        return ()
    fixes = "; ".join(f"debox vault edit {n} --secret -" for n in names[:3])
    return (
        Issue(
            "NEEDS_SECRET",
            f"{len(names)} profile(s) {what} without the secret they need: {', '.join(names)}",
            f"Set each one's secret: {fixes}" + (" (and so on)" if len(names) > 3 else ""),
        ),
    )


# -- files -------------------------------------------------------------------------------------


def worktree_root(path: Path) -> Path | None:
    """The git worktree `path` is in (a folder with a `.git` folder or file), if any."""
    for candidate in (path, *path.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def new_file(text: str) -> Path:
    """The absolute path of a new export file: not inside a git worktree, not there yet, in a
    folder that exists."""
    path = Path(text).expanduser().resolve()
    root = worktree_root(path)
    if root is not None:
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "PATH_IN_SOURCE_TREE",
            f"{path} is inside the git worktree at {root}",
            "Export outside source control, e.g. --path ~/vault.dbxvault: an export holds "
            "your secrets, and git holds source only.",
        )
    if path.exists():
        raise _exists(path)
    if not path.parent.is_dir():
        raise DeboxError(
            ErrorCategory.NOT_FOUND,
            "FOLDER_NOT_FOUND",
            f"folder {path.parent} does not exist",
            "Create it first, or name a file in a folder that exists.",
        )
    return path


def write_new(path: Path, data: bytes) -> None:
    """Write `data` to the new file `path`: staged beside it (readable by its owner only on
    POSIX), then moved into place, so a reader never sees half of it. A folder that refuses
    either step is EXPORT_NOT_WRITTEN, and the stage is removed."""
    tmp = path.with_name(f".{path.name}.{new_id()}.tmp")
    try:
        try:
            with open(tmp, "xb", opener=_owner_only) as fh:
                fh.write(data)
            # shortcut: a file made in between this check and the move is replaced (as
            # storage's write_atomic); an export's name is the person's own choice, made now
            if path.exists():
                raise _exists(path)
            os.replace(tmp, path)
        except OSError as exc:  # its text may name more than the file: its type only
            raise DeboxError(
                ErrorCategory.RESOURCE,
                "EXPORT_NOT_WRITTEN",
                f"could not write {path.name} in {path.parent} ({type(exc).__name__})",
                "Choose a folder you can write to: a file another program holds open, a "
                "synced or protected folder can refuse it.",
            ) from None
    except BaseException as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:  # the first error is the one to report; say what it left
            add_hint(exc, f"An encrypted stage may be left as {tmp.name} in {tmp.parent}.")
        raise


def _owner_only(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def _exists(path: Path) -> DeboxError:
    return DeboxError(
        ErrorCategory.CONFLICT,
        "FILE_EXISTS",
        f"{path.name} already exists in {path.parent}",
        "Export to a new file: --path NEW_FILE (an export never replaces a file).",
    )


# -- import ------------------------------------------------------------------------------------

OnConflict = Literal["skip", "rename", "replace"]


@dataclass(frozen=True, kw_only=True)
class ImportParams(Params):
    path: str | None = field(
        default=None,
        metadata={
            "help": "The export file: from debox vault export, or an old debox's export.",
            "ask": True,
        },
    )
    passphrase: str | None = field(
        default=None,
        metadata={
            "help": "The passphrase it was exported with (- types it hidden); an old debox's "
            "export needs none.",
            "secret": True,
            "ask": True,
        },
    )
    on_conflict: OnConflict | None = field(
        default=None,
        metadata={
            "help": "For a profile whose name is taken: skip it, rename it (NAME-2) or replace "
            "the one here (archived). Default: import nothing and list them."
        },
    )
    dry_run: bool = field(
        default=False,
        metadata={"help": "Show what would be added, renamed, replaced, skipped and refused."},
    )
    data: bytes | None = field(
        default=None,
        metadata={
            "help": "An export's bytes, as vault.export gives a module (backup).",
            "internal": True,
            "secret": True,
        },
    )


@dataclass(frozen=True)
class _Step:
    """What the import does with one profile of the file: `add`, `rename` (to `name`),
    `replace`, `skip`, or `conflict` (a dry run without `on_conflict`). `carries`: a replace
    whose entry needs a secret it lacks keeps the secret of the profile it replaces."""

    entry: portable.Entry
    action: str
    name: str
    carries: bool = False


class Import(VaultHandler):
    """Import profiles, with their secrets, from a file vault export wrote."""

    name = "vault.import"
    params_cls = ImportParams
    safety_tier = "S1"
    history_keys = ("path", "dry_run")

    def on_handle(self, request: Request) -> Outcome:
        p = request.params
        path, blob = _source(p.path, p.data)
        if p.passphrase is not None:
            _check_passphrase(p.passphrase)
        doc = portable.read(blob, p.passphrase)
        refused: dict[str, DeboxError] = {}
        ready: list[portable.Entry] = []
        for entry in doc.entries:  # every profile is checked before any is written
            try:
                ready.append(self.check(entry))
            except DeboxError as exc:
                refused[entry.name] = exc
        with VaultCatalog.for_tenant(self.context.tenant) as cat:
            taken = set(cat.names())
            conflicts = [e.name for e in ready if e.name in taken]
            if conflicts and p.on_conflict is None and not p.dry_run:
                raise _conflict(conflicts, "nothing was imported")
            steps = [self.carrying(cat, s) for s in _plan(ready, taken, p.on_conflict, refused)]
            done, artifacts, notes = (
                (steps, [], []) if p.dry_run else self.apply(cat, steps, refused)
            )
        return _outcome(doc, path, p.dry_run, done, conflicts, refused, artifacts, notes)

    def check(self, entry: portable.Entry) -> portable.Entry:
        """`entry` as the vault would add it (its tag and settings checked), or the error that
        refuses it: `vault.add`'s checks (`check_new`), after an import's own two (an old
        export's archived profile, and its `local` platform)."""
        if entry.archived:
            raise DeboxError(
                ErrorCategory.NOT_FOUND,
                "PROFILE_ARCHIVED",
                f"profile {entry.name!r} was archived when it was exported",
                "An archived profile is not imported; to use it, add it again: debox vault "
                f"add {entry.name} --platform {entry.platform}",
            )
        self.check_platform(entry)
        tag, settings = self.check_new(
            name=entry.name,
            platform=entry.platform,
            tag=entry.tag,
            settings=entry.settings,
            secret=entry.secret,
            classification=entry.classification,
            connector=entry.connector,
            empty_secret_hint="Export it again with its secret, or set it here after: "
            f"debox vault edit {entry.name} --secret -",
        )
        return replace(entry, tag=tag, settings=settings)

    def check_platform(self, entry: portable.Entry) -> None:
        """PLATFORM_REMOVED for the old `local` platform, when no plugin provides it again
        (`check_connector` refuses every other unowned platform, as PROFILE_PLATFORM_UNOWNED)."""
        modules = self.context.dispatcher.modules()
        if entry.platform != "local" or any("local" in m.connector_configs for m in modules):
            return
        raise DeboxError(
            ErrorCategory.UNSUPPORTED,
            "PLATFORM_REMOVED",
            f"profile {entry.name!r} has platform 'local', which debox no longer has",
            "Local files need no profile now: copy them into a storage scope, e.g. debox "
            "storage copy-in SCOPE PATH, and read them from there.",
        )

    def carrying(self, cat: VaultCatalog, step: _Step) -> _Step:
        """`step`, marked `carries` when it replaces a profile that has a secret with an entry
        that needs one and has none: the new profile keeps the working secret. An entry that
        has no secret on purpose (no `needs_secret`) replaces it with none."""
        e = step.entry
        if step.action != "replace" or e.secret is not None or not e.needs_secret:
            return step
        old = cat.active(step.name)
        return replace(step, carries=old is not None and old.has_secret)

    def apply(
        self, cat: VaultCatalog, steps: list[_Step], refused: dict[str, DeboxError]
    ) -> tuple[list[_Step], list[str], list[Issue]]:
        """Write each step's profile through `vault.add`'s path. A profile that fails is
        undone and refused; the others stay. Returns the steps done, the new artifacts and
        the warnings of the replaced profiles."""
        done: list[_Step] = []
        artifacts: list[str] = []
        notes: list[Issue] = []
        for step in steps:
            if step.action == "skip":
                done.append(step)
                continue
            try:
                written, artifact_id, warnings = self.write(cat, step)
            except DeboxError as exc:
                refused[step.entry.name] = exc
                continue
            artifacts.append(artifact_id)
            notes += warnings
            done.append(written)
        return done, artifacts, notes

    def write(self, cat: VaultCatalog, step: _Step) -> tuple[_Step, str, tuple[Issue, ...]]:
        """Add one profile; for `replace`, archive the one here first, bring it back if the
        new one fails, and delete its secret once the new one is in (as `vault.archive`
        does), after carrying it over (`carries`). Returns the step as done, the new
        artifact and any warning."""
        e = step.entry
        row = self.new_row(
            name=step.name,
            platform=e.platform,
            tag=e.tag,
            settings=e.settings,
            connector=e.connector,
            classification=cast(Classification | None, e.classification),  # check_level
            # one that needs a secret keeps saying so: vault.secret gives SECRET_UNAVAILABLE
            # with the fix, and vault doctor lists it, until it is set
            has_secret=e.secret is not None or e.needs_secret,
        )
        old = cat.active(step.name) if step.action == "replace" else None
        if old is None:
            return step, self.insert(cat, row, e.secret), ()
        secret = e.secret
        if step.carries:  # read first: a store that can't read refuses this step unchanged
            secret = self.store.get(self.service, old.id)
            if secret is None:  # its entry is gone too: the new one still needs a secret
                step = replace(step, carries=False)
        when = profiles.timestamp()
        cat.update(old.id, archived_at=when, updated_at=when)
        archived = False
        try:
            if old.artifact_id is not None:  # first: the new artifact takes its name
                self.context.dispatch("artifacts.set_status", id=old.artifact_id, status="archived")
                archived = True
            artifact_id = self.insert(cat, row, secret)
        except BaseException as exc:  # Ctrl-C too: the old profile is active again
            cat.update(old.id, archived_at=None, updated_at=old.updated_at)
            if archived:
                self.reactivate(old, exc)
            raise
        return step, artifact_id, self.delete_secret(old)

    def reactivate(self, row: ProfileRow, exc: BaseException) -> None:
        """Make an artifact active again after a failed replace; when that fails too, the
        error says how."""
        got = self.context.dispatch(
            "artifacts.set_status", check=False, id=row.artifact_id, status="active"
        )
        if not got.ok:
            add_hint(
                exc,
                f"Profile {row.name}'s artifact {row.artifact_id} is still archived; make it "
                f"active: debox artifacts set_status {row.artifact_id} active",
            )


def _source(path: str | None, data: bytes | None) -> tuple[Path | None, bytes]:
    """The export to read: a file (refused unread when larger than an export can be) or a
    module's bytes. Exactly one."""
    if data is not None:
        if path is not None:
            raise _one_source("give path or data, not both")
        return None, data
    if path is None:
        raise _one_source("give the export to import")
    file = Path(path).expanduser().resolve()
    try:
        if not file.is_file():
            raise DeboxError(
                ErrorCategory.NOT_FOUND,
                "FILE_NOT_FOUND",
                f"no file {file.name} in {file.parent}",
                "Check the path: debox vault import --path FILE, a file debox vault export wrote.",
            )
        portable.check_size(file.stat().st_size)
        with file.open("rb") as fh:
            blob = fh.read(portable.MAX_IMPORT_BYTES + 1)  # it may have grown since
    except OSError as exc:  # its text may name more than the file: its type only
        raise DeboxError(
            ErrorCategory.RESOURCE,
            "IMPORT_NOT_READ",
            f"could not read {file.name} in {file.parent} ({type(exc).__name__})",
            "Check that you can read the file: a file another program holds open, a synced "
            "or protected folder can refuse it; copy it to a folder you can read, and import "
            "that copy.",
        ) from None
    return file, blob


def _one_source(message: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "INVALID_PARAMS",
        message,
        "Name the file: debox vault import --path FILE (in Python: path=...).",
    )


def _plan(
    ready: list[portable.Entry],
    taken: set[str],
    on_conflict: OnConflict | None,
    refused: dict[str, DeboxError],
) -> list[_Step]:
    """What to do with each checked profile. A rename takes the first free `<name>-N`, free
    of the profiles here, of the file's and of the other renames."""
    used = taken | {e.name for e in ready}
    steps: list[_Step] = []
    for e in ready:
        if e.name not in taken:
            steps.append(_Step(e, "add", e.name))
        elif on_conflict == "rename":
            new = _free_name(e.name, used)
            try:
                profiles.check_profile_name(new)
            except DeboxError as exc:  # NAME-2 is longer than a name may be
                refused[e.name] = exc
                continue
            used.add(new)
            steps.append(_Step(e, "rename", new))
        else:
            steps.append(_Step(e, on_conflict or "conflict", e.name))
    return steps


def _free_name(name: str, used: set[str]) -> str:
    n = 2
    while f"{name}-{n}" in used:
        n += 1
    return f"{name}-{n}"


def _conflict(names: Sequence[str], what: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.CONFLICT,
        "PROFILE_EXISTS",
        f"{len(names)} profile(s) in the file exist here already: {', '.join(names)}; {what}",
        "Choose what to do with them: --on-conflict skip|rename|replace (skip keeps the one "
        "here, rename imports it as NAME-2, replace archives the one here). --dry-run shows "
        "the plan first.",
    )


def _outcome(
    doc: portable.Document,
    path: Path | None,
    dry_run: bool,
    steps: list[_Step],
    conflicts: list[str],
    refused: dict[str, DeboxError],
    artifacts: list[str],
    notes: list[Issue],
) -> Outcome:
    """The import's report: what each profile became, in the file's order. `notes`: the
    warnings of the profiles it replaced."""
    by = {a: [s for s in steps if s.action == a] for a in ("add", "rename", "replace", "skip")}
    unresolved = [s.name for s in steps if s.action == "conflict"]
    written = [s for s in steps if s.action in ("add", "rename", "replace")]
    needs = [
        s.name for s in written if s.entry.needs_secret and s.entry.secret is None and not s.carries
    ]
    order = [e.name for e in doc.entries]
    refusals = sorted(refused.items(), key=lambda kv: order.index(kv[0]))
    report = {
        "path": None if path is None else str(path),
        "dry_run": dry_run,
        "schema_version": doc.schema_version,
        "encrypted": doc.encrypted,
        "added": [s.name for s in by["add"]],
        "renamed": [{"from": s.entry.name, "to": s.name} for s in by["rename"]],
        "replaced": [s.name for s in by["replace"]],
        "skipped": [s.name for s in by["skip"]],
        "refused": [{"name": n, "code": exc.code} for n, exc in refusals],
        "needs_secret": needs,
        "conflicts": conflicts,
    }
    verb = "would not be imported" if dry_run else "was not imported"
    issues = [
        *(Issue(exc.code, f"profile {n!r} {verb}: {exc.message}", exc.hint) for n, exc in refusals),
        *needs_secret(needs, "would be imported" if dry_run else "were imported"),
        *notes,
    ]
    if unresolved:
        e = _conflict(unresolved, "without --on-conflict, an import writes none of the file")
        issues.append(Issue(e.code, e.message, e.hint))
    partial = bool(refusals or unresolved)
    metrics = {k: len(v) for k, v in by.items()} | {"refused": len(refusals)}
    return Outcome(
        Status.PARTIAL if partial else Status.SUCCESS,
        report=report,
        warnings=tuple(issues),
        metrics=metrics,
        artifacts=tuple(artifacts),
    )


HANDLERS = (Export, Import)
