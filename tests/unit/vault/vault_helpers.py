"""Shared helpers for the vault tests (imported as tests.unit.vault.vault_helpers)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import debox_echo
from debox.contracts import DispatchResult, Status
from debox.core.config import ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import Params
from debox.runs.catalog import RunCatalog
from debox.runtime import Handler, ModuleSpec, Outcome, Request
from debox.session import Session
from debox.testing import MemorySecrets, inline_session

SECRET = "S3CRET-VAULT-MARKER-91c4"


@dataclass(frozen=True, kw_only=True)
class AskParams(Params):
    op: str
    # secret: they can hold a passphrase, which a real caller (backup) keeps out of its runs too
    args: dict[str, Any] = field(default_factory=dict, metadata={"secret": True})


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


class RefusingSecrets(MemorySecrets):
    """A store that refuses the methods named in `refuse`, as a locked keyring does."""

    def __init__(self, *refuse: str) -> None:
        super().__init__()
        self.refuse = set(refuse)

    def _check(self, what: str) -> None:
        if what in self.refuse:
            raise DeboxError(
                ErrorCategory.RESOURCE,
                "KEYRING_UNAVAILABLE",
                f"the store refused to {what} the secret",
                "Unlock the keyring and retry.",
            )

    def get(self, service: str, key: str) -> str | None:
        self._check("get")
        return super().get(service, key)

    def set(self, service: str, key: str, value: str) -> None:
        self._check("set")
        super().set(service, key, value)

    def delete(self, service: str, key: str) -> None:
        self._check("delete")
        super().delete(service, key)
