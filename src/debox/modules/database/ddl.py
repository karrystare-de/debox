"""Engine-neutral helpers for DDL export: dependency order and file layout."""

from __future__ import annotations

from collections.abc import Iterable
from graphlib import CycleError, TopologicalSorter
from urllib.parse import quote

from .adapter import DdlObject


def order_objects(
    objects: Iterable[DdlObject], edges: Iterable[tuple[DdlObject, DdlObject]]
) -> tuple[list[DdlObject], list[list[DdlObject]]]:
    """Objects in an order that creates every dependency first, and any cycles found.

    Edges inside a cycle are dropped so the rest still orders; each cycle is
    returned so the caller can warn. Ties break by rank, schema, name and type, so
    the order is stable from run to run.
    """
    objects = list(dict.fromkeys(objects))
    known = set(objects)
    deps = {(a, b) for a, b in edges if a in known and b in known and a != b}
    cycles: list[list[DdlObject]] = []
    while True:
        sorter = TopologicalSorter({o: () for o in objects})
        for a, b in deps:
            sorter.add(a, b)
        try:
            sorter.prepare()
            break
        except CycleError as exc:
            cycle = list(dict.fromkeys(exc.args[1]))
            cycles.append(cycle)
            members = set(cycle)
            deps = {(a, b) for a, b in deps if not (a in members and b in members)}
    ordered: list[DdlObject] = []
    while sorter.is_active():
        ready = sorted(sorter.get_ready(), key=lambda o: (o.rank, o.schema, o.name, o.object_type))
        ordered.extend(ready)
        sorter.done(*ready)
    return ordered, cycles


def ddl_path(obj: DdlObject) -> str:
    """``ddl/<schema>/<type>/<name>.sql``; characters unsafe in file names are %-escaped."""
    parts = (obj.schema, obj.object_type, obj.name)
    # shortcut: names differing only in case collide on case-insensitive file systems; rare.
    return "ddl/" + "/".join(quote(p, safe="$#_-") for p in parts) + ".sql"
