"""Plain and JSON output, error lines with hints, and exit codes."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from debox.api.rows import cell, shape_of, text_table
from debox.contracts import DispatchResult, Issue, Status
from debox.core.errors import ErrorCategory
from debox.core.params import GLOBAL_FLAG_NAMES, FieldInfo, is_option_block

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


GLOBAL_FLAGS = ["--" + name for name in GLOBAL_FLAG_NAMES]


def flag(f: FieldInfo) -> str:
    name = f.name.rstrip("_")  # `as_` (a Python keyword) is --as
    if f.positional:
        return name.upper()
    # an option block named like a global flag (FileSource.json) must not take its place:
    # --json-opts. Any other field named so is refused when its module is registered.
    opts = name in GLOBAL_FLAG_NAMES and is_option_block(f.type)
    return "--" + name.replace("_", "-") + ("-opts" if opts else "")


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


def plain(report: Mapping[str, Any], executor_keys: Sequence[str] = ()) -> str:
    """A report as a table (one list of records) or `key: value` lines. The keys an executor
    added to say how it ran the call (`executor_keys`: `runtime`, `installed`, `ticket_id`
    where the handler's report has none of its own) do not keep a list of records from
    being a table; `--json` shows them."""
    shape = shape_of(report, executor_keys)
    if len(shape) == 1:
        ((key, only),) = shape.items()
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


def table_text(table: Any) -> str:
    """A fetched `pyarrow.Table` as a plain table; with no rows, its columns and a note."""
    rows = table.to_pylist()
    if rows:
        return text_table(rows)
    header = "  ".join(table.column_names)
    return f"{header}\n(no rows)" if header else "(no rows)"


_CURSOR_KEYS = ("cursor", "done")  # what the Dispatcher adds to a cursor call's report


def render(
    result: DispatchResult,
    *,
    as_json: bool,
    fields: list[FieldInfo],
    value: Any = None,
    preview: Any = None,
) -> int:
    """Print a result. `value` is a fetched table: plain output shows it instead of the
    report, and JSON adds its rows as `value` (readers ignore fields they do not know). A
    `preview` table goes with the report (files.show): plain output shows it after the
    report, and JSON adds its rows as `value` too."""
    table = value if value is not None else preview
    if as_json:
        if table is None:
            print(result.to_json())
        else:
            data = {**result.to_dict(), "value": table.to_pylist()}
            print(json.dumps(data, indent=2, default=str))
        return exit_code(result)
    if value is not None:
        print(table_text(value))
    elif result.ok and result.report:
        print(plain(result.report, result.executor_keys))
        if preview is not None:
            print()  # a blank line between the report and the preview
            print(table_text(preview))
    else:
        # a failed call keeps what its handler reported (a quality check's verdicts), not the
        # keys an executor adds to say how it ran, nor a cursor's bookkeeping (it means
        # nothing once the call failed)
        skip = {*result.executor_keys, *_CURSOR_KEYS}
        own = {k: v for k, v in result.report.items() if k not in skip}
        if own:
            print(plain(own))
    return issues(result, fields)


def issues(result: DispatchResult, fields: list[FieldInfo]) -> int:
    """Print a result's warnings and errors (with hints) to stderr; its exit code."""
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
