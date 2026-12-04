import pytest

from debox.contracts import ErrorCategory
from debox.runtime import (
    Handler,
    HandlerContext,
    HandlerError,
    HandlerState,
    HandlerStateError,
    Outcome,
    Request,
)


class Recorder(Handler):
    name = "test.recorder"

    def __init__(self, fail_init=None, fail_shutdown=False):
        super().__init__()
        self.calls = []
        self.fail_init = fail_init
        self.fail_shutdown = fail_shutdown

    def on_init(self, context):
        self.calls.append("init")
        if self.fail_init is not None:
            raise self.fail_init

    def on_handle(self, request):
        self.calls.append(("handle", self.state))
        return Outcome(report={"run_id": request.run_id})

    def on_shutdown(self):
        self.calls.append("shutdown")
        if self.fail_shutdown:
            raise RuntimeError("close failed")


def _req():
    return Request("test.recorder", "r1")


def test_happy_path_transitions():
    h = Recorder()
    assert h.state is HandlerState.CREATED
    h.init(HandlerContext())
    assert h.state is HandlerState.READY
    assert h.handle(_req()).report == {"run_id": "r1"}
    assert h.calls[1] == ("handle", HandlerState.BUSY)
    assert h.state is HandlerState.READY
    h.shutdown()
    assert h.state is HandlerState.STOPPED
    assert h.calls == ["init", ("handle", HandlerState.BUSY), "shutdown"]


def test_handle_before_init_rejected():
    with pytest.raises(HandlerStateError, match="cannot handle while created"):
        Recorder().handle(_req())


def test_double_init_rejected():
    h = Recorder()
    h.init(HandlerContext())
    with pytest.raises(HandlerStateError):
        h.init(HandlerContext())


def test_handle_after_shutdown_rejected():
    h = Recorder()
    h.init(HandlerContext())
    h.shutdown()
    with pytest.raises(HandlerStateError):
        h.handle(_req())


def test_shutdown_is_idempotent_and_safe_before_init():
    h = Recorder()
    h.shutdown()
    h.shutdown()
    assert h.state is HandlerState.STOPPED
    assert h.calls == []  # nothing was started, so no hook


def test_failed_init_releases_resources_and_marks_failed():
    err = HandlerError(ErrorCategory.UNSUPPORTED, "NO_DRIVER", "driver missing")
    h = Recorder(fail_init=err)
    with pytest.raises(HandlerError):
        h.init(HandlerContext())
    assert h.state is HandlerState.FAILED
    assert h.calls == ["init", "shutdown"]
    h.shutdown()  # no second hook call
    assert h.calls == ["init", "shutdown"]


def test_handler_exception_returns_to_ready():
    class Boom(Recorder):
        def on_handle(self, request):
            raise ValueError("bad")

    h = Boom()
    h.init(HandlerContext())
    with pytest.raises(ValueError):
        h.handle(_req())
    assert h.state is HandlerState.READY


def test_failing_shutdown_hook_marks_failed_and_raises():
    h = Recorder(fail_shutdown=True)
    h.init(HandlerContext())
    with pytest.raises(RuntimeError, match="close failed"):
        h.shutdown()
    assert h.state is HandlerState.FAILED


def test_context_only_after_init():
    h = Recorder()
    with pytest.raises(HandlerStateError):
        _ = h.context
    ctx = HandlerContext(settings={"a": 1})
    h.init(ctx)
    assert h.context is ctx
