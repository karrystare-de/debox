"""`Cursor`: a fetch_many cursor in a notebook or script, DB-API style."""

from __future__ import annotations

import gc
from dataclasses import dataclass

import pyarrow as pa
import pytest

import debox_echo
from debox.api import Cursor, OperationError
from debox.core.params import Params
from debox.runtime import FetchConfig, FetchHandler, Handler, ModuleSpec, Outcome, Request
from debox.testing import inline_session

NOTES: list[str] = []


@dataclass(frozen=True, kw_only=True)
class NoteParams(Params):
    text: str


class Note(Handler):
    """Keep a note (a main-side write)."""

    name = "tally.note"
    module = "tally"
    params_cls = NoteParams
    safety_tier = "S1"

    def on_handle(self, request: Request) -> Outcome:
        NOTES.append(request.params.text)
        return Outcome(report={"noted": request.params.text})


@dataclass(frozen=True, kw_only=True)
class TallyParams(Params):
    n: int


class Tally(FetchHandler):
    """Count to n in pairs, noting that it opened (a deferred write)."""

    module = "tally"
    source_cls = TallyParams

    @classmethod
    def plan(cls, params, planner):
        planner.defer("tally.note", text=f"opened {params.n}")

    def batches(self, params, context):
        context.dispatch("tally.note", text=f"opened {params.n}")
        for start in range(0, params.n, 2):
            yield pa.record_batch({"i": pa.array(range(start, min(start + 2, params.n)))})


TALLY = ModuleSpec("tally", FetchConfig, (Note, *Tally.verbs()))


def ids(table: pa.Table, column: str = "id") -> list[int]:
    return table.column(column).to_pylist()


def run_of(s, run_id: str) -> dict:
    return dict(s.dispatch("runs.show", run_id=run_id).raise_for_error().report)


def test_cursor_fetch_one_and_fetch_all_continue_position():
    with inline_session(modules=(debox_echo.MODULE,)) as s:
        cur = s.echo.fetch_many(n=10, size=4)
        assert isinstance(cur, Cursor)
        assert ids(cur.to_arrow()) == [0, 1, 2, 3]  # the first batch
        one = cur.fetch_one()
        assert ids(one) == [4] and one.column_names == ["id", "name"]
        assert ids(cur.fetch_many(2)) == [5, 6]
        assert ids(cur.fetch_all()) == [7, 8, 9]
        # done: as in DB-API, more fetches give empty tables, with the columns
        for empty in (cur.fetch_one(), cur.fetch_many(), cur.fetch_all()):
            assert empty.num_rows == 0 and empty.column_names == ["id", "name"]
        shown = run_of(s, cur.run_id)
        assert shown["status"] == "success"
        assert shown["result"]["metrics"] == {"rows": 10, "batches": 4}
        html = cur._repr_html_()
        assert "<table>" in html and "done" in html and "10 rows" in html
        assert "done" in repr(cur)
        cur.close()  # nothing left to close


def test_cursor_close_applies_effects_and_finishes_one_run():
    NOTES.clear()
    with inline_session(modules=(TALLY,)) as s:
        cur = s.tally.fetch_many(n=7, size=2)
        assert ids(cur.to_arrow(), "i") == [0, 1]
        assert ids(cur.fetch_many(), "i") == [2, 3]
        assert NOTES == []  # deferred in the runtime: applied when the cursor closes
        assert run_of(s, cur.run_id)["status"] == "running"
        assert "open" in cur._repr_html_()
        cur.close()
        assert NOTES == ["opened 7"]
        cur.close()  # a second close does nothing
        assert NOTES == ["opened 7"]
        shown = run_of(s, cur.run_id)
        assert shown["status"] == "success"
        assert shown["result"]["metrics"] == {"rows": 4, "batches": 2}
        (child,) = shown["children"]  # the effect, recorded under the cursor's run
        assert child["operation"].strip() == "tally.note"
        top = s.dispatch("runs.recent", limit=20, top_level=True).report["runs"]
        assert [r["operation"] for r in top] == ["tally.fetch_many"]
        with pytest.raises(OperationError) as e:
            cur.fetch_many()
        assert e.value.code == "CURSOR_CLOSED" and "fetch_many" in e.value.hint

        with s.tally.fetch_many(n=7, size=2) as again:  # a context manager closes it too
            assert ids(again.fetch_one(), "i") == [2]
        assert NOTES == ["opened 7", "opened 7"]
        assert run_of(s, again.run_id)["result"]["metrics"] == {"rows": 3, "batches": 2}


def test_cursor_gc_closes():
    with inline_session(modules=(debox_echo.MODULE,)) as s:
        cur = s.echo.fetch_many(n=9, size=2)
        run_id = cur.run_id
        temps = s.context.temp / "inline"
        assert len(list(temps.iterdir())) == 1  # an open cursor keeps its temp folder
        del cur
        gc.collect()
        shown = run_of(s, run_id)
        assert shown["status"] == "success"
        assert shown["result"]["summary"] == {"opened": 1, "closed": 1, "yielded": 1}
        assert shown["result"]["metrics"] == {"rows": 2, "batches": 1}
        assert list(temps.iterdir()) == []
        assert s.dispatcher.next_batch(run_id).errors[0].code == "CURSOR_NOT_FOUND"


def test_session_close_closes_open_cursors():
    s = inline_session(modules=(debox_echo.MODULE,))
    a = s.echo.fetch_many(n=9, size=2)
    b = s.echo.fetch_many(n=9, size=4)
    temps = s.context.temp / "inline"
    assert len(list(temps.iterdir())) == 2
    s.close()
    assert list(temps.iterdir()) == []
    a.close()  # closing after the session closed does nothing
    with pytest.raises(OperationError) as e:
        b.fetch_many()
    assert e.value.code == "CURSOR_NOT_FOUND" and e.value.hint
    with inline_session(modules=(debox_echo.MODULE,)) as again:
        for cur in (a, b):
            shown = run_of(again, cur.run_id)
            assert shown["status"] == "success"
            assert shown["result"]["summary"]["closed"] == 1
