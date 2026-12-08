"""Reading across scopes: search (names and text) and copy_in (ported from main). Reading is
allowed everywhere, lakes and module scopes included; links are never followed out."""

from __future__ import annotations

import contextlib
import errno
import fnmatch
import hashlib
import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from debox.contracts import Issue
from debox.core.ages import parse_age
from debox.core.classification import strictest
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.locks import try_lock
from debox.core.paths import locate
from debox.core.sizes import Progress, human_size
from debox.core.tenant import TenantContext, case_insensitive
from debox.dispatch.files import IfExists
from debox.storage import projects
from debox.storage.fsutil import remove_tree
from debox.storage.scopes import (
    ENV_KINDS,
    Cat,
    _err,
    _free,
    _mkdirs,
    _undo_dirs,
    busy_error,
    check_classification,
    deepest_scope,
    folder,
    gate,
    get,
    resolve,
    root_of,
    scope_level,
    sha256_of,
    write_atomic,
)

TEXT_SEARCH_MAX_BYTES = 10 * 2**20  # text search skips bigger files
SEARCH_LINES_PER_FILE = 5
LINE_CHARS = 200
SKIP_DIRS = frozenset({".git", ".venv", "node_modules", "__pycache__"})  # rebuildable or git's
WORK_PREFIX = ".debox-"  # copy_in's staging folder when temp/ is on another disk
SCOPE_SOURCE = re.compile(r"^([a-z0-9][a-z0-9_./-]*):(.*)$")
DRIVE = re.compile(r"^[A-Za-z]:[\\/]")


def _inside(root: str, path: Path) -> bool:
    real = os.path.normcase(os.path.realpath(path))
    return real == root or real.startswith(root + os.sep)


def _name_match(name: str, pattern: str) -> bool:
    name, pattern = name.lower(), pattern.lower()
    return fnmatch.fnmatch(name, pattern) if any(c in pattern for c in "*?[") else pattern in name


def _walk(root: Path, skip: frozenset[Path] = frozenset()):
    """Files under root (sorted, SKIP_DIRS and the `skip` folders pruned), with the links
    among them; links to folders are listed, not entered."""
    for d, dirs, fs in os.walk(root):
        dirs[:] = sorted(
            x
            for x in dirs
            if x not in SKIP_DIRS and not x.startswith(WORK_PREFIX) and Path(d, x) not in skip
        )
        links = [x for x in dirs if (Path(d) / x).is_symlink()]
        yield from (Path(d) / f for f in sorted(fs))
        yield from (Path(d) / x for x in links)


def _grep(path: Path, needle: str) -> list[tuple[int, str]] | None:
    """Matching lines (number, text), or None for a binary file."""
    data = path.read_bytes()
    if b"\0" in data[:8192]:
        return None
    out = []
    for i, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
        if needle in line.lower():
            out.append((i, line.strip()[:LINE_CHARS]))
            if len(out) == SEARCH_LINES_PER_FILE:
                break
    return out


def _mtime_window(newer_than: str | None, older_than: str | None) -> tuple[float, float]:
    now = datetime.now(UTC)
    low = (now - parse_age(newer_than, "newer_than")).timestamp() if newer_than else float("-inf")
    high = (now - parse_age(older_than, "older_than")).timestamp() if older_than else float("inf")
    return low, high


def _env_folders(cat: Cat, files: Path) -> frozenset[Path]:
    kinds = ",".join("?" * len(ENV_KINDS))
    rows = cat.rows(f"SELECT name FROM scopes WHERE kind IN ({kinds})", ENV_KINDS)
    return frozenset(folder(files, r["name"]) for r in rows)


