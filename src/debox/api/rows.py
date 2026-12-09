"""Facade results: `Item` (one record) and `Rows` (a list of records), with notebook HTML."""

from __future__ import annotations

import html
import json
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from debox.core.errors import DeboxError, ErrorCategory

HTML_ROWS = 50
TEXT_WIDTH = 40


def shape_of(report: Mapping[str, Any], executor_keys: Sequence[str] = ()) -> dict[str, Any]:
    """The keys of a report that decide its shape (one list of records is a table): what
    the handler reported, without the keys an executor added to say how it ran the call
    (`DispatchResult.executor_keys`). A handler's own `runtime` key counts like any other,
    so a call has one shape inline and in a runtime."""
    return {k: v for k, v in report.items() if k not in executor_keys}


def cell(value: Any) -> str:
    """One value as short text: None is '-', containers are compact JSON."""
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, Mapping | list | tuple):
        return json.dumps(value, default=str, separators=(",", ":"))
    return visible(str(value))


def visible(text: str) -> str:
    """Control characters (newlines, ANSI escapes) as visible escapes, so a value cannot
    break a table or recolor the terminal."""
    if text.isprintable():
        return text
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in text)


def _clip(text: str, width: int = TEXT_WIDTH) -> str:
    return text if len(text) <= width else text[: width - 1] + "…"


def columns(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    return list(dict.fromkeys(k for r in rows for k in r))


def text_table(rows: Sequence[Mapping[str, Any]]) -> str:
    """Aligned plain-text table; wide cells are cut with '…'."""
    cols = columns(rows)
    body = [[_clip(cell(r.get(c))) for c in cols] for r in rows]
    widths = [max(len(c), *(len(b[i]) for b in body)) for i, c in enumerate(cols)]
    return "\n".join(
        "  ".join(v.ljust(w) for v, w in zip(line, widths, strict=True)).rstrip()
        for line in (cols, *body)
    )


def _html_table(header: list[str], body: list[list[Any]], more: int = 0) -> str:
    e = html.escape
    out = ["<table>", "<tr>" + "".join(f"<th>{e(h)}</th>" for h in header) + "</tr>"]
    out += ["<tr>" + "".join(f"<td>{e(cell(v))}</td>" for v in row) + "</tr>" for row in body]
    out.append("</table>")
    if more:
        out.append(f"<p>… {more} more rows</p>")
    return "\n".join(out)


class Item(Mapping[str, Any]):
    """One result record: a read-only mapping whose keys are also attributes.

    `item.name` and `item["name"]` are the same. Keys that clash with mapping methods
    (`items`, `keys`, `values`, `get`) or start with `_` are reachable only as
    `item["items"]`."""

    def __init__(self, data: Mapping[str, Any], result: Any = None) -> None:
        self._data = dict(data)
        self.result = result  # the DispatchResult (run id, warnings, in-process value)

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __getattr__(self, name: str) -> Any:
        try:
            return self.__dict__["_data"][name]
        except KeyError:
            keys = ", ".join(self.__dict__.get("_data", {}))
            raise AttributeError(f"no field {name!r}; fields: {keys}") from None

    def __dir__(self) -> list[str]:
        return [*super().__dir__(), *self._data]

    def __repr__(self) -> str:
        return "\n".join(f"{k}: {cell(v)}" for k, v in self._data.items()) or "(empty)"

    def _repr_html_(self) -> str:
        return _html_table(["key", "value"], [[k, v] for k, v in self._data.items()])


class Previewed(Item):
    """A report that comes with a preview table (`files.show`): a notebook shows the report,
    then the table; `to_arrow()` gives the table (None when the call made none)."""

    def __init__(self, data: Mapping[str, Any], result: Any = None, preview: Any = None) -> None:
        super().__init__(data, result)
        self._preview = preview  # a pyarrow.Table, or None

    def to_arrow(self) -> Any:
        """The preview as a `pyarrow.Table`, or None when there is none."""
        return self._preview

    def __repr__(self) -> str:
        report = super().__repr__()
        if self._preview is None:
            return report
        rows = self._preview.to_pylist()
        table = text_table(rows) if rows else "  ".join(self._preview.column_names) + "\n(no rows)"
        return f"{report}\n\n{table}"

    def _repr_html_(self) -> str:
        report = super()._repr_html_()
        if self._preview is None:
            return report
        rows = self._preview.to_pylist()
        shown = rows[:HTML_ROWS]
        body = [[r.get(c) for c in self._preview.column_names] for r in shown]
        table = _html_table(self._preview.column_names, body, len(rows) - len(shown))
        return f"{report}\n{table}"


class Rows(Sequence[dict[str, Any]]):
    """A list of records with table views for notebooks, Arrow and pandas."""

    def __init__(self, rows: Sequence[Mapping[str, Any]], result: Any = None) -> None:
        self._rows = [dict(r) for r in rows]
        self.result = result

    def __getitem__(self, i):  # int -> dict, slice -> Rows
        return Rows(self._rows[i], self.result) if isinstance(i, slice) else self._rows[i]

    def __len__(self) -> int:
        return len(self._rows)

    def __repr__(self) -> str:
        return text_table(self._rows) if self._rows else "(no rows)"

    def _repr_html_(self) -> str:
        if not self._rows:
            return "<p>(no rows)</p>"
        cols = columns(self._rows)
        shown = self._rows[:HTML_ROWS]
        body = [[r.get(c) for c in cols] for r in shown]
        return _html_table(cols, body, len(self._rows) - len(shown))

    def to_arrow(self):
        """The rows as a `pyarrow.Table`."""
        import pyarrow as pa

        return pa.Table.from_pylist(self._rows)

    def to_pandas(self):
        """The rows as a `pandas.DataFrame` (only if pandas is installed)."""
        try:
            import pandas as pd
        except ImportError:
            raise _missing("pandas", "uv pip install pandas (or use .to_arrow())") from None
        return pd.DataFrame(self._rows)


def _missing(package: str, fix: str) -> DeboxError:
    return DeboxError(
        ErrorCategory.UNSUPPORTED, "NOT_INSTALLED", f"{package} is not installed", f"Run: {fix}"
    )
