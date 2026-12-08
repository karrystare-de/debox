"""Params of the dataset operations (light: no driver)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from debox.core.config import Classification
from debox.core.params import Params
from debox.dispatch.fetch import WriteMode

_TABLE = "A lake table: alias.table (e.g. sales.orders)"


@dataclass(frozen=True, kw_only=True)
class TableParams(Params):
    table: str = field(
        metadata={
            "help": f"{_TABLE}; alias.table@3 reads version 3 (default: the latest).",
            "positional": True,
            "complete": "lake_table",
        }
    )


@dataclass(frozen=True, kw_only=True)
class RowsParams(Params):
    """What the fetch verbs read: one table, or one SELECT over every lake's tables."""

    table: str | None = field(
        default=None,
        metadata={
            "help": f"{_TABLE}; alias.table@3 reads version 3 (default: the latest). Not with sql.",
            "positional": True,
            "complete": "lake_table",
        },
    )
    sql: str | None = field(
        default=None,
        metadata={
            "help": 'One SELECT over every active lake\'s tables, each a view "alias"."table" '
            "(e.g. SELECT * FROM sales.orders); it reads no file or database, and timestamps "
            "come back in UTC. The result is as strict as the strictest active lake. Not with "
            "table."
        },
    )


@dataclass(frozen=True, kw_only=True)
class HistoryParams(Params):
    table: str = field(
        metadata={"help": f"{_TABLE}.", "positional": True, "complete": "lake_table"}
    )
    limit: int = field(default=50, metadata={"help": "At most this many versions, newest first."})


@dataclass(frozen=True, kw_only=True)
class ProfileParams(Params):
    table: str = field(
        metadata={
            "help": f"{_TABLE}; alias.table@3 profiles version 3 (default: the latest).",
            "positional": True,
            "complete": "lake_table",
        }
    )


@dataclass(frozen=True, kw_only=True)
class CheckParams(Params):
    table: str = field(
        metadata={
            "help": f"{_TABLE}; alias.table@3 checks version 3 (default: the latest).",
            "positional": True,
            "complete": "lake_table",
        }
    )
    rules: list[dict[str, Any]] | None = field(
        default=None,
        metadata={
            "help": 'The rules, as a JSON list (e.g. \'[{"type": "not_null", '
            '"column": "id"}]\'). Not with rules_file; with neither, the table\'s contract.'
        },
    )
    rules_scope: str | None = field(
        default=None,
        metadata={
            "help": "The scope that holds the rules file (with rules_file).",
            "complete": "scope",
        },
    )
    rules_file: str | None = field(
        default=None,
        metadata={
            "help": "A TOML file of [[rules]] tables, as a path inside rules_scope "
            "(e.g. rules/orders.toml). Not with rules."
        },
    )


@dataclass(frozen=True, kw_only=True)
class ReconcileParams(Params):
    left: str = field(
        metadata={
            "help": f"{_TABLE}; alias.table@3 compares version 3 (default: the latest).",
            "positional": True,
            "complete": "lake_table",
        }
    )
    right: str = field(
        metadata={
            "help": f"{_TABLE}, to compare with left; the same table at another version "
            "works (sales.orders@3 against sales.orders).",
            "positional": True,
            "complete": "lake_table",
        }
    )
    keys: Sequence[str] = field(
        metadata={"help": "The key columns that identify a row (one or more)."}
    )
    group_by: Sequence[str] = field(
        default=(),
        metadata={"help": "Columns to group by when comparing the measures' sums (with measures)."},
    )
    measures: Sequence[str] = field(
        default=(),
        metadata={
            "help": "Integer or decimal columns whose sums per group must match exactly "
            "(with group_by)."
        },
    )
    exclude: Sequence[str] = field(
        default=(),
        metadata={"help": "Columns that differ by design (load times, audit columns): skipped."},
    )
    float_tolerance: float = field(
        default=1e-9,
        metadata={
            "help": "Float columns match when they differ by at most this (a small "
            "non-negative number)."
        },
    )


@dataclass(frozen=True, kw_only=True)
class AnnotateParams(Params):
    table: str = field(
        metadata={"help": f"{_TABLE}.", "positional": True, "complete": "lake_table"}
    )
    note: str = field(
        metadata={
            "help": 'The note, kept with the table and shown by dataset show; "" clears it.',
            "positional": True,
        }
    )


