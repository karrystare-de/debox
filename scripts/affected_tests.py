"""Print the tests a change can affect (space separated). See AGENTS.md, Tests."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path, PurePosixPath

CORE = {"core", "dispatch", "contracts"}
BASE = "main"
ALL = "tests/unit"
E2E = "tests/e2e"
E2E_MODULES = {"runtimes", "storage"}  # their changes can break a real runtime round trip


def _plugin_tests() -> list[str]:
    return sorted(p.as_posix() for p in Path("plugins").glob("*/tests") if p.is_dir())


def everything_selection(
    exists: Callable[[str], bool] = lambda p: Path(p).exists(),
    plugin_tests: Callable[[], list[str]] = _plugin_tests,
) -> list[str]:
    """What a core change selects: every unit test and every plugin's tests."""
    return sorted(x for x in {ALL, *plugin_tests()} if exists(x))


def affected(
    changed: list[str],
    exists: Callable[[str], bool] = lambda p: Path(p).exists(),
    plugin_tests: Callable[[], list[str]] = _plugin_tests,
):
    """Test paths a change can affect; only paths that exist (pytest exits 4 on others).

    `tests/e2e` is checked with `exists` like every other path: it is added for the changes it
    covers and silently left out until the folder exists."""
    picked: set[str] = set()
    everything = core = False
    for c in changed:
        p = PurePosixPath(c).parts
        if c in {"pyproject.toml", "uv.lock"}:
            everything = True
        elif c == "conftest.py":
            core = True
        elif p[:1] == ("scripts",) and c.endswith(".py"):
            picked.add("tests/unit/core")
        elif p[:1] == ("plugins",) and len(p) > 2:
            picked.add(f"plugins/{p[1]}/tests")
        elif p[:2] == ("src", "debox") and len(p) > 2:
            if len(p) == 3 or p[2] in CORE:  # root files (__init__, cli, session...) and core
                core = True
            elif exists(f"tests/unit/{p[2]}"):
                picked.add(f"tests/unit/{p[2]}")
            else:
                core = True  # a module without tests yet: be safe
            if len(p) > 3 and p[2] in E2E_MODULES:
                picked.add(E2E)
        elif p[:2] == ("tests", "unit") and len(p) == 3:
            core = True  # e.g. tests/unit/conftest.py
        elif p[:2] == ("tests", "unit") and len(p) > 3:
            if p[2] in CORE:
                core = True
            elif exists(f"tests/unit/{p[2]}"):
                picked.add(f"tests/unit/{p[2]}")
    if everything or core:
        picked = {x for x in picked if x == E2E} | set(everything_selection(exists, plugin_tests))
    if everything:
        picked.add(E2E)
    return sorted(x for x in picked if exists(x))


def _git(*args: str) -> list[str]:
    r = subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8")
    return r.stdout.split("\n") if r.returncode == 0 else []


def _changed() -> list[str] | None:
    base = next(
        (
            b
            for ref in (f"origin/{BASE}", BASE)
            if (b := "".join(_git("merge-base", "HEAD", ref)).strip())
        ),
        None,
    )
    if base is None:
        return None
    lines = _git("diff", "--name-only", base) + _git("ls-files", "--others", "--exclude-standard")
    return [x for x in lines if x]


if __name__ == "__main__":
    changed = _changed()
    if changed is None:
        print(f"no base ref ({BASE}) found: selecting all unit and plugin tests", file=sys.stderr)
        sel = everything_selection()
    else:
        sel = affected(changed)
    if sel:
        print(" ".join(sel))
    else:
        print("no affected tests", file=sys.stderr)
