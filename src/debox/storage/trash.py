"""Trash, restore and gc (ported from main's storage/scope.py). A trashed item is moved to
the tenant's `temp/trash/<id>/data` and recorded in the `trash` table; a whole scope also
takes its rows (and project state) with it, as a JSON snapshot restore puts back.
`origin.json` next to `data` says where it came from, so a stranded slot (no row) is
still findable; gc renames a slot to `<id>.deleting` before removing anything."""

from __future__ import annotations

import difflib
import errno
import json
import os
import posixpath
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from types import MappingProxyType
from typing import Any

from debox.core import jupyter
from debox.core.ages import parse_age
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.tenant import TenantContext, case_insensitive
from debox.storage import projects
from debox.storage.fsutil import remove_tree
from debox.storage.scopes import (
    ENV_KINDS,
    ENV_OWNER,
    LAKE_OWNER,
    LEVELS,
    Cat,
    _check_inside,
    _err,
    _exists,
    _free,
    _insert_parents,
    _mkdirs,
    _now,
    _outside,
    _owner_hint,
    _sealed_ancestor,
    _subtree,
    _undo_dirs,
    _write_lake_toml,
    busy_error,
    check_classification,
    check_env_managed,
    check_kind_allowed,
    check_not_owned,
    check_not_temp,
    check_reserved,
    check_scope,
    deepest_scope,
    folder,
    get,
    owned_by,
    owned_error,
    resolve,
    scope_level,
    temp_managed,
    try_lock,
)

SCOPE_COLS = "id, name, kind, status, alias, classification, purpose, owner, created_at, updated_at"
ORIGIN = "origin.json"
DELETING = ".deleting"


def trash_root(tenant: TenantContext) -> Path:
    return tenant.temp / "trash"


