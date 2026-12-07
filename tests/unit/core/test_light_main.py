"""Main must import and build its CLI with only `debox` installed (no driver, no plugin extra)."""

from __future__ import annotations

import importlib
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[3]
DRIVERS = ("oracledb", "psycopg", "paramiko", "exchangelib", "keyring", "deltalake", "duckdb")


class _Refuse:
    """A meta-path finder that makes every driver import fail, as on a light main."""

    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in DRIVERS:
            raise ModuleNotFoundError(f"No module named {name!r} (blocked by the test)", name=name)
        return None


def _plugin_packages() -> list[str]:
    names = []
    for toml in sorted((ROOT / "plugins").glob("*/pyproject.toml")):
        names.append("debox_" + toml.parent.name)
        assert tomllib.loads(toml.read_text(encoding="utf-8"))["project"]["name"]
    return names


@pytest.fixture
def blocked_drivers():
    saved_modules = dict(sys.modules)
    for name in list(sys.modules):
        if name.split(".")[0] in DRIVERS or name.split(".")[0].startswith("debox_"):
            del sys.modules[name]
    finder = _Refuse()
    sys.meta_path.insert(0, finder)
    try:
        yield
    finally:
        sys.meta_path.remove(finder)
        # Drop whatever the test imported, so later tests see the normal modules again.
        for name in set(sys.modules) - set(saved_modules):
            del sys.modules[name]
        sys.modules.update(saved_modules)


def _light_submodules(package: str) -> list[str]:
    """Every module of the plugin outside `types/` (and tests), `__init__` excluded."""
    folder = ROOT / "plugins" / package.removeprefix("debox_") / "src" / package
    names = []
    for f in sorted(folder.rglob("*.py")):
        rel = f.relative_to(folder).with_suffix("")
        if "types" in rel.parts or "tests" in rel.parts or rel.name == "__init__":
            continue
        names.append(".".join([package, *rel.parts]))
    return names


def test_plugins_import_without_drivers(blocked_drivers, capsys):
    packages = _plugin_packages()
    assert "debox_echo" in packages  # internal plugins count too
    for package in packages:
        assert importlib.import_module(package).MODULE.name
        for submodule in _light_submodules(package):
            importlib.import_module(submodule)
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("duckdb")

    from debox.cli import main

    with pytest.raises(SystemExit) as helped:
        main(["--help"])
    assert helped.value.code == 0
    assert main(["completion", "bash"]) == 0
