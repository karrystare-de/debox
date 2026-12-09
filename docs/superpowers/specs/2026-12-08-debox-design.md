# debox design

Status: approved by the owner with the PR that adds it (2026-12-08). Merged on 2026-12-08 from
five approved designs, which it replaces:
- the foundation design, `2026-12-06-foundation-design.md` (approved 2026-12-06);
- the pipeline design, `2026-12-06-pipeline-design.md` (2026-12-06; adopted, with changes, by
  the foundation design);
- the runtimes design, `2026-12-06-runtimes-design.md` (approved 2026-12-07);
- the plugins design, `2026-12-06-plugins-design.md` (approved 2026-12-07);
- the projects design, `2026-12-07-projects-design.md` (approved 2026-12-07).

Read any of them with `git show c2b9c7d:docs/superpowers/specs/<file>`. Phases 1–4 are built;
the plan in `docs/superpowers/plans/` builds the rest (see "Build order").

This design says what to build and AGENTS.md says how to work. Where they disagree, ask the
owner and fix the one that is wrong.

This is a greenfield build: nothing is deployed and there is no existing state to keep.
Decisions marked *(owner)* were made by the owner, and those marked *(call)* were made without
them. A "Settled when it was built (Task N)" section records what was decided while that task
was built. It is binding, and it wins over the text it settles.

## Intent

debox is a personal, local-first engineering workbench. Each employer, and personal work, is a
separate tenant. Inside each tenant live work, knowledge, tools, data and execution. Everything
is built on **two foundations, storage and catalog**, with **clear separation of concerns and
one gate per action**. That way every domain, today's and later ones (tasks, notes, documents,
dictionaries, tools), is built the same way, and the workbench UI can sit on stable typed
contracts.

It is Phase 01 of the end goal, the owner's "Data Engineering Workbench — Tenant-First UI Screen
Inventory": tenant isolation, workspace context, storage contracts, artifact registry and
relationship model, plus the data path and pipeline built on them. It covers the backend only.

**Managing is split from executing *(owner)*.** debox has many expansion points: database
engines, the lake, APIs, SFTP, mail, the pipeline, the toolkit. Each needs its own drivers. With
one environment, every driver would have to be installed in it, and that is hard to manage: big
installs, version clashes, and a broken driver breaking everything. So:
- **Main** stays light. It runs the CLI, the notebook, the catalogs and the managing modules,
  and it never imports a driver.
- **Runtimes** are separate environments that execute operations. A **runtime manager** picks
  or builds the right runtime for each call, and gives it exactly what that call needs, once.

It works like a homemade Docker *(owner)*: a runtime is a throwaway environment built from a
definition, and it can be reset (deleted and rebuilt) at any time.

**Each part has one job, and data moves one way *(owner)*.**
- Modules and kits process. Pipeline helps with data. Storage only manages files and folders.
- Every module uses the same flows and the same verbs. There is no `db.extract`, `api.get` or
  `file.fetch`: someone who knows one module knows them all. Quick shortcuts exist, but each is
  built from the proper flows, and those flows stay exposed.
- There are exactly two ways to add a processor: a debox module (a plugin), or a toolkit kit. A
  kit gets an importable interface with a config, like a module.

**Notebook work becomes repeatable jobs.** The owner works in notebooks and wants to clean,
reshape and check data, then land it in a lake. Some of that is a one-off on a table in hand.
The rest becomes a job that should rerun the same way later, from any notebook, without the
original notebook's state. So the pipeline is two faces of one library: **direct functions**
that take an Arrow table and return one (`pipeline.trim(table)`), and **saved pipelines** of the
same steps, which can be dry-run while drafting and rerun from a catalog. Lake tables also get
the management features the owner uses (profile, check, reconcile, annotate) and a quality
contract that guards every write.

**Projects are the owner's own space.** A project is a storage scope of kind `project`, with
full permission inside it and no debox access. The owner wants a full project template,
configured in advance (lint, format, test and git ready on day one), and storage acting like a
Makefile for it *(owner)*. That stays storage's job because it is a folder's interface: storage
runs the project's own tools inside the project's folder, and never processes data itself.

## Words used here

- **Tenant:** one employer, or personal work. A folder of its own under `DEBOX_HOME/tenants/`,
  with its own catalogs, vault and files. Every operation except the tenant commands runs in a
  tenant.
