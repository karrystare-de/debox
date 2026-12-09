"""Scopes: named folders under the tenant's `files/`, one row each in `scopes` (ported from
main's storage/scope.py). Every function takes the open catalog and the `files/` root."""

from __future__ import annotations

import difflib
import errno
import hashlib
import os
import re
import tomllib
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from types import MappingProxyType
from typing import Any, Literal

from debox.core import classification
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.ids import new_id
from debox.core.names import RESERVED_TEXT, SEGMENT, SEGMENT_RULE, is_reserved, slug
from debox.core.paths import (
    LAKE_TOML,
    LONG_PATHS_HINT,
    OS_LITTER,
    held_open,
    other_tenant_error,
    path_too_long,
)
from debox.core.tenant import TenantContext, case_insensitive, path_in_other_tenant
from debox.dispatch.files import safe_name
from debox.storage import projects
from debox.storage.catalog import StorageCatalog
from debox.storage.configs import SURROGATE, LakeConfig, ProjectConfig, lake_toml

MAX_DEPTH = 8
SEALED_KINDS = ("project", "lake", "runtime", "store", "temp")  # plain folders only
RESERVED_KINDS = ("runtime", "store", "temp")  # made by debox itself, never by `storage.create`
ENV_KINDS = ("runtime", "store")  # written only by the environment operations
ENV_OWNER = "runtimes"
STORE_NAME = f"{ENV_OWNER}/store"
ALIAS = re.compile(r"^[a-z0-9][a-z0-9_-]{0,99}$")
RESERVED_ALIASES = frozenset(
    {"main", "memory", "temp", "scratch", "system", "information_schema", "pg_catalog"}
)  # DuckDB schema names a lake alias would shadow
LAKE_OWNER = "dataset"
LIST_COLS = "name, kind, status, classification, alias, owner, purpose, updated_at, id"
Cat = StorageCatalog


def _err(category: ErrorCategory, code: str, message: str, hint: str) -> DeboxError:
    return DeboxError(category, code, message, hint)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# -- names ----------------------------------------------------------------------------


def check_scope(name: str) -> str:
    parts = name.split("/")
    # a trailing dot passes the rule, but Windows drops it: the folder would be another name
    bad = [p for p in parts if not SEGMENT.fullmatch(p) or is_reserved(p) or p.endswith(".")]
    if bad or len(parts) > MAX_DEPTH:
        fixed = (slug(p).rstrip(".") for p in parts)
        fix = "/".join(s for s in fixed if s).split("/")[:MAX_DEPTH]
        if not bad:
            why = f"{len(parts)} segments deep"
        elif is_reserved(bad[0]):
            why = f"segment {bad[0]!r} is a Windows reserved name"
        elif SEGMENT.fullmatch(bad[0]):
            why = f"segment {bad[0]!r} ends in a dot, which Windows drops"
        else:
            why = f"segment {bad[0]!r} breaks the rule"
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "INVALID_NAME",
            f"scope name {name!r} is not allowed: {why}",
            f"Scope names are up to {MAX_DEPTH} '/'-separated segments matching {SEGMENT_RULE}, "
            "not ending in a dot, and no Windows reserved names (con, nul, aux, com1...)"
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


def _suggestable(cat: Cat) -> list[str]:
    """Scope names worth suggesting in a hint: not temp scopes (ids debox makes per call)."""
    rows = cat.rows("SELECT name FROM scopes WHERE kind != 'temp' ORDER BY name")
    return [r["name"] for r in rows]


def get(cat: Cat, name: str) -> dict[str, Any]:
    row = cat.one("SELECT * FROM scopes WHERE name = ?", (name,))
    if row is None:
        names = _suggestable(cat)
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
                f"Pick a place outside {sealed}; an environment is managed by the runtimes module."
                if row["kind"] in ENV_KINDS
                else f"Pick a place outside {sealed}, or use a plain folder inside it.",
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
    """Make path and its missing parents at 0700; returns what it made, outermost first.
    One that can't be made (a path too long) leaves none of them behind."""
    _check_inside(files, path)
    rel = path.relative_to(files)
    chain = [*(files / p for p in reversed(rel.parents) if p != Path(".")), path]
    made = [p for p in chain if not p.exists()]
    done: list[Path] = []
    try:
        for p in made:
            p.mkdir(mode=0o700)
            done.append(p)
            p.chmod(0o700)  # mkdir's mode is masked by umask
    except BaseException:
        _undo_dirs(done)
        raise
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


