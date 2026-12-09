"""Zip and tar archives (light: the standard library only).

The ratio rule a zip's member, a workbook's part and a compressed tar are held to: a small
file can declare members that unpack to gigabytes, so anything over `SMALL` that unpacks to
more than `RATIO` times its packed size is refused before it is read. Each caller keeps its
own code (`WORKBOOK_UNSAFE` for a workbook, `ARCHIVE_BOMB` for an archive).
"""

from __future__ import annotations

RATIO = 100  # how many times its packed size a member may unpack to
SMALL = 2**20  # members up to this size are never a bomb, however well they compress


def expands_too_much(size: int, packed: int) -> bool:
    """Whether `size` bytes unpacked from `packed` bytes is a bomb: over `SMALL`, and more
    than `RATIO` times `packed`."""
    return size > SMALL and size > RATIO * packed
