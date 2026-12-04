# debox

A portable data engineering toolbox: small, independently useful CLI tools and Python
libraries that share versioned, machine-readable contracts. Design docs live in
[`docs/`](docs/design-proposal.md).

## Setup

Requires [uv](https://docs.astral.sh/uv/). Python is pinned to 3.12 (`.python-version`)
and dependencies are locked in `uv.lock`.

```sh
uv sync            # create .venv with the pinned interpreter and dev tools
uv run debox --version
uv run pytest      # unit tests
uv run ruff check . && uv run ruff format --check .
```

Database drivers are optional extras (`uv sync --extra oracle`) and disposable test
databases run in Docker; tests that need them are marked `integration` and are skipped
unless selected. See [`connections/oracle/`](connections/oracle/README.md) for the Oracle tools.

## Layout

| Path | Contents |
| --- | --- |
| `src/debox/` | Package source |
| `src/debox/contracts/` | Execution result and dataset manifest contracts, error categories and exit codes |
| `src/debox/runtime/` | Handler base class (lifecycle and state) and the Dispatcher |
| `src/debox/handlers/` | Built-in handlers and `build_dispatcher()` registration |
| `src/debox/api.py` | `debox.run()` and `debox.session()` for notebooks and scripts |
| `src/debox/cli.py` | `debox` command entry point, which dispatches every command |
| `src/debox/databases/` | Database adapter interface, adapter registry, engine-neutral `db.*` handlers and `debox db ...` CLI |
| `src/debox/oracle/` | Oracle adapter: settings, error diagnosis, connection test and permissions probes |
| `connections/oracle/` | Oracle setup notes, disposable Docker database and fixture SQL |
| `tests/unit/` | Fast tests with no external services |
| `tests/fixtures/` | Synthetic, version-controlled fixtures |
| `docs/` | Proposal, design notes and decisions |

Other directories from the design proposal (`tools/`, `components/`,
`apps/`, `notebooks/`) are added as the first assets land.

Local state (profiles, registries, DuckDB files, extracts, logs) lives in a workspace
outside the repository, by default `~/.debox/`. Never commit credentials or private data.

## Handlers and dispatch

Every operation is a handler, and every call (CLI, notebook or script) runs through the
Dispatcher, which initializes handlers on first use, tracks active handlers and runs, turns
failures into a structured result, and shuts everything down at the end, including on
Ctrl-C. See [`CLAUDE.md`](CLAUDE.md) for the rules.

```sh
uv run debox operations          # report on stdout, status on stderr
uv run debox --json operations   # structured execution result on stdout
```

```python
import debox

out = debox.run("system.operations")  # out.result (ExecutionResult), out.report
```

## Database adapters

Database operations (`db.connection_test`, `db.permissions`) are engine-neutral handlers.
Each engine implements `debox.databases.DatabaseAdapter` (driver check, settings,
connect, error diagnosis, plus optional capability components) and the adapters are
injected into the handlers through an `AdapterRegistry`. Requests name the engine with
the `platform` param (`--platform` on the CLI); a platform without a capability reports
`unsupported` (exit 4). `debox operations` lists the platforms and their capabilities.

```python
import debox
from debox.databases import AdapterRegistry
from debox.oracle.adapter import OracleAdapter

with debox.session(adapters=AdapterRegistry([OracleAdapter()])) as d:
    out = d.dispatch("db.connection_test", {"platform": "oracle", "dsn": "...", "user": "..."})
```

To add an engine, subclass `DatabaseAdapter` in its own package and add it to
`debox.handlers.default_adapters()`. Unit tests inject fake adapters the same way.

## Contracts

**Execution result** (`debox.contracts.ExecutionResult`): emitted by every tool on request.
Fields: `schema_version`, `tool`, `tool_version`, `run_id`, `status`
(`success` / `partial` / `failed`), `started_at` (UTC), `duration_ms`, `target`
(platform plus a profile reference, never credentials), `metrics`, `warnings`, `errors`,
`artifacts` (relative paths). See
[`tests/fixtures/contracts/result_partial.json`](tests/fixtures/contracts/result_partial.json).

**Dataset manifest** (`debox.contracts.DatasetManifest`): written as `manifest.json`
beside each published dataset version so registries can be rebuilt from disk. Fields:
`schema_version`, `dataset`, `dataset_id`, `version`, `version_id`, `run_id`, `source`
(profile name, query hash, run date, input version IDs), `format`, `row_count`,
`size_bytes`, `extracted_at`, `columns` (mapped and native types), `files` (relative path,
bytes, SHA-256). `DatasetManifest.verify()` checks files against it. See
[`tests/fixtures/contracts/dataset_v3/`](tests/fixtures/contracts/dataset_v3/).

Readers ignore unknown fields within the same `schema_version` and reject other versions.

**Exit codes**: 0 ok (including partial results), 1 execution failure, 2 invalid input,
3 permission failure, 4 unsupported operation, 5 quality-rule failure.
