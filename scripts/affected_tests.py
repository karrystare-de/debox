"""Print the tests a change can affect (space separated). See AGENTS.md, Tests."""

from __future__ import annotations

import subprocess
from pathlib import PurePosixPath

CORE = {"core", "runtime", "contracts"}
BASE = "rewrite/foundation"


def affected(changed: list[str]) -> list[str]:
    picked: set[str] = set()
    for c in changed:
        p = PurePosixPath(c).parts
        if c in {"tests/conftest.py", "pyproject.toml"}:
            return ["tests/unit"]
        if len(p) > 3 and p[:2] == ("src", "debox") or len(p) > 3 and p[:2] == ("tests", "unit"):
            if p[2] in CORE:
                return ["tests/unit"]
            picked.add(f"tests/unit/{p[2]}")
    return sorted(picked)


def _git(*args: str) -> list[str]:
    r = subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8")
    return r.stdout.split("\n") if r.returncode == 0 else []


def _changed() -> list[str]:
    base = next(
        (
            b
            for ref in (f"origin/{BASE}", BASE)
            if (b := "".join(_git("merge-base", "HEAD", ref)).strip())
        ),
        "HEAD",
    )
    lines = _git("diff", "--name-only", base) + _git("ls-files", "--others", "--exclude-standard")
    return [x for x in lines if x]


if __name__ == "__main__":
    print(" ".join(affected(_changed())))
