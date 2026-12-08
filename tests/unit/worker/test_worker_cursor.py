"""A worker that serves a cursor: `fetch_many` keeps the call open and answers batch requests
on its stdin until the source ends, main closes it, or main goes away."""

from __future__ import annotations

import io
import json
from pathlib import Path

from tests.unit.worker.worker_helpers import TIMEOUT_S, errors_of, make_ticket

from debox.artifacts.handlers import RegisterParams  # a test builds the plan's grant
from debox.contracts import BatchMessage, BatchRequest, DeferredGrant, RuntimeResult
from debox.core.ids import new_id
from debox.dispatch import channel as channel_module
from debox.dispatch.channel import write_frame
from debox.dispatch.planner import call_of
from debox.dispatch.values import read_value
from debox.worker import __main__ as worker_main


def cursor_ticket(tmp_path, n=5, size=2, **changes):
    return make_ticket(
        tmp_path, operation="echo.fetch_many", params={"n": n, "size": size, **changes}
    )


def next_batch(worker, ticket, request: BatchRequest) -> tuple[BatchMessage, list[int]]:
    worker.channel.request(request)
    return read_batch(worker, ticket)


def read_batch(worker, ticket) -> tuple[BatchMessage, list[int]]:
    message = worker.channel.receive()
    assert isinstance(message, BatchMessage), message
    return message, ids_of(ticket, message)


def ids_of(ticket, message: BatchMessage) -> list[int]:
    if message.value_file is None:
        return []
    table = read_value(Path(ticket.temp) / message.value_file)
    ids = table.column("id").to_pylist()
    del table  # Windows: the memory map holds the file until the table is gone
    return ids


def test_worker_cursor_batches_then_final_envelope(worker, tmp_path):
    ticket = cursor_ticket(tmp_path, n=5, size=2)
    worker.channel.send_ticket(ticket)
    first, ids = read_batch(worker, ticket)
    assert (first.rows, first.done, ids) == (2, False, [0, 1])
    second, ids = next_batch(worker, ticket, BatchRequest(size=2))
    assert (second.rows, second.done, ids) == (2, False, [2, 3])
    third, ids = next_batch(worker, ticket, BatchRequest(size=2))
    assert (third.rows, third.done, ids) == (1, True, [4])  # the source ran out
    final = worker.channel.receive()
    assert isinstance(final, RuntimeResult) and final.ticket_id == ticket.ticket_id
    assert final.outcome["status"] == "success", final.outcome["errors"]
    assert final.outcome["metrics"] == {"rows": 5, "batches": 3}
    assert final.value_file is None
    assert worker.process.wait(timeout=TIMEOUT_S) == 0


def test_a_request_can_change_the_batch_size(worker, tmp_path):
    ticket = cursor_ticket(tmp_path, n=10, size=2)
    worker.channel.send_ticket(ticket)
    read_batch(worker, ticket)
    message, ids = next_batch(worker, ticket, BatchRequest(size=5))
    assert (message.rows, ids) == (5, [2, 3, 4, 5, 6])


def test_close_request_cancels_the_source_and_sends_the_final_envelope(worker, tmp_path):
    ticket = cursor_ticket(tmp_path, n=10, size=2)
    worker.channel.send_ticket(ticket)
    read_batch(worker, ticket)
    worker.channel.request(BatchRequest(close=True))
    final = worker.channel.receive()  # no batch: the close is answered by the result
    assert isinstance(final, RuntimeResult)
    assert final.outcome["status"] == "success", final.outcome["errors"]
    assert final.outcome["report"]["closed"] == 1  # the source was cancelled
    assert worker.process.wait(timeout=TIMEOUT_S) == 0


def test_worker_closes_cursor_on_stdin_eof(worker, tmp_path):
    ticket = cursor_ticket(tmp_path, n=10, size=2)
    worker.channel.send_ticket(ticket)
    read_batch(worker, ticket)
    worker.process.stdin.close()  # main went away mid-cursor
    final = worker.channel.receive()
    assert isinstance(final, RuntimeResult)
    assert final.outcome["status"] == "success", final.outcome["errors"]
    assert final.outcome["report"]["closed"] == 1
    assert worker.process.wait(timeout=TIMEOUT_S) == 0


