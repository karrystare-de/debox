"""Facade method names: an operation's suffix, with a trailing underscore when the suffix is a
Python keyword (`vault.import` is `s.vault.import_`); the CLI and the op name stay as they are."""

from __future__ import annotations

import inspect

import pytest

from debox.api import facade_for
from debox.core.config import ModuleConfig
from debox.runtime import Handler, ModuleSpec, Outcome, Request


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
