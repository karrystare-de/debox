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

- A plugin imports only itself, `debox.core.*`, `debox.dispatch` and `debox.contracts`. It
  reaches another module through `context.dispatch`.
- Drivers (`oracledb`, `psycopg`, `paramiko`, `exchangelib`, `deltalake`, `duckdb`) are imported
  only in `types/<engine>/`, lazily. `scripts/architecture.py` enforces this:
  - `deltalake` and `duckdb` only in the `dataset` and `pipeline` plugins;
  - `keyring` never. It belongs to main's vault; a plugin gets secrets from the vault,
    through the planner.
- A plugin that runs SQL a person wrote uses `debox.core.sql`, never its own copy:
  `single_select(con, sql)` refuses anything but one SELECT, `sql_error(exc)` turns a
  driver's error into one safe to keep (no row values), and `sandbox_statements(allowed,
  temp)` are the `SET`s that shut DuckDB off from files and extensions. The dataset plugin's
  `types/duckdb/engine.py` uses all three.
- The README is generated above its notes markers. After you change `pyproject.toml` or an
  operation, run `uv run python scripts/gen_plugin_readmes.py`. CI runs it with `--check` and
  fails when a README differs.
- The packages of a plugin's extras other than `run` (its features: `files[excel]` installs
  openpyxl) are imported only in `types/`, lazily, like drivers: main may not have them.
  `tests/unit/core/test_light_main.py` imports every plugin's light part with them blocked,
  reading them from the plugin's `pyproject.toml`.
- A plugin that exists only for tests sets `[tool.debox] internal = true`. Main does not
  depend on it and `debox.modules` does not list it; tests register it.
- A first-party plugin (main installs it) is named in three places: the root
  `pyproject.toml`'s `main` extra, its `[tool.uv.sources]` (`{ workspace = true }`), and
  `debox.modules.FIRST_PARTY`, which imports `debox_<name>` when `MODULES` is first read.

## Features

- The base feature `<plugin>` installs the plugin with its `run` extra. A plugin with no
  execution dependencies has an empty `run` extra.
- An engine feature is `<plugin>[<platform>]`. A profile's platform names the feature directly;
  the plugin whose `ModuleSpec.connector_configs` contains that platform owns it. So each
  platform needs an extra of that name, empty when the platform needs no driver (the `echo`
  plugin's `echo = []`): a call with a profile on it plans `<plugin>[<platform>]`.
- Every dependency has a lower bound and a cap on the next major.

## `runs_in`

Every handler declares `runs_in`, `"main"` (the default) or `"runtime"`.

- `main`: needs nothing beyond main's own dependencies (catalog operations).
- `runtime`: touches a driver, a Delta table or a remote system. In a runtime:
  - **a call's value,** the one it is given and the one it returns, must be a `pyarrow.Table`
    or `RecordBatch` (anything else is refused with `VALUE_NOT_ARROW`; a caller with a
    `RecordBatchReader` passes `reader.read_all()`); put other data in the report;
  - **stdout goes to stderr and stdin reads EOF:** the channel to main uses the real ones, so
    a `print()` is safe but never reaches main's output, and `input()` cannot be used;
  - **a report is at most 64 MiB,** with its effects and child runs (`MAX_FRAME`); a larger one
    comes back as a failed call with `FRAME_TOO_LARGE`.

`Dispatcher.register` refuses anything else with `INVALID_RUNS_IN`.

## `plan()`

A runtime handler may implement `plan(params, planner)` to say which features and profiles a
call needs before it runs. It runs in main and uses only the light part.

In the runtime, a call gets only what its plan declared. Plugin code still calls
`context.dispatch(...)`, and each child call is handled by the plan:

- `planner.ask(op, ...)`: a main-side read, run now; the runtime gets the same report back.
  It runs while planning, in a dry run too, so it takes read-only (S0) operations only
  (`ASK_NOT_READ_ONLY`): plan a write with `defer`.
- `planner.child(op, ...)`: a runtime operation the call may run in the runtime.
- `planner.defer(op, ...)`: a main-side write. In the runtime it returns
  `{"deferred": True}` (plus any ids it allocated) at once; main applies it after the call,
  in order, even if the call then failed. A failed write makes the call `partial` and skips
  the writes after it.
- `planner.defer(op, allocate=("id",), ...)`: main fills the param `id` of `op` with a new
  id now. `defer` returns `{"id": ...}`, and in the runtime the call returns
  `{"deferred": True, "id": ...}`; leave `id` out there, main applies the write with its own.
  A name that is not a param of `op`, or one you also pass, is refused (`INVALID_ALLOCATE`).
- `planner.defer("storage.write_file", scope=..., path=..., path_under="out")`: any file
  under `out/`, for names known only at run time. Stage the file in
  `self.context.tenant.temp` and pass it as `staged` (main moves it into place; `from_file`
  copies it). Use `/` in the path: a path with a
  backslash never matches. `path_under` must be a relative folder with `/` between names
  (`INVALID_PARAMS`, or `INVALID_NAME` for a name Windows forbids).

**Each grant allows one write.** A `defer` allows its write once, and a `path_under` grant
once per file path; a second write is `NOT_GRANTED` ("already used"). Plan one `defer` per
write: two identical `defer` calls allow the write twice.

`ask` and `defer` take main-side operations only (`NOT_A_MAIN_OPERATION`), and `path_under`
works only for `storage.write_file` (`PATH_UNDER_NOT_SUPPORTED`). Any other child call fails
with `NOT_GRANTED`, and its hint names the operation to declare. Params must match the
planned call; a param left out matches its default. A field with `complete="profile"` is
planned for you: its `vault.resolve` and `vault.secret` answers are in the ticket. A runtime
handler sees the same `request.caller` as it would in main, and internal fields set by the
calling module arrive with the call.

**Reports and answers are JSON values.** A report a runtime call returns, and every `ask`
answer, crosses between main and the runtime as JSON: text, numbers, booleans, `None`, lists
and dicts. A `Path` arrives as text; a datetime, a `Decimal` or bytes is refused with
`NOT_JSON`, naming its type. An answer like that fails the plan; a report like that fails
the call, though the writes it already asked for are still applied. Turn them into text
yourself.

A params field may not be named like a global CLI flag (`json`, `tenant`, `environment`,
`help`, `version`): registration refuses it (`PARAM_NAME_RESERVED`). Only an option block
may, as `FileSource.json` does; the CLI shows it as `--json-opts`.

## Files: `FileSource` and `FileTarget`

An operation that reads a file takes `FileSource` params; one that writes files (a
`download`) takes `FileTarget`. Extend them, and plan with the planner's helpers:

```python
from dataclasses import dataclass

