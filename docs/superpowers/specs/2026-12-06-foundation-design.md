# debox foundation: tenants, storage, catalogs and single gates

Status: approved, 2026-12-06; phases 1–3 built. This is a greenfield build: nothing is deployed and there is no existing state to keep. Decisions marked *(owner)* were made by the owner, and those marked *(call)* were made without them.

> **Changed from Phase 4 on (2026-12-07).** Three approved specs change this design:
> - `2026-12-06-runtimes-design.md`: main stays light, and driver-bound calls run in managed
>   runtimes through single-use tickets.
> - `2026-12-06-plugins-design.md`: every module beyond the managing ones is a plugin in
>   `plugins/`, data moves with one set of verbs (`fetch_*`, `download`), and toolkit kits get
>   an importable interface.
> - `2026-12-07-projects-design.md`: projects get a ready template, and storage runs their
>   tasks like a Makefile.
>
> Where they disagree with this document, they win. The plan is
> `docs/superpowers/plans/2026-12-07-runtimes-and-plugins.md`.

It is Phase 01 of the end goal, the owner's "Data Engineering Workbench — Tenant-First UI Screen Inventory": tenant isolation, workspace context, storage contracts, artifact registry and relationship model, plus the data path and pipeline built on them. It covers the backend only.

## Intent

debox is a personal, local-first engineering workbench. Each employer, and personal work, is a separate tenant. Inside each tenant live work, knowledge, tools, data and execution. Everything is built on **two foundations, storage and catalog**, with **clear separation of concerns and one gate per action**. That way every domain, today's and later ones (tasks, notes, documents, dictionaries, tools), is built the same way, and the workbench UI can sit on stable typed contracts.

## Goals
1. **Two foundations *(owner)*.**
   - **Storage** manages scopes, which are plain folders.
   - **Catalog** is an abstract SQLite-backed base class. Every module that keeps records extends it with **its own database file**.
2. **One owner per kind of thing, one gate per action, no bypass *(owner)*.**
   - A module's catalog and its scope are changed only by that module's operations.
   - Others go through its operations via the Dispatcher, including as a **child operation** from inside a handler.
   - **Only the dataset module writes lake (Delta) tables.**
   - **Fetchers only fetch:** they return Arrow tables or batches. Their `to=` option child-dispatches the dataset write *(owner, as convenience)*. *(Now the `fetch_*` and `download` verbs of the plugins spec.)*
   - Writing Parquet into a folder is a storage operation. *(Changed: it is `files.write`, because storage only manages files and folders; see the plugins spec.)*
3. **Typed configuration everywhere *(owner)*.**
   - Every module and every connector engine has a frozen config dataclass, for example `OracleConfig(arraysize, prefetchrows, ...)` and `QueriesConfig(batch_size, ...)`.
   - Every operation takes **keyword-only typed params** declared as a `Params` dataclass.
   - Layering is class defaults < values saved on a vault profile (connector configs) < per call. Module configs can be passed when a session opens.
   - **No settings file** *(owner)*.
4. **Tenants, physically separate *(owner)*.** Each tenant has its own folder with its own catalogs, vault and files. A small global catalog lists the tenants.
5. **Workspaces *(owner)*.**
   - **Main**, one per tenant, runs debox with full access, and its Jupyter has `debox`.
   - **Project** workspaces are managed storage folders with their own environment and Jupyter, and **no debox access**.
   - Main reaches a project only through storage, never the reverse.
   - **Runtimes** *(added 2026-12-07)* are a third kind: managed environments for execution only, changed only through `runtimes` commands, and kept strictly apart from projects (runtimes spec).
6. **Environments *(owner)*** (`dev`, `prod`, ...) affect **execution only**: which vault profiles resolve. Every other catalog is the same in every environment.
7. **Artifact registry *(owner)*.**
   - Every named thing is an artifact, with a stable id, type, common metadata and typed links.
   - **Runs are link targets, not artifacts.**
   - The registry is the single gate for identity, common metadata and links. Modules keep their domain data.