def search(
    cat: Cat,
    tenant: TenantContext,
    files: Path,
    scope: str | None,
    name: str | None,
    text: str | None,
    limit: int,
    *,
    newer_than: str | None = None,
    older_than: str | None = None,
    min_bytes: int | None = None,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    if limit < 1:
        raise _err(
            ErrorCategory.INVALID_INPUT, "INVALID_PARAMS", "limit must be 1 or more", "e.g. 200"
        )
    low, high = _mtime_window(newer_than, older_than)
    if scope:
        get(cat, scope)
        root, _ = resolve(tenant, files, scope, "")
    else:
        root = files
    # A search of the whole tenant leaves out runtimes and the package store (installed code,
    # not data); naming one as the scope still searches it. Temp scopes live outside files/.
    skip = frozenset() if scope else _env_folders(cat, files)
    real_root = os.path.normcase(os.path.realpath(root))
    lower = case_insensitive(files)
    needle = text.lower() if text else None
    matches: list[dict[str, Any]] = []
    skipped = {"skipped_large": 0, "skipped_binary": 0}
    truncated = False
    for p in _walk(root, skip):
        if p.is_symlink() and not _inside(real_root, p):
            continue
        if not p.is_file():  # folder links, dangling links, FIFOs, devices, sockets
            continue
        if name and not _name_match(p.name, name):
            continue
        st = p.stat()
        if not low <= st.st_mtime <= high:
            continue
        if (min_bytes is not None and st.st_size < min_bytes) or (
            max_bytes is not None and st.st_size > max_bytes
        ):
            continue
        rel = p.relative_to(files).as_posix()
        owner = deepest_scope(cat, rel.lower() if lower else rel)
        if owner is None:  # loose files in files/ itself
            continue
        hit = {"scope": owner, "path": rel[len(owner) + 1 :]}
        if needle is None:
            matches.append({**hit, "bytes": st.st_size})
        elif st.st_size > TEXT_SEARCH_MAX_BYTES:
            skipped["skipped_large"] += 1
        elif (lines := _grep(p, needle)) is None:
            skipped["skipped_binary"] += 1
        else:
            matches += [{**hit, "line": n, "text": t} for n, t in lines]
        if len(matches) > limit:
            matches, truncated = matches[:limit], True
            break
    report: dict[str, Any] = {"matches": matches, "truncated": truncated}
    if needle is not None:
        report.update(skipped)
        if skipped["skipped_large"]:
            report["note"] = f"files over {TEXT_SEARCH_MAX_BYTES} bytes are not text-searched"
    return report


# -- copy_in --------------------------------------------------------------------------


def _real(path: Path) -> str:
    return os.path.normcase(os.path.realpath(path))


def _state_error(source: str) -> DeboxError:
    return _err(
        ErrorCategory.PERMISSION,
        "DEBOX_STATE_PATH",
        f"{source} is (or holds) debox's own state: catalogs, temp, trash or tenants",
        "Copy a scope's files with SCOPE:PATH (e.g. raw:2026/a.csv), or an outside path that "
        "is not under DEBOX_HOME.",
    )


def _where(
    tenant: TenantContext, path: Path, source: str, allowed: str, cache: dict | None = None
) -> tuple[str, str]:
    """Refuse a path (links followed, compared by identity) that is not in the `allowed`
    area (`outside`, or `files` of this tenant; "" for either); returns its area and its
    rest below files/."""
    place = locate(tenant.root.parent.parent, tenant.name, path, cache)
    if place.area == "tenant":
        raise _err(
            ErrorCategory.PERMISSION,
            "OTHER_TENANT_PATH",
            f"{source} is in another tenant's folder",
            f"Open a session for that tenant; this one is {tenant.name!r}.",
        )
    if place.area not in ("outside", "files") or (allowed and place.area != allowed):
        raise _state_error(source)
    return place.area, place.rest


def _not_a_file(source: str) -> DeboxError:
    return _err(
        ErrorCategory.INVALID_INPUT,
        "NOT_A_FILE",
        f"{source} is not a regular file or folder (a pipe or device?)",
        "Copy a regular file or a folder.",
    )


def _source(cat: Cat, tenant: TenantContext, files: Path, source: str) -> tuple[Path, str, str]:
    """The source path, the level of its data and its area (`files` or `outside`): a scope's
    level (`scope:path`, or a path into this tenant's files/) with every child scope it
    reaches; `internal` for outside data."""
    m = SCOPE_SOURCE.match(source)
    if m and not DRIVE.match(source) and cat.one("SELECT 1 FROM scopes WHERE name = ?", (m[1],)):
        path, name = resolve(tenant, files, m[1], m[2])
    else:
        path = Path(os.path.abspath(Path(source).expanduser()))
        found, rest = _where(tenant, path, source, "")
        name = None
        if found == "files":
            name = rest.lower() if case_insensitive(files) else rest
            if not name or deepest_scope(cat, name) is None:
                raise _state_error(source)
    if not path.exists():
        raise _err(
            ErrorCategory.NOT_FOUND,
            "FILE_NOT_FOUND",
            f"no file or folder {source}",
            "Give an outside file or folder path, or SCOPE:PATH for a file in a scope "
            "(e.g. raw:2026/a.csv).",
        )
    if not path.is_dir() and not path.is_file():
        raise _not_a_file(source)
    if name is None:
        return path, "internal", "outside"
    reached = [deepest_scope(cat, name)] + [
        r["name"]
        for r in cat.rows(
            "SELECT name FROM scopes WHERE substr(name, 1, ?) = ?", (len(name) + 1, name + "/")
        )
    ]
    return path, strictest(*(scope_level(cat, s) for s in reached if s)), "files"


def _pairs(src: Path) -> tuple[list[tuple[Path, Path]], int]:
    """(source file, path relative to src) pairs and how many links were skipped: links
    count only when they point at a file inside the source folder."""
    if not src.is_dir():
        return [(src, Path(src.name))], 0
    root = _real(src)
    pairs, skipped = [], 0
    for p in _walk(src):
        if p.is_symlink() and (p.is_dir() or not _inside(root, p)):
            skipped += 1
        elif p.is_file():
            pairs.append((p, p.relative_to(src)))
    return pairs, skipped


def _total(pairs: list[tuple[Path, Path]]) -> int:
    return sum(s.stat().st_size for s, _ in pairs)


def _too_large(source: str, total: int | None, max_bytes: int) -> DeboxError:
    return _err(
        ErrorCategory.RESOURCE,
        "COPY_TOO_LARGE",
        f"{source} holds {'more than ' if total is None else ''}"
        f"{max_bytes if total is None else total} bytes, over the {max_bytes}-byte limit",
        "Copy a smaller folder, or raise StorageConfig max_copy_bytes "
        "(debox.session(storage=StorageConfig(max_copy_bytes=N))).",
    )


def _replace(a: Path, b: Path) -> None:
    try:
        os.replace(a, b)
    except OSError as exc:
        raise busy_error(exc, b.name) or exc from exc


def _put_back(done: list[tuple[Path, Path | None]], backup: Path, dest: Path) -> None:
    """Undo a partial merge: every replaced file back, every added one gone. Keeps going
    past failures; if any file could not go back, the backup is kept and named."""
    failed = []
    for target, saved in reversed(done):
        try:
            if saved is None:
                target.unlink(missing_ok=True)
            else:  # a missing backup counts as a failure: never a silent loss
                os.replace(saved, target)
        except OSError:
            failed.append(target)
    if failed:
        raise _err(
            ErrorCategory.RESOURCE,
            "COPY_ROLLBACK_INCOMPLETE",
            f"the copy failed and {len(failed)} file(s) could not be put back; the originals "
            f"are kept in {backup}",
            f"Move the files from {backup} back into {dest} by hand (same relative paths), "
            f"then delete {backup.parent}.",
        )


def _check_target(dest: Path, rel: Path, seen: set[Path] | None = None) -> None:
    """Refuse to merge the file `rel` into the folder `dest` when a folder or a link is where
    it goes, or a file or a link where one of its folders goes (`seen`: folders already
    checked)."""
    target = dest / rel
    if target.is_dir() or target.is_symlink():
        raise _in_the_way(rel, dest, "a folder or link", "a file")
    seen = set() if seen is None else seen
    for up in (p for p in reversed(rel.parents) if p != Path(".")):
        if up in seen:
            continue
        seen.add(up)
        there = dest / up
        if there.is_symlink() or (there.exists() and not there.is_dir()):
            raise _in_the_way(up, dest, "a file or link", "a folder")


def _in_the_way(rel: Path, dest: Path, what: str, has: str) -> DeboxError:
    return _err(
        ErrorCategory.CONFLICT,
        "FILE_EXISTS",
        f"{rel.as_posix()} is {what} in {dest.name}, where the source has {has}",
        "Move it away, or copy to another --path.",
    )


def _merge_or_rename(
    files: Path, staged: Path, dest: Path, rels: list[Path], backup: Path, exists: bool
) -> None:
    """A new folder: one rename. An existing one: merge the staged files with backups of
    what they replace, and on failure put everything back (never a half-merged folder)."""
    if not exists:
        _replace(staged, dest)
        return
    done: list[tuple[Path, Path | None]] = []
    made: list[list[Path]] = []
    try:
        for rel in rels:
            _check_target(dest, rel)  # checked before the copy began, and again: it may change
            target = dest / rel
            made.append(_mkdirs(files, target.parent))
            saved = None
            if target.exists():
                saved = backup / rel
                saved.parent.mkdir(parents=True, exist_ok=True)
                _replace(target, saved)
            done.append((target, saved))
            _replace(staged / rel, target)
    except BaseException:
        _put_back(done, backup, dest)
        for dirs in reversed(made):
            _undo_dirs(dirs)
        raise


def _work_dir(tenant: TenantContext, dest_parent: Path) -> Path:
    """A private folder for staging, in temp/ when it shares a disk with the scope (so the
    final renames are atomic), else hidden next to the destination."""
    short = new_id()[-10:].lower()
    temp = tenant.temp
    if temp.is_dir() and os.stat(temp).st_dev == os.stat(dest_parent).st_dev:
        work = temp / "copy" / short
    else:
        work = dest_parent / f"{WORK_PREFIX}{short}"
    work.mkdir(mode=0o700, parents=True)
    return work


def _staging_lost(staged: Path) -> DeboxError:
    return _err(
        ErrorCategory.RESOURCE,
        "COPY_STAGING_LOST",
        f"the staging folder {staged} changed or vanished during the copy; nothing was "
        "copied into the scope",
        "Run the copy again, and leave temp/copy alone while a copy runs.",
    )


def _stage(
    pairs: list[tuple[Path, Path]],
    staged: Path,
    copy: Any,
    copied: Any,
    dirs: list[Path] | None = None,
) -> None:
    """Make every folder in `dirs` (a move keeps empty ones) and copy every file under
    `staged`, which must exist throughout (it is never created again here), then check that
    it holds exactly what was copied."""

    def make(rel: Path) -> None:
        folder_ = staged
        for part in rel.parts:  # not parents=True: that would recreate staged
            folder_ = folder_ / part
            folder_.mkdir(mode=0o700, exist_ok=True)

    try:
        for d in dirs or ():
            make(d)
        for s, r in pairs:
            make(r.parent)
            copy(s, staged / r)
    except OSError:
        if staged.is_dir():
            raise
        raise _staging_lost(staged) from None
    held = [Path(d) / f for d, _, fs in os.walk(staged) for f in fs]
    if (
        not staged.is_dir()
        or len(held) != len(pairs)
        or sum(p.lstat().st_size for p in held) != copied()
    ):
        raise _staging_lost(staged)


def _check_existing(dest: Path, src: Path, said: str, if_exists: IfExists) -> None:
    """Refuse an existing `dest` unless `if_exists` says what to do with it (`overwrite`
    replaces a file and merges a folder, `skip` keeps what is there); a link, or a file where
    a folder goes (or the other way), is always refused."""
    other_kind = dest.is_symlink() or dest.is_dir() != src.is_dir()
    if if_exists != "fail" and not other_kind:
        return
    free = _free(dest.name, lambda n: dest.with_name(n).exists())
    raise _err(
        ErrorCategory.CONFLICT,
        "FILE_EXISTS",
        said + (" as a different kind" if other_kind else ""),
        (
            ""
            if other_kind
            else "Pass --if-exists overwrite (if_exists='overwrite') to replace it, "
            "--if-exists skip to keep it, or "
        )
        + f"pass --path (path=) with a free name, e.g. {free[0]}.",
    )


def _without_existing(
    pairs: list[tuple[Path, Path]], src: Path, dest: Path, base: Path
) -> tuple[list[tuple[Path, Path]], list[str]]:
    """The pairs `skip` still copies, and the paths in the scope (under `base`) it keeps."""
    if not src.is_dir():
        return [], [dest.relative_to(base).as_posix()]
    there = {r for _, r in pairs if (dest / r).exists() or (dest / r).is_symlink()}
    kept = [(dest / r).relative_to(base).as_posix() for _, r in pairs if r in there]
    return [(s, r) for s, r in pairs if r not in there], kept


class _Copier:
    """Copies files within a byte budget, counting what is read (files may grow meanwhile);
    for a move it also hashes what it reads, so the copy can be checked against it."""

    def __init__(
        self, source: str, max_bytes: int, *, hashing: bool, progress: Progress | None
    ) -> None:
        self.source, self.max_bytes, self.left = source, max_bytes, max_bytes
        self.digests: dict[Path, str] = {}
        self.hashing, self.progress = hashing, progress

    @property
    def copied(self) -> int:
        return self.max_bytes - self.left

    def __call__(self, s: Path, tmp: Path) -> None:
        digest = hashlib.sha256() if self.hashing else None
        with open(s, "rb") as fi, open(tmp, "wb") as fo:
            while chunk := fi.read(1 << 20):
                self.left -= len(chunk)
                if self.left < 0:
                    raise _too_large(self.source, None, self.max_bytes)
                if digest is not None:
                    digest.update(chunk)
                fo.write(chunk)
                if self.progress is not None:
                    self.progress.add(len(chunk))
        if digest is not None:
            self.digests[s] = digest.hexdigest()


def _copy_folder(
    tenant: TenantContext,
    root: Path,
    pairs: list[tuple[Path, Path]],
    dest: Path,
    exists: bool,
    copier: _Copier,
    check: Callable[[Path], None],
    dirs: list[Path] | None = None,
) -> None:
    """Stage every file (and every folder in `dirs`) in a private folder, `check` the staged
    copy, then put it in place (one rename for a new folder, a merge with rollback into an
    existing one)."""
    made = _mkdirs(root, dest.parent)
    work = _work_dir(tenant, dest.parent)
    staged, backup = work / "s", work / "b"
    lock = try_lock(work / "lock")  # held while the copy runs: gc leaves the folder
    keep = False
    try:
        staged.mkdir(mode=0o700)
        _stage(pairs, staged, copier, lambda: copier.copied, dirs)
        check(staged)
        _merge_or_rename(root, staged, dest, [r for _, r in pairs], backup, exists)
    except DeboxError as exc:
        keep = exc.code == "COPY_ROLLBACK_INCOMPLETE"  # the backup holds originals
        raise
    finally:
        if lock:
            lock.close()
        remove_tree(staged)  # gc clears what stays (copy_leftovers)
        if not keep:
            remove_tree(work)
        if not dest.exists():
            _undo_dirs(made)


# -- move: a rename on one disk, else a copy that is checked before the original goes ---------

MOVE_BUSY_HINT = (
    "Close the program using it, or copy instead (the default mode): debox storage copy-in "
    "SCOPE SOURCE."
)
WIN_BUSY = (32, 33)  # a sharing or a lock violation; access denied (5) is a permission


def _rename(src: Path, dest: Path) -> None:
    """The move's rename (a seam: tests make it fail as it does across disks)."""
    os.replace(src, dest)


def _delete_original(path: Path) -> None:
    """Delete one file of a moved original (a seam: tests make it fail)."""
    os.unlink(path)


def _check_move(
    row: dict[str, Any], src: Path, source: str, area: str, if_exists: IfExists
) -> None:
    """A move takes only an outside source (a scope's files leave through the trash), never
    into a temp scope (discarded with its call), and a folder only to a free name."""
    if area != "outside":
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "MOVE_NEEDS_OUTSIDE_SOURCE",
            f"{source} is inside debox; only a file or folder from outside can be moved in",
            "Inside debox, copy then trash: debox storage copy-in SCOPE SRC_SCOPE:PATH, then "
            "debox storage trash SRC_SCOPE PATH.",
        )
    if row["kind"] == "temp":
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "MOVE_INTO_TEMP",
            f"{row['name']} is a temp scope: what is moved into it would go with its call",
            "A temp scope is discarded with its call; move into a project or user scope.",
        )
    if src.is_dir() and if_exists != "fail":
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            f"a folder is moved only to a free name, not with if_exists={if_exists}",
            "Move into a new folder with --path, or copy (the default mode) to merge or skip.",
        )


