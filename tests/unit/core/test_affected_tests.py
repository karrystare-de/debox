from __future__ import annotations

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "affected_tests", Path(__file__).parents[3] / "scripts" / "affected_tests.py"
)
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)


def ANY(_p):
    return True


def test_affected_module_change():
    assert mod.affected(["src/debox/notebook/x.py"], exists=ANY) == ["tests/unit/notebook"]


def test_affected_module_tests_change():
    assert mod.affected(["tests/unit/storage/test_a.py"], exists=ANY) == ["tests/unit/storage"]


def test_affected_core_change_runs_all():
    # without tests/e2e, whether the checkout has it or not (its own tests cover it)
    none = {"plugin_tests": list, "exists": {"tests/unit"}.__contains__}
    assert mod.affected(["src/debox/core/catalog.py", "src/debox/storage/x.py"], **none) == [
        "tests/unit"
    ]
    assert mod.affected(["conftest.py"], **none) == ["tests/unit"]
    assert mod.affected(["pyproject.toml"], **none) == ["tests/unit"]


def test_affected_docs_only_runs_none():
    assert mod.affected(["docs/a.md", "README.md"]) == []


def test_affected_root_files_run_all():
    assert mod.affected(["src/debox/__init__.py"], exists=ANY, plugin_tests=list) == ["tests/unit"]
    assert mod.affected(["src/debox/cli.py"], exists=ANY, plugin_tests=list) == ["tests/unit"]


def test_affected_scripts_run_core():
    assert mod.affected(["scripts/affected_tests.py"], exists=ANY) == ["tests/unit/core"]


def test_affected_skips_missing_paths_and_falls_back():
    only = {"tests/unit", "tests/unit/a"}.__contains__
    assert mod.affected(["src/debox/a/x.py", "tests/unit/gone/t.py"], exists=only) == [
        "tests/unit/a"
    ]
    assert mod.affected(["src/debox/nomodule/x.py"], exists=only) == ["tests/unit"]
    assert mod.affected(["tests/unit/a/test_deleted.py"], exists=only) == ["tests/unit/a"]


def test_affected_tests_unit_root_file_runs_all():
    assert mod.affected(["tests/unit/conftest.py"], exists=ANY, plugin_tests=list) == ["tests/unit"]


def test_base_is_main():
    # Work branches are cut from main and merge back into it (the rewrite branch merged, #116),
    # so a change is measured from where it left main.
    assert mod.BASE == "main"


def test_affected_plugin_change():
    assert mod.affected(["plugins/db/src/debox_db/x.py"], exists=ANY) == ["plugins/db/tests"]
    assert mod.affected(["plugins/db/tests/test_a.py"], exists=ANY) == ["plugins/db/tests"]
    assert mod.affected(["plugins/db/README.md"], exists=ANY) == ["plugins/db/tests"]


def test_affected_core_change_runs_all_and_plugins():
    plugins = ["plugins/db/tests", "plugins/echo/tests"]
    got = mod.affected(["src/debox/core/catalog.py"], exists=ANY, plugin_tests=lambda: plugins)
    assert got == ["plugins/db/tests", "plugins/echo/tests", "tests/unit"]


def test_affected_storage_change_adds_e2e():
    got = mod.affected(["src/debox/storage/x.py"], exists=ANY)
    assert got == ["tests/e2e", "tests/unit/storage"]
    got = mod.affected(["src/debox/runtimes/x.py"], exists=ANY)
    assert "tests/e2e" in got


def test_affected_e2e_only_when_it_exists():
    got = mod.affected(["src/debox/storage/x.py"], exists=lambda p: p != "tests/e2e")
    assert got == ["tests/unit/storage"]


def test_affected_lockfile_runs_everything():
    plugins = ["plugins/echo/tests"]
    got = mod.affected(["uv.lock"], exists=ANY, plugin_tests=lambda: plugins)
    assert got == ["plugins/echo/tests", "tests/e2e", "tests/unit"]


def test_no_base_selects_what_a_core_change_selects():
    plugins = ["plugins/echo/tests"]
    core = mod.affected(["src/debox/core/catalog.py"], exists=ANY, plugin_tests=lambda: plugins)
    assert mod.everything_selection(exists=ANY, plugin_tests=lambda: plugins) == core
    assert core == ["plugins/echo/tests", "tests/unit"]
