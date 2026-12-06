"""Trash, restore and gc (ported from main's storage/scope.py). A trashed item is moved to
the tenant's `temp/trash/<id>/data` and recorded in the `trash` table; a whole scope also
takes its rows (and project state) with it, as a JSON snapshot restore puts back."""

from __future__ import annotations

import difflib
import json
import os
import re
import shutil
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.tenant import TenantContext
from debox.storage.scopes import (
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
    check_not_owned,
    check_reserved,
    check_scope,
    deepest_scope,
    folder,
    get,
    owned_by,
    owned_error,
    resolve,
)

DURATION = re.compile(r"^(\d+)([dhm])$")
UNITS = {"d": "days", "h": "hours", "m": "minutes"}
SCOPE_COLS = "id, name, kind, status, alias, classification, purpose, owner, created_at, updated_at"


def trash_root(tenant: TenantContext) -> Path:
    return tenant.temp / "trash"


def _size(path: Path) -> int:
    if not path.is_dir() or path.is_symlink():
        return path.lstat().st_size if path.exists() or path.is_symlink() else 0
    return sum(
        (Path(d) / f).lstat().st_size for d, _, fs in os.walk(path) for f in fs
    )  # links are counted, never followed


def _move(src: Path, dst: Path, label: str) -> None:
    try:
        os.rename(src, dst)
    except OSError as exc:
        raise busy_error(exc, label) or exc from exc


def _under(cat: Cat, name: str) -> list[str]:
    return [r["name"] for r in _subtree(cat, name)]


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


def trash(
    cat: Cat,
    tenant: TenantContext,
    files: Path,
    scope: str,
    rel: str | None,
    *,
    lake_table: bool = False,
    dry_run: bool = False,
    caller: str | None = None,
) -> dict[str, Any]:
    get(cat, scope)
    snapshot = None
    if not rel:
        if lake_table:
            raise _err(
                ErrorCategory.INVALID_INPUT,
                "INVALID_PARAMS",
                "lake_table needs the table's path",
                "Pass path=TABLE.",
            )
        rows = _subtree(cat, scope)
        owned = [r for r in rows if r["owner"] and r["kind"] != "lake"]
        if owned:
            raise _err(
                ErrorCategory.PERMISSION,
                "SCOPE_OWNED",
                f"{owned[0]['name']} belongs to the {owned[0]['owner']} module",
                "Module scopes are managed by their module; trash files inside it with that "
                f"module's operations (debox {owned[0]['owner']} --help).",
            )
        src, kind, out_path = folder(files, scope), "scope", None
        _check_inside(files, src)
        names = [r["name"] for r in rows]
        states = cat.rows(
            f"SELECT * FROM project_state WHERE scope IN ({','.join('?' * len(names))})", names
        )
        snapshot = {"scopes": rows, "project_state": states}
    else:
        src, name = resolve(tenant, files, scope, rel)
        if src == folder(files, scope):
            raise _err(
                ErrorCategory.INVALID_INPUT,
                "INVALID_PARAMS",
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
            _check_owner(cat, name, caller, "trash")
        if not src.exists() and not src.is_symlink():
            raise _not_found(src, rel)
        inner = _under(cat, name)
        if inner:
            raise _err(
                ErrorCategory.CONFLICT,
                "SCOPE_IN_PATH",
                f"{rel!r} holds the scope {inner[0]}",
                f"Trash the scope itself: debox storage trash {inner[0]}",
            )
        kind = "table" if lake_table else "folder" if src.is_dir() else "file"
        out_path = src.relative_to(folder(files, scope)).as_posix()
    report: dict[str, Any] = {"scope": scope, "path": out_path, "kind": kind, "bytes": _size(src)}
    if snapshot:
        report["scopes"] = [r["name"] for r in snapshot["scopes"]]
    if dry_run:
        return {**report, "dry_run": True}
    tid = new_id()
    slot = trash_root(tenant) / tid
    slot.mkdir(mode=0o700, parents=True)
    data, moved = slot / "data", False
    try:
        with cat.transaction():
            cat.execute(
                "INSERT INTO trash (id, scope, relative_path, kind, lake_table, deleted_at, "
                "bytes, snapshot) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    tid,
                    scope,
                    out_path,
                    kind,
                    int(lake_table),
                    _now(),
                    report["bytes"],
                    json.dumps(snapshot) if snapshot else None,
                ),
            )
            if snapshot:  # project_state rows go with them (ON DELETE CASCADE)
                cat.execute(
                    "DELETE FROM scopes WHERE name = ? OR substr(name, 1, ?) = ?",
                    (scope, len(scope) + 1, scope + "/"),
                )
            if src.exists() or src.is_symlink():
                _move(src, data, src.name)
                moved = True
    except BaseException:
        if moved:
            os.rename(data, src)
        with suppress(OSError):
            slot.rmdir()
        raise
    return {"trash_id": tid, **report, "restore": f"debox storage restore {tid}"}


def _item(cat: Cat, tid: str) -> dict[str, Any]:
    row = cat.one("SELECT * FROM trash WHERE id = ?", (tid,))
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
    return row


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