TEMP_FIELDS = ("made_for", "session_id", "discard_failed", "discard_problem")


def describe(files: Path, row: Mapping[str, Any]) -> dict[str, Any]:
    """A scope row for a report, with the temp-only columns kept for temp scopes."""
    shown = {k: v for k, v in row.items() if row["kind"] == "temp" or k not in TEMP_FIELDS}
    return {**shown, "path": str(folder(files, row["name"]))}


def temp_root(tenant: TenantContext) -> Path:
    """Where temp scopes live: `temp/scopes/<id>/`, beside files/ (never inside it)."""
    return tenant.temp / "scopes"


def root_of(tenant: TenantContext, files: Path, row: Mapping[str, Any]) -> Path:
    """The folder a scope's folder is in: files/, or the temp root for a temp scope."""
    return temp_root(tenant) if row["kind"] == "temp" else files


def temp_managed(name: str, action: str) -> DeboxError:
    return _err(
        ErrorCategory.PERMISSION,
        "TEMP_MANAGED",
        f"{name} is a temp scope; {action} is not allowed in it",
        "debox makes a temp scope for each runtime call and removes it afterwards; you can "
        f"only look at them: debox storage list --kind temp, debox storage show {name}",
    )


def check_not_temp(row: Mapping[str, Any], action: str) -> None:
    if row["kind"] == "temp":
        raise temp_managed(row["name"], action)


# -- owners and reserved names --------------------------------------------------------


def _prefixes(name: str) -> list[str]:
    parts = name.split("/")
    return ["/".join(parts[:depth]) for depth in range(1, len(parts) + 1)]


def owned_by(cat: Cat, name: str) -> dict[str, Any] | None:
    """The owned scope `name` lies in (itself or an ancestor), or None."""
    for prefix in _prefixes(name):
        row = cat.one(
            "SELECT name, kind, owner FROM scopes WHERE name = ? AND owner IS NOT NULL", (prefix,)
        )
        if row:
            return row
    return None


def _owner_hint(owner: str) -> str:
    if owner == LAKE_OWNER:
        return "Lakes are written with debox dataset write"
    return f"The {owner} scope is written by the {owner} module's operations (debox {owner} --help)"


def owned_error(row: Mapping[str, Any], hint: str) -> DeboxError:
    lake = row["kind"] == "lake"
    return _err(
        ErrorCategory.PERMISSION,
        "LAKE_READ_ONLY" if lake else "SCOPE_OWNED",
        f"{row['name']} is {'a lake' if lake else 'a module scope'} owned by the "
        f"{row['owner']} module",
        hint,
    )


def check_not_owned(cat: Cat, name: str, caller: str | None, whole_lake_ok: bool = False) -> None:
    """Refuse touching `name` inside a scope another module owns. Users may still rename,
    move, mark and trash a whole lake."""
    row = owned_by(cat, name)
    if row is None or row["owner"] == caller:
        return
    if whole_lake_ok and row["kind"] == "lake" and row["name"] == name:
        return
    raise owned_error(row, _owner_hint(row["owner"]) + ".")


def check_kind_allowed(kind: str, name: str, caller: str | None) -> None:
    """Refuse a reserved kind to anyone but its maker, and a runtime or store named wrongly."""
    if kind not in RESERVED_KINDS:
        return
    if kind == "temp":
        raise _err(
            ErrorCategory.PERMISSION,
            "KIND_RESERVED",
            "temp scopes are made by debox for each runtime call, not with storage.create",
            "Nothing to create: debox makes one when a runtime call needs it and removes it "
            "afterwards. Look at them with: debox storage list --kind temp",
        )
    if caller != ENV_OWNER:
        raise _err(
            ErrorCategory.PERMISSION,
            "KIND_RESERVED",
            f"{kind} scopes are made by the {ENV_OWNER} module",
            "Run: debox runtimes create NAME"
            + (" (the package store is made with the first runtime)" if kind == "store" else ""),
        )
    parts = name.split("/")
    if kind == "store":
        ok, shape, extra = name == STORE_NAME, STORE_NAME, ""
    else:
        ok = len(parts) == 2 and parts[0] == ENV_OWNER and parts[1] != "store"
        shape = f"{ENV_OWNER}/NAME"
        extra = " ('store' is taken by the package store)"
    if not ok:
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "INVALID_NAME",
            f"a {kind} scope is named {shape}, not {name!r}",
            f"Create it as {shape}{extra}.",
        )