def _links_in(source: str) -> DeboxError:
    return _err(
        ErrorCategory.INVALID_INPUT,
        "MOVE_SOURCE_HAS_LINKS",
        f"{source} is a link, or a folder holding one; a link is never moved into a scope",
        "Copy it instead (the default mode): debox storage copy-in SCOPE SOURCE; links are "
        "copied as the files they point at, or skipped.",
    )


def _alone(path: Path) -> bool:
    """Whether a rename may take `path`: no other name shares a file's bytes (a hard link),
    and on POSIX it is ours (another user's file keeps its owner, and its edits, when
    renamed). Only a copy separates those."""
    st = os.lstat(path)
    shared = not stat.S_ISDIR(st.st_mode) and st.st_nlink > 1
    return not shared and (not hasattr(os, "getuid") or st.st_uid == os.getuid())


def _move_listing(src: Path, source: str) -> tuple[list[tuple[Path, Path]], list[Path], bool]:
    """Every file a move takes (the file, its path relative to `src`), nothing skipped,
    every folder under `src` (relative to it: empty ones move too), and whether a rename may
    take them all. A link or junction anywhere, and a pipe or device, is refused before
    anything is moved."""
    if src.is_symlink() or src.is_junction():
        raise _links_in(source)
    if not src.is_dir():
        return [(src, Path(src.name))], [], _alone(src)
    pairs: list[tuple[Path, Path]] = []
    dirs: list[Path] = []
    alone, todo = True, [src]
    while todo:
        here = todo.pop()
        try:
            alone = alone and _alone(here)
            with os.scandir(here) as entries:
                for entry in entries:
                    p = Path(entry.path)
                    if entry.is_symlink() or entry.is_junction():
                        raise _links_in(source)
                    if entry.is_dir(follow_symlinks=False):
                        todo.append(p)
                        dirs.append(p.relative_to(src))
                    elif entry.is_file(follow_symlinks=False):
                        pairs.append((p, p.relative_to(src)))
                        alone = alone and _alone(p)
                    else:
                        raise _not_a_file(str(p))
        except PermissionError as exc:
            raise _unreadable(source, here.relative_to(src)) from exc
    return sorted(pairs), sorted(dirs), alone