def _there(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _size(path: Path) -> int:
    if not _there(path):
        return 0
    if path.is_symlink() or not path.is_dir():
        return path.lstat().st_size
    return sum((Path(d) / f).lstat().st_size for d, _, fs in os.walk(path) for f in fs)


def _move(src: Path, dst: Path, label: str) -> None:
    try:
        os.rename(src, dst)
    except OSError as exc:
        if exc.errno == errno.EXDEV:
            raise _err(
                ErrorCategory.RESOURCE,
                "MOVE_ACROSS_DEVICES",
                f"{label} is on another disk than the tenant's trash",
                "The tenant's files/ and temp/ must be on one disk: move the folder (or "
                "mount) back onto it, or copy the data out by hand.",
            ) from exc
        raise busy_error(exc, label) or exc from exc


def _locate(tenant: TenantContext, files: Path, scope: str, rel: str) -> tuple[Path, str]:
    """`rel` in the scope without following its last part: a link is the link itself.
    The parent is resolved (and checked) as usual."""
    if Path(rel).is_absolute() or PureWindowsPath(rel).anchor:
        raise _outside(rel)
    norm = posixpath.normpath(rel.replace("\\", "/"))
    parent, _, last = norm.rpartition("/")
    if last in ("", ".", ".."):
        if norm == ".":
            return folder(files, scope), scope
        raise _outside(rel)
    ppath, pname = resolve(tenant, files, scope, parent)
    name = f"{pname}/{last}"
    return ppath / last, name.lower() if case_insensitive(files) else name


def _check_owner(cat: Cat, name: str, caller: str | None, action: str) -> None:
    """Paths inside an owned scope: only its owner; a lake's tables go through dataset."""
    row = owned_by(cat, name)
    if row is None or row["owner"] == caller:
        return
    if row["kind"] == "lake":
        raise owned_error(
            row,
            f"Tables are dropped with: debox dataset drop; to {action} the whole lake run: "
            f"debox storage {action} {row['name']}",
        )
    raise owned_error(row, _owner_hint(row["owner"]) + ".")


def _not_found(path: Path, rel: str) -> DeboxError:
    near = []
    with suppress(OSError):
        near = difflib.get_close_matches(path.name, [p.name for p in path.parent.iterdir()], n=1)
    return _err(
        ErrorCategory.NOT_FOUND,
        "FILE_NOT_FOUND",
        f"no {rel!r} in the scope",
        (f"Did you mean `{near[0]}`? " if near else "")
        + "List the scope's files with: debox storage search --scope SCOPE",
    )


def _invalid(message: str, hint: str) -> DeboxError:
    return _err(ErrorCategory.INVALID_INPUT, "INVALID_PARAMS", message, hint)


def _owned_whole(row: dict[str, Any]) -> DeboxError:
    return _err(
        ErrorCategory.PERMISSION,
        "SCOPE_OWNED",
        f"{row['name']} belongs to the {row['owner']} module",
        "Module scopes are managed by their module; trash files inside it with that "
        f"module's operations (debox {row['owner']} --help).",
    )


def _whole(
    cat: Cat, files: Path, scope: str, caller: str | None
) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    rows = _subtree(cat, scope)
    for r in rows[:1]:  # the scope asked for: its own ownership is the clearest answer
        if r["owner"] and r["kind"] not in ("lake", *ENV_KINDS):
            raise _owned_whole(r)
    for r in rows:
        if r["kind"] in ENV_KINDS:
            check_env_managed(cat, r["name"], "trashing", allowed=caller == ENV_OWNER)
    owned = [
        r
        for r in rows
        if r["owner"]
        and r["kind"] != "lake"
        and not (r["kind"] in ENV_KINDS and r["owner"] == caller)
    ]
    if owned:
        raise _err(
            ErrorCategory.PERMISSION,
            "SCOPE_OWNED",
            f"{owned[0]['name']} belongs to the {owned[0]['owner']} module",
            "Module scopes are managed by their module; trash files inside it with that "
            f"module's operations (debox {owned[0]['owner']} --help).",
        )
    src = folder(files, scope)
    _check_inside(files, src)
    names = [r["name"] for r in rows]
    states = cat.rows(
        f"SELECT * FROM project_state WHERE scope IN ({','.join('?' * len(names))})", names
    )
    snapshot = {
        "scopes": rows,
        "project_state": states,
        "had_folder": src.is_dir(),
        "levels": {r["name"]: scope_level(cat, r["name"]) for r in rows},
    }
    report: dict[str, Any] = {
        "kind": "scope",
        "path": None,
        "scopes": [{"name": r["name"], "kind": r["kind"]} for r in rows],
    }
    special = [f"{r['kind']} {r['name']}" for r in rows if r["kind"] in ("lake", "project")]
    if special:
        report["note"] = "this also trashes " + ", ".join(special)
    commits = {s["scope"]: s["scaffold_commit"] for s in states}
    for r in rows:
        if r["kind"] == "project":
            work, redo = projects.unsaved_work(folder(files, r["name"]), commits.get(r["name"]))
            for key, found in (("unsaved", work), ("rebuildable", redo)):
                if found:
                    report.setdefault(key, {})[r["name"]] = found
    redo = [f"{n}/{f}" for n, fs in report.get("rebuildable", {}).items() for f in fs]
    if redo:
        more = f" (+{len(redo) - 3} more)" if len(redo) > 3 else ""
        note = f"{len(redo)} rebuildable item(s) go too: {', '.join(redo[:3])}{more}"
        report["note"] = "; ".join(x for x in (report.get("note"), note) if x)
    return src, snapshot, report


def _notebooks(tenant: TenantContext, rows: list[dict[str, Any]]) -> list[tuple[str, dict]]:
    """Running notebook servers of the projects among `rows`."""
    return [
        (r["name"], info)
        for r in rows
        if r["kind"] == "project"
        for info in jupyter.servers(projects.notebook_runtime(tenant, r["id"]))
    ]


def trash(
    cat: Cat,
    tenant: TenantContext,
    files: Path,
    scope: str,
    rel: str | None,
    *,
    lake_table: bool = False,
    dry_run: bool = False,
    force: bool = False,
    caller: str | None = None,
) -> dict[str, Any]:
    check_not_temp(get(cat, scope), "trashing")
    snapshot = None
    if rel is None:
        if lake_table:
            raise _invalid("lake_table needs the table's path", "Pass path=TABLE.")
        src, snapshot, report = _whole(cat, files, scope, caller)
        level = max(snapshot["levels"].values(), key=LEVELS.index)  # strictest inside
        if report.get("unsaved") and not force and not dry_run:
            message, hint = projects.describe_work(report["unsaved"])
            raise _err(ErrorCategory.CONFLICT, "PROJECT_HAS_WORK", message, hint)
        running = _notebooks(tenant, snapshot["scopes"])
        if running and not dry_run:
            if not force:
                names = sorted({name for name, _ in running})
                raise _err(
                    ErrorCategory.CONFLICT,
                    "PROJECT_NOTEBOOK_RUNNING",
                    f"a notebook is running in {', '.join(names)}",
                    f"Stop it: debox storage notebook {names[0]} --stop (or pass --force, "
                    "which stops it first).",
                )
            for _, info in running:
                jupyter.shutdown(info)
    else:
        src, name = _locate(tenant, files, scope, rel)
        if src == folder(files, scope):
            raise _invalid(
                f"{rel!r} is the scope folder itself",
                f"Leave out the path to trash the whole scope: debox storage trash {scope}",
            )
        if deepest_scope(cat, name) is None:
            raise _outside(rel)
        if lake_table:
            row = owned_by(cat, name)
            if row is None or row["kind"] != "lake":
                raise _err(
                    ErrorCategory.INVALID_INPUT,
                    "NOT_A_LAKE",
                    f"{scope} is not a lake; lake_table is for a lake's tables",
                    "Drop lake_table to trash a plain path.",
                )
            if caller != row["owner"]:
                raise owned_error(
                    row, "Only the dataset module drops tables; run: debox dataset drop."
                )
        else:
            check_env_managed(cat, name, "trashing", allowed=caller == ENV_OWNER)
            _check_owner(cat, name, caller, "trash")
        if not _there(src):
            raise _not_found(src, rel)
        inner = [r["name"] for r in _subtree(cat, name)]
        if inner:
            raise _err(
                ErrorCategory.CONFLICT,
                "SCOPE_IN_PATH",
                f"{rel!r} holds the scope {inner[0]}",
                f"Trash the scope itself: debox storage trash {inner[0]}",
            )
        kind = (
            "table"
            if lake_table
            else "link"
            if src.is_symlink()
            else "folder"
            if src.is_dir()
            else "file"
        )
        report = {"kind": kind, "path": src.relative_to(folder(files, scope)).as_posix()}
        level = scope_level(cat, deepest_scope(cat, name) or scope)
    report = {"scope": scope, **report, "bytes": _size(src)}
    if dry_run:
        return {**report, "dry_run": True}
    tid = new_id()
    slot = trash_root(tenant) / tid
    slot.mkdir(mode=0o700, parents=True)
    data = slot / "data"
    origin = {
        "scope": scope,
        "path": report["path"],
        "location": str(src),
        "kind": report["kind"],
        "lake_table": int(lake_table),
        "level": level,
    }
    (slot / ORIGIN).write_text(json.dumps(origin), encoding="utf-8")
    try:
        with cat.transaction():
            cat.execute(
                "INSERT INTO trash (id, scope, relative_path, kind, lake_table, deleted_at, "
                "bytes, level, snapshot) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    tid,
                    scope,
                    report["path"],
                    report["kind"],
                    int(lake_table),
                    _now(),
                    report["bytes"],
                    level,
                    json.dumps(snapshot) if snapshot else None,
                ),
            )
            if snapshot:  # project_state rows go with them (ON DELETE CASCADE)
                cat.execute(
                    "DELETE FROM scopes WHERE name = ? OR substr(name, 1, ?) = ?",
                    (scope, len(scope) + 1, scope + "/"),
                )
            if _there(src):
                _move(src, data, src.name)
    except BaseException as exc:
        if _there(data):  # moved, then the rows failed: put it back
            try:
                os.rename(data, src)
            except OSError:
                raise _err(
                    ErrorCategory.RESOURCE,
                    "TRASH_STRANDED",
                    f"{src.name} was moved to {data}, and moving it back failed",
                    f"Move {data} back to {src} by hand; debox storage trash_list shows it "
                    "as stranded until then.",
                ) from exc
        (slot / ORIGIN).unlink(missing_ok=True)
        with suppress(OSError):
            slot.rmdir()
        raise
    return {"trash_id": tid, **report, "restore": f"debox storage restore {tid}"}


