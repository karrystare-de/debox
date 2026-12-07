"""Params for the echo test plugin (light: no driver)."""

from __future__ import annotations

from dataclasses import dataclass, field

from debox.core.params import Params


@dataclass(frozen=True, kw_only=True)
class SayParams(Params):
    text: str = field(metadata={"help": "Text to say back.", "positional": True})


@dataclass(frozen=True, kw_only=True)
class ShoutParams(SayParams):
    shout: bool = field(
        default=False,
        metadata={"help": "Say it in capitals, and print it to stdout too."},
    )


@dataclass(frozen=True, kw_only=True)
class ScopeParams(Params):
    scope: str = field(metadata={"help": "A scope to ask main about.", "complete": "scope"})


@dataclass(frozen=True, kw_only=True)
class NameParams(Params):
    name: str = field(metadata={"help": "Name of the echo artifact to register."})


@dataclass(frozen=True, kw_only=True)
class OperationParams(Params):
    operation: str = field(metadata={"help": "An operation the plan never declared."})


@dataclass(frozen=True, kw_only=True)
class ProfileParams(Params):
    profile: str = field(metadata={"help": "Connection profile.", "complete": "profile"})


@dataclass(frozen=True, kw_only=True)
class TokenParams(Params):
    token: str = field(
        # secret: it travels in the ticket, and run history keeps it redacted
        metadata={"help": "A token to measure (never shown).", "secret": True}
    )


@dataclass(frozen=True, kw_only=True)
class RowsParams(Params):
    n: int = field(metadata={"help": "How many rows: ids 0 to n-1."})
    batch: int = field(default=3, metadata={"help": "Rows per batch the source yields."})
    register: str = field(
        default="",
        metadata={"help": "Register an echo artifact of this name when the source opens."},
    )
    fault: str = field(
        default="",
        metadata={
            "help": "Break a later batch: 'sneak' dispatches an operation the plan never "
            "declared, 'fail' raises a source error."
        },
    )
    fault_at: int = field(
        default=1, metadata={"help": "Index of the batch (from 0) where `fault` happens."}
    )
