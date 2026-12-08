"""The dataset module's config (light: no driver)."""

from __future__ import annotations

from dataclasses import dataclass

from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch import FetchConfig


@dataclass(frozen=True, kw_only=True)
class DatasetConfig(FetchConfig):
    """The fetch verbs' limits (`max_rows`, `fetch_size`), and how a write is batched."""

    # the most rows dataset.write passes to deltalake per batch: a bigger batch, or a reader's,
    # is cut into pieces of this size, so one write never needs a whole table in one piece
    write_batch_rows: int = 100_000

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.write_batch_rows < 1:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "INVALID_CONFIG",
                f"{type(self).__name__}.write_batch_rows must be 1 or more",
                "Set `write_batch_rows` to 1 or more (default: 100_000).",
            )
