"""XML files into Arrow, streamed through defusedxml's `iterparse` (imported where it is
used): one row per record element, and no more of the document held than one record.

`records` (`XmlOptions.steps`) is a path of element names from the root (`orders/order`) or
at any depth (`//order`), followed one element at a time: each open element knows the steps
matched up to it, so a match costs the same at any depth. Namespaces are left out, in `records`
and in the columns. Records do not nest: inside one, an element of the same
name is one of its columns. A record's columns, by local name:

- each child element's text, `amount`; its attributes, `amount/@unit`; its own children,
  `customer/name`, and so on down;
- the record's attributes, `@id`;
- text beside child elements, or a record's own text, `#text` (`customer/#text`) when it is
  not blank.

Text is kept as written, and an empty element is null. Each element may appear once in a
record: a repeated child is XML_REPEATED_ELEMENT, whose hint gives the `records` that reads a
row per child. Every value is text; `types` sets a column's type, cast as CSV casts text
(XML_CAST_FAILED names the record).

Each file is read twice, streaming both times: first every file for its columns (in the order
first seen) and its errors, so a file that breaks these rules yields no row; then for the rows,
cast to `types` a batch at a time. A
pattern's files have the columns of the first file with records (SCHEMA_MISMATCH otherwise).
A file where nothing matches is RECORD_PATH_NOT_FOUND, with the paths of the elements seen,
unless the records' parent is there and holds no element at all (`<orders/>`, an empty list):
that file adds no row. A parent holding other elements is no proof of an empty list (it is
how a typo in the last name looks), so it is refused too. A document that
declares entities, or refers to an outside one, is XML_UNSAFE: defusedxml refuses it before
anything is expanded or fetched. Elements nested deeper than MAX_DEPTH are XML_TOO_DEEP. Messages
name the file, the record and the column, never a value.
"""

from __future__ import annotations

import contextlib
import difflib
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from debox.contracts import Issue
from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch import XmlOptions
from debox.dispatch.files import arrow_type
from debox_files.configs import FilesConfig
from debox_files.reading import (
    CastFailed,
    Tagged,
    Warn,
    cast_failed,
    cast_text,
    chunks,
    no_typed_column,
    same_columns,
    unreadable,
    unsafe_xml,
)
from debox_files.sources import Input

if TYPE_CHECKING:
    import pyarrow as pa

CODE = "XML_UNREADABLE"
SEEN = 1_000  # the element paths kept, while no record is found, for RECORD_PATH_NOT_FOUND
MAX_DEPTH = 256  # no data nests deeper; a file that does would cost time and stack per level
UNSAFE_HINT = (
    "Export the file again without entity declarations (a DTD inside <!DOCTYPE ... [ ]>): "
    "debox never expands XML entities nor fetches outside ones."
)

# the declaration's encoding name: a letter, then letters, digits, `.`, `_` and `-`
_DECLARED = re.compile(
    rb"\A(?:\xef\xbb\xbf)?\s*<\?xml\s[^>]*?encoding\s*=\s*[\"']([A-Za-z][\w.-]{0,39})[\"']"
)

Row = dict[str, str | None]


@dataclass(frozen=True)
class _Record:
    index: int  # the input it came from
    number: int  # its place among the file's records, from 1
    row: Row


def read(inputs: Sequence[Input], options: XmlOptions, config: FilesConfig, warn: Warn) -> Tagged:
    """The records of every file, in order, in the first file's columns."""
    import pyarrow as pa

    path = _Path(options.steps(), options.records.strip())
    scans = [_scan(item, path) for item in inputs]
    _left_out(inputs, scans, path, warn)
    found = [i for i, scan in enumerate(scans) if scan.count]
    names: list[str] = list(scans[found[0]].names) if found else []
    for index in found[1:]:
        same_columns(inputs[found[0]], inputs[index], names, list(scans[index].names))
    schema = _schema(names, options, inputs[found[0]].label if found else "")
    records = (
        _Record(index, number, row)
        for index in found
        for number, row in _walk(inputs[index], path)
        if row  # a record with nothing in it is not a row
    )
    for chunk in chunks(records, config.fetch_size):
        yield chunk[0].index, _batch(inputs[chunk[0].index], chunk, schema)
    if not found:  # no record in any file: no columns, no rows
        yield 0, pa.RecordBatch.from_pylist([], schema=schema)