from debox.dispatch import FileSource, FileTarget, Handler, planned_name, planned_path


@dataclass(frozen=True, kw_only=True)
class ReadParams(FileSource):
    pass


class Read(Handler):
    ...

    @classmethod
    def plan(cls, params, planner):
        params.check()  # nothing checks the combination for you
        if params.outside is not None:
            planner.stage(params.outside)  # copied into the call's temp scope first
        else:
            # the folder: `name` may be a pattern (orders_*.csv)
            planner.ask("storage.path", scope=params.scope, relative=params.dir)

    def on_handle(self, request):
        request.params.check()
        options = request.params.options()  # the format's block, e.g. a CsvOptions
        ...


@dataclass(frozen=True, kw_only=True)
class GetParams(FileTarget):
    remote_dir: str  # what to download: the source params


class Get(Handler):
    ...

    @classmethod
    def plan(cls, params, planner):
        planner.download_targets(params, classification="internal")  # the source's level

    def on_handle(self, request):
        p = request.params
        for remote_name in ...:  # names from outside are untrusted: stage under the safe name
            staged = self.context.tenant.temp / planned_name(p, request, remote_name)
            ...  # download into `staged`
            self.context.dispatch(
                "storage.write_file",
                scope=p.to_scope,
                path=planned_path(p, request, remote_name),  # the folder the plan granted
                staged=str(staged),  # main moves it into place
                if_exists=p.if_exists,
                classification="internal",
            )
