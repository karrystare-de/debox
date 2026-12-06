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
