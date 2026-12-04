from datetime import UTC, datetime

import pytest

from debox.contracts import ErrorCategory, ExitCode, Issue, Status, Target
from debox.runtime import (
    Dispatcher,
    DispatcherClosedError,
    Handler,
    HandlerError,
    HandlerState,
    Outcome,
)

EVENTS: list[str] = []


@pytest.fixture(autouse=True)
def _reset_events():
    EVENTS.clear()


def make_handler(name, *, on_init=None, on_handle=None):
    class _H(Handler):
        def on_init(self, context):
            EVENTS.append(f"init:{name}")
            if on_init:
                on_init(self, context)

        def on_handle(self, request):
            EVENTS.append(f"handle:{name}")
            if on_handle:
                return on_handle(self, request)
            return Outcome(report={"params": dict(request.params)})

        def on_shutdown(self):
            EVENTS.append(f"shutdown:{name}")

    _H.name = name
    return _H


def fixed_dispatcher(**kwargs):
    ids = iter(f"run-{i}" for i in range(100))
    return Dispatcher(
        clock=lambda: datetime(2026, 12, 5, tzinfo=UTC), new_run_id=lambda: next(ids), **kwargs
    )


def test_dispatch_wraps_outcome_into_result():
    d = fixed_dispatcher()
    d.register_handler(make_handler("t.echo"))
    out = d.dispatch("t.echo", {"x": 1}, target=Target("oracle", profile="dev"))
    assert out.report == {"params": {"x": 1}}
    r = out.result
    assert (r.tool, r.run_id, r.status) == ("t.echo", "run-0", Status.SUCCESS)
    assert r.target == Target("oracle", profile="dev")
    assert r.exit_code is ExitCode.OK


def test_handler_initialized_once_and_reused():
    d = fixed_dispatcher()
    d.register_handler(make_handler("t.a"))
    d.dispatch("t.a")
    d.dispatch("t.a")
    assert EVENTS == ["init:t.a", "handle:t.a", "handle:t.a"]
    assert [(h.name, h.state) for h in d.handlers()] == [("t.a", HandlerState.READY)]


def test_unknown_operation_is_unsupported():
    r = fixed_dispatcher().dispatch("nope").result
    assert r.status is Status.FAILED
    assert r.errors[0].code == "UNKNOWN_OPERATION"
    assert r.exit_code is ExitCode.UNSUPPORTED


def test_duplicate_registration_rejected():
    d = fixed_dispatcher()
    d.register_handler(make_handler("t.a"))
    with pytest.raises(ValueError):
        d.register_handler(make_handler("t.a"))


@pytest.mark.parametrize(
    ("category", "code"),
    [(ErrorCategory.INVALID_INPUT, ExitCode.INVALID_INPUT), (ErrorCategory.UNSUPPORTED, 4)],
)
def test_init_refusal_becomes_failed_result_and_can_retry(category, code):
    attempts = []

    def refuse_once(self, ctx):
        attempts.append(1)
        if len(attempts) == 1:
            raise HandlerError(category, "BAD_SETTINGS", "missing profile")

    d = fixed_dispatcher()
    d.register_handler(make_handler("t.a", on_init=refuse_once))
    r = d.dispatch("t.a").result
    assert r.exit_code == code
    assert r.errors[0] == Issue("BAD_SETTINGS", "missing profile", category)
    assert d.handlers() == []  # failed handler dropped
    assert d.dispatch("t.a").result.status is Status.SUCCESS
    assert EVENTS.count("shutdown:t.a") == 1  # failed init released its resources


def test_handler_error_in_handle_maps_category():
    def deny(self, req):
        raise HandlerError(ErrorCategory.PERMISSION, "NO_GRANT", "SELECT denied")

    d = fixed_dispatcher()
    d.register_handler(make_handler("t.a", on_handle=deny))
    r = d.dispatch("t.a").result
    assert r.exit_code is ExitCode.PERMISSION
    assert d.handlers()[0].state is HandlerState.READY


def test_unexpected_exception_does_not_leak_message():
    def leak(self, req):
        raise RuntimeError("password=hunter2")

    d = fixed_dispatcher()
    d.register_handler(make_handler("t.a", on_handle=leak))
    r = d.dispatch("t.a").result
    assert r.exit_code is ExitCode.EXECUTION
    assert "hunter2" not in r.to_json()
    assert r.errors[0].message == "RuntimeError during handle"


def test_active_runs_visible_during_handle_and_cleared_after():
    seen = []
    d = fixed_dispatcher()

    def look(self, req):
        seen.extend((run.run_id, run.operation) for run in d.active_runs())
        return Outcome()

    d.register_handler(make_handler("t.a", on_handle=look))
    d.dispatch("t.a")
    assert seen == [("run-0", "t.a")]
    assert d.active_runs() == []


def test_shutdown_in_reverse_start_order_and_closes():
    d = fixed_dispatcher()
    for n in ("t.a", "t.b"):
        d.register_handler(make_handler(n))
    d.dispatch("t.a")
    d.dispatch("t.b")
    assert d.shutdown() == []
    assert EVENTS[-2:] == ["shutdown:t.b", "shutdown:t.a"]
    assert all(h.state is HandlerState.STOPPED for h in d.handlers())
    with pytest.raises(DispatcherClosedError):
        d.dispatch("t.a")


def test_shutdown_continues_past_failing_handler():
    class Bad(make_handler("t.bad")):
        def on_shutdown(self):
            raise OSError("socket")

    d = fixed_dispatcher()
    d.register_handler(make_handler("t.a"))
    d.register_handler(Bad)
    d.dispatch("t.a")
    d.dispatch("t.bad")
    problems = d.shutdown()
    assert [p.code for p in problems] == ["SHUTDOWN_FAILED"]
    assert "shutdown:t.a" in EVENTS


def test_context_manager_shuts_down_on_keyboard_interrupt():
    def interrupt(self, req):
        raise KeyboardInterrupt

    d = fixed_dispatcher()
    d.register_handler(make_handler("t.a", on_handle=interrupt))
    with pytest.raises(KeyboardInterrupt), d:
        d.dispatch("t.a")
    assert EVENTS[-1] == "shutdown:t.a"
    assert d.active_runs() == []
    assert d.handlers()[0].state is HandlerState.STOPPED


def test_settings_reach_handlers():
    got = {}

    def grab(self, ctx):
        got.update(ctx.settings)

    d = fixed_dispatcher(settings={"workspace": "/tmp/w"})
    d.register_handler(make_handler("t.a", on_init=grab))
    d.dispatch("t.a")
    assert got == {"workspace": "/tmp/w"}


def test_declared_safety_tier_is_copied_into_the_result():
    handler_cls = make_handler("t.read")
    handler_cls.safety_tier = "S2"
    d = Dispatcher()
    d.register_handler(handler_cls)
    assert d.safety_tier("t.read") == "S2"
    with d:
        assert d.dispatch("t.read").result.safety_tier == "S2"