def test_a_request_is_read_as_size_only(worker, tmp_path):
    ticket = cursor_ticket(tmp_path, n=6, size=2)
    worker.channel.send_ticket(ticket)
    read_batch(worker, ticket)
    # a request is read as its size only: the extra fields name calls the ticket never planned
    payload = json.dumps(
        {
            "size": 2,
            "close": False,
            "operation": "echo.say",
            "params": {"text": "sneak"},
            "children": [{"operation": "echo.say", "params": {"text": "sneak"}}],
            "effects": [{"module": "artifacts", "operation": "artifacts.register"}],
        }
    ).encode("utf-8")
    write_frame(worker.process.stdin, "request", payload)
    message, ids = read_batch(worker, ticket)
    assert (message.rows, ids) == (2, [2, 3])
    worker.channel.request(BatchRequest(close=True))
    final = worker.channel.receive()
    assert isinstance(final, RuntimeResult)
    assert final.child_runs == () and final.effects == ()
    assert "sneak" not in worker.stderr()


def test_a_call_the_ticket_did_not_plan_is_refused_in_the_worker(worker, tmp_path):
    ticket = make_ticket(
        tmp_path, operation="echo.sneak", params={"operation": "echo.say"}, features=("echo",)
    )
    (error,) = errors_of(worker.run(ticket))
    assert error["code"] == "NOT_GRANTED"


def test_fetch_one_worker_exits_without_cursor(worker, tmp_path):
    ticket = make_ticket(tmp_path, operation="echo.fetch_one", params={"n": 3, "batch": 2})
    result = worker.run(ticket)  # a result and no batch frame
    assert result.outcome["status"] == "success", result.outcome["errors"]
    assert worker.process.wait(timeout=TIMEOUT_S) == 0


def test_an_empty_source_sends_one_done_batch_then_the_result(worker, tmp_path):
    ticket = cursor_ticket(tmp_path, n=0, size=2)
    worker.channel.send_ticket(ticket)
    first, ids = read_batch(worker, ticket)
    assert (first.rows, first.done, ids) == (0, True, [])
    final = worker.channel.receive()
    assert isinstance(final, RuntimeResult) and final.outcome["status"] == "success"
    assert worker.process.wait(timeout=TIMEOUT_S) == 0


def test_a_cursor_that_fails_to_open_sends_a_done_batch_then_the_failure(worker, tmp_path):
    ticket = make_ticket(tmp_path, operation="echo.fetch_many", params={"size": 2})  # no n
    worker.channel.send_ticket(ticket)
    first, _ = read_batch(worker, ticket)
    assert first.done and first.value_file is None
    final = worker.channel.receive()
    assert isinstance(final, RuntimeResult) and errors_of(final)


def test_garbage_after_the_ticket_closes_the_cursor_with_a_hinted_error(worker, tmp_path):
    ticket = cursor_ticket(tmp_path, n=10, size=2)
    worker.channel.send_ticket(ticket)
    read_batch(worker, ticket)
    worker.process.stdin.write(b"not a frame at all")
    worker.process.stdin.flush()
    final = worker.channel.receive()
    assert isinstance(final, RuntimeResult)
    (error,) = errors_of(final)
    assert error["code"] == "CHANNEL_CORRUPT" and error["hint"]
    assert worker.process.wait(timeout=TIMEOUT_S) == 0


def test_a_request_of_the_wrong_kind_has_the_named_corrupt_hint(worker, tmp_path):
    ticket = make_ticket(
        tmp_path,
        operation="echo.fetch_many",
        params={"n": 10, "size": 2},
        runtime="default",
    )
    worker.channel.send_ticket(ticket)
    read_batch(worker, ticket)
    write_frame(worker.process.stdin, "ticket", b"{}")  # a frame only main's first send is
    final = worker.channel.receive()
    (error,) = errors_of(final)
    assert error["code"] == "CHANNEL_CORRUPT"
    assert "a ticket frame where it expected a request" in error["message"]
    assert "debox runtimes check default" in error["hint"]  # the runtime is known: name it
    assert "NAME" not in error["hint"]


def test_garbage_request_hint_names_the_runtime(worker, tmp_path):
    ticket = make_ticket(
        tmp_path, operation="echo.fetch_many", params={"n": 10, "size": 2}, runtime="default"
    )
    worker.channel.send_ticket(ticket)
    read_batch(worker, ticket)
    worker.process.stdin.write(b"not a frame at all")
    worker.process.stdin.flush()
    (error,) = errors_of(worker.channel.receive())
    assert error["code"] == "CHANNEL_CORRUPT" and "debox runtimes check default" in error["hint"]


# -- in-process: the serving loop ----------------------------------------------------------


def registering(tmp_path, **params):
    """A cursor ticket whose source registers an artifact when it opens, as a plan granted."""
    planned = RegisterParams(type="echo", name="early", id="ID-MAIN")
    grant = DeferredGrant(call_of("echo", "artifacts.register", planned), ids={"id": "ID-MAIN"})
    return make_ticket(
        tmp_path,
        operation="echo.fetch_many",
        params={"n": 6, "size": 2, "register": "early", **params},
        deferred=(grant,),
    )