- **Main:** the debox environment the owner runs (`run.sh` / `run.bat`, the CLI, the main
  notebook's kernel). Also the main workspace: one per tenant, with full access.
- **Module:** one area of debox with its own `ModuleSpec`, operations, and usually a catalog and
  a scope. The **managing modules** (tenants, storage, notebook, runs, artifacts, vault,
  runtimes) live in `src/debox/`; every other module is a plugin.
- **Plugin:** a package that adds one module (db, dataset, query, pipeline, ...). Its light
  part is importable in main; its drivers come as extras that only runtimes install.
- **Kit:** a toolkit item (a tool or a utility) with an importable interface. Plugins and kits
  are the only two kinds of **processor** *(owner)*.
- **Feature:** what a runtime installs: a plugin plus extras (`db[oracle]`, `dataset`,
  `transfer[sftp]`), or a kit (`toolkit[fixedwidth]`).
- **Operation and handler:** an operation is named `<module>.<operation>` (`storage.create`). A
  handler implements it, with typed `Params`, a safety tier and where it runs (`runs_in`).
- **Safety tier:** `S0`, `S1` or `S2`, declared by every handler. S0 is for reads (and the
  steps a read needs, such as its temp scope), which still run on an archived tenant; S1 and
  S2 change things and are refused there (`TENANT_ARCHIVED`).
- **Dispatcher:** the one gate every call goes through. A **child operation** is one a handler
  dispatches from inside its own call (`context.dispatch`); its **caller** is the calling
  handler's module.
- **Catalog:** a SQLite file of records, one per record-keeping module.
- **Scope:** a storage folder with a record in storage's catalog. Kinds: `folder`, `project`,
  `lake`, `runtime`, `store` and `temp`. A **module scope** is one a module owns.
- **Lake:** a scope of kind `lake`, owned by `dataset`, holding Delta **lake tables**
  (`alias.table`, for example `sales.orders`).
- **Project:** a scope of kind `project`: the owner's own code, environment and Jupyter, with no
  debox access.
- **Runtime:** an execution environment. It is a storage scope of kind `runtime`, owned by the
  `runtimes` module, defined by its `runtime.toml`.
- **Package store:** a storage scope of kind `store` that holds the wheels runtimes install
  from.
- **Temp scope:** a storage scope of kind `temp` that holds one call's scratch files: its
  output values, the files a `download` stages, and a shortcut's buffer. Storage creates it
  and discards it.
- **Environment:** a name such as `dev` or `prod`. It affects execution only: which vault
  profiles resolve. (A runtime's Python environment is its venv, not an environment.)
- **Profile:** a vault entry for one connection: platform, settings, secret references,
  connector config values, environment and classification.
- **Classification:** `public`, `internal`, `confidential` or `restricted`, on scopes, profiles
  and the data that comes from them.
- **Artifact:** a named thing in the registry, with a stable id, a type, common metadata and
  typed links. A **run** is one recorded call; runs are link targets, not artifacts.
- **Plan and planner:** before a runtime operation runs, main plans it: the features it needs,
  the answers it may read, the children it may run and the writes it may ask for.
- **Ticket:** what main hands a runtime for one call: the call, and everything it is allowed to
  see, resolved in advance. Used once.
- **Grant:** one thing a ticket allows: a child operation, an answered read, or a deferred
  write.
- **Effects:** writes a runtime asks main to make for it after the call (register an
  artifact, move a downloaded file into a user folder).
- **Executor:** what runs a runtime operation for the Dispatcher: the runtimes module's
  `RuntimeExecutor` (a worker process in a runtime), or the inline executor in tests.
- **Cursor:** what `fetch_many` opens. It returns the next batch of rows each time it is
  called, as a DB-API cursor does.
- **Flow:** one of the fixed ways data moves (external → Arrow, external → file, ...). The
  **fetch verbs** are `fetch_one`, `fetch_many` and `fetch_all`; **`download`** brings files
  in. A **shortcut** does several flows in one call.
- **Pipeline:** a saved DAG of steps, kept in a catalog and run by hand. A **dry run** runs it
  on a sample and writes nothing.
- **Contract:** quality rules stored with a lake table and checked on every write to it.
- **Task (project):** a command under `[tool.debox.tasks]` in a project's `pyproject.toml`,
  run by `storage.run`.

## Goals

**Foundations and gates**
1. **Two foundations *(owner)*.**
   - **Storage** manages scopes, which are plain folders.
   - **Catalog** is an abstract SQLite-backed base class. Every module that keeps records
     extends it with **its own database file**.
2. **One owner per kind of thing, one gate per action, no bypass *(owner)*.**
   - A module's catalog and its scope are changed only by that module's operations.
   - Others go through its operations via the Dispatcher, including as a **child operation**
     from inside a handler.
   - **Only the dataset module writes lake (Delta) tables.**
   - **Processors that bring data in only fetch or download:** the fetch verbs return Arrow,
     and their `to=` option child-dispatches the dataset write *(owner, as convenience)*;
     `download` brings files in through storage. See "How data moves".
   - Writing an Arrow table into a file is `files.write`, because storage only manages files
     and folders.
3. **Typed configuration everywhere *(owner)*.**
   - Every module and every connector engine has a frozen config dataclass, for example
     `OracleConfig(arraysize, prefetchrows, ...)` and `QueriesConfig(max_text_bytes)`.
   - Every operation takes **keyword-only typed params** declared as a `Params` dataclass.
   - Layering is class defaults < values saved on a vault profile (connector configs) < per
     call. Module configs can be passed when a session opens.
   - **No settings file** *(owner)*.
4. **The single-gate rule is enforced by CI:** an import-boundary test fails the build when a
   module imports another module (see "Import boundary").
5. **Tests are laid out per module and per plugin**, so a change runs only the tests it can
   affect *(owner)*. The full suite runs in CI.

**Tenants, workspaces and environments**

6. **Tenants, physically separate *(owner)*.** Each tenant has its own folder with its own
   catalogs, vault and files. A small global catalog lists the tenants.
7. **Workspaces *(owner)*.**
   - **Main**, one per tenant, runs debox with full access, and its Jupyter has `debox`.
   - **Project** workspaces are managed storage folders with their own environment and
     Jupyter, and **no debox access**. Main reaches a project only through storage, never the
     reverse.
   - **Runtimes** are a third kind: managed environments for execution only, changed only
     through `runtimes` commands, and kept strictly apart from projects.
8. **Environments *(owner)*** (`dev`, `prod`, ...) affect **execution only**: which vault
   profiles resolve. Every other catalog is the same in every environment.
9. **Artifact registry *(owner)*.**
   - Every named thing is an artifact, with a stable id, type, common metadata and typed links.
   - **Runs are link targets, not artifacts.**
   - The registry is the single gate for identity, common metadata and links. Modules keep
     their domain data.

**Runtimes**

10. **Main is light *(owner)*.** Main installs the core packages, the managing modules (tenants,
    storage, notebook, runs, artifacts, vault, runtimes), DuckDB *(owner)*, pyarrow *(call:
    main must receive Arrow tables)*, `requests` and `cryptography` *(owner: so the main
    notebook can use the kits that need nothing else)*, defusedxml *(owner: for the direct
    pipeline functions)*, keyring and the `notebook` extra. It never installs or imports a
    database, lake, transfer or mail driver. (How that is packaged: "The repository".)
11. **A runtime manager runs every driver-bound call in a runtime *(owner)*.**
    - It works out what the call needs (features, profiles, paths, child operations).
    - It uses a runtime that already has those features.
    - If there is none, it installs them into the default runtime.
    - If that install fails, it creates a new runtime and installs them there.
12. **Two runtimes exist by default *(owner)*:** main (with the main notebook) and `default`,
    the executor that grows as calls need features.
13. **Storage is the only gate for runtimes and their packages *(owner)*.** The runtime manager
    never creates a folder, runs `uv`, downloads a package or starts a process itself. It
    dispatches storage operations: create, fetch packages, `uv add`, `uv sync`, reset, run
    checks or tests, start the worker, and create or discard a call's temp scope. Storage
    manages files and folders only, and each folder kind's interface; it never processes data
    *(owner)*.
14. **One-way, single-use tickets *(owner: approach B)*.** A runtime never opens a catalog or
    the keyring. Main resolves everything the call may use before it starts, passes it down
    once, and the runtime cannot ask for more.
15. **Runtimes and projects stay strictly apart *(owner)*.** A runtime is a managed execution
    environment that the owner never edits. A project is the owner's own space, with full
    permission inside it and no debox access. Neither can be used as the other.
16. **Pipelines run through the same flow *(owner)*.** A pipeline run is planned like any other
    call, and executes in **the pipeline's own runtime** *(owner)*, which no other call uses.
17. **A runtime can be reset at any time *(owner)*.** Nothing worth keeping lives in it: data
    is in storage and the catalogs, and its definition is its `runtime.toml`.
18. **Runtimes can also be made by hand *(owner)*.** The owner can create one and add a plugin,
    a kit or a plain library to it. Adding a plugin or a kit installs its requirements and
    marks the runtime as able to run it.
19. **A runtime can expire *(owner)*,** so debox stops using one with stale libraries instead of
    running them. The default is no expiry.

**Processors and how data moves**

20. **Every module beyond the managing ones is a plugin *(owner)*,** shaped like a toolkit item
    (the toolkit is the template). Main imports each plugin's light part: its `MODULE`,
    `Params`, `Config` classes and catalog operations. The CLI, completion, prompts, facades
    and the vault's connector-config checks keep working without any driver installed.
21. **Kits are the only other kind of processor *(owner)*:** toolkit items with an importable
    interface and a config, like a module (see "Toolkit and kits").
22. **Each part has one job, and data moves one way everywhere *(owner)*:** see "Who does
    what" and "How data moves".

**Lake tables and the pipeline**

23. **Lake tables can be managed:** profiled, checked against quality rules, reconciled and
    annotated, and guarded by a **quality contract** checked on every write. "Check" means
    quality rules everywhere; the lake-health check is `dataset.doctor`. See "Dataset".
24. **Direct pipeline functions.** Each takes an Arrow table, or several for `join`/`union`, and
    returns an Arrow table. Check functions return findings instead.
25. **Three ways to build one pipeline** (a list, a chain, handles), all saving the same
    document; **a dry run** of every step that writes nothing; **saved, immutable revisions**
    that run by hand. See "Pipeline".
26. **A saved pipeline is self-contained.** It reruns from any notebook or the CLI with only
    debox, the lakes it names, the vault profiles it names and the saved queries it names (at
    the revisions it pinned when it was saved).

**Projects**

27. A new project can lint, format, test and use git with no setup.
28. The common jobs have short commands: `debox storage lint|format|test|git SCOPE`.
29. An existing project can get the same setup without losing anything it already has.

## Non-goals

- **The VS Code extension, screens and cross-tenant UI views.** The contracts must support
  them, but they are not built now.
- **Scheduling *(owner)*.** A pipeline is a DAG of steps, kept in a catalog and run by hand
  (`debox pipeline run NAME`, or `p.run()` in a notebook). debox has no scheduler, and nothing
  is designed around one.
- **The later domains** (tasks, notes, documents, dictionaries, tool catalog).
- **Multi-user RBAC, billing and organisations.** debox is single-user and local-first.
- **Third-party plugins.** The plugin contract is open, but only debox's own plugins, in this
  repository, are supported now. Discovering outside packages (entry points) comes later.
- **Installing debox from a wheel or index.** debox runs from a checkout, as `run.sh` does, and
  runtimes install debox and its plugins from that checkout.
- **Remote or containerised runtimes.** Runtimes are local folders with uv environments.
- **Mixing projects into runtimes.** Projects keep their behaviour (`storage.run`,
  `storage.notebook`, approved secrets) and the Makefile-like interface of "Projects". They
  never install from the package store.
- **A warm worker pool.** Each call starts a fresh worker process. A warm worker is a later
  option if start-up time hurts (see "Left to the builder").
- **debox access from a project.** A project can't dispatch debox operations, reach a catalog
  or the keyring, except the secrets the owner approved.
- **A plugin or kit inside a project.** Processors run in main or in runtimes only.
- **Mapping's review workflow:** revisions with submit, approve and reject, the spreadsheet
  round trip, and suggestions. The owner doesn't need it, and debox has no `mapping` module.
- **Arbitrary Python inside saved pipelines** (pickles, lambdas). The escape hatch is the `sql`
  step.
- **Distributed execution.** A pipeline runs in one process (its runtime's worker), as every
  debox call does.

## Anti-goals

- **A second route to anything:** a module writing another module's catalog or folder,
  importing another module's code, or a processor writing a lake except through
  `dataset.write`; the runtime manager touching folders, running `uv` or downloading by itself;
  a runtime writing a catalog.
- **A tenant leak:** any path, connection, credential or row of tenant A reachable from a
  session of tenant B.
- **A project workspace that is handed debox, `DEBOX_*` variables, or any secret not approved
  for it.**
- **A runtime that can reach a catalog, the keyring or another tenant** through debox, or that
  receives `DEBOX_HOME` or `DEBOX_TENANT`.
- **A ticket that is written to disk,** logged, stored in run history, or usable twice.
- **A runtime changed other than through `runtimes` commands** (editing its files, running `uv`
  in it), or a runtime being used as a project (or the reverse).
- **Main growing a driver** "just for one operation".
- **A plugin that behaves differently in a runtime than in its unit tests,** because it reached
  around the Dispatcher.
- **Untyped params, or configuration read from ad-hoc places.**
- **Credentials, connection strings or bound values in results, messages, run history, logs,
  saved pipelines or run reports.** This is a standing rule.
- **A saved pipeline that silently depends on the notebook that made it:** its variables,
  imports or working directory.
- **A write that skips the table's contract** because it came by a different route.
- **A dry run that writes anything**, including run history entries that look like real runs.

## Constraints

- Every rule in `AGENTS.md` holds: every call goes through a handler and the Dispatcher, params
  and configs are typed, errors are safe to persist, and contracts are versioned.
- Handlers never import drivers. Large values move as Arrow: in process inside main or inside
  one runtime, and as Arrow IPC files in a temp scope between them.
- Lakes change only through `dataset`, so a pipeline write is a `dataset.write`.
- The protection level matches projects: it **prevents mistakes, not hostile code**. Runtimes
  and projects run as the same OS user with a clean environment, not in a sandbox.
- Linux, macOS and Windows; Python 3.12 everywhere, so runtimes use main's interpreter
  *(call)* and never download Python.
- DuckDB runs with the old `lake.sql` sandbox: external access off, allowed directories only,
  no extension autoload. JSON, ICU and Parquet are built in; XML is not.
- The QoL baseline applies to every new operation (see "Quality of life").
- Test-driven development. CI must be green before a merge.

## How it is built

**Approaches considered (how to build it).**
1. Grow it one merged piece at a time on `main`. Slow, and each step must keep the whole tool
   working.
2. A new core beside an old one. Not applicable to a greenfield build.
3. **Build it on its own branch, `rewrite/foundation`** *(owner's choice)*. Phases landed as PRs
   into that branch, and code and tests were written to this design from the start. The branch
   merged into `main` after Phase 3 (#116), because nothing depended on the old code. From
   Phase 4 on, each phase branches from `main` and merges back into it through a PR.

**The old code is the reference.** The last commit before the rewrite merged stays readable
with `git show dc3289409f21:<path>`. It is the reference for behaviours this design names but
doesn't restate:
- quality rule semantics and the `[[rules]]` TOML format (`src/debox/datasets/quality.py`);
- the DuckDB sandbox and statement checks (`src/debox/lake/`);
- the expression DSL (`src/debox/mapping/dsl.py`);
- the extract, transfer, mail, files, toolkit and backup operations (each plugin's section
  names its source).

Builders port them to the new shape; they don't reinvent them.

## Layout

### `DEBOX_HOME`

```
DEBOX_HOME/
  tenants.sqlite               # TenantCatalog: name, display_name, status (active|archived),
                               #   created_at, archived_at
  tenants/<tenant>/
    catalogs/<module>.sqlite   # one per record-keeping module: storage, artifacts, runs, vault,
                               #   runtimes, dataset, query, pipeline, lookups, ...
    files/                     # storage root: user scopes and module scopes
                               #   (runtimes/<name> and runtimes/store live here)
    temp/                      # the tenant's scratch; TEMP/TMP/TMPDIR point here for its sessions
      scopes/<id>/             # temp scopes
      sessions/<id>.lock       # each open session's lock
      runtimes/<name>/         # each runtime's lock folder
      envs/                    # env_test logs
```
- Tenant names match `^[a-z0-9][a-z0-9_-]{0,99}$`.
- Catalog files are created at mode 0600 in folders at mode 0700.
- A keyring entry is service `debox/<tenant>`, user the profile's id (see "Settled when it
  was built (Task 17a)").
- Git holds fresh source only. State lives under `DEBOX_HOME`, never in the repository.

### The repository *(call)*

```
src/debox/              main package `debox`: core, runtime, contracts, cli, api, session,
                        the worker, and the managing modules
plugins/<name>/         one folder per plugin, package `debox-<name>`, import name
                        `debox_<name>` (see "Rules every plugin follows")
toolkit/                the instant toolkit, a separate project (`debox-kit`)
```
- **Packaging.** The root `pyproject.toml` makes the repository a uv workspace
  (`[tool.uv.workspace] members = ["plugins/*"]`). Main's `main` extra holds every first-party
  plugin, without its extras, from the workspace (`[tool.uv.sources] debox-<name> = {
  workspace = true }`), never the base dependencies: their light parts are importable in main,
  and a runtime gets a plugin only through a call's features. `debox/modules.py` keeps the
  managing modules in `MANAGING`, which the worker reads, and `MODULES` adds the first-party
  plugins' `MODULE`s, imported when main first reads it (see "Settled when it was built (Task
  18a)"); `FIRST_PARTY` names those plugins (`dataset`, `files`).
- **Main's dependencies.** The base dependencies are `pyarrow` and `tzdata` (Windows only).
  The `main` extra adds what main itself uses (duckdb, keyring, requests, cryptography,
  defusedxml, the first-party plugins), and `notebook` adds JupyterLab. Runtimes install
  `debox` with no extras, plus the features a call needs. Drivers live in plugin extras, never
  in main's.
- **The managing modules stay in `src/debox/`:** tenants, storage, notebook, runs, artifacts,
  vault and runtimes.
- **These are plugins:** db (with the oracle, postgres and sqlite engines), dataset, query,
  httpapi, transfer, mail, files, toolkit, backup, lookups and pipeline. Each is built as a
  plugin from the start. A plugin that exists only for tests carries `[tool.debox] internal =
  true` (`plugins/echo/`).

## Core packages and contracts

The core packages are `debox.core`, `debox.dispatch` and `debox.contracts`. They are the only
debox code a module or plugin may import.

### `debox.core`

- **`debox.core.catalog`:** `Catalog(path, migrations)`.
  - **Opening:** numbered migrations recorded in `PRAGMA user_version`, each applied inside
    `BEGIN IMMEDIATE`. A file migrated by a newer debox is refused. WAL mode, `busy_timeout`,
    foreign keys on.
  - **Methods:** `transaction()` (a context manager) and `query`/`execute` helpers returning
    typed rows.
  - Subclasses add their tables as migrations. The base has no domain tables.
- **`debox.core.config`:**
  - `Config` is a frozen `kw_only` dataclass base, validated in `__post_init__`; field types
    are checked against their annotations. A bad value is `INVALID_CONFIG` when the config is
    made. A list is taken for a tuple field (`CsvOptions(null_values=["", "NA"])`, or JSON
    through `from_dict`) and stored as the tuple, so the config stays hashable.
  - `ModuleConfig(Config)` adds `scope: str | None` and `catalog: str | None`.
  - `ConnectorConfig(Config)` is the base for engine configs.
- **`debox.core.params`:**
  - `Params` is a frozen `kw_only` dataclass base.
  - Allowed field types are `str`, `int`, `float`, `bool`, `None`, `Literal`,
    `Sequence`/`Mapping` of those, and nested `Config`.
  - Field help lives in `field(metadata={"help": ...})`. Other metadata keys used here:
    `secret` (never recorded), `unrecorded` (run history keeps how many items, as
    `"<2 not recorded>"`, never the items: `storage.write_files`' `names`; None stays
    None), `complete` (`"profile"`, `"scope"`, `"operation"`: what the shell completes, and
    `"profile"` is also planned automatically), `params_of` (a dict of another operation's
    params) and, in kits, `file`.
  - `parse(cls, raw: Mapping) -> Params` refuses unknown, missing and wrongly typed keys with
    `INVALID_PARAMS`. It coerces only CLI strings for `int`/`float`/`bool`
    (`parse(..., from_cli=True)`). From any caller, a list is taken for a tuple field
    (`columns=["id"]` for `tuple[str, ...]`) and made the tuple. A refusal names the field's
    whole type and what was given, with its items' types (`expected tuple[int, ...], got list
    of str`); the hint says what holds the values and what each one is, with an example
    (`Set ids to a list or tuple of int, e.g. ids=[1]`). Values are never echoed.
  - `sanitize` drops secret fields and every bind value before a run is stored, and keeps an
    `unrecorded` field as its count.
- **`debox.core.tenant`:**
  - `TenantContext(name, root, environment, archived)`, frozen, with `catalog_path(module)`,
    `files_root`, `temp`.
  - `TenantCatalog` holds the global list.
- **`debox.core.ids`:** `new_id() -> str`, a 26-character time-ordered ULID from `os.urandom`
  and the clock.
- **Shared by dataset and pipeline** *(owner)*, built in Phase 6 and ported from the old code.
  They are pure Python and import no driver. Both plugins import them from core, which the
  import boundary allows; neither imports the other.
  - **`debox.core.sql`** (Task 19, built for `dataset.fetch_*(sql=...)`), from the old
    `src/debox/lake/` statement check, `_sql_error` and sandbox:
    - `single_select(con, sql, *, code="READ_ONLY_SQL")`: anything but exactly one `SELECT`
      is refused with `code` (the `sql` rule passes `INVALID_RULES`); blank SQL before it is
      parsed. `con` is the caller's DuckDB connection, typed by the `Statements` protocol
      (`extract_statements`, each statement's `.type.name`).
    - `sql_error(exc)`: a DuckDB error as a `DeboxError`, judged by its class name.
      `ParserException`, `BinderException` and `CatalogException` keep DuckDB's words
      (`SQL_ERROR`); `PermissionException` is `SQL_SANDBOX_REFUSED`; any other names its type
      only (`SQL_ERROR`), because DuckDB puts row values in its other messages. A plain
      `OSError` (Arrow's, for a failure while a result streams) names DuckDB's kind from the
      start of its text instead, when the kind is on `STREAM_ERROR_KINDS` (Conversion,
      Invalid Input, Out of Range, Out of Memory, IO); nothing after the kind is kept.
    - `sandbox_statements(allowed, temp)`: the `SET`s that lock a connection in (see "SQL").

    `dataset.fetch_*(sql=...)`, the `sql` rule and the pipeline's `sql` step use all three.
  - **`debox.core.dsl`** (plan Task 20): the expression language, from the old
    `src/debox/mapping/dsl.py` (see "Expressions"): `parse(expr)`, `to_sql(expr, columns)`,
    `predicate_to_sql(expr, columns)` and `ExpressionError`. `ast` in, DuckDB SQL text out.
  - **`debox.core.rules`** (plan Task 20): the rule engine, from the old
    `src/debox/lake/rules.py`. It holds the rule definitions, their validation and their
    compilation to SQL text over a named view (see "Quality rules"); `expect` compiles with
    `debox.core.dsl`. It imports no driver: it runs the compiled SQL on a connection its
    caller opens (`evaluate`). Dataset and the pipeline's `check` step each open their own
    sandboxed DuckDB under `types/duckdb/` and pass it in.
- **`debox.core.classification`** (Task 18a): `LEVELS`, `strictest(*levels)` and
  `check_classification(value, target, allow, scope=)`, which refuses data stricter than its
  target with `CLASSIFICATION_BLOCKED` (hint: `--allow-classification`) or returns the
  override `allow` granted. Storage, the vault and dataset use them.
- **Shared helpers** (built in Phase 4, used by storage and runtimes alike): `debox.core.names`
  (the scope segment rule, `SEGMENT`, `is_reserved`), `debox.core.locks` (`try_lock`,
  `wait_for`, `LockFolder`, `remove`), `debox.core.paths.path_too_long` and
  `debox.core.shell.quoted`. Their rules are in "Settled when it was built (Task 14)", "(Task
  15a)" and "(Task 16b)". `debox.core.sizes` (Task 22): `human_size` and `Progress`, a long
  copy's throttled progress lines on a terminal's stderr (see "Settled when it was built (Task
  22)").

### `debox.contracts`

- **Result contracts:** `ExecutionResult`, `Issue`, `Status`, `ErrorCategory`.
- **Runtime contracts:** `Ticket` and `RuntimeResult`, schema version 1 (see "Planning a call"
  and "Results, effects and run history"); the effect record (`module`, `operation`, `params`,
  `value_file`); the cursor's messages: the next-batch request (`size`, or `close`) and the
  batch message (`rows`, `value_file`, `done`).
- **Versioning.** Every contract has a schema version. Readers ignore unknown fields and reject
  other schema versions. Removing or changing a field needs a new schema version.

## Handlers and the Dispatcher

### Handlers

- **Every call goes through a handler and the Dispatcher** (CLI, notebooks, scripts,
  sessions). Only unit tests may drive a handler or internals directly.
- **Lifecycle.** `Handler` (in `debox.dispatch`) keeps the lifecycle `on_init` / `on_handle` /
  `on_shutdown` and the tracked state machine. `on_shutdown` must tolerate a partial init.
  Nobody calls the hooks but the Dispatcher.
- **What a handler declares:** a stable `<module>.<operation>` name, `params_cls`,
  `safety_tier`, `module`, and `runs_in: Literal["main", "runtime"]`, default `"main"`
  *(call)*. `Dispatcher.register` refuses any other `runs_in` with `INVALID_RUNS_IN`.
- **A runtime handler may implement `plan(params, planner)`** (see "Planning a call").
- **Expected failures** raise `HandlerError(category, CODE, message)` with a stable upper-case
  code and a `hint` that says how to fix it.
- **Hidden, child-only operations** (internal steps such as `vault.secret` or
  `storage.temp_create`) are not in the CLI. A top-level call gets `CHILD_ONLY`.

### Modules: `ModuleSpec`

Every module and plugin exports `MODULE = ModuleSpec(...)`, with:
- `name`, `config_cls` and `handlers`;
- `owns_scope` and `scope` (its scope's top-level name, by default its name; `notebooks` for
  `notebook`);
- `artifact_types`: the artifact types it registers;
- `connector_configs`: platform → `ConnectorConfig` class. The plugin whose `connector_configs`
  contains a platform owns that platform's feature;
- `run_store`: set by the module that keeps run history (`runs`); the session injects it;
- `executor`: set by the one module that runs runtime operations (`runtimes`). A second module
  that sets it is refused with `EXECUTOR_EXISTS`.

No module may be named `session` (`MODULE_NAME_RESERVED`).

### The Dispatcher

- It builds `params_cls` from the request before `on_handle`.
- It refuses S1+ operations when the tenant is archived (`TENANT_ARCHIVED`); the planner
  refuses an S1+ child or deferred write the same way (see "Tiers" under the fetchers).
- It records runs through the injected `RunStore`.
- **Child dispatch:** `context.dispatch(op, value=None, **params) -> Outcome` runs on the same
  Dispatcher and tenant, records `parent_run_id`, and sets `request.caller` to the calling
  handler's `module`. A top-level call has `caller=None`.
- **Routing.** For a `runtime` operation, it parses the params, runs the preflight checks and
  records the run as for any call. Then it hands the request to the injected `Executor`
  instead of calling `on_handle`. The `runtimes` module provides the executor through its
  `ModuleSpec`, the same way `runs` provides the `RunStore`. The core packages never import a
  module. A runtime operation dispatched with no executor fails with `NO_EXECUTOR`.
- **Session calls.** `Dispatcher.session_call` dispatches for the session itself (caller
  `session`), and `Dispatcher.session_id` names the session (see "Temp scopes").
- **Cursors.** `Dispatcher.next_batch`, `close_cursor` and `release_cursor` (see "Cursors").
- **Reserved names.** `Dispatcher.register` refuses a param named like a global CLI flag
  (`PARAM_NAME_RESERVED`; see "Reading a file (`FileSource`)").
- **Registered modules.** `dispatcher.modules()` returns the registered specs, which is how
  storage reads `owns_scope` and vault finds `connector_configs`.

### What runs where

- **Every handler declares `runs_in`.**
  - An operation runs in main only if it needs nothing beyond main's own dependencies.
    Examples: catalog operations like `query.save`, `dataset.annotate` and
    `dataset.contract`.
  - Everything that touches a driver, a Delta table or a remote system runs in a runtime.
    Examples: `db.fetch_*`, `dataset.write`/`fetch_*`/`check`, `httpapi.fetch_*`,
    `files.fetch_*`, every `download`, and `pipeline.run`. "The plugins at a glance" lists
    them all.
- **The main notebook** runs in main. `s.db.fetch_all(...)` in a notebook takes the same route
  as the CLI, and the table comes back to the notebook as Arrow.

## Import boundary

`tests/unit/core/test_architecture.py` runs the checker, `scripts/architecture.py` (run it with
`uv run python scripts/architecture.py`). It parses every file under `src/debox/` and
`plugins/*/src/` with `ast`, and fails the build in these cases:
- **A cross-module import:** a module or plugin (any top-level package except `core`,
  `runtime`, `contracts`, `cli` and `api`) imports debox code other than itself, `debox.core.*`,
  `debox.dispatch` or `debox.contracts`. Another module is reached through child dispatch
  (`context.dispatch`), never by import.
- **A driver outside its engine:** a driver package (`oracledb`, `psycopg`, `paramiko`,
  `exchangelib`, `keyring`, `deltalake`, `duckdb`) imported outside `<module>/types/<engine>/`
  (in a plugin: `plugins/<name>/src/debox_<name>/types/<engine>/`). `keyring` is allowed only
  in `vault`, in main. `deltalake` and `duckdb` are allowed only in `dataset` and `pipeline`.
  Drivers are imported lazily. The main package imports no driver except keyring.
- **The CLI or facade roots reaching into handlers:** `debox.cli`, `debox.api`,
  `debox.session` and `debox.modules` may import only each module's and plugin's `cli` and
  `facade` submodules and `MODULE`.

A plugin's light part (everything outside `types/`) imports with only `debox` installed (see
"Rules every plugin follows").

## Sessions, tenants and the CLI

### Sessions

- `debox.session(tenant=None, environment=None, **module_configs) -> Session` opens one
  Dispatcher bound to one `TenantContext` for its whole life.
  - The tenant comes from the argument, then `DEBOX_TENANT`, then the single tenant if exactly
    one exists. Otherwise `TENANT_REQUIRED`.
  - An unknown tenant gives `TENANT_NOT_FOUND`.
- **Tenant lock per process.**
  - When `DEBOX_TENANT` is set (by `run.sh` or a launcher), `debox.session()` refuses any other
    tenant (`TENANT_LOCKED`).
  - Every path argument (`storage.copy_in` sources, `outside=` files) is refused if it
    resolves under `DEBOX_HOME/tenants/` outside the session's own tenant
    (`OTHER_TENANT_PATH`).
- **Temp scopes.** Every session (a notebook, a script, a CLI command) sweeps its temp scopes
  when it opens and when it closes (see "Temp scopes").
- **Module configs travel in the ticket** (see "Planning a call"). Configs are typed and never
  hold secrets.
- A session dropped without `close()` is closed for it (see "Settled when it was built (Task
  15b)").

### Tenants

- `debox tenant create|list|show|archive|unarchive`. These are the only operations without a
  tenant context, and they own `TenantCatalog`.

### The CLI

- `debox [--tenant T] [--environment E] <module> <operation> [--field value ...]`. Arguments are
  generated from `params_cls`. `--json` prints the result contract. An operation's dashed name
  works as well as its own (`fetch-many`, `fetch_many`).
- **Several values.** Any tuple or list param takes several values (see "Settled when it was
  built (Task 14)"). A mapping param with text keys takes a repeated `--settings KEY=VALUE`
  (each VALUE read as JSON when it is JSON and reads back the same, else as text) or one JSON
  object (see "Settled when it was built (Task 17a)").
- **Asked for in a terminal.** A required param left out is asked for; so is an optional one
  whose field is marked `ask` (Enter leaves it out; a secret one is typed hidden).
- **Files** can be given as one `dir/name` argument (see "Files: scope, folder and name").
- **Run scripts.** `run.sh TENANT` / `run.bat TENANT` set `DEBOX_HOME` to the current folder,
  `DEBOX_TENANT`, and `TEMP`/`TMP`/`TMPDIR` to the tenant's `temp/`, then start the main
  workspace's Jupyter. They keep using main's environment (the checkout's `.venv` from
  `uv sync`); runtimes never use it.

## Storage

Storage manages files and folders only, and each folder kind's interface (a project's tasks, a
runtime's environment). It never reads, converts or reshapes data *(owner)*.

### Scopes and the storage catalog

- **`StorageCatalog` tables:**
  - `scopes`: name, kind (`folder|project|lake|runtime|store|temp`, fixed at creation), status
    (`open|done|archived`), alias (lakes), classification
    (`public|internal|confidential|restricted`), purpose, owner (module name or NULL),
    created_at and updated_at. A temp scope's row also names the module it was made for and the
    session that made it;
  - `trash`: id, scope, relative path, kind, lake_table, deleted_at;
  - `project_state`: scope, scaffold commit, approved secrets (name → vault profile), last
    snapshot.
- **Scope names** are `/`-separated segments matching `^[a-z0-9][a-z0-9_.-]{0,99}$`, at most 8
  deep. Windows reserved names are refused (`core.names.WINDOWS_RESERVED`, the one list
  `dispatch.files.safe_name` uses too: `con`, `prn`, `aux`, `nul`, `com0`-`com9`,
  `com¹`-`com³`, `lpt0`-`lpt9`, `lpt¹`-`lpt³`, `conin$`, `conout$` and `clock$`, in any case
  and with any extension), and so is a new name (create, rename, move, restore as) with a
  segment ending in a dot, which Windows drops (fix round 3). The one list covers every
  name debox makes a folder or a file of: scope, tenant, dataset table
  (`debox_dataset.refs`), runtime (`runtimes.common.check_name`, a runtime's lock folder
  included) and environment names (`core.tenant.check_name`), each refused as
  `INVALID_NAME`. A name made before the list grew (`com0`) is refused as well, never let
  through (final fix round). Projects, lakes, runtimes and
  stores are sealed: they hold no child scopes and can't be nested.
- **Who creates each kind.** The owner creates `folder`, `project` and `lake` scopes. Only the
  `runtimes` module creates `runtime` and `store` scopes, and only storage creates `temp`
  scopes; a top-level `storage.create` of either is refused with `KIND_RESERVED` (see
  "Runtime scopes and the package store" and "Temp scopes").

### Operations

- `create` (with `LakeConfig` / `ProjectConfig` for those kinds), `show` (`--size` reports the
  scope's bytes), `list`, `mark`, `rename`, `move`, `trash`, `restore`, `gc` (empties the
  trash);
- `mkdir`;
- **One name rule for every write** (fix rounds 2 and 3): `write_file`, `write_files`,
  `mkdir` and `copy_in` run each name of the target path through `scopes.check_names`
  (`safe_name`) before anything else, dry runs included: `INVALID_NAME`. `copy_in` checks
  every file and folder name a copied folder holds too, from the folder's own listing
  (Windows can't open `b.csv ` by its plain path, so the copy's walk would leave it out),
  and names it by its path under the target. A copy into a temp scope (`planner.stage`)
  keeps an outside file's own name: nothing is written into a scope from there.
- `write_file` (bytes, or a staged file; see "`storage.write_file`"; `dry_run=True` checks
  the target and writes nothing). An Arrow table is written by `files.write`, which replaced
  `storage.write_parquet` (the old name says so: `MOVED_OPERATIONS`);
- `write_files` (hidden, for modules: many staged files in one call; see
  "`storage.write_files`");
- `path` (resolve for reading; `write=True` only for the owner), `search`;
- `copy_in` (from another scope or an outside path into a scope; see "Files from outside
  debox");
- `approve_secrets`, `notebook`, `run` and the Makefile operations (see "Projects");
- the environment operations (see "Environment operations");
- the temp scope operations (see "Temp scopes");
- `doctor` (see "Doctor").

### Module scopes

- Created by storage on a module's first use, with `owner=<module>`.
- Writes into an owned scope are refused unless `request.caller == owner` (`SCOPE_OWNED`).
  Reads are open to everyone.
- Users cannot rename, trash or re-kind module scopes.
- The vault owns no scope.

### Lakes

- A lake is a scope of kind `lake` with `owner="dataset"`.
- Every storage write inside it is refused (`LAKE_READ_ONLY`), except trashing or renaming the
  whole lake, which only the user does.
- The dataset module writes inside the lake itself, after `storage.path` resolves the folder for
  it as owner.
- Storage writes `lake.toml` (alias, classification, purpose) into the lake folder, so the
  folder makes sense without debox. `storage.doctor` finds one that is missing or out of step
  with the scope (`LAKE_TOML_DRIFT`, Task 21b).

### Owner writes, classification and cross-catalog steps *(calls, from the builder check)*

- **Owners write inside their own scope directly.**
  - **Resolving the path:** storage stays the single gate for creating, locating, moving and
    trashing scopes. A module gets a writable folder with `storage.path(scope, relative,
    write=True)`, which storage grants only when `request.caller == owner`. The module then
    writes its own files there: Delta for `dataset`, run folders and DuckDB `COPY` for
    `pipeline`, SQL files for `query`.
  - **Everyone else**, users included, writes only through `storage.write_file` (which
    `files.write` and every `download` use), and it refuses owned scopes and lakes.
  - **Removing a table:** `dataset.drop` child-dispatches `storage.trash(lake_table=True)`,
    which storage allows for the lake's owner; `dataset.restore` child-dispatches
    `storage.restore`, which refuses anyone else's restore of a lake table.
- **Classification is enforced, not just stored.**
  - **Carrying it:** `Outcome.classification` carries the strictest level of the data a call
    returns: the profile's level for a fetch from a source (part of the `vault.resolve`
    answer), the scope's or the lake's for internal reads, and `internal` for a file copied in
    from outside (as `copy_in` rates it).
  - **Checking it:** `dataset.write`, `files.write`, `storage.write_file` and
    `storage.copy_in` refuse data stricter than the target scope (`CLASSIFICATION_BLOCKED`).
  - **Override:** a per-call `allow_classification=<level>` overrides one write. It is
    recorded in the run and never stored in a saved document.
- **Steps that touch several catalogs** (for example creating a scope and then registering its
  artifact):
  - the owning record is written first and the artifact registered second;
  - if the second step fails, the handler undoes the first when that is a single local undo
    (delete the new row and folder);
  - otherwise the run records the gap as a warning `ARTIFACT_MISSING`, and `artifacts.doctor`
    re-registers it.

### `storage.write_file`

- It takes bytes, or `staged`: a file inside a temp scope, moved into place with `os.replace`
  (`NOT_STAGED` for any other path). Large files are never held in memory.
- `if_exists` is `fail` (`FILE_EXISTS`, listing the files), `overwrite` or `skip`.
- A path whose nearest existing part is a file (`a.txt/b.txt`) is `NOT_A_FOLDER` (CONFLICT),
  in the write, its dry run (`write_action` decides both) and `storage.mkdir`.
- Every name in the path goes through `safe_name` first (`scopes.check_names`, fix round 2):
  one it changes or refuses is `INVALID_NAME`, on every platform. That is a character
  Windows forbids (`b.csv:stream` writes a stream, `b?.csv`, a NUL), a backslash, a trailing
  dot or space (Windows drops it), a device name (`nul`, `com0.txt`; the one list in
  `core/names.py`) or more than 255 bytes. Before, `nul` and a NUL character failed in the
  file system as `UNEXPECTED_ERROR`. `..`, a drive and an absolute path stay the gate's
  (`PATH_OUTSIDE_SCOPE`). The hint says the rule in the one wording
  (`dispatch.files.WINDOWS_NAME_RULE`, final fix round) that `check_folder`'s hint, a file
  `to_name`'s (`files.write`, `files.pack`) and `ARCHIVE_UNSAFE_NAME`'s hint give too.
- A path longer than the system allows (`core.paths.path_too_long`: winerror 206, or 3 for
  a path of 260 characters or more while Windows' long paths are off; `ENAMETOOLONG`) is
  `PATH_TOO_LONG` (RESOURCE) with `LONG_PATHS_HINT`, whether making a folder, writing the
  file or moving a staged one in fails (`write_atomic`, final fix round; before, it was
  `UNEXPECTED_ERROR`). No folder made for it stays: `_mkdirs` undoes what it made when one
  fails. Core can't tell whether long paths are on, so a dry run says `would_write`.
- Its report has `path`, `scope`, `rel_path`, `size`, `sha256` and `action` (`written`,
  `overwritten` or `skipped`). A skipped file reports what is on disk.
- `dry_run=True` (Task 24a) runs the gate, the level check and `if_exists`, and the source
  given (a missing `from_file`, text for bytes, a `staged` path outside a temp scope), then
  writes nothing: `action` is `would_write`, `would_overwrite` or `would_skip` (with the
  `size` and `sha256` of what is there), or it fails as the write would. With no source it
  checks the target alone, which is how `files.write` asks before it reads a row.
- Run history keeps `action` and `dry_run` (fix round 1), so a dry run's child run reads
  apart from the write in `debox runs show` and `runs list --where dry_run=true`.

### `storage.write_files`

Many staged files in one call (Task 24b fix round 1: `files.unpack` made two `write_file`
child runs per member, 4,002 for 2,000 members). Hidden: modules call it, the CLI and the
facades leave it out.
- Params: `scope`, `names` (each file's path under `dir`), `dir=""`, `staged` (internal: a
  folder in the caller's temp scope holding each file at its name, needed unless
  `dry_run`), `if_exists`, `allow_classification`, `classification` (internal) and
  `dry_run`.
- **Every target is checked before the first write**, with `write_file`'s own code: the
  names (`INVALID_NAME`, `write_file`'s `check_names`), the gate (an owned scope
  `SCOPE_OWNED`, a lake `LAKE_READ_ONLY`, a link out of the scope `PATH_OUTSIDE_SCOPE`), the
  level (`CLASSIFICATION_BLOCKED`), `write_action` (`FILE_EXISTS`,
  `NOT_A_FOLDER`, a skip). Each file keeps its own path, so `FILE_EXISTS` offers no free
  names (final fix round): its hint names `if_exists` ('overwrite' or 'skip') and writing
  into an empty folder, or, for a folder in a file's place (which no `if_exists` passes),
  moving the folder or writing into an empty one. Two names for one file (`x/../a.csv`, or `A.CSV` where case does
  not matter, by the gate's real name) and a name that is a file and a folder of another are
  `INVALID_PARAMS`. Then each staged file to write must be inside `staged` (`NOT_STAGED`;
  `staged` itself must be a folder of a temp scope of the session) and exist
  (`FILE_NOT_FOUND`). A refusal names the file's path in the scope; nothing is written.
  The gate and the level judge a file by its folder (the scope holding it, its owner, a
  link on the way, another tenant), so they run once per folder: once per file took 4 ms on
  Windows, 8 s for 2,000 files. A file takes the whole gate where its own name could change
  the answer: when the name is a scope's (a lake or a nested scope, whether its folder is
  there or was deleted by hand; the scope names are read once per call), when the file is
  itself a link, or when its last name is not a plain one (`..`, a drive). So a call refuses
  exactly what `write_file` would for each name (fix round 2; a test compares the two).
  Shortcut (fix round 3, in `_Places`' docstring): the scope set and the per-folder
  results are taken once per call, so a scope created, deleted, re-levelled or made a lake
  during a long call is not seen. Upgrade if another writer can change scopes during a
  call: a cheap fingerprint of the scopes taken with them and compared just before the
  moves, re-gating every file if it changed.
- **Then each file is moved into place** by `write_atomic` with `write_file`'s staged mover
  (the hash left out: the report has none). A failure once a file is written is `PARTIAL`:
  the error keeps its code and category (a plain `OSError` is `WRITE_FAILED`), its message
  adds "N files before it were written", and its hint starts "Trash them with debox storage
  trash SCOPE PATH (each path in `written`), or keep them and run the call again with
  --if-exists skip". Nothing is deleted (A8). A failure before any write is the error as it
  is; a path too long is `PATH_TOO_LONG`, as for `write_file`.
- `dry_run=True` runs every check (and the staged files', when `staged` is given) and writes
  nothing; `actions` maps each path to `would_write`, `would_overwrite` or `would_skip`.
- Report: `scope`, `written` and `skipped` (paths in the scope as given, `dir/name`, so a
  caller finds its own; a dry run's would-be),
  `written_count`, `skipped_count`, `bytes` (written; none in a dry run),
  `classification_override` (the laxest target's: every file has the one level), `dry_run`.
  Run history keeps the counts, `bytes` and `dry_run`; the params row keeps `names` as
  `"<N not recorded>"` (the `unrecorded` metadata), never the names.

### Temp scopes *(owner)*

A temp scope is a storage scope of kind `temp` that holds one call's buffers and is thrown away
after it.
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
  - The executor asks storage for a call's temp scope, as it asks storage for everything else.
    A crashed session's leftovers go at the next session's sweep.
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

## Workspaces

- **Main:** `debox notebook` starts Jupyter in the `notebooks` module scope with
  `DEBOX_TENANT` and the environment set. `debox` is importable there.
- **Project:** `debox storage notebook SCOPE` starts Jupyter in the project's own uv
  environment. Its environment holds only the project's approved secrets: no `DEBOX_*`, and no
  debox on the path.
- **Runtime:** a managed environment for execution only, changed only through `runtimes`
  commands (see "Runtimes").
- **Data flow:** data goes into a project through `storage.copy_in` or `files.write` (which
  replaced `storage.write_parquet`). Main reads a project's results through `storage.path` and
  `storage.list`, or `files.fetch_*` of a file. A project has no route back.
- **Strict separation *(owner)*.** Environment operations refuse a `project` (`NOT_A_RUNTIME`),
  and `storage.run`, `storage.notebook`, `storage.approve_secrets` and the Makefile operations
  refuse a `runtime` (`NOT_A_PROJECT`).

### Project boundary strength *(owner: personal use, hygiene level)*

- **The boundary prevents mistakes, not hostile code.** Project code runs as the same OS user,
  with a clean environment: no `DEBOX_*`, debox not on its path, and only its approved secrets.
  It is not sandboxed.
- **Secrets the project asks for** must be approved before a run (`SECRET_NOT_APPROVED`), and
  approval is the owner's act. They reach the project as environment variables, and nothing
  else from debox does.
- **Approving secrets asks for confirmation** when run from an interactive terminal
  (`approve_secrets` prompts with the profile names). Non-interactive callers must pass
  `confirm=True`. The README states that anything able to run debox in main can approve.
- **Upgrade path:** an OS sandbox or a separate user per project, if debox ever leaves personal
  use.

## Artifacts (module `artifacts`)

- **`ArtifactCatalog`:**
  - **`artifacts`:** id (ULID), type, module (owner), name (unique per type), workspace (`main`
    or a project scope name), description, tags (JSON array), classification, status
    (`active|archived|superseded`), superseded_by, created_at, updated_at;
  - **`links`:** id, source_id, type, target, created_at.
- **Link types** *(call)*: `explains`, `supports`, `references`, `derived_from`, `produced_by`,
  `depends_on`, `part_of`, `supersedes`, `related_to`.
  - A target is an artifact id or `run:<run_id>`.
  - Removing an artifact deletes its outgoing links. Incoming links become broken, and
    `artifacts.doctor` lists them.
- **Operations:**
  - **owner-only** (`request.caller` must equal the artifact's module): `register`, `rename`,
    `remove`, `set_classification`;
  - **open:** `get`, `find` (type, part of a name or with `exact` the whole name, tags,
    text), `recent`, `related` (both directions), `tag`, `untag`, `describe`, `set_status`
    (archive, supersede), `link`, `unlink`, `doctor`.
- **Types registered by modules:**
  - `scope`, `project`, `lake` (storage);
  - `lake_table` (dataset);
  - `query` (query);
  - `pipeline` (pipeline);
  - `profile` (vault);
  - `notebook` (notebook);
  - `runtime` (runtimes).
- A runtime may register an artifact only as a deferred write. `register` takes an `id` from
  storage alone (`NOT_OWNER`), so the write is deferred without `allocate` and artifacts gives
  it its id when main applies it.

## Runs (module `runs`)

- **`RunCatalog`** holds, for each run: id, operation, module, tenant, environment,
  parent_run_id, caller, status, started_at, finished_at, sanitized params, the result
  contract, and `artifacts` (the ids the operation touched).
- The Dispatcher writes through the `RunStore` protocol that `runs` implements, injected when
  the session is built.
- **Params are sanitized** before storing: secret fields and every bind value are dropped,
  and an `unrecorded` field (a batch's names) is kept as how many it holds.
- **History keys.** A handler names report keys that run history keeps (`history_keys`). A
  runtime call also keeps `runtime`, `installed` and `ticket_id`, never the ticket.
- **Operations:** `runs.list`, `runs.show`, `runs.recent`. `runs.list --where KEY=VALUE`
  filters on a key run history keeps, compared as text; `true` or `false` (any case) match a
  yes/no value, which SQLite would otherwise read as 1 or 0.
- A call stopped with Ctrl-C is recorded as `cancelled`. A pipeline's dry run is labelled
  `dry_run` and never counted as a real run (see "Execution").

## Runtimes

A runtime-bound call goes: main plans it, storage gives it a temp scope, the runtimes module
picks or builds a runtime, storage starts a worker there, main sends one ticket, the worker
runs the call and sends one result, and main applies the result's effects through the normal
gates.

### Approaches considered (how a runtime gets what it needs)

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
    grants one write (see "Child calls inside a runtime");
  - `planner.stage(path)`, `planner.fetch_targets(params)` and
    `planner.download_targets(params, classification=...)`: see "Shared params and planning";
  - `planner.use_runtime(name, *, made_for=None)`: names the runtime the call must run in (a
    pipeline's own, or one its document names; see "Each pipeline's own runtime").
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
  - `NEEDS_DATASET`: `planner.fetch_targets` was given `to=` and no `dataset.write` is
    registered;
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
  - the debox version and the plugin versions main runs: each `debox-<name>` distribution the
    ticket's calls name (the modules the worker loads), so `RUNTIME_STALE` covers plugins;
  - the tenant name and environment (no paths to the tenant's catalogs);
  - the runtime the call runs in (`Ticket.runtime`), so the worker's hints name it;
  - the run id, the operation and its full params, binds included (the ticket is never
    stored). A top-level call's internal fields are left out: only a calling module can set
    them;
  - `caller`: the module that called the operation in main, or none for a top-level call.
    The runtime parses the params with it, as main did, and the handler sees it as
    `request.caller`;
  - `features`;
  - the session's configs for the plugin modules its operations use;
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
details)*. A pipeline run skips it and uses its pipeline's own runtime (see "Each pipeline's own
runtime"). For every other call:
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

How this is built (locks, `ensure_runtime`, rebuilds, the auto flags, progress lines) is in
"Settled when it was built (Task 15a)".

### Runtime scopes and the package store

Storage has two sealed scope kinds, **`runtime`** and **`store`**, owned by `runtimes` *(call on
the names)*.
- **Layout.** The module scope is `runtimes/`. Runtimes are `runtimes/<name>`, and the
  tenant's one store is `runtimes/store`.
- **Who creates them.** Only the `runtimes` module, through `storage.create`. A top-level
  `storage.create --kind runtime` is refused with `KIND_RESERVED` and the hint
  `debox runtimes create NAME`.
- **Who writes in them.** Only storage's own environment operations, never the owner through
  `storage.path(write=True)` (`ENV_MANAGED`), and never the owner directly. Users can `show`
  and `list` them. Only `runtimes.remove` (through `storage.trash` as owner) deletes one.
- **Strict separation from projects *(owner)*.** Environment operations refuse a `project`
  (`NOT_A_RUNTIME`), and the project operations refuse a `runtime` (`NOT_A_PROJECT`).

A runtime scope holds:
- `runtime.toml`, its definition:
  - `features`: the plugins and kits it can run (`db[oracle]`, `toolkit[fixedwidth]`);
  - `packages`: plain libraries added by hand (`requests`). They mark nothing as runnable;
  - `expires_after_days` (none by default) and when it was last built;
  - Python `3.12`, and the debox source it was built from (the checkout), and each plugin's
    `pyproject.toml` hash (`plugin_hashes`);
- a generated `pyproject.toml` (`package = false`) and `uv.lock`. It locks for this system
  only (`[tool.uv] environments`: main's `sys_platform`, `platform_machine` and
  `implementation_name`), because the store holds only this system's wheels: a package only
  another system needs (`tzdata ; sys_platform == 'win32'` on Linux) is never fetched;
- `.venv/`.

`runtime.toml` is the whole definition: reset deletes everything else and rebuilds from it.

The store holds:
- a flat `wheels/` folder that uv reads as `--find-links`, with each wheel checked against its
  hash. The wheels keep their own file names;
- `store.toml`, listing which runtime uses which wheel (for gc). It records each wheel's
  SHA-256, size, whether it belongs to the build backend, its users and when it was last
  fetched (`fetched_at`). A runtime uses the wheels its `uv.lock` installs plus the build
  backend's wheels its own fetch needed. Each successful `env_add`, `env_remove`, `env_sync` and
  `env_reset` sets them from the lock and that fetch (`env_remove` without one keeps the build
  wheels the runtime had); `env_fetch(runtime=...)` adds the runtime to what it fetched for it.
  A recorded wheel is used only while its recorded hash is one the requirement allows;
  otherwise it is fetched again;
- `.uv-cache/`, the uv cache, so no tenant installs from another tenant's cache.

### Environment operations

Storage operations for runtimes. All are hidden, all are callable only with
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

`storage.trash` of a runtime scope also drops the runtime from `store.toml`'s users and deletes
its `env_test` logs (see "Settled when it was built (Task 16a)").

#### Stale runtimes

A runtime is stale when it was built from another checkout (`source` in `runtime.toml`) or
when one of its plugins' `pyproject.toml` has another SHA-256 than `plugin_hashes` records (its
dependencies may have changed). `envdef.drift` is the one check: `env_check` reports it (with
the debox and plugin versions the self-test finds), `env_remove` rebuilds a stale runtime
instead of changing it in place, and `env_test` refuses one. A stale runtime is rebuilt or
synced before its next use.

#### The store's users

After an install, storage records the wheels the runtime's lock installs as used by it, under
the store's lock. When another process holds the store, the install still succeeds with a
`STORE_USERS_STALE` warning: the fetch already listed the runtime as a user of what it needed,
and the next env operation on it records the rest. `storage.trash` of a runtime (its owner's
`runtimes remove`) drops it from every wheel's users and deletes its `env_test` logs.

#### uv reads no config file

Every uv run storage makes sets `UV_NO_CONFIG=1`: a user's `uv.toml` (prereleases,
`resolution = "lowest"`, `exclude-newer`, an index) would move a runtime away from the lock. A
project's own `[tool.uv]` still applies (checked with uv 0.13: `package = false`,
`environments`, constraints and sources in the runtime's project, the workspace's sources and
conflicts in `uv export --frozen`).

#### Where debox comes from

Runtimes install `debox` and its plugins from the checkout main runs from, as editable path
installs *(call)*. Code changes reach runtimes without a rebuild. A change to a plugin's
dependencies (its `pyproject.toml` hash) triggers a sync. A runtime installs `debox` without
main's own extras. A kit's script is loaded from the checkout too, so `toolkit[<kit>]` installs
only the kit's dependencies.

#### Pins *(owner: A)*

Runtimes install exactly the versions in the repository's `uv.lock`, which CI tests. The
workspace lock covers every plugin extra and every kit's dependencies (see "Toolkit and kits").
- Extras that can't be installed together are declared in `[tool.uv] conflicts`. CI then
  installs them in groups instead of `--all-extras`, and those groups are the only reason an
  `auto-*` runtime is ever created.
- The package store can always be refilled identically, offline machines included.
- When debox and a plugin both pin a version, the pin applies where either applies
  (`(m1) or (m2)`; no marker at all when one has none).
- A plain library added by hand (`--package`) is not in the lock. It is resolved within the
  lock's versions where they overlap, and `runtimes show` marks it "not pinned".


#### Network settings

uv reads the proxy and index variables already in `ENV_ALLOW` (`HTTPS_PROXY`, `UV_INDEX_URL`,
`SSL_CERT_FILE`, ...) from main's environment *(call)*. An employer tenant sets them in the
shell or script that starts debox for that tenant. No new setting is stored. Their values never
reach an error, a report or run history: uv's output is redacted first, including the URL of a
`name=URL` index entry (`UV_INDEX`), where a token may sit in the path. `NO_PROXY` names hosts
and is not redacted.

### The worker: running one ticket

`python -m debox.worker` is part of the main package, so every runtime has it.
- **Start.** `storage.env_spawn` starts it with a clean environment: the `ENV_ALLOW` system
  variables, `TEMP`/`TMP`/`TMPDIR` set to the ticket's temp scope, and no `DEBOX_*`.
- **The channel** (`debox.dispatch.channel`). Main and the worker exchange length-prefixed
  frames on the worker's stdin and stdout: `DBX`, one kind byte (`T` ticket, `Q` request, `B`
  batch, `R` result), the payload's length (4 bytes, big-endian, at most 64 MiB), then the
  contract's JSON. A larger payload is refused both ways, when it is written and when it is
  read (`FRAME_TOO_LARGE`). The worker checks its result before it sends it: one over the
  limit goes back as a failed result carrying `FRAME_TOO_LARGE`, without its report, value
  and child runs, and with its effects unless even they are over the limit (the error then
  says they were dropped). Bytes that are not a frame are `CHANNEL_CORRUPT`. Values never
  travel in frames: they are Arrow IPC files in the temp scope (`debox.dispatch.values`). Main's
  end is `WorkerChannel(process)`: `send_ticket`, `request` and `receive`.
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
   `vault.resolve`, `vault.secret`, `storage.path` and `dataset.contract_rules`. The runtime
   machinery treats every answer as the answered operation's report and never looks inside it.
3. **A main-side write listed in `deferred`:** it is recorded as an effect and returns at once
   with `{"deferred": true}` plus the allocated id. Examples: `artifacts.register`, and
   `storage.write_file` for a file a `download` staged in the temp scope.

Anything else is refused with `NOT_GRANTED`. The hint names the operation, and says which
plugin's `plan()` must declare it. Matching is exact on (module, operation, params), with one
exception: a deferred write may grant a folder (`path_under=`) instead of one path. Then an
operation whose file names are only known at run time (downloads, attachments, a kit's
outputs) can write any file under that folder, once per file.

How matching works:
- Calls are compared as `call_of(caller, operation, parsed params)`, so a param left out at
  run time matches its default in the plan.
- A folder grant matches only `storage.write_file`. Its `path` must name a file inside the
  folder: relative, no `..`, no drive. A path with a backslash never matches: Windows reads it
  as a separator, but POSIX storage writes it into one file name beside the folder. A
  `staged` or `from_file` must be a file staged inside the ticket's own temp scope. Every
  other param must match the plan. A folder grant's one write per file counts names that
  differ only in case once on Windows and macOS (`same_name_key`).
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
- **The CLI** can't keep a cursor past one command (see "The fetch verbs work like a DB-API
  cursor").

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

#### Config, catalog and artifacts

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

Runtimes are registered as artifacts of type `runtime`.

#### Expiry *(owner)*

A runtime's expiry comes from `runtimes create --expires-after DAYS`, or else
`expire_after_days`; none by default. `runtimes install NAME --expires-after DAYS` sets it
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

#### Made by hand *(owner)*

`runtimes create NAME`, then `runtimes install NAME ...`:
- a feature (`db[oracle]`) or a kit (`--kit fixedwidth`) is looked up in the plugin catalog,
  its requirements are installed through storage, and the runtime is marked as able to run
  it;
- a plain library (`--package requests`) is installed and marks nothing.

Everything goes through storage's environment operations, like an automatic install.

#### Operations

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

QoL: names complete in the shell, `@last` works, and `debox doctor` includes
`runtimes.doctor`.

#### Settled when it was built (Task 14)

The `runtimes` module's catalog, config, plugin catalog and runtimes made by hand.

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

#### Settled when it was built (Task 15a)

Choosing a runtime and making it ready; 15b runs the call.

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
  and the pipeline phase's revision step removes them (`env_remove`), as "Each pipeline's
  own runtime" says.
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

#### Settled when it was built (Task 15b)

Running a call in a worker; cursors are 15c.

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
  (`DispatchResult.executor_keys`, since 15c), so a listing stays `Rows` and a table. The
  inline executor sets none: there is no runtime to name, and plugin tests compare reports
  whole. A value main cannot read back (outside the temp scope, not Arrow)
  fails the call on top of what was applied, whose effects and files stay in the report. A
  call that opened a cursor was refused (`CURSOR_NOT_READY`) until 15c built cursors.
- **Shared with the inline executor** (`debox.dispatch.calls`): the plan and ticket, the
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

#### Settled when it was built (Task 15c)

Cursors in a runtime.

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

#### Settled when it was built (Task 16a)

Maintenance operations, list size, recent runs, completion.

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
    the env operations find it (`scopes.gate` with `env_write`), never by its bare folder.
    Runtime and plugin names may hold a `-`, so a log that may be a longer runtime's
    (`test-dev-x-echo.log` while `dev-x` exists) stays when `dev` goes. The dry run says how
    many wheels name the runtime and which logs would go.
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

#### Settled when it was built (Task 16b)

`explain`, `doctor`, the POSIX check and the end-to-end test.

- **explain plans as the executor does.** `explain_plan` (`debox.dispatch.calls`) finds the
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
  x`), as the operations table says. Explain's `params` field carries the field metadata
  `params_of` (`"operation"`), the one thing `debox.cli` reads for it: the words after
  OPERATION go to OPERATION's own generated parser (`_add_field` over its params class), so they take its
  flags, its types (a list as a repeated flag) and its help (`debox runtimes explain
  OPERATION --help`); the global flags among them stay global. What its own command refuses
  is refused with the same message and hint, as OPERATION's own `INVALID_PARAMS`: a flag
  with no value, a flag it does not know (only the first unknown `--flag` is named, with the
  close one: `--expires_after`: "Did you mean `--expires-after`?"; any other word may be a
  value, so it is counted, never shown), a positional field given as a flag. The CLI then
  types them as the call would (`parse(..., from_cli=True)`). `@last` in them resolves as in
  OPERATION's own call: `Session._shortcuts` goes into a `params_of` field's dict with the
  named operation's fields (the CLI and the Python API alike). A required param it lacks is
  asked for in a terminal. Plain words need no quotes, so one line runs in bash, cmd.exe and
  PowerShell 5.1. `--params JSON` stays the fallback (as Task 14 kept JSON next to the
  portable forms), before or after OPERATION but not with its flags (`INVALID_ARGS`). The Python API takes the dict:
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
  (a fixture added for it). Since Task 17b a profile's secret travels too: the profile is
  added in main through `vault.add` with a `MemorySecrets` store, and `echo.secret` and
  `echo.probe` run in the real runtime, which reads the vault's answers from the ticket (see
  "Settled when it was built (Task 17b)"). It takes
  about 20 s on the Windows machine it was built on: the fetch about 9 s (9 wheels, about 30
  MB), the first call about 6 s (it builds the venv). CI's e2e job no longer accepts "nothing
  collected" (exit 5). Locally, the full and affected runs are `-m "not integration and not
  e2e"`, and `pytest -m e2e` runs on its own.

## Plugins and processors

### Who does what *(owner)*

| Part | Its job | It never |
|---|---|---|
| **Processors: modules (plugins) and kits** | Do the work: connect, fetch, download, read files into Arrow, convert and repair files, check data, write lake tables | choose where a file lives, or write into a folder except through storage |
| **Pipeline** | Helps with data: chains processors in saved, reviewable documents, and shapes the data between steps (SQL, map, trim) | owns files or folders, or reaches a source except through a processor |
| **Storage** | Manages files and folders: scopes, paths, copying files in, moving, trash, temp scopes, and each folder kind's interface (a project's tasks, like a Makefile; a runtime's environment) | reads, converts or reshapes data |
| **Runtimes** | Give processors an environment with their dependencies, and a single-use ticket | process data themselves |
| **Managing modules** (tenants, vault, runs, artifacts, notebook) | Hold the catalogs: who, which secrets, what ran, what exists | process data |

What follows from it *(call)*:
- **`storage.write_parquet` moved to `files.write`.** Turning Arrow into a Parquet file is
  processing. Storage keeps `storage.write_file`, which takes bytes or a staged file. The
  move came with the files plugin (Task 24a): the old name is gone, and the Dispatcher, the
  CLI and the facade all answer it with "storage.write_parquet moved: use files.write"
  (`MOVED_OPERATIONS` in `dispatch/dispatcher.py`, read before close names).
- **Kits never pick paths.** debox gives a kit its input and output paths, and storage moves
  the outputs into place.

### Rules every plugin follows

#### Layout (the toolkit is the template *(owner)*)

```
plugins/<name>/
  pyproject.toml     name "debox-<name>"; base dependency: debox only
                     [project.optional-dependencies]: `run` (execution dependencies, e.g.
                     pyarrow, deltalake) and one extra per engine, named after its platform
                     (`oracle`, `postgres`, `sftp`)
                     [tool.debox]: title, summary, module, tags, features (extra -> help)
  README.md          generated above the notes markers, hand-written below (as in the toolkit)
  src/debox_<name>/
    __init__.py      MODULE = ModuleSpec(...)
    configs.py       module config and connector configs (light)
    params.py        Params classes (light)
    handlers.py      handlers with `runs_in` and `plan()` (light: no driver at import time)
    cli.py, facade.py
    types/<engine>/  driver code, imported lazily inside on_init or on_handle
  tests/             unit tests with fake drivers, never shipped
```
- **The light part** is everything outside `types/`. It imports with only `debox` installed.
  This is what main installs and imports *(owner: an importable catalog interface plus
  config)*.
  - A CI job installs main without any plugin extras, imports every plugin's `MODULE`, and
    builds the CLI and completion from it (`test_plugins_import_without_drivers`).
- **The README is generated** from `[tool.debox]` and the `MODULE`'s operations. Its table has
  a "runs in" column. The generator is ported from `toolkit/template/gen_readmes.py`, and
  `--check` runs in CI (`uv run python scripts/gen_plugin_readmes.py --check`) *(call)*.
- **Import rules:** see "Import boundary". `debox.cli`, `debox.api`, `debox.session` and
  `debox.modules` may import a plugin's `MODULE`, `cli` and `facade`, as they do for modules.

#### Features

- **The base feature `<plugin>` installs the plugin with its `run` extra.** A plugin with no
  execution dependencies has an empty `run` extra.
- **An engine feature is `<plugin>[<platform>]`.** A profile's platform names the feature
  directly. The plugin whose `ModuleSpec.connector_configs` contains that platform owns it, so
  `planner.profile("erp")` on an `oracle` profile adds `db[oracle]`.
- **A kit's feature is `toolkit[<kit>]`:** its own dependencies (see "Toolkit and kits").
- **Dependency bounds.** Every dependency has a lower bound and a cap on the next major (as in
  the toolkit). The versions runtimes install are the ones in the repository's lock (see
  "Pins").

#### The same verbs for every module that connects to something *(call)*

db, httpapi, transfer and mail use the same verbs with the same meaning. This carries the
owner's fetch standard over to the operations that aren't fetches.

| Operation | Runs in | Tier | Gives |
|---|---|---|---|
| `connector_schema(platform)` | main, hidden | S0 | the `ConnectorConfig` fields, so `vault.add` and `vault.edit` can check connector values without importing the plugin |
| `probe(profile)` | runtime | S0 | logs in, runs one trivial call, and says what the login may do. `vault.test` child-dispatches it. |
| `list(profile, ...)` | runtime | S0 | what exists at the source: tables, remote files, messages (a report) |
| `show(profile, ...)` | runtime | S0 | one thing in detail: columns, DDL, a file's details (a report) |
| `fetch_one`, `fetch_many`, `fetch_all` | runtime | S0 | Arrow |
| `download(..., +FileTarget)` | runtime | S1 | files in a scope |

A module leaves out a verb that makes no sense for it (httpapi has no `list`). It never adds a
synonym.

#### Calls between processors

- **A runtime operation child-dispatched from main** (for example `vault.test` → `db.probe`,
  or `query.fetch_all` → `db.fetch_all`) is planned and ticketed exactly like a top-level call.
- **A child planned inside a runtime call runs in that same runtime,** for example a
  shortcut's `download` and `files.fetch_*`.
- **A deferred write may grant a folder** (`path_under=`) instead of one path, so a `download`
  or a kit, whose file names are known only at run time, can write any file under it, once
  per file. Every other match is exact, and each exact grant allows one write (see "Child
  calls inside a runtime").

### The plugin catalog

`runtimes.plugins` lists every plugin and kit with its features and one-line help, from
`[tool.debox]` (`[tool.kit]` for kits) and the plugin's `MODULE` *(owner: "a catalog interface
to select which package to install")*.

### The plugins at a glance

| Plugin | Features (dependencies) | Runs in a runtime | Runs in main | Catalog, scope | Artifact types |
|---|---|---|---|---|---|
| db | `db` (pyarrow), `db[oracle]` (oracledb), `db[postgres]` (psycopg), `db[sqlite]` (none) | probe, list, show, fetch_*, download | connector_schema | none | none |
| dataset | `dataset` (pyarrow, deltalake, duckdb) | fetch_*, write, show, history, profile, check, reconcile, inspect_tables | tables, annotate, contract, contract_rules, drop, restore, doctor | DatasetCatalog; lakes | lake_table |
| files | `files` (pyarrow), `files[excel]` (openpyxl), `files[xml]` (defusedxml) | fetch_* | show, write, pack, unpack | none | none |
| query | none | none | save, show, list, search, diff, rename, text, fetch_* (its child `db.fetch_*` runs in a runtime) | QueryCatalog; `query` | query |
| httpapi | `httpapi` (pyarrow) | probe, fetch_*, download | connector_schema | none | none |
| transfer | `transfer` (none), `transfer[sftp]` (paramiko) | probe, list, download, fetch_* (shortcut) | connector_schema | none | none |
| mail | `mail` (none), `mail[ews]` (exchangelib) | probe, list, download, fetch_* (shortcut) | connector_schema | none | none |
| toolkit | `toolkit` (none), `toolkit[<kit>]` (that kit's dependencies) | kits whose dependencies main lacks | list, show, bundle, verify, cache, doctor, and kits whose dependencies main has | `toolkit` | none |
| backup | none | none | create, list, restore, prune | none | none |
| lookups | none | none | set, get, list, remove, search | LookupCatalog | none |
| pipeline | `pipeline` (pyarrow, duckdb, defusedxml) | run, in its own runtime `pipeline-<name>` | save, load, list, show, diff, prepare, record_run, and the direct functions *(owner)* | PipelineCatalog; `pipeline` | pipeline |

Three plugins (query, backup and lookups) have no execution part of their own, so they never
start a runtime themselves; query's fetches child-dispatch db's, which do. They are still
plugins, so main's package stays small and every module has the same shape.

## How data moves *(owner)*

### The flows

| Flow | Operations | Takes | Gives |
|---|---|---|---|
| **External → Arrow** | `<module>.fetch_one`, `fetch_many`, `fetch_all` | a source: a profile plus a query, an endpoint or a remote file | Arrow in memory, in the caller. The main notebook processes it however it likes. |
| **External → file** | `<module>.download` | a source, and where to write: a storage scope, a folder, a file name | files in that scope |
| **Internal file → Arrow** | `files.fetch_*`, `dataset.fetch_*` | a file in a storage scope, or a lake table | Arrow in memory |
| **Outside file → internal file** | `storage.copy_in` | a path outside debox (a local folder, a network share) and where to put it | the file in a scope (see "Files from outside debox") |
| **Outside file → Arrow** | `files.fetch_*(outside=...)`, a shortcut | a path outside debox | Arrow in memory. The file is copied into the call's temp scope first. |
| **Internal file → internal file** | `files.unpack` / `files.pack` natively; a kit for special handling | a file in a scope, and where to write | files in a scope |
| **Arrow → internal** *(call)* | `files.write` (a file), `dataset.write` (a lake table) | a table, and where to write | a file or a lake table |

- **The rule.** An operation that reads data and returns it as Arrow is a `fetch_*`. An
  operation that brings files in from a source is a `download`. Nothing else uses those
  names.
- **Reports are not data *(call)*.** Listings and descriptions (`list`, `show`, `probe`,
  `history`) return small reports (`Rows`, `Item`), as `runs.list` does, even though
  `to_arrow()` works on them. So do checks over data (`dataset.check`, `reconcile`,
  `profile`), and so does a kit.

### The fetch verbs work like a DB-API cursor *(owner)*

```python
cur = s.db.fetch_many(profile="erp", sql="select * from orders", size=1000)  # first 1,000
cur.fetch_many()   # the next 1,000
cur.fetch_one()    # the next row
cur.fetch_all()    # everything left
cur.close()
```

- **`fetch_all(...)`** returns the whole result. It stops at the module's `max_rows`: the call
  is then PARTIAL with `TRUNCATED`, and the hint suggests `fetch_many` or `to=`.
- **`fetch_one(...)`** returns the first row as a one-row table, then closes the source: a
  database cancels the query, and an API asks for the first page only. With no row it returns
  an empty table that keeps the columns *(call)*.
- **`fetch_many(..., size=None)`** opens a cursor and returns its first `size` rows (default:
  the module's `fetch_size`, 10,000 *(call)*). Each later call on the cursor returns the next
  `size` rows, until it is empty.
- **One implementation per module *(call)*.** A module writes one method, `batches(params,
  context)`, that yields `pyarrow.RecordBatch`es. A shared base in `debox.dispatch`
  (`FetchHandler`) builds the three operations from it. No module writes its own cursor.
- **The cursor lives in the runtime's worker,** which stays open while the cursor does (see
  "Cursors (`fetch_many`)").
- **In the CLI *(call)*,** a cursor can't outlive the command. In a terminal,
  `debox db fetch-many --size 1000 ...` shows 1,000 rows and asks whether to show more. With
  `--json`, or outside a terminal, it returns the first batch only.

### Files: scope, folder and name

Every file a processor reads or writes is named the same way: the storage scope, the folder
inside it, and the file name *(owner: "path, file name and such")*. Two shared params classes
in `debox.dispatch` hold them *(call on the names)*.

#### Reading a file (`FileSource`)

| Param | Default | Meaning |
|---|---|---|
| `scope` | required, unless `outside` is given | the storage scope |
| `dir` | `""` | the folder inside the scope |
| `name` | required, unless `outside` is given | the file name, or a pattern such as `orders_*.csv` |
| `outside` | `None` | a path outside debox instead of a scope. The file is copied into the call's temp scope first. |
| `format` | from the extension | `csv`, `json`, `jsonl`, `parquet`, `xlsx` or `xml` |
| `columns` | all | the columns to read |
| `csv`, `excel`, `json`, `xml` | `{}` | that format's options (below) |
| `add_file_column` | `None` | a column name; each row then records the file it came from |

- **A pattern reads several files as one table,** in name order. Files whose columns differ
  fail with `SCHEMA_MISMATCH`, naming the first file that differs *(call)*. No match fails
  with `FILE_NOT_FOUND`, and close names are suggested.
- **Planning.** A read is planned as `ask storage.path(scope, dir/name)`, or
  `ask storage.path(scope, dir)` for a pattern. `OTHER_TENANT_PATH` and the scope's rules are
  checked there.
- **`outside`** is planned with `planner.stage(path)`: storage copies the file into the call's
  temp scope (`storage.copy_in`, with its outside-path checks) before the worker starts. It
  never copies during `runtimes.explain` or a dry run. *(PR 7a1 final review)* The copy is
  the plan's last step, in the `FetchHandler.stage_source` hook the verbs plan after the
  source's `plan()` and `fetch_all`'s `to=` write, so a call that write refuses
  (`LAKE_NOT_FOUND`, `CLASSIFICATION_BLOCKED`) asks nothing and copies nothing. (Calling
  `super().plan` before `planner.stage` in the source's `plan()` would not do it: the
  source's `super()` is `FetchHandler`, and `fetch_all` plans its write once the source's
  plan has returned.) `planner.stage` itself still copies at once, so a plan can stage a file
  and then plan a child that reads it (a shortcut's download).
- **In the CLI,** a file can be given as one `dir/name` argument, split at the last `/`
  *(call)*: `debox files fetch-all landing 2026/12/orders.csv`. The `json` options block is
  `--json-opts` there, because `--json` is the global flag. Only an option block (a `Config`
  field) may share a global flag's name (`json`, `tenant`, `environment`, `help`, `version`):
  `Dispatcher.register` refuses any other param named so with `PARAM_NAME_RESERVED`. An option
  block's lists arrive from the CLI's JSON as tuples, and the blocks cross to a runtime and
  back unchanged.

#### Writing files (`FileTarget`)

| Param | Default | Meaning |
|---|---|---|
| `to_scope` | required | the storage scope. It must exist; if it doesn't, the hint names `debox storage create`. |
| `to_dir` | `""` | the folder inside the scope, created if missing |
| `to_name` | the source's own name | the file name. Required when the source has no name of its own (rows from a database); a terminal prompts for it. |
| `if_exists` | `"fail"` | `fail` (`FILE_EXISTS`, listing the files), `overwrite`, or `skip` (for a download repeated every day) |
| `dry_run` | `False` | list what would be written, and write nothing |

- **Names can be templates *(call)*.**
  - `to_dir` may use `{date}`, `{time}` and `{run_id}`. They are known when the call is
    planned, so the grant names one exact folder: `to_dir="orders/{date}"`. The plan has one
    time, main's local time when planning started; the ticket carries it (`planned_at`), and
    the runtime fills the same folder with `planned_dir`, however long after midnight it
    runs.
  - `to_name` may also use the source file's `{name}`, `{stem}` and `{ext}`, known only at run
    time: `to_name="{stem}_{date}{ext}"`.
- **Names from outside are untrusted.** A remote file name, an attachment name or a
  `Content-Disposition` header keeps only its last segment. Characters Windows forbids are
  replaced. A name that is empty, reserved (`con`, `nul`, ...) or too long is refused with
  `INVALID_NAME`. Storage checks again that the final path stays inside `to_dir`.
- **Two files that land on one name** (`Report.csv` and `report.csv` on Windows) are handled by
  `if_exists`, like any file that already exists.
- **Every write goes through storage.** The processor writes into the call's temp scope.
  After the call, storage moves each file into place through a deferred `storage.write_file`
  with a folder grant (`path_under=to_dir`), one write per file. Temp scopes and `files/`
  share a disk, so the move is an `os.replace`.
- **The same checks as a lake write:** the source's classification against the scope's,
  `if_exists`, and `dry_run`. The write is deferred with the source's classification, so
  storage's own gate checks it in main when the file is moved (`CLASSIFICATION_BLOCKED`, or
  the recorded override with `allow_classification`).
- **The report lists each file:** where it came from; where it went (`to_scope`, `to_dir`,
  `to_name`); its size and SHA-256; and what happened (`written`, `overwritten` or `skipped`).
  Main adds them to the report of every call that wrote files through storage, a `download`
  included, as `files`: rows of `source`, `to_scope`, `to_dir`, `to_name`, `size`, `sha256`
  and `action`, built by `download_report` from the `storage.write_file` effect reports when
  it applies them.

#### Format options *(call)*

Each format has a frozen options class in `debox.dispatch`, passed per call the way db takes
`oracle={...}`. At least:
- `csv`: `delimiter=","`, `quote='"'`, `header=True`, `encoding="utf-8"`, `skip_rows=0`,
  `null_values=("",)`;
- `excel`: `sheet=None` (the first; a name, or a position from 0), `header_row=1`,
  `range=None` (`B2:F100`, its first row the header; not with `header_row`), `skip_rows=0`;
- `json`: `records=None`, the path to the list of records inside the document;
- `xml`: `records` (required), the repeating element as a path of element names
  (`orders/order`, or `//order` at any depth), and `types={}`;
- `parquet` (writing only): `compression="zstd"`.

An option block that doesn't apply (an `excel` block for a CSV) is refused with
`INVALID_PARAMS`.

### The download verb

`<module>.download(<the module's source params>, +FileTarget)` brings files in from a source.
It works like `dataset.write` *(owner)*: storage is the gate, and the module never writes into
a user scope. Everything under "Writing files (`FileTarget`)" applies.

### Files from outside debox *(owner)*

`storage.copy_in` copies a file or folder from an outside path (a local folder, a network
share) into a scope. It streams, has a size cap (`StorageConfig.max_copy_bytes`), and
refuses paths inside `DEBOX_HOME` or another tenant. The owner decided: copy by default, move
only when asked, no links. How each is built is in "Settled when it was built (Task 22)"
below.
- **Copy, by default.** debox then controls the bytes, and the original is untouched.
  - Big files are made bearable: progress on stderr, `dry_run` shows the size first, and in a
    terminal it asks before copying more than `StorageConfig.copy_warn_bytes` (1 GiB).
- **Move, only when asked** (`mode="move"`), for drop folders.
  - It is instant on the same disk.
  - Across disks it copies, checks the SHA-256, then deletes the original.
- **No links.** A linked file would break "storage is the only gate": debox would vouch for
  bytes anyone can change. On Windows, symlinks need admin rights or Developer Mode, and a
  hard link shares edits made in place.
- **For a file too big to copy on every read,** the `outside=` shortcut's hint points to the
  proper flow: copy it in once with `storage.copy_in`, then read it from the scope as often
  as needed.

#### Settled when it was built (Task 22)

`storage.copy_in(scope, source, path=None, allow_classification=None, if_exists="fail",
mode="copy", confirm=False, dry_run=False)`.

- **Names.** `if_exists` (`fail`, `overwrite`, `skip`) replaces `overwrite`, the vocabulary of
  every storage write; `--overwrite` on the CLI points at `--if-exists overwrite`. A folder with
  `overwrite` is merged (put back as it was if the merge fails); with `skip` its existing files
  stay and are listed in `skipped`, as does a file that appears while the prompt waits
  (`write_atomic` says `skipped`: `files: 0`, nothing deleted) or, in a folder, before the
  merge reaches it (the merge looks at each target again under `skip`, and `files`, `bytes`
  and `skipped` count what it did). A destination folder that appears meanwhile is refused
  under `fail` with the `FILE_EXISTS` a folder there before gets (Windows refuses the rename
  onto it as access denied, which is never reported as `RESOURCE_BUSY`), and merged under
  `overwrite` and `skip`. Every target of a merge is
  checked before the prompt and in a dry run: a folder or link where the source has a file, or a
  file or link where it has a folder, is `FILE_EXISTS` before anyone is asked (the merge checks
  again, for what changes meanwhile). `StorageConfig.max_unpack_bytes` is renamed
  `max_copy_bytes` (10 GiB), the name of what it caps; the files plugin's unpack limit is its
  own. A move on one disk copies nothing, so the cap counts only bytes copied.
- **What a move takes.** Only an outside source: a scope's files leave through the trash, so
  `mode="move"` of `SCOPE:PATH` (or a path into this tenant's `files/`) is
  `MOVE_NEEDS_OUTSIDE_SOURCE`, with the hint to copy, then trash. Never into a temp scope
  (`MOVE_INTO_TEMP`: it is discarded with its call). Never a link, a junction or a folder holding
  one (`MOVE_SOURCE_HAS_LINKS`; a pipe or device inside is `NOT_A_FILE`), checked with `lstat`
  before anything moves. A folder moves only to a free name (`if_exists` other than `fail` is
  `INVALID_PARAMS`), and all of it moves: nothing is skipped as a copy skips `.git` or `.venv`,
  and its empty folders move too (the listing holds folders, staging makes them, and the
  re-listing compares them). A folder that can't be listed (or a file in it looked at), first
  or again before the original goes, is `MOVE_NOT_PERMITTED`, naming the folder, with nothing
  moved.
  `planner.stage` never passes `mode`.
- **Same disk.** A rename (`os.replace`), except for a file another name shares (a hard link)
  or, on POSIX, another user owns: renaming keeps those shared, so they are copied instead. On
  POSIX the group and other write bits are cleared after the rename; a chmod that fails then
  is a `MODE_NOT_CHANGED` warning on a successful result (hint: `chmod go-w PATH`), never
  FAILED, as the original name is gone by then. On Windows the file keeps its own ACL, which is
  one more reason copy is the default. A file another program holds open is `RESOURCE_BUSY`
  (Windows errors 32 and 33, sharing and lock violations), and a rename refused for permission
  (a read-only drop folder, another user's; Windows error 5, access denied)
  `MOVE_NOT_PERMITTED`: no copy falls back, as the delete would fail too. Windows also says
  access denied of a folder holding an open file, so that hint says to close such a program.
  Other storage operations keep `busy_error`'s default, where 5 is busy too.
- **A source that can't be read.** Opening or reading a source file another program holds
  open is `RESOURCE_BUSY` with `busy_error`'s hint, which names Excel (it holds a CSV it shows
  with no sharing, the commonest case of an outside read); any other permission error is
  `SOURCE_NOT_READABLE` (PERMISSION, hint: make the file readable to you). Both name the
  file: the source as given, or a folder's file as `PATH (in SOURCE)`; a folder's copy fails
  the same way through its staging, and nothing is copied. Python's `open()` reports a
  sharing violation as errno 13 alone, as it reports access denied, so
  `debox.core.paths.held_open` (Windows errors 32 and 33, `WIN_HELD_OPEN`) opens a file named
  by such an error again through Windows' own `CreateFile` to tell them apart; `busy_error`
  counts a file `held_open` as busy for every caller, and the files readers use the same test.
- **Across disks** (`EXDEV`). The copy hashes the source as it reads it, then the staged copy is
  read again and its SHA-256 compared (`MOVE_VERIFY_FAILED`, INTERNAL), and the source's size
  and change time compared with those from before the copy, and a folder's listing with the
  one copied (`SOURCE_CHANGED`, CONFLICT; a folder's hint says a file was added or changed in
  it). Either removes the copy and leaves the original untouched. Only then does the copy go
  into place and the original go, file by file, each one's size and change time compared again
  just before its delete, then its emptied folders. A file moved this way reports its
  `sha256`.
- **An original that can't go** makes the call PARTIAL, through storage's `PARTIAL` report
  marker (popped into the result's errors, as `WARNINGS` is into its warnings), with
  `ORIGINAL_KEPT` (CONFLICT): the message says how many of a folder's files stayed, the hint
  names the original with the home folder as `~` and says the copy is complete and verified.
  A file that changed after its check stays too, named in the message, and the hint says to
  copy it in again with `--if-exists overwrite`. What stays is never chmod-ed. The report's
  `original_kept` holds the same path.
- **The size prompt.** In a terminal (stdin and stderr), a copy of more than
  `StorageConfig.copy_warn_bytes` (1 GiB) asks `Copy 3.4 GiB from SOURCE into SCOPE:PATH?
  [y/N]` (`Move` for a move that copies), after every check (source, gate, classification,
  `if_exists`, a merge's targets, cap) and before the first byte. No is `COPY_NOT_CONFIRMED`
  (PERMISSION; hint `--confirm` or `--dry-run`, or, in a child call such as `planner.stage`'s,
  which has no `--confirm` of its own, to copy the file in first with `debox storage copy-in
  SCOPE PATH --confirm`). `confirm=True` skips it; a caller off a terminal is not asked and
  proceeds, so scripts never hang. A rename is never asked about. The prompt also fires inside
  `planner.stage`'s child call, in main, where nothing is held while it waits; into a temp
  scope it says why, never the scope's id: `Copy SOURCE (3.4 GiB) into this call's temp
  folder, to read it? [y/N]` *(PR 7a1 final review)*.
- **The cap.** `COPY_TOO_LARGE` gives sizes as people read them, `SOURCE holds 12.3 GiB,
  over the 10.0 GiB copy limit` (or `grew past the ... copy limit while it was copied`).
  When the two would read the same, both are in bytes: `holds 10,737,418,241 B, over the
  10,737,418,240 B copy limit`, never "10.0 GiB, over the 10.0 GiB" *(PR 7a1 final fix)*. A
  folder's hint says to copy a smaller folder or raise `StorageConfig.max_copy_bytes`, a
  file's names that limit and its value to raise *(PR 7a1 final review)*.
- **Dry run** runs the same checks, asks nothing, moves nothing, and reports `dry_run`, `files`,
  `bytes`, `size` (readable), `would_prompt` (whether this call would ask) and `mode`.
- **Progress** goes to stderr only when it is a terminal, for copies of more than an eighth of
  `copy_warn_bytes`, at most once a second: `copying 1.2 GiB of 3.4 GiB (35%)`, then `copied
  3.4 GiB`; never in a report or a log. `human_size` and the writer, `Progress`, live in
  `debox.core.sizes`, which the runtimes module uses too.
- **Run history** keeps `files`, `bytes`, `classification` and `mode`.

### Shortcuts: the flows, combined *(owner)*

A shortcut does several flows in one call, for convenience. It is planned as those flows, as
child calls, so each step shows in run history under the shortcut's run, and each step can
also be called on its own.

| Shortcut | Planned as |
|---|---|
| `fetch_*` on a remote file, e.g. `transfer.fetch_all(profile="sftp1", dir="out", name="orders.csv")` | `download` into the call's temp scope, then `files.fetch_*` from it. Storage discards the temp scope when the fetch is done. |
| `files.fetch_*(outside="C:/exports/orders.csv")` | `storage.copy_in` into the call's temp scope, then the read |
| `fetch_all(..., to="sales.orders")` on any source | the fetch, then `dataset.write` as a child |
| `files.fetch_all(scope, dir, name, to=...)` | what the old `dataset.ingest` did |
| `files.unpack` / `files.pack` | read the archive, write its members (or the archive) through `FileTarget` |

- **Remote files with a shortcut:** `transfer` (a remote file), `mail` (an attachment) and
  `httpapi` (an endpoint that returns a file, with `format="csv"`, `"xlsx"`, ...).
- **One file per remote shortcut *(call)*.** If the selection matches more than one file, the
  call fails with `MULTIPLE_FILES`, listing them. The hint says to `download` them, then read
  them together with `files.fetch_*` and a name pattern.
- **A shortcut takes the read options** of `FileSource` (`format`, `columns`, `csv`, `excel`,
  ...) and passes them to `files.fetch_*`.
- **The format is known at plan time *(call)*:** from `format=`, or else from the file name's
  extension. Then the planner can add `files[excel]` for `.xlsx`.

### Shared params and planning (no copies) *(call)*

`debox.dispatch` holds the bases every module extends:
- **A module's source params** name what to read: a profile and a query, an endpoint, a remote
  file, a scope and a path. `FetchHandler` adds the verb's own params:
  - `fetch_many`: `size`;
  - `fetch_all`: `max_rows`, and the lake target `to`, `mode="append"`, `keys=()`;
  - all three: `allow_classification=None`.
- **`FileSource`, `FileTarget` and the format options:** see "Files: scope, folder and name".
- **`FetchConfig`:** `max_rows=1_000_000`, `fetch_size=10_000`. Every fetching module's config
  extends it.
- **`planner.fetch_targets(params, classification=None)`:** `to` → `child("dataset.write",
  table=to, mode=mode, keys=keys, allow_classification=allow_classification,
  classification=<the rows' level>)`. In the runtime `fetch_all` dispatches that child with
  the source as a `pyarrow.RecordBatchReader` and returns the write's report, never the rows
  it was told to write (see "Settled when it was built (Task 18b)").
- **`planner.download_targets(params, classification=...)`:** checks that the scope
  exists (`ask storage.show`) and that the filled `to_dir` is a folder a grant can match, then
  `defer("storage.write_file", scope=to_scope, path=to_dir, path_under=to_dir,
  if_exists=if_exists, classification=<the source's level>,
  allow_classification=...)`. It returns the filled `to_dir`. `{date}` and `{time}` take the
  plan's time (`planner.planned_at`; a test patches `planner._local_now`). In the
  runtime, `planned_dir(params, request)` fills `to_dir` with the plan's run id and time
  (`request.planned`, from the ticket), so the handler writes under the granted folder,
  never one filled with the runtime's clock; `planned_name(params, request, source_name)`
  fills `to_name` the same way, and `planned_path(params, request, source_name)` joins them
  into the `storage.write_file` path (just the name when `to_dir` is empty). All raise
  `NOT_PLANNED` outside a planned call. The run-time `storage.write_file` repeats `if_exists`,
  `classification` and `allow_classification` exactly; only `path` and `staged` (or
  `from_file`) differ, per file.
- **`planner.stage(path)`:** copy an outside file into the call's temp scope before the call.
- **Classification.** A fetch sets `Outcome.classification` from the profile (part of the
  `vault.resolve` answer), or from the scope or the lake for internal reads. A file copied in
  from outside is `internal`, as `copy_in` rates it.

## Vault and connectors (module `vault`, main)

- **`VaultCatalog` per tenant.** A profile holds name, platform, non-secret settings, secret
  references (one keyring entry: service `debox/<tenant>`, user the profile's id),
  `environment` (optional; the param is `tag`),
  connector config values (validated against the engine's `ConnectorConfig` class),
  classification and archived_at.
- **Resolution in a session with environment E** returns profiles tagged E or untagged, and
  refuses others with `PROFILE_WRONG_ENVIRONMENT`. A session with **no environment resolves
  only untagged profiles** *(call: running against prod must be a deliberate choice)*.
- Environment names follow the tenant name rule. There is no fixed list.
- `VaultConfig.classification_by_environment` defaults to `{prod: confidential, uat: internal,
  dev: internal}`. A level missing from it defaults to `internal`.
- **Operations:** `add`, `edit`, `show` (never secrets), `list`, `archive`, `test`, and portable
  export and import (encrypted).
- **`vault.resolve` and `vault.secret` stay child-only.** The planner calls them for
  `planner.profile` (see "Planning a call"). In a runtime they are answered from the ticket.
  The shape of their answers is vault's contract; the runtime machinery treats every answer as
  the answered operation's report and never looks inside it.
- **`vault.test`** child-dispatches `<module>.probe`, which goes to a runtime.
- **`vault.add` and `vault.edit`** check connector values with `<module>.connector_schema`. The
  module is found from `connector_configs` in the registered specs (`dispatcher.modules()`,
  as storage reads `owns_scope`).
- **Connector configs layer** class defaults < the profile's `connector` values < per call
  (`oracle={...}`, `postgres={...}`).
- **Artifacts.** Profiles are artifacts of type `profile`.
- The vault is built (Task 17a: profiles, secrets and the planner's answers; Task 17b:
  `vault.test`, encrypted export and import, `vault.doctor`). Runtime unit tests use the real
  vault with a memory store (`debox.testing`), and the end-to-end test takes a profile's
  secret through a real runtime (see "Settled when it was built (Task 16b)", the end-to-end
  test).

#### Settled when it was built (Task 17a)

Profiles, secrets and the planner contract. `vault.test`, export and import, `vault.doctor`
and the end-to-end secret path are Task 17b.

- **The tag field.** A profile's environment is the param **`tag`** (`--tag prod`), in
  `vault.add`, `vault.edit` and `vault.list`: `environment` is a global flag
  (`PARAM_NAME_RESERVED`). Reports keep the key `environment`. A tag follows the tenant name
  rule; `vault.edit --tag ''` makes a profile untagged. A new tag never lowers the
  classification: it becomes the stricter of the old one and the new tag's default (pass
  `--classification` to lower it).
- **Operations and tiers.** S0: `show`, `list`, `resolve`, `secret`, `secret_env`. S1: `add`,
  `edit`, `archive`. `resolve`, `secret` and `secret_env` are child-only and hidden.
  `add(name, platform, settings={}, secret=None, tag=None, connector={},
  classification=None)`; `edit(name, settings=None, secret=None, connector=None, tag=None,
  classification=None)`: `None` keeps a value; `settings` and `connector` are merged into the
  profile's, and `KEY=null` removes a key. Names are unique among active profiles; an archived
  profile's name can be added again, as a new profile with a new id (`PROFILE_ARCHIVED` says
  so).
- **The answers.** `vault.resolve(name) -> {platform, settings, connector, classification,
  environment}`. `vault.secret(name) -> {secret}`: `{"secret": None}` for a profile that never
  had one; `SECRET_UNAVAILABLE` (hint `debox vault edit NAME --secret -`) when its store entry
  is gone. `vault.secret_env(names)`: the report is `{"names": [...]}`, the variable names
  only; the value is `{VAR: text}` with `<PREFIX>_<SETTING>` (the setting's name in upper
  case; `true`/`false` for a boolean) and `<PREFIX>_SECRET` only for a profile with a secret.
  The prefix is the project's, as approved. A variable two prefixes would give (`API` +
  `x_host` and `API_X` + `host`) is refused with `SECRET_ENV_CLASH`, naming the variable and
  both profiles, never overwritten. All three apply the environment rule, so a wrong
  environment fails while a call is planned, before any worker starts, and `storage.run`
  fails before its task starts.
- **Run history.** `vault.secret` and `vault.secret_env` keep no report key; the secret param
  of `add` and `edit` is a secret field. A value under a key that names a secret
  (`password`, `passwd`, `pwd`, `secret*`, any case; *widened in the final review:*
  `passphrase`, `token` and `*_token`, `api_key`/`apikey`, `private_key`/`privatekey`,
  `credential`/`credentials`, while `token_url` or `keyspace` are no secret's name) in a
  param's mappings, at any depth (through nested mappings, lists and tuples), is redacted in
  every operation's run history (`debox.core.params.SECRET_KEY`), so a refused setting is
  never kept either.
- **Settings are never secrets.** Each setting is a name of letters, digits and `_` (it
  becomes `<PREFIX>_<SETTING>`) with one text, number or true/false; a key matching
  `SECRET_KEY` is refused with `SECRET_IN_SETTINGS`, which names the key, never the value.
  Two names that differ only in case (`host`, `HOST`) would be one variable:
  `SETTING_NAME_CLASH`.
- **The secret store.** `SecretStore` (`get`, `set`, `delete`) in `debox.vault.store`; the
  OS keyring in `vault/types/keyring/store.py` imports `keyring` lazily. An entry is service
  `debox/<tenant>`, user the profile's id (stable across edits; a re-added name gets a new
  id, so an old entry never answers for it). *(Ruled in the final review, reversing ruling
  A7's "archive keeps the entry":)* `vault.archive` deletes the profile's entry, since
  nothing reads an archived profile's secret (there is no unarchive, and backup's restore
  puts secrets back from its export); a delete the keyring refuses is the warning
  `SECRET_NOT_DELETED` (naming the service and user to remove by hand), never a lost
  archive, and a profile without a secret never asks the store. `vault.import`'s `replace`
  deletes the old profile's entry the same way, after the new profile is in. A keyring
  failure is `KEYRING_UNAVAILABLE`, naming the failure's type only. *(Ruled in the final
  review:)* that is any exception a backend call raises, not only keyring's own
  `KeyringError` (Windows' backend lets win32's error through): the store is a reporting
  boundary around a driver. On Windows' backend (`WinVaultKeyring`, by class name) a secret
  over 2560 bytes as UTF-16 (Credential Manager's limit, 1280 characters) is refused before
  it is kept, `SECRET_TOO_LONG`, also when keyring's `ChainerBackend` passes calls on to it;
  a secret is never split across entries. A secret that is not text (a lone surrogate, from
  a broken paste or bytes that are not UTF-8) is refused on every backend, `SECRET_NOT_TEXT`:
  Credential Manager would keep it but never give it back, and keyring re-reads the
  tenant's entry on every later write. If an export's stage can't be removed after a failed
  write, `EXPORT_NOT_WRITTEN`'s hint names it. Tests give the
  store in `VaultConfig.secret_store` (a Python-only field): `debox.testing.inline_session`
  uses a `MemorySecrets`, and the root `conftest.py` sets `PYTHON_KEYRING_BACKEND` to
  keyring's fail backend, so a missed injection fails loud.
- **A failed add leaves nothing.** `vault.add` writes the row, keeps the secret, then
  registers the artifact (child dispatch). If keeping or registering fails, the row and the
  secret are undone. `vault.edit --secret` keeps the new secret first (a refused store
  changes nothing), then updates the row; *(ruled in the final review:)* if the update
  fails, the old secret is put back, or the new entry deleted when there was none. `archive`
  sets the artifact's status to `archived`; a classification change is passed to the
  artifact. Either failing is a warning, never a lost change.
- **Connector values: one core operation.** A module that lists `connector_configs` adds
  `debox.dispatch.connector_schema_handler(<module>)` to its handlers and gets
  `<module>.connector_schema(platform, values=None)` (S0, hidden): `{platform, fields: [{name,
  type, default, help}]}`, or with `values` the class's own `from_dict` check
  (`INVALID_CONFIG` with the close name). `vault.add` and `vault.edit` child-dispatch it to
  every owner of the platform, found by `debox.dispatch.platform_owners`, the one lookup the
  planner uses too. An unowned platform is `PROFILE_PLATFORM_UNOWNED`, with the close name and
  the platforms there are. The internal `echo` plugin owns platform `echo`
  (`EchoConnector`), for tests.
- **Connector fields are tuning knobs, so each has a default.** A profile may leave every
  connector value out (`from_dict` refuses a missing field without a default); connection
  details (dsn, host, service, user) go in the profile's settings. `Dispatcher.register`
  refuses a `ConnectorConfig` field without a default (`CONNECTOR_FIELD_WITHOUT_DEFAULT`,
  naming the module, platform and fields).
- **Generic CLI.** *(Added in the final review:)* a field marked `confirm`
  (`metadata={"confirm": True}`) is typed twice in a terminal, at the prompt and for `--NAME
  -` read from a terminal (a pipe gives one line, read once); a mismatch asks again, three
  times at most, then fails `CONFIRM_MISMATCH` (nothing was done). Fields are asked in their
  declaration order. An optional choice (`Literal[...] | None`, e.g. `--on-conflict`,
  `--classification`) lists its choices in help and completes them on Tab, as a bare
  `Literal` does. A field marked `ask` (`metadata={"ask": True}`) is asked for in a terminal
  when it is optional and left out; Enter leaves it out, and a secret field is typed hidden.
  `vault.add`'s `secret` is one: outside a terminal, or with Enter, the profile has no
  secret, and the report's `note` says how to give one (`debox vault edit NAME --secret -`).
  A mapping param with text keys (`settings`, `connector`) takes a repeated `--settings
  KEY=VALUE`, as `runs.list --where` does; each VALUE is JSON when it is JSON and every
  number in it reads back the same (`1521`, `2.5`, `true`, `null`, `[1,2]`), else the text
  as typed: `3.10` (a version), `1e3`, `-0`, `01` and `True` stay text, never silently
  changed, and so does JSON nested too deep for Python to read. One JSON object still works.
- **Completion and `@last`.** Profile names complete from `artifacts.find type=profile` (as
  runtimes do) and take `@last`; `--platform` completes from the registered
  `connector_configs` keys.

#### Settled when it was built (Task 17b)

`vault.test`, export and import, `vault.doctor`, the facade keyword rule and the end-to-end
profile secret. The vault's own README (`src/debox/vault/README.md`) says the same for the
person using it.

- **`vault.test(name)`**, S0: it finds the platform's owners (`platform_owners`) and
  child-dispatches the first one's `<module>.probe(profile=name)`, a runtime operation, so
  planning it applies the environment rule and puts the secret in the ticket. The report is
  `{name, platform, ok, ...}` plus the probe's other keys; a probe's failure is the probe's
  own code and hint. An owner without a probe is `PROBE_MISSING` (UNSUPPORTED; the hint: the
  plugin does not support `vault test` yet, use the profile in a call). The `echo` plugin's
  `echo.probe(profile)` reports `{platform, ok: true, has_secret}`, never the secret, and its
  `echo` extra (empty) is the feature a profile on the `echo` platform plans (`echo[echo]`).
  `echo.secret` on a profile without a secret is `NO_SECRET` (hint `debox vault edit NAME
  --secret -`).
- **The export envelope** (`vault/portable.py`): `DBXVAULT` | version 1 | scrypt log2 N, r, p
  (a byte each) | salt (16) | nonce (12) | AES-256-GCM ciphertext and its 16-byte tag. scrypt
  is `hashlib`'s, N = 2^17, r = 8, p = 1, with `maxmem` set from them (128·r·(N+p+2)); the
  passphrase is NFC-normalized and UTF-8 encoded. The whole 40-byte header is the AEAD's
  associated data. A reader checks the magic, then the version, r, p and log2 N (14–20)
  before it derives a key: a crafted header can't ask for gigabytes (`EXPORT_UNSUPPORTED`). A
  wrong passphrase and a changed header or body are one error, `EXPORT_NOT_DECRYPTED` (hint:
  check the passphrase; the file may be damaged). `cryptography` (main's extra) is imported
  only when an export is sealed or opened (`NOT_INSTALLED` with `uv sync --extra main`).
- **The document** is main's shape at schema version 2: `format = "debox.vault.profiles"`,
  `schema_version`, `exported_at`, `profiles` (each `id`, `name`, `platform`, `environment`
  (the tag), `settings`, `connector`, `classification`, `secret` or null, `needs_secret`).
  *(Added in the final review:)* `id` is the profile's id where it was exported, an additive
  field (readers ignore unknown fields, so schema 2 stays); `vault.import` ignores it.
  Readers ignore unknown fields and refuse other versions (`EXPORT_UNSUPPORTED`, with how to
  get one this debox reads). Schema 2 is always encrypted; plain JSON at schema 2, a
  non-export, a file over main's `MAX_IMPORT_BYTES` (10 MiB, refused before it is read) and
  duplicate names are `EXPORT_INVALID`. Main's old metadata-only export (plain JSON, schema
  1) is read without a passphrase: `params` become settings, `environment` the tag, an
  archived profile is refused (`PROFILE_ARCHIVED`), and *(ruled in the final review)* a
  profile with `rebind_required: true` (it had a secret) needs it set again, while `false`
  or no flag has none.
- **`vault.export(passphrase, path=None)`**, S1: the passphrase is a required secret param
  (asked hidden in a terminal; empty is `INVALID_PARAMS`). *(Ruled in the final review:)* it
  is marked `confirm`, so a terminal asks for it twice (a typo would seal the export with a
  passphrase nobody knows), and `path` is declared before it and marked `ask`, so a terminal
  asks for the file first; the handler's path checks still run after both prompts. With
  `path` it writes a new file: staged beside it (`0o600`), then `os.replace`; an existing
  file is `FILE_EXISTS`, a path in a git worktree (a folder with `.git` above it)
  `PATH_IN_SOURCE_TREE`, a missing folder `FOLDER_NOT_FOUND`, each before any secret is
  read; a folder that refuses the stage or the move is `EXPORT_NOT_WRITTEN` (RESOURCE,
  naming the file and the error's type; the stage is removed). Without `path` a top-level
  call is `EXPORT_PATH_REQUIRED`; a child gets the encrypted bytes as the call's value,
  which the Dispatcher never records (for backup, Task 35). Active profiles only. A profile
  whose keyring entry is gone is exported without a secret, `needs_secret: true`, and listed
  with a `NEEDS_SECRET` warning. Run history keeps `path` and the count.
- **`vault.import(path=None, passphrase=None, on_conflict=None, dry_run=False)`**, S1, plus
  `data` (bytes; internal and secret, so only a module passes it and no run keeps it).
  Exactly one of `path` and `data` (`INVALID_PARAMS` with the hint `--path FILE`); a missing
  file is `FILE_NOT_FOUND`, one that can't be read `IMPORT_NOT_READ` (RESOURCE, naming the
  file and the error's type). `path` is `ask` and asked first. `passphrase` is optional,
  secret and `ask`: a terminal asks for it (Enter for none), and an encrypted file without
  one is `PASSPHRASE_REQUIRED`. Every entry is checked before any is written, with
  `vault.add`'s rules (name, tag, settings, classification, the platform's owners and
  `connector_schema`); `local` is `PLATFORM_REMOVED` (hint `debox storage copy-in`). A
  refused entry is a warning with its code and fix, listed in `refused`, and the call is
  PARTIAL; the rest import. A name an active profile has is a conflict: without
  `on_conflict` the call writes nothing and fails `PROFILE_EXISTS`, listing the names (hint
  `--on-conflict skip|rename|replace`). `skip` keeps the one here; `rename` takes the first
  `<name>-N` (N from 2) that no profile here, no entry of the file and no other rename has;
  `replace` archives the one here and its artifact first (the new artifact takes its name),
  then adds the new one; if that fails, the old profile and its artifact are active again.
  *(Ruled in the final review:)* when the incoming entry needs a secret it lacks
  (`needs_secret`) and the profile it replaces has one, that secret is carried over to the
  new profile's id (read before anything changes; a dry run counts on it, and only an entry
  that turns out gone leaves it in `needs_secret`); an entry without a secret on purpose
  replaces it with none. Then the old profile's entry is deleted. Each entry goes in through
  `vault.add`'s own path (`VaultHandler.insert`: row, secret, artifact, undone together), so
  a failed entry is refused and leaves nothing. *(Ruled in the final review:)* an entry that
  needs a secret (`needs_secret`, no `secret`) is added with `has_secret` and no keyring
  entry, so `vault.secret` gives `SECRET_UNAVAILABLE` with the edit hint and `vault doctor`
  lists it until it is set; an entry with a secret stores it, and one with neither has none.
  `dry_run` reports `added`, `renamed` (`{from, to}`), `replaced`, `skipped`, `refused`
  (`{name, code}`), `needs_secret` and `conflicts`, and writes nothing; without
  `on_conflict` its conflicts are a `PROFILE_EXISTS` warning and the call is PARTIAL. The
  report also says `path`, `schema_version` and `encrypted`; the call's artifacts are the
  new profiles'.
- **`vault.doctor`**, S0, reads only and never shows a secret. Findings, each with its fix:
  `SECRET_STORE_UNUSABLE` (the store's new `SecretStore.unusable()`: `KeyringStore` names
  keyring's fail or null backend, `MemorySecrets` is always usable), `SECRET_UNAVAILABLE` (a
  secret whose entry is gone; `debox vault edit NAME --secret -`), `PROFILE_PLATFORM_UNOWNED`,
  `PROFILE_CONNECTOR_INVALID` (the plugin's `connector_schema` refuses the values now) and
  `PROFILE_ARTIFACT_MISSING` (`debox artifacts doctor`). An unusable store, or one that fails
  to answer, is one finding, not one per profile. The report is `{profiles, secret_store,
  findings, found}`, as `runtimes.doctor`'s plus `secret_store` (`usable`, `code`, `why`,
  `fix`). *(Ruled in fix round 1:)* an unusable store is a finding (a warning, with its fix)
  only when an active profile has a secret; otherwise only `secret_store` says so, so `debox
  doctor` on a fresh headless machine whose profiles hold no secret exits 0 (it exits 5 on any
  warning). A `PYTHON_KEYRING_BACKEND` that does not load (keyring raises `ImportError`,
  `AttributeError`, `ValueError` or `RuntimeError`: its `load_env` catches only `KeyError`) is
  a reason in `KeyringStore.unusable()` and `KEYRING_UNAVAILABLE` from `get`, `set` and
  `delete` (one loader, `_backend()`), naming the variable and the error's type, never the
  variable's value; a `vault add --secret` that meets it leaves nothing.
- **The restore path** *(ruled in the final review, for Task 35)*. `vault.import` is for
  moving profiles to another tenant or machine: it adds new profiles with new ids, so it
  can't restore a backup, whose catalogs already hold every profile (every name would be a
  conflict). Backup's restore copies the catalogs back (`vault.sqlite` and `artifacts.sqlite`
  with the rest, so each profile's row and artifact return with its id), then passes the
  export's bytes and passphrase to a child-only vault operation, built in Task 35. It writes
  each entry's secret under the entry's `id` when an active profile has that id, and reports
  the rest: an entry whose id no active profile has, and a profile that needs a secret no
  entry gives.
- **The facade keyword rule.** An operation whose suffix is a Python keyword gets a trailing
  underscore as its facade method, for every module: `s.vault.import_(...)`. The CLI and the
  operation name keep `import`.
- **The end-to-end profile secret.** `tests/e2e/test_runtime_e2e.py` adds a profile on the
  `echo` platform in main (`vault.add`, with a `MemorySecrets` store: never a keychain), runs
  `echo.secret` and `echo.probe` in the real runtime (which installs `echo[echo]` from the
  store, offline), and checks that the secret reached the worker (its length), that no file
  under DEBOX_HOME holds its bytes and that no run holds it.

## Dataset (`debox-dataset`)

Ported from `git show dc3289409f21:src/debox/lake/` and `src/debox/datasets/quality.py`.

### Config, catalog and lakes

- **Config.** `DatasetConfig(FetchConfig)`: `write_batch_rows=100_000`, `sample_rows=20`.
- **Catalog.** `DatasetCatalog` (`entries`: a table's note and contract, by the lake's scope
  id and the table's folder), written only in main (see "Contracts").
- **Lakes** are storage scopes of kind `lake`, owned by `dataset` (see "Lakes").
- **Facade:** `debox.Datasets`.
- **CLI.** `debox dataset profile|check|reconcile|annotate|contract ...`. Rules come inline as
  JSON (`--rules`), or from a TOML file with the `[[rules]]` format (`--rules-scope` and
  `--rules-file`). A failed check exits 1 and prints its verdicts.

### In main

- `tables(lake=None)`: the lakes' folders that hold a Delta log (`storage.list(kind=lake)`,
  `storage.path`), joined with their `lake_table` artifacts.
- `annotate(table, note)`: a note kept with the table, shown by `dataset.show`.
- `contract(table, rules=None, rules_scope=None, rules_file=None, clear=False)`: rules stored
  with the table, shown by `show`, replaced by the next `contract`, and removed with
  `clear=True`. Rules come inline or from a TOML file in a scope, as `check`'s do, and are
  parsed and validated in main. The rule schema is plain Python. `annotate` and `contract`
  refuse a missing table with `TABLE_NOT_FOUND` *(Task 21a)*.
- `read_rules(scope, path)`: S0, hidden, child-only. It reads a TOML rules file (at most 1 MiB:
  `RULES_TOO_LARGE`; `RULES_UNREADABLE` when it is missing or not UTF-8 text) through
  `storage.path` and parses it with `core.rules`, and `check` plans it. *(Task 20b)*
- `contract_rules(table)`: S0, hidden, child-only. It is what the planner asks for: a write's
  and a `check` without rules.
- `entry(table)`: S0, hidden, child-only. The note and the contract, which `show` plans.
- `drop(table, dry_run=False)`: `storage.trash(lake_table=True)` as owner, then tags the
  `lake_table` artifact `trash-<trash_id>` and archives it (Task 18b: not `artifacts.remove`,
  so `restore` brings that one back), and
  marks the table's catalog entry (its note and contract) with the trash id, which hides it
  (Task 21a). Delta handles live in short-lived workers, so `RESOURCE_BUSY` on Windows
  becomes rare. It stays mapped.
- `restore(trash_id, allow_classification=None)`: `storage.restore` as owner, then the
  `lake_table` artifact tagged with that trash id is made active again and untagged, or one is
  registered anew if there is none. The catalog entry marked with that trash id is unmarked,
  in one transaction with `storage.restore`, so a refused restore keeps it hidden.
- `doctor(lake=None, deep=False, repair=False)`: a lake folder's entries, catalog and artifact
  drift, and `CONTRACT_ORPHAN` for a note or contract whose table is gone (its lake's scope id
  or its folder), all in main with no driver. Only `deep=True` child-dispatches the hidden
  runtime operation `dataset.inspect_tables(lake)`, which opens each table. It is the
  lake-health check: "check" means quality rules everywhere. See "Settled when it was built
  (Task 21b)".

### In a runtime

All plan read paths with `ask storage.path(lake, name)` as dataset.

| Operation | Plans as well | Was |
|---|---|---|
| `fetch_*(table=None, sql=None)` | exactly one of `table` or `sql` (`TABLE_OR_SQL`); `table="alias.table@N"` reads version N. `sql` plans a read path for every active lake of the tenant (views over every table, as on main). | `read`, `sql` |
| `write(table, value, mode="append", keys=(), dry_run=False, allow_classification=None)` | the lake's classification (`ask storage.show`); `ask storage.path(..., write=True)` unless `dry_run`; `ask dataset.contract_rules(table)` and each relationship target's read path; refused with `DRY_RUN_CHILD_WRITES` when its parent is a dry run and it is not; for a new table, `defer artifacts.register(type=lake_table, name=table)` | |
| `show(table)` | the note and the contract (`ask dataset.entry(table)`) | `describe` |
| `history(table)`, `profile(table)` | | |
| `check(table, rules=None, rules_scope=None, rules_file=None)` | the rules (inline, or `ask dataset.read_rules`), and each relationship target's read path; `table="alias.table@N"` reads version N | |
| `reconcile(left, right, keys, group_by=(), measures=(), exclude=(), float_tolerance=1e-9)` | both tables' read paths | |
| `inspect_tables(lake)` | hidden, for `doctor(deep=True)`; the lake's read path | |

- **`write`** takes a Table or batches, with `mode` `append`, `overwrite` or `merge` (a Delta
  upsert by `keys`).
- **`ingest` is gone.** Reading a file into the lake is `files.fetch_all(scope, dir, name,
  to=table)`, a shortcut over `files.fetch_all` and `dataset.write`.
- **Classification.** The value's classification is the producer's (a parent's
  `Outcome.classification`, or `internal` for a top-level value). It is compared with the
  lake's level, which came from the plan.

### Profile, check and reconcile

They return reports, not data.
- **`profile(table)`:** a per-column summary (type, nulls, distinct, min, max, ...), from
  DuckDB `SUMMARIZE` over every row.
- **`check(table, rules)`:** runs quality rules and returns each rule's verdict with up to 20
  violating sample rows.
- **`reconcile(left, right, keys)`:** compares two tables, or two versions of one
  (`"sales.orders@3"`). It reports rows only in left, rows only in right, and rows whose
  non-key columns changed, with counts and samples; `group_by` and `measures` add exact
  group sums. A difference, duplicate keys included, is `TABLES_DIFFER` (see "Settled when it
  was built (Task 20c)").

### Quality rules

The rules are the old six (`not_null`, `unique`, `accepted_values`, `range`, `relationship`,
`freshness`) and the old `sql` rule, so old TOML rule files keep working, plus three more:
`row_count`, `columns` (expected names and types) and `expect` (a boolean expression). Each has
`level="error"|"warn"`, default `error`. Their semantics are the old code's.

The engine is `debox.core.rules` *(owner)*: the rule definitions, their validation, their
compilation (`compile_rule`, to a `Query`) and `evaluate`, with `debox.core.dsl` for `expect`
(see "`debox.core`"). It imports no driver: it runs the compiled SQL on a connection its
caller opens. The `sql` rule is checked with `debox.core.sql`. Dataset calls `evaluate` with
its own sandboxed DuckDB for `check` and contracts, and the pipeline's `check` step calls the
same `evaluate` with its own, so a rule means the same thing in both and no rule code is
copied. Each rule gives one `Verdict`.

### Contracts

- **Every write to a table checks its contract before committing:** `dataset.write`, a
  pipeline write, and anything else that writes the table (they all go through
  `dataset.write`). There is no bypass flag. A write to a table with no contract opens no
  DuckDB and takes no lock: it is as it was before contracts.
- **The key.** A note and a contract are one catalog entry, keyed by the lake's scope id and
  the table's folder name, never by `alias.table`: `storage mark --alias` and
  `storage rename` keep them, and a new lake given an old alias inherits nothing. `show`,
  `contract_rules` and `entry` find the lake by alias through `storage.list` when they run.
  The exception is a `relationship` rule, whose `to` names its other table by alias: after
  that lake's alias changes, the target is not found, so every write to the table (and a
  `check` of its contract) is refused, naming the rule and how to update the contract
  (fail-closed), until the contract names the table as it is now. *(Final review:)*
  `contract` looks each target up when it is set, so a typo is refused then
  (`TABLE_NOT_FOUND` or `LAKE_NOT_FOUND`, with the close name), not on the next write.
- **Drop and restore.** `drop` marks the entry with the trash id (hidden from `show`, writes
  and `check`); `restore` unmarks it. A new table made under a dropped one's name, then given
  a note or a contract, replaces the marked entry, with a `DROPPED_ENTRY_REPLACED` warning
  that names the trash id.
- **The contract is checked in the runtime,** with rules that came from main
  (`ask dataset.contract_rules`).
- **Verdicts.** A rule at level `error` refuses the write with `CONTRACT_FAILED` and the
  findings, and nothing is committed. A rule at level `warn` lets the write through with a
  `CONTRACT_WARNING`. A failed contract is returned, not raised, so the report keeps the
  verdicts (as a failed `check` does).
- **How a write is checked.** It evaluates the contract on the table as it would be after the
  write:
  - **append:** existing plus new rows;
  - **overwrite:** the new rows;
  - **merge:** the merged result (with merge itself, Task 44).

  It does this for every rule, before committing, in the same sandboxed DuckDB *(call: one
  meaning for every rule; checking a large table costs a scan per write, which is
  acceptable)*. A `relationship` rule checks against the other table's current version; one
  whose `to` is the table itself reads the table as the write would leave it.
- **One write at a time.** A write to a table with a contract holds the table's
  `_debox_write.lock` (an OS lock, `debox.core.locks`) from the schema check, after its rows
  are staged, to after the commit, so two writers cannot both pass a `unique` rule with the
  same rows. The second waits up to a minute, then gets `TABLE_BUSY`. A dry run takes no
  lock.
- **The rows are read once.** A `RecordBatchReader` value is spooled to Parquet in the call's
  temp folder; the contract's view and the write both read that file as an Arrow dataset
  (DuckDB reads no file: only Arrow data is registered). *(Final fix:)* The rows are staged
  through the write's own cast (`Fit`), a Table's as a reader's, so the contract checks the
  values the table will hold: two `timestamp[ns]` values in one microsecond are one value
  to a `unique` rule, as they are in the table. A value the cast refuses is refused while
  staging, before the contract runs; `TIMESTAMP_TRUNCATED` counts what staging cut, once.
- **Codes.** `CONTRACT_FAILED` (`CONFLICT`), `CONTRACT_WARNING`, `TABLE_BUSY` (`CONFLICT`),
  `TABLE_LOCK_FAILED` (`RESOURCE`), `DROPPED_ENTRY_REPLACED` and `ENTRY_NOT_MARKED`
  (warnings), and `DRY_RUN_CHILD_WRITES` (`INVALID_INPUT`) for a child write that is not a
  dry run under a call that is one. *(Final review:)* `TABLE_GONE` (`CONFLICT`) for a table
  dropped while its checked write ran, and `CONTRACT_UNREADABLE` (`CONFLICT`) for a stored
  contract that cannot be read (see "Settled when it was built (Task 21a)").
- `dataset.doctor` reports `CONTRACT_ORPHAN` for an entry whose table is gone, and
  `ENTRY_TRASH_GONE` for an entry `drop` marked whose trash entry is gone (as it does the
  archived artifact); `repair=True` removes them (Task 21b).

### SQL

`dataset.fetch_*(sql=...)` runs one `SELECT` only (the old statement-type check, now
`debox.core.sql`) in the old DuckDB sandbox (`sandbox_statements`): UTC timestamps, no
extension installed or loaded on its own, spill files under the call's temp folder, files
only in the allowed folders (for a fetch none: DuckDB allows its own spill folder and no
other), and external access off. Last comes
`lock_configuration`, so DuckDB refuses to change any setting after it: turning external
access off alone locks only the folders and itself, and `TimeZone` or extension autoloading
could be set again. Each active lake's tables are views `"<alias>"."<table>"` (see "Settled
when it was built (Task 19)").

### Settled when it was built (Task 18a)

The plugin, its packaging and `dataset.write`, with reads, `show` and `history`. Task 18b
builds `tables`, `drop`, `restore`, `fetch_all(to=)`, completion, the facade and the user
docs.

- **Packaging.** First-party plugins go in the root `main` extra, from the workspace, never
  in the base dependencies. `debox.modules.MANAGING` holds the managing modules, and the
  worker reads it alone: it loads any plugin, a first-party one too, by importing
  `debox_<name>`. `MODULES` is `MANAGING` plus the first-party plugins' `MODULE`s, built on
  its first read (a module `__getattr__`), so reading `MANAGING` imports no plugin. Main
  without its plugins is `NOT_INSTALLED` (hint: `uv sync --extra main`). `inline_session`
  registers once a module `debox.modules` already lists (the same `ModuleSpec`); another
  module with that name is `MODULE_EXISTS`.
- **The module.** `MODULE = ModuleSpec("dataset", DatasetConfig, ..., owns_scope=False,
  artifact_types=("lake_table",))`: storage gives lakes to `dataset` (`LAKE_OWNER`), and the
  module has no scope of its own. `DatasetConfig.write_batch_rows` is the most rows
  `dataset.write` passes to deltalake per batch; a bigger batch, or a reader's, is cut.
  `sample_rows` (the violating rows a check keeps per rule, 0 to 1000) came with Task 20b,
  `DatasetCatalog` comes with Task 21. Every operation runs in a
  runtime; deltalake is imported only in `types/delta/`.
- **Table names.** `table="alias.table"`, split on the first dot (aliases have no dots).
  `alias.table@N` names version N, for every read and `show`: `version` is a reserved global
  flag, so no operation has a `version` param. One parser, in the plugin's light part, refuses
  a version that is not a whole number or is above 2^63 - 1, a Delta version's limit
  (`TABLE_VERSION_INVALID`, hint `alias.table@3` and `debox dataset history`), `@N` on `write`
  and `history` (the same code), and a table name outside the lake alias rule or a Windows
  device name (`INVALID_NAME`).
- **Finding a table.** `plan()` and the runtime make the same calls: `storage.list(kind="lake")`
  maps the alias to its scope (`LAKE_NOT_FOUND`, with the closest alias), `storage.show` gives
  the lake's effective `level`, and `storage.path(scope, table)` the folder, a write path only
  for a write that is neither a dry run nor explained. A read, `show` and `history` check
  while planning that the folder holds a Delta log: `TABLE_NOT_FOUND`, with the closest table
  names, before a runtime starts. An `@N` read opens the newest version first, so a damaged
  log is `TABLE_UNREADABLE` whatever N is. N above the newest is `TABLE_VERSION_NOT_FOUND`,
  naming the newest, before deltalake looks for it (it can search for a huge N for minutes);
  an older N whose log entry is gone is the same code.
- **`dataset.write`** (S1):
  - `merge` is refused while planning with `MERGE_NOT_YET` (use append or overwrite; Task 44
    builds merge), and `keys` with another mode with `KEYS_NEED_MERGE`.
  - The value is a `pyarrow.Table` (or `RecordBatch`) from the top level, and may be a
    `pyarrow.RecordBatchReader` only from an operation running in the same runtime: a
    top-level value travels to the runtime as an Arrow file. Anything else is
    `VALUE_NOT_ARROW`; from the top level its hint says to pass a table, and to read a
    `RecordBatchReader` into one with `value=reader.read_all()`.
  - A new table is one with no active `lake_table` artifact of exactly its name, in plan and
    runtime alike: `artifacts.find(type="lake_table", name=table, exact=True)`, because a
    plain `find` matches a part of a name and keeps the newest 100. Its artifact is a
    deferred `artifacts.register(type="lake_table", name=table)` without an id.
  - The value's level is its producer's: the internal `classification` param a calling
    operation sets (Task 18b), else `internal` for a top-level value. `check_classification`
    compares it with the lake's level in `plan()` (PR 6a review: `CLASSIFICATION_BLOCKED`
    comes before a runtime starts, a value is sent or an SQL fetch's query runs; explain
    refuses it as it refuses `MERGE_NOT_YET`), and again in the runtime.
  - A value with no columns is `NO_COLUMNS` (INVALID_INPUT, hint "Pass a table with at
    least one column."), before Delta sees it *(PR 7a1 final review)*. *(Final fix:)* Delta
    takes `a` and `A` as one column, so names repeated exactly or ignoring case, among the
    columns or the fields of a struct (also one in a list, map or dictionary), are
    `DUPLICATE_COLUMNS` (INVALID_INPUT, naming each by its path, "id twice; s.a and s.A",
    hint "Rename or drop one of each pair, then write again."), the same for the dry run
    and the write.
  - `overwrite` replaces the columns too; an append whose columns differ is `SCHEMA_MISMATCH`,
    naming the columns, hint `--mode overwrite`. So is an append whose column does not fit the
    table's type (`columns.fits`), naming the column and both types. *(Final fix:)* A column
    of a type Delta has none for (`columns.held`: float16, time, duration, interval, a decimal
    of more than 38 digits, a union, also inside a list, map or struct) is
    `TYPE_NOT_IN_DELTA` (UNSUPPORTED). One refusal names every such column, "t is
    time64[us] and d is duration[us], which a lake table can't hold" *(part 5: an Excel
    sheet's time and duration were refused one retry at a time)*, with the hint "Cast them
    first: for a CSV, Excel, JSON or XML file, its `types` option (e.g. a time of day as
    `string`); for a Parquet file or a table you pass, cast the columns before you write
    them; or leave them out." (a Parquet file has no `types` option). An Excel duration read
    as `string` is Python's text for it (`1 day, 2:00:00`). It comes before an append's
    columns are compared and before deltalake sees a row (it refuses them with an error
    that names no column); a cast pyarrow has no kernel for is the same code. A dictionary's values are cast to their plain type before it
    is decoded (pyarrow has no `take` for a string view). A value that does not fit
    its column is `VALUE_DOES_NOT_FIT`, a null in a required column `NULL_IN_REQUIRED_COLUMN`,
    and a timestamp's part below the microsecond is cut with `TIMESTAMP_TRUNCATED`. See "A
    lossless append" under the final review's settlements. Each commit carries its run id
    (`debox.run_id`).
  - The report is `table`, `version`, `rows`, `mode`, `created` and `dry_run`, all history
    keys, plus `classification_override` when `allow_classification` let the rows in.
    `created` means the write registered a new `lake_table` artifact (no active one had the
    table's name), not that the folder was new. *(PR 6a review)* Changing a lake's alias
    (`storage mark --alias`) orphans its tables' artifacts, which are named `alias.table`:
    `dataset.tables` then shows the tables `registered: false`, the next write to one says
    `created: true` although the table already had versions, and the old names stay active
    (and offered by completion) until `dataset.doctor --repair` (Task 21b) renames or archives
    them. Its
    metrics are `rows` and `batches`. `version` is the one this write committed, also past
    another writer's commit: deltalake moves the `DeltaTable` it writes through to its own
    commit. A table's first write has none to pass and reads the version again.
  - `dry_run=True` finds the table, checks the classification, checks that Delta has a
    type for every column (`TYPE_NOT_IN_DELTA`) and that an append's columns fit the table's, then tries them on an empty copy of the table in the call's
    temp folder (so it is `SCHEMA_MISMATCH` exactly when the write would be). It casts every
    batch as the write would (so `VALUE_DOES_NOT_FIT`, `NULL_IN_REQUIRED_COLUMN` and
    `TIMESTAMP_TRUNCATED` come exactly when the write's would), counts the rows and reports
    the version a write would make. It asks a read path, writes nothing and defers nothing.
  - deltalake's messages can hold row values, so a failed write names the exception's type
    only: `VALUE_STREAM_FAILED` when the value's producer failed (a producer's own `DeboxError`
    passes through), `TABLE_NOT_WRITTEN` for deltalake's own failures (a `DeltaError`, an
    Arrow error, or the bare `Exception` deltalake 1.7 raises). Anything else is a bug: the
    Dispatcher's `UNEXPECTED_ERROR`, which names its type. A value that does not cast never
    reaches deltalake: the write's own cast refuses it first (`VALUE_DOES_NOT_FIT`).
    *(Final fix:)* deltalake makes a table's folder before it reads a row, so a first write
    that fails would leave an empty folder, which the doctor calls `STRAY_ENTRY`. The write
    notes whether the folder was there; on any failure it removes the folder only if this
    write made it, no Delta log is in it, and it is empty (`_remove_made`, as `write_lock`
    does). A folder that holds a file stays: it may be a concurrent first write's, so a
    large first write that fails after deltalake flushed part files leaves them.
- **Reads.** `dataset.fetch_*(table)` are the built fetch verbs; their report is the `table`
  and the `version` read, and `source_classification` gives them the lake's level.
  `dataset.show(table)` reports `table`, `lake`, `scope`, `version`, `rows`, `files`, `bytes`,
  `columns` (`name`, `type`), `level` and `artifact_id`, from the Delta log; it never reports
  a file's minimum and maximum values. `dataset.history(table, limit=50)` reports `versions`
  (`version`, `at`, `operation`, `rows` added, `run_id`), newest first, never an operation's
  parameters, which can hold values.
- **In core and storage.** `FetchHandler.source_classification(params)` sets the level of what
  `fetch_one` and `fetch_all` return. An open cursor's batches carry no level (`BatchMessage`
  has no field for it): main gets it on the cursor's run when the cursor closes, and nothing
  in main reads a batch's level. `storage.show` and `storage.list` report `level`, the
  effective level, next to the scope's own `classification`.
- **`fetch_all(to=)`** plans the real `dataset.write` as its child, whose plan checks the
  target. (Task 18b made it write; it refused at run time until then.)

### Settled when it was built (Task 18b)

`tables`, `drop` and `restore`, `fetch_all(to=)`, completion and `@last`, the facade, and
explain in `inline_session`.

- **`dataset.tables(lake=None)`** (main, S0): one row per folder of a lake that holds a
  `_delta_log` (other folders and files are not tables), sorted by lake alias then table:
  `lake` (the alias), `table` (`alias.table`), `artifact_id` (its active `lake_table`
  artifact, exact name), `level` (the lake's effective level) and `registered` (false for a
  folder with no active artifact; its next write registers it). The artifacts are read with
  one `artifacts.find(type=lake_table, limit=10_000)`; when that list is cut at its limit, a
  table it missed is asked on its own, so a cut list never makes a table look unregistered.
  History keeps the params and the `tables` count, never the list. `lake=` takes an alias
  (`LAKE_NOT_FOUND` with the closest one). A lake that is gone lists nothing.
- **`dataset.drop(table, dry_run=False)`** (main, S1): finds the table as a read does
  (`TABLE_NOT_FOUND`, `LAKE_NOT_FOUND`; `@N` is `TABLE_VERSION_INVALID`), then
  `storage.trash(scope, path=table, lake_table=True)` as the owner, then `artifacts.tag`
  with `trash-<trash_id>` (one word, 32 characters: within the 50 a tag may have) and
  `artifacts.set_status(archived)`. The tag ties the artifact to that drop: a later table of
  the same name, dropped too, has its own. The folder moves first: a busy table
  (`RESOURCE_BUSY`, Windows error 32) leaves the artifact as it was, and a failed tag or
  archive after a good move is an `ARTIFACT_MISSING` warning whose hint names the
  `artifacts tag` and `set_status` commands still to run. The report is `table`,
  `scope`, `bytes`, `artifact_id`, `dry_run`, and, for a real drop, `trash_id` and `restore`
  (`debox dataset restore <trash_id>`). `dry_run=True` reports what would go and changes
  nothing. The archived artifact is the run's artifact.
- **`dataset.restore(trash_id, allow_classification=None)`** (main, S1): the trash item must be
  a dropped table (kind `table`, or a stranded item from a lake): `TRASH_NOT_FOUND` with the
  closest dropped table's id, or `NOT_A_LAKE_TABLE` with the `storage restore` hint. Then
  `storage.restore` as the owner; its `LAKE_NOT_FOUND` and `RESTORE_CONFLICT` get hints a
  dataset user can follow (restore the lake first; drop the new table of that name first),
  since a lake table takes no `--as` or `--to`. The artifact: the one tagged
  `trash-<trash_id>` (`artifacts.find(type=lake_table, tags=[...], status=all)`), made active
  (`reactivated`) and untagged (a failed untag is `ARTIFACT_TAG_LEFT`); without one (the
  drop's tag failed, or the table had no artifact), an active one of that exact name
  (`active`), else `artifacts.register` (`registered`); a failure is `ARTIFACT_MISSING`
  (`artifact: missing`). Never the newest archived artifact of the name: after drop, write
  again and drop, that one is the later table's. The report is
  `trash_id`, `table`, `scope`, `artifact_id`, `artifact`, plus `classification_override`.
- **The archived artifact outlives an emptied trash.** `storage.gc` removes storage's own
  artifacts only, and `artifacts.remove` is the owner's: a dropped table's archived
  `lake_table` artifact stays until `dataset.doctor --repair` (Task 21b) removes the ones
  whose trash entry is gone.
- **`fetch_all(to=)` writes.** The plan refuses `max_rows` with `to` (`INVALID_PARAMS`: `to`
  writes every row; the module's `max_rows` caps returned tables only), plans the source, then
  `fetch_targets`. In the runtime the source becomes a `pyarrow.RecordBatchReader` (its first
  batch read for the schema, the rest as the write reads), passed as the value of the
  `dataset.write` child with `table`, `mode`, `keys`, `allow_classification` and
  `classification`. The call's report is the source's plus `written` (the write's report),
  its metrics the write's, its value none (from Python, `Session.run` returns the report), its
  classification the rows' level. A source that fails mid-stream fails the call with its own
  error, the source closed, and nothing is committed.
- **The rows' level reaches the write.** `dataset.write` has an internal `classification`
  param (a calling operation's only; top level is `INVALID_PARAMS`). The level must be in the
  child's grant, which matches every param exactly, so it has to be known while planning; the
  18a hook, `FetchHandler.source_classification(params)`, is asked only once rows are read. So
  `FetchHandler.planned_classification(params, ask)` (a classmethod, default None) gives it
  from main's answers, asked with `planner.ask` while planning and with the ticket's answers in
  the runtime: the same calls, so plan and run agree. The dataset plugin's `Rows` gives the
  lake's level from the calls `plan()` makes anyway. `fetch_all(table="conf.t",
  to="internal.t")` is `CLASSIFICATION_BLOCKED` unless `allow_classification`.
- **A refusal says what set the level** *(PR 6a review)*.
  `FetchHandler.classification_origin(params, ask)` (a classmethod, default None, asked as
  `planned_classification` is) names it in a few words; `fetch_all(to=)` passes it to the child as the internal `level_from`, and
  `dataset.write`'s `CLASSIFICATION_BLOCKED` hint starts "The rows are <level> because of
  <level_from>.". The SQL fetch names its strictest visible lake (the first by alias among
  the strictest), and its own report carries it as `strictest_lake`.
- **A level the plan never saw fails closed.** Once the first batch is read, `fetch_all(to=)`
  asks `source_classification`. A level stricter than the planned one (or any level, when
  none was planned) is `CLASSIFICATION_NOT_PLANNED` before the write is dispatched: the
  source is closed, nothing is written, and the call keeps the source's level. A planned
  level stricter than the source's is allowed: the rows are written at the planned level.
- **A source with no records writes nothing** *(PR 7a1 final review)*. Its first batch has
  no columns (a JSON `[]`, an empty JSON Lines file, XML whose records' parent is empty), and
  no table can take that: `fetch_all(to=)` dispatches no write, so the table is left as it
  was, and succeeds with `NO_RECORDS`, "<source> holds no records: nothing was written to
  <table>", adding "; an overwrite with no records leaves any earlier rows in place" when
  `mode` is overwrite (true whether the table exists or not, so nothing looks it up), hint
  "Nothing to do if the export was empty today; otherwise check the file and its records
  option.". `written` has a write's keys: `rows` 0, `version` None (none was made),
  `created` false. `FetchHandler.source_label(params)` (default "the source") names the
  source; the files plugin's names the file, or "every file <pattern> matches".
- **A child write's own `dry_run`** plans no deferred `artifacts.register` (it would never be
  applied), so a parent's explain lists none.
- **`@last` and completion.** A real write to an existing table lists its artifact on the run
  (`Outcome.artifacts`), so `@last` finds it through `artifacts.recent`; a new table's joins
  through the applied register. `table=` and `to=` complete as `lake_table` (the active
  artifacts' names); `lake=` completes the lake aliases (`storage.list(kind="lake")`) and
  offers no `@last`: an alias is no artifact's name (storage's `lake` artifact is named by its
  scope), so `@last` there is `NOT_AVAILABLE`. `restore`'s `trash_id` completes as
  `dropped_table`: the trash items restore takes (kind `table`, and a stranded item from a
  lake), never a file's or another scope's, and no `@last`.
- **The facade hook.** `ModuleSpec.facade` wraps the module's own group facade: the session
  calls it once with the generic facade. The dataset plugin's `DatasetFacade` (its `facade.py`)
  delegates every operation and adds `s.dataset["alias.table"]` (`@N` too), the value of
  `fetch_all(table=...)`. `debox.Datasets` is made on first use by the root package's
  `__getattr__`, a subclass of the plugin's `Datasets` whose own session is `debox.session()`:
  `Datasets(session=None)` delegates to `session.dataset` and closes only a session it opened.
- **The CLI cannot write a value.** `Handler.value_required` (a hint) makes main refuse a
  top-level call with no value right after its params parse, before planning and without a run
  (`VALUE_REQUIRED`); a child call is not refused, so `fetch_all(to=)` still plans its write
  before any row exists. `dataset.write`'s hint names `s.dataset.write(...)` and `debox
  dataset fetch-all ... --to alias.table`. The CLI never has a value, so it refuses such an
  operation itself (`OperationInfo.value_required`, the same error) before it prompts for a
  missing param or opens a session.
- **Explain in tests.** The explain handler and its report live in `debox.dispatch.explain`;
  the runtimes module's `runtimes.explain` adds the runtime part, and `inline_session`'s
  stand-in executor module has an `explain` of its own without it.

### Settled when it was built (Task 19)

SQL over lake tables: `dataset.fetch_*(sql=...)`, with the SQL check in core.

- **Params.** The fetch verbs read `table=None` (positional, as before) or `sql=None`:
  exactly one, else `TABLE_OR_SQL` while planning (with neither, or both); a blank `sql` is
  `INVALID_PARAMS` while planning too. `show`, `history` and `write` keep `table` required.
- **One read path per active lake, no scratch database (A7).** The plan asks
  `storage.list(kind="lake")` once and a read `storage.path(scope)` for each lake that is not
  archived; the runtime asks the same (`refs.visible_lakes`). Nothing persists between
  calls: no scratch file, no session-wide connection.
- **One connection per call** (`types/duckdb/engine.py`), opened when the first rows are
  asked for and closed on every path (done, refused, failed, stopped early, a cursor closed).
  It runs `sandbox_statements(allowed=[], temp=<the call's temp folder>)` first, so its
  only files are its spill files in `<temp>/duckdb` (DuckDB allows its spill folder on its
  own; with the temp folder allowed, a query could list and read it), and no setting changes
  after them (`lock_configuration`). The runtime lists
  each lake's table folders and registers each table as a view `"<alias>"."<table>"`
  (identifiers quoted, a `"` doubled) over the table's latest Arrow dataset, read by
  deltalake (`types/delta`): DuckDB's own file system never touches a lake.
- **The statement check runs in the runtime,** on that connection
  (`debox.core.sql.single_select`): main's light part imports no DuckDB, so the plan checks
  only the params. A refused statement costs a runtime start (warm after the first).
- **Fail-closed classification (C6).** The result's level is the strictest of every active
  lake the query can see, even for `SELECT 1` and for a lake with no table: telling which
  tables a query reads would take a parse. It is known while planning from the lake list's
  `level`, so `planned_classification` and `source_classification` give the same level, and
  `fetch_all(sql=..., to=...)` carries it into its `dataset.write` child
  (`CLASSIFICATION_BLOCKED` into a laxer lake unless `allow_classification`). Results are
  over-classified, never under.
- **A table that cannot be read is skipped,** with a `TABLE_SKIPPED` warning naming the table
  and the error's code or type (never its message), so one broken table does not break every
  query; the skipped table is no view. The warning reaches the call through a new fetch hook,
  `FetchHandler.source_warnings()`, asked once the source is closed (as `source_report`), on
  every verb's result, a failed one's and a cursor's close.
- **Errors.** `sql_error` maps DuckDB's errors (see "`debox.core`"); a failure while the
  result streams comes through Arrow as an `OSError` carrying DuckDB's message, so it names
  DuckDB's kind when that is on the allowlist (`the query failed (Conversion Error)`), else
  `OSError`, and keeps nothing after it. An unknown table (`CatalogException`, `BinderException`) gets the
  closest view in the hint (`Did you mean "sales"."orders"?`), else the views it can read; an
  unknown function (an extension's, as `delta_scan`, or a misspelt one) gets a hint that the
  sandbox runs DuckDB's built-in functions only; an unknown column points to
  `debox dataset show`. A sandbox refusal is `SQL_SANDBOX_REFUSED`
  (PERMISSION); anything but one `SELECT` is `READ_ONLY_SQL`.
- **The report** is `versions`: each view's `alias.table` and the version it read. The rows
  stream from DuckDB's Arrow reader in batches of the module's `fetch_size`; `max_rows`,
  `fetch_one` and a cursor work as for a table.
- **A result may show the call's temp path.** `current_setting('temp_directory')` and
  `duckdb_settings()` are ordinary SELECTs, so a query can return the call's spill folder
  as a value. That is the caller's own folder for one call, not a secret. The sandbox
  refuses listing or reading the call's temp folder; only DuckDB's spill folder inside it,
  which holds this query's own spill files, stays open to DuckDB.
- **DuckDB 2 or later.** The plugin's `run` extra and main's extra both need
  `duckdb>=2.0,<3`: DuckDB 1.1 has no `allowed_directories` setting, so every query would
  fail, and DuckDB 1 has no `to_arrow_reader`, the reader the engine streams from (DuckDB 2
  deprecates `fetch_arrow_reader` for it).

### Settled when it was built (Task 20a)

The expression language and the rule engine in `debox.core`.

- **`ExpressionError`** is a `DeboxError` (`INVALID_INPUT`, `EXPRESSION_INVALID`) and always
  has a hint: the allowed functions for an unknown one, the close names (else the available
  columns) for an unknown column. Its messages speak of "the expression". `parse(expr)` checks
  syntax only; column names are checked when it compiles.
- **`predicate_to_sql(expr, columns)`** adds `== != < <= > >=`, `and`, `or` and `not` over
  `to_sql` operands, and calls `to_sql` in one place, so Task 36 changes `to_sql` once.
  `parse_predicate` is its syntax check, which `expect` rules use when they load.
- **`compile_rule(rule, now, *, view, columns, views)`** returns a `Query(sql, binds, kind)` for
  all ten types: `rows` (the SQL selects violating rows), `count` (`row_count`) or `schema`
  (`columns`: no SQL). `view` is a view name, quoted by the compiler.
- **`evaluate(con, view, rules, now, *, sample, views)`** returns `Verdict`s (`rule`, `type`,
  `name`, `level`, `passed`, `violations`, `sample`; `to_dict()`), and an optional `detail`
  (numbers only, left out of `to_dict()` when empty): a failed `row_count` counts as 1
  violation with `detail` such as `3 rows, min 5`. `sample=0` still counts.
  An error about the SQL text or schema is `INVALID_RULES` naming the rule; a sandbox refusal is
  `SQL_SANDBOX_REFUSED`; any other driver error names its type only. Samples pass through
  `json_safe` (Decimal as text, dates as ISO text, bytes as hex).
- **`parse_rules_toml(text, *, source)`** reads `[[rules]]`; a TOML error names `source`
  (a display name, never a host path) and the line. TOML dates become ISO text.
  `load_rules(rules)` only validates (no I/O); a `relationship`'s `to` may not name a version.
- **Ages take seconds** (`90s`), so an old `max_age = "90s"` still loads.
- **Core imports only `debox.core.*`.** `scripts/architecture.py` refuses any other debox
  import in a file under `src/debox/core/`.

### Settled when it was built (Task 20b)

`dataset.profile`, `dataset.check` and `dataset.read_rules`.

- **Where it lives.** `quality.py` holds the two handlers and the verdict-to-outcome rules;
  `types/duckdb/engine.py` gains `profile` and `check`, which open one sandboxed DuckDB
  connection per call, register the table as view `data` and each relationship target as
  `__to_N`, and close it on every path.
- **A failed check is returned, not raised.** An error-level rule that fails gives
  `Outcome(status=FAILED, report, errors=(RULE_FAILED,))`: the Dispatcher drops the report of a
  raised error, and the verdicts are the point. `RULE_FAILED` (`CONFLICT`) names the rules'
  labels and violation counts (never a value); the sample rows are in `report["verdicts"]`. A
  failed `warn`-level rule is a `RULE_WARNING` and the call succeeds. The CLI prints a failed
  call's report (stdout) beside its errors (stderr) and exits 1; `s.dataset.check(...)` raises
  `OperationError` whose `.result.report["verdicts"]` holds them.
- **Rules.** Neither `rules` nor the file pair checks the table's contract (Task 21a), and is
  `RULES_REQUIRED` only when it has none; both is `INVALID_PARAMS`; one of `rules_scope`/`rules_file` is
  `INVALID_PARAMS` naming the other. Inline rules are validated while planning, so a bad rule
  starts no runtime. A relationship's `to` with `@N` is refused by `load_rules`
  (`INVALID_RULES`, naming the rule) before the target is looked up.
- **Classification** of a check is the strictest of the table's lake and its relationship
  targets' lakes. A `sql` rule sees the table as view `data`, plus the
  views of the relationship targets the same check reads (`__to_N`: it shares their
  connection, and splitting it would reorder or repeat work); every target's level counts in
  the result's classification. It never sees other lake tables. Profile's is the table's lake.
  Metrics: `rules`, `failed` (error-level), `warned` (warn-level).
- **Facade.** `Facade.as_rows(records, result)` (in `debox.api`) lets the dataset facade return
  `Rows` over `columns` and `verdicts` without importing `debox.api`, which a plugin may not;
  `table` and `version` stay on `rows.result.report`.

### Settled when it was built (Task 20c)

`dataset.reconcile`, ported from the old `datasets/reconcile.py` (#34) without its publishing.

- **Where it lives.** The handler is in `quality.py` beside `Profile` and `Check`; the SQL is
  `types/duckdb/reconcile.py` (the light part never imports duckdb) and `engine.reconcile`
  registers the two sides and calls it. The result is a report, not a published dataset.
- **The four fixes.** The sides are views `__left` and `__right`, so one table at two versions
  works; the temp tables are `__debox_cl`, `__debox_cr` (and `__debox_cm`, `__debox_cg` for
  the mismatches and groups), so no table or column of a user's clashes; a `float_tolerance`
  that is not finite or is negative is `INVALID_PARAMS` while planning, so the SQL never sees
  `inf` or `nan`; and `TABLES_DIFFER` replaces `RECONCILE_DIFFERENCES`.
- **A difference is returned, not raised.** `Outcome(status=FAILED, report,
  errors=(TABLES_DIFFER,))` (category `CONFLICT`), like a failed check, so the report
  survives; from Python it is an `OperationError` whose `.result.report` holds it. The message
  counts value, key-only and group differences and the duplicate keys of each side, numbers
  only. Duplicate keys count as a difference; they are reported, then left out of the rest of
  the comparison.
- **The report.** `left`, `left_version`, `right`, `right_version`, `matched`, `summary`
  (exact counts), `duplicate_keys` (`left`, `right`), `mismatches` (`key` as column to value,
  `column`, `left_value`, `right_value`; a key one side lacks has column `<row>`) and `groups`
  (`measure`, `group`, `left_value`, `right_value`, `difference`). Each list is capped at
  `sample_rows` (the counts are not) and passes through `core.rules.json_safe`. The metrics are
  the summary's integers.
- **Errors.** `keys` must not be empty, and `group_by` and `measures` go together
  (`INVALID_PARAMS`); a key, group or measure column missing from either table is
  `UNKNOWN_COLUMNS` with did-you-mean over the columns both have; a measure must be an integer
  or decimal column. A DuckDB failure while comparing (a decimal too wide for the common scale)
  keeps only its type (`sql_error`), as it can hold values.
- **`exclude`.** It skips a column's value comparison only. Excluding a key, group or measure
  column is accepted: a key still matches rows, and a group or measure column still builds the
  group sums (nothing refuses it, as a key such as a load id may be excluded by design in the
  row hash). A name that is not a column of both tables is ignored, with an
  `EXCLUDE_NOT_FOUND` warning that names it and suggests a close column; `summary` lists only
  the columns it skipped.
- **A group only one side has** is reported whatever its sum (even an all-NULL one).
- **A failed comparison** (a decimal too wide for `DECIMAL(38, s)` at the wider scale, an
  overflowing sum) is `SQL_ERROR` with the error's type only and a hint that names `exclude`.
- **Classification** is the strictest of the two tables' lakes.
- **Params** take lists from Python (`keys=["id"]`); the CLI repeats the flag.

### Settled when it was built (Task 21a)

Notes and contracts, and the contract every write checks. `dataset.doctor` came next (Task
21b).

- **Where it lives.** `catalog.py` holds `DatasetCatalog` (one table, `entries(lake_id,
  folder, note, rules_json, updated_at, trash_id)`, primary key `(lake_id, folder)`);
  `contracts.py` holds `annotate`, `contract`, `contract_rules` and `entry`, all in main;
  `handlers.py`'s `Write` checks the contract; `types/delta/tables.py` gains `write_lock`,
  `staged`, `check_schema` and `count`; `types/duckdb/engine.py` gains `contract`.
- **The key** is the lake's scope id (`refs.Located.lake_id`, from `storage.list`) and the
  table's folder name. An alias change or a scope rename keeps a table's entry. A
  relationship rule's `to` stays an `alias.table` the user wrote; a target not found while
  planning a write, or a check of the contract, keeps its code (`LAKE_NOT_FOUND`,
  `TABLE_NOT_FOUND`) and says which rule of which contract to update.
- **A note** is stripped; an empty one clears it; more than 4000 characters, or a lone
  surrogate, is `INVALID_PARAMS`. An entry with neither a note nor rules is deleted.
- **Drop and restore** (ruling C4). `drop` marks the entry after the trash. The table is in
  the trash by then, which is the drop, so a mark that fails is an `ENTRY_NOT_MARKED` warning,
  not an error, and the drop's report (its `trash_id`, `restore`) stays; the entry stays live
  (fail-closed: a new table of the name is checked against it), and the doctor finds it.
  `restore` unmarks it in a catalog transaction
  around `storage.restore`, so a refused restore (`RESTORE_CONFLICT`) leaves it hidden.
- **The order of a checked write.** The rows staged once, cast to the table's types
  (staging reads only the producer, so a slow source holds no lock), the table's lock (not for a dry run), the schema check
  (`SCHEMA_MISMATCH` comes before the contract), the contract, then the write. Every handle (the DuckDB connection, each Parquet reader) is closed and the
  staged file removed before the call's temp folder goes.
- **The view by mode.** Append: the current version's Arrow dataset `UNION ALL BY NAME` the
  new rows; overwrite, or a new table: the new rows. Relationship targets are views `__to_N`
  at their current version and are planned (`TABLE_NOT_FOUND` before a runtime starts).
- **The lock.** `_debox_write.lock` in the table's folder, taken with `core.locks`: a second
  writer waits `LOCK_WAIT_S` (60 s), then `TABLE_BUSY`. Delta reads only the files its log
  names, and vacuum (deltalake's and Spark's) skips names that start with `_`, so the file is
  never taken for data. A folder the lock had to make is removed when nothing was written.
- **`CONTRACT_FAILED`** is returned with `report = {table, version (the table's, unchanged),
  verdicts, dry_run, mode}`. Its message is `<n> contract rule(s) failed on <table>: <rule
  (violations)>; ...`, labels and counts only. Its hint says how to read the verdicts and how
  to check the table with other rules. *(Final review:)* `fetch_all(to=)` dispatches its
  write with `check=False` and returns the write's outcome as its own: the source's report
  with `written` (the write's report, verdicts included), the write's errors and warnings,
  its status and its classification, which is the strictest of the source's and the
  write's.
- **Classification** of a checked write's outcome is the strictest of the lake's level, the
  rows' level and each relationship target's: the verdicts' samples hold all three.
- **Metrics** of a checked write add `rules`, `failed` and `warned` to `rows` and `batches`;
  the report adds `verdicts`. A write with no contract keeps its old report and metrics.
- **A dry-run parent's child write** (ruling C7). A top-level call's planner is a dry run
  exactly when the call is, and a child's planner keeps its parent's (`call_dry_run`). So
  `Write.plan` refuses `planner.call_dry_run and not params.dry_run` with
  `DRY_RUN_CHILD_WRITES` before a runtime starts; a top-level write and its explain are never
  refused, and explaining such a parent refuses as running it would.
- **Settled in the final review.**
  - *The schema first.* A checked write compares the value's schema with the table's
    (`SCHEMA_MISMATCH`) before it stages any row, for a Table and a reader alike, so a reader
    of other columns is refused unread and waits for no lock. Under the lock it checks again
    only when the table changed meanwhile, or staging changed the rows' types
    (`tables.unchanged`) *(PR 7a1 final fix)*.
  - *A rule that cannot run.* An `INVALID_RULES` the engine raises while it evaluates a
    contract (the column is gone, a type does not fit) says it is the table's contract's:
    `rule <label> of <table>'s contract: <why>`, and the hint says how to set the contract
    again and how to try rules with `check --rules`. A `check` with rules given keeps the
    engine's message.
  - *A table dropped during its write.* The write remembers, under the lock, whether the
    table was there; if it was and is not when the contract has passed, it is `TABLE_GONE`
    and nothing is written (a write would make a new table with no contract). `drop` takes
    the table's write lock for up to `DROP_LOCK_WAIT_S` (5 s) before it trashes the table:
    a write that holds it makes the drop `TABLE_BUSY`, and a lock it cannot take is
    `TABLE_LOCK_FAILED`. A dry-run drop takes no lock.
  - *A contract that cannot be read.* `DatasetCatalog` reads stored rules once, in `_read`:
    rules that are not JSON, JSON `null`, or rules `core.rules.load_rules` refuses are
    unreadable. `entry()` (the write's and `check`'s lookup) raises `CONTRACT_UNREADABLE`
    (`CONFLICT`) with a hint to set the contract again or clear it, never the stored text, so
    a write stays fail-closed; `dataset.entry` reports `unreadable: true` and `show` shows
    `contract: {unreadable: true}` with a `CONTRACT_UNREADABLE` warning.
  - *A replaced dropped entry.* `DROPPED_ENTRY_REPLACED` names `debox dataset restore
    <trash_id>` only while `storage.trash_list` still lists that trash item; once it is gone
    the warning says the old table cannot come back and that nothing is to be done.

### Settled when it was built (Task 21b)

The dataset doctor and `inspect_tables` (ruling A8b: `debox doctor` stays cheap and offline).

- **Where it lives.** `doctor.py` holds `dataset.doctor` (main, S0) and
  `dataset.inspect_tables` (hidden, runtime, S0); `types/delta/tables.unopened` opens a table.
  `debox.core.paths` holds `LAKE_TOML` and `OS_LITTER`, which storage and dataset share.
- **Offline by default.** The doctor makes every check that needs no driver in main. Only
  `deep=True` child-dispatches `inspect_tables` per lake that has tables; without it the report's
  `not_opened` counts them and a `note` names `debox dataset doctor --deep`. Only an inspect
  that never ran its worker ends the deep pass *(fix round 1)*: its result names no runtime
  (planning, creating or installing it failed: the runtimes executor adds `runtime` to a
  result only once the runtime is ready) or it failed with `SPAWN_FAILED`,
  `RUNTIME_NOT_BUILT` or `PATH_TOO_LONG` (no worker could start in it). The lakes left are
  then one `INSPECT_SKIPPED` warning with that call's code and hint. Any other failure (a
  worker that crashed, a lake folder `inspect_tables` cannot list) is that lake's
  `INSPECT_FAILED`, by code or type only, and the next lake is still opened.
- **The checks.** A lake's folder: `STRAY_ENTRY`, `BAD_TABLE_NAME` (`refs.is_table_name`),
  each naming the path quoted (`!r`: a name is whatever its maker typed);
  `lake.toml`, `OS_LITTER` and a folder that holds only `_debox_write.lock` (and litter) are
  known. A folder with a Delta log is a table and is never listed; another folder is listed
  only up to its first name that is neither the lock nor litter. `LAKE_FOLDER_MISSING`: the
  lake's folder is gone (never repaired; the hint says put it back or trash the lake), and
  while it is, every finding of that lake is listed without its repair: a folder moved away
  may come back with its tables. *(Final review:)* `LAKE_UNREADABLE`: listing the lake's
  folder, a folder in it or what is in it raised `OSError` (named by type only); the
  doctor holds that lake's repairs the same way and goes on with the other lakes. Every
  lake's folder is checked, also in a narrowed run, so a held lake is known. The catalog
  (`DatasetCatalog.entries`, one SELECT; a row whose rules are not JSON is listed with no
  entry): `CONTRACT_ORPHAN` (a live entry
  whose lake or folder is gone), `ENTRY_TRASH_GONE` (a marked entry whose trash id
  `storage.trash_list` no longer lists), `CONTRACT_TARGET_GONE` (`relationship_targets`, the
  write's own lookup, raises a `NOT_FOUND`: its message and hint, so a gone table counts as
  well as a gone alias), `CONTRACT_UNREADABLE` (rules that are not JSON, JSON `null`, or
  that `core.rules.load_rules` refuses, or any other refusal of the target lookup: by code or
  type only, never repaired, and the other checks still run; `set_rules` replaces damaged
  rules, so setting the contract again or clearing it puts it right, while `entry()` raises
  `CONTRACT_UNREADABLE` with the same hint, so a write stays fail-closed). The artifacts
  (`artifacts.find` per status, `manage.FIND_LIMIT`, newest change first; `DOCTOR_LIST_CUT`
  at the limit): `ARTIFACT_TRASH_GONE` (archived,
  tagged `trash-<id>`, none of its trash items left), `ALIAS_ORPHAN` and
  `ALIAS_ORPHAN_AMBIGUOUS`.
- **A lake in the trash** *(final review)*. A finding whose lake is not among the active
  lakes asks `artifacts.get` for the lake's scope artifact (its id is the scope id). An
  archived one is a lake in the trash: the finding is listed without its repair
  (`CONTRACT_ORPHAN`, `ALIAS_ORPHAN` and any other repairable finding of that lake), and the
  hint says to restore the lake (`debox storage restore <trash_id>` when exactly one trash
  item is that lake's scope, otherwise `TRASH_ID` and `debox storage trash_list`) or to wait
  until the trash is emptied. `ARTIFACT_NOT_FOUND` is a lake gone for good: the hint says so
  and the repair removes or archives as before. Any other failure of that lookup fails the
  doctor.
- **An artifact's lake.** `artifacts.register` takes `tags`, and a write's or a restore's
  register tags the artifact `lake-<scope id>` in the same call. A `lake-` or `trash-` tag is
  debox's only when an id follows the dash (`debox.core.ids.is_id`: trash ids and scope ids
  are `new_id()` values), so a user's `trash-later` is never taken for a drop's. An
  `ALIAS_ORPHAN`'s lake is
  its tag's; an older artifact with none falls back to the lakes that hold a table of its
  folder name, and two such lakes is `ALIAS_ORPHAN_AMBIGUOUS`, never repaired. It is renamed
  only to a table that is there: when its lake no longer holds the table, or the lake is
  gone for good, the repair archives it (its hint says the lake is gone for good; a lake in
  the trash keeps it, as above). Of two orphans that would take one new name, the
  newest takes it and the other is archived; a name that has an active artifact already
  archives the orphan.
- **Repair.** `repair=False` lists; each finding's hint says what the repair would do.
  `repair=True` (`TENANT_ARCHIVED` on an archived tenant) removes orphaned and trash-gone
  entries (`DatasetCatalog.remove`, only if the row is still as it was read), removes
  trash-gone artifacts and renames or archives alias orphans, through the artifacts
  operations as their owner. A trash-gone entry is removed even when a table of its name is
  there *(fix round 1 ruling, reversing the scope's unmark)*: after a purge that is a new
  table, which must not get the old note and contract; a restore whose catalog commit failed
  sets them again by hand, as the hint says. The report's `repaired` lists `{code, what, done}`; a repair that fails is a
  `REPAIR_FAILED` warning with its code only. Folders and contracts are never repaired.
- **Report and history.** `{lakes: [{lake, scope, tables, opened, issues}], repaired,
  not_opened, note?}`; findings are warnings; metrics `lakes`, `tables`, `issues` (and
  `repaired`). The doctor keeps no history keys (its report names tables);
  `inspect_tables` keeps `lake`, `tables`, `opened`. `BAD_TABLE` names the table and the
  exception's type, never deltalake's message (it can hold paths and values).
- **A narrowed run.** `lake=ALIAS` (`LAKE_NOT_FOUND` with did-you-mean otherwise) checks that
  lake's folder and keeps the catalog and artifact findings of its scope id; a finding of a
  lake that is gone shows only in a run of every lake.

## Files and fetchers

### files (`debox-files`)

Ported from `git show dc3289409f21:src/debox/modules/files/`.
- **Config.** `FilesConfig(FetchConfig)` with `max_unpack_bytes=10 * 2**30` and
  `max_shared_strings_bytes=512 * 2**20`, the files module's own guards. Both came with
  Excel's size checks (Task 23b's fix round, amending A7, which had left `max_unpack_bytes`
  to unpacking); unpacking uses `max_unpack_bytes` too. `storage.copy_in`'s cap is
  `StorageConfig.max_copy_bytes` (renamed from `max_unpack_bytes` in Task 22), so the two never
  share a name.
- **In a runtime:** `fetch_*(+FileSource)`. Internal or outside file → Arrow.
  - Formats: CSV, JSON, JSON Lines and Parquet (pyarrow); `.xlsx` and `.xlsm` with
    `files[excel]`; XML with `files[xml]` (see "Settled when it was built (Task 23b)").
    JSON, JSON Lines and Parquet are main's old `file.ingest` readers; the old CSV reader was
    DuckDB, which files may not import, so CSV is rewritten on
    `pyarrow.csv` with the old reader's guarantees (see "Settled when it was built (Task
    23a)").
  - It plans the read path as `FileSource` says. Inside a shortcut, the file is in the call's
    own temp scope, which the ticket already holds.
  - Why a runtime, even for CSV *(call)*: one route for every format (Excel and XML need
    packages main never installs), and a shortcut runs it as a child in the runtime it is
    already in. A notebook reading a CSV pays for a worker start; measure it along with the
    warm-worker question (see "Left to the builder").
- **In main:**
  - `show(scope, dir, name)` (S0): kind, size, level, members, and a preview for text, CSV,
    JSON and Parquet (pyarrow is in main). It was `inspect`. See "Settled when it was built
    (Task 24a)".
  - `write(value, format="parquet", csv={}, parquet={}, +FileTarget)` (S1): Arrow → a file.
    It replaced `storage.write_parquet` *(call: storage only manages files)*. pyarrow is in
    main, so a notebook's table never travels to a runtime to be saved.
  - `pack(scope, dir, names, allow_classification=None, +FileTarget)` (S1): a zip of files,
    folders and patterns in `dir`. `to_name` is the archive's name, ending in `.zip`. See
    "Settled when it was built (Task 24b)".
  - `unpack(scope, dir, name, to_scope, to_dir="", if_exists="fail", dry_run=False,
    allow_classification=None)` (S1): `FileTarget` without `to_name`, because members keep
    their names. A zip or tar; every hostile case (a path out of its folder, a link, a bomb,
    a lying header, a name Windows refuses, two names one file where case does not matter)
    fails before the first write, the members are written through one
    `storage.write_files`, and lakes are refused. See "Settled when it was built (Task 24b)".
- **Large files.** `storage.write_file` accepts a staged file as well as bytes, so large files
  are never held in memory.

#### Settled when it was built (Task 23a)

`files.fetch_one`, `fetch_many` and `fetch_all` over `SourceParams(FileSource)`, which adds
`classification`, a level only a calling operation sets. CSV, JSON, JSON Lines and Parquet;
Excel and XML came with Task 23b (below).

- **Where.** `storage.path`'s read answer says `scope` (the deepest scope holding the path),
  its `kind`, its own `scope_level`, and `level`: the strictest of that scope and every child
  scope under the path (`scopes.level_under`, which `copy_in` uses too). A file's rows take
  `level`; a pattern's take `scope_level` (below); an outside
  file's are `internal`; a level the caller passes (`classification`) is kept when stricter, so
  a shortcut reading its own download in its temp scope keeps its source's level. The origin
  passed to a `to=` write is `scope:<deepest scope>` or `outside`. A lake's files are refused
  in the plan (`LAKE_FILES_REFUSED`), and a missing file is `FILE_NOT_FOUND` with up to three
  close names and the `debox storage search` that lists the folder.
- **Patterns.** `name` with `*`, `?` or `[` is one folder's regular files, matched with
  `fnmatch` (case follows the platform), sorted by code point; dotfiles, `*.part`, folders and
  links are left out (`LINKS_SKIPPED` counts links). A file that has exactly that name wins
  (`Invoice [2026-01].csv`), in fetch, show, unpack and pack alike: the read asks for the
  folder (main and the runtime ask the same), then looks for the file in it. Storage gated
  the folder only, so the file wins only when it is a regular file, as a pattern reads: a
  link with that name is never followed (show and unpack say it is a link). A `[` name that
  finds nothing says `[` starts a pattern and `[[]` matches a literal `[`; a close name is
  never the name given. The plan lists them, so explain fails as
  the run would. The format is `format`, the pattern's extension or the files' own
  (`FORMAT_MIXED`, `FORMAT_REQUIRED`; the CLI asks for the format in a terminal and runs the
  call again). The files must share their column names (order may differ: each is put in the
  first file's order), else `SCHEMA_MISMATCH` names the file and the columns. A pattern's
  level is the level of the scope holding its folder (`scope_level`): it reads that folder's
  files only, and a child scope is a folder, so its files are never read.
- **Outside.** `check_outside` (which `planner.stage` runs too, and the read runs before it
  looks at the format) refuses, even on explain, another tenant's folder
  (`OTHER_TENANT_PATH`), this tenant's scopes (`INVALID_PARAMS`: read them by scope and name),
  debox's own state (`DEBOX_STATE_PATH`) and a folder (`OUTSIDE_NOT_A_FILE`). Where a path
  lies comes from `debox.core.paths.tenant_area`, which `copy_in` asks too, with one
  `OTHER_TENANT_PATH` text. Explain and dry run never check existence; a run refuses a missing
  file (`FILE_NOT_FOUND`; one written like `SCOPE:PATH` is told to use `scope=` and `name=`)
  and hands `copy_in` the absolute path, so `outside=` can never be read as `copy_in`'s
  `SCOPE:PATH` (a side door into a lake's Parquet). The runtime reads
  `context.tenant.temp / staged_name(outside)` (the name `copy_in` gives); a missing copy is
  `STAGED_FILE_MISSING`. Every outside read warns `READ_FROM_OUTSIDE` with the hint to copy the
  file in once. A file whose format nothing says is `FORMAT_REQUIRED`, in a scope or outside,
  and the CLI asks for it as for a pattern.
- **CSV.** Every column is read as text (`pyarrow.csv`, rows numbered in order), then cast by
  a plan made from every value of every file read: a leading zero keeps numbers text; whole
  numbers are `int64` (`decimal128(38, 0)` past it); numbers with a point
  `decimal128(38, widest scale)`; what no exact type holds (39 digits or more, an exponent,
  NaN, infinity) stays text with `CSV_KEPT_AS_TEXT`, never a double; `true/false`, `t/f`,
  `yes/no` are bool; ISO dates, timestamps (UTC when every value has an offset; mixed stays
  text) and times are typed only when every value is a real one. `types` sets a column's type
  instead. The bytes are decoded strictly first (`ENCODING_MISMATCH` with the byte's offset
  and `cp1252` or `latin-1` when the whole file decodes as it). That pass also follows the
  quotes as pyarrow does (a quote opens a value only at its start, `""` is a quote inside one,
  the next quote closes it), one regex per stretch of whole values, and a quote still open at
  the end is `CSV_UNTERMINATED_QUOTE` naming the row it opened on (the last row pyarrow
  reads), rather than one value holding the rest of the file. `CSV_EMPTY`, `CSV_BAD_ROW`,
  `CSV_CAST_FAILED` name the file, the column and the row, never a value. Duplicate or empty
  header names become `a_2`, `column_3` (`COLUMNS_RENAMED`). Day-first dates (`02/01/2026`),
  which DuckDB guessed, stay text: the order cannot be told from the values.
- **JSON.** The old reader, with `types` setting single columns (an unknown one is
  `COLUMN_NOT_FOUND`) rather than the whole schema, `JSON_TYPE_WIDENED` naming the column in
  its message (one code), `NaN` and `Infinity` kept as text, and no message quoting a value.
  Text is cast only into a column `types` sets: in a column the sample made a number or a
  bool it is `SCHEMA_DRIFT` naming its record, so `"0012"` never becomes 12. Decimals are
  `decimal128(38, widest scale)`, as CSV's *(PR 7a1 final review: a precision from the
  day's values made each day's file a new type, so a recurring `to=` load broke)*, and
  quantized at their column's scale; a value that does not fit is `SCHEMA_DRIFT`. A pattern's columns are the keys of its first file with records; a later
  file with another key, or without one in any record, is `SCHEMA_MISMATCH` (A3); a file of no
  records adds nothing. `dotted` refuses a key `a.b` beside a nested `a: {b}`
  (`JSON_KEY_COLLISION`); a column of lists or objects is JSON text without a warning;
  `struct` takes its columns from every sampled record.
- **Report and history.** The report has `inputs` (`{path, bytes}` in the scope, or
  `{outside, bytes}`), `input_count`, `format` and the non-default `options`; `history_keys`
  are `format` and `input_count` (run history keeps scalars only, so `inputs` stays in the
  report), and the rows are a metric.
- **Wiring.** `modules.FIRST_PARTY = ("dataset", "files")`; the light-main test blocks each
  plugin's non-`run` extras (openpyxl, defusedxml) while importing its light part.

#### Settled when it was built (Task 23b)

Excel and XML, each behind its feature: `sources.FEATURES` maps `xlsx` to `excel` and `xml`
to `xml`, and the read plans `files[excel]` or `files[xml]` (from `format`, the extension or
the pattern's files), so main never installs openpyxl and a runtime installs what the call
plans. openpyxl and defusedxml are imported in `types/excel/` and `types/xml/` only, where
they are used. Every XML parse, a workbook's included, goes through defusedxml: a document
that declares entities or refers to an outside one is `XML_UNSAFE`, never expanded or
fetched. Shared by the readers in `reading.py`: `chunks`, `column_names`, `INT64`,
`unsafe_xml` and the text casts CSV and XML use (`cast_text`, `cast_failed`,
`no_typed_column`). A reader is `read(inputs, options, config, warn)`: it takes the module's
`FilesConfig` (`fetch_size` rows a batch, and the size limits) rather than the batch size.

- **Excel.** The old reader ported, on openpyxl in read-only, data-only mode, with its own
  pass over the sheet's XML (defusedxml `iterparse`, a row at a time) for formulas with no
  saved value (`FORMULA_NOT_CACHED`) and merged areas (`EXCEL_MERGED_CELLS`, the top-left
  value filled in). `.xlsm` is read as data; `.xls` is `XLS_NOT_SUPPORTED`, by its extension
  while planning and by its first bytes in the runtime. `sheet` is a name (any case) or a
  position from 0; a wrong one is `SHEET_NOT_FOUND` with the close name and the sheets.
  `range` and `header_row` together are `INVALID_CONFIG` (a range's first row is its header).
  Changed from the old reader, each named in the plugin's README:
  - the header's cells, up to the last one that is not empty, are the columns; cells right of
    them are counted in an `EXCEL_CELLS_IGNORED` warning (the old reader dropped them
    silently);
  - types come from a sample (10,000 rows, every workbook in order) and a later value the
    type cannot hold exactly is `SCHEMA_DRIFT` naming the sheet, row and column (the old
    reader truncated a time of day into a date column);
  - times are `time64[us]` and durations `duration[us]` (the old reader made them text, with
    a wrong mixed-type warning); `EXCEL_TYPE_WIDENED` is one code naming the column;
  - a text formula saved as empty (`t="str"`, empty `<v>`) is a value, not
    `FORMULA_NOT_CACHED`.
- **Excel's size limits** (fix round 1). A workbook is a zip of XML, and openpyxl holds the
  shared strings whole: a 0.8 MiB file whose shared strings declared 206 MiB cost 339 MiB,
  and a 10 KB one with a row of a million empty cells 307 MiB. zipfile never returns more of
  a part than its declared size, so `types/excel/package.py` checks the declared sizes
  before openpyxl opens the workbook:
  - a part over 1 MiB that unpacks to more than 100 times its zipped size is
    `WORKBOOK_UNSAFE` (spreadsheet XML zips to about a tenth), and so is a
    `[Content_Types].xml` declaring more than 16 MiB, before it is read: it is parsed whole to
    find the shared strings, and a workbook's is a few KiB *(PR 7a1 final review)*;
  - parts declaring more than `FilesConfig.max_unpack_bytes` in all, or shared strings over
    `max_shared_strings_bytes`, are `WORKBOOK_TOO_LARGE`, the hint naming the field. The
    shared strings are the part `[Content_Types].xml` gives their content type (where
    openpyxl finds them) as well as `xl/sharedStrings.xml`, so renaming the part does not
    pass the check;
  - the sheet's own pass counts each row's cells as they start: past 16,384 (column XFD) is
    `EXCEL_ROW_TOO_WIDE`, naming the sheet and row. It holds for a part stored without
    compression, which no ratio catches.

  Each refusal comes in a fraction of a second, with no memory growth. A broken deflate
  stream (`zlib.error`, or `EOFError` for one that ends too soon) is `EXCEL_UNREADABLE`.
  openpyxl's warnings run under one catch (rows taken 256 at a time): one quotes a cell's
  value, and a runtime's stderr reaches a notebook. That one, a date serial out of range
  (read as the error `#VALUE!`), becomes an `EXCEL_DATE_OUT_OF_RANGE` warning naming the
  sheet and the first cell; the others say nothing about the data and are dropped.
- **XML** (G28). `records` is a path of local names (`orders/order`; `//order` or
  `feed//order` for any depth); a bare `order` is the root's, and `RECORD_PATH_NOT_FOUND`'s
  hint offers `//order`. A predicate, attribute, wildcard, axis or function is
  `XML_RECORDS_UNSUPPORTED`, refused by `XmlOptions` itself. `records` is required: a read
  without it is `INVALID_PARAMS` while planning (`sources.options`), with the block to pass.
  The path is followed one element at a time (each open element keeps the steps matched up
  to it), so a match costs the same at any depth; elements nested more than 256 deep are
  `XML_TOO_DEEP`, which bounds the stack a record's columns take. Records do not nest.
  - Columns: a child's text (`amount`), its attributes (`amount/@unit`), its children
    (`customer/name`), the record's attributes (`@id`), and text beside elements or a record
    of text alone (`#text`); namespaces left out. An element twice in one record, or two
    attributes of one local name, is `XML_REPEATED_ELEMENT`; its hint gives the `records`
    that reads a row per repeat. The walk keeps the names each open element of a record
    holds, so a repeated element is refused as it starts: `records` naming the list (the
    root) rather than its items fails at the second item, not after holding the document.
  - A record with nothing in it (no attribute, element or text) is not a row: an
    `XML_RECORDS_EMPTY` warning counts them and names the first.
  - Each file is read twice, streaming both times: first every file for its columns and its
    refusals (so a file that breaks a rule gives no row), then the rows, a batch at a time
    (`reading.chunks`), holding one record. Values are text; `types` casts as CSV does (`XML_CAST_FAILED` names
    the record; an unknown column is `COLUMN_NOT_FOUND`).
  - A pattern's columns are the first file with records' (A3, `SCHEMA_MISMATCH`). A file
    whose records' parent is there and holds no element (`<orders/>`) reads no rows; a
    parent holding other elements is how a typo in the last step looks, so it is
    `RECORD_PATH_NOT_FOUND`, with the close path and the elements that repeat. Broken XML is
    `XML_UNREADABLE` with its line and column.
  - expat reads UTF-8, UTF-16 and encodings of one byte a character. A file in a multi-byte
    one (Shift_JIS, EUC-KR) or one Python does not know is `XML_ENCODING_UNSUPPORTED`, naming
    the encoding the file declares, with the hint to save it as UTF-8. Only the parser's own
    errors are mapped: its events come from their own generator.
  - Measured on this machine: 200,000 records (18 MB) in 7 s, both passes, typed or not.
- **Report.** `options` lists the options given that differ from their defaults, and
  always `records`, which has none.
- **`FORMAT_MIXED`** names the kinds of file a pattern matched, by extension: "the pattern
  y/a_* matches .csv and .json files" (and "files with no extension").

#### Settled when it was built (Task 24a)

`files.write` and `files.show`, in main; `storage.write_parquet` retired.

- **`files.write(value, format="parquet"|"csv", csv=, parquet=, allow_classification=,
  +FileTarget)`** (S1). `WriteParams(FileTarget)` makes `to_name` required: a value has no
  name to take, so `fill_name_template(source_name=None)` fills only `{date}`, `{time}` and
  `{run_id}`. A name holding a folder is `INVALID_PARAMS` (put it in `to_dir`), one
  `safe_name` would change is `INVALID_NAME`, and an extension naming another format is
  `INVALID_PARAMS` with the right name (`format` decides; an extension no format claims is
  kept). The value is a Table, a RecordBatch, a RecordBatchReader (as it is, so a
  producer's own error type survives) or any Arrow stream; anything else is
  `INVALID_PARAMS`, and none at all `VALUE_REQUIRED` (the CLI's answer too).
  - **CSV** maps `delimiter`, `header` and the first `null_values` (written for a null)
    onto `pyarrow.csv.CSVWriter`. `encoding` is `utf-8`, or `utf-8-sig`, which writes a BOM
    first (A10). pyarrow quotes with `"` only, and `skip_rows` and `types` are for reading,
    so all three are refused with a hint, as are a delimiter of `"` or a line end and a null
    string holding one, which pyarrow would write into a broken file without a word.
  - **Parquet** `compression` is checked against the codecs pyarrow writes (`none`,
    `snappy`, `gzip`, `brotli`, `lz4`, `lz4_raw`, `zstd`, if built in), any case, with the
    close name. The other format's option block is refused.
  - **A column the format cannot hold** (CSV: a list, a struct, a map; Parquet: a union) is
    `TYPE_NOT_WRITABLE` naming each such column, found by opening a writer on an empty
    buffer per column before a row is read.
  - **Order** *(call)*: the call's checks, then `storage.write_file(dry_run=True)` as a
    child, then the write. A refused write, and a skipped one, read no row of the value (a
    stream stays unread), and a dry run stops there and makes no temp scope. Otherwise the
    file is made in a temp scope (`storage.temp_create`, the call's session), moved into
    place by `storage.write_file(staged=)`, and the temp scope discarded in a `finally` on
    every path (one storage can't remove is a `TEMP_NOT_REMOVED` warning; the session's
    sweep takes it later).
  - A value that fails while it is read is `VALUE_STREAM_FAILED` (INVALID_INPUT), naming the
    error's type only, as `storage.write_parquet` said it.
  - *(Fix round 1:)* A CSV refuses bytes (`binary`, `large_binary`, `fixed_size_binary`,
    `binary_view`) up front: `VALUE_NOT_WRITABLE`, hint "Write it as Parquet, or cast the
    column to text first.". A batch the writer still refuses (`ArrowInvalid`,
    `ArrowNotImplementedError`: an interval in a CSV) is `VALUE_NOT_WRITABLE` too, naming
    the first column refused when each is written alone to a scratch buffer ("a value in
    `gap` can't be written as csv; nothing was written"), else "the value"; pyarrow's text is
    never used. Parquet refuses its types when the writer opens (`TYPE_NOT_WRITABLE`), so a
    Parquet write meets this rarely; its hint is "Cast the column to a type Parquet holds
    first.". A full disk (`ENOSPC`) is `DISK_FULL` (RESOURCE), hint "Free space on the
    disk that holds DEBOX_HOME, then write again.". The temp scope goes on each path. A
    `ChunkedArray` (an Arrow stream of arrays) is `INVALID_PARAMS`, as any non-table is.
  - The report: `scope`, `path` (in the scope), `format`, `rows` (not for a skip),
    `bytes`, `sha256`, `action`, `classification` (`internal`: a user's own value) and
    `classification_override`. History keeps them but the override.
  - The facade's `write` takes the table first (`FilesFacade`, the module's `facade`
    hook): `s.files.write(table, to_scope="work", to_name="orders.parquet")`. The hints say
    `s.files.write(...)`, the session spelling every other hint uses; there is no
    `debox.api.files`.
- **`files.show(scope, dir, name)`** (S0). The kind comes from the extension (a read's
  formats, `zip`, and `tar` for `.tar` and its compressed forms), else from the first 64
  KiB: `text` when it decodes as UTF-8 (a BOM allowed) with no NUL, else `binary`. By kind:
  CSV, JSON and JSON Lines through their readers with the default options, their columns
  and first 20 rows; Parquet's columns and row count from the footer, and its first 20
  rows; text's first 20 lines (a table with one column, `line`); an archive's members,
  folders left out (name, bytes; the first 1,000 kept, the rest only counted in
  `members_total`); xlsx and xml only
  kind and size, with a `NO_PREVIEW` warning, hint "Read it with debox files fetch-many
  SCOPE PATH" (A9).
  - The preview is the call's `value`; the result's classification is the file's level.
    History keeps `scope`, `path`, `kind`, `bytes`, `level`, `rows` and `members_total`.
  - `Handler.previews` (and `OperationInfo.previews`): the CLI prints the preview after
    the report, a blank line between, and `--json` adds its rows as `value`, JSON-safe as a
    fetch's. In a notebook (fix round 1) the session returns a `Previewed` (`debox.api`),
    an `Item` whose `repr` and `_repr_html_` show the report and then the preview, and whose
    `to_arrow()` gives it (None when there is none); `.result` is as for any call.
  - It finds its file as a read does (`sources.one_file`, sharing `in_scope`'s checks): a
    lake's files are `LAKE_FILES_REFUSED`, a missing file `FILE_NOT_FOUND` with close
    names, a folder `NOT_A_FILE`; a pattern is refused. A file held open or not readable
    fails with the readers' codes and hints (`ARCHIVE_UNREADABLE` and `FILE_UNREADABLE` for
    an archive and a sniffed file). Content the look can't read *(call)* is a warning with
    the reader's code and message, its hint adding where to pass the options `show` does
    not take; the kind and size are still reported. An archive is opened and listed as
    unpack does (`archives.opened`, `Archive.entries`; final fix round): a broken one is
    `ARCHIVE_CORRUPT`, a tar whose end is not blocks of zeros included (tarfile stops
    without a word at a bad header, so the count was short), and the report then has no
    `members` and no `members_total`; `ARCHIVE_UNREADABLE` is for held open or not readable. A sniffed file is no exception (fix
    round 1): one whose bytes can't be read (an I/O error) is `binary` with a
    `FILE_UNREADABLE` warning; held open or not readable it still fails.
  - A CSV is typed from all of its values, so its preview reads the whole file.
- **The CLI splits `DIR/NAME`** for any params with `scope`, `dir` and `name` (G21), so
  `debox files show raw 2026/a.csv` works.
- **`storage.write_parquet` is gone.** `MOVED_OPERATIONS = {"storage.write_parquet":
  "files.write"}` (`dispatch/dispatcher.py`, with `moved_hint`) is read before close names by
  the Dispatcher's `UNKNOWN_OPERATION`, the facade's `__getattr__` and the CLI's invalid
  choice, so each says "storage.write_parquet moved: use files.write (s.files.write(table,
  ...))". With one writer left, storage's `_Write` base folded into `WriteFile`.

#### Settled in the final review (PR 7a1)

- **A file a reader can't open.** Every reader maps an error opening its file to its own
  `*_UNREADABLE` (`reading.unreadable`, the error's type only): a file another program holds
  open (`debox.core.paths.held_open`, as storage tells it) is RESOURCE, hint "Close the
  program that has it open (Excel holds a file it shows), then read it again."; any other
  permission error PERMISSION, hint "Make the file readable to you, then read it again.";
  anything else keeps the hint about a broken file or a wrong format.
- **Header names can be values.** A file with no header row read with `header=True` takes
  its first row for names, so no message lists a file's names whole: `COLUMN_NOT_FOUND`
  (`--columns`, `types`) gives only a close name (`reading.near_column`) and how many columns
  the file has; `SCHEMA_MISMATCH` names the differing columns only when the files share some,
  and otherwise "X shares no column with Y", CSV's hint adding `csv={'header': False}` as one
  cause.
- **Excel `types`.** `ExcelOptions.types` has CSV's meaning: a column it names is read as its
  cells' text (`cells.text`: `TRUE`, ISO dates, `2` for a whole 2.0) cast with
  `reading.cast_text`; a cell that does not fit is `EXCEL_CAST_FAILED` (`reading.cast_failed`,
  naming the sheet and the row), a name the sheet lacks `COLUMN_NOT_FOUND`. Such a column is
  never widened, and the hints of `EXCEL_TYPE_WIDENED` and `SCHEMA_DRIFT` name `types`.
- **A lossless append** *(PR 7a1 final fix, parts 2 to 4)*. deltalake casts an appended
  column to the table's type, also when that changes the value (1.5 into int64 is 1, a
  number into text is text), and on a first write it chooses Delta's types itself. So
  `dataset.write` decides both, in `types/delta/columns.py`:
  - *Types* (`stored`, `fits`). An append accepts exactly what Delta makes of the rows on a
    first write, plus lossless widenings. Delta's type for an incoming one (`stored`):
    - any timestamp is `timestamp[us]`: naive stays naive, and any zone becomes UTC;
    - `uint8/16/32` become the signed integer one size wider, and `uint64` becomes int64;
    - `string_view`, `large_string` and a dictionary of strings become string;
      `binary_view`, `large_binary` and `fixed_size_binary` become binary;
    - `date64` becomes date32;
    - every kind of list (`large_list`, `fixed_size_list`, `list_view`) becomes a list;
    - `decimal32/64`, and `decimal256` of at most 38 digits, become decimal128;
    - the same applies inside structs, maps and lists.

    A first write uses that mapping for the table's types (uint8 values up to 255 make an
    int16 column). An appended column fits when its mapped type equals the column's, or
    widens it:
    - integers: a wider one of the same sign;
    - floats: one as wide or wider;
    - decimals: one with at least the scale and the whole digits. An integer counts as a
      decimal of its whole digits (int64: 19). A `decimal128(38, S)` column, which cannot
      widen (`MAX_DIGITS`), takes any smaller scale or any integer.
    - timestamps: aware into aware (the same instant);
    - nested types: when their parts fit;
    - null: an all-null column fits anything.

    An unsigned integer also fits a signed column of its own width, which older tables
    hold. No integer fits a float, number and text never mix, and naive and aware never
    mix. A type Delta has none for (`held`: float16, time, duration, interval, a decimal of
    more than 38 digits, a union, also nested) is `TYPE_NOT_IN_DELTA` on any write, checked
    when the `Fit` is made, before the columns are compared. Anything else is
    `SCHEMA_MISMATCH` (`schema_mismatch` names missing columns, extra columns and every column
    that does not fit, with both types). The empty-copy probe then tries the cast types and
    catches missing and extra columns.
  - *Values* (`Fit`). Every batch is cast to the types it is written as, with `safe=True`,
    by `_Pieces` in the write and in the dry run's `count` alike. For an append those are
    the table's own types; otherwise the mapped ones. An integer reaches a decimal through
    `decimal128(38, 0)`, because pyarrow refuses int64 into `decimal128(38, 20)` even for 5.
    List views are rebuilt as plain lists first, because pyarrow 26.0.1 casts them wrongly
    (bad offsets, or `[[1]]` read back as `[[]]`), and every dictionary is decoded after its
    values are cast to their plain type (pyarrow has no `take` for a string view, and
    deltalake's writer panics on a dictionary of them). A cast pyarrow has no kernel for is
    `TYPE_NOT_IN_DELTA`. The outcomes:
    - A value the cast would change is `VALUE_DOES_NOT_FIT` (INVALID_INPUT), "a value in
      <column> (<type>) doesn't fit <table>'s <type> column; nothing was written", hint
      "Write it as a wider type (for a file, its `types` option), or replace the table with
      --mode overwrite.". The column is found by casting column by column. pyarrow's text,
      which holds the value, is never used.
    - A null in a column the table requires is `NULL_IN_REQUIRED_COLUMN` (INVALID_INPUT),
      naming the column and how many rows have none. The count covers a whole Table, but
      only "at least" for a reader, which is read a batch at a time. Hint "Fill or drop the
      rows with no <column>, or replace the table with --mode overwrite.". *(Final fix:)* So is
      a null in a field the table requires inside a struct, at any depth through structs,
      counted only where every struct on the way is there, and named by its path ("sales.t's
      s.t.x field is required"). deltalake checks no nested field itself. A struct is cast
      field by field into the table's fields, because pyarrow's cast refuses a required
      field that holds a null under a null struct, which a Parquet file puts there. Lists
      and maps are cast whole, so a null in a required list item stays `VALUE_DOES_NOT_FIT`.
      *(Final fix, part 5:)* With no table to append to (a first write, an overwrite), the
      rows' own schema says what is required, and the same check runs on it. deltalake
      stored a struct whose required field was null as a null struct, its other fields lost
      with no warning, and failed a top-level null unnamed (`TABLE_NOT_WRITTEN`). The
      message there is "the rows' own schema requires their s.x field, and 1 row has none;
      nothing was written to <table>", hint "Fill or drop the rows with no s.x, or make s.x
      nullable in the schema of the rows you write.": replacing the table would not help.
    - A timestamp's part below the microsecond is the one change made: Delta keeps no less,
      and a file (a SQL Server `datetime2(7)` export) has no other way in. It is cut and
      counted, and the warning `TIMESTAMP_TRUNCATED` names each column and how many values,
      on a first write and an append, and through `fetch_all(to=)`.

  Merge is not built (`MERGE_NOT_YET`), so append is the only path that reaches a table's
  rows with other types. A table's schema is read from its log (`pa.schema(table.schema()
  .to_arrow())`), which lists no data file.

#### Settled when it was built (Task 24b)

`files.unpack` and `files.pack`, in main (PR 7a2), from the pre-flight's G23, G24 and A8.

- **One ratio rule.** `debox_files/archives.py` (the plugin's light part) holds `RATIO = 100`,
  `SMALL = 2**20` and `expands_too_much(size, packed)`: more than `SMALL` and more than
  `RATIO` times `packed`. The workbook guard (`types/excel/package.py`) imports it; the codes
  stay each caller's (`WORKBOOK_UNSAFE`, `ARCHIVE_BOMB`).
- **`files.unpack`.** Formats by the extension: `.zip` and `archives.TARS` (`.tar`, `.tgz`,
  `.tar.gz`, `.tbz`, `.tbz2`, `.tar.bz2`, `.txz`, `.tar.xz`; a tar opened with `r:*`,
  whatever its extension says), else `NOT_AN_ARCHIVE`. `files.show` uses the same `TARS`
  and the same `archives.BROKEN` (fix round 1: show had its own lists, with `.tbz2` and
  `.txz` that unpack refused). The order:
  1. the params, then the target (`storage.path` of `to_scope`/`to_dir`: a lake is
     `LAKE_FILES_REFUSED`, a missing scope `SCOPE_NOT_FOUND`), then the source (found as
     `files.show` finds it: `LAKE_FILES_REFUSED`, `FILE_NOT_FOUND` with close names), before
     the archive is opened. One that can't be opened gives the readers' codes and hints
     (`ARCHIVE_UNREADABLE` for held open or not readable, else `ARCHIVE_CORRUPT`);
  2. the listing, one entry at a time (a tar reads a header at a time, so it stops at the
     first problem): at most `MAX_MEMBERS = 10_000` entries, folders counted
     (`ARCHIVE_TOO_MANY_MEMBERS`); the path (`ARCHIVE_UNSAFE_PATH`: a backslash, a leading
     `/`, a drive, `..`, an empty segment, or no name; a `.` segment is dropped, since `tar
     -czf x.tgz .` lists `./a.csv`); each folder through `check_folder` and the name through
     `safe_name(name) == name` (`ARCHIVE_UNSAFE_NAME`); a link, a device or a FIFO
     (`ARCHIVE_UNSAFE_MEMBER`); an encrypted zip member (`ARCHIVE_ENCRYPTED`) or one
     compressed with a method zipfile does not read (`ARCHIVE_FORMAT_UNSUPPORTED`, both
     UNSUPPORTED; `lzma` is imported only where an xz archive is opened, never when the
     plugin loads, so on a Python built without it an xz tar, found by its first bytes
     whatever its name, and a zip member compressed with lzma are
     `ARCHIVE_FORMAT_UNSUPPORTED` with what to do, final fix round); a tar member through
     `tarfile.data_filter`, after debox's own checks;
     then, for files, no two that are one file where case does not matter, keyed by
     `casefold()` on every system (`same_name_key` is the identity on Linux, and the archive
     could not be unpacked on Windows or macOS), after NFC, so `é` written as one character
     and as `e` and a combining mark collide as on macOS (APFS; final fix round), and no
     file another member needs as a
     folder (`ARCHIVE_UNSAFE_MEMBER`); then the sizes: a zip member past the ratio rule, and
     a tar's running declared total past it against the archive file's own size, is
     `ARCHIVE_BOMB` (every tar, compressed or not: a plain tar's sparse member declares
     more than the file holds too); the declared total past `max_unpack_bytes`
     `ARCHIVE_TOO_LARGE`. Folder entries are checked, then left out;
  3. an archive with no file (nothing, or folders only) stops here: the warning
     `ARCHIVE_EMPTY` "the archive holds no files; nothing was written", and success;
  4. `storage.write_files(dry_run=True)` of every member's path under `to_dir` (scope,
     level, `if_exists`: `FILE_EXISTS`, a skip; `NOT_A_FOLDER`; `LAKE_READ_ONLY` for a path
     into a lake inside the target), before anything is copied out. `FILE_EXISTS`'s hint is
     unpack's own (final fix round): "Pass --if-exists overwrite or skip, or unpack into an
     empty folder with --to-dir.", or for a folder in a member's place "A member can't
     replace a folder: move the folder out of the way, or unpack into an empty folder with
     --to-dir.", the child run kept. A dry run stops here,
     with no temp scope; so does a call whose every member is skipped. Its `actions` say
     which members to write: storage's word on each path, with `to_dir` normalized once
     after `check_folder` (`out/` and `out//` are `out`; fix round 2);
  5. every member to write copied into the call's temp scope at its path (checked by the
     listing, and again by storage where it lands), its bytes counted against its header:
     more or fewer is `ARCHIVE_SIZE_MISMATCH`; a full disk `DISK_FULL`; a path longer than
     the system allows (`core.paths.path_too_long`: Windows' long paths off, its default)
     `PATH_TOO_LONG` (RESOURCE) with `LONG_PATHS_HINT`, as storage's write gives it where the
     member lands (final fix round). Core can't tell whether long paths are on, so the dry
     run lists such a member as one it would write. The archive is
     closed before the next step, since a member may replace it (`if_exists="overwrite"`);
  6. `storage.write_files(staged=<the temp scope>)`. A failure once one is written is
     `PARTIAL` (fix round 1: storage's own, see "`storage.write_files`"): the error keeps
     its code and category, its message adds "N files before it were written", and its
     hint starts "Trash them with debox storage trash SCOPE PATH (each path in `written`),
     or keep them and run the call again with --if-exists skip". Nothing is deleted (A8).
     A failure before any write is storage's error as it is.
  The temp scope is discarded in a `finally` (`TEMP_NOT_REMOVED` warning, as `files.write`).
  Two storage child runs whatever the member count (fix round 1: it was two per member,
  4,002 for 2,000 members).
  - Every member takes the archive's level (`storage.path`'s `level`), passed as
    `classification`, with `allow_classification`; `classification_override` is the one
    storage recorded for the laxest target.
  - Report: `scope`, `path` (the archive), `to_scope`, `member_count` (files in it; fix
    round 1, as pack's), `written` and `skipped` (paths in `to_scope`), `bytes` (written),
    `classification`, `classification_override`, `dry_run`. History keeps `scope`, `path`,
    `to_scope`, `member_count`, `bytes`, `classification`, `dry_run`; storage's two child
    runs keep their counts, and their params keep `names` as a count.
  - Messages name a member as the archive lists it (`repr`, cut at 120 characters), never
    its content; a broken archive names the error's type only.
- **`files.pack`.** `PackParams(FileTarget)` adds `scope`, `dir` and `names` (positional:
  `debox files pack raw in a.csv 2026 --to-scope work`; `dir` `.` is the scope's top
  folder) and `allow_classification`. Tab completes `dir` as a scope path and every word of
  `names` (a list positional takes all the words after it) as an entry of `dir`
  (`complete="dir_entry"`: a folder without its `/`, never a path into it, never a name
  already typed). A `scope_path` field beside a typed `dir` completes under it, as each
  such name is a path under `dir`.
  - `names` are entries of `dir`: a name holding `/` or `\`, `.`, `..`, an empty one or
    none is `INVALID_PARAMS`. A pattern takes the files and folders it matches, leaving out
    dotfiles and `*.part` (a name given whole is taken whatever it is); a folder is packed
    with everything in it, each folder's entries in name order; a member named twice is
    packed once. A name that matches nothing is `FILE_NOT_FOUND` with close names; names
    that hold no file (an empty folder, links only) are `FILE_NOT_FOUND` "nothing to pack";
    a `dir` that is missing `FILE_NOT_FOUND`, and one that is a file `NOT_A_FOLDER`, whose
    hint splits it into the folder and the name.
  - Zips only: `to_name` must end in `.zip` (any case), else `ARCHIVE_FORMAT_UNSUPPORTED`
    (UNSUPPORTED). It is filled and checked as `files.write`'s (`writing.plain_name`), and
    defaults to `<dir's last folder, or the scope's last segment>.zip`, taken as it is,
    never filled (final fix round: a folder `orders_{old}` zips to `orders_{old}.zip`,
    where it failed with "to_name uses {old}" though no `to_name` was given).
  - A link, a Windows junction (which `DirEntry` calls a folder) or a special file is never
    followed: it is left out, and one `LINK_SKIPPED` warning names them (the first 10). The
    walk keeps `(st_dev, st_ino)` of each file's `os.lstat` (a `DirEntry`'s stat has no
    inode on Windows); once a file is open, `os.fstat` must match, or it was swapped (a link
    swapped in) and is left out with the same warning (fix round 1). On POSIX a file is
    opened with `O_NONBLOCK | O_NOFOLLOW` (fix round 2): a FIFO swapped in opens without
    waiting and fails the `fstat` check (which wants a regular file as well as the walk's
    `(st_dev, st_ino)`: on ext4 a FIFO made where the file was deleted takes its inode;
    fix round 3), a link swapped in does not open (`ELOOP`) and is left out the same way. Its zip entry's time and mode come from that `fstat`, never from
    the path. The walk keeps its own stack, so no tree is too deep for it. Shortcut:
    Windows has no `O_NOFOLLOW`, so there the open follows a link swapped in; the `fstat`
    check leaves it out before a byte is read (and a FIFO can't be put in a folder there).
  - Pack copies exactly the bytes it measured, the size the listing rules held it to (fix
    round 2), and opens each member with `force_zip64` from that size. A file that holds
    more or fewer by then is `FILE_CHANGED` (CONFLICT) naming it, hint "It changed while it
    was packed; pack again once nothing is writing to it.": no zip is written, and the temp
    scope goes.
  - A lake is refused: as `dir`'s scope (the sources' `LAKE_FILES_REFUSED`), and inside a
    folder named (the lakes under `dir`'s scope, from `storage.list(kind="lake", under=)`,
    by their folders' real paths).
  - The level is the strictest of `dir`'s scope's (`scope_level`) and, for each folder
    named, `storage.path`'s `level` (every scope inside it). It is passed to
    `storage.write_file` as `classification`, with `allow_classification`.
  - Order: the params; the files (listed and sized, none read), since the level decides
    the target's check; `storage.write_file(dry_run=True)`; the archive being replaced
    (`if_exists="overwrite"`, the target's path from that check) is left out of the members
    (`os.path.samefile`), so it is never packed into itself; then the members held to
    unpack's listing (fix round 1, below). A dry run stops there; a skip packs nothing. Otherwise the zip is built in the call's temp scope (deflate,
    each entry a `zipfile.ZipInfo` built from the open file's `fstat`: its name, its mode
    bits, and its date from `_stamp`, which clamps it to 1980-2107 as
    `ZipInfo.from_file(strict_timestamps=False)` would; each file copied in chunks), moved into
    place with `staged=`, and the temp scope discarded in a `finally`. A file that can't be
    read is `FILE_UNREADABLE` with the readers' hints; a full disk `DISK_FULL`.
  - Report: `scope`, `to_scope`, `path` (the zip in `to_scope`), `members` (their paths in
    the zip; none for a skip), `member_count`, `member_bytes` (their size), `bytes` and
    `sha256` (the zip's; a skip's are what is there, a dry run's none), `action`,
    `classification`, `classification_override`, `dry_run`. History keeps the scalars
    (`members` is a list, so `member_count` is there, as a read's `input_count`).
  - Whatever pack writes, unpack accepts (fix round 1). `archives.packable` runs each
    member (its name in the zip, its size) through unpack's `_Listing.add` before a file is
    read: the codes are the listing's (`ARCHIVE_UNSAFE_NAME`, `ARCHIVE_UNSAFE_PATH`,
    `ARCHIVE_UNSAFE_MEMBER`, `ARCHIVE_TOO_MANY_MEMBERS`, `ARCHIVE_TOO_LARGE`), the hints
    pack's ("Rename it, or leave it out of `names`; debox could not unpack an archive
    holding it."; split into several zips for the two limits). A file deflate shrinks by
    more than `RATIO` is `ZIP_STORED`, whatever its size, so every member and the total
    stay within the ratio rule: `packing._method` deflates the open file as zipfile does
    (`zlib.compressobj(Z_DEFAULT_COMPRESSION, DEFLATED, -15)`) and stops once the output
    so far times `RATIO` reaches the file's size, then rewinds it. Its cost, measured: 44
    MiB of CSV (3:1) packs in 3.28 s against 3.12 s, random bytes 1.23 s against 1.21 s,
    and zeros 0.28 s (read once to measure, then stored) against 0.25 s deflated.
- **Shared.** Both stage in a temp scope as `files.write` does (a `_Staging` base: create,
  discard with a warning). `writing.disk_full` and `reading.BROKEN_HINT` are shared;
  `sources.refuse_lake` is public for pack, and unpack's target refusal is it too, with its
  own reason and hint. tarfile's data filter is given `archives.filter_root()`, found when
  a tar is listed, never at import.

### db (`debox-db`)

Ported from `git show dc3289409f21:src/debox/modules/database/`.
- **Configs.** `DbConfig(FetchConfig)`. Connector configs:
  - `OracleConfig(arraysize=10_000, prefetchrows=10_001, fetch_lobs=False,
    call_timeout_ms=None, number_scale=10)`;
  - `PostgresConfig(itersize=10_000, statement_timeout_ms=None, number_scale=10)`;
  - `SqliteConfig()`.

  Precedence: class default < the profile's `connector` values < per call (`oracle={...}`,
  `postgres={...}`).

| Operation | Runs in | Tier | Plans | Was |
|---|---|---|---|---|
| `db.connector_schema(platform)` | main | S0 | none | |
| `db.probe(profile)` | runtime | S0 | profile | `connection_test`, `permissions` |
| `db.list(profile, schema=None, pattern=None)` | runtime | S0 | profile | `catalog` |
| `db.show(profile, object)` | runtime | S0 | profile | `catalog` for one object, and `ddl` as text |
| `db.fetch_*(profile, sql, binds={}, oracle={}, postgres={})` | runtime | S0 | profile; `fetch_targets` | `extract` |
| `db.download(profile, sql=None, objects=(), format="parquet", csv={}, parquet={}, +FileTarget)` | runtime | S1 | profile; `download_targets` | `extract` to a file, and `ddl` |

- **`download` formats:**
  - `parquet` or `csv` for the rows of `sql`. A query has no name of its own, so `to_name` is
    required (`orders_{date}.parquet`).
  - `sql` for the DDL of `objects`: one file per object, as the old `ddl` wrote, named
    `{object}.sql` unless `to_name` says otherwise.
- **Tiers.** The fetches are S0: they read. Their children carry their own tiers, so an
  archived tenant still refuses the child `dataset.write`. The planner checks it: on an
  archived tenant, `planner.child` and `planner.defer` refuse a call that is not S0 with
  the dispatcher's `TENANT_ARCHIVED`, while planning, so `fetch_all(to=)` never reaches a
  runtime there (the runtime's own tenant is never archived: main checked it).
- **Connections.** One connection per call, or per open cursor. The worker exits afterwards,
  so there is no pool to manage.
- **Not ported *(call)*:** the old `--reuse` extraction cache. Extracts land in the lake, which
  keeps versions.

### query (`debox-query`)

Ported from `git show dc3289409f21:src/debox/queries/`.
- **Runs in main.** It has no execution part of its own.
- **Config.** `QueriesConfig(max_text_bytes=1_000_000)`. `max_rows` and `fetch_size` are db's,
  because db does the fetching.
- **Storage.** `QueryCatalog` indexes revisions, and the SQL files live in the `query` scope
  (owner).
- **Operations:**
  - `save(name, sql, engine, description=None)`, which registers a `query` artifact;
  - `show`, `list`, `search`, `diff(name, a, b)`, `rename`;
  - `text(name, rev=None)`: hidden, child-only, for the pipeline planner. An unknown name or
    revision gives `QUERY_NOT_FOUND` (the old query module's code);
  - `fetch_*(name, profile, binds={}, rev=None)`, which replaces `run`. It reads the SQL,
    checks the declared bind names against `binds` exactly, then child-dispatches the same
    verb on db (`db.fetch_many` for `fetch_many`), which goes to a runtime. It returns db's
    result: the table, or the cursor.

### lookups (`debox-lookups`)

Ported from `git show dc3289409f21:src/debox/registry/lookups.py`. Small named reference
values.
- **Everything runs in main.** `LookupCatalog`.
- **Operations:** `set`, `get`, `list`, `remove` and `search`. Planners read values with
  `ask lookups.get(name)`.

### httpapi (`debox-httpapi`)

Ported from `git show dc3289409f21:src/debox/modules/api/`.
- **Feature.** `httpapi`, with HTTP through the standard library as on main, and pyarrow for
  the result.
- **Connector config.** `HttpConfig(timeout_s=30, retries=2, page_size=None)`.
- **Operations:**
  - `connector_schema` (main);
  - `probe(profile)` (runtime);
  - `fetch_*(profile, path, method="GET", params={}, body=None, paginate=None, format=None)`
    (runtime). It replaces `fetch`.
    - JSON is flattened to Arrow as on main, and the request templates are ported.
      `fetch_many` asks for pages as it needs them, and `fetch_one` asks for the first page
      only.
    - With `format=` (`csv`, `xlsx`, `parquet`, ...), the response is a file, and the call is
      a shortcut: `download` into the temp scope, then `files.fetch_*`. It takes the format's
      options (`csv={...}`, ...).
    - It plans the profile and `fetch_targets`. If a template refers to a lookup, it plans
      `ask lookups.get(name)`.
  - `download(profile, path, method="GET", params={}, body=None, +FileTarget)` (runtime, S1).
    `to_name` defaults to the name in `Content-Disposition`, else the URL's last segment.

### transfer (`debox-transfer`)

Ported from `git show dc3289409f21:src/debox/modules/transfer/` (http, sftp).
- **Features.** `transfer` covers the `http` platform. `transfer[sftp]` adds paramiko.
- **The `local` platform is gone *(call)*.** Outside files have one route, `storage.copy_in`,
  which reads local folders and network shares and already checks the path.
- **Connector configs** as on main (`SftpConfig`, ...).
- **Operations:**
  - `connector_schema` (main);
  - `probe(profile)` (runtime), the old `test`;
  - `list(profile, dir="", name=None)` (runtime, S0). `name` may be a pattern;
  - `download(profile, dir="", name, +FileTarget)` (runtime, S1), the old `fetch`. `name` may
    be a pattern, and `to_name` defaults to each remote file's own name;
  - `fetch_*(profile, dir="", name, format=None, ...)` (runtime, S0): the shortcut for one
    remote file, with `FileSource`'s read options.

  The remote side is named like a file in storage, with `dir` and `name`, so the two read
  alike *(call)*.

### mail (`debox-mail`)

Ported from main's transfer `owa` type (`git show
dc3289409f21:src/debox/modules/transfer/types/owa.py`).
- **Features.** `mail` covers OWA over HTTP. `mail[ews]` adds exchangelib (on-premises
  Exchange).
- **Operations:**
  - `connector_schema` (main);
  - `probe(profile)` (runtime);
  - `list(profile, folder="Inbox", since=None, query=None)` (runtime): messages, as a report;
  - `download(profile, messages=(), query=None, attachment=None, +FileTarget)` (runtime, S1):
    attachments, optionally filtered by the `attachment` name pattern. `to_name` defaults to
    the attachment's name. It was `fetch`;
  - `fetch_*(profile, messages=(), query=None, attachment=None, format=None, ...)` (runtime,
    S0): the shortcut for one attachment, with `FileSource`'s read options.

## Toolkit and kits *(owner)*

A kit is a toolkit item (`toolkit/tools/<name>/` or `toolkit/utils/<name>/`). There are 183
today: 51 connection tools and 132 utilities. The toolkit is a separate project (`debox-kit`);
its folder rules are in `toolkit/tools/README.md`. debox reaches the toolkit only through the
`toolkit.*` handlers and the Dispatcher.

### What stays

- **A kit is still a quick-fix script *(owner)*.** `uv run csvdoctor.py ...` works on any
  machine, with its `.env`, its command line and its `--json` report, as today.
- **A kit never imports debox or `debox_kit`.** Its folder keeps exactly the files the toolkit
  README lists. Everything below lives inside `<name>.py`.

### What each kit adds: an importable interface, like a module *(owner)*

```python
@dataclass(frozen=True, kw_only=True)
class Config:          # its settings: what .env holds today (secret fields marked)
    host: str = ""
    password: str = field(default="", metadata={"secret": True})

@dataclass(frozen=True, kw_only=True)
class Params:          # its inputs: what the command line takes today
    source: Path = field(metadata={"file": "input"})
    out_dir: Path = field(metadata={"file": "output_dir"})
    delimiter: str | None = None

def process(config: Config, params: Params) -> dict:
    """The work only: no .env, no argument parsing, no printing, no choosing paths."""
```

- **Only the process *(owner: "drop the instant part, keep the process")*.** `process` gets
  everything as arguments and returns the report. It never reads `.env`, parses arguments,
  prints, or picks where files go. Whoever calls it decides the paths.
- **The standalone script becomes a thin shell over it.** The shared block (edited in
  `template/`, copied by `sync_common.py`) gains `run_standalone(Config, Params, process)`:
  `.env` → `Config`, the command line → `Params`, local paths as given, then `process`, then
  the report printed as today. A kit then writes only `Config`, `Params` and `process`.
- **Files are marked, not handled.** A `Params` field marked `file: input` is a file the kit
  reads, `file: output` one it writes, and `file: output_dir` a folder it writes into.
- **The light part.** `[tool.kit]` gains nothing new beyond what the builder needs to map
  profile fields (see below). A kit imports its drivers lazily (the shared `need()`), so
  importing its script is cheap.

### How debox runs a kit *(call on the details)*

- **One operation per kit: `toolkit.<kit>`.** For example `debox toolkit csvdoctor ...`, or
  `s.toolkit.csvdoctor(...)` in a notebook. The `toolkit` plugin builds the handler from the
  kit's interface:
  - **params:** the kit's `Params` fields, checked like any debox `Params` (`INVALID_PARAMS`,
    prompts, completion). Each `file: input` field becomes a `FileSource`, and each output
    field a `FileTarget`.
  - **config:** the kit's `Config`, filled from a vault profile (`profile=`) by field name.
    `[tool.kit]` maps names that differ. Secret fields come from `vault.secret` and are never
    recorded.
  - **files:** storage resolves the inputs to read paths and gives the outputs paths in the
    call's temp scope. After the call, storage moves the outputs into place (`FileTarget`).
  - **tier:** S0 for a kit with no outputs (a check), S1 otherwise.
  - **result:** the kit's report, as an `Item`, plus the files written.
- **Where it runs.**
  - In main, when every dependency is one main has: the standard library, `requests`,
    `cryptography`, `defusedxml`, DuckDB and pyarrow.
  - Otherwise in a runtime with the feature `toolkit[<kit>]`, which installs the kit's
    dependencies and records that the runtime can run it. It is planned like any call.
- **The catalog is light *(call)*.** `toolkit.list`, completion and `debox --help` read
  `[tool.kit]` with `tomllib`. A kit's script is imported only when its operation is planned or
  called: importing 183 scripts at start-up would be slow.
- **A kit without the interface yet** is listed, but calling it fails with `KIT_NOT_READY` and
  a hint to run it standalone (`uv run`). Kits get the interface in batches, the most used
  first *(call)*. Until the checkout has the toolkit plugin, `runtimes install --kit` is
  `KIT_NOT_READY` too (see "Settled when it was built (Task 14)").
- **Pins.** Kits' dependencies are pinned like plugins' (option A): the builder adds them to
  the locked set CI tests, for example as one dependency group per kit in the workspace.

### The main notebook's kits *(owner)*

- **Main adds `requests` and `cryptography`.** `re` is part of Python already.
- **Then 76 kits need nothing more:** 61 use only the standard library, 5 use `requests`, 6 use
  `cryptography` and 4 use DuckDB. The main notebook can call them with no install:
  `s.toolkit.regextest(...)`, `s.toolkit.netpath(...)`.
- **The others** (107 of 183) run in a runtime, after
  `debox runtimes install NAME --kit fixedwidth` or automatically, as any call does.

### Special file handling is a kit *(owner)*

Internal file → internal file is native for archives (`files.unpack`, `files.pack`). Files that
need special handling go through a kit, which is called like any processor, for example:
- `csvdoctor`: repairs a broken CSV into clean UTF-8;
- `filecrypt`: decrypts a file (its passphrase from a vault profile);
- `fixedwidth`: turns a mainframe extract into CSV or Parquet, using a layout file;
- `pdftools`: takes the tables out of a PDF;
- `xmltable`, `jsonflatten`: turn XML or nested JSON into CSV;
- `splitfile`: splits a big CSV.

`debox toolkit csvdoctor landing in/orders.csv --to-scope clean` reads the input through
storage, runs the process, and storage puts the repaired file in `clean`.

### The toolkit plugin (`debox-toolkit`)

- **Catalog operations, in main:** `list`, `show`, `bundle`, `verify`, `cache` and `doctor`,
  ported from the old toolkit operations. `bundle` was `fetch` *(call: "fetch" now means
  fetch_*)*.
- **One operation per kit:** `toolkit.<kit>`, in main or in a runtime (see "How debox runs a
  kit").
- **Bundles.** `toolkit.bundle` downloads uv, Python and wheels to build zips for other
  machines. That is its purpose, not a runtime install, so it isn't routed through
  `storage.env_fetch` *(call)*.
  - Its cache (`DEBOX_KIT_CACHE`) is `cache/` in the `toolkit` module scope.
  - Zips go to `dist/` in that scope, or to a user scope through `storage.write_file`.
  - Both stay under `DEBOX_HOME`.

## Projects

A project is a storage scope of kind `project` (see "Workspaces" and "Project boundary
strength").

### The project scaffold

`storage.create --kind project` takes `ProjectConfig(python, dependencies, tasks, env, secrets,
purpose, classification)`. It writes `pyproject.toml` (with `[tool.debox]` tasks, env and
secrets), `.python-version`, `README.md`, `.gitignore`, `src/<package>/`, `inputs/`,
`outputs/`, `notebooks/` and `tests/`, then runs `git init` with one first commit. Without git
installed it fails with `NOT_INSTALLED` and a hint.

**The template *(call on the contents)*** adds, so a project can lint, format, test and use
git from day one:
- **In `pyproject.toml`:**
  - a `dev` dependency group: `ruff>=0.8,<1` and `pytest>=8,<10`;
  - `[tool.ruff]` with debox's own settings (line length 100, rules `E F I B UP SIM`);
  - `[tool.pytest.ini_options]` with `testpaths = ["tests"]`;
  - default tasks under `[tool.debox.tasks]`: `lint = "ruff check ."`,
    `format = "ruff format ."` and `test = "pytest"`. Tasks the owner passes in
    `ProjectConfig.tasks` are added next to them, and win on a clash.
- **`tests/`**, with one passing test for the package, so `test` succeeds from the start.

`uv run` installs the `dev` group the first time a task runs, from the index, as projects
always do. A project's environment never installs from the package store *(owner: strict
separation)*.

### Running tasks

`storage.run SCOPE TASK` runs a `[tool.debox.tasks]` entry in the project's environment with
its approved secrets. It records the exit code and fails with `TASK_FAILED` when the task
does. Secrets the project asks for must be approved first (`SECRET_NOT_APPROVED`).

### Storage as the Makefile

| Operation | Tier | What it does |
|---|---|---|
| `storage.lint SCOPE [ARGS...]` | S0 | runs the project's `lint` task |
| `storage.format SCOPE [--check]` | S1 | runs the `format` task; `--check` only reports (passes `--check` to the task) |
| `storage.test SCOPE [ARGS...]` | S0 | runs the `test` task, extra arguments passed on (`-k name`) |
| `storage.git SCOPE ARGS...` | S1 | runs git in the project's folder: `status`, `diff`, `log`, `add`, `commit`, `switch`, ... |
| `storage.project_update SCOPE [--dry-run]` | S1 | adds the template's missing parts to an existing project |

- **They are `storage.run` with a fixed task name.** They use the project's clean environment
  and its approved secrets, record the exit code, and fail with `TASK_FAILED` like
  `storage.run`.
- **A missing task** (a project made before the template) fails with `TASK_NOT_FOUND`. The
  hint shows the line to add, and names `debox storage project_update SCOPE`.
- **Every one of them refuses a scope that is not a project** (`NOT_A_PROJECT`), a runtime
  included.
- **`storage.git`** runs the git on the machine, with debox's safe settings: the repository's
  hooks and fsmonitor stay off, so a copied-in project can't make debox run a command hidden
  in `.git/config` *(call)*.
  - The first argument must be a git command, not an option, so a call can't switch hooks
    back on with `-c`.
  - `push` and `pull` use the owner's own git setup (credential helper, SSH keys). debox
    stores no git credentials.
  - Without git installed, it fails with `NOT_INSTALLED` and a hint, as project creation does.
- **`storage.project_update`** adds only what is missing: the `dev` group, the ruff and pytest
  settings, the default tasks and `tests/`. It never changes a line the project already has,
  and `--dry-run` lists what it would add. It commits nothing; the owner reviews the change
  with `storage.git SCOPE diff`.

### Project QoL

- Scope names complete in the shell, `@last` works, and `--json` everywhere.
- In a terminal, `debox storage run SCOPE` with no task asks which task to run, and lists the
  default ones.
- `debox doctor` reports projects whose template is missing parts, with the `project_update`
  command.

## Pipeline (`debox-pipeline`)

### What a pipeline is

- **Its job: helping with data *(owner)*.** A pipeline chains processors (module operations
  and kits) in a saved, reviewable document, and shapes the data between steps. It reaches
  sources and files only through those processors.
- **A catalog of DAGs, run by hand *(owner)*.** A pipeline is a DAG of steps (handles give
  fan-in, fan-out and joins). Saved pipelines are kept in the catalog and run when the owner
  runs them: `debox pipeline run NAME`, or `p.run()` in a notebook. There is no scheduler.
- **Two faces of one library.** Direct functions in `debox.pipeline`: each takes an Arrow
  table, or several for `join`/`union`, and returns an Arrow table; check functions return
  findings instead. Saved pipelines are built from the same steps.
- **Three ways to build one pipeline**, all saving the same document:
  ```python
  Pipeline("orders_daily", [source(...), trim(), map({...}), write("sales.orders")])  # list
  Pipeline("orders_daily").source(...).trim().map({...}).write("sales.orders")        # chain
  o = p.source(...); c = p.source(...); p.write(p.join(o, c, on="ID"), "x.y")          # handles
  ```
  In the list and chain forms each step takes the previous step's output. Handles allow
  fan-in, fan-out and joins.
- **`p.dry_run(rows=None)`** reads at most `rows` from each source (by default
  `PipelineConfig.dry_run_rows`, 1000) and runs every step. It computes variables and
  evaluates checks and contracts, and writes nothing. For each step it reports the row count,
  output columns and types, 5 sample rows, timing, and check or contract findings. It works on
  a draft too: a pipeline with unsaved changes is passed as `document` (see "Running a
  pipeline: `pipeline.run`").
- **`p.save()`** stores the pipeline in the catalog as an immutable revision.
  `pipeline.load(name, rev=None)` returns it. `p.run(**vars)` executes it; a draft is refused
  with the hint `p.save()`. The CLI is `debox pipeline run NAME [--var k=v] [--dry-run
  [--rows N]]`. `pipeline.list()` and `pipeline.show(name)` list and show pipelines; `show`
  renders the step graph as text.
- **A saved pipeline is self-contained.** It reruns from any notebook or the CLI with only
  debox, the lakes it names, the vault profiles it names and the saved queries it names, at
  the revisions it pinned (see "The pipeline document").

### Locality (decided by the owner)

**A pipeline is strictly local.** Only the source steps (`source`, `api`) reach a database or
other external system, to bring data in, through their processors. Every other step runs in
the pipeline's own process, in DuckDB or Python, and nothing else leaves the machine.
- **Slices and variables live only inside the pipeline**, in DuckDB and Python. They never
  reach a source query.
- **A source's binds are saved constants or `p.run(...)` overrides**, scalars bound by the
  driver, never slices.
- **Narrowing a pull** uses a scalar bind (`updated_at > :since`), and the pipeline filters
  further locally.

### Approaches considered (what a saved pipeline is)

1. **A declarative document: JSON steps with safe expressions.** *Chosen by the owner*,
   provided the function coverage is wide. It is truly self-contained, diffable and safe to
   load, and a dry run can show every step.
2. **Saved Python (pickles or generated modules).** *Rejected:* it breaks when libraries
   change, can run anything when loaded, and silently captures notebook state.
3. **Declarative plus a `python` step naming a function in a project package.** *Deferred:* a
   possible later addition if the `sql` step proves too narrow. It ties a pipeline to one
   project's environment.

### The pipeline document

- JSON with `{"schema_version": 1, "name", "description", "vars": {...}, "steps": [{"id",
  "op", "inputs": [ids], "args": {...}}]}`. Step ids are generated (`s1`, `s2`, ...) unless
  the user names them. It may name the runtime it runs in (see "Each pipeline's own
  runtime").
- The document is validated when saved and when loaded. It must be acyclic, every input must
  exist, every op must be known, and every expression must compile.
- **The catalog.** Revision files are `<name>.<rev12>.json` in the `pipeline` scope, written
  with exclusive create and never changed, where the revision is the sha256 of the canonical
  JSON. `PipelineCatalog` indexes documents, revisions and the run index. Renaming, archiving
  and superseding a pipeline go through the artifact registry, as for every other kind.
- **Source queries.** A `source` step with inline SQL stores the SQL text and its sha256, plus
  the vault profile name, never credentials.
- **Saved queries are pinned *(owner)*.** When a pipeline is saved, each saved query it names
  is pinned to its current revision: `pipeline.save` reads the revision with a child call to
  `query.show(name)` and stores the name and the revision in the step (`saved_query`, `rev`).
  At plan time the SQL comes from `ask query.text(name, rev=<pinned rev>)` and goes into the
  child's params. So a changed query never changes a rerun; saving the pipeline again pins
  the new revision.
  - **A pinned revision that is gone** (the query was renamed or removed) fails the plan with
    `QUERY_NOT_FOUND`, new to this design (the old query module's code, which `query.text`
    gives). The hint names the pipeline, the step and the revision, and says to save the
    pipeline again to pin the current one.
  - **A draft is not pinned yet,** so its dry run reads each saved query's current revision.

### Expressions

- The old DSL (`src/debox/mapping/dsl.py` in the old code) is ported to `debox.core.dsl` in
  Phase 6, where the `expect` rule (`debox.core.rules`) first uses it, and the pipeline
  imports it from there *(owner)*. It keeps its approach: expressions are parsed with `ast`,
  only allowed nodes and functions pass, and the output is DuckDB SQL. Nothing is ever
  `eval`'d.
- In Phase 9 its functions grow from 10 to a wide allow-list covering:
  - **strings:** trim, upper, lower, pad, replace, regexp extract and replace, split, concat,
    length, and slice (`slice(col, start, end)`, also on lists);
  - **numbers:** round, floor, ceil, abs, safe divide, power, sqrt, log, exp;
  - **dates:** parse, format, truncate, add, diff, extract;
  - **conditions:** `case`/`when`, `coalesce`, `nullif`, `in`, `between`;
  - **hashing:** md5, sha256;
  - **JSON:** `json_get`, `to_json`, `parse_json`;
  - **lists:** contains, length, distinct, slice.
- **Variables** are referenced as `:name`. Scalars are bound as DuckDB parameters. Lists and
  slice tables are Parquet files used as subqueries (see "Execution"). Values are never pasted
  into SQL. The dry run shows each variable's value, with lists truncated to 20 items and a
  count.

### Step catalogue

Every step is also a direct function.

| Group | Steps |
|---|---|
| Sources | `source(profile, query \| saved_query, binds)` (through `db.fetch_all`), `api(profile, ...)` (through `httpapi.fetch_all`), `file(scope, path, format)` (through `files.fetch_all`), `lake(table, version=None)` (through `dataset.fetch_all`) |
| Columns | `select`, `drop`, `rename`, `map`/`add` (expressions), `cast`, `reorder` |
| Cleaning | `trim` (all text or named columns), `blank_to_null`, `fill_null`, `standardize_case`, `dedupe(keys, keep="first"\|"last", order_by)`, `drop_empty_rows` |
| Rows | `filter(expr)`, `sort`, `limit`, `top_n(n, by, per=keys)`, `sample` |
| Combining | `join(left, right, on, how=inner\|left\|full\|anti\|semi)`, `union(by_name=True)`, `lookup(column, table or inline mapping, on_missing=error\|null)` |
| Shape | `group_by(keys).agg(...)` with `rollup=True` / `cube=True` / `grouping_sets=[...]` and a `level` column, `pivot`, `unpivot`, `explode(list column)` |
| Analytics | `window` with `row_number`, `rank`, `dense_rank`, `lag`/`lead`, `first`/`last`, cumulative `sum`/`count`/`min`/`max`/`product`, moving average; `ratio_to_total(col, per)`; `pct_change(col, order_by, per)`; geometric mean (`geomean`), compound growth (`cagr`) |
| JSON | `json_flatten(col, prefix)`, `json_explode(col, path)` |
| XML | `xml_get(col, path)`, `xml_explode(col, path, fields)`: parsed in Python with `defusedxml`; paths are an XPath subset (element steps, `//`, `@attr`, `text()`) |
| Escape hatch | `sql("select ... from input")`; inputs are visible as views by step id; only one `SELECT` statement is allowed, using the old statement-type check (`debox.core.sql`) |
| Checks | the ten rules (see "Quality rules"), each `level="error"\|"warn"` (an error stops the run); they are compiled by `debox.core.rules` and run on the step's Parquet with the run's DuckDB, inside the pipeline's runtime, with no dataset call |
| Slices and variables | `slice(name, from_=step or table, where=expr, columns=[...], offset=, length=, distinct=True)`: an operation that cuts rows and columns out of its input and **stores the result under `name`, not in the step chain**. One column gives a variable: a distinct list (the usual case, for example the customer ids touched today) or a scalar. Later steps use it as `filter("id IN :ids")`, or `:ids` in a `sql` step. A list compiles to a subquery over its Parquet file, and a scalar to a bound parameter. Several columns give a temporary table, visible by `name` to later `sql`, `join` and `lookup` steps for the rest of the run. `var(name, value)` sets a constant. Any variable can be overridden with `p.run(name=value)` |
| Writes | `write(table, mode=append\|overwrite\|merge, keys=...)` through `dataset.write`; `merge` is a Delta upsert by keys |

### Execution

- A run plans the steps in topological order. DuckDB-only stretches are compiled into SQL over
  views of their inputs and run in one sandboxed in-memory DuckDB per run. Sources, XML steps
  and writes run as their own operations through the Dispatcher (sources and writes as the
  planned children of the run, in the pipeline's runtime).
- **Nothing is held in memory between steps (decided by the owner).** Every step's output
  (tables, slices, list variables) is written to a Parquet file in the run's folder,
  `runs/<run_id>/<step-id>.parquet` in the `pipeline` scope. Memory holds only references:
  path, schema, row count and classification.
  - **DuckDB steps** read their inputs with `read_parquet` and write with `COPY ... TO`, so
    DuckDB streams and spills to its `temp_directory` instead of loading everything. The run
    folder is added to the sandbox's allowed directories.
  - **Python steps** (XML) read and write in record batches, through a pyarrow dataset scanner
    and a Parquet writer, never a whole table.
  - **Sources** write their Parquet as they stream.
  - **Writes** read the step's Parquet into `dataset.write`, as a dataset or stream rather
    than one Arrow table.
  - **List variables are Parquet files too.** They are used as a subquery, not a bound
    parameter: `customer_id IN :ids` compiles to `IN (SELECT v FROM read_parquet(<file>))`.
    Only scalars (constants, `p.run` overrides, one-value slices) are bound as parameters.
  - **The run folder** is deleted after a successful run. After a failure it is kept for
    inspection, and the report names the run id. The runner holds a lock file in it while the
    run lasts.
  - **Old run folders are pruned by `pipeline.record_run`** in main *(call: the runtime may
    write only its own run folder, and planning may only read, so the deferred bookkeeping
    write is the one place that can prune)*. Every real run asks for `record_run` once as it
    ends, failed or not, so a run that fails early still records itself and prunes. It
    writes the run index, then deletes failed run folders older than `keep_failed_days` (7),
    skipping any whose lock is held. A run whose worker never starts or crashes sends no
    effects; the next recorded run prunes its folder once it is old enough.
  - **A dry run's folder** is in the call's temp scope, because a dry run is planned without
    write access to the `pipeline` scope. It is deleted when the dry run ends, and goes with
    the temp scope in any case. A dry run defers nothing, so it records no run and prunes
    nothing.
  - **Direct functions** (`pipeline.trim(table)`) still take and return Arrow tables, because
    the caller passed one in.
- A run report lists each step's row count, timing and findings, plus each write's table and
  new Delta version. It is recorded in run history like any operation. Dry runs are labelled
  `dry_run` and never counted as real runs.
- **Writes in a run are not atomic across tables.** A failure stops later steps, and the report
  says which writes committed. *Call: Delta has no multi-table transaction; the report is
  honest instead.*

### Classification, sources and limits *(calls, from the builder check)*

- **The strictest classification travels with the data.** Every step's output carries the
  strictest classification of its inputs, including DuckDB, XML, join, union and slice steps.
  `dataset.write` then refuses a write into a lake below that level. A saved pipeline cannot
  store `allow_classification`: overriding it needs `p.run(allow_classification=...)` each
  time, so a saved document never loosens a guard on its own.
- **File sources are a storage scope plus a relative path** (`file(scope="inputs",
  path="2026/rates.csv")`), resolved and checked when the step runs. They never depend on the
  working directory.
- **A truncated source fails the run** (`SOURCE_TRUNCATED`) unless that step sets `max_rows`
  itself. Otherwise an overwrite or merge could silently commit partial data. The dry run's
  own sampling cap is exempt.

### Running a pipeline: `pipeline.run`

`pipeline.run(name=None, rev=None, vars={}, dry_run=False, document=None, rows=None)` is a
runtime operation *(owner)*.
- **It takes exactly one of `name` and `document`.** `name` (with `rev`) runs a saved
  revision. `document` is an unsaved draft, allowed only with `dry_run=True`; without it the
  call is refused with `INVALID_PARAMS` and the hint to save the pipeline first (`p.save()`).
- **`rows`** caps the rows read from each source in this dry run, and defaults to
  `PipelineConfig.dry_run_rows`. It too is refused without `dry_run=True`.
- **A dry run stays S1** *(owner)*: it is a flag on `pipeline.run`, not an operation of its
  own, so an archived tenant refuses it like any run.

Its `plan()` walks the document (the saved revision's, or the draft), which names everything:

| Step | Plans |
|---|---|
| `source(profile, query \| saved_query, binds)` | profile; `child db.fetch_all`. A saved query's SQL comes from `ask query.text(name, rev=<pinned rev>)` and goes into the child's params. |
| `api(...)` source | profile; `child httpapi.fetch_all` |
| `file(scope, path, format)` | `child files.fetch_all` |
| lake read | `child dataset.fetch_all` |
| `check(rules)` | no child: the rules, compiled by `debox.core.rules`, run on the step's Parquet with the run's DuckDB, in the runtime |
| `write(table, mode)` | `child dataset.write`, without a write answer when `dry_run` |
| run folder | `ask storage.path(pipeline, runs/<run_id>, write=not dry_run)` as pipeline; a dry run puts its step files in the call's temp scope instead |
| lookups in expressions | `ask lookups.get` |
| bookkeeping | `defer pipeline.record_run(...)`, `defer artifacts.link(type=produced_by, ...)` |

- **Every read and write goes through the `dataset.*` and `storage.*` gates,** as the planned
  children, answers and deferred writes above.
- **Its own runtime, one ticket *(owner)*.** The whole pipeline runs in one runtime with one
  ticket. Anything the document doesn't name is `NOT_GRANTED`: a pipeline can't reach a
  profile, table or file that isn't in its document.
- **A dry run writes nothing by construction:** it is planned without write answers or
  deferred writes.

### Each pipeline's own runtime *(owner)*

Each pipeline has its own runtime, named `pipeline-<name>`.
- **What it holds:** exactly the features its saved document needs. The planner knows them,
  because the document names every source, profile and step.
- **Why its own:** a change to `default`, or to another pipeline, never changes what a
  pipeline runs with. A pipeline keeps the libraries it was built with until its document
  changes, so a rerun next month uses what the last run used *(call on the reasons)*.
- **When it is built:** on the first run, or ahead of time with `debox pipeline prepare NAME`
  *(call)*, so the first run doesn't wait for the install. A dry run uses the same runtime, so
  it tests what the real run will use.
- **When it changes:** a new revision that needs other features updates it before the next
  run (`env_add` / `env_remove`), waiting for running calls as any change does. A revision
  that needs the same features leaves it alone.
- **Nothing else uses it.** Selection skips pipeline runtimes, and a pipeline never uses
  `default`. Two runs of the same pipeline may share it at the same time.
- **Its features must install together.** There is no `auto-*` fallback, because one pipeline
  is one ticket in one runtime. With pins from the lock, a clash is known in advance (two
  features declared in `[tool.uv] conflicts`), so `pipeline.save` refuses it with
  `ENV_CONFLICT`, naming the features, before anything runs.
- **The document may name another runtime instead** (`runtime = "erp-legacy"`, one made by
  hand), as long as it has every feature the plan needs *(call)*.
- **Expiry and cleanup.** An expired pipeline runtime is rebuilt before the next run, as
  `default` is, because nothing else may run the pipeline. `runtimes gc` removes the runtime
  of a pipeline that no longer exists (an archived pipeline keeps its runtime).
- **Cost.** One environment per pipeline. uv links files from its cache, so each one costs
  little disk, but the first build of each takes time.

### Direct pipeline functions *(owner)*

Direct functions (`pipeline.trim(table)`, `pipeline.map(table, {...})` and the like) run in the
main notebook. They only shape data the notebook already holds, with DuckDB, pyarrow and
defusedxml, all in main (defusedxml is pure Python). No process starts per call. Their DuckDB
code lives in the plugin's `types/`, imported lazily. Saved pipelines still run in their own
runtime.

### Config, operations and artifacts

- **Feature.** `pipeline`: pyarrow, duckdb, and defusedxml for the XML steps.
- **Config.** `PipelineConfig(dry_run_rows=1000, keep_failed_days=7)`.
- **Storage.** `PipelineCatalog` holds documents, revisions and the run index. The `pipeline`
  scope holds documents and the `runs/<run_id>/` folders.
- **Artifacts.** Pipelines are artifacts, and runs link to them with `produced_by`.
- **In main:**
  - `save`, which validates the document and its DSL expressions (plain Python) and pins the
    saved queries it names (see "The pipeline document");
  - `load`, `list`, `show` (the step graph as text) and `diff`;
  - `prepare(name, rev=None, dry_run=False)` (S1): builds or updates the pipeline's own
    runtime for that revision, through `runtimes` (and so through storage), so the first run
    doesn't wait for an install. `dry_run` lists what it would install;
  - `record_run`: hidden, the deferred target that writes the run index and prunes old failed
    run folders (see "Execution");
  - the direct functions.
- **In a runtime:** `run`, a saved revision or, in a dry run, a draft.

## Backup (`debox-backup`)

- **Everything runs in main.**
- **Config.** `BackupConfig(dir="~/.debox-backups", keep_last=10)`.
- **Operations:** `create(dry_run=False)`, `list`, `restore(name, dry_run=False)`, and
  `prune`, which keeps `keep_last`.
- **What a backup holds.** One tenant folder:
  - catalogs are copied with SQLite's backup API, which is safe while they are open;
  - keyring entries are exported encrypted through `vault.export` (child); restore copies
    the catalogs back, then puts each secret back under its profile's id (see "Settled when
    it was built (Task 17b)", the restore path);
  - runtime scopes, the package store, temp scopes and `temp/` are skipped. They are
    rebuildable or throwaway, and each `runtime.toml` is kept *(call)*.
- The old backup operations are the reference for the rest
  (`git show dc3289409f21:<path>`).

## Quality of life

Every operation meets the QoL baseline of `AGENTS.md`: errors say how to fix them (`hint`,
close-name suggestions), optional things have defaults, missing params are prompted for in a
terminal, `--json` everywhere, shell completion, `@last` / `@last-run`, notebook niceties
(`_repr_html_`, `to_arrow()`, real signatures), `dry_run=True` for multi-item changes, and
`debox doctor`. Reviews flag missing QoL as a finding. Where this design spells it out:
- runtimes: progress lines, completion, `@last`, `explain`, and fix lines quoted to paste
  into the usual shells ("Choosing a runtime", "Settled when it was built (Task 15a)",
  "(Task 16a)", "(Task 16b)");
- data: the cursor prompt in the CLI, the `to_name` prompt and the big-copy prompt ("The
  fetch verbs work like a DB-API cursor", "Writing files (`FileTarget`)", "Files from outside
  debox");
- projects: "Project QoL".

## Doctor

`debox doctor` runs the doctors and lists each finding with the command that fixes it. It
exits 5 when it finds anything.
- **`storage.doctor`:** temp scopes that could not be removed, each with the fix for its
  problem (see "Temp scopes"), and lakes whose `lake.toml` is missing or out of step with the
  scope (`LAKE_TOML_DRIFT`; `storage mark SCOPE --alias ALIAS` rewrites it).
- **`runtimes.doctor`:** each runtime's first problem (half-removed, expired, unused, broken,
  stale, unpinned packages) and the store's size (see "Settled when it was built (Task 16b)").
- **Projects** whose template is missing parts, with the `project_update` command.

Modules that keep records also have their own doctor operation: `artifacts.doctor` (broken
links, and missing registrations, which it re-registers), `dataset.doctor` (a lake folder's
entries, catalog and artifact drift, `CONTRACT_ORPHAN`) and `toolkit.doctor`. `debox doctor`
runs each with no params, so every doctor it runs stays in main and offline: `dataset.doctor`
opens a Delta table only with `deep=True`, in a runtime (see "Settled when it was built (Task
21b)").

## Tests

- **Layout.** `tests/unit/<module>/` mirrors `src/debox/<module>/`, and `tests/unit/core/`
  covers the core packages. Integration tests live in `tests/integration/`, marked
  `integration` plus the engine marker. A plugin's tests live in `plugins/<name>/tests/`. The
  end-to-end tests live in `tests/e2e/`, marked `e2e`.
- **Unit tests need no network, no database and no driver:** they inject fake adapters or fake
  drivers and use a temporary `DEBOX_HOME` (the root `conftest.py` gives every test one).
- **Plugins.** A plugin's unit tests run in-process through an **inline executor**: the same
  planner, ticket, stand-ins and effects, with no process and no uv *(call)*. Tests exercise
  the ticket path, and still use fake drivers, no network and a temporary `DEBOX_HOME`. The
  inline executor names no runtime in a report (see "Settled when it was built (Task 15b)").
- **One end-to-end test** builds a real runtime with uv, offline, from a test plugin with no
  outside dependencies. It runs a call, and checks the result, the run history, the effects
  and that no `DEBOX_*` variable reached the worker. It runs in CI (see "Settled when it was
  built (Task 16b)").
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
- **Projects.**
  - A new project's `lint`, `format --check` and `test` pass straight away (an integration
    test that needs uv and the index, marked as such). Unit tests check the generated files.
  - `project_update` adds what is missing, keeps everything that is there, and writes nothing
    with `--dry-run`.
  - `storage.git` refuses an option as the first argument, and runs with hooks off.
  - Every Makefile operation refuses a scope that is not a project (`NOT_A_PROJECT`), a
    runtime included.
- **`scripts/affected_tests.py`** reads `git diff --name-only <base>`:
  - a file in `src/debox/<module>/` or `tests/unit/<module>/` selects that module's test
    folder;
  - `plugins/<name>/...` selects `plugins/<name>/tests`;
  - a file in `core`, `runtime` or `contracts` selects every unit test and every plugin's
    tests;
  - a `runtimes` or `storage` change also selects the end-to-end test;
  - docs only selects none.
- **`scripts/architecture.py`** also walks `plugins/*/src/` and checks the plugin rules (see
  "Import boundary").
- **CI runs the full suite on every PR**, the end-to-end job included. Locally, run only the
  affected tests (`-m "not integration and not e2e"`); `pytest -m e2e` runs on its own.

## Build order

The plan in `docs/superpowers/plans/` holds the tasks. Phases 1–3 went through
`rewrite/foundation`; from Phase 4 on, each phase is PRs into `main`.

1. **Core** *(built)*: catalog, config, params, tenant, ids, runtime (typed params, child
   dispatch, archived refusal), contracts, tenant catalog and commands, sessions, CLI and
   facade generation, `affected_tests.py`, and the import-boundary test.
2. **Storage and workspaces** *(built)*: scopes, module scopes, owner checks, lakes, projects
   with secret approval, file and Parquet writes, trash, and both Jupyter launchers.
3. **Runs and artifacts** *(built)*.
4. **Runtimes** *(built)*: the workspace and plugin layout (the uv workspace, the `plugins/`
   template, a test plugin, the architecture checker and `affected_tests.py` for plugins, CI,
   the plugin authoring README); the core (`runs_in`, the `plan()` hook and the planner, the
   `Ticket` and `RuntimeResult` contracts, the `Executor` protocol in the Dispatcher, the inline
   executor, and the shared `FetchHandler`, `FileSource`, `FileTarget`, the format options,
   `FetchConfig` and the planner helpers); the worker (stdin and stdout, the stand-ins,
   buffered runs, Arrow IPC values and cursors); storage (the `runtime`, `store` and `temp`
   kinds, the environment operations, the session sweep and the separation from projects);
   and the `runtimes` module (catalog, selection, auto install and create, runtimes made by
   hand, expiry, effects, run recording, operations and QoL, and the end-to-end test).
   `toolkit[<kit>]` features work once the toolkit phase gives kits their interface, and
   pipeline runtimes once the pipeline phase builds `pipeline.run` and `pipeline.prepare`.
5. **Vault:** profiles, keyring per tenant, connector configs, environments.
6. **Dataset plugin:** lake tables, SQL, quality rules, profile, reconcile, notes and
   contracts, plus `debox.core.sql`, `debox.core.dsl` and `debox.core.rules`, which the
   pipeline reuses.
7. **Files and fetchers:** files, db, query, lookups, httpapi, transfer, mail.
8. **Toolkit, kits, projects and backup.**
9. **Pipeline:** a catalog of DAGs run by hand, each in its own runtime.
10. **Finish:** README and docs, measurements, and the full review loop.

From Phase 5 on, every module beyond the managing ones is built as a plugin, and each kit's
interface is built, to the shape of "Plugins and processors" and "Toolkit and kits".

## Decided by the owner

The owner's decisions are marked *(owner)* where they apply. These three were recorded as
standalone decisions:
- **Pins: A, the repository's `uv.lock`** (see "Pins"). The alternative, a fresh resolution
  from the index for each runtime, was turned down: its combinations are untested, and clashes
  would show up only at install time.
- **Direct pipeline functions run in the main notebook.** For example `pipeline.trim(table)` or
  `pipeline.map(table, {...})`. They only shape data the notebook already holds, and they need
  only DuckDB, pyarrow and defusedxml, so main adds defusedxml (pure Python). No process start
  per call. Saved pipelines still run in their own runtime.
- **Outside files: copy by default, move only when asked, no links** (see "Files from outside
  debox").

## Left to the builder

- Exact `Params` field names beyond those named here. For ported operations, follow the old
  code.
- Error codes beyond those named here, and which old error codes are kept. New ones follow the
  `AGENTS.md` rules.
- The CLI help layout, and the pipeline's CLI flag spelling.
- Whether facades are generated or thin hand-written wrappers, checked against `Params` by a
  test.
- How much of each module's earlier code and tests is reused as a starting point.
- Which operations of each plugin run in main, following the rule under "What runs where".
- Whether a warm worker pool is worth it: measure start-up time first (a cold `db.fetch_all`
  with pyarrow and the driver imported, and a `files.fetch_all` of a small CSV) and keep the
  numbers.
- How `dataset.fetch_*(sql=...)` builds its views over many lakes: as on main.
- File formats and format options beyond those named.
- How a kit with several input or output fields names them as debox params, and how
  `[tool.kit]` maps profile fields to `Config` fields.
- The order in which kits get the interface (the most used first).
- The pipeline's exact allow-list spelling, as long as it covers the groups in "Expressions";
  the report layout; how DuckDB stretches are fused; and whether `Pipeline` steps and direct
  functions share one implementation (they should).
- The project template's exact sample test and its file name, and the version bounds of ruff
  and pytest at build time (lower bound and a cap on the next major, as every dependency).

Decided during the build (these were left to the builder, and are now settled):
- **Whether to rename `StorageConfig.max_unpack_bytes`:** it is `max_copy_bytes` (see
  "Settled when it was built (Task 22)").
- **The framing on stdin and stdout:** see "The worker: running one ticket", "The channel".
- **How wheels are named and grouped in the store:** see "Runtime scopes and the package
  store" (the wheels keep their own file names; `store.toml` records each one).
- **The lock that keeps a runtime from changing during a call:** see "Settled when it was
  built (Task 15a)": a gate and one use file per holder, built from exclusive OS locks.
