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


def test_root_dependencies_are_light():
    project = _project()
    assert {_name(r) for r in project["dependencies"]} == {"pyarrow", "tzdata"}
    requirements = _all_requirements(project)
    assert not HEAVY & {_name(r) for r in requirements}
    for requirement in requirements:
        spec = requirement.split(";")[0]
        assert ">=" in spec, f"{requirement}: add a lower bound"
        if _name(requirement) not in NO_CAP:
            assert "<" in spec, f"{requirement}: cap it on the next major"


def test_root_is_a_workspace_of_plugins():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert config["tool"]["uv"]["workspace"]["members"] == ["plugins/*"]