def _unreadable(source: str, rel: Path) -> DeboxError:
    """A folder of a move's source that can't be listed (or a file in it looked at)."""
    named = source if rel == Path(".") else f"{rel.as_posix()} (in {source})"
    return _err(
        ErrorCategory.PERMISSION,
        "MOVE_NOT_PERMITTED",
        f"{source} can't be moved: no permission to read the folder "
        + ("itself" if rel == Path(".") else rel.as_posix()),
        f"Nothing was moved. Make the folder {named} readable to you, then move it again; or "
        "move it as a user who can read it.",
    )


def _no_group_write(path: Path) -> None:
    """Clear the group and other write bits a POSIX rename keeps, on `path` and everything
    under it, so only the owner edits what is now in a scope. Windows keeps the ACL."""
    if os.name != "posix":
        return
    for p in [path, *(path.rglob("*") if path.is_dir() else ())]:
        st = os.lstat(p)
        if not stat.S_ISLNK(st.st_mode) and st.st_mode & 0o022:
            os.chmod(p, stat.S_IMODE(st.st_mode) & ~0o022)


def _renamed(root: Path, src: Path, dest: Path) -> bool:
    """Move `src` to `dest` by a rename: True when done, False across disks (EXDEV), where
    only a copy can move it. A file another program holds open is RESOURCE_BUSY, with no
    copy to fall back to: its delete would fail too. Access denied is MOVE_NOT_PERMITTED,
    also on Windows, which says so of a folder holding a file that is open."""
    made = _mkdirs(root, dest.parent)
    try:
        _rename(src, dest)
    except OSError as exc:
        _undo_dirs(made)
        if exc.errno == errno.EXDEV:
            return False
        if busy := busy_error(exc, src.name, MOVE_BUSY_HINT, WIN_BUSY):
            raise busy from exc
        if isinstance(exc, PermissionError):  # a read-only folder, or another user's
            raise _err(
                ErrorCategory.PERMISSION,
                "MOVE_NOT_PERMITTED",
                f"{src.name} can't be taken out of its folder: no permission to change it",
                "Copy it instead (the default mode): debox storage copy-in SCOPE SOURCE; or "
                "move it as a user who may change that folder. On Windows, also close any "
                "program that has a file in it open.",
            ) from exc
        raise
    return True