@dataclass(frozen=True)
class _At:
    """Where an open element stands in `records`: how many of its steps match, ending at this
    element (`at`), and how many match above it with elements allowed between (`kept`: the
    next step is one at any depth)."""

    at: frozenset[int] = frozenset()
    kept: frozenset[int] = frozenset()


DOCUMENT = _At(frozenset({0}))  # above the root: no step matched yet
INSIDE = _At()  # in a record: records do not nest


class _Path:
    """`records`, followed one element at a time from the document down."""

    def __init__(self, steps: Sequence[tuple[bool, str]], text: str) -> None:
        self.text = text  # as the person wrote it, for hints
        self.last = steps[-1][1]
        self._names = tuple(name for _, name in steps)
        self._gaps = tuple(anywhere for anywhere, _ in steps)  # elements may come before it

    def enter(self, parent: _At, name: str) -> _At:
        """Where a child named `name` of an element at `parent` stands."""
        done = [n for n in parent.at | parent.kept if n < len(self._names)]
        return _At(
            frozenset(n + 1 for n in done if self._names[n] == name),
            frozenset(n for n in done if self._gaps[n]),
        )

    def is_record(self, here: _At) -> bool:
        return len(self._names) in here.at

    def is_parent(self, here: _At) -> bool:
        """Whether an element at `here` is where the records would be (`orders` for
        `orders/order`; never the document, for a path of one name)."""
        return len(self._names) > 1 and len(self._names) - 1 in here.at


@dataclass
class _Scan:
    """What the first pass over a file found: how many records hold something, their columns
    in the order first seen, the records that hold nothing, and (until a record is found)
    whether the records' parent is there and holds any element, and the paths of the elements
    seen and how often."""

    count: int = 0
    names: dict[str, None] = field(default_factory=dict)
    empty: int = 0  # records with no attribute, element or text
    first_empty: int | None = None
    parent: bool = False
    crowded: bool = False  # a parent of the records holds an element (that is not one)
    paths: dict[str, int] = field(default_factory=dict)

    @property
    def records(self) -> int:
        return self.count + self.empty

    @property
    def empty_list(self) -> bool:
        """No record, and the records' parent is there and holds no element: `<orders/>`."""
        return not self.records and self.parent and not self.crowded

    def saw(self, names: Sequence[str], parent: _At, here: _At, path: _Path) -> None:
        """An element opened: `names` down to it, where its parent and it stand."""
        if self.records:
            return
        key = "/".join(names)
        if key in self.paths:
            self.paths[key] += 1
        elif len(self.paths) < SEEN:
            self.paths[key] = 1
        self.parent = self.parent or path.is_parent(here)
        self.crowded = self.crowded or path.is_parent(parent)


def _scan(item: Input, path: _Path) -> _Scan:
    scan = _Scan()
    for number, row in _walk(item, path, scan):
        if row:
            scan.count += 1
            scan.names.update(dict.fromkeys(row))
        else:
            scan.empty += 1
            scan.first_empty = scan.first_empty or number
    if not scan.records and not scan.empty_list:
        raise _not_found(item, path, scan)
    return scan


def _left_out(inputs: Sequence[Input], scans: Sequence[_Scan], path: _Path, warn: Warn) -> None:
    """XML_RECORDS_EMPTY, counting the records that hold nothing, which are not rows."""
    count = sum(scan.empty for scan in scans)
    if not count:
        return
    first = next(i for i, scan in enumerate(scans) if scan.empty)
    many = count > 1
    warn(
        Issue(
            "XML_RECORDS_EMPTY",
            f"{count} record{'s' if many else ''} <{path.last}> hold{'' if many else 's'} "
            f"nothing (no attribute, element or text) and {'were' if many else 'was'} left "
            f"out (the first: {inputs[first].label}, record {scans[first].first_empty})",
            "They have no value to read. If the values are elsewhere, check that records "
            "names the element that repeats with them.",
        )
    )


