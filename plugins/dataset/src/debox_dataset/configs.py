"""The dataset module's config (light: no driver)."""

from __future__ import annotations

from dataclasses import dataclass

from debox.core.errors import DeboxError, ErrorCategory
from debox.dispatch import FetchConfig

MAX_SAMPLE_ROWS = 1000


@dataclass(frozen=True, kw_only=True)
class DatasetConfig(FetchConfig):
    """The fetch verbs' limits (`max_rows`, `fetch_size`), and how a write is batched."""

    # the most rows dataset.write passes to deltalake per batch: a bigger batch, or a reader's,
    # is cut into pieces of this size, so one write never needs a whole table in one piece
    write_batch_rows: int = 100_000
    # the most violating rows `check` (and `reconcile`) keep per rule in a report; 0 keeps
    # none, and the counts stay. The cap is small because a report holds the rows (run history
    # keeps only a handler's `history_keys` and metrics, not these).
    sample_rows: int = 20

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.write_batch_rows < 1:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "INVALID_CONFIG",
                f"{type(self).__name__}.write_batch_rows must be 1 or more",
                "Set `write_batch_rows` to 1 or more (default: 100_000).",
            )
        if not 0 <= self.sample_rows <= MAX_SAMPLE_ROWS:
            raise DeboxError(
                ErrorCategory.INVALID_INPUT,
                "INVALID_CONFIG",
                f"{type(self).__name__}.sample_rows must be from 0 to {MAX_SAMPLE_ROWS}",
                f"Set `sample_rows` between 0 and {MAX_SAMPLE_ROWS} (default: 20); "
                "0 keeps counts and no sample rows.",
            )