def _write_bits_cleared(dest: Path, where: str) -> tuple[Issue, ...]:
    """Clear group and other write on what a rename brought in. A failure only warns: the
    original name is gone by now, so the move must not report FAILED."""
    try:
        _no_group_write(dest)
    except OSError:
        return (
            Issue(
                "MODE_NOT_CHANGED",
                f"{where} moved in, but its group and other write permission could not be cleared",
                f"The file moved; clear group and other write yourself: chmod "
                f"{'-R ' if dest.is_dir() else ''}go-w {_shown(dest)}",
                ErrorCategory.PERMISSION,
            ),
        )
    return ()


def _stamp(path: Path) -> tuple[int, int] | None:
    """A file's size and change time, None once it is gone."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return st.st_size, st.st_mtime_ns


def _changed(label: str, *, folder: bool = False) -> DeboxError:
    return _err(
        ErrorCategory.CONFLICT,
        "SOURCE_CHANGED",
        f"{label} changed while it was copied, so the copy was removed",
        (
            "Something added or changed a file in the folder while it was copied; "
            if folder
            else "Something wrote to the file while it was copied; "
        )
        + "move it again when it is finished.",
    )


def _check_copy(
    copy: Path, digest: str, original: Path, stamp: tuple[int, int] | None, label: str
) -> None:
    """Before an original goes: its copy, read again, holds the bytes read from it, and the
    original is as it was before the copy began (size and change time)."""
    if sha256_of(copy) != digest:
        raise _err(
            ErrorCategory.INTERNAL,
            "MOVE_VERIFY_FAILED",
            f"the copy of {label} does not match what was read from it, so it was removed",
            "The original is untouched; try again, or copy instead (the default mode).",
        )
    if _stamp(original) != stamp:
        raise _changed(label)


def _shown(path: Path) -> str:
    """`path` with the home folder as `~`: where a file is, without the user's name. Said
    once the copy is in place, so a home folder that can't be found must not fail the call."""
    try:
        return str(Path("~") / path.relative_to(Path.home()))
    except (ValueError, RuntimeError):  # outside the home folder, or no home folder known
        return str(path)