def assert_early_effect_kept(result: RuntimeResult) -> None:
    (effect,) = result.effects
    assert effect.operation == "artifacts.register" and effect.params["name"] == "early"


def served(
    tmp_path, requests: list[BatchRequest], max_frame: int | None = None, patch=None, ticket=None
):
    """Run a cursor ticket through the worker's own loop with `requests` on its stdin."""
    sent = io.BytesIO()
    for request in requests:
        write_frame(sent, "request", request.to_bytes())
    channel_in = io.BytesIO(sent.getvalue())
    if patch is not None:  # after the requests were framed
        patch.setattr(channel_module, "MAX_FRAME", max_frame)
    channel_out = io.BytesIO()
    result = worker_main._run(
        ticket or cursor_ticket(tmp_path, n=6, size=2), channel_in, channel_out
    )
    return result, channel_out


def test_an_oversized_batch_frame_fails_the_call_but_keeps_its_effects(tmp_path, monkeypatch):
    result, out = served(tmp_path, [BatchRequest(size=2)], max_frame=10, patch=monkeypatch)
    (error,) = errors_of(result)
    assert error["code"] == "FRAME_TOO_LARGE" and error["hint"]
    assert out.getvalue() == b""  # nothing half-written to the channel


def test_a_later_oversized_batch_keeps_the_effects_made_before_it(tmp_path, monkeypatch):
    # the limit fits the first batch (2 rows) and not the second (100 rows: two digits more)
    fits = len(BatchMessage(2, f"value-{new_id()}.arrow", False).to_bytes())
    ticket = registering(tmp_path, n=200)
    requests = [BatchRequest(size=100)]
    result, out = served(tmp_path, requests, max_frame=fits, patch=monkeypatch, ticket=ticket)
    (error,) = errors_of(result)
    assert error["code"] == "FRAME_TOO_LARGE" and error["hint"]
    assert_early_effect_kept(result)
    sent = io.BytesIO(out.getvalue())
    kinds = []
    while sent.tell() < len(out.getvalue()):
        kinds.append(channel_module.read_frame(sent)[0])
    assert kinds == ["batch"]  # the first fit; the second never reached the channel


def test_a_source_that_unplans_a_call_on_its_second_batch_is_refused_in_the_worker(
    worker, tmp_path
):
    ticket = registering(tmp_path, fault="sneak", fault_at=1)
    worker.channel.send_ticket(ticket)
    first, ids = read_batch(worker, ticket)
    assert (first.rows, first.done, ids) == (2, False, [0, 1])
    worker.channel.request(BatchRequest(size=2))  # its second take dispatches echo.say
    done = worker.channel.receive()
    assert isinstance(done, BatchMessage) and done.done and done.rows == 0
    final = worker.channel.receive()
    assert isinstance(final, RuntimeResult)
    (error,) = errors_of(final)
    assert error["code"] == "NOT_GRANTED" and error["hint"]
    assert final.child_runs == ()  # the refused call left no run
    assert_early_effect_kept(final)  # the effect before it still goes back
    assert [e.operation for e in final.effects] == ["artifacts.register"]
    assert worker.process.wait(timeout=TIMEOUT_S) == 0
    assert "sneak" not in worker.stderr()


def test_a_source_that_fails_mid_cursor_sends_an_empty_done_batch_then_the_failure(
    worker, tmp_path
):
    ticket = registering(tmp_path, fault="fail", fault_at=1)
    worker.channel.send_ticket(ticket)
    read_batch(worker, ticket)
    worker.channel.request(BatchRequest(size=2))
    failed, ids = read_batch(worker, ticket)
    assert (failed.rows, failed.done, ids) == (0, True, [])
    final = worker.channel.receive()
    assert isinstance(final, RuntimeResult)
    (error,) = errors_of(final)
    assert error["code"] == "ECHO_SOURCE_FAILED" and error["hint"]
    assert "SECRET-ROW" not in str(final.outcome)  # the code and message only
    assert_early_effect_kept(final)
    assert worker.process.wait(timeout=TIMEOUT_S) == 0


def test_a_batch_that_cannot_be_written_closes_the_cursor_failed(tmp_path):
    gone = tmp_path / "gone"
    ticket = make_ticket(
        tmp_path, operation="echo.fetch_many", params={"n": 6, "size": 2}, temp=str(gone)
    )
    result = worker_main._run(ticket, io.BytesIO(), io.BytesIO())
    (error,) = errors_of(result)
    assert error["code"] == "VALUE_NOT_WRITTEN" and error["hint"]
