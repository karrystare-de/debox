"""Where a path lies relative to DEBOX_HOME, decided by file identity (os.path.samefile)
and on-disk names, never by spelling: on a case-insensitive volume `.../SCRATCH/home` or
`TENANTS/` are the same folders as their lower-case originals."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Area = Literal[
    "outside", "above", "home", "tenants", "tenant", "own", "catalogs", "files", "temp"
]  # fmt: skip
OWN_AREAS = ("catalogs", "files", "temp")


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


def _disk_name(parent: Path, name: str) -> str:
    """`name`'s spelling on disk inside `parent` (it exists)."""
    try:
        entries = os.listdir(parent)
    except OSError:
        return name
    if name in entries:
        return name
    folded = name.casefold()
    for entry in entries:
        if entry.casefold() == folded and _same(parent / entry, parent / name):
            return entry
    return name


def _eq(a: str, b: str, insensitive: bool) -> bool:
    return a.casefold() == b.casefold() if insensitive else a == b


def locate(home: Path, own: str, path: Path) -> Place:
    """The area `path` (links followed) lies in, for the tenant `own`."""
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
            names, d = [], anc
            for part in cur.relative_to(anc).parts:
                names.append(_disk_name(d, part))
                d = d / names[-1]
            swapped = home.parent / home.name.swapcase()
            insensitive = swapped.exists() and _same(swapped, home)
            return _interpret([*names, *tail], own, insensitive)
    return Place("outside")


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
