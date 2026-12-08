"""Import-boundary checker for src/debox and plugins/*/src (see the design,
"Import boundary", and plugins/README.md)."""

from __future__ import annotations

import ast
from pathlib import Path

CORE = {"core", "dispatch", "contracts"}
ROOTS = {
    "cli",
    "api",
    "session",
    "modules",
    "worker",
    "testing",
}  # may reach modules and plugins only through their cli/facade submodules and MODULE
DRIVERS = {"oracledb", "psycopg", "paramiko", "exchangelib", "keyring", "deltalake", "duckdb"}
DRIVER_MODULES = {
    "keyring": {"vault"},
    "deltalake": {"dataset", "pipeline"},
    "duckdb": {"dataset", "pipeline"},
}
TYPES_ONLY = {"keyring"}  # even inside its module: only under <module>/types/<engine>/
MAIN_ONLY = {"keyring"}  # main's vault only, never a plugin
PLUGIN_PREFIX = "debox_"


def _imports(tree: ast.AST, pkg: list[str], top: str = "debox") -> list[tuple[str, list[str]]]:
    """(absolute module, imported names) pairs for a file in package `<top>.<pkg>`.

    A module of "" means a relative import that climbs past `top`.
    """
    found: list[tuple[str, list[str]]] = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            found += [(a.name, []) for a in n.names]
        elif isinstance(n, ast.ImportFrom):
            names = [a.name for a in n.names]
            if n.level > len(pkg) + 1:
                found.append(("", names))
            elif n.level:
                base = [top, *pkg][: len(pkg) + 2 - n.level]
                found.append((".".join([*base, *([n.module] if n.module else [])]), names))
            elif n.module:
                found.append((n.module, names))
    return found


def check(root: Path, plugins: Path | None = None) -> list[str]:
    """Violations in `root` (src/debox) and, when given, in `plugins/*/src/debox_<name>/`."""
    out: list[str] = []
    for f in sorted(root.rglob("*.py")):
        rel = f.relative_to(root)
        if rel.name == "__init__.py" and len(rel.parts) == 1:
            continue
        mod = rel.parts[0] if len(rel.parts) > 1 else rel.stem
        out += _check_file(f, rel, mod, plugin=False)
    for src in sorted(plugins.glob("*/src/debox_*")) if plugins else []:
        name = src.name.removeprefix(PLUGIN_PREFIX)
        for f in sorted(src.rglob("*.py")):
            shown = f.relative_to(plugins.parent).as_posix()  # path from the repo root
            out += _check_file(f, f.relative_to(src), name, plugin=True, shown=shown)
    return out


def _check_file(f: Path, rel: Path, mod: str, *, plugin: bool, shown: str = "") -> list[str]:
    """`mod` is the module (or plugin) name; `rel` is relative to its package directory;
    `shown` is the path to print (default: `rel`)."""
    out: list[str] = []
    in_types = "types" in rel.parts[1:-1] if not plugin else "types" in rel.parts[:-1]
    top = f"{PLUGIN_PREFIX}{mod}" if plugin else "debox"
    tree = ast.parse(f.read_text(encoding="utf-8"))
    shown = shown or rel.as_posix()
    out += _bypasses(tree, shown, mod)
    for name, names in _imports(tree, list(rel.parts[:-1]), top):
        parts = name.split(".")
        where = f"{shown}: imports {name or '.'}"
        if not name:
            out.append(f"{where} (relative import beyond the {top} package)")
        elif parts[0] == "debox" and len(parts) > 1 or name == "debox" and names:
            # `from debox import b` imports module b; check it like `import debox.b`
            whole = name == "debox"
            for x in names if whole else [None]:
                tp = ["debox", x] if whole else parts
                if mod in ROOTS and not plugin:
                    out += _root_violations(where, tp, [x] if whole else names)
                elif mod == "core" and not plugin and tp[1] != "core":
                    out.append(
                        f"{shown}: imports {'.'.join(tp)} (fix: core imports only debox.core.*)"
                    )
                elif tp[1] != mod and tp[1] not in CORE:
                    out.append(f"{where} (fix: reach other modules with context.dispatch(...))")
        elif parts[0].startswith(PLUGIN_PREFIX):
            other = parts[0].removeprefix(PLUGIN_PREFIX)
            if plugin and other == mod:
                continue
            if mod in ROOTS and not plugin:
                out += _root_violations(where, ["debox", other, *parts[1:]], names)
            else:
                out.append(f"{where} (fix: reach other modules with context.dispatch(...))")
        elif parts[0] in DRIVERS:
            allowed = DRIVER_MODULES.get(parts[0])
            if plugin and parts[0] in MAIN_ONLY:
                allowed = set()  # keyring lives in main's vault; no plugin may use it
            if plugin and parts[0] in MAIN_ONLY:
                out.append(
                    f"{where} (fix: {parts[0]} belongs to main's vault; "
                    "a plugin gets secrets from the vault, through the planner)"
                )
            elif allowed is not None and mod not in allowed:
                out.append(f"{where} (fix: use it only in {sorted(allowed)})")
            elif not in_types and (plugin or allowed is None or parts[0] in TYPES_ONLY):
                out.append(f"{where} (fix: move it into {mod}/types/<engine>/)")
    return out


def _bypasses(tree: ast.AST, where: str, mod: str) -> list[str]:
    """Attribute uses that skip storage's gate or child dispatch."""
    out: list[str] = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Attribute):
            continue
        if n.attr == "files_root" and mod not in {"storage", "core"}:
            out.append(
                f"{where}:{n.lineno}: uses files_root "
                "(fix: get a path with context.dispatch('storage.path', ...))"
            )
        elif (n.attr == "_child" and mod != "dispatch") or (
            n.attr == "dispatch"
            and isinstance(n.value, ast.Attribute)
            and n.value.attr == "dispatcher"
            and mod != "session"
        ):
            out.append(
                f"{where}:{n.lineno}: calls the dispatcher directly "
                "(fix: use context.dispatch(...), which sets the caller)"
            )
    return out


def _root_violations(where: str, tp: list[str], names: list[str]) -> list[str]:
    """cli/api/session/modules may touch a module only via its cli, facade or MODULE."""
    if tp[1] in CORE | ROOTS:
        return []
    hint = "(fix: import only <module>.cli, <module>.facade or MODULE)"
    if len(tp) == 2:
        bad = [x for x in names if x not in {"cli", "facade", "MODULE"}]
        return [f"{where} {hint}"] if bad else []
    return [] if tp[2] in {"cli", "facade"} else [f"{where} {hint}"]


if __name__ == "__main__":
    import sys

    repo = Path(__file__).parents[1]
    problems = check(repo / "src" / "debox", repo / "plugins")
    if problems:
        print("\n".join(problems))
    print(f"{len(problems)} import-boundary violation(s)")
    sys.exit(1 if problems else 0)
