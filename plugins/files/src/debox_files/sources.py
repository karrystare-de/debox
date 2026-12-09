"""Where a read's files are, and at what level (light: no reader).

Main plans a read with these functions, and the runtime finds the files again with the same
ones: the questions they ask (`storage.path`) are answered from the ticket there, so the plan
and the run see the same scope, level and files. A pattern (`orders_*.csv`) is one folder's
regular files whose names match, in name order; a name holding `*`, `?` or `[` that a file
has exactly is that file. Messages name files and columns, never what is in them.
"""

from __future__ import annotations

import difflib
import fnmatch
import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, get_args

from debox.contracts import Issue
from debox.core.classification import strictest
from debox.core.config import Classification, Config
from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch.files import FileFormat, format_of, staged_name
from debox_files.params import SourceParams

# a read-only question to main: `planner.ask` while planning, the ticket's answer in a runtime
Ask = Callable[..., Mapping[str, Any]]

# the plugin's extra a format needs in the runtime, beyond pyarrow (`files[excel]`)
FEATURES = {"xlsx": "excel", "xml": "xml"}


@dataclass(frozen=True)
class Input:
    """One file to read: where it is, what messages and the file column call it (its path
    inside the scope, or the outside file's name), and its size."""

    path: Path
    label: str
    bytes: int
    outside: bool = False  # a copy of a file from outside debox, in the call's temp scope

    @classmethod
    def of(cls, path: Path, label: str, *, outside: bool = False) -> Input:
        return cls(path, label, path.stat().st_size, outside)

    def report(self) -> dict[str, str | int]:
        """How the call's report names it: its path in the scope, or the outside name."""
        return {"outside" if self.outside else "path": self.label, "bytes": self.bytes}


@dataclass(frozen=True)
class Found:
    """The files a read takes, in order, their format, the level of their rows, and whether
    a pattern found them."""

    inputs: tuple[Input, ...]
    format: str
    level: Classification
    warnings: tuple[Issue, ...] = ()
    pattern: bool = False


def _err(category: ErrorCategory, code: str, message: str, hint: str) -> DeboxError:
    return DeboxError(category, code, message, hint)


def _invalid(message: str, hint: str, code: str = "INVALID_PARAMS") -> DeboxError:
    return _err(ErrorCategory.INVALID_INPUT, code, message, hint)


def check(params: SourceParams) -> None:
    """`FileSource.check` and what this plugin adds: `columns` and `add_file_column` that name
    something, and no Excel 97-2003 workbook (`.xls`) read by its extension."""
    params.check()
    named = params.name if params.name is not None else params.outside
    if params.format is None and named is not None:
        last = PurePosixPath(named.replace("\\", "/")).name
        if last.lower().endswith(".xls"):
            raise xls_refused(last)
    if params.add_file_column is not None and not params.add_file_column.strip():
        raise _invalid(
            "`add_file_column` is empty",
            "Name the column that records each row's file, e.g. add_file_column='_file', or "
            "leave it out.",
        )
    if params.columns is None:
        return
    if not params.columns or not all(c.strip() for c in params.columns):
        raise _invalid(
            "`columns` names no column" if not params.columns else "`columns` has an empty name",
            "List the columns to read, e.g. columns=['id', 'amount'], or leave it out to read "
            "them all.",
        )
    twice = sorted({c for c in params.columns if params.columns.count(c) > 1})
    if twice:
        raise _invalid(
            f"`columns` names `{twice[0]}` twice",
            "Name each column once.",
        )


def xls_refused(label: str) -> DeboxError:
    """XLS_NOT_SUPPORTED: an Excel 97-2003 workbook, which openpyxl cannot read."""
    return _err(
        ErrorCategory.UNSUPPORTED,
        "XLS_NOT_SUPPORTED",
        f"{label}: files does not read Excel 97-2003 workbooks (.xls)",
        "Open it in Excel or LibreOffice and save it as .xlsx, then read that file.",
    )


def options(params: SourceParams, fmt: str) -> Config | None:
    """The options of format `fmt`, checked (main does it while planning, so a mistake is
    refused before a runtime starts): an XML read must name its records."""
    if fmt == "xml" and isinstance(params.xml, Mapping) and "records" not in params.xml:
        raise _invalid(
            "an XML file is read one record per row, and xml `records` names none",
            "Name the element that repeats: xml={'records': 'orders/order'} from the root, "
            "or xml={'records': '//order'} at any depth.",
        )
    return params.options(fmt)