def _item(cat: Cat, tenant: TenantContext, tid: str) -> dict[str, Any] | None:
    """The trash row, or None for a stranded slot (no row, see TRASH_STRANDED)."""
    row = cat.one("SELECT * FROM trash WHERE id = ?", (tid,))
    if row is None and any(s.name == tid for s, _ in _stranded(trash_root(tenant), set())):
        return None
    if row is None:
        ids = [r["id"] for r in cat.rows("SELECT id FROM trash")]
        near = difflib.get_close_matches(tid.upper(), ids, n=1)
        raise _err(
            ErrorCategory.NOT_FOUND,
            "TRASH_NOT_FOUND",
            f"no trash item {tid!r}",
            (f"Did you mean `{near[0]}`? " if near else "")
            + "Run: debox storage trash_list (gc may have emptied it)",
        )
    if (trash_root(tenant) / f"{tid}{DELETING}").exists():
        raise _err(
            ErrorCategory.NOT_FOUND,
            "TRASH_NOT_FOUND",
            f"trash item {tid} is being emptied by gc",
            "It cannot be restored any more; see: debox storage trash_list",
        )
    return row


def _no_data(tid: str) -> DeboxError:
    return _err(
        ErrorCategory.NOT_FOUND,
        "TRASH_NOT_FOUND",
        f"trash item {tid} has no files left (its folder was removed by hand)",
        "Nothing to restore; drop the entry with: debox storage gc --older-than 0m",
    )


