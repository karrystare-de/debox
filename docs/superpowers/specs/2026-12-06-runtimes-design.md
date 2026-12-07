# debox runtimes: plugins, execution environments and one-way tickets

Status: approved by the owner, 2026-12-07. It changes the foundation design
(`2026-12-06-foundation-design.md`) from Phase 4 on. Read it with
`2026-12-06-plugins-design.md` (the processors and how data moves) and
`2026-12-07-projects-design.md` (projects as a Makefile). Decisions marked *(owner)* were made
by the owner, and those marked *(call)* were made without them.

## Intent

debox has many expansion points: database engines, the lake, APIs, SFTP, mail, the pipeline,
the toolkit. Each needs its own drivers. With one environment, every driver would have to be
installed in it, and that is hard to manage: big installs, version clashes, and a broken
driver breaking everything.

So debox splits **managing** from **executing** *(owner)*:
- **Main** stays light. It runs the CLI, the notebook, the catalogs and the managing modules,
  and it never imports a driver.
- **Runtimes** are separate environments that execute operations. A **runtime manager** picks
  or builds the right runtime for each call, and gives it exactly what that call needs, once.

It works like a homemade Docker *(owner)*: a runtime is a throwaway environment built from a
definition, and it can be reset (deleted and rebuilt) at any time.

## Words used here

