"""Scopes: named folders under the tenant's `files/`, one row each in `scopes` (ported from
main's storage/scope.py). Every function takes the open catalog and the `files/` root."""

from __future__ import annotations

import difflib
import os
import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.names import is_reserved
from debox.storage.catalog import StorageCatalog
from debox.storage.configs import LAKE_TOML, SURROGATE, LakeConfig, ProjectConfig, lake_toml

SEGMENT = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,99}$")
SEGMENT_RULE = "^[a-z0-9][a-z0-9_.-]{0,99}$"
MAX_DEPTH = 8
SEALED_KINDS = ("project", "lake")  # hold plain folders only: no child scopes
ALIAS = re.compile(r"^[a-z0-9][a-z0-9_-]{0,99}$")
RESERVED_ALIASES = frozenset(
    {"main", "memory", "temp", "scratch", "system", "information_schema", "pg_catalog"}
)  # DuckDB schema names a lake alias would shadow
LAKE_OWNER = "dataset"
OS_LITTER = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})  # written by file browsers
LIST_COLS = "name, kind, status, classification, alias, owner, purpose, updated_at"
Cat = StorageCatalog


def _err(category: ErrorCategory, code: str, message: str, hint: str) -> DeboxError:
    return DeboxError(category, code, message, hint)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# -- names ----------------------------------------------------------------------------


def _slug(segment: str) -> str:
    s = re.sub(r"[^a-z0-9_.-]", "", re.sub(r"\s+", "-", segment.strip().lower()))
    s = s.lstrip("_.-")[:100]
    return s + "-1" if s and is_reserved(s) else s


def check_scope(name: str) -> str:
    parts = name.split("/")
    bad = [p for p in parts if not SEGMENT.fullmatch(p) or is_reserved(p)]
    if bad or len(parts) > MAX_DEPTH:
        fix = "/".join(s for s in map(_slug, parts) if s).split("/")[:MAX_DEPTH]
        if not bad:
            why = f"{len(parts)} segments deep"
        elif is_reserved(bad[0]):
            why = f"segment {bad[0]!r} is a Windows reserved name"
        else:
            why = f"segment {bad[0]!r} breaks the rule"
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "INVALID_NAME",
            f"scope name {name!r} is not allowed: {why}",
            f"Scope names are up to {MAX_DEPTH} '/'-separated segments matching {SEGMENT_RULE}, "
            "and no Windows reserved names (con, nul, aux, com1...)"
            + (f"; try {'/'.join(fix)!r}" if any(fix) else "")
            + ".",
        )
    return name


def _check_text(value: str | None, field: str) -> None:
    if value and SURROGATE.search(value):
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            f"`{field}` is not valid Unicode (it has a lone surrogate)",
            f"Fix the text of `{field}`.",
        )


def _free(base: str, taken: Callable[[str], bool], n: int = 3) -> list[str]:
    """Up to n free names `base-2`, `base-3`, ..."""
    out: list[str] = []
    i = 2
    while len(out) < n and i < 1000:
        if not taken(cand := f"{base}-{i}"):
            out.append(cand)
        i += 1
    return out


# -- rows and folders -----------------------------------------------------------------


def folder(files: Path, name: str) -> Path:
    return files.joinpath(*name.split("/"))


def _subtree(cat: Cat, name: str) -> list[dict[str, Any]]:
    return cat.rows(
        "SELECT * FROM scopes WHERE name = ? OR substr(name, 1, ?) = ? ORDER BY name",
        (name, len(name) + 1, name + "/"),
    )


def get(cat: Cat, name: str) -> dict[str, Any]:
    row = cat.one("SELECT * FROM scopes WHERE name = ?", (name,))
    if row is None:
        names = [r["name"] for r in cat.rows("SELECT name FROM scopes ORDER BY name")]
        near = difflib.get_close_matches(name, names, n=1)
        raise _err(
            ErrorCategory.NOT_FOUND,
            "SCOPE_NOT_FOUND",
            f"no scope {name!r}",
            (f"Did you mean `{near[0]}`? " if near else "")
            + ("Run: debox storage list" if names else f"Run: debox storage create {name}"),
        )
    return row


def _exists(cat: Cat, files: Path, name: str) -> bool:
    return (
        bool(cat.one("SELECT 1 FROM scopes WHERE name = ?", (name,)))
        or folder(files, name).exists()
    )


