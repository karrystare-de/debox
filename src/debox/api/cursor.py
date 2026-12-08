"""`Cursor`: what `<module>.fetch_many` returns in a notebook or script, DB-API style.

The cursor itself lives where the call runs (a runtime); this object holds only its id and
the batch it fetched last, and keeps its session alive. Closing is idempotent. Dropping the
object releases it: a `weakref.finalize` only tells the Dispatcher, which closes the cursor
at the session's next call or when the session ends. A finalizer can run in the middle of
anything (the cyclic GC), so it runs no effects, run history or plugin code there.
"""

from __future__ import annotations

import html
import warnings
import weakref
from typing import TYPE_CHECKING, Any

from debox.api.errors import OperationError, checked
from debox.api.rows import HTML_ROWS, _html_table, _missing, text_table
from debox.contracts import DispatchResult
from debox.core.errors import ErrorCategory

if TYPE_CHECKING:
    import pyarrow as pa

    from debox.dispatch import Dispatcher


def _gone(result: DispatchResult) -> bool:
    """The cursor was closed already where it runs (by its session)."""
    return not result.ok and result.errors[0].code == "CURSOR_NOT_FOUND"


class Cursor:
    """An open `fetch_many` cursor. Each fetch continues where the last one stopped.

        cur = s.db.fetch_many(profile="erp", sql="select * from orders", size=1000)
        cur.to_arrow()    # the first 1,000 rows
        cur.fetch_many()  # the next 1,000
        cur.fetch_one()   # the next row
        cur.fetch_all()   # everything left
        cur.close()       # or `with s.db.fetch_many(...) as cur:`

    Every fetch returns a `pyarrow.Table`. Once the source has no more rows, fetches return
    an empty table with the columns; after `close()` they raise CURSOR_CLOSED. A cursor
    dropped without `close()` is closed at its session's next call, or when it ends.

    Use a cursor from one thread only. It takes no lock, so two threads race: a `close()` in
    one can run while the other's batch is being read, and `to_arrow()`, the row count and
    the batch count can mix steps from both. Share it only behind your own lock."""

    def __init__(
        self, dispatcher: Dispatcher, result: DispatchResult, owner: object = None
    ) -> None:
        self.result = result  # the latest step's result (the opening call's first)
        self.run_id = result.run_id  # the cursor is one run: debox runs show <run_id>
        self.operation = result.operation
        self._id = str(result.report["cursor"])
        self._dispatcher = dispatcher
        self._owner = owner  # its session: kept alive while the cursor is
        self._batch: pa.Table = result.value
        self._rows = self._batch.num_rows
        self._batches = 1
        self._done = bool(result.report["done"])  # no more rows; nothing open any more
        self._closed = False
        # the finalizer holds the dispatcher only, never this object or its session
        self._finalizer = weakref.finalize(self, dispatcher.release_cursor, self._id)
        if self._done:
            self._finalizer.detach()

    @property
    def closed(self) -> bool:
        """True once `close()` ran."""
        return self._closed

    # -- fetching ----------------------------------------------------------------------

    def fetch_many(self, size: int | None = None) -> pa.Table:
        """The next `size` rows (default: the size the cursor was opened with)."""
        self._check_open()
        if self._done:
            self._batch = self._batch.schema.empty_table()
            return self._batch
        result = self._dispatcher.next_batch(self._id, size)
        if result.report.get("done") is True:  # the cursor closed where it runs
            self._done = True
            self._finalizer.detach()
        checked(result, stacklevel=2)
        self.result, self._batch = result, result.value
        self._rows += self._batch.num_rows
        self._batches += 1
        return self._batch

    def fetch_one(self) -> pa.Table:
        """The next row, as a one-row table (no rows left: an empty table)."""
        return self.fetch_many(1)

    def fetch_all(self) -> pa.Table:
        """Every row left, as one table."""
        import pyarrow as pa

        self._check_open()
        parts = [self.fetch_many()]
        while not self._done:
            parts.append(self.fetch_many())
        self._batch = pa.concat_tables(parts)
        return self._batch

    def _check_open(self) -> None:
        if self._closed:
            raise OperationError(
                ErrorCategory.INVALID_INPUT,
                "CURSOR_CLOSED",
                f"this {self.operation} cursor is closed",
                f"Open a new one with {self.operation}(...).",
            )

    # -- closing -----------------------------------------------------------------------

    def close(self) -> None:
        """Close the cursor: its source is cancelled, its effects applied and its run
        finished. A second close, or one after the session closed, does nothing."""
        self._closed = True
        if self._finalizer.detach() is None:  # it ran out of rows, or was closed already
            return
        result = self._dispatcher.close_cursor(self._id)
        if not _gone(result):  # its session closed it
            self.result = checked(result, stacklevel=2)

    def __enter__(self) -> Cursor:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, *exc_info: object) -> None:
        if exc_type is None:
            self.close()
            return
        try:  # the block's own exception is the one to see: a failed close is a warning
            self.close()
        except OperationError as exc:
            warnings.warn(f"{exc.code} while closing the cursor: {exc.message}", stacklevel=2)

    # -- notebook niceties --------------------------------------------------------------

    def to_arrow(self) -> pa.Table:
        """The rows the last fetch returned (first: the opening batch)."""
        return self._batch

    def to_pandas(self) -> Any:
        """The last fetch's rows as a `pandas.DataFrame` (only if pandas is installed)."""
        try:
            import pandas  # noqa: F401
        except ImportError:
            raise _missing("pandas", "uv pip install pandas (or use .to_arrow())") from None
        return self._batch.to_pandas()

    def _state(self) -> str:
        state = "closed" if self._closed else "done" if self._done else "open"
        batches = f"{self._batches} batch{'es' * (self._batches != 1)}"
        return f"{self.operation} cursor, {state}: {self._rows} rows fetched in {batches}"

    def __repr__(self) -> str:
        rows = self._batch.slice(0, HTML_ROWS).to_pylist()
        more = self._batch.num_rows - len(rows)
        tail = f"\n… {more} more rows" if more else ""
        return self._state() + ("\n" + text_table(rows) + tail if rows else "\n(no rows)")

    def _repr_html_(self) -> str:
        shown = self._batch.slice(0, HTML_ROWS)
        body = [list(row) for row in zip(*(c.to_pylist() for c in shown.columns), strict=True)]
        more = self._batch.num_rows - shown.num_rows
        table = _html_table(self._batch.column_names, body, more)
        return f"<p>{html.escape(self._state())}</p>\n{table}"