- **Main:** the debox environment the owner runs (`run.sh` / `run.bat`, the CLI, the main
  notebook's kernel).
- **Plugin:** a package that adds one module (db, dataset, query, pipeline, ...). Its light
  part is importable in main; its drivers come as extras that only runtimes install.
- **Kit:** a toolkit item (a tool or a utility) with an importable interface. Plugins and kits
  are the only two kinds of processor *(owner)*.
- **Feature:** what a runtime installs: a plugin plus extras (`db[oracle]`, `dataset`,
  `transfer[sftp]`), or a kit (`toolkit[fixedwidth]`).
- **Runtime:** an execution environment. It is a storage scope of kind `runtime`, owned by the
  `runtimes` module, defined by its `runtime.toml`.
- **Package store:** a storage scope of kind `store` that holds the wheels runtimes install
  from.
- **Temp scope:** a storage scope of kind `temp` that holds one call's scratch files: its
  output values, the files a `download` stages, and a shortcut's buffer. Storage creates it
  and discards it.
- **Ticket:** what main hands a runtime for one call: the call, and everything it is allowed to
  see, resolved in advance. Used once.
- **Cursor:** what `fetch_many` opens. It returns the next batch of rows each time it is
  called, as a DB-API cursor does.
- **Effects:** writes a runtime asks main to make for it after the call (register an
  artifact, move a downloaded file into a user folder).

## Goals

1. **Main is light *(owner)*.** Main installs the core packages, the managing modules
   (tenants, storage, notebook, runs, artifacts, vault, runtimes), DuckDB *(owner)*, pyarrow
   *(call: main must receive Arrow tables)*, `requests` and `cryptography` *(owner: so the
   main notebook can use the kits that need nothing else)*, defusedxml *(owner: for the direct
   pipeline functions)*, keyring and, as today, the `notebook` extra. It never installs or imports a database, lake, transfer or mail driver.
2. **Every module beyond the managing ones is a plugin *(owner)*,** shaped like a toolkit item
   (the toolkit is the template). Main imports each plugin's light part: its `MODULE`, `Params`,
   `Config` classes and catalog operations. The CLI, completion, prompts, facades and the
   vault's connector-config checks keep working without any driver installed. **Kits are the
   only other kind of processor *(owner)*:** toolkit items with an importable interface and a
   config, like a module (plugins spec).
3. **A runtime manager runs every driver-bound call in a runtime *(owner)*.**
   - It works out what the call needs (features, profiles, paths, child operations).
   - It uses a runtime that already has those features.
   - If there is none, it installs them into the default runtime.
   - If that install fails, it creates a new runtime and installs them there.
4. **Two runtimes exist by default *(owner)*:** main (with the main notebook) and `default`,
   the executor that grows as calls need features.
5. **Storage is the only gate for runtimes and their packages *(owner)*.** The runtime manager
   never creates a folder, runs `uv`, downloads a package or starts a process itself. It
   dispatches storage operations: create, fetch packages, `uv add`, `uv sync`, reset, run
   checks or tests, start the worker, and create or discard a call's temp scope. Storage
   manages files and folders only, and each folder kind's interface; it never processes data
   *(owner)*.
6. **One-way, single-use tickets *(owner: approach B)*.** A runtime never opens a catalog or
   the keyring. Main resolves everything the call may use before it starts, passes it down
   once, and the runtime cannot ask for more.
7. **Runtimes and projects stay strictly apart *(owner)*.** A runtime is a managed execution
   environment that the owner never edits. A project is the owner's own space, with full
   permission inside it and no debox access. Neither can be used as the other.
8. **Pipelines run through the same flow *(owner)*.** A pipeline run is planned like any other
   call, and executes in **the pipeline's own runtime** *(owner)*, which no other call uses.
9. **A runtime can be reset at any time *(owner)*.** Nothing worth keeping lives in it: data is
   in storage and the catalogs, and its definition is its `runtime.toml`.
10. **Runtimes can also be made by hand *(owner)*.** The owner can create one and add a plugin,
    a kit or a plain library to it. Adding a plugin or a kit installs its requirements and
    marks the runtime as able to run it.
11. **A runtime can expire *(owner)*,** so debox stops using one with stale libraries instead of
    running them. The default is no expiry.

## Non-goals

- **Third-party plugins.** The plugin contract is open, but only debox's own plugins, in this
  repository, are supported now. Discovering outside packages (entry points) comes later.
- **Installing debox from a wheel or index.** debox runs from a checkout, as `run.sh` does
  today, and runtimes install debox and its plugins from that checkout.
- **Remote or containerised runtimes.** Runtimes are local folders with uv environments.
- **Mixing projects into runtimes.** Projects keep their behaviour (`storage.run`,
  `storage.notebook`, approved secrets), plus the Makefile-like interface of
  `2026-12-07-projects-design.md`. They never install from the package store.
- **A warm worker pool.** Each call starts a fresh worker process. A warm worker is a later
  option if start-up time hurts (see "Left to the builder").

## Anti-goals

- **A runtime that can reach a catalog, the keyring or another tenant** through debox, or that
  receives `DEBOX_HOME` or `DEBOX_TENANT`.
- **A ticket that is written to disk,** logged, stored in run history, or usable twice.
- **A second route:** the runtime manager touching folders, running `uv` or downloading by
  itself, or a runtime writing a catalog.
- **A runtime changed other than through `runtimes` commands** (editing its files, running `uv`
  in it), or a runtime being used as a project (or the reverse).
- **Main growing a driver** "just for one operation".
- **A plugin that behaves differently in a runtime than in its unit tests,** because it reached
  around the Dispatcher.

## Constraints

- Every rule in `AGENTS.md` still holds: every call goes through a handler and the Dispatcher,
  params and configs are typed, errors are safe to persist, and contracts are versioned.
- The protection level matches projects: it **prevents mistakes, not hostile code**. Runtimes
  run as the same OS user with a clean environment, not in a sandbox.
- Linux, macOS and Windows; Python 3.12 everywhere, so runtimes use main's interpreter *(call)*
  and never download Python.
- The QoL baseline applies to every new operation.

## Approaches considered (how a runtime gets what it needs)

- **A. The runtime calls back to main** for each secret, path or registration, and main checks
  each request. Flexible, but it needs a two-way channel, and main must keep serving while the
  runtime works.
- **B. A one-way ticket.** Main's runtime manager resolves everything through the normal gates
  before the call, and passes it down once over the worker's stdin. The runtime returns a
  result and a list of effects, which main applies through the normal gates. *Chosen by the
  owner.* Cost: everything must be known before the run. Anything else fails with
  `NOT_GRANTED`.
- **C. The runtime opens the catalogs itself,** limited by a permission list. The simplest to
  build, but the limits are enforced only by the runtime's own code, and the catalogs get
  written from many processes.

## Design

### Packages and plugins

Repository layout *(call)*:
```
src/debox/              main package `debox`: core, runtime, contracts, cli, api, session,
                        the worker, and the managing modules
plugins/<name>/         one folder per plugin, package `debox-<name>`
  pyproject.toml        base dependency: debox only. Extras: `run` (the plugin's own
                        execution dependencies, e.g. pyarrow, deltalake) and one per engine
                        (`oracle`, `postgres`, `sftp`, ...). [tool.debox] metadata:
                        title, summary, module, features (extra -> one-line help), tags
  README.md             generated top part plus hand-written notes, as in the toolkit
  src/debox_<name>/     MODULE, params, configs, handlers, cli, facade;
                        drivers only in types/<engine>/, imported lazily
  tests/                the plugin's unit tests, never shipped
```
- **Packaging.** The root `pyproject.toml` makes the repository a uv workspace. Main depends on
  every first-party plugin **without extras**, so their light parts are importable in main.
  `debox/modules.py` lists their `MODULE`s next to the managing modules.
- **The managing modules stay in `src/debox/`:** tenants, storage, notebook, runs, artifacts,
  vault and runtimes.
- **These become plugins:** db (with the oracle, postgres and sqlite engines), dataset, query,
  httpapi, transfer, mail, files, toolkit, backup, lookups and pipeline. They are built in the
  later phases, as plugins from the start.
- **Import boundary.**
  - A plugin imports only itself, `debox.core.*`, `debox.runtime` and `debox.contracts`.
  - Drivers are imported only in a plugin's `types/<engine>/`.
  - The main package imports no driver except keyring (vault) and duckdb.
  - `debox.cli`, `debox.api`, `debox.session` and `debox.modules` may import a plugin's
    `MODULE`, `cli` and `facade`, as they do for modules today.
- **The plugin catalog.** `runtimes.plugins` lists every plugin with its features, from
  `[tool.debox]` and the plugin's `MODULE` *(owner: "a catalog interface to select which
  package to install")*.

### What runs where

- **Every handler declares `runs_in: Literal["main", "runtime"]`,** default `"main"` *(call)*.
  - An operation runs in main only if it needs nothing beyond main's own dependencies.
    Examples: catalog operations like `query.save`, `dataset.annotate` and `dataset.contract`.
  - Everything that touches a driver, a Delta table or a remote system runs in a runtime.
    Examples: `db.fetch_*`, `dataset.write`/`fetch_*`/`check`, `httpapi.fetch_*`,
    `files.fetch_*`, every `download`, and `pipeline.run`. The plugins spec lists them all,
    and sets the verbs every plugin uses.
- **Routing.** The Dispatcher in main parses the params, runs the preflight checks and records
  the run as today. Then, for a `runtime` operation, it hands the request to an injected
  `Executor` instead of calling `on_handle`. The `runtimes` module provides the executor
  through its `ModuleSpec`, the same way `runs` provides the `RunStore`. The core packages
  never import a module.
- **The main notebook.** It runs in main. `s.db.fetch_all(...)` in a notebook takes the same
  route as the CLI, and the table comes back to the notebook as Arrow.

### Planning a call: features and the ticket

Before a runtime operation runs, main **plans** it. Planning runs in main, uses only the
plugin's light part, and goes through the normal gates.

- **The `plan(params, planner)` hook.** Each runtime handler may implement it *(call)*. The
  planner offers:
  - `planner.feature("db[oracle]")`: a feature the call needs;
  - `planner.profile(name)`: runs `vault.resolve` and `vault.secret` now, adds the profile's
    engine feature (from the plugin's `connector_configs`), and keeps both answers;
  - `planner.ask(operation, **params)`: runs a main-side read now, as the plugin's module (so
    owner checks still apply), and keeps the answer. Examples: `storage.path(lake, table,
    write=True)` as dataset, or `dataset.contract_rules(table)`. It runs the operation while
    planning, in a dry run and explain too, so it takes read-only (S0) operations only; a
    write is planned with `defer`. The answer is a JSON value: it crosses to the runtime as
    JSON;
  - `planner.child(operation, **params)`: the call may run this runtime operation inside the
    runtime. It plans that operation too, recursively. Example: `db.fetch_all(to=...)` plans
    `dataset.write`;
  - `planner.defer(operation, allocate=(), path_under=None, **params)`: the call may ask main
    to run this main-side write after it finishes. `allocate` names params of the deferred
    operation that main fills now, each with a new id, for ids the runtime needs back (an
    artifact id, for example). `defer` returns them, in a dry run too (where nothing is
    recorded). The runtime leaves those params out: its stand-in answers with main's ids, and
    main applies the write with them, replacing any value the runtime passed. Each `defer`
    grants one write (see "Child calls inside a runtime").
- **Defaults without a hook.** A field whose metadata has `complete="profile"` is planned with
  `planner.profile` automatically, and the plugin's base `run` feature is always added. A
  `dry_run=True` call is planned with no write answers and no deferred writes, so it cannot
  write by construction.
- **Explain mode.** `Planner.for_explain` plans like a dry run: a write ask is refused, no
  grant is deferred, and no secret is fetched. `profile` still resolves the profile.
- **Planner errors.** Each one has a hint that says how to fix it:
  - `NOT_EXECUTOR`: a module other than the executor's called `dispatch_for`;
  - `EXECUTOR_EXISTS`: a second module tried to provide the executor;
  - `NOT_A_RUNTIME_OPERATION`: `child` was given an operation that runs in main;
  - `PLAN_WRITE_IN_DRY_RUN`: `ask` was given `write=True` in a dry run or explain;
  - `ASK_NOT_READ_ONLY`: `ask` was given an operation whose safety tier is not S0. The hint
    says to plan it with `defer`. (`profile` fetches `vault.secret` itself, whatever its
    tier.);
  - `NOT_JSON`: an `ask` answer holds a value JSON cannot carry. The message names its type,
    never the value;
  - `PROFILE_PLATFORM_UNOWNED`: the profile's platform is not in any plugin's
    `connector_configs`. It is raised before the secret is fetched;
  - `PLAN_CYCLE`: `child` calls loop back to an operation already being planned;
  - `NOT_A_MAIN_OPERATION`: `ask` or `defer` was given an operation that runs in a runtime
    (a runtime could never be granted it: use `child`);
  - `PATH_UNDER_NOT_SUPPORTED`: `defer` was given `path_under=` for an operation other than
    `storage.write_file`, the only one a folder grant can match;
  - `INVALID_ALLOCATE`: `defer(allocate=...)` named a param the deferred operation does not
    have (the hint suggests a close name and lists its params), or one the call also gives;
  - `STAGE_WITHOUT_TEMP`: `planner.stage` was called on a call that has no temp scope;
  - `NO_EXECUTOR`: `planner.stage` was called and no module provides an executor, so there is
    no temp scope to stage into. A runtime operation dispatched with no executor fails with
    it too;
  - `NEEDS_DATASET`: `planner.fetch_targets` was given `to=` and no `dataset.write` is registered;
  - `INVALID_PARAMS`: `defer` was given a `path_under`, or `planner.download_targets` a
    `to_dir`, that no folder grant can match (`..`, a backslash, a drive or a leading `/`), or
    `download_targets` an unknown `{placeholder}`;
  - `INVALID_NAME`: a folder name in `path_under` or `to_dir` that `safe_name` would change
    (characters Windows forbids, a dot or a space at the end). Folder names are never
    rewritten silently;
  - `SCOPE_NOT_FOUND`: `planner.download_targets` was given a `to_scope` that does not exist
    (the hint adds `debox storage create`).
  The same child planned twice by siblings is fine. A profile planned twice is fetched once.
- **The ticket** (`debox.contracts.Ticket`, schema version 1) holds:
  - `ticket_id` (a ULID);
  - the debox version and the plugin versions main runs;
  - the tenant name and environment (no paths to the tenant's catalogs);
  - the run id, the operation and its full params, binds included (the ticket is never
    stored). A top-level call's internal fields are left out: only a calling module can set
    them;
  - `caller`: the module that called the operation in main, or none for a top-level call.
    The runtime parses the params with it, as main did, and the handler sees it as
    `request.caller`;
  - `features`;
  - `answers`: (module, operation, params) → the report main got, with secrets included;
  - `children`: the runtime operations allowed, with their params;
  - `deferred`: the main-side writes allowed, with their params and allocated ids;
  - `temp`: the path of the call's temp scope, which storage created for this ticket;
  - `value_in`: the path of an input value file, if the call has a value. It must name a
    file inside `temp` (`VALUE_NOT_IN_TEMP`);
  - `planned_at`: when main planned the call, ISO 8601 with main's own UTC offset (never
    converted to UTC). Every request in the runtime carries it with the plan's run id
    (`request.planned`), so the runtime fills `{run_id}`, `{date}` and `{time}` with main's
    values (`planned_dir`, `planned_name`), even after midnight or in another time zone.

### Choosing a runtime

`runtimes.select(features)` is internal, part of the executor *(owner's order; call on the
details)*. A pipeline run skips it and uses its pipeline's own runtime (see "Pipelines").
For every other call:
1. **Use a runtime that has every feature already.** It must be ready, not expired, and match
   main's debox version. Runtimes made by hand count like any other *(call)*; pipeline
   runtimes never do. Prefer `default`, then the one with the fewest extra features, then the
   most recently used.
2. **Otherwise, add the missing features to `default`** (`storage.env_add`).
3. **If uv cannot resolve them together** (`ENV_CONFLICT`), create a runtime named
   `auto-<8 hex of the sorted features>` with exactly these features, and use it.
4. **If the packages cannot be found** (offline, missing from the store), fail with
   `PACKAGES_UNAVAILABLE`. A new runtime would not help. The hint names `debox runtimes fetch`
   and the proxy and index variables uv reads.

More rules:
- **`default` is created on the first runtime call,** with nothing but debox *(call)*.
- **A runtime is never changed while a call runs in it.** A change waits for running calls to
  end, then fails with `RUNTIME_BUSY` after `RuntimesConfig.busy_wait_s`. On Windows, a
  driver library in use cannot be replaced.
- **A version mismatch means a rebuild.** A runtime whose debox or plugin versions differ from
  main's is synced before use (`RUNTIME_STALE` is handled, not shown, unless the sync fails).
- **First installs say what they do.** Progress goes to stderr, for example
  `runtime default: installing db[oracle] (first use)`. The result reports `runtime` and
  `installed`.

### Storage: runtime scopes, the package store, temp scopes and environment operations

Storage gets two new sealed scope kinds, **`runtime`** and **`store`**, owned by `runtimes`
*(call on the names)*.
- **Layout.** The module scope is `runtimes/`. Runtimes are `runtimes/<name>`, and the
  tenant's one store is `runtimes/store`.
- **Who creates them.** Only the `runtimes` module, through `storage.create`. A top-level
  `storage.create --kind runtime` is refused with `KIND_RESERVED` and the hint
  `debox runtimes create NAME`.
- **Who writes in them.** Only storage's own environment operations, never the owner through
  `storage.path(write=True)` (`ENV_MANAGED`), and never the owner directly. Users can `show`
  and `list` them. Only `runtimes.remove` (through `storage.trash` as owner) deletes one.
- **Strict separation from projects *(owner)*.** Environment operations refuse a `project`
  (`NOT_A_RUNTIME`), and `storage.run`, `storage.notebook` and `storage.approve_secrets`
  refuse a `runtime` (`NOT_A_PROJECT`).

A runtime scope holds:
- `runtime.toml`, its definition:
  - `features`: the plugins and kits it can run (`db[oracle]`, `toolkit[fixedwidth]`);
  - `packages`: plain libraries added by hand (`requests`). They mark nothing as runnable;
  - `expires_after_days` (none by default) and when it was last built;
  - Python `3.12`, and the debox source it was built from;
- a generated `pyproject.toml` (`package = false`) and `uv.lock`. It locks for this system
  only (`[tool.uv] environments`: main's `sys_platform`, `platform_machine` and
  `implementation_name`), because the store holds only this system's wheels: a package only
  another system needs (`tzdata ; sys_platform == 'win32'` on Linux) is never fetched;
- `.venv/`.

`runtime.toml` is the whole definition: reset deletes everything else and rebuilds from it.

The store holds:
- a flat `wheels/` folder that uv reads as `--find-links`, with each wheel checked against its
  hash;
- `store.toml`, listing which runtime uses which wheel (for gc);
- `.uv-cache/`, the uv cache, so no tenant installs from another tenant's cache.

#### Temp scopes *(owner)*

Storage gets a third new kind, **`temp`**: a scope that holds one call's buffers and is thrown
away after it.
- **What uses one.** Every runtime call gets one, and an open cursor keeps it. The worker
  writes the call's output values there as Arrow IPC files. A `download` stages its files
  there before storage moves them into place. A shortcut (`transfer.fetch_all` on a remote
  CSV) buffers the whole download there, then reads it with `files.fetch_*`.
- **Where.** `tenants/<t>/temp/scopes/<id>/` (0700), on the same disk as `files/` (the trash
  already needs that), so storage moves a staged file into a user scope with `os.replace`. It
  is a row in `scopes` with kind `temp`, the module it was made for, and the session that made
  it *(call)*.
- **Who.** Only storage creates or deletes one, through hidden, child-only operations (a
  top-level call gets `CHILD_ONLY`). They are S0 (a fetch still runs on an archived tenant) and
  not recorded in run history (they are part of the call that needs them):
  - `storage.temp_create(purpose, session)`: dispatched by the executor (as `runtimes`) for
    each ticket, with its Dispatcher's `session_id`. The scope is named by its id;
  - `storage.temp_discard(scope)`: only by the module it was made for (`SCOPE_OWNED`
    otherwise), in the session that made it; a scope that is gone already is no error;
  - `storage.temp_sweep(session, closing=False)`: dispatched by the session for itself
    (`Dispatcher.session_call`, caller `session`); a module gets `SESSION_ONLY`, and no
    module may be named `session` (`MODULE_NAME_RESERVED`).

  A session makes, discards and sweeps its own temp scopes only: a `session` that is not the
  Dispatcher's `session_id`, or another session's scope, is refused with `SESSION_MISMATCH`.
  So no session holds another one's lock or removes its scopes while it is open.

  A top-level `storage.create --kind temp` is refused with `KIND_RESERVED`. The worker writes
  inside its own temp scope only; in main, `storage.copy_in` into it is allowed for the module
  it was made for (`planner.stage`). The owner can `list` and `show` temp scopes, to look while
  a call runs, and nothing more (`TEMP_MANAGED`).
- **When it goes *(owner)*.**
  - Storage discards it when the fetch is done: the value is released, the cursor is closed,
    or the call failed.
  - Every debox session (a notebook, a script, a CLI command) sweeps when it opens and when it
    closes. It discards its own leftovers, and those of sessions that are gone.
  - A session counts as gone when it no longer holds its lock file
    (`temp/sessions/<id>.lock`). So a second notebook that is still open keeps its temp scopes
    *(call)*. The first temp operation of a session takes its lock, and storage holds it until
    it shuts down with the session; the OS drops it when the process dies.
  - A value released while a call runs (the GC can free it anywhere) is discarded at the
    executor's next step, never in the middle of a call. A session dropped without `close()`
    leaves its temp scopes to the next session's sweep.
  - The sweep also removes what no row owns: a folder in `temp/scopes/` without a row (a row
    is written before its folder and deleted after it) and the `temp/inline/` folder of
    earlier versions. A link there is removed as a link, never followed.
- **Windows.** A value file that is still memory-mapped can't be deleted. A failed discard
  keeps the folder and the row (marked `discard_failed`, with the problem) for the next
  sweep. `temp_discard` warns `TEMP_BUSY` (a file in it is open), `TEMP_ACCESS_DENIED` (debox
  may not delete a file in it), `TEMP_BAD_NAME` (a row named the way debox never names one:
  nothing is deleted for it) or `TEMP_DISCARD_FAILED` (anything else); the call gets a
  `TEMP_NOT_REMOVED` warning with storage's fix. A session's own sweeps say nothing about what
  stays (a debug log on `debox.session` has it, and a sweep that fails leaves the session
  working): `debox doctor` (`storage.doctor`, which exits 5 when it finds anything) lists each
  one with the fix for its problem (for a busy file: close the session that holds it; the
  next debox command sweeps it).
- **What it is not.** Never an artifact, never backed up, never a project. Its contents take
  the classification of the call that made it, so a shortcut's `files.fetch_*` keeps the
  source's classification.

#### Environment operations

New storage operations for runtimes. All are hidden, all are callable only with
`caller == "runtimes"` (`SCOPE_OWNED` otherwise), and all are recorded in run history. One
exception: storage itself may call `env_fetch`, as the child run its own `env_add`,
`env_remove`, `env_sync`, `env_reset` and `env_test` make to fetch what they need.

| Operation | What it does |
|---|---|
| `storage.env_fetch(store, features, packages=(), runtime=None, refresh=False)` | **The only operation that downloads packages for runtimes.** It resolves the features against the pins (see "Pins") with `uv pip compile --generate-hashes`, and downloads the wheels into the store. It resolves from the store first, so a store that holds everything needs no network; `refresh=True` asks the index first, for newer releases of packages without an exact `==` version (`env_reset` sets it, and so does `env_add` when it adds such a package). That includes the build backend's wheels (hatchling, and `editables`, which hatchling's editable builds ask for), which offline editable installs need. It ports `debox_kit/runtimes.py`'s wheel fetch. It does not import the toolkit. With `runtime`, `store.toml` lists that runtime as a user of what it fetched. Operations still reach their own external systems (a database, an API, an SFTP server) from a runtime: that is what they are for. |
| `storage.env_add(scope, features=(), packages=(), expires_after_days=None)` / `env_remove(scope, features=(), packages=())` | `uv add` / `uv remove` offline (`--no-index --find-links <store>/wheels`). It fetches what's missing first through `env_fetch`, as a child call. A plugin is one requirement with all its extras, as uv merges them; removing some of its extras rewrites the project and syncs, and so does removing anything from a stale runtime (see "Stale runtimes"), since `uv remove` would keep the old checkout's project. `env_add` with nothing new builds a runtime whose venv is gone (a reset that failed mid-sync). `expires_after_days` sets the expiry (1 or more days), `0` clears it and `None` (the default) keeps it; a negative one is `INVALID_PARAMS`. A package is a plain requirement: a path, a URL or an option (a token starting with `-`) is `INVALID_PARAMS`. |
| `storage.env_sync(scope)` | `uv sync` offline from the store. |
| `storage.env_reset(scope, dry_run=False)` | Checks `runtime.toml` and fetches what it needs first, then deletes `.venv`, `pyproject.toml` and `uv.lock` and rebuilds from `runtime.toml`. A failed check or fetch deletes nothing. A file it can't delete leaves the runtime half-deleted until a reset succeeds: a busy one (`RESOURCE_BUSY`) says to close the session or notebook kernel using the runtime, then reset it again; anything else is `RESET_FAILED`. |
| `storage.env_check(scope)` | The worker's self-test in that runtime. Every installed feature's drivers import, and the versions match main. It reports what is stale (see "Stale runtimes") with a `RUNTIME_STALE` warning. A Python whose path is too long to start is `PATH_TOO_LONG`. |
| `storage.env_status(scope)` | What `runtimes show` reads, from the runtime's files alone (no process starts): `runtime.toml`'s definition, whether the venv is built, what makes it stale (`envdef.drift`), the versions its `uv.lock` installs (without the runtime's own project), `not_pinned`: the packages added by hand that the generated project's `constraint-dependencies` (the workspace lock's pins) don't name and that name no one exact version (`requests==2.32.3` is pinned), and `pin_now`: each of those as the exact spec of the version installed now, extras and marker kept (`envdef.pin_at`), which `runtimes doctor` offers as its fix. A lock it can't read warns `LOCK_UNREADABLE` (the hint names `debox runtimes reset NAME`). |
| `storage.env_test(scope, plugin)` | Runs that plugin's tests from the checkout inside the runtime (`pytest -m "not integration"`), with the lock's pytest in a `uv run --with` overlay, so pytest is never installed in the runtime. A stale runtime is refused (`RUNTIME_STALE`, the hint names `debox runtimes reset NAME`). When the store lacks pytest and it can't be fetched, the hint says to run the tests once while online, which fetches it. On a failure, `TESTS_FAILED` says where pytest's output is: above, in a terminal; otherwise (a notebook) its redacted end is kept in the tenant's `temp/envs/` and named in the hint. |
| `storage.env_gc_store(dry_run=False, gone=(), keep_days=30)` | Deletes the store's wheels that no runtime that exists uses (`store.toml`'s users are read against the runtime scopes there are), and wheel files `store.toml` does not record (a fetch that died), once they were fetched `keep_days` or more days ago (`runtimes gc` passes `keep_unused_days`). The age counts from `store.toml`'s `fetched_at`, the last fetch that needed the wheel; a file it does not record counts from the file's time; a record with no time (written before it was kept) counts as fetched now, and a real run records now for it. The report lists what goes (`wheels`: size, `age_days`, reason) and what stays (`kept`, with why); `gone`, for a dry run only, counts runtime scopes as removed already (what `runtimes gc --dry-run` would remove first). A wheel that can't be deleted keeps its record (`WHEEL_NOT_REMOVED`). `runtimes gc` calls it. |
| `storage.env_spawn(scope, argv, temp)` | Starts the runtime's Python, isolated (`-I`: nothing in the temp folder shadows the venv's modules), with a clean environment, and returns its handle as the in-process value. `temp` is the call's temp scope, made for the runtimes module in this session; if its folder is gone the call fails with `TEMP_SCOPE_GONE` (run it again), not as a broken runtime. |

