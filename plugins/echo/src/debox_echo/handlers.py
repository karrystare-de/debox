"""Handlers of the echo test plugin: each one proves a part of the ticket path."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Any

from debox.core.errors import ErrorCategory
from debox.dispatch import (
    FetchHandler,
    Handler,
    HandlerContext,
    HandlerError,
    Outcome,
    Request,
    connector_schema_handler,
)
from debox_echo.params import (
    NameParams,
    OperationParams,
    ProfileParams,
    RowsParams,
    SayParams,
    ScopeParams,
    ShoutParams,
    TokenParams,
)

if TYPE_CHECKING:
    import pyarrow as pa


class _Echo(Handler):
    module = "echo"
    safety_tier = "S0"
    runs_in = "runtime"


class Say(_Echo):
    """Say the text back (a fixture for runtime routing; `shout` for printing plugins)."""

    name = "echo.say"
    params_cls = ShoutParams

    def on_handle(self, request: Request) -> Outcome:
        text = request.params.text
        if request.params.shout:
            text = text.upper()
            # print() and a raw write to file descriptor 1, as a driver might: in a runtime
            # neither may reach the worker's channel
            print(f"echo: {text}", flush=True)
            os.write(1, f"echo (fd 1): {text}\n".encode())
        return Outcome(report={"text": text})


class Env(_Echo):
    """List the names of the environment variables the call sees, never their values.

    A fixture for the worker's clean environment.
    """

    name = "echo.env"

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report={"names": sorted(os.environ)})


class Stdin(_Echo):
    """Report what input() and sys.stdin.read() return (a fixture for the worker's stdin)."""

    name = "echo.stdin"

    def on_handle(self, request: Request) -> Outcome:
        # in a runtime both reads end at once (the null device), never on the channel's bytes
        try:
            line: str | None = input()
        except EOFError:
            line = None
        return Outcome(report={"input": line, "read": sys.stdin.read()})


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
        name = request.params.profile
        secret = self.context.dispatch("vault.secret", name=name).report["secret"]
        if secret is None:
            raise HandlerError(
                ErrorCategory.INVALID_INPUT,
                "NO_SECRET",
                f"profile {name!r} has no secret to measure",
                f"Give it one: debox vault edit {name} --secret -",
            )
        return Outcome(report={"length": len(secret)})


class Probe(_Echo):
    """Check a profile on the echo platform: whether its secret came, never the secret.

    The plugin side of `debox vault test` (a fixture for it): the profile is planned like any
    profile field, and the runtime reads the vault's answers from its ticket.
    """

    name = "echo.probe"
    params_cls = ProfileParams
    history_keys = ("platform", "ok", "has_secret")

    def on_handle(self, request: Request) -> Outcome:
        name = request.params.profile
        platform = self.context.dispatch("vault.resolve", name=name).report["platform"]
        secret = self.context.dispatch("vault.secret", name=name).report["secret"]
        return Outcome(report={"platform": platform, "ok": True, "has_secret": secret is not None})


class Token(_Echo):
    """Report the length of a token, never the token (a fixture for secret params)."""

    name = "echo.token"
    params_cls = TokenParams

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report={"length": len(request.params.token)})


class Rows(FetchHandler):
    """Rows with ids 0 to n-1, in batches; the report counts opens, closes and batches made
    (a fixture for the fetch verbs)."""

    module = "echo"
    source_cls = RowsParams
    history_keys = ("opened", "closed", "yielded")

    def __init__(self) -> None:
        super().__init__()
        self.opened = self.closed = self.yielded = 0

    @classmethod
    def plan(cls, params, planner):
        if params.register:  # a write the source makes: deferred, applied when the call ends
            planner.defer("artifacts.register", type="echo", name=params.register)
        super().plan(params, planner)

    def batches(self, params: RowsParams, context: HandlerContext) -> Iterator[pa.RecordBatch]:
        import pyarrow as pa

        schema = pa.schema([("id", pa.int64()), ("name", pa.string())])
        self.opened += 1
        try:
            if params.register:
                context.dispatch("artifacts.register", type="echo", name=params.register)
            starts = range(0, params.n, params.batch) if params.n else [0]  # no rows: one batch
            for index, start in enumerate(starts):
                if index == params.fault_at:
                    self._fault(params.fault, context)
                ids = list(range(start, min(start + params.batch, params.n)))
                self.yielded += 1
                yield pa.RecordBatch.from_pydict(
                    {"id": ids, "name": [f"row {i}" for i in ids]}, schema=schema
                )
        finally:  # closing the generator cancels the source: count it
            self.closed += 1

    @staticmethod
    def _fault(kind: str, context: HandlerContext) -> None:
        if kind == "sneak":
            context.dispatch("echo.say", text="sneak")  # a call the plan never declared
        elif kind == "fail":
            raise HandlerError(
                ErrorCategory.EXTERNAL,
                "ECHO_SOURCE_FAILED",
                "the echo source failed on purpose",
                "This is a test fixture: it fails where `fault_at` says.",
            )

    def source_report(self) -> Mapping[str, Any]:
        return {"opened": self.opened, "closed": self.closed, "yielded": self.yielded}


HANDLERS = (
    Say,
    Env,
    Stdin,
    AskPath,
    Register,
    Sneak,
    Nested,
    Secret,
    Probe,
    Token,
    *Rows.verbs(),
    connector_schema_handler("echo"),
)
