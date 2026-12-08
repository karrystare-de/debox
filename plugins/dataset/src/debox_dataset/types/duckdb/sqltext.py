"""SQL text helpers for the DuckDB engine and reconcile (no driver import)."""

from __future__ import annotations


def ident(name: str) -> str:
    """A quoted SQL identifier: a `"` in it is doubled."""
    return '"' + name.replace('"', '""') + '"'


def lit(text: str) -> str:
    """A quoted SQL string literal: a `'` in it is doubled."""
    return "'" + text.replace("'", "''") + "'"