- **Stale runtimes.** A runtime is stale when it was built from another checkout (`source` in
  `runtime.toml`) or when one of its plugins' `pyproject.toml` has another SHA-256 than
  `plugin_hashes` records (its dependencies may have changed). `envdef.drift` is the one
  check: `env_check` reports it (with the debox and plugin versions the self-test finds),
  `env_remove` rebuilds a stale runtime instead of changing it in place, and `env_test`
  refuses one.
- **store.toml's users.** After an install, storage records the wheels the runtime's lock
  installs as used by it, under the store's lock. When another process holds the store, the
  install still succeeds with a `STORE_USERS_STALE` warning: the fetch already listed the
  runtime as a user of what it needed, and the next env operation on it records the rest.
  `storage.trash` of a runtime (its owner's `runtimes remove`) drops it from every wheel's
  users and deletes its `env_test` logs (Task 16a, below).
- **uv reads no config file.** Every uv run storage makes sets `UV_NO_CONFIG=1`: a user's
  `uv.toml` (prereleases, `resolution = "lowest"`, `exclude-newer`, an index) would move a
  runtime away from the lock. A project's own `[tool.uv]` still applies (checked with uv
  0.13: `package = false`, `environments`, constraints and sources in the runtime's project,
  the workspace's sources and conflicts in `uv export --frozen`).
- **Where debox comes from.** Runtimes install `debox` and its plugins from the checkout main
  runs from, as editable path installs *(call)*. Code changes reach runtimes without a
  rebuild. A change to a plugin's dependencies (its `pyproject.toml` hash) triggers a sync. A
  runtime installs `debox` without main's own extras. A kit's script is loaded from the
  checkout too, so `toolkit[<kit>]` installs only the kit's dependencies.
- **Pins *(owner: A)*.** Runtimes install exactly the versions in the repository's `uv.lock`,
  which CI tests. The workspace lock covers every plugin extra and every kit's dependencies
  (plugins spec, "Kits").
  - Extras that can't be installed together are declared in `[tool.uv] conflicts`. CI then
    installs them in groups instead of `--all-extras`, and those groups are the only reason
    an `auto-*` runtime is ever created.
  - The package store can always be refilled identically, offline machines included.
  - When debox and a plugin both pin a version, the pin applies where either applies
    (`(m1) or (m2)`; no marker at all when one has none).
  - A plain library added by hand (`--package`) is not in the lock. It is resolved within the
    lock's versions where they overlap, and `runtimes show` marks it "not pinned".
- **Network settings.** uv reads the proxy and index variables already in `ENV_ALLOW`
  (`HTTPS_PROXY`, `UV_INDEX_URL`, `SSL_CERT_FILE`, ...) from main's environment *(call)*. An
  employer tenant sets them in the shell or script that starts debox for that tenant. No new
  setting is stored. Their values never reach an error, a report or run history: uv's output
  is redacted first, including the URL of a `name=URL` index entry (`UV_INDEX`), where a
  token may sit in the path. `NO_PROXY` names hosts and is not redacted.

### The worker: running one ticket

`python -m debox.worker` is part of the main package, so every runtime has it.
- **Start.** `storage.env_spawn` starts it with a clean environment: the `ENV_ALLOW` system
  variables, `TEMP`/`TMP`/`TMPDIR` set to the ticket's temp scope, and no `DEBOX_*`.
- **The channel** (`debox.runtime.channel`). Main and the worker exchange length-prefixed
  frames on the worker's stdin and stdout: `DBX`, one kind byte (`T` ticket, `Q` request, `B`
  batch, `R` result), the payload's length (4 bytes, big-endian, at most 64 MiB), then the
  contract's JSON. A larger payload is refused both ways, when it is written and when it is
  read (`FRAME_TOO_LARGE`). The worker checks its result before it sends it: one over the
  limit goes back as a failed result carrying `FRAME_TOO_LARGE`, without its report, value
  and child runs, and with its effects unless even they are over the limit (the error then
  says they were dropped). Bytes that are not a frame are `CHANNEL_CORRUPT`. Values never travel in frames: they are Arrow IPC files in the temp scope
  (`debox.runtime.values`). Main's end is `WorkerChannel(process)`: `send_ticket`, `request`
  and `receive`.
- **Keeping the protocol channel clean.** First, it takes its own copies of stdin and stdout
  for the channel. Then it points file descriptor 0 at the null device, and descriptor 1 (and
  `sys.stdout`) at stderr, so a driver, a plugin or a process it starts that prints or reads
  cannot touch the channel. That output reaches the owner: main copies the worker's stderr to
  its own (a terminal, or a notebook cell's output).
- **Reading the ticket.** It reads exactly one ticket frame and closes stdin, unless the call
  opens a cursor, which reads its requests there (see "Cursors"). It checks the schema version
  (`TICKET_VERSION`), then that it has main's debox version and every plugin version the
  ticket names (`RUNTIME_STALE`). A plugin the ticket names that is not installed here at
  all is left to the next step, which says `PLUGIN_NOT_INSTALLED`: installing it is the fix,
  not a rebuild.
- **Its Dispatcher.** It builds a Dispatcher for the ticket's tenant name with:
  - the modules the ticket names: its operation, children, answers and deferred writes. A
    managing module comes from `debox.modules`; a plugin `<name>` is imported as
    `debox_<name>` and its `MODULE` read. A module that is neither is `PLUGIN_NOT_INSTALLED`
    (the hint names `debox runtimes install`); a plugin that fails to import, or whose
    `MODULE` is not its spec, is `PLUGIN_BROKEN`;
  - **ticket-backed stand-ins** for every main-side operation (see the next section);
  - a buffering `RunStore` whose records go back in the result.
- **Running.** It dispatches the ticket's operation with its params and the input value. It
  writes output values as Arrow IPC files in the ticket's temp scope (`VALUE_NOT_ARROW` for
  anything else, `VALUE_NOT_WRITTEN` when the folder is gone or full; the call fails, its
  effects still go back), and the result envelope to the saved stdout. Then it exits 0,
  unless the call opened a cursor (see "Cursors").
- **A refused ticket still gets a result.** A wrong version, a missing plugin or any other
  refusal comes back as a failed result for that ticket, so main learns why. Only a stream
  that never carries a whole ticket ends without one: exit 2, the reason on stderr, and
  `RUNTIME_CRASHED` in main.