def env_managed_error(name: str, action: str) -> DeboxError:
    return _err(
        ErrorCategory.PERMISSION,
        "ENV_MANAGED",
        f"{name} is a runtime environment; {action} is not allowed in it",
        "Its files are changed only by the runtimes operations: debox runtimes --help",
    )


def check_env_managed(cat: Cat, name: str, action: str, *, allowed: bool = False) -> None:
    """Refuse `action` on `name` inside a runtime or the package store unless `allowed`.
    Who is allowed is the caller's call: `gate(env_write=True)` is how storage's own
    environment operations write (Task 13), and it then passes the owner check for the
    `runtimes` module only; trash allows the runtimes module."""
    row = cat.one("SELECT name, kind FROM scopes WHERE name = ?", (deepest_scope(cat, name),))
    if row and row["kind"] in ENV_KINDS and not allowed:
        raise env_managed_error(row["name"], action)


def _in_env_scope(cat: Cat, name: str) -> bool:
    row = cat.one("SELECT kind FROM scopes WHERE name = ?", (deepest_scope(cat, name),))
    return bool(row and row["kind"] in ENV_KINDS)


def check_reserved(
    cat: Cat, files: Path, name: str, caller: str | None, reserved: Mapping[str, str]
) -> None:
    """A top-level name a scope-owning module will use (`reserved`: scope -> module) is not
    for anyone else."""
    top = name.split("/")[0]
    if top in reserved and caller != reserved[top]:
        free = _free(top, lambda n: n in reserved or _exists(cat, files, n))
        raise _err(
            ErrorCategory.CONFLICT,
            "SCOPE_RESERVED",
            f"{top!r} is reserved for the {reserved[top]} module's scope",
            f"Pick another name, e.g. {', '.join(free)}.",
        )


