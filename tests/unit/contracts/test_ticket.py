from __future__ import annotations

import dataclasses
import datetime
import json

import pytest

from debox.contracts import (
    Answer,
    BatchMessage,
    BatchRequest,
    Call,
    DeferredGrant,
    Effect,
    RuntimeResult,
    Ticket,
)
from debox.core.errors import DeboxError

SECRET = "s3cr3t-marker"


def make_ticket() -> Ticket:
    call = Call("vault", "vault.get", {"name": "db", "token": SECRET})
    return Ticket(
        ticket_id="t1",
        debox_version="0.1.0",
        plugin_versions={"echo": "0.1.0"},
        tenant="acme",
        environment="default",
        run_id="r1",
        operation="echo.say",
        params={"text": SECRET},
        configs={"echo": {"a": 1}},
        features=("echo",),
        answers=(Answer(call, {"password": SECRET}),),
        children=(call,),
        deferred=(DeferredGrant(call, path_under="files/x", ids={"k": "v"}),),
        temp="temp/r1",
        value_in=None,
        runtime="main",
        caller="boss",
    )


def test_ticket_round_trip() -> None:
    ticket = make_ticket()
    again = Ticket.from_bytes(ticket.to_bytes())
    assert again == ticket
    assert again.answers[0].call.params["token"] == SECRET
    assert again.schema_version == 1
    assert again.caller == "boss"


def test_ticket_caller_defaults_to_none() -> None:
    data = _ticket_data()
    del data["caller"]  # a top-level call: nobody called it in main
    assert Ticket.from_bytes(json.dumps(data).encode()).caller is None
    data["caller"] = 1
    with pytest.raises(DeboxError) as err:
        Ticket.from_bytes(json.dumps(data).encode())
    assert err.value.code == "INVALID_CONTRACT"


def test_ticket_repr_hides_params_and_answers() -> None:
    ticket = make_ticket()
    for text in (repr(ticket), str(ticket), repr(ticket.answers[0]), repr(ticket.children[0])):
        assert SECRET not in text
    assert "t1" in repr(ticket) and "echo.say" in repr(ticket)
    effect = Effect("m", "m.op", {"x": SECRET}, None)
    assert SECRET not in repr(effect)


def test_reader_ignores_unknown_fields() -> None:
    data = json.loads(make_ticket().to_bytes())
    data["from_the_future"] = {"x": 1}
    data["answers"][0]["extra"] = 1
    assert Ticket.from_bytes(json.dumps(data).encode()) == make_ticket()
    res = json.loads(RuntimeResult("t1", {"ok": True}, None, (), ()).to_bytes())
    res["new"] = 1
    assert RuntimeResult.from_bytes(json.dumps(res).encode()).ticket_id == "t1"


def test_reader_rejects_other_version() -> None:
    data = json.loads(make_ticket().to_bytes())
    data["schema_version"] = 2
    with pytest.raises(DeboxError) as ticket_err:
        Ticket.from_bytes(json.dumps(data).encode())
    assert ticket_err.value.code == "TICKET_VERSION"
    assert ticket_err.value.hint
    res = json.loads(RuntimeResult("t1", {}, None, (), ()).to_bytes())
    res["schema_version"] = 2
    with pytest.raises(DeboxError) as result_err:
        RuntimeResult.from_bytes(json.dumps(res).encode())
    assert result_err.value.code == "RESULT_VERSION"
    assert result_err.value.hint


def test_call_key_is_order_independent() -> None:
    assert Call("m", "op", {"a": 1, "b": 2}).key() == Call("m", "op", {"b": 2, "a": 1}).key()
    assert Call("m", "op", {"a": 1}).key() != Call("m", "op", {"a": 2}).key()


def test_result_round_trip_with_effects() -> None:
    result = RuntimeResult(
        ticket_id="t1",
        outcome={"status": "success", "report": {"n": 1}},
        value_file="temp/v.arrow",
        child_runs=({"run_id": "c1"},),
        effects=(Effect("catalog", "catalog.put", {"k": "v"}, "temp/e.arrow"),),
    )
    assert RuntimeResult.from_bytes(result.to_bytes()) == result


