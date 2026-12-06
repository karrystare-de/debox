# Plugins

A plugin is one feature of debox in its own package: `plugins/<name>/`, installed as
`debox-<name>`. The repository is a uv workspace, so every folder under `plugins/` is a
member. This page is the guide for writing one. Copy the closest existing plugin (`echo` is
the smallest) instead of starting from nothing.

## Layout

```
plugins/<name>/
  pyproject.toml     name "debox-<name>"; base dependency: debox only (a workspace source)
                     [project.optional-dependencies]: `run` (execution dependencies) and one
                     extra per engine, named after its platform (`oracle`, `postgres`, `sftp`)
                     [tool.debox]: title, summary, module, tags, features (extra -> help)
  README.md          generated above the notes markers, hand-written below
  src/debox_<name>/
    __init__.py      MODULE = ModuleSpec(...)
    configs.py       module config and connector configs (light)
    params.py        Params classes (light)
    handlers.py      handlers with `runs_in` and `plan()` (light: no driver at import time)
    cli.py, facade.py
    types/<engine>/  driver code, imported lazily inside on_init or on_handle
  tests/             unit tests with fake drivers, never shipped
```

## The light part

Everything outside `types/` is the light part. It imports with only `debox` installed, because
main imports every plugin's `MODULE`, `cli` and `facade` to build the CLI, completion and
help. Never import a driver there.

- A plugin imports only itself, `debox.core.*`, `debox.runtime` and `debox.contracts`. It
  reaches another module through `context.dispatch`.
- Drivers (`oracledb`, `psycopg`, `paramiko`, `exchangelib`, `deltalake`, `duckdb`) are imported
  only in `types/<engine>/`, lazily. `scripts/architecture.py` enforces this:
  - `deltalake` and `duckdb` only in the `dataset` and `pipeline` plugins;
  - `keyring` never. It belongs to main's vault; a plugin gets secrets from the vault,
    through the planner.
- The README is generated above its notes markers. After you change `pyproject.toml` or an
  operation, run `uv run python scripts/gen_plugin_readmes.py`. CI runs it with `--check` and
  fails when a README differs.
- A plugin that exists only for tests sets `[tool.debox] internal = true`. Main does not
  depend on it and `debox.modules` does not list it; tests register it.

## Features

- The base feature `<plugin>` installs the plugin with its `run` extra. A plugin with no
  execution dependencies has an empty `run` extra.
- An engine feature is `<plugin>[<platform>]`. A profile's platform names the feature directly;
  the plugin whose `ModuleSpec.connector_configs` contains that platform owns it.
- Every dependency has a lower bound and a cap on the next major.

## `runs_in`

Every handler declares `runs_in`, `"main"` (the default) or `"runtime"`.

- `main`: needs nothing beyond main's own dependencies (catalog operations).
- `runtime`: touches a driver, a Delta table or a remote system.

`Dispatcher.register` refuses anything else with `INVALID_RUNS_IN`.

## `plan()`

A runtime handler may implement `plan(params, planner)` to say which features and profiles a
call needs before it runs. It runs in main and uses only the light part.

In the runtime, a call gets only what its plan declared. Plugin code still calls
`context.dispatch(...)`, and each child call is handled by the plan:

- `planner.ask(op, ...)`: a main-side read, run now; the runtime gets the same report back.
- `planner.child(op, ...)`: a runtime operation the call may run in the runtime.
- `planner.defer(op, ...)`: a main-side write. In the runtime it returns
  `{"deferred": True}` (plus any ids it allocated) at once; main applies it after the call,
  in order, even if the call then failed. A failed write makes the call `partial` and skips
  the writes after it.
- `planner.defer("storage.write_file", scope=..., path=..., path_under="out")`: any file
  under `out/`, for names known only at run time. Stage the file in
  `self.context.tenant.temp` and pass it as `from_file`. Use `/` in the path: a path with a
  backslash never matches.

`ask` and `defer` take main-side operations only (`NOT_A_MAIN_OPERATION`), and `path_under`
works only for `storage.write_file` (`PATH_UNDER_NOT_SUPPORTED`). Any other child call fails
with `NOT_GRANTED`, and its hint names the operation to declare. Params must match the
planned call; a param left out matches its default. A field with `complete="profile"` is
planned for you: its `vault.resolve` and `vault.secret` answers are in the ticket. A runtime
handler sees the same `request.caller` as it would in main, and internal fields set by the
calling module arrive with the call.

## The same verbs for every module that connects to something

db, httpapi, transfer and mail use the same verbs with the same meaning. A module leaves out
a verb that makes no sense for it and never adds a synonym.

