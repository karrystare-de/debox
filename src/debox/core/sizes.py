"""Sizes as people read them (`3.4 GiB`), for reports, hints and prompts of every module, and
a long copy's progress on a terminal."""

from __future__ import annotations

import sys
from collections.abc import Callable
from time import monotonic
from typing import TextIO

UNITS = ("B", "KiB", "MiB", "GiB", "TiB")


def human_size(count: int) -> str:
    """Bytes as people read them: 512 B, 3.0 MiB, 1.2 GiB."""
    size, unit = float(count), 0
    while size >= 1024 and unit < len(UNITS) - 1:
        size, unit = size / 1024, unit + 1
    return f"{count} B" if unit == 0 else f"{size:.1f} {UNITS[unit]}"


class Progress:
    """`copying 1.2 GiB of 3.4 GiB (35%)` on stderr at most once every `every` seconds, then
    `copied 3.4 GiB`. Silent unless stderr is a terminal: a pipe, a log or a notebook never
    gets these lines, and no report or run history ever holds them."""

    def __init__(
        self,
        total: int,
        *,
        every: float = 1.0,
        stream: TextIO | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.total, self.done, self.every = total, 0, every
        self._stream = sys.stderr if stream is None else stream
        self._clock = monotonic if clock is None else clock
        self._on = self._stream.isatty()
        self._last = self._clock() if self._on else 0.0

    def add(self, count: int) -> None:
        """`count` more bytes are done; say so when a line is due."""
        self.done += count
        if self._on and (now := self._clock()) - self._last >= self.every:
            self._last = now
            share = self.done * 100 // self.total if self.total else 100
            self._say(f"copying {human_size(self.done)} of {human_size(self.total)} ({share}%)")

    def finish(self) -> None:
        if self._on:
            self._say(f"copied {human_size(self.done)}")

    def _say(self, line: str) -> None:
        print(line, file=self._stream, flush=True)