PATTERN = "*?["  # what makes a name a pattern, unless a file has exactly that name
# what a name holding `[` that found nothing is told
BRACKET_HINT = "`[` starts a pattern (`[ab]` is a or b); `[[]` matches a literal `[`."


def patterned(name: str | None) -> bool:
    """Whether `name` holds a pattern's character (`*`, `?` or `[`)."""
    return name is not None and any(c in name for c in PATTERN)


def is_pattern(params: SourceParams, answer: Mapping[str, Any]) -> bool:
    """Whether `name` is a pattern over the files of its folder (`answer`, storage.path's of
    the folder): it holds `*`, `?` or `[`, and no file there has exactly that name. A file
    that has it is that file (`Invoice [2026-01].csv`), when it is a regular file, as a
    pattern reads: storage gated its folder only, so a link there is never followed."""
    if not patterned(params.name):
        return False
    path = _file(params, answer)
    return not (path.is_file() and not path.is_symlink())


def _file(params: SourceParams, answer: Mapping[str, Any]) -> Path:
    """The file `params` names, from `read_path`'s answer: the file's own, or for a name
    holding a pattern's character its folder's, which holds it. storage gated only that
    folder, so the name must stay one entry of it: a drive (`Q:x[1].csv`, which Windows
    reads from that drive's own current folder) is PATH_OUTSIDE_SCOPE, as storage says."""
    path = Path(answer["path"])
    if not patterned(params.name):
        return path
    name = str(params.name)
    exact = path / name
    if PureWindowsPath(name).drive or exact.parent != path:
        raise _err(
            ErrorCategory.PERMISSION,
            "PATH_OUTSIDE_SCOPE",
            f"{name!r} resolves outside the scope",
            "Use a name inside the scope's folder, without a drive (Q:) or a link out of it.",
        )
    return exact


def close_names(name: str, names: Iterable[str]) -> list[str]:
    """Up to three of `names` close to `name`, never `name` itself."""
    return difflib.get_close_matches(name, [n for n in names if n != name], n=3, cutoff=0.6)


def bracket_note(name: str) -> str:
    """BRACKET_HINT, and a space, for a name holding `[` that found nothing; else nothing."""
    return f"{BRACKET_HINT} " if "[" in name else ""


def _join(folder: str, name: str) -> str:
    folder = folder.strip("/")
    return f"{folder}/{name}" if folder else name


def relative(params: SourceParams) -> str:
    """The file (or pattern) joined to its folder with `/`, as messages name it."""
    return _join(params.dir, str(params.name))


def read_path(params: SourceParams, ask: Ask) -> Mapping[str, Any]:
    """The one question a read in a scope asks: `storage.path` of the file, or of the
    folder of a name holding a pattern's character (a pattern, or the file that has exactly
    that name). Its answer has the deepest scope holding it, that scope's kind and level,
    and the level of everything under the path. Main and the runtime ask the same."""
    where = params.dir.strip("/") if patterned(params.name) else relative(params)
    return ask("storage.path", scope=params.scope, relative=where)


def _place_level(params: SourceParams, answer: Mapping[str, Any]) -> Classification:
    """A file's level is its scope's; a pattern's is the level of the scope holding its
    folder, since it reads that folder's files only, never a child scope's (and so is a
    file's whose name holds a pattern's character: that scope holds it)."""
    return answer["scope_level"] if patterned(params.name) else answer["level"]


def level(params: SourceParams, ask: Ask) -> Classification:
    """The level of the rows: the file's place, or `internal` for a file from outside
    debox; never laxer than the level the calling operation passed (`classification`)."""
    if params.outside is not None:
        return strictest("internal", params.classification)
    return strictest(_place_level(params, read_path(params, ask)), params.classification)


def origin(params: SourceParams, ask: Ask) -> str:
    """What set the level: `scope:<the deepest scope>`, or `outside`."""
    if params.outside is not None:
        return "outside"
    return f"scope:{read_path(params, ask)['scope']}"


