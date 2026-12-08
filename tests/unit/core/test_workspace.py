from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).parents[3]
HEAVY = {"oracledb", "psycopg", "paramiko", "exchangelib", "deltalake"}
# tzdata versions are calendar dates (2024.1), so a major cap would block new zone data
NO_CAP = {"tzdata"}


def _name(requirement: str) -> str:
    return re.split(r"[\s\[<>=!~;]", requirement, maxsplit=1)[0].lower()


def _project() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]


def _all_requirements(project: dict) -> list[str]:
    extras = project.get("optional-dependencies", {})
    return [*project["dependencies"], *(r for reqs in extras.values() for r in reqs)]


def unbounded(requirements: list[str]) -> list[str]:
    """What breaks the bounds rule: each requirement has a lower bound and a cap on the next
    major (tzdata: a lower bound only)."""
    problems = []
    for requirement in requirements:
        spec = requirement.split(";")[0]
        if ">=" not in spec:
            problems.append(f"{requirement}: add a lower bound")
        elif _name(requirement) not in NO_CAP and "<" not in spec:
            problems.append(f"{requirement}: cap it on the next major")
    return problems


def test_the_bounds_rule_names_what_breaks_it():
    assert unbounded(["a>=1,<2", "tzdata>=2024.1", "b>=1; sys_platform == 'win32'"]) == [
        "b>=1; sys_platform == 'win32': cap it on the next major"
    ]
    assert unbounded(["c", "d<2"]) == ["c: add a lower bound", "d<2: add a lower bound"]


def test_root_dependencies_are_light():
    project = _project()
    assert {_name(r) for r in project["dependencies"]} == {"pyarrow", "tzdata"}
    requirements = _all_requirements(project)
    assert not HEAVY & {_name(r) for r in requirements}
    assert unbounded(requirements) == []


def test_plugin_requirements_are_bounded_as_the_roots():
    """A plugin's own dependencies and extras follow the root's bounds rule; its `debox`
    dependency is the workspace's own source, so it carries no bounds."""
    for toml in sorted((ROOT / "plugins").glob("*/pyproject.toml")):
        meta = tomllib.loads(toml.read_text(encoding="utf-8"))
        project = meta["project"]
        requirements = [r for r in _all_requirements(project) if _name(r) != "debox"]
        assert unbounded(requirements) == [], toml.parent.name
        if "debox" in {_name(r) for r in project["dependencies"]}:
            assert meta["tool"]["uv"]["sources"]["debox"] == {"workspace": True}, toml


def test_root_is_a_workspace_of_plugins():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert config["tool"]["uv"]["workspace"]["members"] == ["plugins/*"]


def _plugins() -> dict[str, bool]:
    """Every plugin's distribution name -> whether it exists only for tests."""
    found = {}
    for toml in sorted((ROOT / "plugins").glob("*/pyproject.toml")):
        meta = tomllib.loads(toml.read_text(encoding="utf-8"))
        found[meta["project"]["name"]] = meta["tool"]["debox"].get("internal") is True
    return found


def test_first_party_plugins_are_in_the_main_extra_from_the_workspace():
    """Main installs every first-party plugin through its `main` extra; a runtime installs
    debox with no extras, so it never gets a plugin its call does not use."""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    main = {_name(r) for r in config["project"]["optional-dependencies"]["main"]}
    sources = config["tool"]["uv"]["sources"]
    plugins = _plugins()
    assert "debox-dataset" in plugins and plugins["debox-echo"] is True
    for name, internal in plugins.items():
        if internal:  # a test fixture: tests register it, main never installs it
            assert name not in main and name not in sources, name
        else:
            assert name in main, f"add {name} to the root's `main` extra"
            assert sources[name] == {"workspace": True}, name
