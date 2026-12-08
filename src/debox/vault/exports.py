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
from dataclasses import dataclass, field
from pathlib import Path

from debox.contracts import Issue
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.params import Params
from debox.runtime import Outcome, Request
from debox.vault import portable, profiles
from debox.vault.catalog import ProfileRow, VaultCatalog
from debox.vault.handlers import VaultHandler

_PASSPHRASE_HELP = "The passphrase it is encrypted with (- types it hidden); never kept."


@dataclass(frozen=True, kw_only=True)
class ExportParams(Params):
    passphrase: str = field(metadata={"help": _PASSPHRASE_HELP, "secret": True})
    path: str | None = field(
        default=None,
        metadata={"help": "A new file to write, outside any git worktree, e.g. ~/vault.dbxvault."},
    )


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
    POSIX), then moved into place, so a reader never sees half of it."""
    tmp = path.with_name(f".{path.name}.{new_id()}.tmp")
    try:
        with open(tmp, "xb", opener=_owner_only) as fh:
            fh.write(data)
        # shortcut: a file made in between this check and the move is replaced (as storage's
        # write_atomic); an export's name is the person's own choice, made just now
        if path.exists():
            raise _exists(path)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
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


HANDLERS = (Export,)