def restore(
    cat: Cat,
    tenant: TenantContext,
    files: Path,
    tid: str,
    as_: str | None = None,
    *,
    caller: str | None = None,
    reserved: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    item = _item(cat, tid)
    _check_as(as_)
    slot = trash_root(tenant) / tid
    data = slot / "data"
    if item["kind"] == "scope":
        report = _restore_scope(cat, files, item, data, as_, caller, reserved)
    else:
        report = _restore_path(cat, tenant, files, item, data, as_, caller)
    with suppress(OSError):
        slot.rmdir()
    return {"trash_id": tid, "kind": item["kind"], **report}


def _restore_scope(cat, files, item, data, as_, caller, reserved) -> dict[str, Any]:
    old = item["scope"]
    new = f"{old.rpartition('/')[0]}/{as_}".lstrip("/") if as_ else old
    check_scope(new)
    _sealed_ancestor(cat, new)
    check_not_owned(cat, new, caller)
    check_reserved(cat, files, new, caller, reserved)
    if _exists(cat, files, new):
        free = [f.rpartition("/")[2] for f in _free(new, lambda n: _exists(cat, files, n))]
        raise _conflict(item["id"], new, free)
    snap = json.loads(item["snapshot"])
    rows = [{**r, "name": new + r["name"][len(old) :]} for r in snap["scopes"]]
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
    moved = False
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
            cat.execute("DELETE FROM trash WHERE id = ?", (item["id"],))
            made = _mkdirs(files, dst.parent)
            if data.exists():
                _move(data, dst, new)
                moved = True
            else:
                made += _mkdirs(files, dst)
    except BaseException:
        if moved:
            os.rename(dst, data)
        _undo_dirs(made)
        raise
    for r in rows:
        if r["kind"] == "lake":
            _write_lake_toml(files, get(cat, r["name"]))
    report: dict[str, Any] = {"scope": new, "path": None, "scopes": [r["name"] for r in rows]}
    if notes:
        report["note"] = "; ".join(notes)
    return report


def _restore_path(cat, tenant, files, item, data, as_, caller) -> dict[str, Any]:
    scope, rel = item["scope"], item["relative_path"]
    row = cat.one("SELECT kind FROM scopes WHERE name = ?", (scope,))
    if item["lake_table"] and (row is None or row["kind"] != "lake"):
        raise _err(
            ErrorCategory.NOT_FOUND,
            "LAKE_NOT_FOUND",
            f"the table belonged to lake {scope}, which is gone or no longer a lake",
            "Restore the lake first (find it with: debox storage trash_list), then this table.",
        )
    get(cat, scope)
    if not data.exists() and not data.is_symlink():
        raise _err(
            ErrorCategory.NOT_FOUND,
            "TRASH_NOT_FOUND",
            f"trash item {item['id']} has no files left (its folder was removed by hand)",
            "Nothing to restore; drop the entry with: debox storage gc --older-than 0m",
        )
    if as_:
        rel = f"{rel.rpartition('/')[0]}/{as_}".lstrip("/")
    target, name = resolve(tenant, files, scope, rel)
    if not item["lake_table"]:  # a dropped table may come back; nothing else into a lake
        _check_owner(cat, name, caller, "restore")
    if target.exists() or target.is_symlink():
        stem, suffix = target.stem, target.suffix
        free = [n + suffix for n in _free(stem, lambda n: target.with_name(n + suffix).exists())]
        raise _conflict(item["id"], f"{scope}/{rel}", free)
    made = _mkdirs(files, target.parent)
    try:
        with cat.transaction():
            cat.execute("DELETE FROM trash WHERE id = ?", (item["id"],))
            if data.exists() or data.is_symlink():
                _move(data, target, target.name)
    except BaseException:
        _undo_dirs(made)
        raise
    return {"scope": scope, "path": rel, "location": str(target)}


def trash_list(cat: Cat) -> list[dict[str, Any]]:
    return cat.rows(
        "SELECT id AS trash_id, scope, relative_path AS path, kind, bytes, deleted_at "
        "FROM trash ORDER BY deleted_at, id"
    )


def _age(seconds: float) -> str:
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{int(seconds // size)}{unit}"
    return "0m"


def gc(cat: Cat, tenant: TenantContext, older_than: str, dry_run: bool) -> dict[str, Any]:
    m = DURATION.fullmatch(older_than)
    if not m:
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "INVALID_PARAMS",
            f"older_than {older_than!r} is not a duration",
            "Durations look like 7d, 12h or 30m.",
        )
    now = datetime.now(UTC)
    cutoff = (now - timedelta(**{UNITS[m[2]]: int(m[1])})).isoformat(timespec="seconds")
    items = []
    for r in cat.rows(
        "SELECT id, scope, relative_path, kind, bytes, deleted_at FROM trash "
        "WHERE deleted_at <= ? ORDER BY deleted_at, id",
        (cutoff,),
    ):
        age = (now - datetime.fromisoformat(r["deleted_at"])).total_seconds()
        items.append(
            {
                "trash_id": r["id"],
                "scope": r["scope"],
                "path": r["relative_path"],
                "kind": r["kind"],
                "bytes": r["bytes"],
                "age": _age(age),
            }
        )
    report = {
        "older_than": older_than,
        "items": items,
        "total_bytes": sum(i["bytes"] for i in items),
    }
    if dry_run:
        return {**report, "dry_run": True}
    for i in items:
        slot = trash_root(tenant) / i["trash_id"]
        try:
            shutil.rmtree(slot)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise busy_error(exc, i["trash_id"]) or exc from exc
        cat.execute("DELETE FROM trash WHERE id = ?", (i["trash_id"],))
    return report
