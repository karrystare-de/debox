"""Plain and JSON output, error lines with hints, and exit codes."""

from __future__ import annotations

import re
import sys
from collections.abc import Mapping
from typing import Any

from debox.api.rows import cell, text_table
from debox.contracts import DispatchResult, Issue, Status
from debox.core.errors import ErrorCategory
from debox.core.params import FieldInfo

EXIT = {
    ErrorCategory.INVALID_INPUT: 2,
    ErrorCategory.NOT_FOUND: 3,
    ErrorCategory.PERMISSION: 4,
}
EXIT_PARTIAL = 5


def exit_code(result: DispatchResult) -> int:
    if result.status is Status.SUCCESS:
        return 0
    if result.status is Status.PARTIAL:
        return EXIT_PARTIAL
    category = result.errors[0].category if result.errors else None
    return EXIT.get(category, 1)


def flag(f: FieldInfo) -> str:
    name = f.name.rstrip("_")  # `as_` (a Python keyword) is --as
    return name.upper() if f.positional else "--" + name.replace("_", "-")


def flagify(text: str, fields: list[FieldInfo]) -> str:
    """Field names in a params message -> the CLI spelling (`--display-name`, `NAME`)."""
    by_name = {f.name: f for f in fields}
    text = re.sub(r"--([a-z0-9_]+)", lambda m: "--" + m[1].replace("_", "-"), text)
    text = re.sub(
        r"`([a-z][a-z0-9_]*)`",
        lambda m: f"`{flag(by_name[m[1]])}`" if m[1] in by_name else m[0],
        text,
    )
    return re.sub(
        r"Valid parameters: ([a-z0-9_, ]+)\.",
        lambda m: (
            "Valid parameters: "
            + ", ".join(flag(by_name[n]) if n in by_name else n for n in m[1].split(", "))
            + "."
        ),
        text,
    )


def issue_lines(kind: str, issue: Issue, fields: list[FieldInfo]) -> list[str]:
    fix = (lambda t: flagify(t, fields)) if issue.code == "INVALID_PARAMS" else (lambda t: t)
    lines = [f"{kind} {issue.code}: {fix(issue.message)}"]
    if issue.hint:
        lines.append(f"hint: {fix(issue.hint)}")
    return lines


def plain(report: Mapping[str, Any]) -> str:
    """A report as a table (one list of records) or `key: value` lines."""
    if len(report) == 1:
        ((key, only),) = report.items()
        if isinstance(only, list) and all(isinstance(r, Mapping) for r in only):
            return text_table(only) if only else f"(no {key})"
    lines = []
    for k, v in report.items():
        if isinstance(v, Mapping | list | tuple) and not v:
            lines.append(f"{k}: none")  # JSON keeps the empty container; plain says so
        elif isinstance(v, list) and v and all(isinstance(r, Mapping) for r in v):
            lines += [f"{k}:", *("  " + x for x in text_table(v).splitlines())]
        elif isinstance(v, list) and not any(isinstance(x, Mapping | list) for x in v):
            lines.append(f"{k}: {', '.join(map(cell, v))}")  # names read better bare
        else:
            lines.append(f"{k}: {cell(v)}")
    return "\n".join(lines)


def render(result: DispatchResult, *, as_json: bool, fields: list[FieldInfo]) -> int:
    if as_json:
        print(result.to_json())
        return exit_code(result)
    if result.ok and result.report:
        print(plain(result.report))
    lines = []
    if result.status is Status.PARTIAL:
        n = len(result.warnings)
        lines.append(
            f"warning PARTIAL: {result.operation} finished only partly"
            + (f" ({n} warning{'s' * (n != 1)} below)" if n else "")
        )
    lines += [x for w in result.warnings for x in issue_lines("warning", w, fields)]
    lines += [x for e in result.errors for x in issue_lines("error", e, fields)]
    if lines:
        print("\n".join(lines), file=sys.stderr)
    return exit_code(result)
