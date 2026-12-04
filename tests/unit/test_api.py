import debox
from debox.contracts import ExitCode
from debox.runtime import HandlerState


def test_run_is_one_shot():
    out = debox.run("system.operations")
    assert out.result.exit_code is ExitCode.OK
    assert "system.operations" in out.report["operations"]


def test_session_reuses_handlers_and_shuts_down():
    with debox.session() as d:
        d.dispatch("system.operations")
        d.dispatch("system.operations")
        assert [h.state for h in d.handlers()] == [HandlerState.READY]
    assert d.closed
    assert [h.state for h in d.handlers()] == [HandlerState.STOPPED]


def test_unknown_operation_via_api():
    assert debox.run("missing.op").result.exit_code is ExitCode.UNSUPPORTED