def ensure_module_scope(
    cat: Cat,
    files: Path,
    module: str,
    name: str | None = None,
    register: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    name = name or module
    check_scope(name)
    with cat.transaction():
        row = cat.one("SELECT * FROM scopes WHERE name = ?", (name,))
        if row and row["owner"] != module:
            free = _free(name, lambda n: _exists(cat, files, n))
            raise _err(
                ErrorCategory.CONFLICT,
                "SCOPE_EXISTS",
                f"a {row['kind']} scope already uses the name {name!r}, which the {module} "
                "module needs for its own files",
                f"Run: debox storage rename {name} {free[0]}",
            )
        if row is None:
            now = _now()
            cat.execute(
                "INSERT INTO scopes (id, name, kind, owner, created_at, updated_at) "
                "VALUES (?, ?, 'module', ?, ?, ?)",
                (new_id(), name, module, now, now),
            )
            row = get(cat, name)
            if register:
                register(row)
        _mkdirs(files, folder(files, name))
    return describe(files, row)


# -- paths and writes -----------------------------------------------------------------


def _link_on(files: Path, path: Path) -> Path | None:
    """The first link on `path` between files/ and it (the cause of a surprising refusal)."""
    p = Path(os.path.normpath(path))
    while p != files and p.is_relative_to(files):
        if p.is_symlink():
            return p
        p = p.parent
    return None


def _outside(rel: str, link: Path | None = None) -> DeboxError:
    return _err(
        ErrorCategory.PERMISSION,
        "PATH_OUTSIDE_SCOPE",
        f"{rel!r} resolves outside the scope",
        (f"{link.name!r} is a link that leads outside the scope; " if link else "")
        + "Use a path relative to the scope, without '..', a drive or a link out of it.",
    )


NAME_HINT = (
    'Rename it: no \\ < > : " | ? * or control characters, no dot or space at the end, none '
    f"of {RESERVED_TEXT} (with any extension), and at most 255 bytes a name."
)


def check_names(rel: str) -> None:
    """INVALID_NAME for a name in the path `rel` that Windows refuses, or would write under
    another name (`safe_name` changes or refuses it): a forbidden character (`:` makes a
    stream, `?`, a control character), a backslash, a trailing dot or space, a device name,
    more than 255 bytes. Every write checks this first, on every platform, so such a name
    never reaches the file system (`nul` or a NUL character would fail there with no code).
    A path that leaves the scope (absolute, a drive, `..`) is the gate's to refuse."""
    if Path(rel).is_absolute() or PureWindowsPath(rel).anchor:
        return
    for segment in rel.split("/"):
        if segment in ("", ".", ".."):
            continue
        try:
            same = safe_name(segment) == segment
        except DeboxError as exc:  # nothing left once its ending is dropped, reserved, too long
            raise _err(exc.category, "INVALID_NAME", exc.message, NAME_HINT) from None
        if not same:
            raise _err(
                ErrorCategory.INVALID_INPUT,
                "INVALID_NAME",
                f"the name {segment!r} has a character or an ending Windows does not allow",
                NAME_HINT,
            )


def resolve(tenant: TenantContext, files: Path, scope: str, rel: str) -> tuple[Path, str]:
    """`rel` inside the scope's folder: its path, and the name of its real location under
    files/ (`a/b/c`) for owner and scope lookups. Links are followed, so a scope folder
    linked to a module scope, a lake or outside files/ cannot hide where a write lands."""
    if Path(rel).is_absolute() or PureWindowsPath(rel).anchor:
        raise _outside(rel)
    base = folder(files, scope)
    target = base / rel if rel else base
    if path_in_other_tenant(tenant.root.parent.parent, tenant, target):
        raise other_tenant_error(repr(rel), tenant.name)
    # shortcut: links are checked here, not when the file is written, so a link swapped in
    # between can still redirect the write; upgrade to O_NOFOLLOW opens or a re-check
    # after writing if anything but the user can change links under files/.
    real_base, real = os.path.realpath(base), os.path.realpath(target)
    root, got = os.path.normcase(real_base), os.path.normcase(real)
    if got != root and not got.startswith(root + os.sep):
        raise _outside(rel, _link_on(files, target))
    name = Path(os.path.relpath(real, os.path.realpath(files))).as_posix()
    if name == ".." or name.startswith("../"):
        raise _outside(rel, _link_on(files, target))
    # Scope names are lower case: on a case-insensitive volume SALES/ is the lake sales/.
    name = name.lower() if case_insensitive(files) else name
    inner = os.path.relpath(real, real_base)
    return (base if inner == "." else base / inner), name


def gate(
    cat: Cat, tenant: TenantContext, files: Path, scope: str, rel: str, caller: str | None,
    *, write_path: bool = False, env_write: bool = False, temp_ok: bool = False,
) -> tuple[Path, str]:  # fmt: skip
    """The path for `rel` in `scope` and its real name, refused inside an owned scope or
    lake. With `write_path` (storage.path) an owner gets its own scope, and the user (no
    caller) a user scope; modules write into user scopes through write_file.
    A runtime or the package store takes writes only with `env_write`, which only storage's
    own environment operations set (never a param), and then only for the `runtimes` module
    (the owner check passes for it there; nothing else changes). A temp scope takes writes
    only with `temp_ok` (copy_in, for `planner.stage`), from the module it was made for."""
    row = get(cat, scope)
    if row["kind"] == "temp":
        return _temp_gate(tenant, row, rel, caller, temp_ok and not write_path)
    path, name = resolve(tenant, files, scope, rel)
    link = _link_on(files, folder(files, scope) / rel)
    if deepest_scope(cat, name) is None:  # e.g. a scope folder linked to files/ itself
        raise _outside(rel, link)
    check_env_managed(cat, name, "writing", allowed=env_write)
    if env_write and caller == ENV_OWNER and _in_env_scope(cat, name):
        return path, name
    row = owned_by(cat, name)
    if row and not (write_path and row["owner"] == caller):
        hint = _owner_hint(row["owner"])
        if not write_path:
            hint += "; the owning module writes there itself after storage.path(write=True)"
        if link:
            hint += f"; {link.name!r} is a link into it"
        raise owned_error(row, hint + ".")
    if write_path and row is None and caller is not None:
        raise _err(
            ErrorCategory.PERMISSION,
            "SCOPE_NOT_OWNED",
            f"{scope} is a user scope; the {caller} module gets write paths only in its own",
            "Write into user scopes with storage.write_file (bytes, or a staged file), or "
            "files.write for an Arrow table.",
        )
    return path, name


def _temp_gate(
    tenant: TenantContext, row: Mapping[str, Any], rel: str, caller: str | None, allowed: bool
) -> tuple[Path, str]:
    """`rel` in a temp scope, for the module it was made for; its name is the scope's own
    (a temp scope is one flat folder: no child scopes, owners or levels inside it)."""
    if not allowed or caller is None or caller != row["made_for"]:
        raise temp_managed(row["name"], "writing")
    path, _ = resolve(tenant, temp_root(tenant), row["name"], rel)
    return path, row["name"]


def deepest_scope(cat: Cat, name: str) -> str | None:
    """The deepest scope `name` lies in (itself or an ancestor), or None."""
    for prefix in reversed(_prefixes(name)):
        if cat.one("SELECT 1 FROM scopes WHERE name = ?", (prefix,)):
            return prefix
    return None


def scope_level(cat: Cat, scope: str) -> str:
    """The strictest level of the scope and its ancestors; `internal` when none is set."""
    prefixes = _prefixes(scope)
    marks = ", ".join("?" * len(prefixes))
    rows = cat.rows(f"SELECT name, classification FROM scopes WHERE name IN ({marks})", prefixes)
    return _level_from({r["name"]: r["classification"] for r in rows}, scope)


def level_under(cat: Cat, name: str) -> str:
    """The level of anything read at or below `name` (a real name under files/): the
    strictest of the deepest scope holding it (its parents included) and of every child
    scope under it, so a folder read through a parent is never laxer than a scope inside."""
    below = cat.rows(
        "SELECT name FROM scopes WHERE substr(name, 1, ?) = ?", (len(name) + 1, name + "/")
    )
    reached = [deepest_scope(cat, name), *(r["name"] for r in below)]
    return classification.strictest(*(scope_level(cat, s) for s in reached if s))


def _level_from(own: Mapping[str, str | None], scope: str) -> str:
    """`scope_level`, from every scope's own classification (`{name: classification}`)."""
    return classification.strictest(*(own.get(p) for p in _prefixes(scope)))


def check_classification(
    cat: Cat, name: str, value: str, allow: str | None
) -> dict[str, str] | None:
    """None when the value fits the deepest scope holding `name`, the recorded override when
    `allow` covers it."""
    scope = deepest_scope(cat, name) or name
    return classification.check_classification(value, scope_level(cat, scope), allow, scope=scope)


def list_entries(tenant: TenantContext, files: Path, scope: str, prefix: str) -> list[str]:
    """Completion: entries under `prefix`'s folder in the scope (folders end in `/`)."""
    head = prefix.rpartition("/")[0]
    try:
        where, _ = resolve(tenant, files, scope, head)
        entries = sorted(where.iterdir())
    except (DeboxError, OSError):
        return []
    return [
        f"{head}/{p.name}".lstrip("/") + ("/" if p.is_dir() else "")
        for p in entries
        if not p.name.startswith(".")
    ]


def mkdir(files: Path, path: Path) -> dict[str, Any]:
    _no_file_on_the_way(path)
    if path.exists() and not path.is_dir():
        raise _err(
            ErrorCategory.CONFLICT,
            "FILE_EXISTS",
            f"{path.name} is a file",
            "Pick another folder name.",
        )
    return {"path": str(path), "created": bool(_mkdirs(files, path))}


def write_atomic(
    files: Path,
    path: Path,
    if_exists: str,
    write: Callable[[Path], None],
    restore: Callable[[Path], None] | None = None,
    *,
    many: bool = False,
) -> Literal["written", "overwritten", "skipped"]:
    """Stage `write` in a temp file next to `path`, then os.replace it into place. An
    existing file is an error (`fail`), replaced (`overwrite`) or kept, with `write` never
    called (`skip`); a folder is always an error. On a case-insensitive volume a file whose
    name differs only in case exists, because the volume says so. When `write` moved its
    source in (a staged file), `restore(tmp)` gives it back if the final replace fails; if
    that fails too, the staged data stays in the temp file rather than be deleted. A path
    longer than the system allows (Windows' long paths off) is PATH_TOO_LONG, and no folder
    made for it stays. `many`: one file of write_files' (`write_action`)."""
    action = write_action(path, if_exists, many=many)
    if action == "skipped":
        return action
    # shortcut: exists-then-replace can overwrite a file created in between; use os.link
    # for no-overwrite writes if two writers ever share a scope.
    made: list[Path] = []
    tmp = path.with_name(f".{path.name}.{new_id()}.tmp")
    wrote = False
    try:
        made = _mkdirs(files, path.parent)
        write(tmp)
        wrote = True
        os.replace(tmp, path)
    except BaseException as exc:
        kept = False
        if wrote and restore is not None:
            try:
                restore(tmp)
            except OSError:
                kept = True  # it is the only copy of the staged data
        if not kept:
            tmp.unlink(missing_ok=True)
        _undo_dirs(made)
        if busy := busy_error(exc, path.name):
            raise busy from exc
        if too_long := too_long_error(exc, path.name, tmp):
            raise too_long from exc
        raise
    return action


def too_long_error(exc: BaseException, name: str, *paths: Path) -> DeboxError | None:
    """PATH_TOO_LONG when `exc` failed because a path is longer than the system allows
    (`core.paths.path_too_long`: a deep folder while Windows' long paths are off): `name` is
    the file being written, `paths` the paths it made (the error's own are judged too)."""
    if not isinstance(exc, OSError):
        return None
    named = [p for p in (*paths, exc.filename, exc.filename2) if isinstance(p, str | os.PathLike)]
    if not (path_too_long(exc) or any(path_too_long(exc, p) for p in named)):
        return None
    return _err(
        ErrorCategory.RESOURCE,
        "PATH_TOO_LONG",
        f"{name} can't be written: its path is longer than the system allows",
        LONG_PATHS_HINT,
    )


def write_action(
    path: Path, if_exists: str, *, many: bool = False
) -> Literal["written", "overwritten", "skipped"]:
    """What a write to `path` does with `if_exists`, as `write_atomic` (and a dry run) decide
    it: FILE_EXISTS for a folder, and for a file with `fail`; a file is `skipped` with `skip`
    and `overwritten` with `overwrite`. NOT_A_FOLDER when a folder of the path is a file.
    One file's FILE_EXISTS offers free names; `many` files' (write_files: each at its own
    path, so none can take another name) say `if_exists` or an empty folder instead."""
    _no_file_on_the_way(path)
    if path.is_dir() or (path.exists() and if_exists == "fail"):
        folder = path.is_dir()
        raise _err(
            ErrorCategory.CONFLICT,
            "FILE_EXISTS",
            f"{path.name} already exists" + (" as a folder" if folder else ""),
            _exists_hint(path, folder, many),
        )
    if not path.exists():
        return "written"
    return "skipped" if if_exists == "skip" else "overwritten"


# what FILE_EXISTS tells write_files, whose files each keep their own path
MANY_EXIST_HINT = (
    "Pass if_exists='overwrite' to replace it or if_exists='skip' to keep it, or write into an "
    "empty folder."
)
MANY_FOLDER_HINT = (
    "A file can't replace a folder: move the folder out of the way, or write into an empty folder."
)


def _exists_hint(path: Path, folder: bool, many: bool) -> str:
    if many:
        return MANY_FOLDER_HINT if folder else MANY_EXIST_HINT
    stem, suffix = path.stem, path.suffix
    free = _free(stem, lambda n: path.with_name(n + suffix).exists())
    names = ", ".join(n + suffix for n in free)
    keep = (
        ""
        if folder
        else "Pass --if-exists overwrite (if_exists='overwrite') to replace it, "
        "--if-exists skip to keep it, or "
    )
    return f"{keep}use a free name: {names}."


def _no_file_on_the_way(path: Path) -> None:
    """NOT_A_FOLDER when the nearest part of `path` that exists is a file (`a.txt` for
    `a.txt/deeper/b.txt`): nothing can be made inside it. The message names the rest of the
    path, from that file on (`deeper/b.txt`)."""
    for parent in path.parents:
        if parent.exists():
            if parent.is_dir():
                return
            inside = path.relative_to(parent).as_posix()
            raise _err(
                ErrorCategory.CONFLICT,
                "NOT_A_FOLDER",
                f"{parent.name} is a file, not a folder: {inside} can't go inside it",
                f"Pick another folder for it, or move the file {parent.name} out of the way first.",
            )


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def not_this_session(message: str) -> DeboxError:
    return _err(
        ErrorCategory.PERMISSION,
        "SESSION_MISMATCH",
        message,
        "A session makes, discards and sweeps only its own temp scopes: pass its "
        "Dispatcher's session_id. The sweep removes another session's once it ends.",
    )


def _in_temp(
    cat: Cat, tenant: TenantContext, staged: str, session: str, what: str, depth: int
) -> Path:
    """`staged` resolved, at least `depth` parts inside the temp root (1: a temp scope's own
    folder), in a temp scope of `session`, else NOT_STAGED. Judged on the resolved path
    (links followed), so no link or `..` leads out of the temp scope. The scope's row's
    session decides, not the module it was made for: the plugin that writes the files is not
    the executor that made the scope."""
    try:
        path = Path(staged).resolve()
        rel = path.relative_to(temp_root(tenant).resolve())
    except (OSError, ValueError):
        rel = None
    row = (
        rel
        and len(rel.parts) >= depth
        and cat.one(
            "SELECT name, session_id FROM scopes WHERE kind = 'temp' AND name = ?", (rel.parts[0],)
        )
    )
    if not row:
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "NOT_STAGED",
            f"`staged` is not a {what} inside a temp scope",
            "A runtime call stages its files in its temp scope (its `temp` folder); copy "
            "anything else in with --from-file instead.",
        )
    if row["session_id"] != session:
        raise not_this_session(f"temp scope {row['name']} belongs to another session")
    return path


