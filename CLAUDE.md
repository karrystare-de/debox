# debox

Design docs are in `docs/proposal/` (start at `docs/proposal/design-proposal.md`); implementation plans are in `docs/plans/`. Setup and layout are in `README.md`.

## Rules

- **Every call goes through a handler and the Dispatcher.** This covers CLI commands, library
  calls from notebooks or scripts (`debox.run`, `debox.session`) and anything else that runs an
  operation. The only exception is unit tests, which may drive a handler directly. This lets the
  Dispatcher see and manage what is active, and makes lifecycle management automatic.
- **Handlers have a proper lifecycle.** Subclass `debox.runtime.Handler`, give it a stable
  `name` (`<area>.<operation>`), and implement the hooks:
  - `on_init(context)`: validate settings and drivers, open long-lived resources. Raise
    `HandlerError` with `INVALID_INPUT` or `UNSUPPORTED` to refuse before any work runs.
  - `on_handle(request)`: do the work and return an `Outcome` (status, metrics, warnings,
    errors, artifacts, plus an operation-specific `report`). Raise `HandlerError` for expected
    failures.
  - `on_shutdown()`: release resources. It must tolerate a partial init, because it also runs
    when `on_init` fails.
  Never call the hooks yourself. `init`, `handle` and `shutdown` enforce the state machine
  (created, initializing, ready, busy, stopping, stopped, failed).
- Register handlers in `debox.handlers.build_dispatcher` (or a `register(dispatcher)` function
  that it calls). Add a CLI subcommand that maps arguments to an operation name and params.
- **Databases sit behind `debox.modules.database.DatabaseAdapter`.** Handlers are engine-neutral
  (`db.<operation>`, engine chosen by the `platform` param) and receive adapters by
  constructor injection from `build_dispatcher(adapters=...)`. Never import a driver or an
  engine package from a handler; put engine code in the adapter and its capability
  components. Tests inject fake adapters.
- **Layout:** each kind of source is a module under `src/debox/modules/` (`database` today).
  Database engines live in `src/debox/modules/database/types/<platform>/`.
- Error messages in `HandlerError` and results must be safe to persist: no credentials,
  connection strings or bind values. Unexpected exceptions are reported by type name only.
- **Git holds fresh source only.** Code, tests, synthetic fixtures, docs and pristine templates. Never
  commit state that `debox init` or use creates (profiles, registries, queries, recipes, mappings,
  workspaces, datasets, snapshots, asset records, logs, backups). It lives in `DEBOX_HOME` and is
  protected by `debox backup`. Tools must not write into the source tree at runtime.
- Machine-readable outputs follow the versioned contracts in `debox.contracts`. Readers ignore
  unknown fields and reject other schema versions.

## Checks

```sh
uv sync
uv run ruff check . && uv run ruff format --check .
uv run pytest -m "not integration"
```

The repository uses the SHA-256 Git object format. `actions/checkout` cannot fetch it, so
workflows check out with plain git (see `.github/workflows/ci.yml`).