@dataclass(frozen=True, kw_only=True)
class ContractParams(Params):
    table: str = field(
        metadata={"help": f"{_TABLE}.", "positional": True, "complete": "lake_table"}
    )
    rules: list[dict[str, Any]] | None = field(
        default=None,
        metadata={
            "help": 'The rules, as a JSON list (e.g. \'[{"type": "not_null", '
            '"column": "id"}]\'); they replace the contract. Not with rules_file or clear.'
        },
    )
    rules_scope: str | None = field(
        default=None,
        metadata={
            "help": "The scope that holds the rules file (with rules_file).",
            "complete": "scope",
        },
    )
    rules_file: str | None = field(
        default=None,
        metadata={
            "help": "A TOML file of [[rules]] tables, as a path inside rules_scope "
            "(e.g. rules/orders.toml); they replace the contract. Not with rules or clear."
        },
    )
    clear: bool = field(
        default=False,
        metadata={"help": "Remove the table's contract; its writes are no longer checked."},
    )


@dataclass(frozen=True, kw_only=True)
class EntryParams(Params):
    table: str = field(metadata={"help": f"{_TABLE}, without a version."})


@dataclass(frozen=True, kw_only=True)
class ReadRulesParams(Params):
    scope: str = field(metadata={"help": "The scope that holds the rules file."})
    path: str = field(metadata={"help": "The TOML file, as a path inside the scope."})


@dataclass(frozen=True, kw_only=True)
class WriteParams(Params):
    table: str = field(
        metadata={
            "help": f"{_TABLE}; made by the first write. `created` in the report: this "
            "write registered the table's artifact (named alias.table).",
            "positional": True,
            "complete": "lake_table",
        }
    )
    mode: WriteMode = field(
        default="append",
        metadata={
            "help": "append adds the rows; overwrite replaces the table, its columns too "
            "(older versions stay readable); merge is not built yet."
        },
    )
    keys: Sequence[str] = field(
        default=(), metadata={"help": "The key columns of a merge (merge only)."}
    )
    dry_run: bool = field(
        default=False,
        metadata={"help": "Check the table and the columns and count the rows; write nothing."},
    )
    allow_classification: Classification | None = field(
        default=None,
        metadata={"help": "Write rows up to this level into a lake whose level is lower."},
    )
    classification: Classification | None = field(
        default=None,
        metadata={
            "help": "The rows' level, from their producer (default: internal).",
            "internal": True,  # set by the calling operation (fetch_all's to=), never a person
        },
    )
    level_from: str | None = field(
        default=None,
        metadata={
            "help": "What set the rows' level, named in a refusal's hint (an SQL fetch's "
            "strictest lake).",
            "internal": True,
        },
    )


@dataclass(frozen=True, kw_only=True)
class TablesParams(Params):
    lake: str | None = field(
        default=None,
        metadata={
            "help": "Only this lake's tables, by its alias (default: every lake).",
            "complete": "lake",
        },
    )


@dataclass(frozen=True, kw_only=True)
class DoctorParams(Params):
    lake: str | None = field(
        default=None,
        metadata={
            "help": "Only this lake, by its alias (default: every lake).",
            "complete": "lake",
        },
    )
    deep: bool = field(
        default=False,
        metadata={
            "help": "Also open each table with deltalake, in a runtime (BAD_TABLE); without "
            "it the doctor stays in main and starts nothing."
        },
    )
    repair: bool = field(
        default=False,
        metadata={
            "help": "Fix what it lists: remove notes and contracts whose table is gone, and "
            "artifacts whose trash is gone; rename or archive artifacts an alias change left "
            "behind. Never a folder or a contract."
        },
    )


@dataclass(frozen=True, kw_only=True)
class InspectParams(Params):
    lake: str = field(metadata={"help": "The lake whose tables to open, by its alias."})


@dataclass(frozen=True, kw_only=True)
class DropParams(Params):
    table: str = field(
        metadata={
            "help": f"{_TABLE}; every version goes to the trash.",
            "positional": True,
            "complete": "lake_table",
        }
    )
    dry_run: bool = field(
        default=False, metadata={"help": "Show what would go to the trash; change nothing."}
    )


@dataclass(frozen=True, kw_only=True)
class RestoreParams(Params):
    trash_id: str = field(
        metadata={
            "help": "The trash id dataset drop gave (debox storage trash_list lists them).",
            "positional": True,
            "complete": "dropped_table",
        }
    )
    allow_classification: Classification | None = field(
        default=None,
        metadata={"help": "Bring rows up to this level back into a lake whose level is lower."},
    )