def _delete_moved(
    src: Path,
    pairs: list[tuple[Path, Path]],
    stamps: dict[Path, tuple[int, int] | None],
    source: str,
    where: str,
) -> Issue | None:
    """Delete a moved original once its checked copy is in place: every file still as it
    was when the copy began (looked at again just before it goes), then the emptied folders.
    What changed, or can't go, stays as it is (never chmod-ed): ORIGINAL_KEPT."""
    is_dir = src.is_dir()
    left, changed = 0, []
    for s, r in pairs:
        if _stamp(s) != stamps[s]:  # written to after its copy was checked: its change stays
            changed.append(r.as_posix())
            continue
        try:
            _delete_original(s)
        except OSError:
            left += 1
    if is_dir:
        for d, _, _ in os.walk(src, topdown=False):
            with contextlib.suppress(OSError):
                os.rmdir(d)
    if not (src.exists() or src.is_symlink()):
        return None
    if changed:
        named = ", ".join(changed[:3]) + (f" and {len(changed) - 3} more" if changed[3:] else "")
        message = f"{source} is copied in, but {named if is_dir else 'it'} changed after " + (
            "it was copied, so it stays" if len(changed) == 1 else "they were copied, so they stay"
        )
        if left:
            message += f"; {left} other file(s) could not be deleted (in use, or read-only)"
        hint = (
            f"The original is still at {_shown(src)}, with the change; the copy in {where} is "
            "as it was before. Copy the original in again with --if-exists overwrite to bring "
            "the change in, then delete it."
        )
    else:
        what = (
            (f"{left} of its {len(pairs)} files" if left else "its emptied folders")
            if is_dir
            else "the original"
        )
        message = f"{source} is copied in, but {what} could not be deleted (in use, or read-only)"
        hint = (
            f"The original is still at {_shown(src)}. The copy in {where} is complete and "
            "verified; delete the original yourself once it is free."
        )
    return Issue("ORIGINAL_KEPT", message, hint, ErrorCategory.CONFLICT)


