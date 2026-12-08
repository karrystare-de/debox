"""Main must import and build its CLI with only `debox` installed (no driver, no plugin extra)."""

from __future__ import annotations

import importlib
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[3]
DRIVERS = ("oracledb", "psycopg", "paramiko", "exchangelib", "keyring", "deltalake", "duckdb")
MAIN_EXTRA = ("keyring", "cryptography", "requests", "duckdb", "defusedxml")  # pyproject `main`


class _Refuse:
    """A meta-path finder that makes every import of `blocked` fail, as where it is missing."""

    def __init__(self, blocked: tuple[str, ...] = DRIVERS) -> None:
        self.blocked = blocked

    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in self.blocked:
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


@pytest.fixture
def light_runtime():
    """A runtime's environment: `debox` with no extra. debox itself is imported afresh."""
    saved_modules = dict(sys.modules)
    for name in list(sys.modules):
        top = name.split(".")[0]
        if top in MAIN_EXTRA or top == "debox" or top.startswith("debox_"):
            del sys.modules[name]
    finder = _Refuse(MAIN_EXTRA)
    sys.meta_path.insert(0, finder)
    try:
        yield
    finally:
        sys.meta_path.remove(finder)
        for name in set(sys.modules) - set(saved_modules):
            del sys.modules[name]
        sys.modules.update(saved_modules)


def test_a_runtime_imports_the_modules_and_the_vault_without_mains_extra(light_runtime):
    """Every runtime loads `debox.modules` (the vault's handlers become stand-ins there), and
    a runtime installs debox with no extra: no keyring, cryptography, requests, duckdb or
    defusedxml."""
    from debox import modules

    assert "vault" in {m.name for m in modules.MODULES}
    folder = ROOT / "src" / "debox" / "vault"
    names = [
        ".".join(["debox", "vault", *f.relative_to(folder).with_suffix("").parts])
        for f in sorted(folder.rglob("*.py"))
        if "types" not in f.relative_to(folder).parts
    ]
    assert "debox.vault.handlers" in names and "debox.vault.store" in names
    for name in names:
        importlib.import_module(name.removesuffix(".__init__"))
    for blocked in MAIN_EXTRA:
        assert blocked not in sys.modules
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(blocked)
