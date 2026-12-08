# runtimes: the environments calls run in

The runtimes module builds and keeps the Python environments that `runs_in="runtime"`
operations run in. A runtime is a virtual environment in the tenant's storage with `debox`
and the plugin features a call needs. For example, the `dataset` feature installs deltalake
and DuckDB. Main itself stays light: drivers live only in runtimes.

Not to be confused with `debox.dispatch`, the core package that defines what a call is and
how it crosses into a runtime (see `src/debox/dispatch/README.md`). This module is one of
its executors: `RuntimeExecutor` takes every `runs_in="runtime"` call from main's
Dispatcher, picks or builds a runtime, starts a worker process in it
(`python -m debox.worker`) and sends the call's ticket over the channel. Tests use the
inline executor from `debox.dispatch` instead.

```sh
uv run debox runtimes list                         # status, features, size, last used
uv run debox runtimes plugins                      # what a runtime can install
uv run debox runtimes doctor                       # each finding with the command that fixes it
uv run debox runtimes gc                           # expired, unused and orphaned runtimes
```

## Operations

| Operation | What it does |
|---|---|
| `list`, `show` | The runtimes: definition, installed versions, unpinned packages, recent runs. |
| `create`, `install` | Make a runtime by hand, or add features, kits or libraries to one (or set its expiry). |
| `plugins` | The plugins and kits a runtime can install, with their features. |
| `explain` | What a call would do, without running it: its runtime, installs and grants. |
| `check` | A runtime's self-test: its drivers import and its versions match main's. |
| `reset`, `remove` | Rebuild a runtime from its `runtime.toml`, or move it to the trash. |
| `fetch`, `gc` | Fill the package store ahead of time; remove expired, unused and orphaned runtimes and unused wheels. |
| `doctor` | What is wrong with the runtimes and the package store. |

Run `uv run debox runtimes OPERATION --help` for each operation's params.

## Where things are

| File | What it does |
|---|---|
| `executor.py` | `RuntimeExecutor`: runs every `runs_in="runtime"` call in a runtime. |
| `select.py`, `ensure.py`, `locks.py` | Choosing a runtime for a call, making it ready, and never changing one while it runs. |
| `process.py` | One worker process, seen from main. |
| `catalog.py` | `catalogs/runtimes.sqlite`: one row per runtime. |
| `plugins.py` | The processor catalog: what a runtime can install. |
| `handlers.py`, `maintenance.py`, `explain.py`, `doctor.py` | The operations above. |
| `configs.py`, `common.py` | The module's config and shared helpers. |