def _sealed_ancestor(cat: Cat, name: str) -> None:
    parts = name.split("/")
    for depth in range(1, len(parts)):
        row = cat.one("SELECT kind FROM scopes WHERE name = ?", ("/".join(parts[:depth]),))
        if row and row["kind"] in SEALED_KINDS:
            sealed = "/".join(parts[:depth])
            raise _err(
                ErrorCategory.INVALID_INPUT,
                "INSIDE_PROJECT",
                f"{sealed} is a {row['kind']}; it holds plain folders, not scopes",
                f"Pick a place outside {sealed}, or use a plain folder inside it.",
            )


def _check_inside(files: Path, path: Path) -> None:
    """Refuse a path whose existing part resolves outside files/ (a linked folder)."""
    cur = path
    while not cur.exists() and cur != files:
        cur = cur.parent
    root = os.path.normcase(os.path.realpath(files))
    real = os.path.normcase(os.path.realpath(cur))
    if real != root and not real.startswith(root + os.sep):
        raise _err(
            ErrorCategory.PERMISSION,
            "PATH_OUTSIDE_SCOPE",
            f"{path.name} resolves outside the tenant's files folder",
            "Remove the link in the files folder, then retry.",
        )


def _mkdirs(files: Path, path: Path) -> list[Path]:
    """Make path and its missing parents at 0700; returns what it made, outermost first."""
    _check_inside(files, path)
    rel = path.relative_to(files)
    chain = [*(files / p for p in reversed(rel.parents) if p != Path(".")), path]
    made = [p for p in chain if not p.exists()]
    for p in made:
        p.mkdir(mode=0o700)
        p.chmod(0o700)  # mkdir's mode is masked by umask
    return made


def _missing_parents(cat: Cat, name: str) -> list[str]:
    parts = name.split("/")
    parents = ["/".join(parts[:depth]) for depth in range(1, len(parts))]
    return [p for p in parents if not cat.one("SELECT 1 FROM scopes WHERE name = ?", (p,))]


def _insert_parents(cat: Cat, name: str, now: str) -> list[str]:
    """Parents exist as scopes too, so listing finds them (main's rule). Returns the new ones."""
    made = _missing_parents(cat, name)
    for parent in made:
        cat.execute(
            "INSERT INTO scopes (id, name, kind, created_at, updated_at) "
            "VALUES (?, ?, 'folder', ?, ?)",
            (new_id(), parent, now, now),
        )
    return made


def _undo_dirs(made: list[Path]) -> None:
    """Remove folders this call made, innermost first; ones that gained content stay."""
    for p in reversed(made):
        try:
            p.rmdir()
        except OSError:
            break


def describe(files: Path, row: Mapping[str, Any]) -> dict[str, Any]:
    return {**row, "path": str(folder(files, row["name"]))}


# -- lakes ----------------------------------------------------------------------------


def default_alias(name: str) -> str:
    """The last segment, dots made underscores: `work/2026.q3` -> `2026_q3`."""
    return name.rsplit("/", 1)[-1].replace(".", "_")


def _check_alias(cat: Cat, alias: str, scope: str) -> str:
    if not ALIAS.fullmatch(alias) or alias in RESERVED_ALIASES:
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "INVALID_ALIAS",
            f"lake alias {alias!r} is not allowed",
            f"Aliases match {ALIAS.pattern} (no dots) and are not DuckDB names "
            f"({', '.join(sorted(RESERVED_ALIASES))}); pass --alias NAME.",
        )
    other = cat.one("SELECT name FROM scopes WHERE alias = ? AND name != ?", (alias, scope))
    if other:
        free = _free(alias, lambda a: bool(cat.one("SELECT 1 FROM scopes WHERE alias = ?", (a,))))
        raise _err(
            ErrorCategory.CONFLICT,
            "ALIAS_TAKEN",
            f"lake {other['name']} already uses the alias {alias!r}",
            f"Pass --alias with a free name: {', '.join(free)}.",
        )
    return alias


def _write_lake_toml(files: Path, row: Mapping[str, Any]) -> None:
    root = folder(files, row["name"])
    tmp = root / (LAKE_TOML + ".tmp")
    tmp.write_text(lake_toml(row), encoding="utf-8")
    os.replace(tmp, root / LAKE_TOML)


# -- operations -----------------------------------------------------------------------