def _check_as(as_: str | None) -> None:
    if as_ is not None and ("/" in as_ or "\\" in as_ or as_ in ("", ".", "..")):
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "INVALID_NAME",
            f"--as {as_!r} must be one name, not a path",
            "Give a new last segment, e.g. --as orders-2.csv.",
        )


def _conflict(tid: str, what: str, free: list[str]) -> DeboxError:
    return _err(
        ErrorCategory.CONFLICT,
        "RESTORE_CONFLICT",
        f"{what} exists again",
        f"Restore under a free name: debox storage restore {tid} --as {free[0]} "
        f"(as_={free[0]!r}), or move the new one away first.",
    )


def _gone(cat: Cat, tid: str, scope: str, code: str, what: str, kind: str | None) -> DeboxError:
    sql = "SELECT name FROM scopes WHERE " + ("kind = ?" if kind else "kind != 'temp'")
    names = [r["name"] for r in cat.rows(sql, (kind,) if kind else ())]
    near = difflib.get_close_matches(scope, names, n=1)
    return _err(
        ErrorCategory.NOT_FOUND,
        code,
        f"{what} {scope} is gone",
        "Restore it first (find it with: debox storage trash_list), or restore into another "
        + (f"scope: debox storage restore {tid} --to {near[0]}" if near else "scope: --to SCOPE"),
    )