```

- **Call `FileSource.check()` yourself,** in `plan()` and in the handler: parsing the params
  does not run it. It refuses a source that names no file, names two, or carries the options
  of another format.
- **`stage(path)`** copies a file from outside debox into the call's temp scope (never in a
  dry run or explain) and returns its path inside that scope.
- **`download_targets(params, classification=...)`** checks that the scope exists and fills
  `to_dir`'s template, then grants `storage.write_file` under that folder, with the source's
  classification, so storage's own gate runs in main. `{date}` and `{time}` take the plan's
  time: main's local time when planning started (`planner.planned_at`), which the ticket
  carries.
- **In the runtime, `planned_dir(params, request)` fills `to_dir` exactly as the plan did**
  (the plan's run id and time, from `request.planned`), and `planned_name(params, request,
  source_name)` fills `to_name` the same way (default: the source's own name, made safe).
  `planned_path(params, request, source_name)` joins the two into the `path` to write (just
  the name when `to_dir` is empty: a leading `/` is refused as absolute).
  Never fill them with `datetime.now()`: a call planned at 23:59:59 that runs after
  midnight would name another folder, which the grant does not match (`NOT_GRANTED`). Both
  raise `NOT_PLANNED` outside a planned call; run the handler through the Dispatcher
  (`inline_session` in tests).
- **Each file is one `storage.write_file`** from the runtime, with `path` under that folder
  and `staged` (or `from_file`) a file in the call's temp scope. Repeat the planned params
  exactly: `if_exists=if_exists`, the same `classification` and the same
  `allow_classification`. A call that differs is `NOT_GRANTED`.
- **The call's report gets `files`,** one row per file written (`download_report`), added by
  main when it applies the writes.

## The same verbs for every module that connects to something

db, httpapi, transfer and mail use the same verbs with the same meaning. A module leaves out
a verb that makes no sense for it and never adds a synonym.

| Operation | Runs in | Tier | Gives |
|---|---|---|---|
| `connector_schema(platform)` | main, hidden | S0 | the `ConnectorConfig` fields, so `vault.add` and `vault.edit` can check connector values without importing the plugin; a module gets it by listing `debox.dispatch.connector_schema_handler("<module>")` in its handlers |
| `probe(profile)` | runtime | S0 | logs in, runs one trivial call, and says what the login may do: `{ok, ...}`, never a secret. `debox vault test NAME` dispatches it for a profile on the plugin's platform; without it that is `PROBE_MISSING` |
| `list(profile, ...)` | runtime | S0 | what exists at the source: tables, remote files, messages (a report) |
| `show(profile, ...)` | runtime | S0 | one thing in detail: columns, DDL, a file's details (a report) |
| `fetch_one`, `fetch_many`, `fetch_all` | runtime | S0 | Arrow |
| `download(..., +FileTarget)` | runtime | S1 | files in a scope |

## The fetch verbs: `FetchHandler`

A module that reads data writes one method and gets `fetch_one`, `fetch_many` and
`fetch_all` from it. It never writes its own cursor. Copy `Rows` in `plugins/echo`:

```python
from debox.dispatch import FetchConfig, FetchHandler, ModuleSpec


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
- **`source_warnings()`** (optional) returns the `Issue`s the source met without stopping,
  such as a part it skipped; each verb adds them to the call's warnings once the source is
  closed, like `source_report()`. The dataset plugin's SQL fetch names a lake table it could
  not read (`TABLE_SKIPPED`) and queries the rest.
- **`stage_source(params, planner)`** (optional, a classmethod) copies what the source
  reads into the call's temp scope (`planner.stage`). The verbs plan it last, after the
  source's `plan()` and `fetch_all`'s `to=` write, so a call refused by any check asks and
  copies nothing; keep the source's checks in `plan()`. The files plugin stages `outside=`.
- **`source_label(params)`** (optional, default "the source") names the source in a
  message, asked once it is closed: the files plugin names the file, or every file a
  pattern matches.
- **What a caller gets:** a `pyarrow.Table` from `fetch_one` and `fetch_all` (PARTIAL with
  `TRUNCATED` at `max_rows`), and a `Cursor` from `fetch_many` in a notebook
  (`cur.fetch_many()`, `cur.fetch_one()`, `cur.fetch_all()`, `cur.close()`). Through the
  Dispatcher, the result's report holds the cursor's id (`cursor`) and whether it is `done`;
  `Dispatcher.next_batch(id, size)` and `close_cursor(id)` serve it.
- **`fetch_all(to="alias.table")`** writes every row to that lake table instead of returning
  them: it plans `dataset.write` as its child (whose plan checks the table), and in the
  runtime hands it the source as a `pyarrow.RecordBatchReader`, read as the write goes. The
  call returns the write's report (`written`), no table; `max_rows` is refused with `to`.
  A source with no records (its first batch has no columns) writes nothing: the call
  succeeds with `NO_RECORDS`, naming the source (`source_label`), and the table is left as
  it was.
  Without the dataset plugin, planning refuses `to` with `NEEDS_DATASET` (main gets the
  plugin with its `main` extra).