def staged_folder(cat: Cat, tenant: TenantContext, staged: str, session: str) -> Path:
    """`staged` as a folder of a temp scope of `session` (its own folder counts), resolved,
    else NOT_STAGED (storage.write_files)."""
    path = _in_temp(cat, tenant, staged, session, "folder", 1)
    if not path.is_dir():
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "NOT_STAGED",
            "`staged` is not a folder",
            "Stage the files in a folder of the call's temp scope, each at its name, and pass "
            "that folder.",
        )
    return path


def staged_in(folder: Path, name: str) -> Path:
    """The file `name` in `folder` (from staged_folder), judged on its resolved path, so no
    link or `..` leads out of the folder: NOT_STAGED, or FILE_NOT_FOUND when it is missing."""
    path = Path(os.path.realpath(folder / name))
    if not os.path.normcase(path).startswith(os.path.normcase(folder) + os.sep):
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "NOT_STAGED",
            f"the staged file {name!r} is not inside `staged`",
            "Give each name as a path inside the staged folder, without '..' or a link out of it.",
        )
    if not path.is_file():
        raise _err(
            ErrorCategory.NOT_FOUND,
            "FILE_NOT_FOUND",
            f"the staged file {name!r} does not exist",
            "Stage each file to write at its name in the staged folder before writing them.",
        )
    return path


