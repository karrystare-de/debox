"""The dataset module's Python face: s.dataset["alias.table"] and debox.Datasets."""

from __future__ import annotations

import pytest
from plugins.dataset.tests.dataset_helpers import (
    ok,
    orders,
    write,
)

import debox_dataset


def test_the_facade_reads_a_table_by_name(s):
    from debox.api import Item, OperationError

    ok(write(s, "sales.orders", orders()))
    ok(write(s, "sales.orders", orders(1)))
    assert s.dataset["sales.orders"].num_rows == 3  # the latest version
    assert s.dataset["sales.orders@0"].equals(orders())
    with pytest.raises(OperationError) as e:
        s.dataset["sales.order"]
    assert e.value.code == "TABLE_NOT_FOUND" and "sales.orders" in e.value.hint
    with pytest.raises(TypeError, match="alias.table"):
        s.dataset[0]
    made = s.dataset.write(table="sales.new", value=orders())
    assert isinstance(made, Item) and made["created"] is True
    assert [t["table"] for t in s.dataset.tables()] == ["sales.new", "sales.orders"]
    assert {"write", "fetch_all", "tables", "drop", "restore"} <= set(dir(s.dataset))
    assert '["alias.table"]' in repr(s.dataset) and "write(" in repr(s.dataset)
    with pytest.raises(AttributeError, match="'write'"):
        _ = s.dataset.wirte


def test_debox_datasets(s, monkeypatch):
    import debox

    ok(write(s, "sales.orders", orders()))
    assert debox.Datasets is debox.Datasets and debox.Datasets.__module__ == "debox"
    ds = debox.Datasets(session=s)
    assert ds["sales.orders"].equals(orders())
    ds.write(table="sales.orders", value=orders(1))
    assert ds.fetch_all(table="sales.orders").num_rows == 3
    ds.close()  # a session it was given stays open
    assert s.dataset["sales.orders"].num_rows == 3

    monkeypatch.setenv("DEBOX_TENANT", "t")
    with debox.Datasets() as own:  # its own session, debox.session(): closed with it
        assert [t["table"] for t in own.tables()] == ["sales.orders"]
        opened = own.session
    assert opened is not s and not opened._finalizer.alive
    assert "Datasets" in dir(debox)


def test_the_facades_signatures_are_the_operations_params(s):
    import inspect

    import debox
    from debox.core.params import describe

    for facade in (s.dataset, debox.Datasets(session=s)):
        for handler in debox_dataset.MODULE.handlers:
            if handler.hidden:  # module-only: no method on a facade
                assert not hasattr(facade, handler.name.partition(".")[2]), handler.name
                continue
            method = getattr(facade, handler.name.partition(".")[2])
            names = list(inspect.signature(method).parameters)
            want = [f.name for f in describe(handler.params_cls)]
            assert names == want + (["value"] if handler.takes_value else []), handler.name


class _Missing:
    """A meta-path finder: importing `name` fails as if `missing` were not installed."""

    def __init__(self, name: str, missing: str) -> None:
        self.name, self.missing = name, missing

    def find_spec(self, name, path=None, target=None):
        if name == self.name:
            raise ModuleNotFoundError(f"No module named {self.missing!r}", name=self.missing)
        return None


def test_debox_datasets_says_how_to_install_only_a_missing_plugin(monkeypatch):
    """`debox.Datasets` without the dataset plugin says how to get it; any other import error
    from inside the plugin goes through as it was, with its cause, never as that hint."""
    import sys

    import debox

    monkeypatch.delitem(vars(debox), "Datasets", raising=False)  # made afresh below
    monkeypatch.delitem(sys.modules, "debox_dataset.facade")
    monkeypatch.setattr(sys, "meta_path", [_Missing("debox_dataset.facade", "pyarrow")])
    with pytest.raises(ModuleNotFoundError) as e:
        debox.Datasets  # noqa: B018
    assert e.value.name == "pyarrow"

    monkeypatch.delitem(sys.modules, "debox_dataset")  # the plugin is not installed
    monkeypatch.setattr(sys, "meta_path", [_Missing("debox_dataset", "debox_dataset")])
    with pytest.raises(AttributeError, match="uv sync --extra main"):
        debox.Datasets  # noqa: B018
    assert "Datasets" not in vars(debox)