- **`--self-test`** imports debox, every installed plugin (a `debox-<name>` distribution that
  needs debox) and the packages they need that are installed here, and prints a JSON object
  (`debox`, `python`, `packages`: name to version, `failed`: name to the error's type). The
  JSON goes to the saved stdout, as a call's result does: what an import prints goes to
  stderr. It exits 1 if anything fails to import. `storage.env_check` runs it.

### Child calls inside a runtime

Plugin code is unchanged: it calls `context.dispatch(...)` as it does in main. Inside a
runtime, the worker's Dispatcher handles each child call one of three ways:
1. **A runtime operation listed in `children`:** it runs in the runtime. Examples:
   `dataset.write` called by `db.fetch_all(to=...)`, and a shortcut's `download` and
   `files.fetch_*`.
2. **A main-side read listed in `answers`:** it gets the stored report. Examples:
   `vault.resolve`, `vault.secret`, `storage.path` and `dataset.contract_rules`.
3. **A main-side write listed in `deferred`:** it is recorded as an effect and returns at once
   with `{"deferred": true}` plus the allocated id. Examples: `artifacts.register`, and
   `storage.write_file` for a file a `download` staged in the temp scope.

Anything else is refused with `NOT_GRANTED`. The hint names the operation, and says which
plugin's `plan()` must declare it. Matching is exact on (module, operation, params), with one
exception: a deferred write may grant a folder (`path_under=`) instead of one path. Then an
operation whose file names are only known at run time (downloads, attachments) can write any
file under that folder.

How matching works:
- Calls are compared as `call_of(caller, operation, parsed params)`, so a param left out at
  run time matches its default in the plan.
- A folder grant matches only `storage.write_file`. Its `path` must name a file inside the
  folder: relative, no `..`, no drive. A path with a backslash never matches: Windows reads it
  as a separator, but POSIX storage writes it into one file name beside the folder. A
  `staged` or `from_file` must be a file staged inside the ticket's own temp scope. Every
  other param must match the plan. A folder grant's one write per file counts names that differ
  only in case once on Windows and macOS (`same_name_key`).
- `storage.write_file` takes `staged` (a file inside a temp scope, moved into place with
  `os.replace`; `NOT_STAGED` for any other path) and `if_exists` (`fail`, `overwrite` or
  `skip`). Its report has `path`, `scope`, `rel_path`, `size`, `sha256` and `action`
  (`written`, `overwritten` or `skipped`); a skipped file reports what is on disk.
- **Each deferred grant allows one write.** A second write that matches only a used grant is
  `NOT_GRANTED`, and the hint says the grant was already used: plan one `defer` per write. A
  folder grant allows one write per file path, so a download that writes `a.csv` twice is
  refused the second time. Two identical `defer` calls are two grants, so the call may make
  that write twice: each `defer` counts. Main checks the effects against the ticket the same
  way when it applies them, so an effect without a free grant is never applied.
- **Allocated params are main's.** A deferred write matches with the grant's allocated ids
  filled in, so the runtime leaves those params out; a value it passes is replaced with
  main's id.
- An operation the runtime has no handler for is `NOT_GRANTED` too, never
  `UNKNOWN_OPERATION`.
- A deferred write cannot carry an in-process value (`VALUE_NOT_DEFERRABLE`): the runtime
  stages the data in its temp scope and passes `staged`.
- Stand-ins are not recorded in the runtime's run history. Main records the real calls: the
  questions when it plans, and the writes when it applies them.

### Results, effects and run history

The result envelope (`debox.contracts.RuntimeResult`, schema version 1) holds:
- `ticket_id`;
- the outcome (status, report, warnings, errors, metrics, classification, artifacts);
- the output value's file, if any;
- the child runs' records, already sanitized in the runtime with `core.params.sanitize`;
- `effects`, in order.

The report and every other value in the envelope are JSON values. A report that holds a value
JSON cannot carry (a datetime, a Decimal) fails the call with `NOT_JSON`: the message names
"the report of <operation>" and the value's type, never the value. The envelope still carries
the effects and the child runs, since the runtime already accepted those writes, so main
applies and records them as for any failed call.

When the worker exits, main:
1. **Checks the envelope.** It accepts exactly one envelope per ticket, only from the process
   it started for it. Anything else is refused with `TICKET_MISMATCH`: a result for another
   ticket, or anything the worker sends after its result.
2. **Applies the effects in order,** each as a child dispatch from the effect's module, through
   the normal gates, and only those the ticket allowed. A failed effect makes the call
   PARTIAL, with the effect's error. The effects after it are not applied, since they may
   depend on it; an `EFFECTS_SKIPPED` warning says how many. A call that failed still gets
   the effects it asked for before it failed: the runtime recorded them, so main applies them,
   and the call stays FAILED with its own error first. The applied effects' reports go
   in the call's report as `effects`, in order. When any of them is a `storage.write_file`,
   the report also gets `files` (`download_report`): one row per file written, with
   `source`, `to_scope`, `to_dir`, `to_name`, `size`, `sha256` and `action`. So every call
   that writes files lists them, whichever module made it. The existing `ARTIFACT_MISSING` /
   `artifacts.doctor` path covers a registration that failed after a Delta commit.
3. **Records the child runs** under the parent run, with `caller` and `parent_run_id`, as if
   they had run in main.
4. **Returns the outcome.** The value is read from its Arrow IPC file (memory-mapped). Storage
   discards the call's temp scope when the value is released, or at the latest when the
   session ends.

Failures:
- **A worker that dies** (crash, killed, non-zero exit without an envelope) fails the call with
  `RUNTIME_CRASHED`, the exit code, and the hint
  `debox runtimes check NAME, then debox runtimes reset NAME`.
- **Ctrl-C in main** kills the worker, and the run is recorded as cancelled.
- **A temp scope that cannot be removed** (on Windows, a file still open in it) is a
  `TEMP_NOT_REMOVED` warning, naming the folder to delete. The call keeps its result.

Run history keeps `runtime` and `ticket_id` (in `history_keys`), never the ticket.

### Cursors (`fetch_many`)

`fetch_many` works like a DB-API cursor *(owner)*: each call returns the next batch. So a
cursor must keep its place between calls, and it does so in the worker *(call)*:
- **Opening.** `fetch_many` is planned and ticketed like any call. The worker runs it up to
  the first batch, sends that batch, and waits. It keeps the connection and the source's
  position. Each batch frame names an Arrow file in the call's temp folder that holds its
  rows. The worker serves requests until the source runs out, a `close` request arrives, or
  its stdin ends (main went away): it then closes the cursor, sends the final result and
  exits. It reads every request through the buffered stream that read the ticket. A batch
  that cannot be sent (over the frame limit, or its file not written) closes the cursor and
  fails the call, keeping its effects.
- **The next batch.** The cursor's id is the `fetch_many` run's id. `cur.fetch_many()` calls
  `Dispatcher.next_batch(<id>, size)`, and `cur.close()` calls `Dispatcher.close_cursor(<id>)`.
  The Dispatcher hands both to the executor, which asks the open worker for the next batch
  over its stdin. Nothing is planned and no ticket is made. The request carries only a size,
  so it grants nothing: children, answers and deferred writes are still only the ticket's.
  `cur.fetch_one()` and `cur.fetch_all()` work the same way. An id with no open cursor is
  refused with `CURSOR_NOT_FOUND`; a size under 1 with `INVALID_PARAMS`, and the cursor stays
  open.
- **Batches.** Each batch comes back as an Arrow IPC file in the temp scope, with a short batch
  message (rows, done). The batch in which the source runs out is the last one: it says
  `done`, and the cursor closes with it. After that, like a DB-API cursor, fetches return an
  empty table with the columns; after `close()` they raise `CURSOR_CLOSED`. The final
  envelope, with the effects and the child runs, comes when the cursor closes, and main
  applies it then.
- **Closing.** The cursor closes when:
  - the source runs out;
  - `close()` is called, or the cursor object is garbage-collected (closed at the
    session's next call, or when it ends);
  - no request comes for `RuntimesConfig.cursor_idle_s` (600 seconds);
  - the session ends.

  Then the worker sends the final envelope and exits, and storage discards the temp scope.
  Closing twice, or after the cursor ran out, does nothing. If the source fails in a batch,
  the cursor closes as FAILED, and the effects deferred until then are still applied. A later
  batch that asks for a call the ticket did not grant fails the same way, with
  `NOT_GRANTED`. A source whose own cleanup fails is a `SOURCE_NOT_CLOSED` warning (its type
  only): the rows already read are complete. An open cursor object keeps its session alive.
- **One thread per cursor.** A `Cursor` takes no lock. Two threads using one cursor race: a
  `close()` in one can run while the other's batch is being read, and the cursor's
  `to_arrow()`, rows and batches can mix steps from both. Use each cursor from one thread, or
  hold a lock around every call on it.
- **Run history.** A cursor is one run. It is recorded when it opens and finished when it
  closes, with rows and batches in its metrics. Next-batch requests are not separate runs.
  Ctrl-C during a batch records the run as cancelled and drops its effects.
- **A runtime with an open cursor is busy.** It is not changed until the cursor closes
  (`RUNTIME_BUSY` after `busy_wait_s`).
- **The trade-off.** Secrets stay in the worker's memory while the cursor is open, not for one
  call only.
- **`fetch_one` and `fetch_all` open no cursor.** The worker stops after the first row, or
  after everything, and exits.
- **The CLI** can't keep a cursor past one command. The plugins spec says what
  `debox <plugin> fetch-many` shows (`fetch_many` works as well as the dashed name).

### Smaller calls from the builder check *(calls)*

- **Module configs travel in the ticket:** the configs the session holds for each plugin
  module that the ticket's operations use. Configs are typed and never hold secrets.
- **The call's temp scope** is created and discarded by storage (see "Temp scopes"). The
  executor asks for it, as it asks storage for everything else. A crashed session's leftovers
  go at the next session's sweep.
- **The shape of vault's answers** is vault's contract (Phase 5). The runtime machinery treats
  every answer as the answered operation's report and never looks inside it. Phase 4 tests use
  a fake vault module.
- **`run.sh` and `run.bat` keep using main's environment** (the checkout's `.venv` from
  `uv sync`). Runtimes never use it.
- **A runtime records the checkout it was built from** in `runtime.toml`, and each plugin's
  `pyproject.toml` hash. A runtime built from another checkout, or whose plugins'
  `pyproject.toml` changed, is stale, and is rebuilt before use (see "Stale runtimes").

### Single use, spelled out

- **The ticket never touches disk.** It exists only in main's memory and on the worker's
  stdin. It is never logged, never stored, and never put in errors or results.
- **One worker process per ticket.** The worker reads the ticket once, runs one call (or
  serves one cursor) and exits.
- **Main accepts one final envelope per ticket, only from that process.** A cursor's batch
  messages come before it and grant nothing. Answers match exactly. Anything not in the ticket
  is `NOT_GRANTED`.
- **Secrets live only in the worker's memory, for one call or one open cursor.** The worker's
  errors go through the same rules as main's: no secrets, connection strings or bound values.

### The `runtimes` module (main)

`RuntimesConfig(ModuleConfig)`: `default="default"`, `auto_install=True`,
`auto_create=True`, `busy_wait_s=60`, `cursor_idle_s=600`, `keep_unused_days=30`,
`expire_after_days=None` *(call; the owner: no expiry by default; 0 means none too)*. With
`auto_install` or `auto_create` off, the call fails with `FEATURE_MISSING` and a hint naming
the exact `runtimes install` command. `busy_wait_s` and `cursor_idle_s` must be above 0 and at
most `threading.TIMEOUT_MAX` (the longest wait a thread can be given); anything else is
`INVALID_CONFIG` when the config is made, with that range in its hint.

`RuntimeCatalog` (`catalogs/runtimes.sqlite`) has a `runtimes` table: name, scope, status
(`building|ready|broken|expired`), how it was made (`auto`, `manual` or `pipeline`, with the
pipeline's name), features and packages (JSON), debox version, built_at, expires_at,
created_at, last_used_at and last_error_code.

**Expiry *(owner)*.** A runtime's expiry comes from `runtimes create --expires-after DAYS`, or
else `expire_after_days`; none by default. `runtimes install NAME --expires-after DAYS` sets it
later, and `0` means it never expires (at create too). It counts from the last build, so a
reset starts it again.
- **Past it, the runtime is never selected.** Its status becomes `expired`, and a call that
  needs its features installs them elsewhere, as if it didn't exist.
- **`default` and pipeline runtimes are rebuilt instead** (`env_reset`) before their next
  use. Progress says why.
- **`runtimes gc` removes the other expired runtimes** (with `--dry-run`), like unused `auto-*`
  ones. `debox doctor` lists them before that.
- With pins from the lock (option A), a rebuild gets newer versions only after the lock
  changes. Expiry matters most for libraries added by hand, which are not pinned.

**Made by hand *(owner)*.** `runtimes create NAME`, then `runtimes install NAME ...`:
- a feature (`db[oracle]`) or a kit (`--kit fixedwidth`) is looked up in the plugin catalog,
  its requirements are installed through storage, and the runtime is marked as able to run
  it;
- a plain library (`--package requests`) is installed and marks nothing.

Everything goes through storage's environment operations, like an automatic install.

Settled when it was built (Task 14):
- **Several values.** The generic CLI takes several values for any tuple or list param: a
  positional one takes one word each (`nargs="*"`), a flag is repeated (`action="append"`), and
  one JSON list still works. So `debox runtimes install default db[oracle] dataset --kit
  fixedwidth`, and `create NAME --features F --features G`. In Python the fields take a list or
  a tuple, never one string.
- **Name.** NAME is the last segment of the scope `runtimes/NAME`, so `create` checks it against
  storage's segment rule (`debox.core.names`: `SEGMENT`, `is_reserved`) and refuses `store`
  before anything is made (`INVALID_NAME`, with a name to try).
- **Order.** `create` checks the name, the expiry and the features first, then makes
  `runtimes/store` through `storage.create` if `storage.show` says it is missing (a store made
  meanwhile by another create, `SCOPE_EXISTS`, is fine), then `runtimes/NAME`, then the catalog
  row (`building`), then the `runtime` artifact, then `env_add`. The artifact comes before
  `env_add` (not after), so a runtime kept broken is still an artifact and `@last` finds it. An
  active `runtime` artifact of this module with that name but no row (left behind) is archived,
  with an `ARTIFACT_REPLACED` warning; likewise a `runtimes/NAME` runtime scope with no row (a
  create stopped before its row was written) is taken over, with a `RUNTIME_ADOPTED` warning,
  instead of failing with `SCOPE_EXISTS`. A runtime left with no artifact (its `create` failed
  to register one) gets it at its next change; when that fails too, `ARTIFACT_MISSING` warns.
- **Status.** A runtime is `building` while storage changes it, and its row is read back from
  `storage.env_status` after each change. When storage refuses before it changes anything
  (`ENV_CONFLICT`, `PACKAGES_UNAVAILABLE`, `INVALID_PARAMS`, `FEATURE_UNKNOWN`,
  `NOT_IN_RUNTIME`), a runtime keeps its status; any other failure marks it `broken`, a run
  stopped outright (Ctrl-C) too. Either way `last_error_code` records the code: the error's,
  `UNEXPECTED_ERROR` for a bug (as its run records it) or `INTERRUPTED`. When the change worked
  but the read-back failed, the runtime is `ready` with the features and packages the change
  reported, and a `RUNTIME_UNREAD` warning says why. A failed `create` keeps the runtime
  (broken); its hint names the `runtimes install` command that finishes it, and says when the
  expiry it asked for was not set (`runtimes install NAME --expires-after DAYS` sets it). The
  runtime's change lock (Task 15a, below) goes around this one place where a runtime changes.
- **Kits.** A kit's feature is `toolkit[<kit>]`. Until the checkout has the toolkit plugin,
  installing one is `KIT_NOT_READY` (the hint says how to run the kit on its own).
- **A broken plugin or kit.** One whose `pyproject.toml` can't be read or has no `[tool.debox]`
  / `[tool.kit]` table is left out of the catalog with a `BAD_PROCESSOR` warning (`plugins`,
  `create` and `install` pass it on); only installing that one fails, with `BAD_PROCESSOR`.
- **`show`** reads `storage.env_status` (no process starts). When storage can't answer, it
  shows the catalog row as a `PARTIAL` result with storage's error as the warning.

Settled when it was built (Task 15a: choosing a runtime and making it ready; 15b runs the call):
- **Locks.** A shared lock built from exclusive OS locks (`debox.core.locks.try_lock`, moved
  out of storage so storage and runtimes both use it; the OS drops it when a process dies).
  Runtime NAME's lock folder is `tenants/<t>/temp/runtimes/NAME/`: the module's own, in the
  tenant's temp folder like storage's `temp/sessions/`, never in a runtime or store scope,
  where storage alone writes. A lock makes what is missing of it, the tenant's `temp/` too
  (at 0700), but nothing above `temp/` (`LockFolder` carries that bound). A change holds
  `change.lock` from start to end. A use lock takes it for a moment, locks its own
  `use-<ulid>.lock`, then releases it, so no call starts while a change waits or runs. Before a
  change touches the runtime it waits until no `use-*` file is held, removing the ones nobody
  holds (their process died). Windows locks per handle and POSIX `flock` per open file
  description, so the locks hold between threads of one process too (an `fcntl` record lock
  would not; checked on Linux). A use lock is released once: `release()`, the end of a `with`
  block, or garbage collection (`weakref.finalize`), so a call can hand it to the cursor it
  opens. Both waits (for another change, then for the calls and cursors using it, in this
  process too) end at `busy_wait_s` with `RUNTIME_BUSY`, whose message says whether a change or
  calls (how many) hold it and whose hint says what to close. Each wait says on stderr when it
  starts (`runtime NAME: waiting for 1 call or open cursor using it to end (up to 60 s)`, `...
  waiting for another command changing it (up to 60 s)`). A folder that can't be written is
  `RUNTIME_LOCK_FAILED`, naming it; one whose path is too long is `PATH_TOO_LONG`
  (`debox.core.paths.path_too_long`, shared with storage). The retry loop is
  `debox.core.locks.wait_for`, which storage's session and store locks use too.
- **`ensure_runtime(context, features, *, runtime=None, made_for=None) -> Ready`**
  (`ensure.py`), which the executor calls with the module's context; `Ready` holds the row,
  the use lock, what was installed and the warnings. Ready rows past their expiry are marked
  `expired` first (only while their expiry is the one read, so a runtime another process
  rebuilt meanwhile stays ready). Then: the plan's runtime, else `select`, else `default`.
  With `made_for` the plan's runtime is a pipeline's own: made with exactly its features,
  and filled when a revision needs more; features a revision drops stay installed for now,
  and the pipeline phase's revision step removes them (`env_remove`), as "Pipelines" says.
  Without `made_for` it must exist (`RUNTIME_NOT_FOUND`, checked before its lock is taken,
  so a typo leaves no lock folder) and have every feature, else `FEATURE_MISSING` with
  nothing installed. The runtime's change lock is taken, the runtime
  looked at again under it (a selected one that changed meanwhile gives way to `default`),
  calls waited for only when something must change, so a call that waited for another's
  build changes nothing, then the lock is turned into the call's use lock with no change in
  between. `ENV_CONFLICT` on `default` makes `auto-<hash>` in one build with exactly the
  features; on any other runtime it is the call's error. Each change drains first, so its
  progress line comes after any wait.
- **Rebuild and sync,** for any runtime `ensure` uses, each one change with a line on stderr.
  Rebuilt (`env_reset`): a row still `building` once its lock is free (its builder died; it
  is marked broken, `INTERRUPTED`, first), a `broken` one, one past its expiry, one built from
  another checkout (`env_status`'s `source` drift). Synced (`env_sync`): one built for another
  debox version, whose plugins' `pyproject.toml` changed, or whose venv is gone. A selected
  runtime is never expired (it is not chosen); an expired `auto-*` runtime needed again after
  an `ENV_CONFLICT` is rebuilt like `default`, rather than failing. A broken runtime that was
  never built, whose first build storage refused before it changed anything (KEEPS: an
  `auto-*` whose features clash among themselves, a store empty while offline), is not
  rebuilt: the next call runs that `env_add` again (`building it, as its first build was
  refused (CODE)`, or `installing F`), so a clash stays a broken runtime, never a ready empty
  one.
- **Auto flags.** `auto_install` governs installing into `default`, `auto_create` making
  `default` or an `auto-*` runtime. With `auto_install` off, a `default` the first call makes
  holds debox alone and that call fails, so what `default` holds never depends on which call
  came first. An `auto-*` runtime is made for its features and gets them; a pipeline's own
  runtime is made and filled on its run whatever the flags say (it is built for the pipeline,
  and a hand-made one would be a manual runtime that `select` picks). `FEATURE_MISSING`
  (category NOT_FOUND) says which flag stopped it, then gives the command, which the CLI
  parses as it is: `debox runtimes install NAME F...` or `debox runtimes create NAME
  --features F ...`.
- **Progress** (stderr, also in a notebook): `runtime NAME: creating it with debox only
  (first runtime call)` / `... for F, which runtime default can't take (ENV_CONFLICT)` /
  `... for pipeline:P`, `installing F (first use)`, `rebuilding it, as <why>`, `syncing it, as
  <why>`, and the waits above, each before the step it waits for. A runtime handed to a call
  gets `last_used_at`.
- **Expiry after create.** `runtimes install NAME [--expires-after DAYS]`, passed on to
  `env_add(expires_after_days=...)`: `None` keeps it, `0` clears it (storage used to refuse 0),
  1 or more sets it. One typed `int | None` was chosen over a separate `runtimes expire`
  operation (a handler and a CLI verb for one field) and over a `clear_expiry` flag (two
  params for one value). `create --expires-after 0` overrides the config: no expiry. The
  config's `expire_after_days = 0` means the same (no expiry), as on the command line.

Settled when it was built (Task 15b: running a call in a worker; cursors are 15c):
- **`RuntimeExecutor(context)`** (`executor.py`, `ModuleSpec.executor` of the runtimes
  module) runs a call: `storage.temp_create`, the plan, `ensure_runtime`, `storage.env_spawn`
  of `python -m debox.worker`, one ticket out and one result in over `WorkerChannel`,
  `apply_result`, then the value read from its file. `Ready.lock` is released in a `finally`.
  The ticket names the runtime the call runs in (`Ticket.runtime`), so the worker's hints name
  it. The executor reports how it ran the call in `Outcome.execution`: `runtime`,
  `installed` (comma separated, ending "and N more" past the 200 characters history keeps)
  and `ticket_id`, failed calls too once the runtime was chosen (`EXECUTOR_HISTORY_KEYS`).
  The Dispatcher adds them to the report only under keys the handler's report does not use,
  and keeps the executor's values in run history on top of the handler's own keys. `wrap`
  and `plain` leave out the keys the executor added when they choose a report's shape
  (`DispatchResult.executor_keys`, since 15c), so a listing stays `Rows` and a table. The inline executor sets none: there is no runtime to name, and plugin tests
  compare reports whole. A value main cannot read back (outside the temp scope, not Arrow)
  fails the call on top of what was applied, whose effects and files stay in the report. A
  call that opened a cursor was refused (`CURSOR_NOT_READY`) until 15c built cursors.
- **Shared with the inline executor** (`debox.runtime.calls`): the plan and ticket, the
  NOT_JSON check, and `TempScopes`, which holds a call's temp scope for the call and for the
  value read from it (a holds count, a finalizer on the value, a queue for values released
  inside a call drained at the next step, TEMP_NOT_REMOVED when it stays). Every read of a
  value file named by a runtime goes through `value_path`, which refuses a NUL byte with a
  plain check before it resolves the path.
- **The tickets name main's plugin versions:** each `debox-<name>` distribution the ticket's
  calls name (the modules the worker loads), so `RUNTIME_STALE` covers plugins.
- **The worker's process** (`storage.procs`). Windows: a venv's `python.exe` is a launcher
  that starts the base interpreter, so the process starts suspended, joins a job object of
  its own (`KILL_ON_JOB_CLOSE`) and is then resumed: `kill()` ends the job, the real Python
  and whatever it started included, and nothing outlives the job's handle. Chosen over
  killing the process tree (a pid can be reused between finding and killing it, and a child
  started in between is missed) and over starting the base interpreter `pyvenv.cfg` names
  (that relies on the launcher's undocumented set-up). It runs in a new process group
  without a console window. POSIX: a new session; `kill()` signals the group while the
  process is not yet reaped. Either way Ctrl-C in main's console reaches main only.
- **stderr** is a pipe that main copies to its own `sys.stderr` as it comes, decoded as UTF-8
  (the worker writes UTF-8 whatever the console's code page): a terminal, or in a notebook the
  cell's output. `RUNTIME_CRASHED`'s hint says the worker's words are above.
- **Bounds and stops.** After its result the worker has `EXIT_WAIT_S` (30 s) to end its output
  and exit; otherwise it is killed and its result still applied, with a `WORKER_NOT_EXITED`
  warning. The result is complete and checked (its ticket, nothing after it), and what the
  runtime did for it is done. This rests on two rules: a runtime's durable writes are
  registered in main (they are effects in its result, which main applies and records), and
  running a call again must not write twice what a result already applied. Dropping the
  result would break both: its writes would go unregistered, and the call run again for them
  would write them twice. A worker whose output ended without a result gets as long before
  it is killed. A channel failure (`CHANNEL_CORRUPT`, `TICKET_MISMATCH`, `FRAME_TOO_LARGE`)
  kills and reaps the worker, and a batch frame for a ticket that opens no cursor is
  `TICKET_MISMATCH`. Every path after the spawn kills the worker (harmless once it exited),
  reaps it, and closes main's ends of its pipes once no helper thread reads them. The channel
  decides for stdout (`close_pipes`): its drain may still read it when something outside the
  worker holds the pipe open, and then it stays open, since closing a stream another thread
  reads waits for that read.
- **What a call started, by OS.** Windows: it ends with the call on every path, after a
  normal exit too: the kill ends the worker's job, and a job whose handle goes (collected, or
  main dies) ends what it holds. POSIX: main signals the worker's process group only while
  the worker has not been reaped (after that its group id may belong to another process), so
  a kill during the call (a timeout, a channel failure, Ctrl-C) ends what the worker started,
  but a process the worker leaves running after a normal exit keeps running, as does one
  that started a session of its own. No plugin starts processes: Task 16b checked by
  searching `plugins/` for `subprocess`, `Popen`, `os.spawn*`, `os.fork`, `os.exec*`,
  `os.system`, `os.popen` and `multiprocessing`, and found none (`echo` is the only plugin).
  So there is no `starts_processes` flag and no `waitid` path. Ending a group after a normal
  exit needs the leader kept unreaped until then (`os.waitid` with `WNOWAIT`), and macOS has
  no `os.waitid`: the first plugin that starts processes owns that change, in its own task
  (the plan's rule under Task 16).
- **Ctrl-C.** Main exchanges frames on a helper thread and waits in 0.1 s steps (a blocking
  pipe read cannot be interrupted on Windows): KeyboardInterrupt kills the worker, the run is
  recorded `cancelled`, the temp scope discarded, the runtime released, and it is raised on.
  Accepted gap: a Ctrl-C from the moment `env_spawn` has started the process (its child run
  included) until `Worker` (`process.py`) holds it leaves the process to its collection.
  That limits itself: collecting the process object closes main's ends of its pipes, the
  worker reads no ticket and exits with code 2, and on Windows the job handle's finalizer
  ends the job.
- **`DEBOX_DEBUG`** cannot reach the worker through its environment (no `DEBOX_*` there, and
  `env_spawn` keeps it that way): main passes `--debug`, and the worker prints where a bug
  happened, file and line only.
- **A session dropped without `close()`** closes when it is dropped: it holds its facades
  weakly (they hold it), so it is in no reference cycle. One a user's own cycle keeps alive is
  closed by `close_dropped`: at once outside any call, else at the next top-level dispatch or
  at exit, never inside another session's call when the cyclic GC runs there.
- **`Grants.use`** holds a lock from looking a grant up to marking it used, so two threads in
  a runtime never take one grant twice.
- **The drift check runs before the change lock** (it ran under it in 15a). `ensure` looks
  at a ready, unexpired runtime with `storage.env_status` before it takes the lock; a look
  that finds no drift stands under the lock while the runtime's row (status, build time,
  debox version, features, packages) is the same, so calls with nothing to change never queue
  on the lock just to look. A look that finds drift, or a row that changed meanwhile, is
  looked at again under the lock. Chosen over a cache per runtime, which would have to notice
  changes to the checkout's `pyproject.toml` files that the look reads anyway.

Settled when it was built (Task 15c: cursors in a runtime):
- **An open cursor holds its worker, its runtime and its temp scope** until it closes. A cursor
  call runs as any call does up to the worker's first message, and a cursor ticket's first
  message may be its result: the worker refused the ticket (`RUNTIME_STALE`, say), or the
  source failed or was empty before its first batch. That result is applied and no cursor
  stays open. A first batch that says `done` closes the cursor at once. `next_batch` is one
  request and one answer on the same channel; an answer that is the result (the batch could
  not be sent) closes the cursor. Every close receives the final result (asked for with a
  close, unless the last batch came), stops the worker, releases `Ready.lock`, applies the
  result in main and lets go of the temp scope. A runtime with an open cursor is busy:
  `RUNTIME_BUSY`'s hint says to close its open cursors, and the change goes through after.
- **Bounds.** A batch has none: a slow query is not a fault, and Ctrl-C works at once. A
  close has none either, as a one-shot call's result has none: a user's `close()`, the
  safe-point close of a dropped cursor, the result after a `done` batch and
  `Dispatcher.close()` all wait for the worker's answer (in short steps, so Ctrl-C works), so
  a slow source cleanup keeps its effects. Only the idle watch's close is bounded, because it
  must free the runtime: it has the exit wait (`EXIT_WAIT_S`, 30 s), and a worker that does
  not answer in time is killed and the cursor fails with `CURSOR_NOT_CLOSED`, its effects
  dropped (the rows already fetched are complete). An answer that arrived while it was being
  killed still counts: only its exit was slow. (15c first bounded every close; the review's
  ruling kept the bound for the idle close only.)
- **Failures.** A batch file name main can't take (`value_path`: `..`, an absolute path, a NUL)
  closes the cursor FAILED with `VALUE_NOT_IN_TEMP`; main still asks for the result, so its
  effects apply. A worker that dies is `RUNTIME_CRASHED`, whose hint says where its stderr
  went; the cursor closes FAILED with its lock and scope freed and nothing applied. Ctrl-C
  during a step kills the worker, frees the runtime, discards the scope and drops the cursor
  without its effects; the run is `cancelled`. Main tries for a cursor's lock between short
  sleeps, so Ctrl-C is felt while the idle watch holds it: the run is `cancelled`, and the
  cursor is left to the watch, which stops its worker, and to the executor's `close()`. A
  wait for a lock, even a short one, cannot be interrupted on Windows: Ctrl-C is raised as the
  wait returns, so a wait that got the lock would leave it held with nobody to let it go. A
  try does not wait, and Ctrl-C lands in the sleep between tries, the lock not taken. (15c
  first waited in short timed waits; round 2 of its review found that window.) The executor's
  `close()` abandons what main's Dispatcher left open (it closes its cursors first) and
  neither raises nor hangs: an abandon that fails is logged by its type, and a cursor whose
  lock is still held after `JOIN_S` (5 s; its worker is already killed) is dropped without
  it, with a warning.
- **Batch files are removed once released; batches do not hold the scope.** A batch's table
  (`TempScopes.batch`) gets a finalizer that only queues its file, removed at the executor's
  next step, so a long cursor keeps about two files on disk: the batch in use and the one
  just released. The scope goes when the cursor closes, even under a batch table still
  mapped. If the OS refuses that (Windows may, for a mapped file; the machine it was built on
  did not), it is `TEMP_NOT_REMOVED`, left for the session's sweep, never an error. Chosen
  over batches holding the scope as a call's value does: the scope would outlive the cursor
  for as long as the user keeps its last batch, and a close could never say it was clean.
- **The idle watch.** One thread per open cursor, which sleeps until the cursor's deadline:
  its last request plus `cursor_idle_s`. A step moves the deadline when it starts and when it
  ends, so a long batch is not idle time; a wake that finds the deadline moved sleeps again,
  which does what a generation number would. Chosen over a `threading.Timer` per request (a
  thread started and cancelled on every batch). The watch ends when the cursor ends, however
  it ends (an event set by every close and drop). When it wakes with no request since, its
  thread does the worker side of the close: the close request, the final result within the
  exit wait, the worker stopped and `Ready.lock` released, so the runtime is free and the
  secrets are gone at once. It keeps the result on the cursor's record and puts the cursor's
  id, with why it ended, on the Dispatcher's release queue (`release_cursor(cursor_id,
  reason)`). The main side (apply the result, let go of the scope, finish the run with a
  `CURSOR_IDLE_CLOSED` warning) happens at the next safe point through the normal
  `close_cursor`, which takes the kept result instead of talking to the worker. Nothing on
  the watch's thread touches a catalog, applies an effect or records a run. One lock per
  cursor orders the two: a wake during a step does nothing (it waits for the lock in one short
  step only; the step moves the deadline), and a step that finds the worker side closed fails
  with the reason and leaves the close to the queue. It queues the cursor again, which does
  no harm (closing a cursor no longer open does nothing), in case the watch's entry was
  drained before the Dispatcher held the cursor.
- **How the executor reaches the release queue.** It keeps one bound method,
  `context.dispatcher.release_cursor`, taken when it is built: it already holds its module's
  context, so nothing new is imported and the executor factory's signature stays as it is.
  `release_cursor` only puts on a thread-safe queue. Rejected: a callback passed through the
  factory (a signature change for one queue), and the watch calling `close_cursor` itself
  (it would apply effects and record a run on its own thread, inside whatever call main is
  in).
- **An idled id says so.** The Dispatcher remembers the reason of each cursor it closed from
  the queue (the newest 256) and answers a later step on that id with it: `CURSOR_NOT_FOUND`,
  "cursor <id> was closed: it got no request for 600 s", with a hint that names
  `cursor_idle_s` and `debox runs show <id>`. The code stays `CURSOR_NOT_FOUND`, so
  `Cursor.close()` still treats the cursor as gone. The general `CURSOR_NOT_FOUND` hint names
  the idle close too.
- **A report's shape comes from the handler's own keys.** The Dispatcher records the report
  keys the executor added (`DispatchResult.executor_keys`, in process only, never
  serialized), and `wrap` and `plain` leave out exactly those. A handler whose own report has
  a `runtime` key keeps one shape inline and in a runtime.
- **The echo source plans its `register`** as a deferred effect, so a cursor's registration is
  applied when the cursor closes, as a real source's deferred write would be.

Settled when it was built (Task 16a: maintenance operations, list size, recent runs,
completion):
- **Where.** `reset`, `check`, `test`, `fetch`, `remove` and `gc` are `maintenance.py`,
  registered in `MODULE` with the others. `change` and `remove` share one way into a runtime
  under its change lock (`RuntimeChanges.drained`: drain, then read the row again).
- **Storage operations added or extended.**
  - `storage.trash` of a runtime scope (only its owner, the runtimes module, may trash one)
    also drops the runtime from `store.toml`'s users, under the store's lock, and deletes its
    `env_test` logs, `temp/envs/test-<runtime>-*.log`. Trash was extended rather than
    `env_remove`, because a removed runtime has no environment left to change, and the trash
    is the one step every removal takes. It runs after the scope is in the trash, so a busy
    store, a `store.toml` that can't be written (an `OSError`: a reader has it open, a full
    disk) or a store folder that is a link out of the tenant (`STORE_USERS_STALE`), or a log
    that can't go (`TEST_LOG_LEFT`), is a warning, never a failed trash. The store is found as
    the env operations find it (`scopes.gate` with `env_write`), never by its bare folder. Runtime and plugin names may hold a `-`, so a log that may be a longer
    runtime's (`test-dev-x-echo.log` while `dev-x` exists) stays when `dev` goes. The dry run
    says how many wheels name the runtime and which logs would go.
  - `storage.env_gc_store` (new, above) deletes the wheels no runtime uses. It goes by the
    runtime scopes that exist, not by `store.toml` alone, so a user a busy store left there
    does not keep a wheel. Ruling (fix round 1): a wheel gets a grace period, so what
    `runtimes fetch` fetched ahead (offline prep) and the pytest wheels `runtimes test`
    fetched survive a gc soon after. Its age counts from when storage last fetched it:
    `store.toml` records `fetched_at` (storage owns that file and its readers ignore unknown
    fields), set by every fetch that needs the wheel, present or downloaded, so fetching it
    again re-arms it. A wheel with no recorded time counts as fetched now, so the first gc
    after the upgrade keeps it, and records now for it.
  - `storage.show --size` reports a scope's bytes (`fsutil.tree_size`: links and junctions
    counted as themselves, never followed; the trash uses it too). `runs.list --where
    KEY=VALUE` filters on a key run history keeps, compared as text; `true` or `false` (any
    case) match a yes/no value, which SQLite would otherwise read as 1 or 0.
- **How store users are dropped.** Storage does it, inside the trash of the runtime's scope:
  the runtimes module never reads or writes `store.toml`.
- **The order of a remove.** `default` is refused first (`DEFAULT_RESET_ONLY`, from the
  `default` config), then an unknown name (`RUNTIME_NOT_FOUND`, before any lock, so a typo
  leaves no lock folder). Then, under the change lock: drain (`RUNTIME_BUSY` after
  `busy_wait_s`; nothing is stopped or killed), the row marked `broken` with the code
  `REMOVING` (no call picks it, and a remove killed from here on leaves it for the next remove
  to finish; never `building`, which a call would rebuild), `storage.trash` as owner (store
  users and test logs with it), the runtime's active artifact (`artifacts.remove`; archived
  ones stay, as history), and the catalog row last. Storage refusing the trash on purpose (a
  `DeboxError` that is not `INTERNAL`) puts the row back as it was (storage puts back what it
  moved). Anything else proves nothing: a bug's `UNEXPECTED_ERROR`, Ctrl-C, or any failure
  once the scope is in the trash leaves the row as marked (`broken`, `REMOVING`; the
  failure's code is the remove's error and its run's), and its hint says to run the remove
  again, which finds the scope in the trash already (`SCOPE_NOT_FOUND` is no error then) and
  finishes. A marked row is the remove's alone (fix round 2): rebuilding it would fail once
  its folder is in the trash, and overwrite the mark, or bring back a runtime its owner asked
  to remove. So `ensure` (the plan's runtime, a pipeline's own, an `auto-*` target after
  `ENV_CONFLICT`: before the change lock and again under it), `check` and `test` (before the
  use lock and again under it), every change (`RuntimeChanges.change`: `reset`, `install`,
  `uninstall`) and `create` refuse it with `RUNTIME_BEING_REMOVED` ("runtime X is being
  removed, or a remove of it stopped part-way", hint "If a remove is running, wait for it;
  otherwise finish it: debox runtimes remove X", which adds that gc finishes it too)
  and leave the row as it is. A runtime
  `select` chose that was marked since gives way to `default`, as one that no longer fits
  does. Last, with the change lock released, the lock folder goes
  (`locks.remove`: it takes the change lock again and deletes the files nobody holds); one
  another process holds stays, with the reason in the report's `note` and logged on
  `debox.runtimes.maintenance`, and `gc` deletes it later (it deletes every lock folder whose
  runtime has no row). Deleting `change.lock` let two
  processes lock two files at one path on POSIX, so `debox.core.locks.try_lock` now refuses a
  lock on a file that was removed between its open and its lock, and a lock whose folder a
  remove deleted makes it again.
- **The disk.** A removed runtime's files stay in the tenant's trash until `debox storage gc`
  empties it; `remove`'s and `gc`'s reports say so (`note`), with the size.
- **No restore.** `storage.trash` returns a `restore` command, but `debox storage restore`
  refuses a runtime's scope for anyone but the runtimes module (`SCOPE_OWNED`), and no runtimes
  operation restores one, so `remove`'s report leaves the command out. Its `note` says how to
  make the runtime again instead: `debox runtimes create NAME --features F ...
  [--expires-after DAYS]`, then `debox runtimes install NAME --package P ...` for its
  packages. The days (fix round 2) are the ones it was made with: its expiry counts from its
  build, so they are the gap between `built_at` and `expires_at`, which the row keeps; a row
  with no build time gives the days it had left, rounded up, and none left gives no flag. The
  note says which. That build installs from the
  store and records the runtime as its wheels' user again (`env_add`'s fetch).
- **gc.** It removes, each with its reason: expired runtimes (not `default` or pipeline ones,
  which are rebuilt), `auto-*` runtimes (made by `auto`) whose last use (else build, else
  creation) is `keep_unused_days` or more ago, pipeline runtimes whose `made_for`
  (`pipeline:<name>`) `artifacts.get` no longer finds, runtimes a remove that stopped left
  marked (`REMOVING`, reason "a remove that did not finish"; ruling, fix round 2: someone
  asked to remove them, so gc finishes the job through the same code, whether their folder
  is in the trash already or not; `default` is never marked, as `remove` refuses it before
  anything), then the wheels no runtime uses whose
  last fetch is `keep_unused_days` old (the younger ones are listed under `kept`). An
  archived pipeline keeps its runtime: it can be restored, and gc must not break the restore
  (`artifacts.get` still finds it). A lookup that fails any other way keeps the runtime, with
  a warning carrying the lookup's code and hint, and the result is PARTIAL. Each
  runtime goes through `remove`'s code and is looked at again as soon as gc holds its change
  lock, before it waits for the calls using it, so one a call took (or a reset rebuilt) since
  gc listed it stays at once, with no wait; it is looked at once more after the wait. One that
  another process removed meanwhile is gone, as gc wanted: no warning. A runtime it can't
  remove (busy first of all) is a warning naming it, and gc goes on; the result is then
  PARTIAL. Each busy runtime waits
  `busy_wait_s`. The dry run locks nothing and lists runtimes and wheels in one table (`kind`,
  `name`, `reason`, `bytes`; a wheel's reason says its age); its store part counts the
  runtimes it would remove as gone.
- **check and test** hold a use lock, as a call does, so no change runs while the self-test or
  the tests use the runtime. They read the row again under the lock: a runtime removed between
  the first read and the lock is `RUNTIME_NOT_FOUND` with close names, not storage's error, and
  the lock folder the lock made again is deleted at once (`locks.remove`; not making it at all
  would need a lock that never makes its folder, for this one race). A check that does not
  pass is PARTIAL, with storage's warnings (or `CHECK_FAILED` when storage gave none).
- **fetch** makes the store if it is missing and checks the features against the catalog
  first (`FEATURE_UNKNOWN` fetches nothing). It records no runtime as a user, so `gc` deletes
  what was fetched ahead once that fetch is `keep_unused_days` old, unless a runtime installed
  it meanwhile; the report says so.
- **list size** costs one `storage.show --size` per runtime, which walks its folder (about
  0.2 s for 13,000 files on the Windows machine it was built on). uv installs files as hard
  links to the store's cache where it can, and the walk counts a file once per runtime that
  links it, so `list`'s, `remove`'s and `gc`'s bytes can overstate what `debox storage gc`
  frees; the README says so. A runtime storage can't
  measure has no size, with `SIZE_UNKNOWN`.
- **Completion** reads the `runtime` artifacts (`artifacts.find`), not `runtimes.list`, so a
  Tab press never walks the runtimes' folders; a runtime whose artifact is missing
  (`ARTIFACT_MISSING`) does not complete until its next change registers one. `@last` already
  worked for the `runtime` type.

Settled when it was built (Task 16b: `explain`, `doctor`, the POSIX check and the end-to-end
test):
- **explain plans as the executor does.** `explain_plan` (`debox.runtime.calls`) finds the
  handler (`UNKNOWN_OPERATION` with a close name), parses the params as a top-level call
  would (its own `INVALID_PARAMS`, never a value), and runs `Planner.for_explain` as the
  plugin. Only the executor's module may call it (`NOT_EXECUTOR`, like `dispatch_for`):
  planning asks main's questions in the plugin's name. A main-side operation gets no plan:
  explain says it runs in main, and nothing more.
- **The explain planner names what it leaves out.** It fetches no secret and grants no write,
  and now records both, by name: `Plan.would_ask` (the `vault.secret` answers) and
  `Plan.would_defer` (the writes, `download_targets`' folder write included).
  `Plan.profiles` names the profiles planned. None of them reaches a ticket; a plan that may
  run leaves the two empty. A call that is a dry run itself (`dry_run=True` in its params) is
  never granted a write, so explaining it names none: `explain_plan` passes the call's
  `dry_run` to `Planner.for_explain`, and `defer` records `would_defer` only when it is false
  (a child planned for it is the same).
- **The runtime is foreseen, not ensured.** `ensure.foresee` runs `ensure_runtime`'s rules
  (choice, `default`, `auto_create`, `auto_install`, a named or pipeline runtime, `REMOVING`,
  rebuild and sync) without taking a step: it reads the catalog and the chosen runtime's
  `env_status`, marks nothing (not an expiry, not a lost build) and takes no lock. `would` is
  one sentence: `create runtime default with debox only (first runtime call); then install
  echo into it`, `sync runtime default first, as plugins/echo/pyproject.toml changed; then
  install ... into it`, `use runtime dev`, or `stop: CODE: message` with that error as a
  warning (its hint is the fix) on a successful explain. `on_conflict` names the `auto-*`
  runtime an `ENV_CONFLICT` in `default` would make, only when `default` would install. What
  it says can change before the call runs (the note says so).
- **The CLI takes the operation's own flags** (`debox runtimes explain echo.register --name
  x`), as the table says. Explain's `params` field carries the field metadata `params_of`
  (`"operation"`), the one thing `debox.cli` reads for it: the words after OPERATION go to
  OPERATION's own generated parser (`_add_field` over its params class), so they take its
  flags, its types (a list as a repeated flag) and its help (`debox runtimes explain
  OPERATION --help`); the global flags among them stay global. What its own command refuses
  is refused with the same message and hint, as OPERATION's own `INVALID_PARAMS`: a flag
  with no value, a flag it does not know (only the first unknown `--flag` is named, with the
  close one: `--expires_after`: "Did you mean `--expires-after`?"; any other word may be a
  value, so it is counted, never shown), a positional field given as a flag. The CLI then
  types them as the call would (`parse(..., from_cli=True)`). `@last` in them resolves as in
  OPERATION's own call: `Session._shortcuts` goes into a `params_of` field's dict with the
  named operation's fields (the CLI and the Python API alike). A required param it lacks is
  asked for in a terminal. Plain words need no quotes, so one line runs in bash, cmd.exe and PowerShell 5.1.
  `--params JSON` stays the fallback (as Task 14 kept JSON next to the portable forms), before
  or after OPERATION but not with its flags (`INVALID_ARGS`). The Python API takes the dict:
  `runtimes.explain(operation, params={...})`. Completion offers OPERATION's flags after it.
- **Names, never values.** `params` is a secret field, so run history keeps it redacted;
  the history keys are `operation` and `runs_in` (not `runtime`, which would put explains
  among `runtimes show`'s recent runs). Scopes are the values of the grants' params
  that complete as `scope`; `reads` are the answered and would-be-answered operations,
  `children` and `writes` the rest. The answers' reports (a profile's settings) never reach
  the result. Operation names complete in the shell (`complete="operation"`, no `@last`).
- **doctor reports each runtime's first problem**, in the order a call or gc meets it, with a
  command that fixes it: half-removed (`REMOVING`: `remove NAME`, or `gc`); expired (`default`
  and pipeline runtimes: `reset NAME`, which their next use does anyway; others: `gc
  --dry-run`, then `gc`, or `reset NAME` to keep it); unused (what `gc` would remove, with its
  reason: `gc`); broken (`reset NAME`); then, for a ready runtime, its `env_status`: stale
  (`reset NAME`; its next use syncs or rebuilds it first anyway, as there is no `runtimes
  sync`) and unpinned packages. A `building` row is no finding: a change runs, or the next
  call or change finishes it. gc's rules are one class (`GcRules`) and the stale reasons one
  function (`ensure.behind`), so doctor says what gc and a call would do in the same words.
- **The store's size** is always in the report (`store_bytes`, `store_size`; none before the
  first runtime), and a finding (`STORE_LARGE`) only past 2 GiB, so a healthy store does not
  make `debox doctor` exit 5. A runtime doctor can't check (storage refused `env_status`) is a
  finding with storage's code and hint; the doctor itself succeeds. So is each warning
  `env_status` gives (`LOCK_UNREADABLE` for an unreadable `uv.lock` or `pyproject.toml`, fixed
  by `reset NAME`). Every finding, the store's included (`runtime` null), is in `findings`,
  and `found` counts them, so `--json` readers see what `debox doctor` prints. When the pins
  can't be read (`pins_read` false) every package looks loose, so doctor gives no unpinned
  finding: storage's warning says what to fix. When `uv.lock` names no installed version the
  unpinned fix asks for one (`NAME==VERSION`). It changes nothing and takes no lock, so it may
  read a runtime a step behind a change that runs; the next doctor sees it.
- **Unpinned packages get a fix that clears them.** `storage.env_status` no longer counts a
  package given one exact version as not pinned (it cannot drift), and gives `pin_now`, so the
  fix is `debox runtimes install NAME --package "requests==2.32.3"` with the versions installed
  now (`runtimes show` marks such a package pinned). Before the change the fix could never
  clear the finding.
- **Fix lines quote with one helper** (`debox.core.shell.quoted`, used by doctor, a remove's
  `note` and storage's `PACKAGES_UNAVAILABLE` hint). Double quotes when nothing in the value
  expands there (no `"`, `$`, `` ` ``, `\`, `%`, or `!` other than `!=`): that one form pastes
  into bash, zsh, cmd.exe and PowerShell, and a marker's single quotes
  (`requests==2.32.3; python_version >= '3.12'`) stay inside it. Otherwise single quotes
  (POSIX shells and PowerShell; not cmd.exe, nor PowerShell 5.1 around a double quote), or
  POSIX quoting when the value holds both. No form works in every shell for a value with a
  double quote in it; the README says so next to the fix lines.
- **What a worker leaves running (POSIX).** The search found no plugin that starts processes
  (see "What a call started, by OS"): nothing was added for it. The rule stays in the plan for
  the plugin that first does.
- **The end-to-end test** (`tests/e2e/test_runtime_e2e.py`, marker `e2e`) shares one home and
  one runtime per module: its module fixture (`world`) sets its own home and makes every call
  while it is set up. Every test still gets the root conftest's per-test home, so an e2e test
  that does not ask for `world` can never reach the real DEBOX_HOME (a test checks it).
  `runtimes fetch echo` is the only network step. Then `UV_OFFLINE=1` is set, as asked,
  though storage's `ENV_ALLOW` drops it for uv and its installs are `--offline` from the store
  anyway; what really shuts the network is every proxy (`HTTP_PROXY`, `HTTPS_PROXY`,
  `ALL_PROXY`, both cases, `NO_PROXY` removed) pointing at a closed port, which uv obeys, so
  any download fails. `echo.register`, `echo.env` and `echo.token` then run through the real
  executor, storage, uv and worker. The secret marker travels as `echo.token`'s secret param
  (a fixture added for it): a profile's secret (`echo.secret`) cannot reach a real runtime
  yet, as there is no vault module, and the worker refuses a ticket whose answers name a
  module it does not have (`PLUGIN_NOT_INSTALLED`); revisit with the vault (Phase 5). It takes
  about 20 s on the Windows machine it was built on: the fetch about 9 s (9 wheels, about 30
  MB), the first call about 6 s (it builds the venv). CI's e2e job no longer accepts "nothing
  collected" (exit 5). Locally, the full and affected runs are `-m "not integration and not
  e2e"`, and `pytest -m e2e` runs on its own.

Operations:

| Operation | Tier | What it does |
|---|---|---|
| `runtimes.list` | S0 | name, features, status, size (`storage.show --size`: human, and bytes in `--json`), last used |
| `runtimes.show NAME` | S0 | `runtime.toml`, installed packages and versions, recent runs (the last 10 whose history records `runtime=NAME`, through `runs.list --where`) |
| `runtimes.plugins` | S0 | the processor catalog: plugins and kits, their features, one-line help |
| `runtimes.explain OPERATION [--param value ...]` | S0 | plans a call without running it. Shows the features, the runtime it would use, what it would install, and the profile, scope and operation names it would be allowed. Never values. |
| `runtimes.create NAME [--features ...] [--expires-after DAYS]` | S1 | a new runtime, made by hand |
| `runtimes.install NAME [FEATURES...] [--kit KIT ...] [--package PKG ...] [--expires-after DAYS]` | S1 | e.g. `debox runtimes install default db[oracle] dataset --kit fixedwidth`; `--expires-after` sets the expiry (`0`: none) |
| `runtimes.uninstall NAME [FEATURES...] [--kit ...] [--package ...]` | S1 | |
| `runtimes.reset NAME [--dry-run]` | S1 | delete and rebuild from `runtime.toml`; the expiry starts again |
| `runtimes.check NAME` / `runtimes.test NAME PLUGIN` | S0 / S1 | `storage.env_check` / `env_test`, under a use lock |
| `runtimes.fetch [FEATURES...] [--kit ...] [--package ...]` | S1 | fill the store ahead of time, for example before going offline |
| `runtimes.remove NAME [--dry-run]` | S2 | trash a runtime (`debox storage gc` frees the disk). `default` can only be reset (`DEFAULT_RESET_ONLY`). |
| `runtimes.gc [--dry-run]` | S1 | remove expired runtimes (except `default` and pipeline runtimes, which are rebuilt), `auto-*` runtimes unused for `keep_unused_days`, runtimes of pipelines that no longer exist, runtimes a stopped remove left marked (`REMOVING`), and store wheels no runtime uses |
| `runtimes.doctor` | S0 | stale, broken, expired, unused or half-removed (`REMOVING`) runtimes, unpinned packages, store size, each with its fix |

- **Artifacts.** Runtimes are registered as artifacts of type `runtime`.
- **QoL.** Names complete in the shell, `@last` works, and `debox doctor` includes
  `runtimes.doctor`.

### Pipelines and the toolkit

- **Pipelines.**
  - A pipeline is a DAG of steps, kept in a catalog and run by hand *(owner)*. There is no
    scheduler.
  - `pipeline.run` is a runtime operation. Its `plan()` walks the saved document:
    - each source step plans its profile (and with it the engine feature);
    - each lake read asks for read paths;
    - each write plans `dataset.write` as a child.
  - The whole pipeline runs in one runtime with one ticket.
  - A dry run is planned without write answers or deferred writes, so it cannot write
    *(matches the pipeline spec's anti-goal)*.
- **Each pipeline has its own runtime *(owner)*,** named `pipeline-<name>`.
  - **What it holds:** exactly the features its saved document needs. The planner knows them,
    because the document names every source, profile and step.
  - **Why its own:** a change to `default`, or to another pipeline, never changes what a
    pipeline runs with. A pipeline keeps the libraries it was built with until its document
    changes, so a rerun next month uses what the last run used *(call on the reasons)*.
  - **When it is built:** on the first run, or ahead of time with
    `debox pipeline prepare NAME` *(call)*, so the first run doesn't wait for the install. A
    dry run uses the same runtime, so it tests what the real run will use.
  - **When it changes:** a new revision that needs other features updates it before the next
    run (`env_add` / `env_remove`), waiting for running calls as any change does. A revision
    that needs the same features leaves it alone.
  - **Nothing else uses it.** Selection skips pipeline runtimes, and a pipeline never uses
    `default`. Two runs of the same pipeline may share it at the same time.
  - **Its features must install together.** There is no `auto-*` fallback, because one
    pipeline is one ticket in one runtime. With pins from the lock, a clash is known in
    advance (two features declared in `[tool.uv] conflicts`), so `pipeline.save` refuses it
    with `ENV_CONFLICT`, naming the features, before anything runs.
  - **The document may name another runtime instead** (`runtime = "erp-legacy"`, one made by
    hand), as long as it has every feature the plan needs *(call)*.
  - **Expiry and cleanup.** An expired pipeline runtime is rebuilt before the next run, as
    `default` is, because nothing else may run the pipeline. `runtimes gc` removes the runtime
    of a pipeline that no longer exists.
  - **Cost.** One environment per pipeline. uv links files from its cache, so each one costs
    little disk, but the first build of each takes time.
- **Direct pipeline functions** (`pipeline.trim(table)` and the like) run in the main notebook
  *(owner)*. They shape data the notebook already holds, with DuckDB, pyarrow and defusedxml,
  all in main.
- **Pipeline's job is to help with data *(owner)*:** it chains processors and shapes the data
  between them. It reaches sources and files only through those processors.
- **The toolkit** is a plugin, and each kit is one of its operations (`toolkit.<kit>`). A kit
  runs in main when main has all its dependencies (76 of 183 today), and otherwise in a
  runtime with `toolkit[<kit>]`, planned like any call. See "Kits" in the plugins spec.

### Contracts

`debox.contracts` gains:
- `Ticket` and `RuntimeResult`, schema version 1. Readers reject other versions, and ignore
  unknown fields as every contract does.
- The effect record: `module`, `operation`, `params`, `value_file`.
- The cursor's messages: the next-batch request (`size`, or `close`) and the batch message
  (`rows`, `value_file`, `done`).

### Tests

- **Plugins.** A plugin's unit tests run in-process through an **inline executor**: the same
  planner, ticket, stand-ins and effects, with no process and no uv *(call)*. Tests exercise
  the ticket path, and still use fake drivers, no network and a temporary `DEBOX_HOME`.
- **One end-to-end test** builds a real runtime with uv, offline, from a test plugin with no
  outside dependencies. It runs a call, and checks the result, the run history, the effects
  and that no `DEBOX_*` variable reached the worker. It runs in CI.
- **Failure paths:**
  - a child call not in the ticket gives `NOT_GRANTED`;
  - a second envelope for a ticket is refused;
  - a crashed worker gives `RUNTIME_CRASHED`;
  - a conflict creates an `auto-*` runtime;
  - offline gives `PACKAGES_UNAVAILABLE`;
  - a project refuses environment operations, and a runtime refuses project operations;
  - a cursor's next-batch request can't reach anything the ticket didn't grant;
  - an idle cursor closes, and its effects are applied;
  - a session's sweep discards a gone session's temp scopes, and leaves an open session's
    alone;
  - no secret appears in output, errors, run history, the envelope or any file in the temp
    scope.
- **`scripts/affected_tests.py`:**
  - `plugins/<name>/...` selects `plugins/<name>/tests`;
  - a core change selects every unit test and every plugin's tests;
  - a `runtimes` or `storage` change also selects the end-to-end test.
- **`scripts/architecture.py`** also walks `plugins/*/src/` and checks the plugin rules above.

## Changes to the foundation design

- **Goal 5 (workspaces)** gains runtimes as a third kind of environment: managed, for
  execution only, changed only through `runtimes` commands. Projects gain the Makefile-like
  interface of `2026-12-07-projects-design.md`.
- **Who does what:** processors (modules and kits), pipeline (helps with data), storage (files
  and folders only), as the plugins spec's table says.
- **Layout** gains `plugins/`. The module list under "Other modules", and the phases, use
  plugins from Phase 5 on.
- **Import boundary** as above. The driver list is unchanged, but drivers live only in plugins
  (keyring and duckdb also in main).
- **Storage** gains the `runtime`, `store` and `temp` kinds, and every session sweeps temp
  scopes when it opens and closes.
- **Modules** move data with the flows and the standard verbs of the plugins spec
  (`fetch_one`, `fetch_many`, `fetch_all`, `download`).
- **Main's dependencies** gain `requests`, `cryptography` and `defusedxml`.
- **The toolkit** gains an importable interface for every kit, built in the toolkit's phase.
- **Phases:** a new **Phase 4: runtimes** comes before vault. Every later phase moves down by
  one, and builds its module as a plugin.

## Phases (inside the new Phase 4)

1. **Workspace and plugin layout:**
   - the uv workspace and the `plugins/` template;
   - a test plugin;
   - the architecture checker and `affected_tests.py` for plugins;
   - CI;
   - the plugin authoring README.
2. **Core:** `runs_in`, the `plan()` hook and the planner, the `Ticket` and `RuntimeResult`
   contracts, the `Executor` protocol in the Dispatcher, the inline executor, and the shared
   `FetchHandler`, `FileSource`, `FileTarget`, the format options, `FetchConfig` and the
   planner helpers from the plugins spec.
3. **The worker:** stdin and stdout, the stand-ins, buffered runs, Arrow IPC values and
   cursors.
4. **Storage:** the `runtime`, `store` and `temp` kinds, the environment operations, the
   session sweep and the separation from projects.
5. **The `runtimes` module:** catalog, selection, auto install and create, runtimes made by
   hand, expiry, effects, run recording, operations and QoL, and the end-to-end test.
   `toolkit[<kit>]` features work once the toolkit phase gives kits their interface, and
   pipeline runtimes once the pipeline phase builds `pipeline.run` and `pipeline.prepare`.

## Decided by the owner

- **Pins: A, the repository's `uv.lock`** (see "Pins"). The alternative, a fresh resolution
  from the index for each runtime, was turned down: its combinations are untested, and clashes
  would show up only at install time.

## Left to the builder

- The exact framing on stdin and stdout (length-prefixed JSON is fine). *Decided:* see "The
  worker: running one ticket", "The channel".
- How wheels are named and grouped in the store, beyond the flat `--find-links` folder.
  *Decided:* the wheels keep their own file names. `store.toml` records each wheel's SHA-256,
  size, whether it belongs to the build backend, and its users: a runtime uses the wheels its
  `uv.lock` installs plus the build backend's wheels its own fetch needed. Each successful
  `env_add`, `env_remove`, `env_sync` and `env_reset` sets them from the lock and that fetch
  (`env_remove` without one keeps the build wheels the runtime had); `env_fetch(runtime=...)`
  adds the runtime to what it fetched for it. A recorded wheel is used only while its recorded
  hash is one the requirement allows; otherwise it is fetched again.
- The lock that keeps a runtime from changing during a call. *Decided:* see "The `runtimes`
  module", "Settled when it was built (Task 15a)": a gate and one use file per holder, built
  from exclusive OS locks.
- Error codes beyond those named here.
- Which operations of each plugin run in main, following the rule under "What runs where".
- Whether a warm worker pool is worth it: measure start-up time first (a cold `db.fetch_all`
  with pyarrow and the driver imported, and a `files.fetch_all` of a small CSV) and keep the
  numbers.
