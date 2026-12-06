"""Print the tests a change can affect (space separated). See AGENTS.md, Tests."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path, PurePosixPath

CORE = {"core", "runtime", "contracts"}
BASE = "rewrite/foundation"
ALL = "tests/unit"


def affected(changed: list[str], exists: Callable[[str], bool] = lambda p: Path(p).exists()):
    """Test paths a change can affect; only paths that exist (pytest exits 4 on others)."""
    picked: set[str] = set()
    for c in changed:
        p = PurePosixPath(c).parts
        if c in {"tests/conftest.py", "pyproject.toml"}:
            return [ALL]
        if p[:1] == ("scripts",) and c.endswith(".py"):
            picked.add("tests/unit/core")
        elif p[:2] == ("src", "debox") and len(p) > 2:
            if len(p) == 3 or p[2] in CORE:  # root files (__init__, cli, session...) and core
                return [ALL]
            if exists(f"tests/unit/{p[2]}"):
                picked.add(f"tests/unit/{p[2]}")
            else:
                return [ALL]  # a module without tests yet: be safe
        elif p[:2] == ("tests", "unit") and len(p) == 3:
            return [ALL]  # e.g. tests/unit/conftest.py
        elif p[:2] == ("tests", "unit") and len(p) > 3:
            if p[2] in CORE:
                return [ALL]
            if exists(f"tests/unit/{p[2]}"):
                picked.add(f"tests/unit/{p[2]}")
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
        print(f"no base ref ({BASE}) found: selecting all unit tests", file=sys.stderr)
        sel = [ALL]
    else:
        sel = affected(changed)
    if sel:
        print(" ".join(sel))
    else:
        print("no affected tests", file=sys.stderr)