def restore(
    cat: Cat,
    tenant: TenantContext,
    files: Path,
    tid: str,
    as_: str | None = None,
    to: str | None = None,
    allow: str | None = None,
    *,
    caller: str | None = None,
    reserved: Mapping[str, str] = MappingProxyType({}),
) -> dict[str, Any]:
    item = _item(cat, tenant, tid)
    _check_as(as_)
    slot = trash_root(tenant) / tid
    data = slot / "data"
    if item is None:
        report = _restore_stranded(cat, tenant, files, tid, data, as_, to, allow, caller)
    elif item["kind"] == "scope":
        report = _restore_scope(cat, files, item, data, as_, to, allow, caller, reserved)
    else:
        report = _restore_path(cat, tenant, files, item, data, as_, to, allow, caller)
    (slot / ORIGIN).unlink(missing_ok=True)
    with suppress(OSError):
        slot.rmdir()
    return {"trash_id": tid, "kind": item["kind"] if item else "stranded", **report}


def _restore_stranded(cat, tenant, files, tid, data, as_, to, allow, caller) -> dict[str, Any]:
    """Put a stranded slot (no row) back with the checks of a normal restore, from what its
    origin.json recorded."""
    try:
        origin = json.loads((data.parent / ORIGIN).read_text(encoding="utf-8"))
        scope, path = origin["scope"], origin.get("path")
    except (OSError, ValueError, KeyError, TypeError):
        raise _err(
            ErrorCategory.RESOURCE,
            "TRASH_STRANDED",
            f"stranded trash item {tid} has no readable {ORIGIN}, so debox cannot tell where "
            "it belongs",
            f"Its data is at {data}; move it back where it belongs by hand, then delete "
            f"{data.parent}.",
        ) from None
    level = origin.get("level") or "internal"
    if path is not None:
        item = {
            "id": tid,
            "scope": scope,
            "relative_path": path,
            "kind": origin.get("kind", "file"),
            "lake_table": origin.get("lake_table", 0),
            "level": level,
        }
        return {
            **_restore_path(cat, tenant, files, item, data, as_, to, allow, caller),
            "level": level,
        }
    if as_ or to:  # its rows were never removed: the scope is where it was
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            "a stranded whole scope goes back to its own folder",
            f"Run: debox storage restore {tid}, then debox storage rename / move.",
        )
    get(cat, scope)
    check_not_owned(cat, scope, caller, whole_lake_ok=True)
    dst = folder(files, scope)
    _check_inside(files, dst)
    if _there(dst):
        raise _err(
            ErrorCategory.CONFLICT,
            "RESTORE_CONFLICT",
            f"{dst} exists again",
            f"Move the new folder away and retry, or take the data from {data} by hand.",
        )
    made = _mkdirs(files, dst.parent)
    try:
        _move(data, dst, scope)
    except BaseException:
        _undo_dirs(made)
        raise
    return {"scope": scope, "path": None, "location": str(dst), "level": level}


def _moved_back(dst: Path, data: Path, made: list[Path]) -> None:
    if not _there(data) and _there(dst):
        os.rename(dst, data)
    _undo_dirs(made)