def test_batch_request_has_only_size_and_close() -> None:
    assert [f.name for f in dataclasses.fields(BatchRequest)] == ["size", "close"]
    assert BatchRequest().size is None and BatchRequest().close is False
    assert [f.name for f in dataclasses.fields(BatchMessage)] == ["rows", "value_file", "done"]
    assert BatchRequest.from_bytes(BatchRequest(size=5).to_bytes()) == BatchRequest(size=5)
    msg = BatchMessage(3, "f", True)
    assert BatchMessage.from_bytes(msg.to_bytes()) == msg


def _ticket_data() -> dict:
    return json.loads(make_ticket().to_bytes())


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("configs", {"a": 1}),
        ("features", [1]),
        ("plugin_versions", {"echo": 1}),
    ],
)
def test_ticket_rejects_malformed_nested_data(key: str, bad: object) -> None:
    data = _ticket_data()
    data[key] = bad
    with pytest.raises(DeboxError) as err:
        Ticket.from_bytes(json.dumps(data).encode())
    assert err.value.code == "INVALID_CONTRACT"


def test_result_rejects_malformed_child_runs() -> None:
    data = json.loads(RuntimeResult("t1", {}, None, (), ()).to_bytes())
    data["child_runs"] = [1]
    with pytest.raises(DeboxError) as err:
        RuntimeResult.from_bytes(json.dumps(data).encode())
    assert err.value.code == "INVALID_CONTRACT"


def test_version_hints_name_a_real_command() -> None:
    data = _ticket_data()
    data["schema_version"] = 2
    with pytest.raises(DeboxError) as err:
        Ticket.from_bytes(json.dumps(data).encode())
    assert "debox runtimes reset" in err.value.hint
    assert "runtime update" not in err.value.hint


def test_deferred_grant_round_trip() -> None:
    grant = DeferredGrant(Call("m", "m.op", {"a": 1}), path_under="files/x", ids={"k": "v"})
    assert DeferredGrant.from_bytes(grant.to_bytes()) == grant


@pytest.mark.parametrize("cls", [Call, Ticket, RuntimeResult, Effect, DeferredGrant, Answer])
def test_from_bytes_rejects_non_object(cls: type) -> None:
    with pytest.raises(DeboxError) as err:
        cls.from_bytes(b"[1]")
    assert err.value.code == "INVALID_CONTRACT"


def test_schema_versions_are_exported() -> None:
    import debox.contracts as c

    assert c.TICKET_SCHEMA_VERSION == 1 and c.RUNTIME_RESULT_SCHEMA_VERSION == 1


def test_ticket_carries_the_plan_time_with_mains_offset() -> None:
    planned = "2020-01-01T23:59:59-05:00"  # 04:59:59 the next day in UTC
    ticket = dataclasses.replace(make_ticket(), planned_at=planned)
    again = Ticket.from_bytes(ticket.to_bytes())
    assert again == ticket and again.planned_at == planned
    when = again.planned_time()
    assert when is not None and when.utcoffset() == datetime.timedelta(hours=-5)
    assert when.strftime("%Y-%m-%d %H:%M:%S") == "2020-01-01 23:59:59"  # main's own date
    data = _ticket_data()
    del data["planned_at"]  # not planned (an older main): none
    assert Ticket.from_bytes(json.dumps(data).encode()).planned_time() is None


@pytest.mark.parametrize("bad", [5, "yesterday", "2020-01-01T23:59:59", "2020-13-01T00:00:00Z"])
def test_ticket_refuses_a_plan_time_without_an_offset(bad: object) -> None:
    data = _ticket_data()
    data["planned_at"] = bad
    with pytest.raises(DeboxError) as err:
        Ticket.from_bytes(json.dumps(data).encode())
    assert err.value.code == "INVALID_CONTRACT" and "planned_at" in err.value.message
