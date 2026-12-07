"""Handlers of the echo test plugin."""

from __future__ import annotations

from debox.runtime import Handler, Outcome, Request
from debox_echo.params import SayParams


class Say(Handler):
    """Say the text back (a fixture for runtime routing)."""

    name = "echo.say"
    module = "echo"
    params_cls = SayParams
    safety_tier = "S0"
    runs_in = "runtime"

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report={"text": request.params.text})


HANDLERS = (Say,)
