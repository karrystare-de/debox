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
    assert mod.affected(["src/debox/storage/x.py"], exists=ANY) == ["tests/unit/storage"]


def test_affected_module_tests_change():
    assert mod.affected(["tests/unit/storage/test_a.py"], exists=ANY) == ["tests/unit/storage"]


def test_affected_core_change_runs_all():
    assert mod.affected(["src/debox/core/catalog.py", "src/debox/storage/x.py"]) == ["tests/unit"]
    assert mod.affected(["tests/conftest.py"]) == ["tests/unit"]
    assert mod.affected(["pyproject.toml"]) == ["tests/unit"]


def test_affected_docs_only_runs_none():
    assert mod.affected(["docs/a.md", "README.md"]) == []


def test_affected_root_files_run_all():
    assert mod.affected(["src/debox/__init__.py"], exists=ANY) == ["tests/unit"]
    assert mod.affected(["src/debox/cli.py"], exists=ANY) == ["tests/unit"]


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
    assert mod.affected(["tests/unit/conftest.py"], exists=ANY) == ["tests/unit"]


def test_base_is_main():
    # Work branches are cut from main and merge back into it (the rewrite branch merged, #116),
    # so a change is measured from where it left main.
    assert mod.BASE == "main"
