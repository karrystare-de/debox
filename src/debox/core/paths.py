"""Where a path lies relative to DEBOX_HOME, decided by file identity (os.path.samefile)
and on-disk names, never by spelling: on a case-insensitive volume `.../SCRATCH/home` or
`TENANTS/` are the same folders as their lower-case originals."""

from __future__ import annotations

import errno
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from debox.core.errors import DeboxError, ErrorCategory

Area = Literal[
    "outside", "above", "home", "tenants", "tenant", "own", "catalogs", "files", "temp"
]  # fmt: skip
OWN_AREAS = ("catalogs", "files", "temp")
# A lake's folder holds its tables, the file storage writes so the folder describes itself,
# and what file browsers leave in any folder. Storage writes the first; the dataset doctor
# knows them all, and a plugin may not import storage.
LAKE_TOML = "lake.toml"
OS_LITTER = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})

MAX_PATH = 260  # Windows' limit on a path, unless long paths are enabled
LONG_PATHS_HINT = (
    "Windows limits paths to 260 characters: enable long paths (as administrator: reg add "
    "HKLM\\SYSTEM\\CurrentControlSet\\Control\\FileSystem /v LongPathsEnabled /t REG_DWORD "
    "/d 1 /f, then sign in again), or set DEBOX_HOME to a shorter folder, e.g. C:\\debox."
)


def path_too_long(exc: OSError, path: str | os.PathLike[str] | None = None) -> bool:
    """Whether `exc` failed because a path is too long: Windows' "filename or extension is
    too long" (206), a name too long on POSIX, or Windows' "path not found" (3) for a `path`
    past MAX_PATH, which is what a deep folder gives while long paths are off."""
    winerror = getattr(exc, "winerror", None)
    if winerror == 206 or exc.errno == errno.ENAMETOOLONG:
        return True
    return winerror == 3 and path is not None and len(os.fspath(path)) >= MAX_PATH


WIN_HELD_OPEN = (32, 33)  # Windows' sharing and lock violations; access denied (5) is not one


def held_open(exc: BaseException) -> bool:
    """Whether `exc` is Windows refusing a file another program holds open: a sharing or a
    lock violation (Excel holds a file it shows with no sharing). Python's open() reports
    those as errno 13 alone, as it reports access denied, so a PermissionError without its
    Windows error that names a file asks Windows again, opening the file for reading."""
    if not isinstance(exc, PermissionError):
        return False
    winerror = getattr(exc, "winerror", None)
    if winerror is None and sys.platform == "win32" and isinstance(exc.filename, str):
        winerror = _open_error(exc.filename)
    return winerror in WIN_HELD_OPEN


def _open_error(path: str) -> int | None:
    """The Windows error that opening `path` for reading, sharing it every way, gives now;
    None when it opens."""
    import _winapi  # Windows' own CreateFile, which keeps the Windows error

    share_all = 1 | 2 | 4  # FILE_SHARE_READ, FILE_SHARE_WRITE and FILE_SHARE_DELETE
    try:
        handle = _winapi.CreateFile(
            path, _winapi.GENERIC_READ, share_all, 0, _winapi.OPEN_EXISTING, 0, 0
        )
    except OSError as exc:
        return getattr(exc, "winerror", None)
    _winapi.CloseHandle(handle)
    return None


@dataclass(frozen=True)
class Place:
    area: Area  # above: the path holds DEBOX_HOME; tenant: another tenant's folder
    tenant: str | None = None
    rest: str = ""  # posix path below the matched folder, in on-disk names