def in_scope(params: SourceParams, ask: Ask) -> Found:
    """The files a read in a scope takes: one, or a pattern's. A lake's files are refused
    (LAKE_FILES_REFUSED: a table's rows are read through the dataset plugin); a missing file,
    or a pattern that matches none, is FILE_NOT_FOUND with the close names in its folder."""
    answer = read_path(params, ask)
    refuse_lake(answer)
    if is_pattern(params, answer):
        return _pattern(params, answer)
    item, level_ = _one(params, answer)
    return Found((item,), params.source_format(), level_)


def one_file(params: SourceParams, ask: Ask, reads: str) -> tuple[Input, Classification]:
    """The one file `params` names in a scope, and its level, refused as `in_scope` refuses
    it, whatever its format (`files.show` looks at any file). A pattern is INVALID_PARAMS:
    `reads` says what the operation does with its one file ("show looks at")."""
    answer = read_path(params, ask)
    refuse_lake(answer)
    if is_pattern(params, answer):
        name = str(params.name)
        exact = ""
        exact_path = _file(params, answer)
        if exact_path.is_symlink() or exact_path.is_junction():
            exact = f"{name!r} is a link, never followed for a name holding `*`, `?` or `[`. "
        elif "[" in name:
            exact = f"No file is named exactly {name!r}, and `[` starts a pattern. "
        raise _invalid(
            f"`name` {name!r} is a pattern, and {reads} one file",
            f"{exact}Name one file; to list the files it matches: debox storage search "
            f"--scope {params.scope} --name '{name}'",
        )
    return _one(params, answer)


READ_LAKE = (
    "its files are the versions of its tables, deleted rows included until they are vacuumed",
    "Read the table instead: debox dataset fetch-all ALIAS.TABLE (debox dataset tables lists "
    "them).",
)


def refuse_lake(answer: Mapping[str, Any], why: tuple[str, str] = READ_LAKE) -> None:
    """LAKE_FILES_REFUSED when `storage.path`'s `answer` is in a lake: its files are its
    tables' versions. `why` is the message's reason and the hint: a read's by default
    (files.pack's too); files.unpack's target gives its own."""
    if answer["kind"] == "lake":
        reason, hint = why
        raise _err(
            ErrorCategory.INVALID_INPUT,
            "LAKE_FILES_REFUSED",
            f"{answer['scope']} is a lake: {reason}",
            hint,
        )


def _one(params: SourceParams, answer: Mapping[str, Any]) -> tuple[Input, Classification]:
    path, label = _file(params, answer), relative(params)
    if not path.is_file():
        raise _missing(params, path, label)
    return Input.of(path, label), strictest(_place_level(params, answer), params.classification)


def _pattern(params: SourceParams, answer: Mapping[str, Any]) -> Found:
    folder, wanted = Path(answer["path"]), relative(params)
    if not folder.is_dir():
        raise not_found(params, wanted, [])
    names, links = _matching(folder, str(params.name))
    if not names:
        raise not_found(params, wanted, file_names(folder))
    fmt = _pattern_format(params, names)
    inputs = tuple(Input.of(folder / n, _join(params.dir, n)) for n in names)
    level_ = strictest(_place_level(params, answer), params.classification)
    if not links:
        return Found(inputs, fmt, level_, pattern=True)
    skipped = Issue(
        "LINKS_SKIPPED",
        f"skipped {links} link{'s' if links > 1 else ''} matching {wanted}",
        "A pattern reads regular files only; copy the file a link points at into the folder "
        "to read it.",
    )
    return Found(inputs, fmt, level_, (skipped,), pattern=True)


def _matching(folder: Path, pattern: str) -> tuple[list[str], int]:
    """The regular files in `folder` whose names match `pattern` (`fnmatch`: without case on
    Windows, as its file system), sorted by name; and how many links matched. Dotfiles and
    `*.part` (a download not finished) are left out, as are folders."""
    names, links = [], 0
    with os.scandir(folder) as entries:
        for entry in entries:
            name = entry.name
            if name.startswith(".") or name.endswith(".part"):
                continue
            if not fnmatch.fnmatch(name, pattern):
                continue
            if entry.is_symlink() or entry.is_junction():
                links += 1
            elif entry.is_file(follow_symlinks=False):
                names.append(name)
    return sorted(names), links