def _asks(count: int, warn_bytes: int, confirm: bool) -> bool:
    """Whether copying `count` bytes asks first: above `warn_bytes`, unless confirmed, and
    only in a terminal (a script, CI or a notebook is never asked, so it never hangs)."""
    return not confirm and count > warn_bytes and projects.interactive()


def _ask_first(what: str, child: bool) -> None:
    """Ask before a large copy, once every check has passed and before its first byte. A
    child call (a run staging its input) has no --confirm of its own to name."""
    if projects.ask(f"{what}? [y/N] ").strip().lower() not in ("y", "yes"):
        raise _err(
            ErrorCategory.PERMISSION,
            "COPY_NOT_CONFIRMED",
            "the copy was not confirmed",
            "Nothing was copied. "
            + (
                "Copy it in first with debox storage copy-in SCOPE PATH --confirm, then read "
                "it from the scope."
                if child
                else "Re-run with --confirm (confirm=True), or --dry-run to see the size first."
            ),
        )


def _same_disk(src: Path, dest: Path) -> bool:
    """Whether a rename can take `src` to `dest`: both on one disk (`dest`'s nearest
    existing folder decides, as `dest` itself may not exist yet)."""
    there = dest
    while not there.exists():
        there = there.parent
    return os.stat(src).st_dev == os.stat(there).st_dev


@dataclass(frozen=True)
class Copied:
    """What copy_in did: its report; ORIGINAL_KEPT when a moved original (or part of it)
    could not go, which makes the run PARTIAL; and warnings about a copy that is in place."""

    report: dict[str, Any]
    kept: Issue | None = None
    warnings: tuple[Issue, ...] = ()


