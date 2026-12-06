"""Reading across scopes: search (names and text) and copy_in (ported from main). Reading is
allowed everywhere, lakes and module scopes included; links are never followed out."""

from __future__ import annotations

import fnmatch
import os
import re
import shutil
from pathlib import Path
from typing import Any

from debox.core.errors import ErrorCategory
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


def _grep(path: Path, needle: str) -> list[tuple[int, str]]:
    data = path.read_bytes()
    if b"\0" in data[:8192]:  # binary
        return []
    out = []
    for i, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
        if needle in line.lower():
            out.append((i, line.strip()[:LINE_CHARS]))
            if len(out) == SEARCH_LINES_PER_FILE:
                break
    return out


def search(
    cat: Cat,
    tenant: TenantContext,
    files: Path,
    scope: str | None,
    name: str | None,
    text: str | None,
    limit: int,
) -> dict[str, Any]:
    if limit < 1:
        raise _err(
            ErrorCategory.INVALID_INPUT, "INVALID_PARAMS", "limit must be 1 or more", "e.g. 200"
        )
    if scope:
        get(cat, scope)
        root, _ = resolve(tenant, files, scope, "")
    else:
        root = files
    real_root = os.path.normcase(os.path.realpath(root))
    lower = case_insensitive(files)
    needle = text.lower() if text else None
    matches: list[dict[str, Any]] = []
    skipped_large, truncated = 0, False
    for p in _walk(root):
        if p.is_symlink() and (not _inside(real_root, p) or p.is_dir()):
            continue
        if name and not _name_match(p.name, name):
            continue
        rel = p.relative_to(files).as_posix()
        owner = deepest_scope(cat, rel.lower() if lower else rel)
        if owner is None:  # loose files in files/ itself
            continue
        hit = {"scope": owner, "path": rel[len(owner) + 1 :]}
        size = p.stat().st_size
        if needle is None:
            matches.append({**hit, "bytes": size})
        elif size > TEXT_SEARCH_MAX_BYTES:
            skipped_large += 1
        else:
            matches += [{**hit, "line": n, "text": t} for n, t in _grep(p, needle)]
        if len(matches) > limit:
            matches, truncated = matches[:limit], True
            break
    report: dict[str, Any] = {"matches": matches, "truncated": truncated}
    if skipped_large:
        report["skipped_large"] = skipped_large
        report["note"] = f"files over {TEXT_SEARCH_MAX_BYTES} bytes are not text-searched"
    return report


# -- copy_in --------------------------------------------------------------------------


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
        real_files = os.path.normcase(os.path.realpath(files))
        name = None
        if _inside(real_files, path):
            name = Path(os.path.relpath(os.path.realpath(path), real_files)).as_posix()
            name = name.lower() if case_insensitive(files) else name
    if not path.exists():
        raise _err(
            ErrorCategory.NOT_FOUND,
            "FILE_NOT_FOUND",
            f"no file or folder {source}",
            "Give an outside file or folder path, or SCOPE:PATH for a file in a scope "
            "(e.g. raw:2026/a.csv).",
        )
    if name is None or name == ".":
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
    root = os.path.normcase(os.path.realpath(src))
    pairs, skipped = [], 0
    for p in _walk(src):
        if p.is_symlink() and (p.is_dir() or not _inside(root, p)):
            skipped += 1
        elif p.is_file():
            pairs.append((p, dest / p.relative_to(src)))
    return pairs, skipped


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
        raise _err(
            ErrorCategory.CONFLICT,
            "FILE_EXISTS",
            f"{rel} already exists in {scope}",
            f"Pass --path (path=) with a free name, e.g. {free[0]}.",
        )
    pairs, skipped = _pairs(src, dest)
    total = sum(s.stat().st_size for s, _ in pairs)
    if total > max_bytes:
        raise _err(
            ErrorCategory.RESOURCE,
            "COPY_TOO_LARGE",
            f"{source} holds {total} bytes, over the {max_bytes}-byte limit",
            "Copy a smaller folder, or raise StorageConfig max_unpack_bytes "
            "(debox.session(storage=StorageConfig(max_unpack_bytes=N))).",
        )
    made = _mkdirs(files, dest) if src.is_dir() else []
    try:
        for s, t in pairs:
            write_atomic(files, t, False, lambda tmp, s=s: shutil.copyfile(s, tmp))
    except BaseException:
        if made:  # the folder is new: nothing of the user's is in it
            shutil.rmtree(made[0], ignore_errors=True)
        raise
    report: dict[str, Any] = {
        "from": source,
        "to": str(dest),
        "path": dest.relative_to(folder(files, scope)).as_posix(),
        "files": len(pairs),
        "bytes": total,
        "classification": level,
    }
    if skipped:
        report["skipped_links"] = skipped
    if override:
        report["classification_override"] = override
    return report
