"""Shared helpers for the storage tests of trash, search and copy_in (imported by name:
pytest puts this folder on sys.path). Not a conftest.py: a second module named `conftest`
replaces tests/unit/conftest.py in sys.modules and breaks its type hints."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from debox.contracts import Status
from debox.core.config import ModuleConfig
from debox.core.params import Params
from debox.core.tenant import debox_home, resolve_tenant
from debox.dispatch import Dispatcher, Handler, ModuleSpec, NullRunStore, Outcome, Request
from debox.storage import MODULE
from debox.tenants import service


@dataclass(frozen=True, kw_only=True)
class CallParams(Params):
    op: str = field(metadata={"help": "Operation."})
    args: dict[str, Any] = field(default_factory=dict, metadata={"help": "Its params."})


def fake_module(name: str) -> ModuleSpec:
    """A module whose `<name>.call` child-dispatches a storage op, so `caller` is real."""

    class Call(Handler):
        module = name
        params_cls = CallParams
        safety_tier = "S1"

        def on_handle(self, request: Request) -> Outcome:
            p = request.params
            res = self.context.dispatch(p.op, value=request.value, **p.args)
            return Outcome(report=res.report)

    Call.name = f"{name}.call"
    return ModuleSpec(name, ModuleConfig, (Call,), owns_scope=True)


def runtimes_module() -> ModuleSpec:
    """The executor's stand-in: `runtimes.call` child-dispatches a storage op (`staged` is
    for modules, not for people) and passes the whole result on, errors included."""

    class Call(Handler):
        name = "runtimes.call"
        module = "runtimes"
        params_cls = CallParams
        safety_tier = "S1"

        def on_handle(self, request: Request) -> Outcome:
            p = request.params
            res = self.context.dispatch(p.op, value=request.value, check=False, **p.args)
            return Outcome(res.status, res.report, res.warnings, res.errors)

    return ModuleSpec("runtimes", ModuleConfig, (Call,))


def files() -> Path:
    return debox_home() / "tenants/acme/files"


def ok(res):
    assert res.status is Status.SUCCESS, res.errors
    return res.report


def err(res, code):
    assert res.status is Status.FAILED and res.errors[0].code == code, res.errors
    assert res.errors[0].hint
    return res.errors[0]


def as_(d, who, op, value=None, **args):
    return d.dispatch(f"{who}.call", value=value, op=op, args=args)


def lake_table(d, lake: str = "sales", table: str = "orders") -> Path:
    """A lake with one table folder written by its owner, as dataset would."""
    ok(d.dispatch("storage.create", scope=lake, kind="lake"))
    path = Path(
        ok(as_(d, "dataset", "storage.path", scope=lake, relative=table, write=True))["path"]
    )
    path.mkdir()
    (path / "part-0.parquet").write_bytes(b"PAR1data")
    return path


@pytest.fixture(name="make_d")
def make_d_fixture():
    """A dispatcher for tenant acme with storage, a fake pipeline and a fake dataset."""
    made = []

    def make(**configs):
        if not (debox_home() / "tenants" / "acme").exists():
            service.create(debox_home(), "acme")
        disp = Dispatcher(resolve_tenant(debox_home(), "acme"), configs, NullRunStore())
        disp.register(MODULE)
        disp.register(fake_module("pipeline"))
        disp.register(fake_module("dataset"))
        made.append(disp)
        return disp

    yield make
    for disp in made:
        disp.close()


@pytest.fixture(name="d")
def d_fixture(make_d):
    return make_d()
