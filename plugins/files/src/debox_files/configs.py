"""The files module's config (light: no reader)."""

from __future__ import annotations

from dataclasses import dataclass

from debox.dispatch import FetchConfig


@dataclass(frozen=True, kw_only=True)
class FilesConfig(FetchConfig):
    """The fetch verbs' limits (`max_rows`, `fetch_size`), and how much an archive may unpack
    to: a workbook (a zip of XML) is refused past either limit before it is opened, and
    unpacking uses `max_unpack_bytes` too."""

    max_unpack_bytes: int = 10 * 2**30  # the bytes an archive's members declare, in all
    max_shared_strings_bytes: int = 512 * 2**20  # a workbook's shared strings, held whole
