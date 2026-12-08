"""The files module's config (light: no reader)."""

from __future__ import annotations

from dataclasses import dataclass

from debox.dispatch import FetchConfig


@dataclass(frozen=True, kw_only=True)
class FilesConfig(FetchConfig):
    """The fetch verbs' limits (`max_rows`, `fetch_size`). Unpacking adds its own size limit
    when it is built; until then the files module has no other setting."""
