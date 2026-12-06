from __future__ import annotations

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "affected_tests", Path(__file__).parents[3] / "scripts" / "affected_tests.py"
)
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)


def test_affected_module_change():
    assert mod.affected(["src/debox/storage/x.py"]) == ["tests/unit/storage"]


def test_affected_module_tests_change():
    assert mod.affected(["tests/unit/storage/test_a.py"]) == ["tests/unit/storage"]


def test_affected_core_change_runs_all():
    assert mod.affected(["src/debox/core/catalog.py", "src/debox/storage/x.py"]) == ["tests/unit"]
    assert mod.affected(["tests/conftest.py"]) == ["tests/unit"]
    assert mod.affected(["pyproject.toml"]) == ["tests/unit"]


def test_affected_docs_only_runs_none():
    assert mod.affected(["docs/a.md", "README.md"]) == []
