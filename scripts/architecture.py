"""Import-boundary checker for src/debox (see the foundation design, "Import boundary")."""

from __future__ import annotations

import ast
from pathlib import Path

CORE = {"core", "runtime", "contracts"}
ROOTS = {
    "cli",
    "api",
    "session",
    "modules",
}  # may reach modules only through their cli/facade submodules
DRIVERS = {"oracledb", "psycopg", "paramiko", "exchangelib", "keyring", "deltalake", "duckdb"}
DRIVER_MODULES = {
    "keyring": {"vault"},
    "deltalake": {"dataset", "pipeline"},
    "duckdb": {"dataset", "pipeline"},
}


def _imports(tree: ast.AST, pkg: list[str]) -> list[str]:
    """Absolute dotted names imported by a file whose package is `debox.<pkg>`."""
    names: list[str] = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            names += [a.name for a in n.names]
        elif isinstance(n, ast.ImportFrom):
            if n.level:
                base = ["debox", *pkg][: len(pkg) + 1 - (n.level - 1)]
                mod = ".".join([*base, *([n.module] if n.module else [])])
            elif n.module:
                mod = n.module
            else:
                continue
            names.append(mod)
            if mod == "debox" or (
                n.level and not n.module
            ):  # `from debox import storage`, `from . import x`
                names += [f"{mod}.{a.name}" for a in n.names]
    return names


def check(root: Path) -> list[str]:
    out: list[str] = []
    for f in sorted(root.rglob("*.py")):
        rel = f.relative_to(root)
        if rel.name == "__init__.py" and len(rel.parts) == 1:
            continue
        mod = rel.parts[0] if len(rel.parts) > 1 else rel.stem
        in_types = "types" in rel.parts[1:-1]
        for name in _imports(ast.parse(f.read_text(encoding="utf-8")), list(rel.parts[:-1])):
            parts = name.split(".")
            where = f"{rel.as_posix()}: imports {name}"
            if parts[0] == "debox" and len(parts) > 1:
                target = parts[1]
                if mod in ROOTS:
                    if (
                        target not in CORE | ROOTS
                        and len(parts) > 2
                        and parts[2] not in {"cli", "facade"}
                    ):
                        out.append(
                            f"{where} (fix: import only <module>.cli, <module>.facade or MODULE)"
                        )
                elif target != mod and target not in CORE:
                    out.append(f"{where} (fix: reach other modules with context.dispatch(...))")
            elif parts[0] in DRIVERS:
                allowed = DRIVER_MODULES.get(parts[0])
                if allowed is not None:
                    if mod not in allowed:
                        out.append(f"{where} (fix: use it only in {sorted(allowed)})")
                elif not in_types:
                    out.append(f"{where} (fix: move it into <module>/types/<engine>/)")
    return out


if __name__ == "__main__":
    import sys

    problems = check(Path(__file__).parents[1] / "src" / "debox")
    print("\n".join(problems))
    print(f"{len(problems)} import-boundary violation(s)")
    sys.exit(1 if problems else 0)
