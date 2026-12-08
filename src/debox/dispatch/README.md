# dispatch: how every call runs

`debox.dispatch` is one of the three core packages (with `debox.core` and `debox.contracts`).
Every module and plugin imports it to define its operations, and every call goes through
it: the CLI, notebooks, scripts and sessions all reach a handler through the `Dispatcher`.
It holds no state of its own and has no operations; a tenant's runs are kept by the `runs`
module.

Not to be confused with `debox.runtimes`, the managing module that builds the environments a
call can run in (see `src/debox/runtimes/README.md`). `dispatch` defines what a call is and
how it crosses into a runtime; `runtimes` provides real runtimes for it.

```python
from debox.dispatch import Handler, HandlerError, ModuleSpec


class Show(Handler):
    name = "notes.show"
    params_cls = ShowParams  # keyword-only, typed (debox.core.params)
    safety_tier = "S0"
    module = "notes"
    runs_in = "main"  # or "runtime" for anything that touches a driver

    def on_handle(self, params): ...


MODULE = ModuleSpec("notes", NotesConfig, (Show,))
```

## What is in it

| File | What it does |
|---|---|
| `handler.py` | The `Handler` base class and its lifecycle (`on_init`, `on_handle`, `on_shutdown`). |
| `module.py` | `ModuleSpec`: what every module exports as `MODULE`. |
| `dispatcher.py` | The `Dispatcher`: the single entry point that runs handlers for one tenant, checks params and tiers, and records runs. |
| `planner.py` | What main works out before a call runs in a runtime: `ask` (answers from other modules), `defer` (changes applied after the run), `child` (planned child calls). |
| `grants.py` | What a ticket allows inside a runtime, and the run history a runtime sends back. |
| `apply.py` | What main does with a runtime's result: applies deferred changes and records child runs. |
| `executor.py` | The `Executor` interface for `runs_in="runtime"` operations. |
| `calls.py` | Main's side of a runtime call, shared by every executor. |
| `inline.py` | The inline executor: the whole ticket path in this process. Tests use it through `debox.testing.inline_session`. |
| `ticketrun.py` | Running one ticket the way a runtime does. |
| `channel.py`, `wire.py`, `values.py` | What crosses between main and a worker: frames, JSON values and folder grants, and Arrow IPC files for table values. |
| `fetch.py` | The fetch verbs every reading module shares (`fetch_one`, `fetch_many`, `fetch_all`, `cursor`, `fetch_all(to=)`), and their level hooks. |
| `files.py` | How every processor names the files it reads and writes. |
| `connectors.py` | Which module owns a connector platform, and `<module>.connector_schema`. |
| `explain.py` | The report of what a call would do, planned without running it. |

## Rules

- A module or plugin imports only itself, `debox.core.*`, `debox.dispatch` and
  `debox.contracts` (AGENTS.md, "Import boundary"; checked by `scripts/architecture.py`).
- Only unit tests drive a handler or these internals directly; everything else dispatches.
- A change here is a core change: it selects every unit test and every plugin's tests
  (`scripts/affected_tests.py`).
