"""Reading across scopes: search (names and text; copy_in is in `copying`). Reading is
allowed everywhere, lakes and module scopes included; links are never followed out."""

from __future__ import annotations

import fnmatch
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from debox.core.ages import parse_age
from debox.core.errors import ErrorCategory
from debox.core.tenant import TenantContext, case_insensitive
from debox.storage.scopes import (
    ENV_KINDS,
    Cat,
    _err,
    deepest_scope,
    folder,
    get,
    resolve,
)

TEXT_SEARCH_MAX_BYTES = 10 * 2**20  # text search skips bigger files
SEARCH_LINES_PER_FILE = 5
LINE_CHARS = 200
SKIP_DIRS = frozenset({".git", ".venv", "node_modules", "__pycache__"})  # rebuildable or git's
WORK_PREFIX = ".debox-"  # copy_in's staging folder when temp/ is on another disk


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
