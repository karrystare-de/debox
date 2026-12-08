"""Shared helpers for the vault tests (imported as tests.unit.vault.vault_helpers)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import keyring.backend
import keyring.core
import keyring.errors
import pytest

import debox_echo
from debox.contracts import DispatchResult, Status
from debox.core.config import ModuleConfig
from debox.core.params import Params
from debox.runs.catalog import RunCatalog
from debox.runtime import Handler, ModuleSpec, Outcome, Request
from debox.session import Session
from debox.testing import MemorySecrets, inline_session

SECRET = "S3CRET-VAULT-MARKER-91c4"


@dataclass(frozen=True, kw_only=True)
class AskParams(Params):
    op: str
    args: dict[str, Any] = field(default_factory=dict)


class Ask(Handler):
    """Child-dispatch an operation and give back its report and value (a caller for the
    child-only answers, as the planner and storage are)."""

    name = "asker.call"
    module = "asker"
    params_cls = AskParams
    safety_tier = "S0"

    def on_handle(self, request: Request) -> Outcome:
        res = self.context.dispatch(request.params.op, **request.params.args)
        return Outcome(report=dict(res.report), value=res.value)


ASKER = ModuleSpec("asker", ModuleConfig, (Ask,))


def ask(s: Session, op: str, **args: Any) -> DispatchResult:
    return s.dispatch("asker.call", op=op, args=args)


def session(tenant: str = "t", *, environment: str | None = None, secrets=None) -> Session:
    """An inline session with echo (it owns the `echo` platform) and the asker."""
    return inline_session(
        tenant,
        modules=(debox_echo.MODULE, ASKER),
        environment=environment,
        secrets=secrets if secrets is not None else MemorySecrets(),
    )


def ok(res: DispatchResult) -> dict[str, Any]:
    assert res.status is Status.SUCCESS, res.errors
    return dict(res.report)


def failed(res: DispatchResult, code: str):
    assert res.status is Status.FAILED, res.report
    (e,) = res.errors
    assert e.code == code, (e.code, e.message, e.hint)
    assert e.hint
    return e


def run_rows(s: Session) -> str:
    """Every run of the session's tenant, as JSON text (to look for a value in)."""
    with RunCatalog.for_tenant(s.context) as cat:
        return json.dumps(cat.rows("SELECT * FROM runs"), default=str)


class MemoryKeyring(keyring.backend.KeyringBackend):
    """An OS keyring stand-in: the real KeyringStore talks to it through `keyring`."""

    priority = 1  # type: ignore[assignment]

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


@pytest.fixture(name="os_keyring")
def os_keyring_fixture(monkeypatch) -> MemoryKeyring:
    """The process's keyring backend, for this test: a MemoryKeyring (never the real one)."""
    backend = MemoryKeyring()
    monkeypatch.setattr(keyring.core, "_keyring_backend", backend)
    return backend
