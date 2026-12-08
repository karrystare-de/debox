"""debox.core.sizes: sizes as people read them, and a copy's progress on a terminal."""

from __future__ import annotations

import io

import pytest

from debox.core.sizes import Progress, human_size


@pytest.mark.parametrize(
    ("count", "shown"),
    [
        (0, "0 B"),
        (512, "512 B"),
        (1023, "1023 B"),
        (1024, "1.0 KiB"),
        (3 * 2**20, "3.0 MiB"),
        (1288490189, "1.2 GiB"),
        (3 * 2**40, "3.0 TiB"),
        (5 * 2**50, "5120.0 TiB"),  # TiB is the largest unit
    ],
)
def test_human_size(count, shown):
    assert human_size(count) == shown


def test_runtimes_reuse_the_core_helper():
    from debox.runtimes import common

    assert common.human_size is human_size


class TTY(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_progress_at_most_once_a_second_then_a_final_line():
    now = [0.0]
    out = TTY()
    progress = Progress(4 * 2**20, stream=out, clock=lambda: now[0])
    for step in (0.4, 0.4, 0.4, 0.4):  # 1 MiB every 0.4 s
        now[0] += step
        progress.add(2**20)
    progress.finish()
    assert out.getvalue().splitlines() == [
        "copying 3.0 MiB of 4.0 MiB (75%)",  # at 1.2 s; the next is due at 2.2 s
        "copied 4.0 MiB",
    ]


def test_progress_is_silent_off_a_terminal():
    out = io.StringIO()  # a pipe or a file: no progress lines in it
    progress = Progress(10, stream=out, clock=iter(range(100)).__next__)
    progress.add(5)
    progress.finish()
    assert out.getvalue() == ""