| Operation | Runs in | Tier | Gives |
|---|---|---|---|
| `connector_schema(platform)` | main, hidden | S0 | the `ConnectorConfig` fields, so `vault.add` and `vault.edit` can check connector values without importing the plugin |
| `probe(profile)` | runtime | S0 | logs in, runs one trivial call, and says what the login may do |
| `list(profile, ...)` | runtime | S0 | what exists at the source: tables, remote files, messages (a report) |
| `show(profile, ...)` | runtime | S0 | one thing in detail: columns, DDL, a file's details (a report) |
| `fetch_one`, `fetch_many`, `fetch_all` | runtime | S0 | Arrow |
| `download(..., +FileTarget)` | runtime | S1 | files in a scope |

## The fetch verbs: `FetchHandler`

A module that reads data writes one method and gets `fetch_one`, `fetch_many` and
`fetch_all` from it. It never writes its own cursor. Copy `Rows` in `plugins/echo`:

```python
from debox.runtime import FetchConfig, FetchHandler, ModuleSpec


class Orders(FetchHandler):
    """Rows of a query."""

    module = "db"
    source_cls = QueryParams  # what to read: a profile and the SQL

    def batches(self, params, context):
        conn = connect(...)  # a driver: import it lazily, in types/<engine>/
        try:
            ...  # yield pyarrow.RecordBatch objects, all with one schema
        finally:
            conn.close()  # closing the generator cancels the source


MODULE = ModuleSpec("db", DbConfig, (*Orders.verbs(), ...))  # DbConfig extends FetchConfig
```

- **`batches(params, context)`** yields `pyarrow.RecordBatch`es, all with the first one's
  schema (a change fails the call with `SCHEMA_CHANGED`). With no rows it yields one empty
  batch with the schema, so every verb keeps the columns. Release what it opens in a
  `finally`: a verb closes the generator to cancel the source (`fetch_one` after its row,
  `fetch_all` at `max_rows`, a cursor when it is closed).
- **`verbs()`** makes the three operations, `runs_in="runtime"`, tier S0. Their params are
  `source_cls` plus the verb's own: `fetch_many` adds `size`; `fetch_all` adds `max_rows`,
  `to`, `mode` and `keys`; all three add `allow_classification`. A source param with one of
  those names is refused (`FETCH_PARAM_CLASH`). `plan()` on the subclass plans the source;
  the verbs call it.
- **The config** extends `FetchConfig` (`max_rows=1_000_000`, `fetch_size=10_000`); with
  any other config the verbs fail with `NOT_A_FETCH_CONFIG`.
- **`source_report()`** (optional) adds keys about the source to the call's report, once the
  source is closed. Name the ones run history may keep in `history_keys`.
- **What a caller gets:** a `pyarrow.Table` from `fetch_one` and `fetch_all` (PARTIAL with
  `TRUNCATED` at `max_rows`), and a `Cursor` from `fetch_many` in a notebook
  (`cur.fetch_many()`, `cur.fetch_one()`, `cur.fetch_all()`, `cur.close()`). Through the
  Dispatcher, the result's report holds the cursor's id (`cursor`) and whether it is `done`;
  `Dispatcher.next_batch(id, size)` and `close_cursor(id)` serve it. `fetch_all(to=...)` needs
  the dataset plugin, which is not in debox yet (`NEEDS_DATASET`).

## Tests

- Unit tests live in `plugins/<name>/tests/` and use fake drivers: no network, no database.
- Test an operation through the Dispatcher; drive a handler directly only for lifecycle and
  edge cases.
- Tests import shared helpers with absolute imports from the repo root, for example
  `from tests.unit.storage.storage_helpers import ...`. This works under
  `--import-mode=importlib` because `pythonpath = ["."]`.
- The root `conftest.py` gives every test, plugin tests included, a temporary `DEBOX_HOME` and
  no `DEBOX_TENANT`.
- Run runtime operations through `debox.testing.inline_session(modules=(MODULE,))`. It takes
  the same path as a real runtime (plan, ticket, stand-ins, effects, run history) in this
  process, so a child call missing from `plan()` fails with `NOT_GRANTED` in the test too:

  ```python
  import debox_echo
  from debox.testing import inline_session


  def test_say():
      with inline_session(modules=(debox_echo.MODULE,)) as s:
          assert s.echo.say(text="hi")["text"] == "hi"
  ```
- Run one plugin with `uv run pytest plugins/<name>`. Set up the workspace first with
  `uv sync --all-packages --all-extras`.
- Cover failure paths and check that no secret appears in output, errors or stored runs.
