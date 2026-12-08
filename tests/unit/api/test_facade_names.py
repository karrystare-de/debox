"""Facade method names: an operation's suffix, with a trailing underscore when the suffix is a
Python keyword (`vault.import` is `s.vault.import_`); the CLI and the op name stay as they are."""

from __future__ import annotations

import inspect

import pytest

from debox.api import facade_for
from debox.core.config import ModuleConfig
from debox.dispatch import Handler, ModuleSpec, Outcome, Request


def _op(op: str) -> type[Handler]:
    class Op(Handler):
        """Do something."""

        name = f"kw.{op}"
        module = "kw"
        safety_tier = "S0"

        def on_handle(self, request: Request) -> Outcome:
            return Outcome()

    return Op


KW = ModuleSpec("kw", ModuleConfig, tuple(_op(o) for o in ("import", "class", "list", "show")))


def test_a_keyword_suffix_gets_a_trailing_underscore():
    calls = []
    facade = facade_for(KW, lambda op, **k: calls.append((op, k)))["kw"]
    assert {"import_", "class_", "list", "show"} <= set(dir(facade))
    assert facade.import_.__name__ == "import_" and facade.class_.__name__ == "class_"
    facade.import_()
    facade.class_()
    facade.list()  # a builtin's name, not a keyword: kept
    assert [op for op, _ in calls] == ["kw.import", "kw.class", "kw.list"]
    assert "import_(" in repr(facade)


def test_the_keyword_itself_suggests_the_method():
    facade = facade_for(KW, lambda *a, **k: None)["kw"]
    with pytest.raises(AttributeError, match="'import_'"):
        getattr(facade, "import")
    assert inspect.signature(facade.import_).parameters == {}


class Wrapped:
    """A module's own facade around the generic one (`ModuleSpec.facade`)."""

    def __init__(self, generic):
        self.generic = generic

    def __getattr__(self, name):
        return getattr(self.generic, name)

    def __getitem__(self, key):
        return self.generic.show(key=key)


def test_a_module_wraps_its_own_group_facade():
    class Other(_op("list")):
        name = "kwextra.list"

    calls = []
    spec = ModuleSpec("kw", ModuleConfig, (*KW.handlers, Other), facade=Wrapped)
    facades = facade_for(spec, lambda op, **k: calls.append((op, k)))
    assert isinstance(facades["kw"], Wrapped)  # the module's own group only
    assert not isinstance(facades["kwextra"], Wrapped)
    facades["kw"]["x"]
    facades["kw"].list()  # the generic methods still answer
    assert calls == [("kw.show", {"key": "x"}), ("kw.list", {})]


def test_a_facade_makes_rows_for_a_module_that_shapes_a_report_itself():
    from debox.api import Rows

    facade = facade_for(KW, lambda op, **k: None)["kw"]
    rows = facade.as_rows([{"a": 1}, {"a": 2}], "the result")
    assert isinstance(rows, Rows) and rows.result == "the result" and rows[1] == {"a": 2}
    assert "as_rows" not in facade._names  # not an operation