def _walk(item: Input, path: _Path, scan: _Scan | None = None) -> Iterator[tuple[int, Row]]:
    """The records of one file, numbered from 1, as rows. An element that ends outside a
    record is dropped from the tree at once, and so is each record once it is a row. Inside
    a record, an element its parent already holds is XML_REPEATED_ELEMENT as it starts, so
    a `records` that names the list rather than its items fails before it holds the list."""
    names: list[str] = []  # the open elements' local names, root first
    parents: list[Any] = []  # the open elements
    places = [DOCUMENT]  # where the document and each open element stand in `records`
    depth: int | None = None  # the open record's depth, inside one
    kids: list[set[str]] = []  # in a record, the names each open element holds so far
    number = 0
    with contextlib.closing(_events(item)) as events:  # the file closes when the walk stops
        for event, element in events:
            if event == "start":
                names.append(_local(element.tag))
                parents.append(element)
                if len(names) > MAX_DEPTH:
                    raise _too_deep(item)
                if depth is not None:
                    if names[-1] in kids[-1]:
                        raise _repeated(_Where(item, number, path), "/".join(names[depth:]))
                    kids[-1].add(names[-1])
                    kids.append(set())
                here = INSIDE if depth is not None else path.enter(places[-1], names[-1])
                if scan is not None:
                    scan.saw(names, places[-1], here, path)
                places.append(here)
                if depth is None and path.is_record(here):
                    depth, number, kids = len(names), number + 1, [set()]
                continue
            if depth == len(names):
                yield number, _row(element, _Where(item, number, path))
                depth = None
            elif depth is not None:
                kids.pop()
            names.pop()
            parents.pop()
            places.pop()
            if depth is None:  # nothing holds it any more
                element.clear()
                if parents:
                    parents[-1].remove(element)


def _events(item: Input) -> Iterator[tuple[str, Any]]:
    """defusedxml's start and end events over `item`, its errors named (and only its: what
    the walk raises passes by)."""
    from defusedxml import DefusedXmlException
    from defusedxml.ElementTree import ParseError, iterparse

    try:
        with item.path.open("rb") as file:
            yield from iterparse(file, events=("start", "end"))
    except DefusedXmlException:
        raise unsafe_xml(item.label, UNSAFE_HINT) from None
    except ParseError as exc:
        line, column = exc.position
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            CODE,
            f"{item.label} is not well-formed XML: line {line}, column {column + 1} breaks it",
            "Check that the file is complete XML (one root element, every tag closed); pass "
            "format= if it is another format.",
        ) from None
    except (ValueError, LookupError):  # a multi-byte encoding, or a name Python does not know
        raise _encoding(item) from None
    except OSError as exc:
        raise unreadable(CODE, item.label, exc) from None


def _encoding(item: Input) -> DeboxError:
    """XML_ENCODING_UNSUPPORTED, naming the encoding the file's declaration gives."""
    try:
        with item.path.open("rb") as file:
            found = _DECLARED.match(file.read(512))
    except OSError:
        found = None
    which = repr(found[1].decode("ascii")) if found else "an encoding"
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "XML_ENCODING_UNSUPPORTED",
        f"{item.label} is in {which}, which the XML parser does not read (it reads UTF-8, "
        "UTF-16 and encodings of one byte a character)",
        "Save the file as UTF-8, then read it again.",
    )


@dataclass(frozen=True)
class _Where:
    """The record being made a row, for its errors."""

    item: Input
    number: int
    path: _Path


def _row(record: Any, where: _Where) -> Row:
    row: Row = {}
    children = list(record)
    if not children and (record.text or "").strip():  # a record of text alone
        _put(row, "#text", record.text, where)
    _add(record, "", children, row, where)
    return row


def _add(element: Any, path: str, children: list[Any], row: Row, where: _Where) -> None:
    """`element`'s value, attributes and children into `row`, under `path` ("" for the
    record): a leaf's text is `path`, other text `path/#text`, attributes `path/@name`."""
    prefix = f"{path}/" if path else ""
    if path and not children:
        _put(row, path, element.text or None, where)
    elif children and (text := _mixed(element, children)) is not None:
        _put(row, f"{prefix}#text", text, where)
    for key, value in element.attrib.items():
        _put(row, f"{prefix}@{_local(key)}", value or None, where)
    for child in children:  # each name once: the walk refused a repeat as it started
        _add(child, f"{prefix}{_local(child.tag)}", list(child), row, where)