def staged_file(cat: Cat, tenant: TenantContext, staged: str, session: str) -> Path:
    """`staged` as a file inside a temp scope's folder of `session`, else NOT_STAGED."""
    path = _in_temp(cat, tenant, staged, session, "file", 2)
    if path.is_dir():
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "NOT_STAGED",
            "`staged` is a folder, not a file",
            "Stage one file and pass its path; write each file of a folder separately.",
        )
    if not path.is_file():
        raise _err(
            ErrorCategory.NOT_FOUND,
            "FILE_NOT_FOUND",
            "the staged file does not exist",
            "Stage the file in the call's temp scope before writing it.",
        )
    return path


def move_error(exc: OSError, label: str, other: str) -> DeboxError | None:
    """What a refused move or rename of `label` means: files/ and temp/ on two disks
    (`other` is what it was moved to or from), or a file another program holds open."""
    if exc.errno == errno.EXDEV:
        return _err(
            ErrorCategory.RESOURCE,
            "MOVE_ACROSS_DEVICES",
            f"{label} is on another disk than {other}",
            "The tenant's files/ and temp/ must be on one disk: move the folder (or "
            "mount) back onto it, or copy the data out by hand.",
        )
    return busy_error(exc, label)


def busy_error(
    exc: BaseException, name: str, hint: str | None = None, codes: tuple[int, ...] = (5, 32)
) -> DeboxError | None:
    """Windows refuses to replace or move a file another program holds open; `hint` replaces
    the default fix when the caller knows a better one, and `codes` are the Windows errors
    that mean "busy" to the caller (access denied, 5, is one for most callers). A file held
    open (`held_open`: a sharing or lock violation, also as Python's open() reports it, with
    no Windows error) is busy to every caller."""
    coded = isinstance(exc, PermissionError) and getattr(exc, "winerror", None) in codes
    if coded or held_open(exc):
        return _err(
            ErrorCategory.RESOURCE,
            "RESOURCE_BUSY",
            f"{name} is open in another program",
            hint
            or "Close the program using it and retry (Excel, an editor, a notebook, a DuckDB "
            "or Delta handle).",
        )
    return None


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


