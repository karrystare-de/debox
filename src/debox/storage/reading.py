"""Reading across scopes: search (names and text) and copy_in (ported from main). Reading is
allowed everywhere, lakes and module scopes included; links are never followed out."""

from __future__ import annotations

import fnmatch
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from debox.core.ages import parse_age
from debox.core.classification import strictest
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.locks import try_lock
from debox.core.paths import locate
from debox.core.tenant import TenantContext, case_insensitive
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
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "NOT_A_FILE",
            f"{source} is not a regular file or folder (a pipe or device?)",
            "Copy a regular file or a folder.",
        )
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
            target = dest / rel
            if target.is_dir() or target.is_symlink():
                raise _err(
                    ErrorCategory.CONFLICT,
                    "FILE_EXISTS",
                    f"{rel.as_posix()} is a folder or link in {dest.name}",
                    "Move it away, or copy to another --path.",
                )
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


def _stage(pairs: list[tuple[Path, Path]], staged: Path, copy: Any, copied: Any) -> None:
    """Copy every file under `staged`, which must exist throughout (it is never created
    again here), then check that it holds exactly what was copied."""
    try:
        for s, r in pairs:
            folder_ = staged
            for part in r.parent.parts:  # not parents=True: that would recreate staged
                folder_ = folder_ / part
                folder_.mkdir(mode=0o700, exist_ok=True)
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


def _check_existing(dest: Path, src: Path, said: str, if_exists: str) -> None:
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
    if_exists: str = "fail",
) -> dict[str, Any]:
    src, level, area = _source(cat, tenant, files, source)
    rel = path or src.name
    dest, name = gate(cat, tenant, files, scope, rel, caller, temp_ok=True)
    root = root_of(tenant, files, get(cat, scope))  # a temp scope's folder is under temp/
    if dest == folder(root, scope):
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
    pairs, skipped = _pairs(src)
    cache: dict = {}
    for s, _ in pairs:  # each file's real path, by identity, not only the folder's
        _where(tenant, s, str(s), area, cache)
    kept: list[str] = []  # files in the scope that `skip` left as they were
    if exists and if_exists == "skip":
        pairs, kept = _without_existing(pairs, src, dest, folder(root, scope))
    total = _total(pairs)
    if total > max_bytes:
        raise _too_large(source, total, max_bytes)
    budget = [max_bytes]

    def copy(s: Path, tmp: Path) -> None:  # counts what is read: files may grow meanwhile
        with open(s, "rb") as fi, open(tmp, "wb") as fo:
            while chunk := fi.read(1 << 20):
                budget[0] -= len(chunk)
                if budget[0] < 0:
                    raise _too_large(source, None, max_bytes)
                fo.write(chunk)

    if not src.is_dir():
        if pairs:  # else `skip` keeps the file there
            write_atomic(root, dest, if_exists, lambda tmp: copy(src, tmp))
    elif pairs or not exists:  # else `skip` keeps every file there
        made = _mkdirs(root, dest.parent)
        work = _work_dir(tenant, dest.parent)
        staged, backup = work / "s", work / "b"
        lock = try_lock(work / "lock")  # held while the copy runs: gc leaves the folder
        keep = False
        try:
            staged.mkdir(mode=0o700)
            _stage(pairs, staged, copy, lambda: max_bytes - budget[0])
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
    report: dict[str, Any] = {
        "from": source,
        "to": str(dest),
        "path": dest.relative_to(folder(root, scope)).as_posix(),
        "files": len(pairs),
        "bytes": max_bytes - budget[0],
        "classification": level,
    }
    if kept:
        report["skipped"] = kept
    if skipped:
        report["skipped_links"] = skipped
    if override:
        report["classification_override"] = override
    return report