def _restore_scope(cat, files, item, data, as_, to, allow, caller, reserved) -> dict[str, Any]:
    old = item["scope"]
    if to is not None:
        check_not_temp(get(cat, to), "restoring into it")
    parent = old.rpartition("/")[0] if to is None else to
    new = f"{parent}/{as_ or old.rpartition('/')[2]}".lstrip("/")
    check_scope(new)
    _sealed_ancestor(cat, new)
    check_not_owned(cat, new, caller)
    check_reserved(cat, files, new, caller, reserved)
    if _exists(cat, files, new):
        free = [f.rpartition("/")[2] for f in _free(new, lambda n: _exists(cat, files, n))]
        raise _conflict(item["id"], new, free)
    snap = json.loads(item["snapshot"])
    if snap.get("had_folder", True) and not data.is_dir():
        raise _no_data(item["id"])
    rows = [{**r, "name": new + r["name"][len(old) :]} for r in snap["scopes"]]
    for r in rows:
        if r["kind"] in ENV_KINDS and caller != ENV_OWNER:
            raise _err(
                ErrorCategory.PERMISSION,
                "KIND_RESERVED",
                f"{item['id']} holds the {r['kind']} {old}; only the {ENV_OWNER} module "
                "restores environments",
                "Make a new one with: debox runtimes create NAME",
            )
        check_kind_allowed(r["kind"], r["name"], caller)
    notes = []
    for r in rows:
        alias = r["alias"]
        if alias and cat.one("SELECT 1 FROM scopes WHERE alias = ?", (alias,)):
            r["alias"] = _free(
                alias, lambda a: bool(cat.one("SELECT 1 FROM scopes WHERE alias = ?", (a,)))
            )[0]
            notes.append(f"alias {alias!r} is taken; {r['name']} is now {r['alias']!r}")
    dst = folder(files, new)
    made: list[Path] = []
    try:
        with cat.transaction():
            now = _now()
            _insert_parents(cat, new, now)
            for r in rows:
                cat.execute(
                    f"INSERT INTO scopes ({SCOPE_COLS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (*(r[c] for c in SCOPE_COLS.split(", ")[:-1]), now),
                )
            for s in snap["project_state"]:
                s = {**s, "scope": new + s["scope"][len(old) :]}
                cat.execute(
                    f"INSERT INTO project_state ({', '.join(s)}) VALUES "
                    f"({', '.join('?' * len(s))})",
                    tuple(s.values()),
                )
            override = None
            for r in snap["scopes"]:  # each restored scope keeps the level it had
                level = snap.get("levels", {}).get(r["name"]) or item["level"] or "internal"
                name = new + r["name"][len(old) :]
                override = check_classification(cat, name, level, allow) or override
            cat.execute("DELETE FROM trash WHERE id = ?", (item["id"],))
            made = _mkdirs(files, dst.parent)
            if data.is_dir():
                _move(data, dst, new)
            else:  # the scope had no folder when it was trashed
                made += _mkdirs(files, dst)
    except BaseException:
        _moved_back(dst, data, made)
        raise
    for r in rows:
        if r["kind"] == "lake":
            _write_lake_toml(files, get(cat, r["name"]))
    report: dict[str, Any] = {"scope": new, "path": None, "scopes": [r["name"] for r in rows]}
    if notes:
        report["note"] = "; ".join(notes)
    if override:
        report["classification_override"] = override
    return report


def _restore_path(cat, tenant, files, item, data, as_, to, allow, caller) -> dict[str, Any]:
    tid, rel = item["id"], item["relative_path"]
    scope = to or item["scope"]
    row = cat.one("SELECT kind FROM scopes WHERE name = ?", (scope,))
    if item["lake_table"]:
        if caller != LAKE_OWNER:
            raise _err(
                ErrorCategory.PERMISSION,
                "LAKE_READ_ONLY",
                f"{tid} is a table of lake {item['scope']}; only the dataset module restores "
                "tables",
                "Run: debox dataset restore (it puts the table back and registers it).",
            )
        if row is None or row["kind"] != "lake":
            raise _gone(cat, tid, scope, "LAKE_NOT_FOUND", "lake", "lake")
    if row is None:
        raise _gone(cat, tid, scope, "SCOPE_NOT_FOUND", "scope", None)
    if row["kind"] == "temp":
        raise temp_managed(scope, "restoring into it")
    if not _there(data):
        raise _no_data(tid)
    if as_:
        rel = f"{rel.rpartition('/')[0]}/{as_}".lstrip("/")
    target, name = _locate(tenant, files, scope, rel)
    if not item["lake_table"]:
        check_env_managed(cat, name, "restoring a file")
        _check_owner(cat, name, caller, "restore")
    if _there(target):
        stem, suffix = target.stem, target.suffix
        free = [n + suffix for n in _free(stem, lambda n: _there(target.with_name(n + suffix)))]
        raise _conflict(tid, f"{scope}/{rel}", free)
    override = check_classification(cat, name, item["level"] or "internal", allow)
    made = _mkdirs(files, target.parent)
    try:
        with cat.transaction():
            cat.execute("DELETE FROM trash WHERE id = ?", (tid,))
            _move(data, target, target.name)
    except BaseException:
        _moved_back(target, data, made)
        raise
    report = {"scope": scope, "path": rel, "location": str(target)}
    if override:
        report["classification_override"] = override
    return report


