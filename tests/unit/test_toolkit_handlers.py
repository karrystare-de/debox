from __future__ import annotations

import sys

import pytest

from debox.cli import main as debox_main
from debox.contracts import ErrorCategory, Status
from debox.handlers import build_dispatcher
from debox.runtime import HandlerContext, HandlerError, HandlerState
from debox.toolkit.handlers import ToolkitFetch, ToolkitList


def test_operations_registered(tmp_path, monkeypatch):
    with build_dispatcher() as d:
        assert {"toolkit.list", "toolkit.show", "toolkit.fetch"} <= set(d.operations())
        assert d.safety_tier("toolkit.fetch") == "S0"


def test_list_through_dispatcher(tmp_path, monkeypatch):
    with build_dispatcher() as d:
        out = d.dispatch("toolkit.list", {})
    assert out.result.status == Status.SUCCESS
    assert "oracle" in [t["name"] for t in out.report["tools"]]
    assert out.result.metrics["tools"] >= 1


def test_show_through_dispatcher(tmp_path, monkeypatch):
    with build_dispatcher() as d:
        out = d.dispatch("toolkit.show", {"name": "oracle", "file": "pyproject.toml"})
    assert out.result.status == Status.SUCCESS and "[tool.kit]" in out.report["content"]


def test_fetch_through_dispatcher_returns_artifact(tmp_path, monkeypatch):
    with build_dispatcher() as d:
        out = d.dispatch("toolkit.fetch", {"name": "oracle", "out_dir": str(tmp_path)})
    assert out.result.status == Status.SUCCESS
    assert out.result.artifacts[0].path.endswith("oracle-slim.zip")
    assert out.result.metrics["files"] == 3


def test_unknown_tool_is_invalid_input(tmp_path, monkeypatch):
    with build_dispatcher() as d:
        out = d.dispatch("toolkit.fetch", {"name": "nope", "out_dir": str(tmp_path)})
    assert out.result.status == Status.FAILED
    assert out.result.errors[0].category == ErrorCategory.INVALID_INPUT
    assert out.result.errors[0].code == "UNKNOWN_TOOL"


def test_missing_out_dir_is_invalid_input(tmp_path, monkeypatch):
    with build_dispatcher() as d:
        out = d.dispatch("toolkit.fetch", {"name": "oracle"})
    assert out.result.errors[0].code == "MISSING_PARAM"


def test_missing_package_refuses_at_init(monkeypatch):
    monkeypatch.setitem(sys.modules, "debox_kit", None)
    monkeypatch.setitem(sys.modules, "debox_kit.api", None)
    h = ToolkitList()
    with pytest.raises(HandlerError) as e:
        h.init(HandlerContext())
    assert e.value.category == ErrorCategory.UNSUPPORTED
    assert "--extra toolkit" in e.value.message
    assert h.state == HandlerState.FAILED


def test_shutdown_after_failed_init_is_safe(monkeypatch):
    monkeypatch.setitem(sys.modules, "debox_kit", None)
    monkeypatch.setitem(sys.modules, "debox_kit.api", None)
    h = ToolkitFetch()
    with pytest.raises(HandlerError):
        h.init(HandlerContext())
    h.shutdown()
    assert h.state == HandlerState.FAILED


def test_cli_fetch_goes_through_dispatcher(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert debox_main(["toolkit", "fetch", "oracle"]) == 0
    assert (tmp_path / "dist" / "oracle-slim.zip").exists()


def test_cli_fetch_options_map_to_params(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert debox_main(["toolkit", "fetch", "oracle", "--mode", "fat"]) == 2
