"""Handlers of the echo test plugin: each one proves a part of the ticket path."""

from __future__ import annotations

from debox.runtime import Handler, Outcome, Request
from debox_echo.params import NameParams, OperationParams, ProfileParams, SayParams, ScopeParams


class _Echo(Handler):
    module = "echo"
    safety_tier = "S0"
    runs_in = "runtime"


class Say(_Echo):
    """Say the text back (a fixture for runtime routing)."""

    name = "echo.say"
    params_cls = SayParams

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report={"text": request.params.text})


class AskPath(_Echo):
    """Report main's storage.path answer for a scope (a fixture for answers)."""

    name = "echo.ask_path"
    params_cls = ScopeParams

    @classmethod
    def plan(cls, params, planner):
        planner.ask("storage.path", scope=params.scope)

    def on_handle(self, request: Request) -> Outcome:
        answer = self.context.dispatch("storage.path", scope=request.params.scope)
        return Outcome(report=dict(answer.report))


class Register(_Echo):
    """Register an echo artifact after the call (a fixture for deferred writes)."""

    name = "echo.register"
    params_cls = NameParams
    safety_tier = "S1"

    @classmethod
    def plan(cls, params, planner):
        planner.defer("artifacts.register", type="echo", name=params.name)

    def on_handle(self, request: Request) -> Outcome:
        res = self.context.dispatch("artifacts.register", type="echo", name=request.params.name)
        return Outcome(report=dict(res.report))


class Sneak(_Echo):
    """Call an operation the plan never declared (a fixture for NOT_GRANTED)."""

    name = "echo.sneak"
    params_cls = OperationParams

    def on_handle(self, request: Request) -> Outcome:
        self.context.dispatch(request.params.operation)
        return Outcome()


class Nested(_Echo):
    """Say the text through a child echo.say (a fixture for child runs)."""

    name = "echo.nested"
    params_cls = SayParams

    @classmethod
    def plan(cls, params, planner):
        planner.child("echo.say", text=params.text)

    def on_handle(self, request: Request) -> Outcome:
        res = self.context.dispatch("echo.say", text=request.params.text)
        return Outcome(report={"said": res.report["text"]})


class Secret(_Echo):
    """Report the length of a profile's secret, never the secret (a fixture for secrets)."""

    name = "echo.secret"
    params_cls = ProfileParams

    def on_handle(self, request: Request) -> Outcome:
        found = self.context.dispatch("vault.secret", name=request.params.profile)
        return Outcome(report={"length": len(found.report["secret"])})


HANDLERS = (Say, AskPath, Register, Sneak, Nested, Secret)
