"""Reading across scopes: search (names and text) and copy_in (ported from main). Reading is
allowed everywhere, lakes and module scopes included; links are never followed out."""

from __future__ import annotations

import fnmatch
import os
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from debox.core.errors import DeboxError, ErrorCategory
from debox.core.tenant import TenantContext, case_insensitive, path_in_other_tenant
from debox.storage.scopes import (
    LEVELS,
    Cat,
    _err,
    _free,
    _mkdirs,
    check_classification,
    deepest_scope,
    folder,
    gate,
    get,
    parse_age,
    resolve,
    scope_level,
    write_atomic,
)

TEXT_SEARCH_MAX_BYTES = 10 * 2**20  # text search skips bigger files
SEARCH_LINES_PER_FILE = 5
LINE_CHARS = 200
SKIP_DIRS = frozenset({".git", ".venv", "node_modules", "__pycache__"})  # rebuildable or git's
SCOPE_SOURCE = re.compile(r"^([a-z0-9][a-z0-9_./-]*):(.*)$")
DRIVE = re.compile(r"^[A-Za-z]:[\\/]")


def _inside(root: str, path: Path) -> bool:
    real = os.path.normcase(os.path.realpath(path))
    return real == root or real.startswith(root + os.sep)


def _name_match(name: str, pattern: str) -> bool:
    name, pattern = name.lower(), pattern.lower()
    return fnmatch.fnmatch(name, pattern) if any(c in pattern for c in "*?[") else pattern in name


def _walk(root: Path):
    """Files under root (sorted, SKIP_DIRS pruned), with the links among them; links to
    folders are listed, not entered."""
    for d, dirs, fs in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS)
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
    real_root = os.path.normcase(os.path.realpath(root))
    lower = case_insensitive(files)
    needle = text.lower() if text else None
    matches: list[dict[str, Any]] = []
    skipped = {"skipped_large": 0, "skipped_binary": 0}
    truncated = False
    for p in _walk(root):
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


def _check_not_state(tenant: TenantContext, files: Path, path: Path, source: str) -> None:
    """Refuse DEBOX_HOME itself, anything holding it, and anything in it but this tenant's
    files/ (other tenants, catalogs, temp and the trash)."""
    home, real = _real(tenant.root.parent.parent), _real(path)
    if _inside(_real(files), path):
        return
    if _inside(home, path) or home.startswith(real.rstrip(os.sep) + os.sep):
        raise _state_error(source)


def _source(cat: Cat, tenant: TenantContext, files: Path, source: str) -> tuple[Path, str]:
    """The source path and the level of its data: a scope's (`scope:path`, or an outside
    path that lands in files/), with every child scope it reaches; `internal` otherwise."""
    m = SCOPE_SOURCE.match(source)
    if m and not DRIVE.match(source) and cat.one("SELECT 1 FROM scopes WHERE name = ?", (m[1],)):
        path, name = resolve(tenant, files, m[1], m[2])
    else:
        path = Path(os.path.abspath(Path(source).expanduser()))
        if path_in_other_tenant(tenant.root.parent.parent, tenant, path):
            raise _err(
                ErrorCategory.PERMISSION,
                "OTHER_TENANT_PATH",
                f"{source} is in another tenant's folder",
                f"Open a session for that tenant; this one is {tenant.name!r}.",
            )
        _check_not_state(tenant, files, path, source)
        real_files = _real(files)
        name = None
        if _inside(real_files, path):  # this tenant's files: the scope's level applies
            name = Path(os.path.relpath(os.path.realpath(path), real_files)).as_posix()
            name = name.lower() if case_insensitive(files) else name
            if deepest_scope(cat, name) is None:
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
        return path, "internal"
    reached = [deepest_scope(cat, name)] + [
        r["name"]
        for r in cat.rows(
            "SELECT name FROM scopes WHERE substr(name, 1, ?) = ?", (len(name) + 1, name + "/")
        )
    ]
    levels = [scope_level(cat, s) for s in reached if s]
    return path, max(levels, key=LEVELS.index) if levels else "internal"


def _pairs(src: Path, dest: Path) -> tuple[list[tuple[Path, Path]], int]:
    """(source file, destination) pairs and how many links were skipped: links count only
    when they point at a file inside the source folder."""
    if not src.is_dir():
        return [(src, dest)], 0
    root = _real(src)
    pairs, skipped = [], 0
    for p in _walk(src):
        if p.is_symlink() and (p.is_dir() or not _inside(root, p)):
            skipped += 1
        elif p.is_file():
            pairs.append((p, dest / p.relative_to(src)))
    return pairs, skipped


def _total(pairs: list[tuple[Path, Path]]) -> int:
    return sum(s.stat().st_size for s, _ in pairs)


def _too_large(source: str, total: int | None, max_bytes: int) -> DeboxError:
    return _err(
        ErrorCategory.RESOURCE,
        "COPY_TOO_LARGE",
        f"{source} holds {'more than ' if total is None else ''}"
        f"{max_bytes if total is None else total} bytes, over the {max_bytes}-byte limit",
        "Copy a smaller folder, or raise StorageConfig max_unpack_bytes "
        "(debox.session(storage=StorageConfig(max_unpack_bytes=N))).",
    )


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
    overwrite: bool = False,
) -> dict[str, Any]:
    src, level = _source(cat, tenant, files, source)
    rel = path or src.name
    dest, name = gate(cat, tenant, files, scope, rel, caller)
    if dest == folder(files, scope):
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            f"{rel!r} is the scope folder itself",
            "Pass --path with a name inside the scope, e.g. inputs/data.",
        )
    override = check_classification(cat, name, level, allow)
    if dest.exists() or dest.is_symlink():
        free = _free(dest.name, lambda n: dest.with_name(n).exists())
        if not overwrite or dest.is_symlink() or dest.is_dir() != src.is_dir():
            raise _err(
                ErrorCategory.CONFLICT,
                "FILE_EXISTS",
                f"{rel} already exists in {scope}" + (" as a different kind" if overwrite else ""),
                ("" if overwrite else "Pass --overwrite (overwrite=True) to replace it, or ")
                + f"pass --path (path=) with a free name, e.g. {free[0]}.",
            )
    pairs, skipped = _pairs(src, dest)
    for s, _ in pairs:  # each file's real path, not only the folder's
        _check_not_state(tenant, files, s, str(s))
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

    made = _mkdirs(files, dest) if src.is_dir() else []
    copied = 0
    try:
        for s, t in pairs:
            write_atomic(files, t, overwrite, lambda tmp, s=s: copy(s, tmp))
            copied += 1
    except BaseException:
        if made:  # the folder is new: nothing of the user's is in it
            shutil.rmtree(made[0], ignore_errors=True)
        raise
    report: dict[str, Any] = {
        "from": source,
        "to": str(dest),
        "path": dest.relative_to(folder(files, scope)).as_posix(),
        "files": copied,
        "bytes": max_bytes - budget[0],
        "classification": level,
    }
    if skipped:
        report["skipped_links"] = skipped
    if override:
        report["classification_override"] = override
    return report
