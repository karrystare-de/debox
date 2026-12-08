"""The light part: table names (`alias.table@N`), lake lookup and the module's config."""

from __future__ import annotations

import pytest

from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch import FetchConfig
from debox_dataset.configs import DatasetConfig
from debox_dataset.refs import (
    TableRef,
    find_lake,
    locate,
    parse_table,
    table_names,
    table_not_found,
    visible_lakes,
)


def refused(text: str) -> DeboxError:
    with pytest.raises(DeboxError) as e:
        parse_table(text)
    assert e.value.hint, e.value.code
    return e.value


def test_a_table_is_alias_dot_name_with_an_optional_version():
    assert parse_table("sales.orders") == TableRef("sales", "orders")
    assert parse_table("sales.orders@3") == TableRef("sales", "orders", 3)
    assert parse_table("sales.orders@0").version == 0
    assert parse_table("sales.orders@3").name == "sales.orders"  # the name never has @N
    assert parse_table("2026_q3.big-one").table == "big-one"


def test_table_version_invalid():
    for text in ("sales.orders@abc", "sales.orders@", "sales.orders@-1", "sales.orders@1.5"):
        e = refused(text)
        assert (e.code, e.category) == ("TABLE_VERSION_INVALID", ErrorCategory.INVALID_INPUT)
        assert "sales.orders@3" in e.hint and "debox dataset history sales.orders" in e.hint


def test_a_name_without_a_lake_or_with_a_bad_table_is_refused():
    for text in ("sales", ".orders", "sales.", ""):
        e = refused(text)
        assert e.code == "INVALID_NAME" and "alias.table" in e.hint, text
    too_long = "sales." + "x" * 101
    for text in ("sales.Orders", "sales.a.b", "sales._x", "sales.con", "sales.a b", too_long):
        e = refused(text)
        assert e.code == "INVALID_NAME" and "a-z, 0-9" in e.hint, text


LAKES = [
    {"name": "work/sales", "kind": "lake", "alias": "sales"},
    {"name": "work/hr", "kind": "lake", "alias": "hr"},
]


def test_a_lake_is_found_by_its_alias_with_close_aliases_when_it_is_not():
    assert find_lake(LAKES, "hr")["name"] == "work/hr"
    with pytest.raises(DeboxError) as e:
        find_lake(LAKES, "sale")
    assert (e.value.code, e.value.category) == ("LAKE_NOT_FOUND", ErrorCategory.NOT_FOUND)
    assert "Did you mean `sales`?" in e.value.hint
    assert "debox storage list --kind lake" in e.value.hint
    with pytest.raises(DeboxError) as e:
        find_lake([], "sales")
    assert "debox storage create NAME --kind lake" in e.value.hint


def test_tables_are_the_lake_folders_with_a_delta_log(tmp_path):
    (tmp_path / "orders" / "_delta_log").mkdir(parents=True)
    (tmp_path / "customers" / "_delta_log").mkdir(parents=True)
    (tmp_path / "notes").mkdir()
    (tmp_path / "lake.toml").write_text("", encoding="utf-8")
    assert table_names(tmp_path) == ["customers", "orders"]
    assert table_names(tmp_path / "missing") == []
    e = table_not_found(TableRef("sales", "order"), tmp_path)
    assert (e.code, e.category) == ("TABLE_NOT_FOUND", ErrorCategory.NOT_FOUND)
    assert "Did you mean `sales.orders`?" in e.hint and "customers, orders" in e.hint
    empty = table_not_found(TableRef("sales", "order"), tmp_path / "missing")
    assert "no tables yet" in empty.hint and "dataset.write" in empty.hint


def test_a_table_is_keyed_by_its_lakes_scope_id_across_alias_and_name_changes(s):
    """A table's notes and contract are kept by (lake scope id, folder): the id `storage.list`
    reports, which an alias change (storage mark --alias) and a rename both keep."""

    def ask(operation: str, **params):
        return s.dispatch(operation, **params).raise_for_error().report

    (lake,) = ask("storage.list", kind="lake")["scopes"]
    found = locate(ask, parse_table("sales.orders"))  # a table that does not exist yet
    assert (found.lake_id, found.path.name) == (lake["id"], "orders")
    assert [v.lake_id for v in visible_lakes(ask)] == [lake["id"]]
    ask("storage.mark", scope="work/sales", alias="shop")
    assert locate(ask, parse_table("shop.orders")).lake_id == lake["id"]
    ask("storage.rename", scope="work/sales", new="store")
    moved = locate(ask, parse_table("shop.orders"))
    assert (moved.lake_id, moved.scope) == (lake["id"], "work/store")


def test_the_config_caps_the_rows_per_written_batch():
    config = DatasetConfig()
    assert isinstance(config, FetchConfig) and config.write_batch_rows == 100_000
    assert DatasetConfig.from_dict({"write_batch_rows": 5}).write_batch_rows == 5
    with pytest.raises(DeboxError) as e:
        DatasetConfig(write_batch_rows=0)
    assert e.value.code == "INVALID_CONFIG" and "write_batch_rows" in e.value.hint
    assert config.sample_rows == 20  # the rows a check's report keeps per rule