def _kinds(names: list[str]) -> str:
    """The kinds of file in `names`, by extension: `.csv and .xlsx files`, and `files with
    no extension` (five extensions at most, then how many more)."""
    suffixes = sorted({PurePosixPath(n).suffix.lower() for n in names})
    named = [s for s in suffixes if s]
    shown = named[:5] + ([f"{len(named) - 5} more"] if len(named) > 5 else [])
    text = ""
    if shown:
        text = " and ".join([", ".join(shown[:-1]), shown[-1]]) if len(shown) > 1 else shown[0]
        text += " files"
    if "" in suffixes:
        text += f"{', and ' if text else ''}files with no extension"
    return text


def _pattern_format(params: SourceParams, names: list[str]) -> str:
    """A pattern's format: `format`, the pattern's extension, or its files' if they agree."""
    named = params.format or format_of(str(params.name))
    if named is not None:
        return named
    found = {format_of(n) for n in names}
    if len(found) > 1:
        raise _invalid(
            f"the pattern {relative(params)} matches {_kinds(names)}",
            "Narrow the pattern to one kind of file (e.g. orders_*.csv), or pass format=.",
            "FORMAT_MIXED",
        )
    (fmt,) = found
    if fmt is None:
        raise _invalid(
            f"cannot tell the format of the files {relative(params)} matches",
            f"Pass format= one of: {', '.join(get_args(FileFormat))} (e.g. format='csv').",
            "FORMAT_REQUIRED",
        )
    return fmt


def staged(params: SourceParams, temp: Path) -> Found:
    """The runtime's copy of an outside file, which main put in the call's temp folder while
    planning (`planner.stage`). Its rows are internal, or the stricter level the calling
    operation passed; a READ_FROM_OUTSIDE warning says how to read it more than once."""
    name = staged_name(str(params.outside))
    path = temp / name
    if not path.is_file():
        raise _err(
            ErrorCategory.INTERNAL,
            "STAGED_FILE_MISSING",
            f"the copy of {name} is not in the call's temp folder",
            "Main copies an outside file in before the runtime reads it; run the call again, "
            "and report it with the run id if this repeats.",
        )
    level_ = strictest("internal", params.classification)
    copied = Issue(
        "READ_FROM_OUTSIDE",
        f"read a copy of {params.outside}, classified {level_}",
        "To read it more than once, copy it in once: debox storage copy-in SCOPE PATH",
    )
    return Found((Input.of(path, name, outside=True),), params.source_format(), level_, (copied,))


def _missing(params: SourceParams, path: Path, label: str) -> DeboxError:
    """NOT_A_FILE for a folder or a device, else FILE_NOT_FOUND with the close names."""
    if path.exists():
        return _invalid(
            f"{params.scope}:{label} is a folder, not a file"
            if path.is_dir()
            else f"{params.scope}:{label} is not a regular file",
            f"Name a file in it (dir={label!r}, name='a.csv'), or every file a pattern "
            "matches (name='*.csv')."
            if path.is_dir()
            else "Name a regular file.",
            "NOT_A_FILE",
        )
    return not_found(params, label, file_names(path.parent))


def file_names(folder: Path) -> list[str]:
    """The names of the regular files in `folder` (dotfiles left out), for close names;
    nothing when it cannot be listed."""
    try:
        return sorted(
            e.name for e in folder.iterdir() if not e.name.startswith(".") and e.is_file()
        )
    except OSError:
        return []


def not_found(params: SourceParams, wanted: str, names: list[str]) -> DeboxError:
    """FILE_NOT_FOUND for `wanted` (the file or pattern, with its folder) in the scope, with
    up to three close names from its folder's files, and what `[` does in a name."""
    near = close_names(str(params.name), names)
    listing = f"debox storage search --scope {params.scope} --name '*'"
    return _err(
        ErrorCategory.NOT_FOUND,
        "FILE_NOT_FOUND",
        f"no file {wanted} in {params.scope}",
        (f"Did you mean {', '.join(f'`{n}`' for n in near)}? " if near else "")
        + bracket_note(str(params.name))
        + f"To list the files: {listing}",
    )