def _same(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def case_insensitive(folder: Path) -> bool:
    """Whether the volume holding `folder` ignores case. The probe only works for an
    existing folder whose name has letters (it looks up the name in the other case)."""
    swapped = folder.parent / folder.name.swapcase()
    return swapped.exists() and _same(swapped, folder)


def same_name_key(name: str) -> str:
    """`name` as the file system compares it where case does not matter (Windows, macOS),
    else unchanged. A key for "is this the same file" when no volume is at hand to probe,
    e.g. a grant's one-effect-per-file rule; storage itself asks the volume (`case_insensitive`)."""
    return name.casefold() if sys.platform in ("win32", "darwin") else name


Listing = dict[Path, frozenset[str]]  # per-call cache of folder listings


def _disk_name(parent: Path, name: str, cache: Listing) -> str:
    """`name`'s spelling on disk inside `parent` (it exists); only asked on a
    case-insensitive volume, where the given spelling may differ."""
    if parent not in cache:
        try:
            cache[parent] = frozenset(os.listdir(parent))
        except OSError:
            cache[parent] = frozenset()
    entries = cache[parent]
    if name in entries:
        return name
    folded = name.casefold()
    for entry in sorted(entries):
        if entry.casefold() == folded and _same(parent / entry, parent / name):
            return entry
    return name


def _eq(a: str, b: str, insensitive: bool) -> bool:
    return a.casefold() == b.casefold() if insensitive else a == b


def locate(home: Path, own: str, path: Path, cache: Listing | None = None) -> Place:
    """The area `path` (links followed) lies in, for the tenant `own`. Pass the same
    `cache` for many paths (copying a folder) so each folder is listed once."""
    cache = {} if cache is None else cache
    real = Path(path).resolve()
    tail: list[str] = []  # missing parts, outermost first, as given
    cur = real
    while not cur.exists() and cur != cur.parent:
        tail.insert(0, cur.name)
        cur = cur.parent
    if not home.exists():
        return Place("outside")
    if not tail and any(_same(h, cur) for h in (home, *home.parents)):
        return Place("home" if _same(home, cur) else "above")
    for anc in (cur, *cur.parents):
        if _same(anc, home):
            # Probe a lettered folder that exists once a tenant does; home is the fallback.
            probe = home / "tenants" if (home / "tenants").is_dir() else home
            insensitive = case_insensitive(probe)
            names, d = [], anc
            for part in cur.relative_to(anc).parts:
                names.append(_disk_name(d, part, cache) if insensitive else part)
                d = d / names[-1]
            return _interpret([*names, *tail], own, insensitive)
    return Place("outside")


Reach = Literal["outside", "files", "state"]


def other_tenant_error(label: str, own: str) -> DeboxError:
    """OTHER_TENANT_PATH: `label` (the path as the caller gave it) is in another tenant's
    folder; one text wherever a path is checked."""
    return DeboxError(
        ErrorCategory.PERMISSION,
        "OTHER_TENANT_PATH",
        f"{label} is in another tenant's folder",
        f"Open a session for that tenant; this one is {own!r}.",
    )


def tenant_area(
    home: Path, own: str, path: Path, label: str, cache: Listing | None = None
) -> tuple[Reach, str]:
    """Where `path` (links followed) lies for the tenant `own`, and the rest below that
    area: `outside` DEBOX_HOME, this tenant's `files`, or debox's own `state` (catalogs,
    temp, the home and tenants folders, anything holding them). Another tenant's folder is
    refused (OTHER_TENANT_PATH, naming `label`). copy_in and `outside=` reads both ask it."""
    place = locate(home, own, path, cache)
    if place.area == "tenant":
        raise other_tenant_error(label, own)
    if place.area in ("outside", "files"):
        return place.area, place.rest
    return "state", place.rest


def _interpret(names: list[str], own: str, insensitive: bool) -> Place:
    if not names or not _eq(names[0], "tenants", insensitive):
        return Place("home", rest="/".join(names))
    if len(names) == 1:
        return Place("tenants")
    tenant, rest = names[1], names[2:]
    if not _eq(tenant, own, insensitive):
        return Place("tenant", tenant, "/".join(rest))
    for area in OWN_AREAS:
        if rest and _eq(rest[0], area, insensitive):
            return Place(area, own, "/".join(rest[1:]))
    return Place("own", own, "/".join(rest))