def _age(seconds: float) -> str:
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{int(seconds // size)}{unit}"
    return "0m"


def _in(scope: str | None, name: str | None) -> bool:
    return scope is None or name == scope or (name or "").startswith(scope + "/")


def trash_list(cat: Cat, tenant: TenantContext, scope: str | None = None) -> dict[str, Any]:
    now = datetime.now(UTC)
    rows = cat.rows(
        "SELECT id AS trash_id, scope, relative_path AS path, kind, bytes, level, deleted_at "
        "FROM trash ORDER BY deleted_at, id"
    )
    known = {r["trash_id"] for r in rows}
    items = [
        {**r, "age": _age((now - datetime.fromisoformat(r["deleted_at"])).total_seconds())}
        for r in rows
        if _in(scope, r["scope"])
    ]
    root = trash_root(tenant)
    for s, origin in _stranded(root, known):
        if _in(scope, origin.get("scope")):
            mtime = datetime.fromtimestamp(s.stat().st_mtime, UTC)
            items.append(
                {
                    "trash_id": s.name,
                    "scope": origin.get("scope"),
                    "path": origin.get("path"),
                    "kind": "stranded",
                    "bytes": _size(s / "data"),
                    "level": origin.get("level"),
                    "deleted_at": mtime.isoformat(timespec="seconds"),
                    "age": _age((now - mtime).total_seconds()),
                }
            )
    report: dict[str, Any] = {"trash": items, "total_bytes": sum(i["bytes"] for i in items)}
    notes = []
    if any(i["kind"] == "stranded" for i in items):
        notes.append("stranded items go back with: debox storage restore ID")
    if leftovers := _leftovers(root):
        report["leftover_deleting"] = leftovers
        notes.append(f"{leftovers} half-emptied folder(s) are removed by the next gc")
    if notes:
        report["note"] = "; ".join(notes)
    return report


def _stranded(root: Path, known: set[str]) -> list[tuple[Path, dict[str, Any]]]:
    """Slots moved to the trash but never recorded (see TRASH_STRANDED), with their origin."""
    out = []
    for s in sorted(root.iterdir()) if root.is_dir() else []:
        if s.name in known or s.name.endswith(DELETING) or not _there(s / "data"):
            continue
        origin: dict[str, Any] = {}
        with suppress(OSError, ValueError):
            origin = json.loads((s / ORIGIN).read_text(encoding="utf-8"))
        out.append((s, origin))
    return out


def _leftovers(root: Path) -> int:
    return len(list(root.glob(f"*{DELETING}"))) if root.is_dir() else 0


def gc(cat: Cat, tenant: TenantContext, older_than: str, dry_run: bool) -> dict[str, Any]:
    now = datetime.now(UTC)
    cutoff = (now - parse_age(older_than, "older_than")).isoformat(timespec="seconds")
    items = [
        {
            "trash_id": r["id"],
            "scope": r["scope"],
            "path": r["relative_path"],
            "kind": r["kind"],
            "bytes": r["bytes"],
            "age": _age((now - datetime.fromisoformat(r["deleted_at"])).total_seconds()),
        }
        for r in cat.rows(
            "SELECT id, scope, relative_path, kind, bytes, deleted_at FROM trash "
            "WHERE deleted_at <= ? ORDER BY deleted_at, id",
            (cutoff,),
        )
    ]
    root = trash_root(tenant)
    if dry_run:
        known = {r["id"] for r in cat.rows("SELECT id FROM trash")}
        return {
            "older_than": older_than,
            "items": items,
            "total_bytes": sum(i["bytes"] for i in items),
            "stranded": [s.name for s, _ in _stranded(root, known)],
            "leftover_deleting": _leftovers(root),
            **_copy_work(tenant, now, remove=False),
            "dry_run": True,
        }
    for leftover in root.glob(f"*{DELETING}"):  # an earlier gc stopped halfway
        remove_tree(leftover)  # what stays is counted in leftover_deleting
    emptied, skipped = [], []
    for i in items:
        slot, doomed = root / i["trash_id"], root / f"{i['trash_id']}{DELETING}"
        if slot.exists():
            try:  # a busy file makes this fail on Windows before anything is deleted
                os.rename(slot, doomed)
            except OSError as exc:
                busy = busy_error(exc, i["trash_id"])
                if busy is None:
                    raise
                skipped.append({**i, "hint": busy.hint})
                continue
        try:
            cat.execute("DELETE FROM trash WHERE id = ?", (i["trash_id"],))
        except BaseException:
            if doomed.exists():
                os.rename(doomed, slot)
            raise
        if remove_tree(doomed):  # what stays is removed by the next gc
            emptied.append(i)
    left = _leftovers(root)
    report = {
        "older_than": older_than,
        "emptied": emptied,
        "skipped": skipped,
        "total_bytes": sum(i["bytes"] for i in emptied),
        **_copy_work(tenant, now, remove=True),
    }
    if left or report.get("copy_not_removed"):
        report["leftover_deleting"] = left
        note = "some folders could not be removed (busy?); the next gc retries them"
        report["note"] = "; ".join(x for x in (report.get("note"), note) if x)
    return report


def _running(work: Path) -> bool:
    """A copy_in holds the OS lock on `lock` for as long as it runs."""
    if not (work / "lock").is_file():
        return False
    fh = try_lock(work / "lock")
    if fh is not None:
        fh.close()
    return fh is None


def _copy_work(tenant: TenantContext, now: datetime, remove: bool) -> dict[str, Any]:
    """copy_in's staging folders a crash left: no running copy (its lock is free) and
    older than an hour. Ones holding a backup (COPY_ROLLBACK_INCOMPLETE) keep originals:
    listed, never removed. A folder is renamed to `<id>.deleting` before removal and
    checked for a backup again, so a copy that got in between fails cleanly
    (COPY_STAGING_LOST) and its backup is put back, not deleted."""
    root = tenant.temp / "copy"
    backups, stale, running, failed = [], 0, 0, 0
    for w in sorted(root.iterdir()) if root.is_dir() else []:
        with suppress(OSError):  # gone meanwhile, or busy on Windows: the next gc retries
            if _running(w):
                running += 1
            elif now.timestamp() - w.stat().st_mtime <= 3600:
                continue
            elif not remove:
                backups += [str(w / "b")] if (w / "b").exists() else []
                stale += not (w / "b").exists()
            else:
                home = w.with_name(w.name.removesuffix(DELETING))
                doomed = home.with_name(home.name + DELETING)
                if not (w / "b").exists():
                    os.rename(w, doomed)
                    w = doomed
                if (w / "b").exists():
                    if w != home:
                        os.rename(w, home)
                    backups.append(str(home / "b"))
                else:
                    stale += 1
                    failed += not remove_tree(doomed)
    out: dict[str, Any] = {"copy_leftovers": stale}
    if failed:
        out["copy_not_removed"] = failed
    if running:
        out["copy_running"] = running
    if backups:
        out["copy_backups"] = backups
        out["note"] = "copy_backups hold originals from a failed copy_in: move them back by hand"
    return out