def lake_toml_drift(cat: Cat, files: Path) -> list[dict[str, Any]]:
    """The lakes (`scope`, `alias`) whose `lake.toml` is missing, unreadable, or names
    another alias or classification than the scope's row; `storage mark` rewrites it. A
    lake whose folder is gone is not listed: there is no folder to write it into."""
    rows = cat.rows(
        "SELECT name, alias, classification FROM scopes WHERE kind = 'lake' ORDER BY name"
    )
    drifted = []
    for row in rows:
        root = folder(files, row["name"])
        if not root.is_dir():
            continue
        mirror = _read_lake_toml(root / LAKE_TOML)
        if mirror is None or any(mirror.get(k) != row[k] for k in ("alias", "classification")):
            drifted.append({"scope": row["name"], "alias": row["alias"]})
    return drifted


def _read_lake_toml(path: Path) -> dict[str, Any] | None:
    """The file's keys; None when it is missing or not UTF-8 TOML (ValueError covers both
    a decode error and a TOML error)."""
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except (OSError, ValueError):
        return None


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
    *,
    caller: str | None = None,
    reserved: Mapping[str, str] = MappingProxyType({}),
    register: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """`register(row)` runs for each new scope row (parents first) before the commit; if it
    raises, the rows roll back and the folder is undone."""
    check_scope(name)
    check_kind_allowed(kind, name, caller)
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
        check_not_owned(cat, name, caller)
        check_reserved(cat, files, name, caller, reserved)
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
        parents = _insert_parents(cat, name, now)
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
                LAKE_OWNER if kind == "lake" else ENV_OWNER if kind in ENV_KINDS else None,
                now,
                now,
            ),
        )
        row = get(cat, name)
        adopted = root.is_dir()
        made = _mkdirs(files, root)
        undo = None
        extra: dict[str, Any] = {}
        try:
            root.chmod(0o700)
            if kind == "lake":
                _write_lake_toml(files, row)
            if isinstance(cfg, ProjectConfig):
                extra, undo = projects.scaffold(root, name, cfg)
                cat.execute(
                    "INSERT INTO project_state (scope, scaffold_commit) VALUES (?, ?)",
                    (name, extra["scaffold_commit"]),
                )
                if cfg.secrets:
                    extra["note"] = "; ".join(
                        [
                            *([extra["note"]] if "note" in extra else []),
                            "its secrets run only once approved: debox storage "
                            f"approve_secrets {name}",
                        ]
                    )
            for new in (*parents, name) if register else ():
                register(get(cat, new))
        except BaseException:
            if undo is not None:
                undo()
            (root / (LAKE_TOML + ".tmp")).unlink(missing_ok=True)
            _undo_dirs(made)
            raise
    report = {**describe(files, row), **extra}
    if adopted:
        note = "the folder already existed; its existing files now belong to this scope"
        report["note"] = "; ".join(x for x in (note, extra.get("note")) if x)
        return {**report, "adopted": True}
    return report