def copy_in(
    cat: Cat,
    tenant: TenantContext,
    files: Path,
    scope: str,
    source: str,
    path: str | None,
    allow: str | None,
    *,
    caller: str | None,
    max_bytes: int,
    warn_bytes: int,
    if_exists: IfExists = "fail",
    mode: Literal["copy", "move"] = "copy",
    confirm: bool = False,
    dry_run: bool = False,
) -> Copied:
    """Copy `source` into `scope` at `path`, or move it (`mode="move"`): a rename on one
    disk, else a copy whose hash is checked before the original is deleted. A copy above
    `warn_bytes` asks first in a terminal (unless `confirm`); `dry_run` checks everything
    and reports the size."""
    src, level, area = _source(cat, tenant, files, source)
    move = mode == "move"
    renamable = False
    dirs: list[Path] = []  # a move's folders: empty ones are kept
    if move:
        _check_move(get(cat, scope), src, source, area, if_exists)
        pairs, dirs, renamable = _move_listing(src, source)
    rel = path or src.name
    dest, name = gate(cat, tenant, files, scope, rel, caller, temp_ok=True)
    root = root_of(tenant, files, get(cat, scope))  # a temp scope's folder is under temp/
    base = folder(root, scope)
    if dest == base:
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            f"{rel!r} is the scope folder itself",
            "Pass --path with a name inside the scope, e.g. inputs/data.",
        )
    override = check_classification(cat, name, level, allow)
    exists = dest.exists() or dest.is_symlink()
    if exists:
        _check_existing(dest, src, f"{rel} already exists in {scope}", if_exists)
    skipped = 0
    if not move:
        pairs, skipped = _pairs(src)
    cache: dict = {}
    for s, _ in pairs:  # each file's real path, by identity, not only the folder's
        _where(tenant, s, str(s), area, cache)
    kept: list[str] = []  # files in the scope that `skip` left as they were
    if exists and if_exists == "skip":
        pairs, kept = _without_existing(pairs, src, dest, base)
    if exists and src.is_dir():  # a merge: refused here, before anyone is asked
        seen: set[Path] = set()
        for _, r in pairs:
            _check_target(dest, r, seen)
    report: dict[str, Any] = {
        "from": source,
        "to": str(dest),
        "path": dest.relative_to(base).as_posix(),
        "files": len(pairs),
        "bytes": _total(pairs),
        "classification": level,
        "mode": mode,
    }
    if kept:
        report["skipped"] = kept
    if skipped:
        report["skipped_links"] = skipped
    if override:
        report["classification_override"] = override
    total = report["bytes"]
    if dry_run:  # what the run would do, after the same checks: nothing is asked or done
        copies = bool(pairs) and not (move and renamable and _same_disk(src, dest))
        if copies and total > max_bytes:
            raise _too_large(source, total, max_bytes)
        asks = copies and _asks(total, warn_bytes, confirm)
        return Copied({**report, "dry_run": True, "size": human_size(total), "would_prompt": asks})
    if exists and if_exists == "skip" and not pairs:
        return Copied(report)  # every file is there already, and stays
    if move and renamable and _renamed(root, src, dest):
        return Copied(report, warnings=_write_bits_cleared(dest, f"{scope}:{report['path']}"))
    if total > max_bytes:
        raise _too_large(source, total, max_bytes)
    if _asks(total, warn_bytes, confirm):
        verb = "Move" if move else "Copy"
        what = f"{verb} {human_size(total)} from {source} into {scope}:{report['path']}"
        _ask_first(what, child=caller is not None)
    progress = Progress(total) if total > warn_bytes / 8 else None
    copier = _Copier(source, max_bytes, hashing=move, progress=progress)
    stamps = {s: _stamp(s) for s, _ in pairs} if move else {}
    if not src.is_dir():

        def write(tmp: Path) -> None:
            copier(src, tmp)
            if move:
                _check_copy(tmp, copier.digests[src], src, stamps[src], source)

        if write_atomic(root, dest, if_exists, write) == "skipped":  # it appeared meanwhile
            report.update(files=0, bytes=0, skipped=[report["path"]])
            return Copied(report)  # nothing was copied: the original stays, whatever the mode
    else:

        def check(staged: Path) -> None:
            if not move:
                return
            for s, r in pairs:
                _check_copy(staged / r, copier.digests[s], s, stamps[s], str(s))
            now, now_dirs, _ = _move_listing(src, source)
            if [r for _, r in now] != [r for _, r in pairs] or now_dirs != dirs:
                raise _changed(source, folder=True)  # a file or folder came or went meanwhile

        _copy_folder(tenant, root, pairs, dest, exists, copier, check, dirs)
    if progress is not None:
        progress.finish()
    report["bytes"] = copier.copied
    if not move:
        return Copied(report)
    if not src.is_dir():
        report["sha256"] = copier.digests[src]
    kept_issue = _delete_moved(src, pairs, stamps, source, f"{scope}:{report['path']}")
    if kept_issue is not None:
        report["original_kept"] = _shown(src)
    return Copied(report, kept_issue)