8. **The single-gate rule is enforced by CI:** an import-boundary test fails the build when a module imports another module.
9. **Tests are laid out per module**, so a change runs only the tests it can affect *(owner)*. The full suite runs in CI.

## Non-goals
- **The VS Code extension, screens, cross-tenant UI views and scheduling.** The contracts must support them, but they are not built now.
- **The later domains** (tasks, notes, documents, dictionaries, tool catalog).
- **Multi-user RBAC, billing and organisations.** debox is single-user and local-first.

## Anti-goals
- **A second route to anything:** a module writing another module's catalog or folder, importing another module's code, or a fetcher writing a lake.
- **A tenant leak:** any path, connection, credential or row of tenant A reachable from a session of tenant B.
- **A project workspace that is handed debox, `DEBOX_*` variables, or any secret not approved for it.**
- **Untyped params, or configuration read from ad-hoc places.**
- **Credentials, connection strings or bound values in results, messages, run history or logs.**

## Approaches (how to build it)
1. **Grow it one merged piece at a time on `main`.** This is slow, and each step must keep the whole tool working.
2. **A new core beside an old one.** Not applicable to a greenfield build.
3. **Build it on its own branch, `rewrite/foundation`** *(owner's choice)*. Phases land as PRs into that branch, where CI runs, and one final PR merges it into `main`. Code and tests are written to this design from the start. *(Update: the branch merged into `main` after phase 3, #116, because nothing depended on the old code. From phase 4 on, each phase branches from `main` and merges back into it through a PR.)*

## Design

### Layout
```
DEBOX_HOME/
  tenants.sqlite                 # TenantCatalog: name, display_name, status (active|archived), created_at, archived_at
  tenants/<tenant>/
    catalogs/<module>.sqlite     # one per record-keeping module: storage, artifacts, runs, vault, queries, dataset, pipelines, lookups, ...
    files/                       # storage root: user scopes and module scopes
    temp/                        # the tenant's scratch; TEMP/TMP/TMPDIR point here for its sessions
```
- Tenant names match `^[a-z0-9][a-z0-9_-]{0,99}$`.
- Catalog files are created at mode 0600 in folders at mode 0700.
- Keyring entries are namespaced `debox/<tenant>/<profile>`.

### Core packages (the only debox code a module may import)
- **`debox.core.catalog`:** `Catalog(path, migrations)`.
  - **Opening:** numbered migrations recorded in `PRAGMA user_version`, each applied inside `BEGIN IMMEDIATE`. A file migrated by a newer debox is refused. WAL mode, `busy_timeout`, foreign keys on.
  - **Methods:** `transaction()` (a context manager) and `query`/`execute` helpers returning typed rows.
  - Subclasses add their tables as migrations. The base has no domain tables.
- **`debox.core.config`:**
  - `Config` is a frozen `kw_only` dataclass base, validated in `__post_init__`; field types are checked against their annotations.
  - `ModuleConfig(Config)` adds `scope: str | None` and `catalog: str | None`.
  - `ConnectorConfig(Config)` is the base for engine configs.
- **`debox.core.params`:**
  - `Params` is a frozen `kw_only` dataclass base.
  - Allowed field types are `str`, `int`, `float`, `bool`, `None`, `Literal`, `Sequence`/`Mapping` of those, and nested `Config`.
  - Field help lives in `field(metadata={"help": ...})`.
  - `parse(cls, raw: Mapping) -> Params` refuses unknown, missing and wrongly typed keys with `INVALID_PARAMS`. It coerces only CLI strings for `int`/`float`/`bool`.
- **`debox.core.tenant`:**
  - `TenantContext(name, root, environment, archived)`, frozen, with `catalog_path(module)`, `files_root`, `temp`.
  - `TenantCatalog` holds the global list.
- **`debox.core.ids`:** `new_id() -> str`, a 26-character time-ordered ULID from `os.urandom` and the clock.
- **`debox.runtime`:**
  - **Handler lifecycle:** `Handler` keeps the lifecycle `on_init` / `on_handle` / `on_shutdown` and the tracked state machine. A handler declares `params_cls`, `safety_tier`, and `module`.
  - **Dispatcher:**
    - it builds `params_cls` from the request before `on_handle`;
    - it refuses S1+ operations when the tenant is archived (`TENANT_ARCHIVED`);
    - it records runs through the injected `RunStore`;
    - it provides **child dispatch**: `context.dispatch(op, value=None, **params) -> Outcome` runs on the same Dispatcher and tenant, records `parent_run_id`, and sets `request.caller` to the calling handler's `module`. A top-level call has `caller=None`.
  - **`ModuleSpec(name, config_cls, owns_scope: bool, artifact_types: tuple[str, ...], register: Callable)`:** every module exports `MODULE`.
- **`debox.contracts`:** result contracts (`ExecutionResult`, `Issue`, `Status`, `ErrorCategory`), versioned. Readers ignore unknown fields and reject other schema versions.

### Import boundary (CI test)
`tests/unit/core/test_architecture.py` parses every file under `src/debox/` with `ast` and fails the build in these cases:
- **A cross-module import:** a module (any top-level package except `core`, `runtime`, `contracts`, `cli`, `api`) imports debox code other than itself, `debox.core.*`, `debox.runtime` or `debox.contracts`.
- **A driver outside its engine:** a driver package (`oracledb`, `psycopg`, `paramiko`, `exchangelib`, `keyring`, `deltalake`, `duckdb`) imported outside `<module>/types/<engine>/` or the module's declared engine file. `keyring` is allowed only in `vault`, and `deltalake`/`duckdb` only in `dataset` and `pipeline`.
- **The CLI or facade roots reaching into handlers:** `debox.cli` and `debox.api` may import only each module's `cli` and `facade` submodules and `MODULE`.

### Sessions and the CLI
- **Sessions:** `debox.session(tenant=None, environment=None, **module_configs) -> Session` opens one Dispatcher bound to one `TenantContext` for its whole life.
  - The tenant comes from the argument, then `DEBOX_TENANT`, then the single tenant if exactly one exists. Otherwise `TENANT_REQUIRED`.
  - An unknown tenant gives `TENANT_NOT_FOUND`.
- **CLI:** `debox [--tenant T] [--environment E] <module> <operation> [--field value ...]`. Arguments are generated from `params_cls`. `--json` prints the result contract.
- **Tenant commands:** `debox tenant create|list|show|archive|unarchive`. These are the only operations without a tenant context, and they own `TenantCatalog`.
- **Run scripts:** `run.sh TENANT` / `run.bat TENANT` set `DEBOX_HOME` to the current folder, `DEBOX_TENANT`, and `TEMP`/`TMP`/`TMPDIR` to the tenant's `temp/`, then start the main workspace's Jupyter.

### Storage (module `storage`)
- **`StorageCatalog` tables:**
  - `scopes`: name, kind (`folder|project|lake`, fixed at creation), status (`open|done|archived`), alias (lakes), classification (`public|internal|confidential|restricted`), purpose, owner (module name or NULL), created_at and updated_at;
  - `trash`: id, scope, relative path, kind, lake_table, deleted_at;
  - `project_state`: scope, scaffold commit, approved secrets (name → vault profile), last snapshot.
- **Scope names** are `/`-separated segments matching `^[a-z0-9][a-z0-9_.-]{0,99}$`, at most 8 deep. Windows reserved names are refused. Projects and lakes are sealed: they hold no child scopes and can't be nested.
- **Operations:**
  - `create` (with `LakeConfig` / `ProjectConfig` for those kinds), `show`, `list`, `mark`, `rename`, `move`, `trash`, `restore`, `gc`;
  - `mkdir`;
  - `write_file` (bytes value), `write_parquet` (Arrow table or batches value);
  - `path` (resolve for reading), `search`;
  - `copy_in` (from another scope or an outside path into a project);
  - `approve_secrets`, `notebook` (project Jupyter).
- **Module scopes:** created by storage on a module's first use, with `owner=<module>`.
  - Writes into an owned scope are refused unless `request.caller == owner` (`SCOPE_OWNED`). Reads are open to everyone.
  - Users cannot rename, trash or re-kind module scopes.
  - The vault owns no scope.
- **Lakes:** a lake is a scope of kind `lake` with `owner="dataset"`.
  - Every storage write inside it is refused (`LAKE_READ_ONLY`), except trashing or renaming the whole lake, which only the user does.
  - The dataset module writes inside the lake itself, after `storage.path` resolves the folder for it as owner.
  - Storage writes `lake.toml` (alias, classification, purpose) into the lake folder, so the folder makes sense without debox.
- **Projects:** `ProjectConfig(python, dependencies, tasks, env, secrets, purpose, classification)` scaffolds `pyproject.toml` (with `[tool.debox]` tasks, env and secrets), `.python-version`, `README.md`, `.gitignore`, `src/<package>/`, `inputs/`, `outputs/` and `notebooks/`, then runs `git init` with one first commit.
  - **Secrets the project asks for** must be approved before a run (`SECRET_NOT_APPROVED`), and approval is the owner's act. They reach the project as environment variables, and nothing else from debox does.

### Owner writes, classification and cross-catalog steps *(calls, from the builder check)*
- **Owners write inside their own scope directly.**
  - **Resolving the path:** storage stays the single gate for creating, locating, moving and trashing scopes. A module gets a writable folder with `storage.path(scope, relative, write=True)`, which storage grants only when `request.caller == owner`. The module then writes its own files there: Delta for `dataset`, run folders and DuckDB `COPY` for `pipeline`, SQL files for `queries`.
  - **Everyone else**, users included, writes only through `storage.write_file` / `write_parquet`, which refuse owned scopes and lakes.
  - **Removing a table:** `dataset.drop` child-dispatches `storage.trash(lake_table=True)`, which storage allows for the lake's owner.
- **Tenant lock per process.**
  - When `DEBOX_TENANT` is set (by `run.sh` or a launcher), `debox.session()` refuses any other tenant (`TENANT_LOCKED`).
  - Every path argument (`copy_in` sources, `ingest` files) is refused if it resolves under `DEBOX_HOME/tenants/` outside the session's own tenant (`OTHER_TENANT_PATH`).
- **Classification is enforced, not just stored.**
  - **Carrying it:** `Outcome.classification` carries the strictest level of the data a fetch or read returns: the profile's level for fetchers, the lake's for dataset reads.
  - **Checking it:** `dataset.write`, `storage.write_parquet`, `storage.write_file` and `storage.copy_in` refuse data stricter than the target scope (`CLASSIFICATION_BLOCKED`).
  - **Override:** a per-call `allow_classification=<level>` overrides one write. It is recorded in the run and never stored in a saved document.
- **Steps that touch several catalogs** (for example creating a scope and then registering its artifact):
  - the owning record is written first and the artifact registered second;
  - if the second step fails, the handler undoes the first when that is a single local undo (delete the new row and folder);
  - otherwise the run records the gap as a warning `ARTIFACT_MISSING`, and `artifacts.doctor` re-registers it.

  Storage is usable in Phase 2 before the registry exists, and Phase 3 adds registration to every owner.
- **The old `main` branch is the reference** for behaviours this spec names but doesn't restate:
  - quality rule semantics and the `[[rules]]` TOML format;
  - the DuckDB sandbox and statement checks;
  - the expression DSL;
  - extract, transfer, mail, files, toolkit and backup operations.

  Builders port them to the new shape; they don't reinvent them.
- **AGENTS.md is rewritten in Phase 1** to this layout (`src/debox/<module>/`, `types/<engine>/`, `ModuleSpec`, `debox tenant create`). On this branch the spec wins where they differ.
- **Projects can run their tasks:** `storage.run SCOPE TASK` runs a `[tool.debox.tasks]` entry in the project's environment with its approved secrets.

### Project boundary strength *(owner: personal use, hygiene level)*
- **The boundary prevents mistakes, not hostile code.** Project code runs as the same OS user, with a clean environment: no `DEBOX_*`, debox not on its path, and only its approved secrets. It is not sandboxed.
- **Approving secrets asks for confirmation** when run from an interactive terminal (`approve_secrets` prompts with the profile names). Non-interactive callers must pass `confirm=True`. The README states that anything able to run debox in main can approve.
- **Upgrade path:** an OS sandbox or a separate user per project, if debox ever leaves personal use.

### Workspaces
- **Main:** `debox notebook` starts Jupyter in the `notebooks` module scope with `DEBOX_TENANT` and the environment set. `debox` is importable there.
- **Project:** `debox storage notebook SCOPE` starts Jupyter in the project's own uv environment. Its environment holds only the project's approved secrets: no `DEBOX_*`, and no debox on the path.
- **Data flow:** data goes into a project through `storage.copy_in` / `storage.write_parquet`. Main reads a project's results through `storage.path` and `storage.list`, or `dataset.ingest` of a file. A project has no route back.

### Artifacts (module `artifacts`)
- **`ArtifactCatalog`:**
  - **`artifacts`:** id (ULID), type, module (owner), name (unique per type), workspace (`main` or a project scope name), description, tags (JSON array), classification, status (`active|archived|superseded`), superseded_by, created_at, updated_at;
  - **`links`:** id, source_id, type, target, created_at.
- **Link types** *(call)*: `explains`, `supports`, `references`, `derived_from`, `produced_by`, `depends_on`, `part_of`, `supersedes`, `related_to`.
  - A target is an artifact id or `run:<run_id>`.
  - Removing an artifact deletes its outgoing links. Incoming links become broken, and `artifacts.doctor` lists them.
- **Operations:**
  - **owner-only** (`request.caller` must equal the artifact's module): `register`, `rename`, `remove`, `set_classification`;
  - **open:** `get`, `find` (type, name, tags, text), `recent`, `related` (both directions), `tag`, `untag`, `describe`, `set_status` (archive, supersede), `link`, `unlink`, `doctor`.
- **Types registered by modules:**
  - `scope`, `project`, `lake` (storage);
  - `lake_table` (dataset);
  - `query` (queries);
  - `pipeline` (pipeline);
  - `profile` (vault);
  - `notebook` (notebooks).

### Runs (module `runs`)
- **`RunCatalog`** holds, for each run: id, operation, module, tenant, environment, parent_run_id, caller, status, started_at, finished_at, sanitized params, the result contract, and `artifacts` (the ids the operation touched).
- The Dispatcher writes through the `RunStore` protocol that `runs` implements, injected when the session is built.
- **Params are sanitized** before storing: secret fields and every bind value are dropped.
- **Operations:** `runs.list`, `runs.show`, `runs.recent`.

### Vault (module `vault`)
- **`VaultCatalog` per tenant.** A profile holds name, platform, non-secret settings, secret references (keyring), `environment` (optional), connector config values (validated against the engine's `ConnectorConfig` class), classification and archived_at.
- **Resolution in a session with environment E** returns profiles tagged E or untagged, and refuses others with `PROFILE_WRONG_ENVIRONMENT`. A session with **no environment resolves only untagged profiles** *(call: running against prod must be a deliberate choice)*.
- Environment names follow the tenant name rule. There is no fixed list. A level missing from `classification_by_environment` defaults to `internal`.
- `VaultConfig.classification_by_environment` defaults to `{prod: confidential, uat: internal, dev: internal}`.
- **Operations:** `add`, `edit`, `show` (never secrets), `list`, `archive`, `test`, and portable export and import (encrypted).

### Data path
*(Replaced from Phase 4 on by the plugins spec's "How data moves": `fetch_one`, `fetch_many`, `fetch_all`, `download`, `files.*` and shortcuts. Kept for the history of the decision.)*
- **Fetchers** return `Outcome.value`, a `pyarrow.Table` or, with `stream=True`, a `pyarrow.RecordBatchReader`, and a report with counts. They never write files. Fetchers include:
  - `db.extract` (profile plus SQL);
  - `query.run` (a saved query);
  - `api.fetch`;
  - `dataset.ingest` (a CSV, Parquet or JSON file in a scope);
  - `transfer`/`mail` fetches.
- **`to="alias.table"`, `mode`:** child-dispatch `dataset.write` with the value.
- **`to_scope="scope"`, `path`:** child-dispatch `storage.write_parquet`.
- **The dataset module** (`dataset.*`, facade `debox.Datasets`):
  - `write` (append, overwrite and merge; Table or batches), `read`, `sql` (sandboxed DuckDB, single SELECT), `tables`, `describe`, `history`, `drop`, `doctor`;
  - `profile`, `check` (quality rules), `reconcile`;
  - `annotate` and `contract`, kept in `DatasetCatalog`. A contract is checked on every write, with no bypass.
- **Queries** (`query.*`): saved SQL in the `queries` scope, revisions indexed in `QueryCatalog`, and `run` as a fetcher.
- **Lookups** (`lookups.*`): small named reference values in `LookupCatalog`.

### Pipeline
Built as `docs/superpowers/specs/2026-12-06-pipeline-design.md` describes, with these changes:
- documents are files in the `pipelines` scope, indexed in `PipelineCatalog`;
- run folders live in that scope's `runs/`;
- every read and write goes through the `dataset.*` and `storage.*` gates;
- `PipelineConfig(dry_run_rows=1000, keep_failed_days=7)`;
- pipelines are artifacts.

### Other modules
`transfer` (SFTP), `mail`, `files` (pack and unpack, through storage), `toolkit` (the instant toolkit bridge) and `backup` are built the same way. Each has a `ModuleSpec`, a config class, typed `Params`, engines under `types/`, and fetch-only semantics wherever they bring data in. *(From Phase 4 on they are plugins in `plugins/<name>/`, and the toolkit plugin runs each kit as `toolkit.<kit>`; see the plugins spec.)*

### Tests
- `tests/unit/<module>/` mirrors `src/debox/<module>/`, and `tests/unit/core/` covers the core packages.
- `scripts/affected_tests.py` reads `git diff --name-only <base>`:
  - a file in `src/debox/<module>/` or `tests/unit/<module>/` selects that module's test folder;
  - a file in `core`, `runtime` or `contracts` selects all unit tests;
  - docs only selects none.
- CI runs the full suite on every PR.

## Phases (1–3 through `rewrite/foundation`; from 4 on, PRs into `main`)
1. **Core:** catalog, config, params, tenant, ids, runtime (typed params, child dispatch, archived refusal), contracts, tenant catalog and commands, sessions, CLI and facade generation, `affected_tests.py`, and the import-boundary test.
2. **Storage and workspaces:** scopes, module scopes, owner checks, lakes, projects with secret approval, file and Parquet writes, trash, and both Jupyter launchers.
3. **Runs and artifacts.**
From Phase 4 on, the phases are those of `docs/superpowers/plans/2026-12-07-runtimes-and-plugins.md` *(changed 2026-12-07)*:

4. **Runtimes:** workspace and plugin layout, the planner and tickets, the worker, storage for runtimes and temp scopes, the `runtimes` module.
5. **Vault:** profiles, keyring per tenant, connector configs, environments.
6. **Dataset plugin:** lake tables, SQL, quality rules, profile, reconcile, notes and contracts.
7. **Files and fetchers:** files, db, query, lookups, httpapi, transfer, mail.
8. **Toolkit, kits, projects and backup.**
9. **Pipeline:** a catalog of DAGs run by hand, each in its own runtime.
10. **Finish:** README and docs, measurements, and the full review loop.

## Left to the builder
- Exact `Params` field names beyond those named here.
- Error codes beyond those named here.
- The CLI help layout.
- Whether facades are generated or thin hand-written wrappers, checked against `Params` by a test.
- How much of each module's earlier code and tests is reused as a starting point.