def show(cat: Cat, files: Path, name: str) -> dict[str, Any]:
    """The scope's row, its effective `level` (`scope_level`) and its child scopes."""
    row = get(cat, name)
    children = [r["name"] for r in _subtree(cat, name) if r["name"] != name]
    return {**describe(files, row), "level": scope_level(cat, name), "children": children}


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
    rows = cat.rows(
        sql + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY name", args
    )
    # next to the raw `classification`: the strictest over the scope and its ancestors, from
    # one read of every scope (a listed scope's ancestors may be filtered out of `rows`)
    own = {
        r["name"]: r["classification"] for r in cat.rows("SELECT name, classification FROM scopes")
    }
    return [{**r, "level": _level_from(own, r["name"])} for r in rows]


def mark(
    cat: Cat,
    files: Path,
    name: str,
    changes: Mapping[str, Any],
    *,
    caller: str | None = None,
) -> dict[str, Any]:
    _check_text(changes.get("purpose"), "purpose")
    with cat.transaction():
        row = get(cat, name)
        check_not_temp(row, "marking")
        check_not_owned(cat, name, caller, whole_lake_ok=True)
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
    caller: str | None = None,
    reserved: Mapping[str, str] = MappingProxyType({}),
) -> dict[str, Any]:
    """Move a scope and its children to `new`: rows and folder together, or neither.
    `under` is set for `move` (hints and the did-you-mean note), None for `rename`."""
    found = cat.one("SELECT name, kind FROM scopes WHERE name = ?", (name,))
    if found:  # first: a temp scope's moved name (work/<ID>) would only be INVALID_NAME
        check_not_temp(found, "renaming or moving")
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
    check_not_owned(cat, name, caller, whole_lake_ok=True)
    check_not_owned(cat, new, caller)
    check_reserved(cat, files, new, caller, reserved)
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
        near = difflib.get_close_matches(under, _suggestable(cat), n=1)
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