def _mixed(element: Any, children: list[Any]) -> str | None:
    """The text beside an element's children, when it is more than layout."""
    text = "".join(t for t in (element.text, *(c.tail for c in children)) if t).strip()
    return text or None


def _put(row: Row, key: str, value: str | None, where: _Where) -> None:
    if key in row:  # two attributes of one local name, in two namespaces
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "XML_REPEATED_ELEMENT",
            f"{where.item.label}, record {where.number}: `{key}` appears twice (namespaces "
            "are left out of column names)",
            "Rename one of them in the file.",
        )
    row[key] = value


def _repeated(where: _Where, child: str) -> DeboxError:
    name = child.rsplit("/", 1)[-1]
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "XML_REPEATED_ELEMENT",
        f"{where.item.label}, record {where.number}: <{name}> appears more than once in one "
        f"<{where.path.last}> (`{child}`)",
        "A record's elements become its columns, so each may appear once. To read one row "
        f"per <{name}>: xml={{'records': '{where.path.text.rstrip('/')}/{child}'}}.",
    )


def _too_deep(item: Input) -> DeboxError:
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "XML_TOO_DEEP",
        f"{item.label} nests elements more than {MAX_DEPTH} deep, which files does not read",
        "Data never nests that deep: check that it is the file you meant, or flatten it "
        "before reading.",
    )


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _not_found(item: Input, path: _Path, scan: _Scan) -> DeboxError:
    seen = list(scan.paths)
    exact = [p for p in seen if p.rsplit("/", 1)[-1] == path.last]
    if exact:
        near = f"Did you mean `{exact[0]}` (or `//{path.last}`, at any depth)? "
    else:
        anywhere = [f"//{p.rsplit('/', 1)[-1]}" for p in seen]
        close = difflib.get_close_matches(path.text, list(dict.fromkeys(seen + anywhere)), n=1)
        near = f"Did you mean `{close[0]}`? " if close else ""
    repeating = [p for p in seen if scan.paths[p] > 1]
    if repeating:
        listing = "Elements that repeat: " + ", ".join(
            f"`{p}` ({scan.paths[p]})" for p in repeating[:5]
        )
    else:
        listing = "Elements: " + ", ".join(f"`{p}`" for p in seen[:10])
    return DeboxError(
        ErrorCategory.INVALID_INPUT,
        "RECORD_PATH_NOT_FOUND",
        f"{item.label}: no element matches records={path.text!r}",
        near + listing + ".",
    )


def _schema(names: list[str], options: XmlOptions, label: str) -> pa.Schema:
    """Every column text, but those `types` sets. A name `types` gives that no record has is
    COLUMN_NOT_FOUND (checked only when there are records: an empty export reads empty)."""
    import pyarrow as pa

    if names:
        for name in options.types:
            if name not in names:
                raise no_typed_column(label, name, names, "xml")
    types = {n: arrow_type(t) for n, t in options.types.items()}
    return pa.schema([(n, types.get(n, pa.string())) for n in names])


def _batch(item: Input, rows: list[_Record], schema: pa.Schema) -> pa.RecordBatch:
    """Rows of one file as `schema`; XML_CAST_FAILED names the record a value would not fit."""
    import pyarrow as pa

    arrays = []
    for target in schema:
        column = pa.array([r.row.get(target.name) for r in rows], pa.string())
        if not pa.types.is_string(target.type):
            try:
                column = cast_text(column, target.type)
            except CastFailed as failed:
                what = (
                    "text cannot be read as that type"
                    if failed.at is None
                    else f"record {rows[failed.at].number} holds a value that is not one"
                )
                raise cast_failed("XML_CAST_FAILED", item.label, target, what, "xml") from None
        arrays.append(column)
    return pa.RecordBatch.from_arrays(arrays, schema=schema)
