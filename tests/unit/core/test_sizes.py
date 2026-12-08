"""debox.core.sizes: sizes as people read them."""

from __future__ import annotations

import pytest

from debox.core.sizes import human_size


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
