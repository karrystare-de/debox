from __future__ import annotations

import inspect
import pickle
from typing import Literal

import pytest

import debox
from debox.api import Item, OperationError, Rows
from debox.core.errors import DeboxError
from debox.core.tenant import debox_home


def tenants(*names):
    with debox.session() as s:
        for n in names:
            s.tenant.create(name=n)


def test_session_bound_to_tenant(dummy, monkeypatch):
    tenants("acme")
    with debox.session() as s:  # the only tenant
        assert s.context.name == "acme" and s.context.root == debox_home() / "tenants/acme"
        assert s.echo.say(text="hi", color="red")["tenant"] == "acme"
    tenants("beta")
    with debox.session("beta", environment="dev") as s:
        assert s.context.name == "beta" and s.context.environment == "dev"
        assert s.run("echo.say", text="x", color="red").tenant == "beta"
    with debox.session() as s:  # two tenants, none chosen: tenant ops still work
        assert s.context is None
        assert len(s.tenant.list()) == 2
        with pytest.raises(OperationError) as e:
            s.echo.say(text="x", color="red")
        assert e.value.code == "TENANT_REQUIRED" and "acme, beta" in e.value.hint
    with pytest.raises(DeboxError) as e:
        debox.session("acmee")
    assert e.value.code == "TENANT_NOT_FOUND" and "acme" in e.value.hint
    monkeypatch.setenv("DEBOX_TENANT", "acme")
    with pytest.raises(DeboxError) as e:
        debox.session("beta")
    assert e.value.code == "TENANT_LOCKED"
    with pytest.raises(DeboxError) as e:
        debox.session(environment="Bad Env")
    assert e.value.code == "INVALID_NAME"


def test_session_with_no_tenants_runs_tenant_ops():
    with debox.session() as s:
        assert s.context is None
        item = s.tenant.create(name="demo")
        assert isinstance(item, Item) and item.name == "demo"
        rows = s.tenant.list()
        assert isinstance(rows, Rows) and rows[0]["name"] == "demo"


def test_unknown_config_and_facade_suggest(dummy):
    tenants("acme")
    with pytest.raises(DeboxError) as e:
        debox.session(ecko=object())
    assert e.value.code == "INVALID_CONFIG" and "echo" in e.value.hint
    with debox.session() as s, pytest.raises(AttributeError, match="echo"):
        s.ecko  # noqa: B018


def test_facade_signature_and_doc(dummy):
    tenants("acme")
    with debox.session() as s:
        say = s.echo.say
        sig = inspect.signature(say)
        assert list(sig.parameters) == [
            "text",
            "color",
            "times",
            "mode",
            "token",
            "display_name",
            "lake",
        ]
        assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in sig.parameters.values())
        assert sig.parameters["text"].default is inspect.Parameter.empty
        assert sig.parameters["times"].default == 1
        assert sig.parameters["mode"].annotation == Literal["loud", "soft"]
        assert say.__name__ == "say" and say.__doc__.startswith("Echo text back.")
        assert "times: How often." in say.__doc__
        assert "say" in dir(s.echo) and "echo" in dir(s)
        assert "say" in repr(s.echo)
        with pytest.raises(OperationError) as e:
            say(text="x", colour="red")
        assert e.value.code == "INVALID_PARAMS" and "color" in e.value.hint
        assert "hint:" in str(e.value)  # notebooks show the hint in the traceback
        assert e.value.result.status.value == "failed"
        assert pickle.loads(pickle.dumps(e.value)).code == "INVALID_PARAMS"


def test_run_returns_item_or_rows_and_warns(dummy):
    tenants("acme")
    with debox.session() as s:
        rows = s.run("echo.rows")
        assert isinstance(rows, Rows) and len(rows) == 3 and rows.result.ok
        with pytest.warns(UserWarning, match="ECHO_WARN"):
            s.echo.say(text="x", color="red", mode="loud")
        with pytest.raises(OperationError) as e:
            s.run("echo.say", text="@last", color="red")
        assert e.value.code == "NOT_AVAILABLE" and e.value.hint


def test_rows_repr_html_escapes():
    rows = Rows([{"name": "<b>&", "n": i} for i in range(60)])
    html = rows._repr_html_()
    assert "&lt;b&gt;&amp;" in html and "<b>&" not in html
    assert "(no rows)" in Rows([])._repr_html_()
    assert html.count("<tr>") == 51 and "10 more" in html  # header + 50 rows
    item = Item({"x": "<script>"})
    assert "&lt;script&gt;" in item._repr_html_() and "<script>" not in item._repr_html_()
    assert item.x == "<script>" and dict(item) == {"x": "<script>"}
    with pytest.raises(AttributeError):
        item.y  # noqa: B018
    assert "name" in repr(rows) and "<b>&" in repr(rows)


def test_a_previewed_report_shows_its_table_after_it():
    """`Previewed` (an operation that previews, files.show): the report, then the table,
    escaped in HTML; `to_arrow()` is the table; with none it is the report alone."""
    import pyarrow as pa

    from debox.api import Previewed

    table = pa.table({"name": ["<b>", "y"]})
    got = Previewed({"kind": "csv"}, preview=table)
    assert repr(got) == "kind: csv\n\nname\n<b>\ny" and got.to_arrow() is table
    assert got.kind == "csv" and dict(got) == {"kind": "csv"}
    html = got._repr_html_()
    assert html.count("<table>") == 2 and "&lt;b&gt;" in html and "<b>" not in html
    empty = Previewed({"kind": "csv"}, preview=table.slice(0, 0))
    assert repr(empty) == "kind: csv\n\nname\n(no rows)"
    alone = Previewed({"kind": "zip"})
    assert repr(alone) == "kind: zip" and alone.to_arrow() is None
    assert alone._repr_html_().count("<table>") == 1


def test_rows_to_arrow_and_pandas():
    rows = Rows([{"a": 1, "b": "x"}, {"a": 2, "b": "y"}])
    assert rows.to_arrow().num_rows == 2
    try:
        import pandas  # noqa: F401
    except ImportError:
        with pytest.raises(DeboxError) as e:
            rows.to_pandas()
        assert e.value.code == "NOT_INSTALLED" and "pandas" in e.value.hint
    else:
        assert len(rows.to_pandas()) == 2


def test_environment_without_tenant_warns():
    with pytest.warns(UserWarning, match="environment"), debox.session(environment="dev") as s:
        assert s.context is None


def test_group_clashing_with_session_attribute_refused(dummy, monkeypatch):
    from dataclasses import replace

    from debox import modules

    class Run(dummy.handlers[0]):
        name = "run.say"

    monkeypatch.setattr(modules, "MODULES", (replace(dummy, handlers=(Run,)),))
    with pytest.raises(DeboxError) as e:
        debox.session()
    assert e.value.code == "FACADE_NAME_CLASH"


def test_session_closes_when_dropped(dummy):
    import gc

    tenants("acme")
    s = debox.session()
    d = s.dispatcher
    del s
    gc.collect()
    assert d._closed