- **The data's level: two hooks.** A source that holds data above `internal` (a lake's, a
  profile's) says so. Implement both when the level is known while planning, and make them
  agree:
  - **`source_classification(params)`** (optional) is the level of the rows the source
    gives, asked once its first rows are read: `fetch_one` and `fetch_all` set it on what
    they return. An open cursor's batches carry no level; main gets it on the cursor's run
    when the cursor closes. Return None (the default) when the source names none.
  - **`planned_classification(params, ask)`** (optional, a classmethod) is the same level,
    known before any row is read, from main's answers. `fetch_all(to=)` tells its
    `dataset.write` child this level, and the child's grant names it, so it is asked twice:
    while planning (`ask` is `planner.ask`) and in the runtime (`ask` is answered from the
    ticket). Make the same `ask` calls both times, as the dataset plugin's `Rows` does. None
    (the default): the write takes the rows as internal.
  - **When they disagree,** `fetch_all(to=)` fails closed. Once the first batch is read, a
    `source_classification` stricter than the planned level (or any level, when none was
    planned) refuses the call with `CLASSIFICATION_NOT_PLANNED` before the write is
    dispatched: the source is closed, nothing is written, and the call keeps the source's
    level. A planned level stricter than the source's is allowed: the rows are written at
    the planned level (over-classified, never under).
  - **`classification_origin(params, ask)`** (optional, a classmethod) names what set the
    planned level when the data alone would not say, in a few words: the dataset plugin's
    SQL fetch gives "lake crm, the strictest lake the query can see". `fetch_all(to=)` passes
    it to the `dataset.write` child (`level_from`), whose `CLASSIFICATION_BLOCKED` hint, while
    planning, names it. Ask what `planned_classification` asks. None (the default): nothing
    to add.
- **One thread per cursor.** A `Cursor` takes no lock: never share one between threads (a
  `close()` in one could run while the other's batch is read). Hold your own lock if you must.
- **A later batch gets only what the plan granted,** like the first: a child call `plan()`
  did not declare fails the cursor with `NOT_GRANTED`. A source whose own cleanup raises is a
  `SOURCE_NOT_CLOSED` warning; the rows already read are complete.

## The Python facade

`s.<module>` is made from the module's operations: one method each, with the operation's
params as keyword-only arguments (and `value=` for an operation that `takes_value`). A
module can wrap it with `ModuleSpec(..., facade=Wrapper)`: the session calls
`Wrapper(generic)` once, with the generic facade, and returns what it makes. Keep every
generic method (delegate in `__getattr__`) and add only what the operations cannot say.
The dataset plugin's `DatasetFacade` (`plugins/dataset/src/debox_dataset/facade.py`) adds
`s.dataset["alias.table"]`, which calls `fetch_all(table=...)`. Keep the wrapper in the
light part, in `facade.py`: `debox.api` and the root package import a module's `facade`
submodule and `MODULE` only.

An operation whose data can only come as the call's value (Arrow, from Python) sets
`value_required` to the hint a call without one gets: main then refuses a top-level call with
no value (`VALUE_REQUIRED`) before planning it, and the CLI refuses it before prompting, so
`debox <module> <op>` never asks for params or starts a runtime for nothing. A child call is
not refused: its caller hands the value over.

An operation that returns a small table to go with its report (`files.show`'s preview) puts
it in its outcome's `value` and sets `previews = True`: the CLI prints the table after the
report (`--json` adds its rows as `value`), and a notebook gets a `Previewed`, which shows the
report, then the table, and gives it with `to_arrow()`. A fetch, whose value *is* the result,
sets `returns_value` instead.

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
  the same path as a real runtime (plan, ticket, stand-ins, effects, run history, and values as
  Arrow files in the call's temp scope) in this process, so a child call missing from `plan()`
  fails with `NOT_GRANTED` and a value that is not Arrow with `VALUE_NOT_ARROW` in the test too:

  ```python
  import debox_echo
  from debox.testing import inline_session


  def test_say():
      with inline_session(modules=(debox_echo.MODULE,)) as s:
          assert s.echo.say(text="hi")["text"] == "hi"
  ```
- A first-party plugin is registered already (`debox.modules` lists it): passing its own
  `MODULE` again is fine, `inline_session(modules=(debox_dataset.MODULE,))`, and registers it
  once. A different module with a taken name is refused (`MODULE_EXISTS`); give a test
  module a name of its own.
- `s.dispatch("runtimes.explain", operation="<module>.<op>", params={...})` plans a call
  without running it, as `debox runtimes explain` does (without the runtime part: calls run
  inline here). Its report names what the call would read, run as children and write
  (`reads`, `children`, `writes`), so a test can check a plan, for example that a dry run
  defers no write.
- A call that takes a profile needs one in the vault: `debox.testing.add_profile(s, "erp",
  "<platform>", secret="...", settings={...})` adds it through `vault.add`. The inline
  session's vault keeps secrets in a `MemorySecrets` (pass `secrets=` to share one between
  sessions), never the OS keyring; `inline_session(environment="prod")` sets the session's
  environment, for a tagged profile.
- Run one plugin with `uv run pytest plugins/<name>`. Set up the workspace first with
  `uv sync --all-packages --all-extras`.
- Cover failure paths and check that no secret appears in output, errors or stored runs.
