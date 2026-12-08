"""A dummy `echo` module for the CLI and session tests, and `os_keyring`, an in-memory OS
keyring."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

import pytest

from debox.contracts import Issue, Status
from debox.core.config import ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import Params
from debox.dispatch import Handler, ModuleSpec, Outcome, Request


@dataclass(frozen=True, kw_only=True)
class SayParams(Params):
    text: str = field(metadata={"help": "Text to echo.", "positional": True})
    color: Literal["red", "blue"] = field(metadata={"help": "Ink color."})
    times: int = field(default=1, metadata={"help": "How often."})
    mode: Literal["loud", "soft"] = field(default="soft", metadata={"help": "Voice."})
    token: str | None = field(default=None, metadata={"help": "API token.", "secret": True})
    display_name: str | None = field(default=None, metadata={"help": "Shown name."})
    lake: str | None = field(default=None, metadata={"help": "A lake.", "complete": "lakes"})


@dataclass(frozen=True, kw_only=True)
class FailParams(Params):
    kind: Literal["not_found", "permission", "partial", "conflict", "invalid"] = field(
        metadata={"help": "How to fail.", "positional": True}
    )


class _Echo(Handler):
    module = "echo"
    safety_tier = "S0"


class Say(_Echo):
    """Echo text back."""

    name = "echo.say"
    params_cls = SayParams

    def on_handle(self, request: Request) -> Outcome:
        p = request.params
        return Outcome(
            report={
                "text": p.text,
                "color": p.color,
                "times": p.times,
                "tenant": self.context.tenant.name,
            },
            warnings=(Issue("ECHO_WARN", "just a warning", "ignore it"),)
            if p.mode == "loud"
            else (),
        )


class RowsOp(_Echo):
    """Return some rows."""

    name = "echo.rows"
    params_cls = Params

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report={"rows": [{"id": i, "name": f"<n{i}>"} for i in range(3)]})


@dataclass(frozen=True, kw_only=True)
class LoginParams(Params):
    password: str = field(metadata={"help": "Password.", "secret": True})


class Login(_Echo):
    """Take a secret."""

    name = "echo.login"
    params_cls = LoginParams

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report={"length": len(request.params.password)})


@dataclass(frozen=True, kw_only=True)
class CountParams(Params):
    n: int = field(metadata={"help": "A number."})


class Count(_Echo):
    """Take a number."""

    name = "echo.count"
    params_cls = CountParams

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report={"n": request.params.n})


class Doctor(_Echo):
    """Check the echo module."""

    name = "echo.doctor"
    params_cls = Params

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(warnings=(Issue("ECHO_STALE", "echo cache is stale", "Run: echo fix"),))


_CATS = {
    "not_found": ErrorCategory.NOT_FOUND,
    "permission": ErrorCategory.PERMISSION,
    "conflict": ErrorCategory.CONFLICT,
    "invalid": ErrorCategory.INVALID_INPUT,
}


class Fail(_Echo):
    """Fail on purpose."""

    name = "echo.fail"
    params_cls = FailParams

    def on_handle(self, request: Request) -> Outcome:
        kind = request.params.kind
        if kind == "partial":
            return Outcome(
                Status.PARTIAL,
                report={"done": 1},
                warnings=(Issue("ECHO_SKIPPED", "1 item skipped", "retry it"),),
            )
        raise DeboxError(_CATS[kind], "ECHO_" + kind.upper(), f"failed: {kind}", "try again")


ECHO = ModuleSpec("echo", ModuleConfig, (Say, RowsOp, Fail, Login, Count, Doctor))


@pytest.fixture
def dummy(monkeypatch):
    """Register the echo module next to the real ones."""
    from debox import modules

    monkeypatch.setattr(modules, "MODULES", (*modules.MODULES, ECHO))
    return ECHO


@pytest.fixture
def os_keyring():
    """The process's keyring backend, for this test: an in-memory one (never this machine's
    keychain), set through keyring's own API and put back after. Its `entries` map (service,
    user) to the secret. `keyring` is imported here only: a light-main test must not find it
    imported already."""
    import keyring

    before = keyring.get_keyring()  # the fail backend (root conftest), or one set before
    backend = _memory_keyring()
    keyring.set_keyring(backend)
    try:
        yield backend
    finally:
        keyring.set_keyring(before)


def _memory_keyring():
    import keyring.backend
    import keyring.errors

    class MemoryKeyring(keyring.backend.KeyringBackend):
        """An OS keyring stand-in: the real KeyringStore talks to it through `keyring`."""

        priority = 1

        def __init__(self) -> None:
            super().__init__()
            self.entries: dict[tuple[str, str], str] = {}

        def get_password(self, service: str, username: str) -> str | None:
            return self.entries.get((service, username))

        def set_password(self, service: str, username: str, password: str) -> None:
            self.entries[(service, username)] = password

        def delete_password(self, service: str, username: str) -> None:
            if self.entries.pop((service, username), None) is None:
                raise keyring.errors.PasswordDeleteError("no such entry")

    return MemoryKeyring()