def create(
    cat: Cat,
    files: Path,
    name: str,
    kind: str = "folder",
    lake: LakeConfig | Mapping[str, Any] | None = None,
    project: ProjectConfig | Mapping[str, Any] | None = None,
    purpose: str | None = None,
    classification: str | None = None,
    alias: str | None = None,
) -> dict[str, Any]:
    check_scope(name)
    wrong = [
        n
        for n, v, k in (
            ("alias", alias, "lake"),
            ("lake", lake, "lake"),
            ("project", project, "project"),
        )
        if v is not None and kind != k
    ]
    if wrong:
        k = "project" if wrong[0] == "project" else "lake"
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            f"`{wrong[0]}` is only for a {k}, not a {kind}",
            f"Add --kind {k}, or drop `{wrong[0]}`.",
        )
    cfg: LakeConfig | ProjectConfig | None = None
    if kind == "lake":
        cfg = lake if isinstance(lake, LakeConfig) else LakeConfig.from_dict(lake or {})
        alias = alias or cfg.alias or default_alias(name)
    elif kind == "project":
        cfg = (
            project
            if isinstance(project, ProjectConfig)
            else ProjectConfig.from_dict(project or {})
        )
    purpose = purpose or (cfg.purpose if cfg else None)
    classification = classification or (cfg.classification if cfg else None)
    _check_text(purpose, "purpose")
    root = folder(files, name)
    with cat.transaction():
        if cat.one("SELECT 1 FROM scopes WHERE name = ?", (name,)):
            raise _err(
                ErrorCategory.CONFLICT,
                "SCOPE_EXISTS",
                f"scope {name!r} already exists",
                f"Run: debox storage show {name}, or pick a free name: "
                + ", ".join(_free(name, lambda n: _exists(cat, files, n))),
            )
        _sealed_ancestor(cat, name)
        if kind == "lake":
            _check_alias(cat, alias, name)
            if root.is_dir() and any(p.name not in OS_LITTER for p in root.iterdir()):
                raise _err(
                    ErrorCategory.CONFLICT,
                    "LAKE_FOLDER_NOT_EMPTY",
                    f"{name} already holds files; a lake holds only tables",
                    "Create the lake elsewhere and write the data in with dataset operations.",
                )
        now = _now()
        _insert_parents(cat, name, now)
        cat.execute(
            "INSERT INTO scopes (id, name, kind, alias, classification, purpose, owner, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                new_id(),
                name,
                kind,
                alias if kind == "lake" else None,
                classification,
                purpose,
                LAKE_OWNER if kind == "lake" else None,
                now,
                now,
            ),
        )
        row = get(cat, name)
        adopted = root.is_dir()
        made = _mkdirs(files, root)
        try:
            root.chmod(0o700)
            if kind == "lake":
                _write_lake_toml(files, row)
        except BaseException:
            (root / (LAKE_TOML + ".tmp")).unlink(missing_ok=True)
            _undo_dirs(made)
            raise
    if adopted:
        note = "the folder already existed; its existing files now belong to this scope"
        return {**describe(files, row), "adopted": True, "note": note}
    return describe(files, row)


def show(cat: Cat, files: Path, name: str) -> dict[str, Any]:
    row = get(cat, name)
    children = [r["name"] for r in _subtree(cat, name) if r["name"] != name]
    return {**describe(files, row), "children": children}


def list_scopes(
    cat: Cat,
    kind: str | None = None,
    status: str | None = None,
    under: str | None = None,
) -> list[dict[str, Any]]:
    where, args = [], []
    for col, value in (("kind", kind), ("status", status)):
        if value is not None:
            where.append(f"{col} = ?")
            args.append(value)
    if under:
        under = under.rstrip("/")
        get(cat, under)
        where.append("(name = ? OR substr(name, 1, ?) = ?)")
        args += [under, len(under) + 1, under + "/"]
    sql = f"SELECT {LIST_COLS} FROM scopes"
    return cat.rows(
        sql + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY name", args
    )


