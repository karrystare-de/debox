"""Params for the echo test plugin (light: no driver)."""

from __future__ import annotations

from dataclasses import dataclass

from debox.core.params import Params


@dataclass(frozen=True, kw_only=True)
class SayParams(Params):
    text: str
