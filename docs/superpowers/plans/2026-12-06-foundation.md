# debox Foundation Implementation Plan

> **Status, 2026-12-07:** Phases 1–3 (Tasks 1–13) are done and merged (#116). Phases 4–9
> below are replaced by `docs/superpowers/plans/2026-12-07-runtimes-and-plugins.md`, which
> adds runtimes, builds every remaining module as a plugin, and gives toolkit kits an
> importable interface (specs: `2026-12-06-runtimes-design.md`,
> `2026-12-06-plugins-design.md`, `2026-12-07-projects-design.md`). They are kept below for
> reference only.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Rebuild debox greenfield. Every module sits on two foundations (storage scopes and per-module SQLite catalogs) and is reached through one gate (its operations via the Dispatcher). Tenants are physically separate, and configs and params are typed.

**Architecture:**
- Three core packages (`debox.core`, `debox.runtime`, `debox.contracts`) are the only debox code a module may import, and a CI test enforces it.
- Each module is a top-level package with a `MODULE` spec, a config class, a catalog subclass if it keeps records, typed `Params` per operation, handlers, and a CLI and facade derived from the `Params`.
- Modules talk only through `context.dispatch(...)`.

**Tech Stack:** Python 3.12, SQLite (stdlib), pyarrow, DuckDB, deltalake ≥1.7, keyring, oracledb, psycopg, paramiko, exchangelib, defusedxml (extras as today), uv, pytest, ruff.

**Spec:** `docs/superpowers/specs/2026-12-06-foundation-design.md`. Phase 8 also uses `docs/superpowers/specs/2026-12-06-pipeline-design.md` and `docs/superpowers/plans/2026-12-06-pipeline.md`.

## Global Constraints
- **Branch and merging:** phases 1–3 were built on branch `rewrite/foundation`, which merged into `main` after phase 3 (#116, the owner's call). From phase 4 on, each phase gets its own branch cut from `main` and merges back into `main` through a PR, and each merge needs the owner's OK.
- **Reference behaviour:** the old code is the reference for behaviour the spec names but doesn't restate (`git show dc3289409f21:src/debox/...`, the last commit before the rewrite merged). Port it to the new shape; don't reinvent it.
- **Import boundary:** a module imports only itself, `debox.core.*`, `debox.runtime` and `debox.contracts`. Drivers live only in `<module>/types/<engine>/`. `keyring` is used only in `vault`, and `deltalake`/`duckdb` only in `dataset` and `pipeline`.
- **Layout:** `DEBOX_HOME/tenants.sqlite`, plus `DEBOX_HOME/tenants/<t>/{catalogs/<module>.sqlite, files/, temp/}`. Folders are created at mode 0700 and catalog files at 0600.
- **Name rule:** tenant, lake, table and environment names match `^[a-z0-9][a-z0-9_-]{0,99}$`. Scope segments match `^[a-z0-9][a-z0-9_.-]{0,99}$`, at most 8 deep, with Windows reserved names refused.
- **Params and configs:** every operation takes keyword-only `Params`, refused with `INVALID_PARAMS` on unknown, missing or mistyped keys. Every module and engine has a frozen `kw_only` `Config`. There is no settings file.
- **Secrets:** no credentials, connection strings or bound values in results, messages, run history or logs.
- **Classification:** levels are `public < internal < confidential < restricted`. Writes refuse stricter data with `CLASSIFICATION_BLOCKED`, unless that call passes `allow_classification`.
- **Platforms:** Linux, macOS and Windows. Use `pathlib`, explicit `encoding="utf-8"`, atomic writes (stage, then `os.replace`), and close DuckDB and SQLite handles before deleting files.
- **Testing:**
  - TDD: write the failing test first.
  - Tests live in `tests/unit/<module>/`.
  - Locally, run only the affected tests: `uv run pytest -m "not integration" $(uv run python scripts/affected_tests.py)`. CI runs the full suite.
  - Never loosen a test.
- **Lint:** `uv run ruff check . && uv run ruff format --check .`, which also covers README code blocks.
- **Commits:** `git -c user.name=Claude -c user.email=noreply@anthropic.com commit`, with messages ending in `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Stage named files only, and never commit `docs/proposal/python-connector-query-workflow.md` or `.superpowers/`.
- **QoL is a requirement** (owner: personal use, as many QoL features as possible). Every task meets the QoL baseline below, and every review reports missing QoL as a finding.

## QoL baseline (applies to every operation, enforced from Task 7 on)
1. **Every error says how to fix it.** `HandlerError` has a `hint` field, and the CLI prints it. Examples: "Run: debox tenant create NAME", or "Did you mean `orders`?" for close names, using `difflib.get_close_matches` over the valid names.
2. **Defaults for everything optional.** The current tenant comes from `DEBOX_TENANT` or the only tenant, and the CLI never requires a flag that has a sensible default.
3. **Missing required params are prompted for** in an interactive terminal, with choices listed when the field is a `Literal` or a known name. A non-interactive caller gets `INVALID_PARAMS` with the hint.
4. **`--json` on every command,** printing the result contract. Plain output is a short table or `key: value` lines, never a raw dict.
5. **Shell completion:** `debox completion bash|zsh|powershell` prints a script generated from the `Params`, with value completion for names (tenants, scopes, tables, profiles, queries, pipelines) through a hidden `debox _complete` command.
6. **Recent and last shortcuts:** name arguments accept `@last` (the last artifact of that type this tenant touched) and `@last-run`.
7. **Notebook niceties:**
   - facade results (`Rows`, `Item`) have `_repr_html_` and `to_arrow()` / `to_pandas()` (pandas only if installed);
   - facade methods have real signatures and docstrings from `Params`, so `?` and tab completion work in Jupyter.
8. **Dry runs and previews:** every S1+ operation that changes or deletes several things takes `dry_run=True` and reports what it would do.
9. **`debox doctor`** runs every module's doctor operation and prints one summary with fixes.

## Review Focus
1. **A second session for another tenant in a process locked by `DEBOX_TENANT`.** It must be refused with `TENANT_LOCKED`, and nothing may be read from the other tenant (Task 5).
2. **A module writing into another module's scope by building a path itself,** bypassing `storage.path(write=True)`. The owner check refuses it at the gate, and the architecture test catches any import of the other module (Tasks 1 and 9).
3. **A child dispatch that fails after the parent's first write** (scope created, artifact registration fails). The scope row and folder must be undone, or an `ARTIFACT_MISSING` warning recorded and repaired by `artifacts.doctor` (Task 13).
4. **An environment-less session asking for a `prod`-tagged profile.** It must be refused with `PROFILE_WRONG_ENVIRONMENT`, and the hint names the `--environment` flag (Task 14).
5. **Windows:** deleting a run folder or trashing a lake table while a DuckDB or Delta handle is open must give a typed `RESOURCE_BUSY` error, not a crash, and the delete must succeed once the handle closes (Tasks 10 and 15).

---

## Phase 1: core (PR 1)

### Task 1: Branch, clean slate, test layout, architecture test, affected tests

**Files:**
- Delete with `git rm -r`: `src/debox/*` and `tests/*`. They stay readable on `main`. Keep `toolkit/`, `connections/` and `docs/`.
- Create:
  - `src/debox/__init__.py` (version only);
  - `src/debox/core/__init__.py`, `src/debox/runtime/__init__.py`, `src/debox/contracts/__init__.py`;
  - `tests/unit/core/test_architecture.py`;
  - `scripts/affected_tests.py`, `tests/unit/core/test_affected_tests.py`;
  - `tests/conftest.py`, which gives every test a temporary `DEBOX_HOME` and clears `DEBOX_TENANT`.
- Modify:
  - `AGENTS.md`: rewrite the Architecture, Modules and Checks sections to the spec layout (`src/debox/<module>/`, `types/<engine>/`, `MODULE`/`ModuleSpec`, `debox tenant create`, the QoL baseline, and "reviews flag missing QoL");
  - `pyproject.toml`: keep the extras, add `defusedxml>=0.7` to `data`, and run `uv lock`;
  - `README.md`: a short "rewrite in progress" pointer to the spec.

**Interfaces:**
- **Produces `scripts/affected_tests.py`:**
  - `affected(changed: list[str]) -> list[str]` returns test paths;
  - its CLI prints a space-separated list, using `git diff --name-only $(git merge-base HEAD origin/main)` plus untracked files.
  - **Selection rules:**
    - `src/debox/<m>/...` or `tests/unit/<m>/...` → `tests/unit/<m>`;
    - `src/debox/{core,runtime,contracts}/...`, `tests/conftest.py` or `pyproject.toml` → `tests/unit`;
    - anything else → nothing.
    - An empty selection prints nothing.
- **Produces `test_architecture.py`:** it walks `src/debox/**/*.py`. The module is the first package under `debox` (core, runtime and contracts are core). It asserts the boundary rules from Global Constraints, with the driver list `oracledb psycopg paramiko exchangelib keyring deltalake duckdb`.

- [x] Step 1: `git checkout -b rewrite/foundation main`.
- [x] Step 2: Write the tests.
  - `test_affected_module_change`: `["src/debox/storage/x.py"] -> ["tests/unit/storage"]`.
  - `test_affected_core_change_runs_all`: `["src/debox/core/catalog.py"] -> ["tests/unit"]`.
  - `test_affected_docs_only_runs_none`.
  - `test_architecture_flags_cross_import`: run the checker over a tmp tree where `a/x.py` imports `debox.b.y`, and expect one violation naming both.
  - `test_architecture_flags_driver_outside_types`.
  - `test_architecture_clean_tree`: the real `src/debox` gives zero violations.
- [x] Step 3: Run `uv run pytest tests/unit/core -q`. Expected: FAIL (import errors).
- [x] Step 4: Delete the old trees, then implement the script and the checker (`check(root: Path) -> list[str]`, used by the test).
- [x] Step 5: Run `uv run pytest tests/unit -q` and ruff. Expected: PASS.
- [x] Step 6: Commit `Start rewrite: clean slate, architecture test, affected tests, AGENTS rules`.

### Task 2: `core.ids` and `core.config`

**Files:** Create `src/debox/core/ids.py`, `src/debox/core/config.py`, `src/debox/core/errors.py`; Test: `tests/unit/core/test_config.py`.

**Interfaces:**
- **`new_id() -> str`:** a 26-character Crockford base32 ULID (48-bit millisecond time, then 80 random bits). It is monotonic within a millisecond.
- **`core.errors`:** `ErrorCategory` (StrEnum: INVALID_INPUT, NOT_FOUND, PERMISSION, CONFLICT, UNSUPPORTED, RESOURCE, EXTERNAL, INTERNAL) and `DeboxError(category, code, message, hint=None)`. `runtime.HandlerError` is an alias.
- **`Config`:** `@dataclass(frozen=True, kw_only=True)` base. `__post_init__` checks every field against its annotation and raises `DeboxError(INVALID_INPUT, "INVALID_CONFIG", "<Class>.<field>: expected <type>, got <type>")`. It provides `replace(**changes) -> Self` and `to_dict()`.
- **`ModuleConfig(Config)`** adds `scope: str | None = None` and `catalog: str | None = None`.
- **`ConnectorConfig(Config)`** is the base for engine configs.
- **`check_type(value, annotation) -> bool`** supports `str int float bool None Literal Sequence Mapping` and nested `Config`. A `bool` is not an `int`.

- [x] Step 1: Write the tests.
  - `test_ids_sorted_and_unique`: 1000 ids, sorted equals creation order, all distinct, `len == 26`.
  - `test_config_rejects_wrong_type`, with a hint naming the field.
  - `test_config_bool_is_not_int`.
  - `test_nested_config_checked`.
  - `test_replace_revalidates`.
- [x] Steps 2–5: Fail, implement, pass the affected tests, and commit.

### Task 3: `core.params`

**Files:** Create `src/debox/core/params.py`; Test: `tests/unit/core/test_params.py`.

**Interfaces:**
- **`Params`:** a frozen `kw_only` dataclass base. Field help comes from `field(metadata={"help": str, "secret": bool, "complete": "<artifact type>"|None, "internal": bool, "positional": bool})`. An `internal` field (for example `classification` on writes) may be set only by a child dispatch: `parse(..., caller=None)` refuses it with `INVALID_PARAMS`, and it is hidden from the CLI, the facade and completion.
- **`parse(cls: type[P], raw: Mapping[str, Any], *, from_cli: bool = False, caller: str | None = None) -> P`:**
  - refuses unknown keys with "did you mean" hints, missing required keys and wrong types with `INVALID_PARAMS`;
  - when `from_cli`, coerces strings to `int`/`float`/`bool` (`true/false/yes/no/1/0`) and JSON for `Mapping`/`Sequence`.
- **`describe(cls) -> list[FieldInfo]`,** with `FieldInfo(name, type, required, default, help, choices, secret, complete)`. It is used by the CLI, facade and completion generators.
- **`sanitize(params: Params) -> dict`** drops `secret` fields and any field named `binds`/`values`, and replaces them with `"<redacted>"`.

- [x] Step 1: Write the tests.
  - `test_unknown_key_hint`: `{"tabel": 1}` gives a message containing "did you mean `table`".
  - `test_missing_required`.
  - `test_cli_coercion`.
  - `test_json_mapping_from_cli`.
  - `test_literal_choices_in_describe`.
  - `test_sanitize_drops_secret_and_binds`.
  - `test_internal_field_refused_at_top_level_allowed_for_child`.
- [x] Steps 2–5: Fail, implement, pass, and commit.

### Task 4: `core.catalog`

**Files:** Create `src/debox/core/catalog.py` (port `main:src/debox/state/sqlite.py`); Test: `tests/unit/core/test_catalog.py`.

**Interfaces:**
- **`Catalog(path: Path, migrations: Sequence[str])`:**
  - `.open()` creates parent folders at 0700 and the file at 0600, sets WAL, `busy_timeout=5000` and `foreign_keys=ON`, and applies migrations one per `BEGIN IMMEDIATE`.
  - It refuses a file whose `user_version` is greater than `len(migrations)` with `CATALOG_TOO_NEW`.
- **Methods:** `transaction()` (a context manager), `rows(sql, args=()) -> list[dict]`, `one(sql, args=()) -> dict | None`, `execute(sql, args=())`, `close()`.
- **Subclasses** set the class attributes `NAME: str` and `MIGRATIONS: tuple[str, ...]`, and are built with `Subclass.for_tenant(ctx: TenantContext)` (Task 5).

- [x] Step 1: Write the tests.
  - `test_migrations_apply_once_concurrently`: two processes via `multiprocessing` give `user_version == len`.
  - `test_newer_file_refused`.
  - `test_file_mode_0600` (skipped on Windows, which has no POSIX mode).
  - `test_transaction_rolls_back`.
- [x] Steps 2–5: Fail, implement, pass, and commit.

### Task 5: Tenants (`core.tenant` and module `tenants`)

**Files:**
- Create: `src/debox/core/tenant.py`, `src/debox/tenants/{__init__,catalog,handlers,cli,facade}.py`.
- Test: `tests/unit/core/test_tenant.py`, `tests/unit/tenants/test_tenants.py`.

**Interfaces:**
- **`TenantContext(name: str, root: Path, environment: str | None, archived: bool)`,** frozen, with `catalog_path(module) -> Path`, `files_root`, `temp`.
- **`resolve_tenant(home: Path, requested: str | None) -> TenantContext`:**
  - order: requested, then `DEBOX_TENANT`, then the single tenant; otherwise `TENANT_REQUIRED`, with the hint "debox tenant create NAME" or the list of names;
  - an unknown name gives `TENANT_NOT_FOUND` with a close-match hint;
  - `requested` different from a set `DEBOX_TENANT` gives `TENANT_LOCKED`.
- **`TenantCatalog(Catalog)`** at `DEBOX_HOME/tenants.sqlite` holds `tenants(name PK, display_name, status, created_at, archived_at)`.
- **Operations** (module `tenants`, run without a tenant context):
  - `tenant.create(name, display_name=None)` makes `catalogs/`, `files/` and `temp/`;
  - `tenant.list`, `tenant.show(name)`, `tenant.archive(name)`, `tenant.unarchive(name)`.
- **`path_in_other_tenant(home, ctx, path) -> bool`** is used by storage and dataset (`OTHER_TENANT_PATH`).

- [x] Step 1: Write the tests.
  - `test_create_makes_layout_and_modes`.
  - `test_single_tenant_default`.
  - `test_two_tenants_require_choice_hint_lists_names`.
  - `test_locked_process_refuses_other` (Review Focus 1).
  - `test_archived_flag_in_context`.
  - `test_path_in_other_tenant`.
  - `test_bad_name_refused`.
- [x] Steps 2–5: Fail, implement, pass, and commit.

### Task 6: Runtime: handlers, typed params, child dispatch

**Files:**
- Create: `src/debox/runtime/{handler,dispatcher,module}.py` (port the lifecycle and state machine from `main:src/debox/runtime/`) and `src/debox/contracts/{result,issue}.py` (port `ExecutionResult`, `Issue`, `Status` and the schema versioning).
- Test: `tests/unit/runtime/test_dispatcher.py`.

**Interfaces:**
- **`Handler`:**
  - class attributes `name`, `module`, `params_cls: type[Params]`, `safety_tier: Literal["S0","S1","S2"]`;
  - hooks `on_init(context)`, `on_handle(request) -> Outcome`, `on_shutdown()`.
- **`Request(run_id, operation, params: Params, value: Any, caller: str | None, parent_run_id: str | None)`.**
- **`Outcome(status, report, warnings, errors, metrics, value=None, classification=None, artifacts=())`.**
- **`HandlerContext`** has `tenant: TenantContext`, `config: ModuleConfig`, and `dispatch(operation, value=None, **params) -> Outcome`. A child call raises `DeboxError` when the child fails, unless `check=False` is passed.
- **`Dispatcher(tenant, configs: Mapping[str, ModuleConfig], run_store: RunStore)`:**
  - `register(spec: ModuleSpec)`;
  - `dispatch(operation, value=None, *, caller=None, parent_run_id=None, from_cli=False, **raw) -> DispatchResult`:
    - parses the params with `core.params.parse`;
    - refuses S1/S2 operations on an archived tenant (`TENANT_ARCHIVED`);
    - records through `run_store`;
    - maps unexpected exceptions to `INTERNAL`, reporting the type name only.
- **`ModuleSpec(name, config_cls, handlers: tuple[type[Handler], ...], owns_scope: bool = False, artifact_types: tuple[str, ...] = ())`.**
- **`RunStore` protocol:** `started`, `finished`, `cancelled`. `NullRunStore` is for tests.

- [x] Step 1: Write the tests.
  - `test_params_parsed_before_handle`.
  - `test_unknown_param_refused_with_hint`.
  - `test_child_dispatch_sets_caller_and_parent`.
  - `test_child_failure_raises_in_parent`.
  - `test_archived_tenant_refuses_s1_allows_s0`.
  - `test_unexpected_exception_type_only`.
  - `test_shutdown_after_failed_init`.
- [x] Steps 2–5: Fail, implement, pass, and commit.

### Task 7: Sessions, CLI, facades, completion, error rendering

**Files:**
- Create:
  - `src/debox/session.py` (`debox.session`);
  - `src/debox/cli/{__init__,main,render,complete}.py`;
  - `src/debox/api/{__init__,rows}.py` (`Rows`, `Item` with `_repr_html_`, `to_arrow`, `to_pandas`);
  - `src/debox/modules.py` (the list of `MODULE` specs to register; it grows each phase).
- Modify: `run.sh` and `run.bat`: they take a tenant argument and set `DEBOX_HOME=$PWD`, `DEBOX_TENANT`, and `TEMP`/`TMP`/`TMPDIR` to the tenant's `temp/`.
- Test: `tests/unit/cli/test_cli.py`, `tests/unit/api/test_session.py`.

**Interfaces:**
- **`debox.session(tenant=None, environment=None, **configs) -> Session`:**
  - `Session.run(operation, value=None, **params) -> Item | Rows`, which raises `OperationError` (carrying code, message and hint) on failure;
  - module facades are attributes (`session.storage`, ...), built by `api.facade_for(spec)`. Facade methods are generated with `inspect.Signature` from `params_cls`, keyword-only, with docstrings from field help;
  - `close()`, and use as a context manager.
- **CLI `debox [--tenant] [--environment] [--json] <module> <operation> [--field value] [positional for fields marked `metadata["positional"]=True`]`:**
  - prompts for missing required fields when `sys.stdin.isatty()`;
  - prints `error CODE: message` and then `hint: ...`;
  - resolves `@last` / `@last-run` through `artifacts.recent` / `runs.recent` once those exist (until then they give `NOT_AVAILABLE`);
  - exit codes: 0 ok, 2 invalid input, 3 not found, 4 permission, 5 quality or partial, 1 other.
- **`debox completion SHELL`** prints a script, and the hidden `debox _complete WORDS...` returns candidates from `describe()` and each field's `complete` artifact type.

- [x] Step 1: Write the tests.
  - `test_cli_generated_from_params` (a dummy module).
  - `test_cli_prompts_for_missing_in_tty` (monkeypatched isatty and input).
  - `test_cli_non_tty_missing_gives_hint`.
  - `test_json_flag_prints_contract`.
  - `test_completion_lists_operations_and_fields`.
  - `test_facade_signature_and_doc`.
  - `test_rows_repr_html_escapes`.
  - `test_session_bound_to_tenant`.
- [x] Steps 2–5: Fail, implement, pass, and commit.
- [x] Step 6: Open **PR 1** into `rewrite/foundation`. It needs the owner's OK to merge.

---

## Phase 2: storage and workspaces (PR 2)

### Task 8: Storage catalog and scopes

**Files:**
- Create: `src/debox/storage/{__init__,catalog,scopes,configs,handlers,cli,facade}.py`. Port the rules from `main:src/debox/storage/scope.py`.
- Test: `tests/unit/storage/test_scopes.py`.

**Interfaces:**
- **`StorageConfig(ModuleConfig)`:** `trash_days=7`, `open_warn_days=14`, `max_unpack_bytes=10*2**30`.
- **`LakeConfig(alias=None, classification=None, purpose=None)`.**
- **`ProjectConfig(python="3.12", dependencies=(), tasks={}, env={}, secrets={}, purpose=None, classification=None)`,** validated as on `main`.
- **`StorageCatalog`** tables `scopes`, `trash` and `project_state`, as in the spec.
- **Operations:**
  - `storage.create(scope, kind="folder", lake=None, project=None, purpose=None, classification=None, alias=None)`;
  - `show`, `list(kind=None, status=None, under=None)`;
  - `mark(scope, status)`;
  - `rename(scope, new)`, `move(scope, under)` (refusing sealed nesting).

  Lakes also get an alias (unique, and not a reserved name), and `lake.toml` is written atomically.
- **QoL:**
  - `create` returns the folder path;
  - `list` shows kind, status, classification and the last change;
  - `rename` suggests free names on a conflict.

- [x] Step 1: Write the tests: create each kind; kind fixed (`KIND_FIXED`); nesting refused under project and lake; reserved and Windows names refused; lake alias default and uniqueness; `lake.toml` content and rewrite on alias change; rename carries children; list filters.
- [x] Steps 2–5: Fail, implement, pass `tests/unit/storage`, and commit.

### Task 9: Module scopes, owner writes, file and Parquet writes, classification

**Files:** Modify `storage/handlers.py`, `storage/scopes.py`; Test: `tests/unit/storage/test_owned.py`.

**Interfaces:**
- **`storage.ensure_module_scope(module)`:** S1. Callable only when `caller == module`. It creates `files/<module>/` with `owner=module` if missing, and is called by each owner's `on_init` through child dispatch.
- **`storage.path(scope, relative="", write=False) -> {path}`:**
  - `write=True` needs `caller == owner` for owned scopes and lakes; otherwise `SCOPE_OWNED` / `LAKE_READ_ONLY`, with a hint naming the owning module's write operation;
  - a path outside the scope is refused with `PATH_OUTSIDE_SCOPE`.
- **Writes for everyone except into owned scopes and lakes:**
  - `storage.write_file(scope, path, value: bytes, overwrite=False)`;
  - `storage.write_parquet(scope, path, value: Table|RecordBatchReader, overwrite=False, allow_classification=None)`.
- **Classification:** compares `Outcome.classification` of the value's producer (passed in as `classification`, a hidden param that only child dispatch can set; a top-level user value is "internal" unless stated) with the scope's level.
- **`storage.mkdir(scope, path)`.**
- **Every path param is refused** when it falls under another tenant's folder (`OTHER_TENANT_PATH`).

- [x] Step 1: Write the tests.
  - `test_owner_gets_write_path`.
  - `test_non_owner_write_refused_with_hint`.
  - `test_user_cannot_rename_or_trash_module_scope`.
  - `test_write_parquet_table_and_batches`.
  - `test_write_parquet_classification_blocked_and_override_recorded`.
  - `test_other_tenant_path_refused`.
  - `test_overwrite_needs_flag`.
- [x] Steps 2–5: Fail, implement, pass, and commit.

### Task 10: Trash, restore, gc, search, copy_in

**Files:** Modify the storage handlers; Test: `tests/unit/storage/test_trash.py`, `test_search.py`, `test_copy_in.py`. Port the behaviour from `main:src/debox/storage/`.

**Interfaces:**
- **`storage.trash(scope, path=None, lake_table=False, dry_run=False)`:**
  - `lake_table` is allowed only for the lake's owner;
  - whole module scopes are refused;
  - a busy file on Windows gives `RESOURCE_BUSY`.
- **`storage.restore(trash_id)`** checks that the destination is still valid (`LAKE_NOT_FOUND`, `INSIDE_PROJECT`).
- **`storage.gc(older_than="7d", dry_run=False)`.**
- **`storage.search(scope=None, name=None, text=None, limit=200)`.**
- **`storage.copy_in(scope, source, path=None, allow_classification=None)`:** the source is another scope path or an outside file or folder.
- **QoL:**
  - `trash` prints the restore command;
  - `gc --dry-run` lists sizes;
  - `search` shows matched lines with line numbers.

- [x] Step 1: Write the tests: trash and restore round trip; lake table trash by owner only; restore into a missing lake refused; gc age filter and dry run; search text with a size cap; copy_in into a project; copy_in from another tenant refused; Windows busy file mapped (simulate `PermissionError` with winerror 32 via monkeypatch).
- [x] Steps 2–5: Fail, implement, pass, and commit.

### Task 11: Projects and both workspaces

**Files:** Create `src/debox/storage/projects.py`, `src/debox/notebook/{__init__,handlers,cli,facade}.py`; Test: `tests/unit/storage/test_projects.py`, `tests/unit/notebook/test_notebook.py`. Port the scaffold, `toml_str`, the reserved env names and the secret prefix rules from `main:src/debox/storage/config.py` and `project.py`.

**Interfaces:**
- **Project scaffold:**
  - `storage.create(kind="project", project=ProjectConfig(...))` writes the scaffold, runs `git init` plus a first commit (only if debox made the repo), and saves the scaffold sha and the approved secrets in `project_state`;
  - on failure it removes what it made.
- **`storage.approve_secrets(scope, confirm=False)`:** in a TTY it asks for confirmation, listing the profile names; non-interactive callers need `confirm=True`. The report shows the previous and new approvals.
- **`storage.run(scope, task, args=())`:**
  - runs `[tool.debox.tasks]` in `uv run` with a **clean environment**: PATH, HOME and the locale basics, plus the approved secrets resolved through `vault.secret_env` (a child dispatch, available from Task 14; until then `NOT_AVAILABLE`);
  - **no `DEBOX_*`**.
- **`storage.notebook(scope)`** starts the project's Jupyter the same way.
- **`notebook.start(port=None, wait=False)`** (main workspace) starts Jupyter in the `notebook` module scope with `DEBOX_HOME`, `DEBOX_TENANT`, the environment and TEMP set. `notebook.stop`, `notebook.list`.
- **Delete guard:** trashing a project with unsaved work (any ref, HEAD or worktree not at the scaffold commit) needs `force=True`, and the hint names the commits.

- [x] Step 1: Write the tests.
  - `test_scaffold_layout_and_commit`.
  - `test_failed_create_leaves_nothing`.
  - `test_secret_names_and_prefixes_refused` (ported cases: trailing newline, `DEBOX`/`UV`/`LC` prefixes, case-insensitive overlap).
  - `test_project_env_is_clean`: run a task printing env, then assert no `DEBOX_` and only the approved names.
  - `test_approve_needs_confirm_non_tty`.
  - `test_delete_guard_detached_tag_worktree`.
  - `test_main_notebook_env_has_tenant`.
- [x] Steps 2–5: Fail, implement, pass, and commit.
- [x] Step 6: Open **PR 2**.

---

## Phase 3: runs and artifacts (PR 3)

### Task 12: Runs

**Files:** Create `src/debox/runs/{__init__,catalog,handlers,cli,facade}.py`; Modify `session.py` (inject `RunCatalog` as the RunStore); Test: `tests/unit/runs/test_runs.py`.

**Interfaces:**
- **`RunCatalog(Catalog)`** table `runs`: id, operation, module, environment, parent_run_id, caller, status, started_at, finished_at, params_json (sanitized), result_json, artifacts_json.
- **Operations:**
  - `runs.list(operation=None, status=None, since=None, limit=50)`;
  - `runs.show(run_id)`, with children;
  - `runs.recent(limit=10)`.
- `@last-run` resolves here.

- [x] Step 1: Write the tests.
  - `test_every_dispatch_recorded`.
  - `test_child_runs_linked`.
  - `test_params_sanitized_no_bind_values` (with a secret marker string).
  - `test_failed_run_records_error_code_only`.
  - `test_at_last_run`.
- [x] Steps 2–5: Fail, implement, pass, and commit.

### Task 13: Artifacts, and storage registration

**Files:**
- Create: `src/debox/artifacts/{__init__,catalog,handlers,cli,facade}.py`.
- Modify: the storage handlers, which register `scope`/`project`/`lake` artifacts, plus rename and remove.
- Test: `tests/unit/artifacts/test_artifacts.py`, `tests/unit/storage/test_registration.py`.

**Interfaces:**
- **`ArtifactCatalog`** tables `artifacts` and `links` (see the spec).
- **Owner-only operations** (`caller == module`): `artifacts.register(type, name, workspace="main", description=None, classification=None) -> {id}`, `rename(id, name)`, `remove(id)`, `set_classification(id, level)`.
- **Open operations:**
  - `get(id | type+name)`;
  - `find(type=None, name=None, tags=(), text=None, status="active")`;
  - `recent(type=None, limit=10)` (from runs' `artifacts_json`, through child dispatch of `runs.recent`);
  - `related(id, direction="both")`;
  - `tag(id, tags)`, `untag(id, tags)`, `describe(id, text)`;
  - `set_status(id, status, superseded_by=None)`;
  - `link(source, type, target)`, `unlink(link_id)`;
  - `doctor(repair=False)`.
- **Link types:** `explains supports references derived_from produced_by depends_on part_of supersedes related_to`. A target is an artifact id or `run:<id>`.
- **Storage after create:** it child-dispatches `artifacts.register`. If that fails, it undoes the scope (row and folder) and re-raises. If the undo itself fails, it warns `ARTIFACT_MISSING`, and `artifacts.doctor(repair=True)` re-registers from storage through `storage.list`.
- **`@last`:** the CLI resolves `@last` via `artifacts.recent(type=<field.complete>)`.

- [x] Step 1: Write the tests.
  - `test_owner_only_register_refused_for_others`.
  - `test_link_and_related_both_ways`.
  - `test_remove_breaks_incoming_and_doctor_lists`.
  - `test_storage_create_registers`.
  - `test_registration_failure_undoes_scope` (Review Focus 3).
  - `test_doctor_repairs_missing`.
  - `test_at_last_resolves`.
- [x] Steps 2–5: Fail, implement, pass, and commit.
- [x] Step 6: Open **PR 3**.

---

> **Replaced.** Everything from here to the end is superseded by
> `docs/superpowers/plans/2026-12-07-runtimes-and-plugins.md`. Do not build from it.

## Phase 4: vault (PR 4)

### Task 14: Vault per tenant, connector configs, environments

**Files:**
- Create: `src/debox/vault/{__init__,catalog,profiles,keyring_store,portable,handlers,cli,facade}.py`. Port from `main:src/debox/vault/`; keyring only in `keyring_store.py`, under `vault/types/keyring/`.
- Test: `tests/unit/vault/test_profiles.py`, `test_environments.py`, `test_portable.py`. Use an in-memory fake keyring; never the real keychain.

**Interfaces:**
- **`VaultConfig(ModuleConfig)`:** `classification_by_environment={"prod":"confidential","uat":"internal","dev":"internal"}`.
- **Profiles:** `vault.add(name, platform, settings={}, secret=None (prompted in a TTY), environment=None, connector={}, classification=None)`, plus `edit`, `show` (never secrets), `list(environment=None)`, `archive`, `test` (child-dispatches the platform's probe operation).
- **Connector configs:** each engine module registers its `ConnectorConfig` class name in its `ModuleSpec.connector_configs: Mapping[platform, type[ConnectorConfig]]`. The vault validates `connector` values by asking the engine module for its schema, through `<module>.connector_schema` (an S0 operation), never by importing it.
- **`vault.resolve(name) -> {platform, settings, connector, classification}`:** a child-only operation, refused at top level. Secrets are fetched by the engine through `vault.secret(name)` (child-only) and never put in reports.
- **Environment rule:** a session environment E allows profiles tagged E or untagged. With no environment, only untagged profiles resolve. Otherwise `PROFILE_WRONG_ENVIRONMENT`, with the hint `--environment <tag>`.
- **`vault.secret_env(names: Mapping[str, str])`:** child-only, for `storage.run`.
- **Portable:** `vault.export(path, passphrase)` and `vault.import_(path, passphrase)`. Port the encryption format from `main`.

- [ ] Step 1: Write the tests.
  - `test_profile_secret_never_in_output_or_runs`.
  - `test_connector_values_validated_via_schema_op` (a fake engine module).
  - `test_environment_resolution_matrix`: tagged/untagged against E/None (Review Focus 4).
  - `test_resolve_child_only`.
  - `test_keyring_namespace_per_tenant`.
  - `test_export_import_round_trip`.
  - `test_secret_prompt_in_tty`.
- [ ] Steps 2–5: Fail, implement, pass, and commit.
- [ ] Step 6: Open **PR 4**.

---

## Phase 5: dataset (PR 5)

### Task 15: Dataset core: lake tables

**Files:**
- Create: `src/debox/dataset/{__init__,catalog,core,handlers,cli,facade}.py`, with Delta code in `src/debox/dataset/types/delta/`. Port from `main:src/debox/lake/`.
- Test: `tests/unit/dataset/test_tables.py`.

**Interfaces:**
- **`DatasetConfig(ModuleConfig)`:** `write_batch_rows=100_000`, `sample_rows=20`.
- **Operations:**
  - `dataset.write(table, value, mode="append"|"overwrite", allow_classification=None)`, where `table` is `alias.name`:
    - the lake folder comes via `storage.path(lake, name, write=True)` as owner;
    - the value is a Table or a RecordBatchReader;
    - overwrite uses `schema_mode="overwrite"`;
    - a schema mismatch gives `SCHEMA_MISMATCH`, with the hint to use overwrite;
    - a new table registers a `lake_table` artifact.
  - `dataset.read(table, version=None, preview=None)`.
  - `dataset.tables(lake=None)`, `describe`, `history`.
  - `dataset.drop(table)`: child-dispatches `storage.trash(lake_table=True)` and removes the artifact.
  - `dataset.doctor(lake=None)` (stray entries, bad tables, `lake.toml` drift, `CONTRACT_ORPHAN`).
- **Facade `debox.Datasets`:** `ds.write(...)`, `ds.read(...)`, and `ds["alias.table"]` reads the latest version.

- [ ] Step 1: Write the tests.
  - `test_write_append_overwrite_versions`.
  - `test_write_batches`.
  - `test_schema_mismatch_hint`.
  - `test_classification_blocked`.
  - `test_drop_and_restore_via_storage`.
  - `test_non_owner_cannot_write_lake_folder`.
  - `test_artifact_registered`.
  - `test_windows_busy_drop` (Review Focus 5).
- [ ] Steps 2–5: Fail, implement, pass, and commit.

### Task 16: Dataset SQL engine

**Files:** `src/debox/dataset/types/duckdb/engine.py` (port `main:src/debox/lake/engine.py` and the SQL handler checks); Test: `tests/unit/dataset/test_sql.py`.

**Interfaces:**
- **`dataset.sql(query, max_rows=10_000, scratch=False)`:** one `SELECT` only (statement type checked); views over every table of the tenant's lakes; the sandbox settings from `main`. The result is classified as the strictest level of the tables it referenced.
- **QoL:** an unknown table gives a "did you mean" hint, and `ds.sql` returns `Rows` with `.to_pandas()`.

- [ ] Steps 1–5: Write the tests (single-SELECT enforcement, including the multi-statement exploit from #104; classification of the result; `read_text` refused by the sandbox; spill to the tenant's temp), then fail, implement, pass and commit.

### Task 17: Rules, profile, check, reconcile

**Files:** `src/debox/dataset/rules.py`, `src/debox/dataset/reconcile.py` (port from `main:src/debox/lake/rules.py` and `reconcile.py`, as merged in #104, with Task 4's fixes from the stashed branch: view names, temp names, finite tolerance, `TABLES_DIFFER`); Test: `tests/unit/dataset/test_rules.py`, `test_reconcile.py`.

**Interfaces:**
- **Operations:** `dataset.profile(table, version=None)`, `dataset.check(table, rules=None, rules_file=None, version=None)`, `dataset.reconcile(left, right, keys, group_by=(), measures=(), exclude=(), float_tolerance=1e-9)`.
- **Rules:** the ten types with `level` (`not_null unique accepted_values range relationship freshness sql row_count columns expect`).
- **Duplicate keys** count as a difference for `TABLES_DIFFER` *(resolves the deferred minor from the pipeline ledger)*.

- [ ] Steps 1–5: Port the tests from `main` and the stash, add `test_duplicate_keys_differ`, then fail, implement, pass and commit.

### Task 18: Notes and contracts

**Files:** `src/debox/dataset/catalog.py` (tables `notes(table PK, note, updated_at)` and `contracts(table PK, rules_json, updated_at)`), the handlers; Test: `tests/unit/dataset/test_contracts.py`.

**Interfaces:**
- **Operations:** `dataset.annotate(table, note)` and `dataset.contract(table, rules=None, rules_file=None, clear=False)`. Both are shown by `describe`.
- **Checked on every `dataset.write`** against the table as it would be after the write:
  - append: existing plus new;
  - overwrite: new;
  - merge: the merged result.
- **Failures:** a failed error-level rule gives `CONTRACT_FAILED`, with verdicts in the report and nothing written. Warn-level failures give `CONTRACT_WARNING`.
- **`dataset.write(dry_run=True)`** evaluates the contract only.

- [ ] Step 1: Write the tests.
  - `test_append_duplicate_in_existing_refused_version_unchanged`.
  - `test_warn_rule_writes_with_warning`.
  - `test_overwrite_checks_new_only`.
  - `test_drop_removes_note_and_contract`.
  - `test_dry_run_reports_without_writing`.
- [ ] Steps 2–5: Fail, implement, pass, and commit.
- [ ] Step 6: Open **PR 5**.

---

## Phase 6: fetchers (PR 6)

### Task 19: Database engines and `db.extract`

**Files:**
- `src/debox/db/{__init__,adapter,handlers,cli,facade}.py` and `src/debox/db/types/{oracle,postgres,sqlite}/`. Port the adapters, readers, catalog collectors, DDL export, probe and diagnose from `main:src/debox/modules/database/`.
- Engine configs: `OracleConfig(arraysize=10_000, prefetchrows=10_001, fetch_lobs=False, call_timeout_ms=None, number_scale=10)`, `PostgresConfig(itersize=10_000, statement_timeout_ms=None, number_scale=10)`, `SqliteConfig()`.
- Test: `tests/unit/db/` with fake drivers, as on `main`.

**Interfaces:**
- **Operations:**
  - `db.extract(profile, sql, binds={}, max_rows=1_000_000, stream=False, to=None, mode="append", to_scope=None, path=None, allow_classification=None)`;
  - `db.probe`, `db.catalog`, `db.ddl`, `db.permissions`, `db.connector_schema(platform)`.
- **Extract result:** returns the value (Table or Reader) with `classification` taken from the profile.
- **Truncation:** hitting `max_rows` gives PARTIAL with `TRUNCATED` and a hint to raise `max_rows` or use `stream=True`.
- **`to=` / `to_scope=`:** child-dispatch `dataset.write` / `storage.write_parquet`.
- **Connector config precedence:** class default < profile `connector` < per-call `oracle={...}` / `postgres={...}`.

- [ ] Steps 1–5: Port the tests, and add:
  - `test_extract_returns_arrow_no_files_written`;
  - `test_extract_to_lake_child_dispatch_and_classification`;
  - `test_stream_batches`;
  - `test_connector_precedence`;
  - `test_binds_never_in_runs`.

  Then fail, implement, pass and commit.

### Task 20: Saved queries

**Files:** `src/debox/query/{__init__,catalog,handlers,cli,facade}.py` (port `main:src/debox/queries/`); Test: `tests/unit/query/`.

**Interfaces:**
- **`QueriesConfig(ModuleConfig)`:** `batch_size=10_000`, `max_rows=1_000_000`, `max_text_bytes=1_000_000`.
- **Revisions:** files in the `query` scope (written as owner), indexed in `QueryCatalog`.
- **Operations:** `query.save(name, sql, engine, description=None)` (registers an artifact), `show`, `list`, `search`, `diff(name, a, b)`, `rename`, `run(name, profile, binds={}, rev=None, ...same fetch options as extract)`.
- **Binds:** declared names are checked exactly against the binds given.

- [ ] Steps 1–5: Port the tests, add `test_run_delegates_to_db_extract_via_child`, then fail, implement, pass and commit.

### Task 21: API fetch and file ingest

**Files:** module `httpapi` in `src/debox/httpapi/` (named so to avoid clashing with the facade root `debox.api`), port from `main:src/debox/modules/api/`; ingest lives in `dataset` (`dataset.ingest`); Tests in `tests/unit/httpapi/` and `tests/unit/dataset/test_ingest.py`.

**Interfaces:**
- **`HttpConfig(timeout_s=30, retries=2, page_size=None)`.**
- **`httpapi.fetch(profile, path, method="GET", params={}, body=None, paginate=None, to=None, to_scope=None, ...)`** returns Arrow (JSON flattened as on `main`).
- **`dataset.ingest(scope, path, format=None (from the extension), to=None, options={})`** reads through `storage.path` and returns Arrow, or writes with `to=`.

- [ ] Steps 1–5: Port the tests, add `test_ingest_other_tenant_path_refused`, then fail, implement, pass and commit.

### Task 22: Transfer and mail

**Files:** `src/debox/transfer/` (SFTP under `types/sftp/`) and `src/debox/mail/` (EWS and OWA under `types/`). Port from `main:src/debox/modules/transfer/`. Tests use fakes.

**Interfaces:**
- Operations stay the same as on `main`.
- **Downloads land through `storage.write_file`,** never written directly. Mail attachments are fetched as bytes, then stored through `storage.write_file`.
- **`SftpConfig`, `MailConfig`** connector configs.

- [ ] Steps 1–5: Port the tests, add `test_download_goes_through_storage`, then fail, implement, pass and commit.
- [ ] Step 6: Open **PR 6**.

---

## Phase 7: remaining modules (PR 7)

### Task 23: Files, toolkit bridge, backup, lookups, doctor

**Files:**
- `src/debox/files/` (pack and unpack through `storage.path(write)`, refused in lakes, with the `max_unpack_bytes` guard);
- `src/debox/toolkit/` (the bridge to `toolkit/`, as on `main`);
- `src/debox/backup/` (`BackupConfig(dir="~/.debox-backups", keep_last=10)`; backs up one tenant folder, with the keyring entries exported encrypted through `vault.export` as a child dispatch);
- `src/debox/lookups/` (`LookupCatalog`: `set/get/list/remove/search`);
- `src/debox/cli/doctor.py` (`debox doctor` runs each module's `doctor` operation where it exists).
- Test: `tests/unit/<each>/`.

- [ ] Steps 1–5: Port the tests, and add:
  - `test_unpack_into_lake_refused`;
  - `test_backup_restores_tenant_round_trip`;
  - `test_doctor_aggregates`.

  Then fail, implement, pass and commit.
- [ ] Step 6: Open **PR 7**.

---

## Phase 8: pipeline (PR 8a, 8b, 8c)

### Tasks 24–36: Pipeline

**Source:** pipeline plan tasks 7–19 (`docs/superpowers/plans/2026-12-06-pipeline.md`), in that order, with these substitutions applied to every one of them:
- **Package and catalog:** the package is `src/debox/pipeline/`, with catalog `PipelineCatalog`, so no registry migration is needed. Documents are files in the `pipeline` scope, and run folders live in `files/pipeline/runs/`, created as owner through `storage.path(write=True)`.
- **Gates:**
  - lake reads go through `dataset.read`/`dataset.sql`, and writes through `dataset.write` (child dispatch);
  - file sources go through `dataset.ingest`;
  - database sources go through `db.extract`/`query.run`.

  Part D of that plan is therefore buildable here as Task 36: `source(profile, query|saved_query, binds)` with `SOURCE_TRUNCATED`.
- **Mapping:** the expression DSL is ported from `main:src/debox/mapping/dsl.py` into `pipeline/dsl.py`. There is no mapping module to retire, so pipeline Task 14 is dropped. `rules.evaluate` comes from `dataset` through `dataset.check`-style child calls; it is not imported.
- **Config:** `PipelineConfig(dry_run_rows=1000, keep_failed_days=7)`.
- **Artifacts:** pipelines are artifacts, and runs link `produced_by`.
- **QoL:**
  - `pipeline.show` renders the step graph as text;
  - `p.dry_run()` renders a per-step table in Jupyter;
  - `debox pipeline run @last`.

- [ ] Each task follows its pipeline-plan steps with the substitutions. PRs: 8a covers DSL, document, catalog and runner; 8b covers the builder, handlers, core steps and sources; 8c covers merge, shape, slices, JSON and XML.

---

## Phase 9: finish (PR 9 → main)

### Task 37: Docs, QoL sweep, final review
- [ ] Rewrite `README.md` around tenants, workspaces, the module list, the data path, and one end-to-end example that really runs (create a tenant, a lake and a profile, extract to a lake, check, then a pipeline). Every module gets its own `README` section with commands.
- [ ] Run a QoL sweep. For every operation, check the QoL baseline items 1–9, and list and fix the gaps.
- [ ] Run the full suite on all three OSes (CI), plus ruff.
- [ ] Whole-branch review on the most capable model: correctness, the single-gate rule, tenant isolation, secrets, Windows, and missing QoL.
- [ ] Open PR 9 into `main`. It needs the owner's OK to merge.
