"""Main must import and build its CLI with only `debox` installed (no driver, no plugin extra)."""

from __future__ import annotations

import importlib
import importlib.util
import re
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[3]
DRIVERS = ("oracledb", "psycopg", "paramiko", "exchangelib", "keyring", "deltalake", "duckdb")
# distribution -> import name, for a main-extra package whose two names differ
IMPORT_NAMES: dict[str, str] = {}


def _main_extra() -> tuple[str, ...]:
    """The import names of the root pyproject's `main` extra (what main needs and a runtime
    never has), read from it, so a package added there is blocked here too."""
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    names = []
    for requirement in meta["project"]["optional-dependencies"]["main"]:
        dist = re.match(r"[A-Za-z0-9._-]+", requirement).group(0).lower().replace("-", "_")
        names.append(IMPORT_NAMES.get(dist, dist))
    return tuple(names)


MAIN_EXTRA = _main_extra()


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


def _import_name(requirement: str) -> str:
    dist = re.match(r"[A-Za-z0-9._-]+", requirement).group(0).lower().replace("-", "_")
    return IMPORT_NAMES.get(dist, dist)


def _feature_packages(package: str) -> tuple[str, ...]:
    """The import names in a plugin's extras other than `run`: its features (files[excel]),
    which a runtime installs only for a call that uses one, so its light part must import
    without them."""
    toml = ROOT / "plugins" / package.removeprefix("debox_") / "pyproject.toml"
    extras = tomllib.loads(toml.read_text(encoding="utf-8"))["project"].get(
        "optional-dependencies", {}
    )
    names = {_import_name(r) for extra, reqs in extras.items() if extra != "run" for r in reqs}
    return tuple(sorted(n for n in names if not n.startswith("debox")))


@pytest.fixture
def blocked_drivers():
    saved_modules = dict(sys.modules)
    for name in list(sys.modules):
        if name.split(".")[0] in DRIVERS or name.split(".")[0].startswith("debox_"):
            del sys.modules[name]
    # debox.modules stays imported, and builds MODULES from the plugins on its first read:
    # one made here would hold the fresh plugins' specs after the real ones are back
    registry = saved_modules.get("debox.modules")
    built = vars(registry).get("MODULES") if registry is not None else None
    finder = _Refuse()
    sys.meta_path.insert(0, finder)
    try:
        yield finder
    finally:
        sys.meta_path.remove(finder)
        # Drop whatever the test imported, so later tests see the normal modules again.
        for name in set(sys.modules) - set(saved_modules):
            del sys.modules[name]
        sys.modules.update(saved_modules)
        if registry is not None and built is None:
            vars(registry).pop("MODULES", None)
        elif registry is not None:
            registry.MODULES = built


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
    """Each plugin's light part imports with no driver and none of its own features'
    packages (main may not have files[excel]): a top-level `import openpyxl` fails here."""
    packages = _plugin_packages()
    assert "debox_echo" in packages  # internal plugins count too
    assert {"openpyxl", "defusedxml"} <= set(_feature_packages("debox_files"))
    for package in packages:
        features = _feature_packages(package)
        blocked_drivers.blocked = (*DRIVERS, *features)
        for name in list(sys.modules):  # main may have imported one: import it afresh
            if name.split(".")[0] in features:
                del sys.modules[name]
        assert importlib.import_module(package).MODULE.name
        for submodule in _light_submodules(package):
            importlib.import_module(submodule)
        for feature in features:
            with pytest.raises(ModuleNotFoundError):
                importlib.import_module(feature)
    blocked_drivers.blocked = DRIVERS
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
    """Every runtime loads `debox.modules.MANAGING` (the vault's handlers become stand-ins
    there), and a runtime installs debox with no extra: no keyring, cryptography, requests,
    duckdb, defusedxml or first-party plugin."""
    from debox import modules

    assert "debox_dataset" in MAIN_EXTRA  # a first-party plugin: blocked here
    assert "vault" in {m.name for m in modules.MANAGING}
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


def test_the_worker_loads_managing_modules_and_a_plugin_only_by_name(light_runtime, tmp_path):
    """The worker finds a managing module in MANAGING without importing the plugins main
    installs; a plugin it loads by its name, as for echo, so a runtime without debox-dataset
    runs every other call, and a dataset call there says how to install it."""
    from tests.unit.worker.worker_helpers import make_ticket

    from debox.core.errors import DeboxError
    from debox.worker.__main__ import _spec

    ticket = make_ticket(tmp_path, operation="dataset.write", runtime="dev")
    assert _spec("vault", ticket).name == "vault"
    assert not [m for m in sys.modules if m.startswith("debox_")]
    with pytest.raises(DeboxError) as e:
        _spec("dataset", ticket)
    assert e.value.code == "PLUGIN_NOT_INSTALLED"
    assert "debox runtimes install dev dataset" in e.value.hint


def test_main_lists_the_managing_modules_then_the_first_party_plugins():
    from debox import modules

    names = [m.name for m in modules.MODULES]
    assert names == [*(m.name for m in modules.MANAGING), *modules.FIRST_PARTY]
    assert modules.FIRST_PARTY == ("dataset", "files")
    assert "runtimes" in names and "echo" not in names  # echo is a test fixture


def _distribution(requirement: str) -> str:
    """A requirement's distribution name, normalized (PEP 503): `debox-dataset>=0.1` is
    `debox-dataset`."""
    name = re.match(r"[A-Za-z0-9._-]+", requirement).group(0)
    return re.sub(r"[-_.]+", "-", name).lower()


def test_modules_lists_exactly_the_plugins_the_main_extra_installs():
    """MODULES, the main extra and the plugins' own `[tool.debox]` tables agree: every
    non-internal plugin is in the main extra and its module in MODULES, and nothing else is
    (an internal plugin is a test fixture, never installed in main)."""
    from debox import modules

    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    extra = {_distribution(r) for r in meta["project"]["optional-dependencies"]["main"]}
    expected, packages = [], set()
    for toml in sorted((ROOT / "plugins").glob("*/pyproject.toml")):
        plugin = tomllib.loads(toml.read_text(encoding="utf-8"))
        if plugin["tool"]["debox"].get("internal"):
            continue
        packages.add(_distribution(plugin["project"]["name"]))
        expected.append(plugin["tool"]["debox"]["module"])
    assert packages == {d for d in extra if d.startswith("debox-")}, "fix the main extra"
    managing = {m.name for m in modules.MANAGING}
    plugins = [m.name for m in modules.MODULES if m.name not in managing]
    assert sorted(plugins) == sorted(expected), "list the plugin's MODULE in debox.modules"


def test_main_without_its_plugins_says_how_to_install_them(light_runtime):
    from debox import modules
    from debox.core.errors import DeboxError

    assert modules.MANAGING  # what a runtime reads works without them
    with pytest.raises(DeboxError) as e:
        modules.MODULES  # noqa: B018 - reading it imports the plugins
    assert e.value.code == "NOT_INSTALLED" and "uv sync --extra main" in e.value.hint


def test_the_main_extra_is_read_from_pyproject_as_import_names():
    assert {"keyring", "cryptography", "requests", "duckdb", "defusedxml"} <= set(MAIN_EXTRA)
    for name in MAIN_EXTRA:  # installed here (--all-extras): a wrong name would block nothing
        assert importlib.util.find_spec(name) is not None, f"map {name!r} in IMPORT_NAMES"
