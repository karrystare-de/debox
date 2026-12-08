"""The dataset module's Python face: `s.dataset` and `debox.Datasets` (light: no driver).

`s.dataset` is the generic facade (one method per operation, with its real signature; `profile`
and `check` return their columns and verdicts as Rows) plus `s.dataset["alias.table"]`, the
table's rows at its latest version (`"alias.table@3"`: at version 3), as `fetch_all(table=...)`
returns them. `debox.Datasets()` is the same from a
session of its own:

    ds = debox.Datasets()            # debox.session(): DEBOX_TENANT, or the only tenant
    ds.write(table="sales.orders", value=table)
    orders = ds["sales.orders"]
    ds.close()                       # or: with debox.Datasets() as ds: ...
"""

from __future__ import annotations

from typing import Any

from debox.core.errors import DeboxError, ErrorCategory

_ITEM = '  ["alias.table"]  The rows of a lake table (alias.table@3: version 3), as fetch_all.'


class DatasetFacade:
    """`s.dataset`: the dataset operations, and `s.dataset["alias.table"]` for a table's rows."""

    def __init__(self, facade: Any) -> None:
        self._facade = facade  # the debox.api.Facade of the dataset operations

    def __getattr__(self, name: str) -> Any:
        facade = self.__dict__.get("_facade")
        if facade is None or name.startswith("__"):  # not made yet, or copy and pickle asking
            raise AttributeError(name)
        return getattr(facade, name)

    def __getitem__(self, table: str) -> Any:
        if not isinstance(table, str):
            raise TypeError(
                "a lake table is named by text, alias.table (e.g. sales.orders), "
                f"not {type(table).__name__}"
            )
        return self._facade.fetch_all(table=table)

    def profile(self, *, table: str) -> Any:
        """Profile a lake table: type, range, distinct count, nulls and quartiles per column.

        Returns Rows, one per column; `rows.result.report` keeps `table` and `version`
        (`table="sales.orders@3"` profiles version 3).

        Parameters:
            table: A lake table: alias.table (e.g. sales.orders)."""
        got = self._facade.profile(table=table)
        return self._facade.as_rows(got["columns"], got.result)

    def check(
        self,
        *,
        table: str,
        rules: list[dict[str, Any]] | None = None,
        rules_scope: str | None = None,
        rules_file: str | None = None,
    ) -> Any:
        """Check a lake table against quality rules: Rows, one verdict per rule.

        Pass `rules=[{"type": "not_null", "column": "id"}]`, or a TOML file of [[rules]]
        tables as `rules_scope` and `rules_file`; pass neither to check the table's
        contract (`s.dataset.contract(...)`). Each verdict has `rule`, `passed`,
        `violations` and up to `sample_rows` violating rows in `sample`; `rows.result.report`
        keeps `table` and `version` (`table="sales.orders@3"` checks version 3).

        A failed error-level rule raises OperationError (code RULE_FAILED); its
        `.result.report["verdicts"]` holds every verdict. A failed warn-level rule is a
        warning in `rows.result.warnings`.

        Parameters:
            table: A lake table: alias.table (e.g. sales.orders).
            rules: The rules, a list of dicts. Not with rules_file.
            rules_scope: The scope that holds the rules file (with rules_file).
            rules_file: A TOML file inside rules_scope (e.g. rules/orders.toml)."""
        got = self._facade.check(
            table=table, rules=rules, rules_scope=rules_scope, rules_file=rules_file
        )
        return self._facade.as_rows(got["verdicts"], got.result)

    def __dir__(self) -> list[str]:
        return sorted(set(dir(self._facade)) | set(super().__dir__()))

    def __repr__(self) -> str:
        return f"{self._facade!r}\n{_ITEM}"


class Datasets(DatasetFacade):
    """Lake tables from Python: `ds["sales.orders"]`, `ds.write(...)`, `ds.fetch_all(...)`.

    `Datasets(session)` uses that session; `Datasets()` opens its own (`debox.Datasets`
    opens it with `debox.session()`) and closes it with `close()` or at the end of a `with`
    block. A session it was given stays open."""

    def __init__(self, session: Any = None) -> None:
        self._owned = session is None
        self.session = self.open_session() if session is None else session
        super().__init__(self.session.dataset)  # s.dataset: `[...]` and every operation

    def open_session(self) -> Any:
        """The session `Datasets()` opens; `debox.Datasets` opens `debox.session()`."""
        raise DeboxError(
            ErrorCategory.INVALID_INPUT,
            "SESSION_REQUIRED",
            "this Datasets has no session to open on its own",
            "Use debox.Datasets(), which opens debox.session(), or pass a session: "
            "Datasets(session=debox.session()).",
        )

    def close(self) -> None:
        """Close the session it opened; a session it was given stays open."""
        if self._owned:
            self.session.close()

    def __enter__(self) -> Datasets:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"<Datasets on {self.session!r}>\n{self._facade!r}"