def mark(
    cat: Cat,
    files: Path,
    name: str,
    changes: Mapping[str, Any],
) -> dict[str, Any]:
    _check_text(changes.get("purpose"), "purpose")
    with cat.transaction():
        row = get(cat, name)
        if "alias" in changes:
            if row["kind"] != "lake":
                raise _err(
                    ErrorCategory.INVALID_INPUT,
                    "NOT_A_LAKE",
                    f"{name} is a {row['kind']}; only lakes have an alias",
                    "Drop --alias.",
                )
            _check_alias(cat, changes["alias"], name)
        sets = ", ".join(f"{k} = ?" for k in changes)
        cat.execute(
            f"UPDATE scopes SET {sets}, updated_at = ? WHERE name = ?",
            (*changes.values(), _now(), name),
        )
        row = get(cat, name)
        if row["kind"] == "lake":
            _write_lake_toml(files, row)
    return describe(files, row)


def relocate(
    cat: Cat,
    files: Path,
    name: str,
    new: str,
    *,
    dry_run: bool = False,
    under: str | None = None,
) -> dict[str, Any]:
    """Move a scope and its children to `new`: rows and folder together, or neither.
    `under` is set for `move` (hints and the did-you-mean note), None for `rename`."""
    check_scope(new)
    row = get(cat, name)
    if new == name or new.startswith(name + "/"):
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            f"{name} cannot move to itself or inside itself",
            "Pick a place outside the scope.",
        )
    moving = _subtree(cat, name)
    pairs = [(r["name"], new + r["name"][len(name) :]) for r in moving]
    deepest = max((to for _, to in pairs), key=lambda n: n.count("/"))
    if deepest.count("/") >= MAX_DEPTH:
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "INVALID_NAME",
            f"{deepest!r} would be {deepest.count('/') + 1} segments deep",
            f"Scope names are at most {MAX_DEPTH} deep; pick a shallower place.",
        )
    owned = [r for r in moving if r["owner"] and r["kind"] != "lake"]
    if owned:
        raise _err(
            ErrorCategory.PERMISSION,
            "SCOPE_OWNED",
            f"{owned[0]['name']} belongs to the {owned[0]['owner']} module",
            "Module scopes are managed by their module; leave them where they are.",
        )
    _sealed_ancestor(cat, new)
    if _exists(cat, files, new):
        free = [f.rpartition("/")[2] for f in _free(new, lambda n: _exists(cat, files, n))]
        hint = f"Free names: {', '.join(free)}. Run: debox storage rename {name} {free[0]}"
        if under is not None:
            renamed = f"{name.rpartition('/')[0]}/{free[0]}".lstrip("/")
            hint += f", then: debox storage move {renamed} --under {under}"
        raise _err(ErrorCategory.CONFLICT, "SCOPE_EXISTS", f"{new!r} already exists", hint)
    creates = _missing_parents(cat, new)
    report: dict[str, Any] = {
        "from": name,
        "to": new,
        "count": len(pairs),
        "creates": creates,
        "moves": [{"from": a, "to": b} for a, b in pairs],
    }
    notes = []
    if under and under in creates:
        names = [r["name"] for r in cat.rows("SELECT name FROM scopes ORDER BY name")]
        near = difflib.get_close_matches(under, names, n=1)
        notes.append(
            f"{under} did not exist and is created"
            + (f"; Did you mean `{near[0]}`?" if near else "")
        )
    if row["kind"] == "lake":
        notes.append(
            f"the lake keeps its alias {row['alias']!r}; change it with: "
            f"debox storage mark {new} --alias NAME"
        )
    if notes:
        report["note"] = "; ".join(notes)
    if dry_run:
        return {**report, "dry_run": True}
    src, dst = folder(files, name), folder(files, new)
    _check_inside(files, src)
    moved = False
    made: list[Path] = []
    try:
        with cat.transaction():
            now = _now()
            _insert_parents(cat, new, now)
            cat.execute(
                "UPDATE scopes SET name = ? || substr(name, ?), updated_at = ? "
                "WHERE name = ? OR substr(name, 1, ?) = ?",
                (new, len(name) + 1, now, name, len(name) + 1, name + "/"),
            )
            made = _mkdirs(files, dst.parent)
            if src.exists():
                try:
                    os.rename(src, dst)
                except OSError as exc:
                    raise _err(
                        ErrorCategory.RESOURCE,
                        "SCOPE_MOVE_FAILED",
                        f"could not move {name} ({type(exc).__name__})",
                        "Close files open in it (editors, notebooks), then retry.",
                    ) from exc
                moved = True
            else:
                made += _mkdirs(files, dst)
    except BaseException:
        if moved:
            os.rename(dst, src)
        _undo_dirs(made)
        raise
    return {**report, "path": str(dst)}
