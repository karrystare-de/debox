from __future__ import annotations

import os
from pathlib import Path

import debox_echo
from debox.core.config import ModuleConfig
from debox.runtime import Dispatcher, NullRunStore


def test_echo_plugin_registers():
    d = Dispatcher(None, {}, NullRunStore())
    d.register(debox_echo.MODULE)
    (op,) = (o for o in d.operations() if o.name == "echo.say")
    assert op.runs_in == "runtime"
    assert op.module == "echo"
    assert debox_echo.MODULE.config_cls is ModuleConfig


def test_plugin_tests_get_a_temporary_home(tmp_path):
    # The root conftest.py gives plugin tests the same isolation as tests/.
    assert Path(os.environ["DEBOX_HOME"]).is_relative_to(tmp_path)
    assert "DEBOX_TENANT" not in os.environ
