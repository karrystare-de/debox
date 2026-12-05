from debox.modules.database import DdlObject
from debox.modules.database.ddl import ddl_path, order_objects


def obj(name, kind="TABLE", rank=1):
    return DdlObject("APP", kind, name, rank)


def test_dependencies_come_first_and_ties_break_by_rank_then_name():
    seq, parent, child = obj("SEQ", "SEQUENCE", 0), obj("PARENT"), obj("A_CHILD")
    view, index = obj("V", "VIEW", 3), obj("IX", "INDEX", 2)
    ordered, cycles = order_objects(
        [view, index, child, parent, seq],
        [(child, parent), (view, child), (index, child), (view, obj("UNLISTED"))],
    )
    assert ordered == [seq, parent, child, index, view]
    assert cycles == []


def test_cycles_are_reported_and_the_rest_still_orders():
    a, b, c = obj("A", "VIEW", 3), obj("B", "VIEW", 3), obj("C")
    ordered, cycles = order_objects([a, b, c], [(a, b), (b, a), (a, c)])
    assert ordered[0] == c and set(ordered[1:]) == {a, b}
    assert [set(cycle) for cycle in cycles] == [{a, b}]


def test_paths_escape_unsafe_names():
    assert ddl_path(DdlObject("APP", "TABLE", "T$1#")) == "ddl/APP/TABLE/T$1#.sql"
    assert ddl_path(DdlObject("APP", "TABLE", "a/b:c")) == "ddl/APP/TABLE/a%2Fb%3Ac.sql"
