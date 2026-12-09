# debox Runtimes, Plugins and Remaining Modules Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Finish debox on top of the merged foundation (phases 1–3). Main stays light and runs
every driver-bound call in a managed runtime through single-use tickets. Each remaining module
is built as a plugin that moves data with one set of verbs. Toolkit kits become the second kind
of processor.

**Architecture:**
- **Main** (CLI, notebook, catalogs, managing modules) imports only the light part of each
  plugin. A handler with `runs_in = "runtime"` is planned in main: features, answers, child
  operations and deferred writes. The plan becomes a `Ticket`, which the `runtimes` module's
  executor hands to `python -m debox.worker` in a uv environment kept in a storage scope.
- **Effects come back and are applied through the normal gates.** Storage is the only gate for
  files, folders, temp scopes and environments.
- **Plugins live in `plugins/<name>/`** as uv workspace members. They use the shared fetch
  verbs, `FileSource` and `FileTarget`.

**Tech Stack:** Python 3.12, uv (workspace, offline installs from a wheel store), SQLite
(stdlib), pyarrow (Arrow IPC), DuckDB, deltalake ≥1.7, keyring, oracledb, psycopg, paramiko,
exchangelib, defusedxml, openpyxl, requests, cryptography, pytest, ruff.

**Spec:** `docs/superpowers/specs/2026-12-08-debox-design.md`, the one design. It merged the
foundation, pipeline, runtimes, plugins and projects designs on 2026-12-08; below, "the
design" means it.

Phases 1–3 were built from an earlier plan, now removed:
`git show c2b9c7d:docs/superpowers/plans/2026-12-06-foundation.md` (the pipeline plan
likewise). Task numbers here are this plan's own.

## Global Constraints

- **Reference behaviour:** the old code is the reference for behaviour the design names but
  doesn't restate (`git show dc3289409f21:src/debox/...`, the last commit before the rewrite merged;
  tasks write it `main:src/debox/...`). Port it to the new shape; don't reinvent it.
- **Branches:** each PR below gets its own branch from `main` and merges back through a PR.
  Each merge needs the owner's OK.
- **Layout:** `DEBOX_HOME/tenants.sqlite`, plus
  `DEBOX_HOME/tenants/<t>/{catalogs/<module>.sqlite, files/, temp/}`. Folders are created at
  mode 0700 and catalog files at 0600.
- **Name rule:** tenant, lake, table and environment names match `^[a-z0-9][a-z0-9_-]{0,99}$`.
  Scope segments match `^[a-z0-9][a-z0-9_.-]{0,99}$`, at most 8 deep, with Windows reserved
  names refused.
- **Params and configs:** every operation takes keyword-only `Params`, refused with
  `INVALID_PARAMS` on unknown, missing or mistyped keys. Every module and engine has a frozen
  `kw_only` `Config`. There is no settings file.
- **Secrets:** no credentials, connection strings or bound values in results, messages, run
  history or logs.
- **Classification:** levels are `public < internal < confidential < restricted`. Writes
  refuse stricter data with `CLASSIFICATION_BLOCKED`, unless that call passes
  `allow_classification`.
- **Platforms:** Linux, macOS and Windows. Use `pathlib`, explicit `encoding="utf-8"`, atomic
  writes (stage, then `os.replace`), and close DuckDB and SQLite handles before deleting files.
- **Testing:**
  - TDD: write the failing test first.
  - Tests live in `tests/unit/<module>/`, and a plugin's in `plugins/<name>/tests/`.
  - Locally, run only the affected tests: `uv run pytest -m "not integration and not e2e"
    -n logical --dist worksteal $(uv run python scripts/affected_tests.py)`, and
    `uv run pytest -m e2e` on its own. CI runs the full suite, in parallel too.
  - Never loosen a test.
- **Lint:** `uv run ruff check . && uv run ruff format --check .`, which also covers README
  code blocks.
- **Commits:** `git -c user.name=Claude -c user.email=noreply@anthropic.com commit`, with
  messages ending in `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Stage named
  files only, and never commit `docs/proposal/python-connector-query-workflow.md` or
  `.superpowers/`.
- **Docs:** the README, the help text and the plan checkbox change in the same PR as the
  behaviour.
- **QoL is a requirement** (owner: personal use, as many QoL features as possible). Every task
  meets the QoL baseline below, and every review reports missing QoL as a finding.
- **Plugins:**
  - layout `plugins/<name>/` with package `debox-<name>` and import name `debox_<name>`;
  - base dependency: debox only;
  - extras: `run` plus one per engine, named after its platform;
  - `[tool.debox]` holds title, summary, module, tags and features.
- **Main's environment:** `debox` itself depends only on `pyarrow` (and `tzdata` on Windows),
  which every runtime needs.
  - Main's own packages are the `main` extra: duckdb, keyring, requests, cryptography,
    defusedxml.
  - `notebook` stays an extra.
  - `run.sh` and `run.bat` sync with `--extra main --extra notebook`.
  - Runtimes install `debox` with no extras.
- **Dependency bounds:** every dependency (main, plugin or kit) has a lower bound and a cap on
  the next major of the version `uv lock` picks.
- **Pins (owner: A):** runtimes install exactly the versions in the repository's `uv.lock`.
  - Extras that can't be installed together are declared in `[tool.uv] conflicts`.
  - CI installs them in groups instead of `--all-extras`.
- **Import boundary:**
  - A module or plugin imports only itself, `debox.core.*`, `debox.dispatch` and
    `debox.contracts`. It reaches another module through child dispatch, never by import.
  - Drivers (`oracledb psycopg paramiko exchangelib keyring deltalake duckdb`) are imported
    only under `<module>/types/<engine>/` (in a plugin, `debox_<name>/types/<engine>/`), and
    lazily.
  - The main package imports `keyring` only in `vault/types/keyring/`. `deltalake` and
    `duckdb` are imported only in `dataset` and `pipeline`.
  - `debox.cli`, `debox.api`, `debox.session`, `debox.modules`, `debox.worker` and
    `debox.testing` may import a plugin's `MODULE`, `cli` and `facade`.
- **One gate:**
  - The `runtimes` module never creates folders, runs `uv`, downloads or starts processes; it
    dispatches storage.
  - A runtime never opens a catalog or the keyring and never sees `DEBOX_HOME` or `DEBOX_*`.
  - The ticket never touches disk, logs, errors or run history.
- **Storage manages files and folders only.** Processors (plugins and kits) never pick where a
  file lives. Every write goes through storage.
- **Pipelines are a catalog of DAGs run by hand (owner).** No scheduler.
- **Error codes:** use the ones the design names, upper case, each with a `hint`.

## QoL baseline (every operation; reviews flag gaps)
1. Every error says how to fix it. `HandlerError` has a `hint`, which the CLI prints (for
   example "Run: debox tenant create NAME"). Close names get "Did you mean `orders`?" from
   `difflib.get_close_matches` over the valid names.
2. Defaults for everything optional. The current tenant comes from `DEBOX_TENANT` or the only
   tenant, and the CLI never requires a flag that has a sensible default.
3. Missing required params are prompted for in a terminal, with choices listed when the field
   is a `Literal` or a known name; a non-terminal caller gets `INVALID_PARAMS` with the hint.
4. `--json` everywhere, printing the result contract. Plain output is a short table or
   `key: value` lines, never a raw dict.
5. Shell completion (`debox completion bash|zsh|powershell`, through the hidden
   `debox _complete`), with name completion through each field's `complete` artifact type.
6. `@last` (the last artifact of that type this tenant touched) and `@last-run`.
7. Notebook niceties: facade results (`Rows`, `Item`) have `_repr_html_`, `to_arrow()` and
   `to_pandas()` (pandas only if installed), and facade methods have real signatures and
   docstrings, so `?` and tab completion work in Jupyter.
8. `dry_run=True` on every S1+ operation that changes or deletes several things; it reports
   what it would do.
9. `debox doctor` includes the module's `doctor` and prints one summary with fixes.

## Review Focus
1. **Two sessions make their first runtime call at the same moment.** `default` must be built
   once: the second waits on the change lock, then reuses it. No half-built `.venv`, no
   `RUNTIME_BUSY` unless `busy_wait_s` passes (Task 15,
   `test_concurrent_first_calls_build_default_once`).
2. **An install interrupted by Ctrl-C or a crash** leaves a row in `building` with no builder.
   The next call must treat it as broken and reset it, never wait on it forever (Task 15,
   `test_interrupted_build_recovered`).
3. **A notebook drops an open cursor without closing it** (cell re-run, `del`, kernel
   interrupt). Garbage collection must close it, apply its effects, finish its run and free the
   runtime (Task 6 `test_cursor_gc_closes`, Task 15 `test_abandoned_cursor_frees_runtime`).
4. **Windows: a notebook still holds a memory-mapped value** when its temp scope is discarded.
   The discard is left for the next sweep, nothing raises, and `debox doctor` names the fix
   (Task 11, `test_discard_busy_file_left_for_sweep`).
5. **Windows: a deep `DEBOX_HOME`** makes paths in a runtime's `.venv` exceed 260 characters.
   uv's failure must map to `PATH_TOO_LONG`, with a hint to enable long paths or move
   `DEBOX_HOME`, not a raw uv message (Task 13, `test_long_path_failure_maps_path_too_long`).

---

## Phase 4: runtimes (PRs 4.1–4.5)

### PR 4.1: workspace and plugin layout

### Task 1: uv workspace, main's dependencies, `runs_in`, the echo test plugin

**Files:**
- Modify `pyproject.toml`:
  - `dependencies = ["pyarrow>=17,<N", "tzdata; sys_platform == 'win32'"]`;
  - the `main` extra (duckdb, keyring, requests, cryptography, defusedxml) and `notebook`;
  - remove the extras `oracle postgres data vault sftp mail toolkit` (they return in their
    plugins). Keep `[tool.uv.sources] debox-kit`, which the toolkit plugin uses in Task 33;
  - `[tool.uv.workspace] members = ["plugins/*"]`;
  - pytest: `testpaths = ["tests", "plugins"]`, `addopts = "--import-mode=importlib"`, and the
    marker `e2e`;
  - ruff: `src` adds `plugins/*/src`;
  - run `uv lock`.
- Modify `run.sh`, `run.bat` (`uv sync --extra main --extra notebook`).
- Modify `src/debox/dispatch/handler.py` (`runs_in`) and `src/debox/dispatch/dispatcher.py`
  (validate it in `register`).
- Create:
  - `plugins/README.md`: the authoring guide (layout, light part, features, `runs_in`,
    `plan()`, the verbs, tests), from the design's "Rules every plugin follows";
  - `plugins/echo/`: `pyproject.toml` (`debox-echo`, empty `run` extra,
    `[tool.debox] internal = true`), `src/debox_echo/{__init__,params,handlers}.py`,
    `tests/test_echo.py`.
- Modify `AGENTS.md` (architecture, plugins, import boundary, main's environment, checks) and
  `README.md` (layout).
- Test: `tests/unit/core/test_workspace.py`, `tests/unit/dispatch/test_dispatcher.py`.

**Interfaces:**
- **Produces:**
  - `Handler.runs_in: ClassVar[Literal["main", "runtime"]] = "main"`; `register` refuses
    other values with `INVALID_RUNS_IN`.
  - Plugin `echo` (module `echo`). Main doesn't depend on it and `debox.modules` doesn't list
    it; tests register it. Later tasks add its operations; this task gives it
    `echo.say(text: str) -> {"text"}` with `runs_in="runtime"`.

- [x] Step 1: Write the tests.
  - `test_root_dependencies_are_light`: parse `pyproject.toml`. The base dependency names
    are exactly `{pyarrow, tzdata}`. No dependency or extra names `oracledb`, `psycopg`,
    `paramiko`, `exchangelib` or `deltalake`. Every dependency has `>=` and `<`.
  - `test_runs_in_defaults_to_main`.
  - `test_register_refuses_bad_runs_in`: code `INVALID_RUNS_IN`.
  - `test_echo_plugin_registers`: `Dispatcher.register(debox_echo.MODULE)`, and
    `echo.say` is listed with runs_in `runtime`.
- [x] Steps 2–5: Run `uv run pytest tests/unit/core/test_workspace.py
  tests/unit/dispatch plugins/echo -q` (FAIL), implement, run again (PASS) and ruff, then
  commit `Make the repo a uv workspace: light main, runs_in, echo test plugin`.

### Task 2: Architecture checker, affected tests, plugin READMEs, CI

**Files:**
- Modify: `scripts/architecture.py`, `scripts/affected_tests.py`, `.github/workflows/ci.yml`.
- Create:
  - `scripts/gen_plugin_readmes.py`, ported from `toolkit/template/gen_readmes.py`;
  - `plugins/echo/README.md`;
  - `tests/unit/core/test_light_main.py`.
- Test: `tests/unit/core/test_architecture.py`, `tests/unit/core/test_affected_tests.py`,
  `tests/unit/core/test_plugin_readmes.py`.

**Interfaces:**
- **`check(root)`** also walks `plugins/*/src/debox_<name>/` as module `<name>`, with the
  rules in Global Constraints, and adds `worker` and `testing` to the roots allowed to import a
  plugin's `MODULE`, `cli` and `facade`.
- **`affected(changed)`:**
  - `plugins/<name>/...` → `plugins/<name>/tests`;
  - a core change → `tests/unit` plus every `plugins/*/tests`;
  - a change under `src/debox/runtimes/` or `src/debox/storage/` also adds `tests/e2e`;
  - `pyproject.toml` or `uv.lock` → everything.
- **`gen_plugin_readmes.py [--check]`:** writes the README part above the notes markers from
  `[tool.debox]` and the `MODULE`'s operations. Table columns: operation, runs in, tier, help.
- **CI:**
  - `uv sync --locked --all-packages --all-extras` (split into groups when the first
    `[tool.uv] conflicts` entry lands);
  - lint, `architecture.py`, `gen_plugin_readmes.py --check`;
  - `pytest -m "not integration and not e2e"`;
  - a `light-main` job: `uv sync --locked --all-packages --extra main` with no plugin extras,
    then `pytest tests/unit/core/test_light_main.py`;
  - an `e2e` job: `pytest -m e2e` (Task 16 adds the test).

- [x] Step 1: Write the tests.
  - `test_architecture_flags_plugin_cross_import`: `debox_a` imports `debox_b`.
  - `test_architecture_flags_driver_outside_plugin_types`.
  - `test_architecture_flags_keyring_in_main_outside_vault_types`.
  - `test_architecture_allows_worker_import_of_plugin_module`.
  - `test_affected_plugin_change`: `["plugins/db/src/debox_db/x.py"] -> ["plugins/db/tests"]`.
  - `test_affected_core_change_runs_all_and_plugins`.
  - `test_affected_storage_change_adds_e2e`.
  - `test_plugin_readme_check_detects_drift`.
  - `test_plugins_import_without_drivers`: a `sys.meta_path` finder refuses every driver
    name; every workspace plugin's `MODULE` imports; `debox --help` and
    `debox completion bash` build.
- [x] Steps 2–5: Fail, implement, pass `uv run pytest tests/unit/core -q` and ruff, then commit
  `Teach the checker, affected tests, README generator and CI about plugins`.
- [x] Step 6: Open **PR 4.1**.

### PR 4.2: core (planner, tickets, stand-ins, inline executor, fetch verbs, file params)

The spec puts the stand-ins in PR 4.3. They move here because the inline executor needs them
to run a ticket in-process.

### Task 3: `Ticket` and `RuntimeResult` contracts

**Files:** Create `src/debox/contracts/ticket.py`; Test: `tests/unit/contracts/test_ticket.py`.

**Interfaces:**
- **Produces (all frozen dataclasses, all with `to_bytes() -> bytes` and
  `from_bytes(data) -> Self`):**
  - `Call(module: str, operation: str, params: Mapping[str, Any])`, with `key() -> str`
    (canonical JSON, sorted keys).
  - `Answer(call: Call, report: Mapping[str, Any])`.
  - `DeferredGrant(call: Call, path_under: str | None = None, ids: Mapping[str, str] = {})`.
  - `Ticket(ticket_id, debox_version, plugin_versions, tenant, environment, run_id,
    operation, params, configs: Mapping[str, Mapping[str, Any]], features: tuple[str, ...],
    answers: tuple[Answer, ...], children: tuple[Call, ...],
    deferred: tuple[DeferredGrant, ...], temp: str, value_in: str | None,
    runtime: str | None)`.
    - `schema_version = 1`.
    - `__repr__` shows only `ticket_id` and `operation`.
  - `Effect(module, operation, params, value_file: str | None)`.
  - `RuntimeResult(ticket_id, outcome: Mapping[str, Any], value_file: str | None,
    child_runs: tuple[Mapping[str, Any], ...], effects: tuple[Effect, ...])`, with
    `schema_version = 1`.
  - `BatchRequest(size: int | None = None, close: bool = False)` and
    `BatchMessage(rows: int, value_file: str | None, done: bool)`.
- **Readers** ignore unknown fields and refuse other schema versions with `TICKET_VERSION` or
  `RESULT_VERSION`.

- [x] Step 1: Write the tests.
  - `test_ticket_round_trip`.
  - `test_ticket_repr_hides_params_and_answers`: a secret marker in params and in an answer
    is absent from `repr` and `str`.
  - `test_reader_ignores_unknown_fields`.
  - `test_reader_rejects_other_version`.
  - `test_call_key_is_order_independent`.
  - `test_result_round_trip_with_effects`.
  - `test_batch_request_has_only_size_and_close`.
- [x] Steps 2–5: Fail, implement, pass `uv run pytest tests/unit -q`, then commit
  `Add Ticket and RuntimeResult contracts`.

### Task 4: The planner and the `plan()` hook

**Files:** Create `src/debox/dispatch/planner.py`; Modify `src/debox/dispatch/handler.py`
(`plan`, `HandlerContext.dispatch_for`); Test: `tests/unit/dispatch/test_planner.py` (with a
fake `vault` and a fake `storage` module).

**Interfaces:**
- **Consumes:** Task 3's `Call`, `Answer`, `DeferredGrant`, `Ticket`.
- **Produces:**
  - `Handler.plan(cls, params: Params, planner: Planner) -> None`, a classmethod; the
    default does nothing.
  - `HandlerContext.dispatch_for(module: str, operation: str, value=None, **params)`: a
    child dispatch with `caller=module`. Only the module that provides the executor may call
    it; others get `NOT_EXECUTOR`.
  - `Planner(context: HandlerContext, *, run_id: str, temp_scope: str | None,
    dry_run: bool = False, explain: bool = False)`, plus the classmethod
    `Planner.for_explain(context) -> Planner`.
  - `Planner.plan(handler: type[Handler], params: Params) -> Plan`:
    - adds the base feature (the module name);
    - plans every field with `metadata["complete"] == "profile"` with `profile()`;
    - calls `handler.plan`.
  - `Plan(features, answers, children, deferred, staged, runtime: str | None,
    made_for: str | None)`, with
    `ticket(*, operation, params, configs, value_in) -> Ticket`.
  - **The planner's methods:**
    - `feature(name: str) -> None`.
    - `profile(name: str) -> Mapping[str, Any]`:
      - dispatches `vault.resolve` and then `vault.secret` as the plugin's module;
      - adds `<module>[<platform>]` for the registered spec whose `connector_configs` holds the
        platform;
      - in explain mode it skips `vault.secret`.
    - `ask(operation: str, **params) -> Mapping[str, Any]`: dispatches as the plugin's
      module and keeps the report as an `Answer`. In dry run, params with `write=True` raise
      `PLAN_WRITE_IN_DRY_RUN`.
    - `child(operation: str, **params) -> None`: refuses a main operation
      (`NOT_A_RUNTIME_OPERATION`), then plans the child recursively.
    - `defer(operation: str, *, path_under: str | None = None, allocate: Sequence[str] = (),
      **params) -> Mapping[str, str]`: allocates ids with `new_id()`. In dry run it records
      nothing and still returns ids.
    - `use_runtime(name: str, *, made_for: str | None = None) -> None`: names a runtime of
      its own for this call (pipelines, Task 49).
    - `stage`, `fetch_targets` and `download_targets`: Task 7.

- [x] Step 1: Write the tests.
  - `test_profile_field_planned_automatically`: an `oracle` profile on a fake spec with
    `connector_configs={"oracle": ...}` gives feature `fake[oracle]` and two answers.
  - `test_base_feature_always_added`.
  - `test_ask_runs_as_plugin_module`: the fake storage op records `caller == "fake"`.
  - `test_child_planned_recursively`: the child's answers and features are merged.
  - `test_child_main_operation_refused`.
  - `test_dry_run_records_no_deferred_and_refuses_write_asks`.
  - `test_explain_never_fetches_secrets`: the fake `vault.secret` is not called.
  - `test_defer_allocates_ids`.
  - `test_dispatch_for_refused_outside_executor_module`.
- [x] Steps 2–5: Fail, implement, pass `uv run pytest tests/unit -q`, then commit
  `Add the planner and the plan() hook`.

### Task 5: Grants, stand-ins, ticket runs, effects and the inline executor

**Files:**
- Create:
  - `src/debox/dispatch/executor.py` (`Executor`, `RuntimeCall`);
  - `src/debox/dispatch/grants.py` (`Grants`, `BufferedRunStore`);
  - `src/debox/dispatch/ticketrun.py` (`TicketRun`);
  - `src/debox/dispatch/apply.py` (`apply_result`);
  - `src/debox/dispatch/inline.py` (`InlineExecutor`);
  - `src/debox/testing.py` (`inline_session`).
- Modify:
  - `dispatcher.py` (routing, `grants=`, `session_id`);
  - `module.py` (`ModuleSpec.executor`);
  - `src/debox/core/tenant.py` (`TenantContext.for_runtime`);
  - `src/debox/runs/catalog.py` (`RunStore.imported`);
  - `session.py`;
  - `plugins/echo` (operations below).
- Test: `tests/unit/dispatch/test_routing.py`, `test_grants.py`, `test_inline.py`.

**Interfaces:**
- **Consumes:** Tasks 3 and 4.
- **Produces:**
  - **`Executor` protocol:** `execute(call: RuntimeCall) -> Outcome`,
    `next_batch(cursor_id: str, size: int | None) -> Outcome`,
    `close_cursor(cursor_id: str) -> Outcome`, `close() -> None`.
  - **`RuntimeCall(request: Request, handler: type[Handler],
    configs: Mapping[str, ModuleConfig])`.**
  - **`ModuleSpec.executor: Callable[[HandlerContext], Executor] | None = None`.** A second
    provider is refused with `EXECUTOR_EXISTS`.
  - **`Dispatcher(tenant, configs, run_store, *, grants: Grants | None = None)`:**
    - `session_id: str`, a ULID made at init;
    - a `runtime` operation goes to the executor, or fails with `NO_EXECUTOR` and the hint
      "use debox.session(), which registers runtimes";
    - with `grants` (worker mode) it runs in-process.
  - **`Grants.from_ticket(ticket)`,**
    `match(caller: str, operation: str, params: Mapping) -> Literal["child", "answer",
    "deferred"]`:
    - matching is exact on `Call.key()`, except a `path_under` grant. That matches
      `storage.write_file` with a `path` inside that folder (after normalising; `..` never
      matches) and a `staged` file inside the ticket's own temp scope;
    - anything else is `NOT_GRANTED`, and the hint names the operation and says
      "declare it in `<module>`'s plan()".
  - **Worker-mode child calls:**
    - an answer returns the stored report;
    - a deferred call records an `Effect` and returns `{"deferred": true, **ids}`.
  - **`BufferedRunStore`** keeps child-run records already sanitized with
    `core.params.sanitize`.
  - **`TenantContext.for_runtime(name, environment, temp: Path)`:** `catalog_path()` and
    `files_root` raise `NOT_GRANTED`.
  - **`TicketRun(ticket, modules: Sequence[ModuleSpec], value)`:**
    - `.result() -> RuntimeResult` for a plain call;
    - `.batch(size) -> BatchMessage` and `.close() -> RuntimeResult` for a cursor (Task 6).
  - **`apply_result(context, ticket, result) -> Outcome`:**
    - refuses a foreign `ticket_id` with `TICKET_MISMATCH`;
    - applies the effects in order through `dispatch_for(effect.module, ...)`;
    - a failed effect makes the outcome PARTIAL with that error;
    - puts each applied effect's report, in order, in `report["effects"]`;
    - records the child runs with `RunStore.imported(records, parent_run_id)`.
  - **`RunStore.imported(records: Sequence[Mapping[str, Any]], parent_run_id: str) -> None`**
    (`NullRunStore` ignores it).
  - **`InlineExecutor(context, modules)`:** plans, builds the ticket, runs `TicketRun` in
    this process and applies the result. Its temp folder is `tenant.temp/inline/<id>` until
    Task 11 switches it to `storage.temp_create`.
  - **`debox.testing.inline_session(tenant="t", *, modules=(), **configs) -> Session`:**
    - creates the tenant in the test's `DEBOX_HOME`;
    - registers the managing modules plus `modules`;
    - registers a stand-in module named `runtimes` whose executor is `InlineExecutor`.
  - **Echo operations (all `runs_in="runtime"`):**
    - `echo.ask_path(scope)` plans `ask storage.path`;
    - `echo.register(name)` plans `defer artifacts.register`;
    - `echo.sneak(operation)` calls an operation it didn't plan;
    - `echo.nested(text)` plans `child echo.say`;
    - `echo.secret(profile)` returns the length of the profile's secret.

- [x] Step 1: Write the tests.
  - `test_runtime_op_without_executor_refused`.
  - `test_inline_echo_round_trip_records_run`.
  - `test_child_not_in_ticket_not_granted_with_hint`.
  - `test_answer_returned_from_ticket_exactly`: other params give `NOT_GRANTED`.
  - `test_deferred_write_applied_after_call_in_order`.
  - `test_deferred_path_under_matches_only_inside_folder`: `out/a.csv` matches;
    `out/../x` and `other/a.csv` don't.
  - `test_failed_effect_makes_partial`.
  - `test_child_runs_recorded_under_parent`.
  - `test_foreign_result_refused`: `TICKET_MISMATCH`.
  - `test_runtime_tenant_cannot_open_catalog`.
  - `test_no_secret_in_result_runs_or_errors`: a fake vault secret marker.
- [x] Steps 2–5: Fail, implement, pass `uv run pytest tests/unit plugins/echo -q`, then
  commit `Run tickets through stand-ins with an inline executor`.

### Task 6: Fetch verbs and cursors

**Files:**
- Create `src/debox/dispatch/fetch.py` (`FetchConfig`, `FetchHandler`) and
  `src/debox/api/cursor.py` (`Cursor`).
- Modify:
  - `src/debox/dispatch/{dispatcher,ticketrun,inline}.py`;
  - `src/debox/session.py` (fetch results, cursor bookkeeping);
  - `src/debox/cli/main.py` (`fetch-many` paging);
  - `plugins/echo` (`echo.rows`).
- Test: `tests/unit/dispatch/test_fetch.py`, `tests/unit/api/test_cursor.py`,
  `tests/unit/cli/test_cli.py`.

**Interfaces:**
- **Consumes:** Task 5 (`Executor`, `TicketRun`, `InlineExecutor`).
- **Produces:**
  - **`FetchConfig(ModuleConfig)`:** `max_rows: int = 1_000_000`, `fetch_size: int = 10_000`.
  - **`FetchHandler(Handler)`:**
    - class attributes `module`, `source_cls: type[Params]`;
    - abstract `batches(self, params, context) -> Iterator[pyarrow.RecordBatch]`;
    - when there are no rows it yields one empty batch with the schema;
    - closing the generator cancels the source.
  - **`FetchHandler.verbs() -> tuple[type[Handler], type[Handler], type[Handler]]`** makes
    `<module>.fetch_one`, `fetch_many` and `fetch_all`, all with `runs_in="runtime"`,
    `safety_tier="S0"` and `returns_value=True`:
    - `fetch_many` adds `size: int | None = None` (default: the module's `fetch_size`);
    - `fetch_all` adds `max_rows: int | None = None`, `to: str | None = None`,
      `mode="append"`, `keys: tuple[str, ...] = ()`;
    - all three add `allow_classification=None`;
    - `fetch_all` at `max_rows` is PARTIAL with `TRUNCATED`, and the hint names `fetch_many`
      and `to=`.
  - **`Handler.returns_value: ClassVar[bool] = False`.** When True, `Session.run` returns the
    value (an Arrow table, or a `Cursor`) instead of `Rows` or `Item`.
  - **`Dispatcher.next_batch(cursor_id: str, size: int | None = None) -> DispatchResult`** and
    **`Dispatcher.close_cursor(cursor_id) -> DispatchResult`** go to the executor and are not
    recorded as runs (see the design, "Cursors (`fetch_many`)": `next_batch` and `close_cursor`).
    An unknown id gives `CURSOR_NOT_FOUND`.
  - **The cursor's run** is recorded when it opens and finished when it closes, with metrics
    `rows` and `batches`.
  - **`Cursor`:** `fetch_many(size=None)`, `fetch_one()`, `fetch_all()` (each returns a
    `pyarrow.Table`), `close()`, a context manager, `__del__` → `close()`, and
    `_repr_html_`. `Session.close()` closes open cursors.
  - **CLI:** in a terminal, `debox <module> fetch-many` shows `size` rows and asks
    "more? [y/N]". With `--json` or outside a terminal it returns the first batch only.
  - **`echo.rows(n: int, batch: int = 3)`:** a `FetchHandler` that counts opens and closes in
    its report.

- [x] Step 1: Write the tests.
  - `test_fetch_all_truncates_partial_with_hint`.
  - `test_fetch_one_closes_source_and_keeps_columns_when_empty`.
  - `test_fetch_many_returns_successive_batches_until_empty`.
  - `test_cursor_fetch_one_and_fetch_all_continue_position`.
  - `test_cursor_close_applies_effects_and_finishes_one_run`.
  - `test_cursor_gc_closes` (Review Focus 3): `del cur; gc.collect()` closes the source and
    finishes the run.
  - `test_session_close_closes_open_cursors`.
  - `test_unknown_cursor_id_refused`.
  - `test_cli_fetch_many_non_tty_first_batch_only`.
- [x] Steps 2–5: Fail, implement, pass `uv run pytest tests/unit plugins/echo -q`, then
  commit `Add fetch verbs and DB-API-style cursors`.

### Task 7: `FileSource`, `FileTarget`, format options and the planner's file helpers

**Files:** Create `src/debox/dispatch/files.py`; Modify `src/debox/dispatch/planner.py` and
`src/debox/cli/main.py` (the `DIR/NAME` split); Test: `tests/unit/dispatch/test_files.py`.

**Interfaces:**
- **Produces:**
  - **`FileSource(Params)`:**
    - fields: `scope: str | None = None`, `dir: str = ""`, `name: str | None = None`,
      `outside: str | None = None`,
      `format: Literal["csv","json","jsonl","parquet","xlsx","xml"] | None = None`,
      `columns: tuple[str, ...] | None = None`, `csv`, `excel`, `json` and `xml` option blocks
      (default empty), `add_file_column: str | None = None`;
    - `source_format() -> str`, from `format` or the extension;
    - `check()`: either `scope` and `name`, or `outside`; an option block for another format
      is refused. Both give `INVALID_PARAMS`.
  - **`FileTarget(Params)`:** `to_scope: str`, `to_dir: str = ""`, `to_name: str | None = None`,
    `if_exists: Literal["fail","overwrite","skip"] = "fail"`, `dry_run: bool = False`.
  - **Option classes** (frozen `Config`):
    - `CsvOptions(delimiter=",", quote='"', header=True, encoding="utf-8", skip_rows=0,
      null_values=("",))`;
    - `ExcelOptions(sheet=None, header_row=1, range=None)`;
    - `JsonOptions(records=None)`;
    - `XmlOptions(records)`;
    - `ParquetOptions(compression="zstd")`.
  - **Templates:**
    - `fill_dir_template(to_dir, *, run_id, now) -> str` fills `{date}` (YYYY-MM-DD),
      `{time}` (HHMMSS) and `{run_id}`;
    - `fill_name_template(to_name, *, source_name, run_id, now) -> str` also fills `{name}`,
      `{stem}` and `{ext}`;
    - an unknown placeholder is `INVALID_PARAMS`, listing the valid ones.
  - **`safe_name(raw: str) -> str`:**
    - keeps the last path segment;
    - replaces `<>:"/\|?*` and control characters with `_`;
    - refuses with `INVALID_NAME` a name that is empty, reserved (Windows' device names,
      any case, any extension: the one list, `debox.core.names.WINDOWS_RESERVED`) or longer
      than 255.
  - **Planner helpers:**
    - `fetch_targets(params)`: when `to` is set, `child("dataset.write", table=to, mode=mode,
      keys=keys)`.
    - `download_targets(params: FileTarget, *, classification) -> str`:
      - `ask("storage.show", scope=to_scope)`; a missing scope gives `SCOPE_NOT_FOUND` with
        the hint `debox storage create`;
      - unless dry run, `defer("storage.write_file", scope=to_scope, path_under=<filled
        to_dir>, overwrite=..., classification=<the source's level>,
        allow_classification=...)`, so storage's own classification gate runs in main;
      - returns the filled `to_dir`.
    - `stage(path: str) -> str`: unless explain or dry run, dispatches `storage.copy_in` into
      the call's temp scope; returns the path inside it.
  - **`download_report(outcome) -> list[dict]`:** one row per file, built from the
    `storage.write_file` effect reports. Each row holds the source name, `to_scope`,
    `to_dir`, `to_name`, size, SHA-256 and `written|overwritten|skipped`. `apply_result`
    puts it in the report of every call that wrote files (a `download` included) as `files`.
  - **CLI:** a single `DIR/NAME` positional for a `FileSource` is split at the last `/`.

- [x] Step 1: Write the tests.
  - `test_file_source_needs_scope_name_or_outside`.
  - `test_options_block_for_other_format_refused`.
  - `test_format_from_extension`.
  - `test_dir_template_filled_at_plan_time`.
  - `test_name_template_unknown_placeholder_refused`.
  - `test_safe_name_cases` (parametrized):
    - `"../../etc/passwd" -> "passwd"`;
    - `"a:b.csv" -> "a_b.csv"`;
    - `"CON.txt"`, `""` and 300 characters → `INVALID_NAME`.
  - `test_download_targets_grant_folder_and_classification`.
  - `test_download_targets_dry_run_defers_nothing`.
  - `test_stage_skipped_on_explain_and_dry_run`.
  - `test_cli_splits_dir_name`.
- [x] Steps 2–5: Fail, implement, pass `uv run pytest tests/unit -q`, then commit
  `Add FileSource, FileTarget, format options and planner file helpers`.
- [x] Step 6: Open **PR 4.2**.

### PR 4.3: the worker

### Task 8: The channel and `python -m debox.worker` for one call

**Files:**
- Create:
  - `src/debox/dispatch/channel.py`;
  - `src/debox/dispatch/values.py`;
  - `src/debox/worker/{__init__,__main__}.py`.
- Modify `plugins/echo`: `echo.say(shout=True)` prints to stdout; `echo.env()` reports the
  names of its environment variables; `echo.stdin()` reports what `input()` and
  `sys.stdin.read()` return (EOF in a runtime: descriptor 0 is the null device).
- Test: `tests/unit/worker/test_worker.py`. It spawns `sys.executable -m debox.worker` from
  the dev environment.

**Interfaces:**
- **Consumes:** Task 3's contracts, Task 5's `TicketRun`.
- **Produces:**
  - **Framing:** `write_frame(stream, kind: Literal["ticket","request","batch","result"],
    payload: bytes) -> None` and `read_frame(stream) -> tuple[str, bytes]`, length-prefixed.
  - **`WorkerChannel(process)`:** `send_ticket(ticket)`,
    `receive() -> BatchMessage | RuntimeResult`, `request(req: BatchRequest)`.
    - A process that exits without a result gives `RUNTIME_CRASHED`, with the exit code and
      the hint `debox runtimes check NAME, then debox runtimes reset NAME`.
    - A second result frame gives `TICKET_MISMATCH`.
  - **Values:** `write_value(value, folder: Path) -> str` writes an Arrow IPC file and returns
    the name; `read_value(path: Path) -> pyarrow.Table` reads it memory-mapped.
  - **The worker's `main(argv=None) -> int`:**
    - reads exactly one ticket frame, and closes stdin unless the call opens a cursor;
    - checks the schema version (`TICKET_VERSION`) and the debox version (`RUNTIME_STALE`);
    - saves the real stdout for frames, then `os.dup2(2, 1)` and `sys.stdout = sys.stderr`;
    - registers the modules of the ticket's operation and children (from `debox.modules`
      plus the plugin specs);
    - runs `TicketRun`, writes values into `ticket.temp` and sends the result frame;
    - exits 0 once a result is sent;
    - `--self-test` imports every installed feature's drivers and prints the versions (used
      by `storage.env_check`).
  - **Carried from the PR 4.2 review:** a `{date}` / `{time}` in `to_dir` is filled with the
    plan's time, not the runtime's clock. The planner fixes one time per plan
    (`Planner.planned_at`, main's local time with its UTC offset); `Ticket.planned_at` carries
    it (schema 1, optional); every request in the runtime gets `Request.planned` (the plan's
    run id and time); `files.planned_dir`, `planned_name` and `planned_path` fill the target as planned.

- [x] Step 1: Write the tests.
  - `test_worker_runs_echo_and_returns_envelope`.
  - `test_plugin_print_does_not_corrupt_channel`.
  - `test_worker_refuses_other_ticket_version`.
  - `test_worker_stale_debox_version`.
  - `test_worker_value_written_as_ipc_in_temp`.
  - `test_exit_without_envelope_is_crash`.
  - `test_ticket_never_written_to_disk`: after a run, no file under `tmp_path` contains the
    ticket's secret marker.
  - The carried fix: `test_a_date_folder_planned_before_midnight_is_granted_after_it`.
- [x] Steps 2–5: Fail, implement, pass `uv run pytest tests/unit/worker tests/unit/dispatch -q`,
  then commit `Add the worker process and its channel`.

### Task 9: Worker cursors

**Files:** Modify `src/debox/worker/__main__.py` and `src/debox/dispatch/channel.py`; Test:
`tests/unit/worker/test_worker_cursor.py`.

**Interfaces:**
- **Consumes:** Task 6's `TicketRun.batch` and `.close`, Task 8's channel.
- **Produces:**
  - **For a `fetch_many` ticket,** the worker:
    - sends the first `batch` frame and keeps stdin open;
    - answers each `request` frame with the next batch;
    - on `close`, on an empty source, or on stdin EOF, sends the final `result` frame and
      exits.
  - **The idle timeout is main's job** (Task 15).

- [x] Step 1: Write the tests.
  - `test_worker_cursor_batches_then_final_envelope`.
  - `test_worker_closes_cursor_on_stdin_eof`.
  - `test_request_grants_nothing`: a request frame with extra fields is read as size only,
    and `echo.rows` can't make a call it didn't plan.
  - `test_fetch_one_worker_exits_without_cursor`.
- [x] Steps 2–5: Fail, implement, pass, and commit `Serve cursors from the worker`.
- [x] Step 6: Open **PR 4.3**.

### PR 4.4: storage for runtimes

### Task 10: The `runtime`, `store` and `temp` kinds, and separation from projects

**Files:** Modify `src/debox/storage/{scopes,catalog,handlers}.py` (a migration adds
`made_for` and `session_id` to `scopes`); Test: `tests/unit/storage/test_env_kinds.py`.

**Interfaces:**
- **Produces:**
  - `SEALED_KINDS = ("project", "lake", "runtime", "store", "temp")` and
    `RESERVED_KINDS = ("runtime", "store", "temp")`.
  - **A top-level `storage.create` of a reserved kind** gives `KIND_RESERVED`; for `runtime`,
    the hint is `debox runtimes create NAME`.
  - **Only `caller == "runtimes"`** creates `runtime` scopes (`runtimes/<name>`) and the
    `store` scope (`runtimes/store`).
  - **`ENV_MANAGED`:** `storage.path(write=True)`, `write_file`, `mkdir`, `copy_in` and
    `trash` on a runtime or the store, unless the caller is `runtimes` (trash) or storage's own
    environment operations.
  - **`NOT_A_PROJECT`:** `storage.run`, `storage.notebook` and `storage.approve_secrets` on any
    scope that is not a project.
  - `ListParams.kind` gains `runtime`, `store` and `temp`.

- [x] Step 1: Write the tests.
  - `test_top_level_create_runtime_refused_with_hint`.
  - `test_runtimes_creates_runtime_and_store`.
  - `test_user_write_into_runtime_refused_env_managed`.
  - `test_project_ops_refuse_runtime`.
  - `test_list_and_show_runtime`.
  - `test_only_runtimes_trashes_runtime`.
- [x] Steps 2–5: Fail, implement, pass `uv run pytest tests/unit/storage -q`, then commit
  `Add runtime, store and temp scope kinds`.

### Task 11: Temp scopes, the session sweep, `storage.doctor` and `debox doctor`

**Files:**
- Create `src/debox/storage/temp.py` and `src/debox/cli/doctor.py`.
- Modify the storage handlers, `src/debox/session.py` and `src/debox/dispatch/inline.py`.
- Test: `tests/unit/storage/test_temp.py`, `tests/unit/cli/test_doctor.py`.

**Interfaces:**
- **Consumes:** Task 5's `Dispatcher.session_id`, Task 10's kinds.
- **Produces (hidden, child-only operations; top level gets `CHILD_ONLY`):**
  - **`storage.temp_create(purpose: str, session: str) -> {scope, path}`:**
    - folder `tenants/<t>/temp/scopes/<id>/` at 0700;
    - a row of kind `temp` with `made_for` (the caller) and `session_id`.
  - **`storage.temp_discard(scope: str)`:** deletes the folder and the row. A file that is
    busy on Windows (winerror 32) keeps both, marks the row `discard_failed`, and warns
    `TEMP_BUSY`.
  - **`storage.temp_sweep(session: str, closing: bool = False)`:**
    - the first call takes the session's lock `temp/sessions/<session>.lock` (an OS file lock
      held until the storage handler shuts down);
    - it discards the session's own temp scopes, plus those of sessions whose lock nobody
      holds.
  - **`storage.copy_in`** into a temp scope is allowed when the caller made it (for
    `planner.stage`).
  - **`storage.doctor()` (S0):** temp scopes whose discard failed, with the fix "close the
    session that holds it; the next debox command sweeps it".
  - **The session** calls `temp_sweep` after it opens, and `temp_sweep(closing=True)` before
    it closes.
  - **`InlineExecutor`** creates and discards its temp scope through these operations.
  - **`debox doctor`:** runs every registered `<module>.doctor` operation, prints one summary
    with fixes, and exits 5 when anything is found.

- [x] Step 1: Write the tests.
  - `test_temp_create_layout_and_row`.
  - `test_temp_create_refused_top_level`.
  - `test_discard_on_value_release`: the inline executor's value is dropped, then
    `gc.collect()` removes the folder.
  - `test_discard_busy_file_left_for_sweep` (Review Focus 4): monkeypatch the delete to raise
    `PermissionError` with winerror 32; no exception reaches the caller.
  - `test_sweep_discards_gone_session_keeps_open_one`: a second process holds the other
    lock.
  - `test_session_sweeps_on_open_and_close`.
  - `test_doctor_lists_failed_discards`.
  - `test_debox_doctor_aggregates`.
- [x] Steps 2–5: Fail, implement, pass `uv run pytest tests/unit/storage tests/unit/cli
  tests/unit/dispatch -q`, then commit `Add temp scopes, the session sweep and debox doctor`.

### Task 12: `storage.write_file` takes staged files, plus `if_exists`

**Files:** Modify `src/debox/storage/handlers.py` (`WriteParams`, `WriteFileParams`); Test:
`tests/unit/storage/test_owned.py`.

**Interfaces:**
- **Produces:**
  - `WriteParams.overwrite` becomes `if_exists: Literal["fail","overwrite","skip"] = "fail"`
    (`write_parquet` too, until Task 24 removes it).
  - **`WriteFileParams.staged: str | None`** (internal): a file inside a temp scope, moved into
    place with `os.replace`. A path outside every temp scope gives `NOT_STAGED`.
  - **The report:** `path`, `size`, `sha256`, and `action` (`written`, `overwritten` or
    `skipped`).
  - **On Windows and macOS,** an existing name that differs only in case counts as existing.
  - **`if_exists="fail"`** gives `FILE_EXISTS`, naming the file.

- [x] Step 1: Write the tests.
  - `test_staged_file_moved_into_place`.
  - `test_staged_outside_temp_refused`.
  - `test_if_exists_fail_names_file`.
  - `test_if_exists_skip_reports_skipped`.
  - `test_case_collision_counts_as_exists` (case-insensitive file systems only).
  - `test_report_has_size_and_sha256`.
- [x] Steps 2–5: Fail, implement, pass `uv run pytest tests/unit/storage -q`, then commit
  `Let storage.write_file move staged files and choose if_exists`.
- [x] Step 6: Open **PR 4.4** (Tasks 10–12). Task 13 is large enough for its own review, so it
  ships as **PR 4.4b**.

### Task 13: Environment operations

**Files:**
- Create:
  - `src/debox/storage/envs.py` (the operations) and `src/debox/storage/envdef.py` (a
    runtime's definition: `runtime.toml`, features, the generated `pyproject.toml`);
  - `src/debox/storage/uv.py` (`UvRunner`, `SubprocessUv`);
  - `src/debox/storage/wheels.py`, which ports the wheel fetch from
    `toolkit/src/debox_kit/runtimes.py` and does not import the toolkit.
- Modify the storage handlers.
- Test: `tests/unit/storage/test_envs.py`, with a `FakeUv` that records arguments and returns
  scripted results.

**Interfaces:**
- **Produces:**
  - **`UvRunner` protocol:**
    `run(args: Sequence[str], *, cwd: Path, env: Mapping[str, str]) -> UvResult(code: int,
    stderr_tail: str, stdout_tail: str | None)`. `stdout_tail` is None when a terminal showed
    the program's output, else its end. Storage's config may inject one; tests inject `FakeUv`.
  - **`runtime.toml`:** `features`, `packages`, `expires_after_days`, `built_at`,
    `python = "3.12"`, `source` (the checkout path) and `plugin_hashes` (the SHA-256 of each
    installed plugin's `pyproject.toml`).
    - `read_runtime_toml(path) -> RuntimeDef` and `write_runtime_toml(path, RuntimeDef)`.
  - **The operations** (all hidden; `caller == "runtimes"` only, otherwise `SCOPE_OWNED`,
    except that storage's own operations call `env_fetch` as a child run; each refuses a
    non-runtime scope with `NOT_A_RUNTIME`):
    - **`storage.env_fetch(store, features, packages=(), runtime=None, refresh=False)`:**
      - exports pinned requirements with hashes for the features from the workspace lock
        (`uv export --frozen`);
      - resolves from the store first; `refresh=True` asks the index first (newer releases of
        packages without an exact `==` version), which `env_reset` and an `env_add` of such a
        package set;
      - downloads the missing wheels into `wheels/`, checking each hash;
      - includes the build backend (hatchling, editables);
      - records the users in `store.toml` (`runtime`, when given) and reports the build
        backend's wheels it needed (`build_wheels`);
      - merges the markers of a version debox and a plugin both pin (`(m1) or (m2)`).
    - **`storage.env_add(scope, features=(), packages=(), expires_after_days=None)` and
      `env_remove(scope, features=(), packages=())`:**
      - update `runtime.toml` and the generated `pyproject.toml` (debox and plugins as
        editable path installs from the checkout, locked for this system only:
        `[tool.uv] environments` from main's `sys_platform`, `platform_machine` and
        `implementation_name`);
      - `env_remove` rebuilds a stale runtime (`envdef.drift`: another `source`, or other
        `plugin_hashes`) instead of running `uv remove`; `env_add` with nothing new builds a
        runtime whose venv is gone;
      - `env_add` fetches what's missing first, as a child call;
      - `env_add` refuses `expires_after_days` below 1 (`INVALID_PARAMS`);
      - run `uv add` or `uv remove` with `--offline --no-index --find-links <store>/wheels`;
      - set `UV_CACHE_DIR=<store>/.uv-cache`, and `UV_NO_CONFIG=1` (every uv run storage
        makes: no user `uv.toml`);
      - a store another process holds after the install is a `STORE_USERS_STALE` warning.
    - **`storage.env_sync(scope)`, `storage.env_reset(scope, dry_run=False)`** (checks and
      fetches first, then keeps only `runtime.toml` and rebuilds; a busy file is
      `RESOURCE_BUSY` with the runtime's own hint), **`storage.env_check(scope)`** (the worker's
      `--self-test`; stale versions, `source` and `plugin_hashes` give `RUNTIME_STALE`),
      **`storage.env_test(scope, plugin)`** (`pytest -m "not integration"` on the plugin's tests
      from the checkout; a stale runtime is refused with `RUNTIME_STALE`).
    - **`storage.env_spawn(scope, argv, temp) -> value: subprocess.Popen`:**
      - `temp` is the call's temp scope (`storage.temp_create` for the runtimes module, this
        session);
      - starts the venv's Python isolated (`-I`) with `argv`, stdin and stdout as pipes;
      - environment: the `ENV_ALLOW` names from `storage/configs.py`, plus
        `TEMP`/`TMP`/`TMPDIR` set to the call's temp scope, and no `DEBOX_*`;
      - a vanished temp folder gives `TEMP_SCOPE_GONE`, a Python that can't start
        `SPAWN_FAILED`.
  - **Mapped failures:**
    - a resolution conflict gives `ENV_CONFLICT`, naming the features;
    - no network or a missing wheel gives `PACKAGES_UNAVAILABLE`, with the hint
      `debox runtimes fetch FEATURES` and `HTTPS_PROXY` / `UV_INDEX_URL`;
    - Windows error 206 or "path too long" gives `PATH_TOO_LONG`, with the hint to enable
      long paths or use a shorter `DEBOX_HOME`.

- [x] Step 1: Write the tests.
  - `test_env_ops_refused_for_other_callers`.
  - `test_env_ops_refuse_project`.
  - `test_env_add_runs_offline_from_store`: the args hold `--offline`, `--no-index` and
    `--find-links`.
  - `test_env_add_fetches_missing_first_as_child`.
  - `test_resolution_conflict_maps_env_conflict`.
  - `test_offline_maps_packages_unavailable_with_hint`.
  - `test_env_reset_keeps_only_runtime_toml`.
  - `test_env_spawn_env_is_clean`.
  - `test_long_path_failure_maps_path_too_long` (Review Focus 5).
  - `test_runtime_toml_round_trip`.
- [x] Steps 2–5: Fail, implement, pass `uv run pytest tests/unit/storage -q`, then commit
  `Add storage environment operations for runtimes`.
- [x] Review fixes (review of 66ea0bd): store-first resolution with `refresh`, `-I` for the
  runtime's Python, `expires_after_days` of 1 or more, wheel names that can't hold a path,
  build-wheel users from the runtime's own fetch, recorded hashes checked, `env_reset`
  fetches before it deletes, `TEMP_SCOPE_GONE`, `TESTS_FAILED` names where the output is,
  `envdef.py` split out, and tests for the untested failure paths.
- [x] Final review fixes (review of 1daf3bf): `environments` in the generated project (and uv's
  "there are no versions of" maps to `PACKAGES_UNAVAILABLE`), with a hermetic real-uv test;
  one staleness check (`envdef.drift`) for `env_check`, `env_remove` and `env_test`; merged
  markers; `STORE_USERS_STALE` for a busy store after an install; `UV_NO_CONFIG=1`; redaction
  of `name=URL` indexes (not `NO_PROXY`); options refused in packages; `PATH_TOO_LONG` from
  `env_check`; the busy-`.venv` hint of `env_reset`; the pytest hint of `env_test`.
- [x] Step 6: Open **PR 4.4b** (Task 13).

### PR 4.5: the `runtimes` module

### Task 14: Catalog, config, plugin catalog, runtimes made by hand

**Files:** Create `src/debox/runtimes/{__init__,catalog,configs,plugins,handlers}.py`;
Modify `src/debox/modules.py`; Test: `tests/unit/runtimes/test_manual.py`,
`test_plugin_catalog.py` (fake storage environment operations).

**Interfaces:**
- **Produces:**
  - **`RuntimesConfig(ModuleConfig)`:** `default="default"`, `auto_install=True`,
    `auto_create=True`, `busy_wait_s=60`, `cursor_idle_s=600`, `keep_unused_days=30`,
    `expire_after_days: int | None = None`.
  - **`RuntimeCatalog`** (`catalogs/runtimes.sqlite`), table `runtimes`. Rows are read as a
    frozen `RuntimeRow` dataclass with the same fields:
    - name, scope;
    - status (`building|ready|broken|expired`);
    - `made_by` (`auto|manual|pipeline`) and `made_for` (`pipeline:<name>` or null);
    - features and packages (JSON), debox_version;
    - built_at, expires_at, created_at, last_used_at;
    - last_error_code.
  - **`plugin_catalog(checkout: Path, *, internal=False) -> Catalog`** (iterates its
    `ProcessorInfo`s; one whose `pyproject.toml` is broken is left out, in `broken`, and
    warns `BAD_PROCESSOR`; only installing that one fails):
    - `ProcessorInfo(name, kind: Literal["plugin","kit"], title, summary,
      features: Mapping[str, str], tags)`;
    - plugins come from `plugins/*/pyproject.toml [tool.debox]`, and kits from `toolkit/tools`
      and `toolkit/utils` `[tool.kit]`, read with `tomllib`;
    - a kit's feature is `toolkit[<kit>]`.
  - **Operations:**
    - `runtimes.plugins` (S0);
    - `runtimes.create(name, features=(), expires_after: int | None = None)` (S1):
      `storage.create(kind="runtime")`, `env_add`, then registers a `runtime` artifact;
    - `runtimes.install(name, features=(), kit=(), package=())` and `runtimes.uninstall`
      (S1);
    - `runtimes.list` (S0) and `runtimes.show(name)` (S0), which marks packages not in the
      lock "not pinned".
  - **An unknown feature or kit** gives `FEATURE_UNKNOWN` with close names.
  - `ModuleSpec(name="runtimes", owns_scope=True, artifact_types=("runtime",))`.

- [x] Step 1: Write the tests.
  - `test_create_registers_scope_and_artifact`.
  - `test_install_feature_marks_runnable`.
  - `test_install_kit_maps_to_toolkit_feature`.
  - `test_install_package_marks_nothing_and_not_pinned`.
  - `test_unknown_feature_hint`.
  - `test_plugins_lists_features_and_kits`.
  - `test_all_changes_go_through_storage`: `subprocess.Popen`, `os.system` and
    `os.startfile` are monkeypatched to raise; the fake storage records every operation; the
    `DEBOX_HOME` tree and the checkout are unchanged apart from the module's own catalogs. A
    static check: `debox.runtimes` imports no `subprocess`, `shutil` or `os.system`.
- [x] Steps 2–5: Fail, implement, pass `uv run pytest tests/unit/runtimes -q`, then commit
  `Add the runtimes module: catalog and runtimes made by hand`.

### Task 15: Selection, auto install, expiry, locks and the runtime executor

**Files:** Create `src/debox/runtimes/{select,locks,executor}.py`; Modify
`src/debox/runtimes/__init__.py` (`executor=`); Test: `tests/unit/runtimes/test_select.py`,
`test_executor.py`. Fake storage environment operations; `env_spawn` returns a fake process
that runs `TicketRun` on a thread over OS pipes.

**Interfaces:**
- **Consumes:** Tasks 4–9, 11–14.
- **Produces:**
  - **`select(features: frozenset[str], rows: Sequence[RuntimeRow], *, default: str,
    now: datetime) -> Choice(name: str, install: tuple[str, ...], create: bool)`**, in the
    spec's order:
    - a ready, unexpired runtime that matches main's version and has every feature;
      `made_by == "pipeline"` is never chosen;
    - prefer `default`, then the fewest extra features, then the most recently used;
    - else add the missing features to `default`, which the first runtime call creates with
      nothing but debox;
    - on `ENV_CONFLICT`, create `auto-<8 hex of sha256(sorted features)>`;
    - `PACKAGES_UNAVAILABLE` never creates one.
  - **A dedicated runtime** (`Plan.runtime` from `planner.use_runtime`):
    - with `made_for` set, it is created with exactly the plan's features
      (`made_by="pipeline"`), and missing features are added;
    - without it, the named runtime must have every feature, or the call fails with
      `FEATURE_MISSING`.
  - **`RuntimeExecutor(context)`, one call:**
    1. `storage.temp_create`;
    2. plan;
    3. select, and ensure the runtime:
       - `env_add`, or create;
       - `env_reset` when an expired `default` or pipeline runtime is used, or when
         `runtime.toml`'s `source` is another checkout;
       - `env_sync` when the debox version or a plugin hash differs;
    4. `env_spawn(scope, argv=[-m, debox.worker], temp=<the temp scope from step 1>)`, send
       the ticket, receive;
    5. `apply_result`;
    6. read the value with `weakref.finalize(value, temp_discard)`.

    The report adds `runtime` and `installed`, which are also the handler's `history_keys`
    with `ticket_id`.
  - **Locks (`locks.py`):** calls hold a shared lock on the runtime, and an open cursor holds
    it until it closes. Changes take an exclusive lock and wait up to `busy_wait_s` before
    `RUNTIME_BUSY`. A `building` row whose builder
    lock is free is recovered as broken, then reset.
  - **Progress on stderr:** `runtime <name>: installing <features> (first use)`, and the
    reason for a rebuild.
  - **Auto flags:** with `auto_install` or `auto_create` off, the call fails with
    `FEATURE_MISSING` and the exact `debox runtimes install ...` command.
  - **Ctrl-C** kills the worker, records the run as cancelled and discards the temp scope.
  - **Cursors:** a cursor that gets no request for `cursor_idle_s` is closed by a timer, and
    its effects are applied.
  - **Expiry after create:** a later command must be able to set (or clear) a runtime's
    expiry. A failed `runtimes create` keeps the runtime without the `--expires-after` it
    asked for (its hint says so), and `runtimes install` passes `expires_after_days=None`
    (Task 14), so today nothing can set it afterwards. For example
    `runtimes install NAME --expires-after DAYS`, passed on to `env_add`.

- [x] Step 1: Write the tests.
  - `test_select_prefers_default_then_fewest_then_recent`.
  - `test_select_skips_expired_stale_and_pipeline_runtimes`.
  - `test_missing_features_added_to_default`.
  - `test_conflict_creates_auto_runtime_named_by_hash`.
  - `test_packages_unavailable_fails_without_new_runtime`.
  - `test_auto_install_off_feature_missing_hint`.
  - `test_expired_default_rebuilt_with_progress`.
  - `test_dedicated_runtime_created_with_plan_features_only`.
  - `test_concurrent_first_calls_build_default_once` (Review Focus 1): two threads, one
    `env_add`.
  - `test_interrupted_build_recovered` (Review Focus 2).
  - `test_busy_runtime_change_times_out`.
  - `test_plugin_pyproject_change_triggers_sync`.
  - `test_crashed_worker_runtime_crashed_hint`.
  - `test_ctrl_c_kills_worker_and_cancels_run`.
  - `test_idle_cursor_closed_and_effects_applied`.
  - `test_abandoned_cursor_frees_runtime` (Review Focus 3).
  - `test_history_has_runtime_and_ticket_id_not_ticket`.
  - `test_expiry_set_after_a_failed_create`.
- [x] Steps 2–5: Fail, implement, pass `uv run pytest tests/unit/runtimes tests/unit/dispatch
  -q`, then commit `Select, build and run in runtimes through storage`.

**Built in three parts.** *15a landed* (commit `Select and build runtimes through storage`):
`select.py`, `locks.py` and `ensure.py`, whose `ensure_runtime(context, features, *,
runtime=None, made_for=None) -> Ready(row, lock, installed, warnings)` is the executor's step 3,
returning the runtime held by a use lock (`Ready.lock`, released once); `runtimes install
--expires-after DAYS` (`env_add` now takes `0` to clear the expiry); and `debox.core.locks`
(`try_lock`, moved out of storage). It has the first 12 tests above and
`test_expiry_set_after_a_failed_create` (`test_select.py`), plus `test_locks.py` (threads and
processes). Its decisions are in the design, "Settled when it was built (Task 15a)".

*15b landed* (commit `Run calls in runtimes through the worker`, after its carries):
`executor.py` (`RuntimeExecutor(context)`, wired as the runtimes module's `executor=`) runs a
call that opens no cursor: the temp scope, the plan, `ensure_runtime`, `env_spawn` of the
worker, one ticket and one result over the channel, `apply_result`, then the value, which
holds its temp scope (`debox.dispatch.calls.TempScopes`, shared with the inline executor).
`Ready.lock` is released in a `finally`. The report gains `runtime`, `installed` and
`ticket_id`, and history keeps them for every executed call (`EXECUTOR_HISTORY_KEYS`). A
crashed worker is `RUNTIME_CRASHED`; Ctrl-C kills the worker and cancels the run. Its tests
are `test_crashed_worker_runtime_crashed_hint`, `test_ctrl_c_kills_worker_and_cancels_run`
and `test_history_has_runtime_and_ticket_id_not_ticket` (`test_executor.py`, with a fake
worker process running the real `serve` loop, and one real `python -m debox.worker`). The
carries from the earlier reviews landed with it: a Session closes when dropped, never inside
another call (`close_dropped`); `value_path` refuses NUL; `Grants.use` takes a lock;
`storage.procs` starts the worker in a job object (Windows) or a session (POSIX) so `kill()`
reaches the real Python behind a venv launcher; the channel bounds every wait
(`WORKER_NOT_EXITED`) and kills a worker whose channel fails; the worker loop is
`serve(channel_in, channel_out)`, its stderr is copied to main's, and `DEBOX_DEBUG` reaches it
as `--debug`; tickets name main's plugin versions; and `ensure_runtime` checks drift before
the change lock. The decisions are in the design, "Settled when it was built (Task 15b)".

*15c landed* (commit `Keep a fetch_many cursor open in its runtime's worker`, after its
carries): a cursor in a runtime keeps its worker, its `Ready.lock` and its temp scope until it
closes. `next_batch` is one request and one batch over the same channel, and every close
applies the final result in main, stops the worker, frees the runtime and lets go of the scope.
A cursor ticket's first message may be its result (refused, or ended before its first batch).
Batches are read through `value_path` and do not hold the scope: a released batch's file is
removed at the next step (`TempScopes.batch`). A worker that dies closes the cursor FAILED;
Ctrl-C drops it without its effects; the executor's `close()` abandons what is left. The idle
watch (one thread per open cursor, `cursor_idle_s`) closes the worker side and hands the
cursor, with why it ended, to the Dispatcher's release queue (`release_cursor(id, reason)`),
whose next safe point applies the kept result; that id's next step says it idled. A worker that
does not answer the idle close within the exit wait is killed (`CURSOR_NOT_CLOSED`); other
closes wait for its answer. Its tests are `test_cursors.py` (with
`test_idle_cursor_closed_and_effects_applied` and `test_abandoned_cursor_frees_runtime`, and
one real `python -m debox.worker` cursor). The carries landed with it: a report's shape comes
from the handler's own keys (`DispatchResult.executor_keys`), the echo source plans its
`register` as a deferred effect, and `CURSOR_NOT_READY` is gone. The decisions are in the design,
"Settled when it was built (Task 15c)". For Task 16: `reset` and `remove` change a runtime
through `RuntimeChanges.change`, which takes its change lock, and `remove` also deletes its
lock folder, `temp/runtimes/NAME/`.

### Task 16: Maintenance operations, explain, doctor, QoL and the end-to-end test

**Files:** Modify `src/debox/runtimes/handlers.py`; Create `tests/e2e/test_runtime_e2e.py`
(marker `e2e`); Test: `tests/unit/runtimes/test_maintenance.py`.

**Interfaces:**
- **Produces:**
  - `runtimes.explain(operation, params: Mapping = {})` (S0): features, the runtime it would
    use, what it would install, and the names of the profiles, scopes and operations it would
    be granted. Never values. It uses `Planner.for_explain`.
  - `runtimes.reset(name, dry_run=False)`, `check(name)`, `test(name, plugin)`,
    `fetch(features)`.
  - `runtimes.remove(name, dry_run=False)` (S2): `default` gives `DEFAULT_RESET_ONLY`.
  - `runtimes.gc(dry_run=False)`: removes expired runtimes other than `default` and pipeline
    ones, `auto-*` runtimes unused for `keep_unused_days`, pipeline runtimes whose
    `made_for` artifact is gone (`artifacts.get`), and store wheels no runtime uses.
  - `runtimes.doctor`: stale, broken or expired runtimes, unpinned packages, store size,
    unused runtimes, each with its fix. (Failed temp discards are `storage.doctor`'s; `debox
    doctor` would print them twice.)
  - **`runtimes.list` size:** a `size` column per runtime, the size of its scope
    `runtimes/<name>` as storage reports it (a scope's size from `storage.show`; add it there
    if storage does not report one yet). The runtimes module never measures a folder itself.
  - **`runtimes.show` recent runs:** `recent_runs`, the last 10 runs whose history records
    `runtime == <name>` (the key Task 15 records), newest first: id, operation, status, when.
    They come from the run history through the `runs` module (a filter on a history key, added
    to `runs.list` if it has none), never by reading `runs.sqlite`.
  - **QoL:** runtime names complete (`complete="runtime"`) and `@last` works.
  - **Rule for the first plugin that starts processes** (none does: Task 16b searched
    `plugins/` and found none): on POSIX a process the worker leaves running after a normal
    exit survives the call (the design, "What a call started, by OS"). That plugin's own task
    owns the change: `doctor` or `explain` says so for its operations, or the executor ends the
    worker's group after a normal exit too, in a way macOS supports (no `os.waitid`).
  - **The end-to-end test:**
    - `runtimes.fetch echo` (the only network step);
    - then, with `UV_OFFLINE=1`, an `echo.register` call through a real runtime;
    - it checks the result, the run history, the applied effect, that `echo.env` sees no
      `DEBOX_*`, and that no file under `DEBOX_HOME` holds the ticket's secret marker.

- [x] Step 1: Write the tests.
  - `test_explain_shows_names_never_values`.
  - `test_reset_restarts_expiry`.
  - `test_default_cannot_be_removed`.
  - `test_gc_dry_run_lists_expired_auto_and_orphaned_pipeline_runtimes`.
  - `test_doctor_reports_with_fixes`.
  - `test_runtime_names_complete`.
  - `test_list_shows_each_runtime_size_from_storage`.
  - `test_show_lists_recent_runs_of_that_runtime_only`: runs recorded with another
    `runtime`, or none, are left out.
  - The e2e test.
- [x] Steps 2–5: Fail, implement, pass `uv run pytest tests/unit/runtimes -q` and
  `uv run pytest -m e2e`, then commit `Add runtime maintenance, explain, doctor and the e2e
  test`.
- [x] Step 6: Open **PR 4.5**. Update the runtimes spec if the build changed anything it says.

**Built in two parts.** *16a landed*: `maintenance.py` with `runtimes.reset`, `check`, `test`,
`fetch`, `remove` and `gc`; `runtimes.list`'s `size` (from `storage.show --size`, new) and
`runtimes.show`'s `recent_runs` (through `runs.list --where KEY=VALUE`, new); runtime-name
completion. Storage gained `storage.env_gc_store`, and `storage.trash` of a runtime drops it
from `store.toml`'s users and deletes its test logs; `locks.remove` deletes a removed runtime's
lock folder, and `debox.core.locks.try_lock` refuses a lock on a file removed meanwhile (POSIX).
Its tests are `test_reset_restarts_expiry`, `test_default_cannot_be_removed`,
`test_gc_dry_run_lists_expired_auto_and_orphaned_pipeline_runtimes`,
`test_runtime_names_complete`, `test_list_shows_each_runtime_size_from_storage` and
`test_show_lists_recent_runs_of_that_runtime_only` (`test_maintenance.py`, with one test per
remove carry, a busy runtime, a remove that fails part-way, gc skipping a busy runtime and the
store-wheel gc). The decisions are in the design, "Settled when it was built (Task 16a)".
Its review's fix round 1 added: the row marked `broken` (`REMOVING`) before the trash, a store
wheel's grace period (`fetched_at` in `store.toml`, `keep_days` from `keep_unused_days`), gc's
re-check before it drains, `check`/`test` reading the row under their lock, `--where
KEY=true|false`, and the shared `runtimes/common.py` and `storage/envgc.py`. Fix round 2: a
row marked `REMOVING` is refused by calls, `check`, `test`, changes and `create`
(`RUNTIME_BEING_REMOVED`), gc finishes it ("a remove that did not finish"), and the remove
note's commands keep the runtime's expiry (`--expires-after`).
*16b landed*: `runtimes.explain` (`explain.py`: `explain_plan` in `debox.dispatch.calls`, the
explain planner's `Plan.would_ask`, `would_defer` and `profiles`, and `ensure.foresee`, which
works the runtime out by `ensure_runtime`'s rules without taking a step; the CLI takes
OPERATION's own flags (fix round 1), `--params JSON` the fallback; operation names complete), `runtimes.doctor` (`doctor.py`, run by `debox doctor`; gc's rules
shared as `GcRules`, the stale reasons as `ensure.behind`; storage's `env_status` counts one
exact version as pinned and gives `pin_now`), the POSIX check (no plugin starts processes, so
nothing was added; the rule above stays), the `echo.token` fixture (a secret param) and
`tests/e2e/test_runtime_e2e.py` (about 20 s; `fetch` is its only network step). CI's e2e job
no longer accepts exit 5, `test_affected_core_change_runs_all` passes `exists=`, and the local
check lines run `-m "not integration and not e2e"`, with `pytest -m e2e` on its own. Its tests
are `test_explain.py` (with `test_explain_shows_names_never_values`), `test_doctor.py` (with
`test_doctor_reports_with_fixes`), the planner's and storage's new cases, and the e2e test.
The decisions are in the design, "Settled when it was built (Task 16b)".

---

## Phase 5: vault (PR 5)

### Task 17: Vault per tenant, connector configs, environments and planner answers

**Files:** Create `src/debox/vault/{__init__,catalog,profiles,portable,handlers}.py` and
`src/debox/vault/types/keyring/store.py` (the only file that imports `keyring`), ported from
`main:src/debox/vault/`; Modify `src/debox/modules.py` and the planner tests; Test:
`tests/unit/vault/test_profiles.py`, `test_environments.py`, `test_portable.py`,
`test_planner_vault.py`. Use an in-memory fake keyring, never the real keychain.

**Interfaces:**
- **`VaultConfig(ModuleConfig)`:**
  `classification_by_environment={"prod":"confidential","uat":"internal","dev":"internal"}`.
- **Profiles:**
  - `vault.add(name, platform, settings={}, secret=None, tag=None, connector={},
    classification=None)`; a missing `secret` is prompted for in a terminal (`tag`, not
    `environment`: that is a global flag; reports keep the key `environment`);
  - `vault.edit`, `vault.show` (never secrets), `vault.list(tag=None)` and
    `vault.archive`;
  - `vault.test(name)` child-dispatches `<module>.probe(profile=name)`, which runs in a
    runtime.
- **Connector configs:** each engine module registers its `ConnectorConfig` classes in its
  `ModuleSpec.connector_configs: Mapping[platform, type[ConnectorConfig]]`. `vault.add` and
  `vault.edit` check `connector` values through `<module>.connector_schema(platform)` (S0),
  never by importing the module. The module is found from `connector_configs` in
  `dispatcher.modules()`.
- **The answer contract the planner relies on:**
  - `vault.resolve(name) -> {platform, settings, connector, classification, environment}`;
  - `vault.secret(name) -> {secret}`: engines get secrets only through it, and secrets never go
    in reports;
  - both are child-only (`CHILD_ONLY` at the top level).
- **The environment rule:**
  - a session environment E allows profiles tagged E or untagged;
  - with no environment, only untagged profiles resolve;
  - otherwise the call fails with `PROFILE_WRONG_ENVIRONMENT`, with the hint
    `--environment <tag>`;
  - it applies at plan time: a wrong environment fails the call before any worker starts.
- **`vault.secret_env(names: Mapping[str, str])`:** child-only, for `storage.run`.
- **Portable:** `vault.export(passphrase, path=None)` and `vault.import_(path=None,
  passphrase=None, on_conflict=None, dry_run=False)`. Main's export had no encryption (plain
  JSON, no secrets): the export is a new envelope, scrypt and AES-256-GCM around main's
  document shape at schema 2 (the design, "Settled when it was built (Task 17b)"); main's
  old export still imports.

- [x] Step 1: Write the tests.
  - Profiles, environments and portability:
    - `test_profile_secret_never_in_output_or_runs`;
    - `test_connector_values_validated_via_schema_op` (a fake engine module);
    - `test_environment_resolution_matrix`: tagged and untagged profiles against E and no
      environment. An environment-less session asking for a `prod`-tagged profile is refused
      with `PROFILE_WRONG_ENVIRONMENT`, and the hint names the `--environment` flag;
    - `test_resolve_child_only`;
    - `test_keyring_namespace_per_tenant`;
    - `test_export_import_round_trip`;
    - `test_secret_prompt_in_tty`.
  - `test_test_dispatches_probe_through_runtime`: inline session, a fake plugin with
    `probe`.
  - `test_planner_profile_with_real_vault_feature_and_answers`.
  - `test_wrong_environment_refused_at_plan_time`.
- [x] Steps 2–5: Fail, implement, pass (`modules.py`, `debox.dispatch` and `debox.testing` are
  core and root files: run what `uv run python scripts/affected_tests.py` selects), then
  commit `Add the vault with connector schemas and planner answers`. Task 17a (profiles,
  secrets, the planner's answers) and Task 17b (`vault.test`, export and import, the end-to-end
  secret path) each commit their part; 17b ticks these steps. What was built is in the design,
  "Settled when it was built (Task 17a)" and "(Task 17b)": the export is
  `vault.export(passphrase, path=None)` and the import `vault.import(path=None,
  passphrase=None, on_conflict=None, dry_run=False)` (the facade's `s.vault.import_`).
- [x] Step 6: Open **PR 5**.

---

## Phase 6: dataset plugin (PR 6a: Tasks 18–19, PR 6b1: Task 20, PR 6b2: Task 21)

Each new plugin from here on is:
- added to the root `main` extra (a workspace source, never the base `dependencies`) and to
  `MODULES` in `debox/modules.py` (Task 18a: the worker reads `MANAGING` only);
- given a generated README;
- tested through `debox.testing.inline_session`.

### Task 18: Lake tables

**Files:** Create `plugins/dataset/`:
- `pyproject.toml`: `run` = pyarrow, deltalake, duckdb;
- `src/debox_dataset/{__init__,configs,params,catalog,handlers,facade,cli}.py`;
- `src/debox_dataset/types/delta/`, ported from `main:src/debox/lake/`;
- `tests/`.

**Interfaces:**
- **Consumes:** `FetchHandler`, `FetchConfig`, the planner (Phase 4).
- **Produces:**
  - **Config and scope:** `DatasetConfig(FetchConfig)` with `write_batch_rows=100_000` and
    `sample_rows=20`. `owns_scope`; lakes are storage scopes of kind `lake`, owned by
    `dataset`.
  - **Runs in a runtime:**
    - `dataset.write(table, value, mode="append"|"overwrite"|"merge", keys=(),
      dry_run=False, allow_classification=None)`. `table` is `alias.name`, and the value is
      a Table or a RecordBatchReader. Overwrite uses `schema_mode="overwrite"`. A schema
      mismatch gives `SCHEMA_MISMATCH`, with the hint to use overwrite. Its plan:
      - `ask storage.show` (the lake's classification);
      - `ask storage.path(lake, name, write=True)`, except in dry run;
      - `ask dataset.contract_rules(table)`;
      - for a new table, `defer artifacts.register(type="lake_table", name=table)`;
    - `dataset.fetch_*(table=None, sql=None)`, exactly one of `table` and
      `sql` (`table="alias.table@N"` reads version N) (`sql` comes in Task 19);
    - `dataset.show(table)`, `dataset.history(table)`.
  - **Runs in main:** `dataset.tables(lake=None)`, and `dataset.drop(table)`
    (`storage.trash(lake_table=True)` as owner, `artifacts.remove`).
  - **Facade `debox.Datasets`:** `ds.write`, `ds.fetch_all`, and `ds["alias.table"]` (the
    latest version).

- [x] Step 1: Write the tests.
  - Ported cases: `test_write_append_overwrite_versions`, `test_write_batches`,
    `test_schema_mismatch_hint`, `test_classification_blocked`,
    `test_drop_and_restore_via_storage`, `test_non_owner_cannot_write_lake_folder`.
  - `test_windows_busy_drop`: dropping a table while a Delta handle is open gives a typed
    `RESOURCE_BUSY`, not a crash, and the drop succeeds once the handle closes.
  - `test_write_plans_path_contract_and_register`: `runtimes.explain` lists them.
  - `test_dry_run_write_has_no_write_answer`.
  - `test_new_table_artifact_registered_via_effect`.
  - `test_fetch_all_table_version`.
- [x] Steps 2–5: Fail, implement, pass `uv run pytest plugins/dataset -q`, then commit
  `Add the dataset plugin: lake tables`.

### Task 19: SQL over lake tables

**Files:**
- `plugins/dataset/src/debox_dataset/types/duckdb/engine.py` (port
  `main:src/debox/lake/engine.py` and its sandbox).
- Create `src/debox/core/sql.py`, the single-`SELECT` check, ported from
  `main:src/debox/lake/handlers.py` and `rules.py`. This task is its first user.
- Test: `plugins/dataset/tests/test_sql.py`, `tests/unit/core/test_sql.py`.

**Interfaces:**
- **`dataset.fetch_*(sql=...)`:**
  - plans a read path for every active lake of the tenant (`ask storage.list(kind="lake")`,
    then `ask storage.path` for each lake that is not archived);
  - one `SELECT` only, checked with `debox.core.sql`, with the sandbox settings from `main`;
  - the result takes the strictest classification of every lake the query can see
    (fail-closed, as `main`: see the design's "Settled when it was built (Task 19)");
  - DuckDB spills into the ticket's temp scope.
- **Shared in `debox.core` (owner):** `sql.single_select(con, sql: str, *, code=
  "READ_ONLY_SQL") -> None` refuses anything but exactly one `SELECT` with a hinted
  `HandlerError`. `con` is the caller's DuckDB connection, typed by a `Protocol`
  (`Statements`, with `extract_statements`), so core imports no driver. Beside it,
  `sql.sql_error(exc)` turns a DuckDB error into one safe to keep, and
  `sql.sandbox_statements(allowed, temp)` lists the `SET`s that open a sandboxed connection.
  `fetch_*(sql=...)` uses all three here; the `sql` rule (Task 20) and the pipeline's `sql`
  step (Task 42) use them later. Dataset and pipeline import them from core, never from each
  other.
- **QoL:** an unknown table gets a "did you mean" hint.

- [x] Step 1: Write the tests.
  - `test_single_select_enforced` (the statement type is checked), including the
    multi-statement exploit from #104.
  - `test_result_classification_strictest`.
  - `test_read_text_refused_by_sandbox`.
  - `test_spill_in_temp_scope`.
  - `test_table_and_sql_together_refused`.
  - In `tests/unit/core/test_sql.py`, `test_single_select_refuses_other_statements`, with a
    fake connection (no driver).
- [x] Steps 2–5: Fail, implement, pass (a core change: run what
  `uv run python scripts/affected_tests.py` selects), and commit
  `Add SQL fetches over lake tables, with the SQL check in core`.
- [x] Step 6: Update `AGENTS.md`'s list of core packages (`debox.core` gains `sql`), and
  commit `List the SQL check among the core packages`.
- [x] Step 7: Open **PR 6a**.

### Task 20: Rules, profile, check, reconcile, and the core DSL and rule engine

**Files:**
- `plugins/dataset/src/debox_dataset/types/duckdb/reconcile.py`, ported from
  `git show dc3289409f21:src/debox/datasets/reconcile.py` (the old code; no stash exists),
  with the fixes (view names, temp names, finite tolerance, `TABLES_DIFFER`). The handler is
  in `quality.py`.
- Create `src/debox/core/dsl.py`, ported from `main:src/debox/mapping/dsl.py`, and
  `src/debox/core/rules.py`, the rule engine, ported from `main:src/debox/lake/rules.py` as
  merged in #104, with `evaluate` over a connection `Protocol` (Task 20a).
- Dataset opens its own sandboxed DuckDB under `types/duckdb/` and passes it to
  `core.rules.evaluate`.
- Test: `plugins/dataset/tests/test_quality.py`, `test_reconcile.py`;
  `tests/unit/core/test_dsl.py`, `test_rules.py`.

**Interfaces:**
- **Run in a runtime:**
  - `dataset.profile(table)`: `table="alias.table@N"` reads version N (no `version` param);
  - `dataset.check(table, rules=None, rules_scope=None, rules_file=None)`: the rules inline,
    or the file as `rules_scope` and `rules_file` (a path in a scope), never both;
  - `dataset.reconcile(left, right, keys, group_by=(), measures=(), exclude=(),
    float_tolerance=1e-9)`.

  They return reports, not data.
- **Rules from a file:** `dataset.read_rules(scope, path)` is hidden, child-only and runs in
  main. `check`'s plan asks it for the rules file's parsed rules. *Built in Task 20b, with
  `profile` and `check`; `reconcile` was built in Task 20c.*
- **The rule types:** the ten (`not_null unique accepted_values range relationship freshness
  sql row_count columns expect`), each with a `level`. Duplicate keys count as a difference
  for `TABLES_DIFFER`.
- **Shared in `debox.core` (owner):** pure Python, no driver. Dataset and pipeline import
  these from core, never from each other (the import boundary):
  - `dsl.parse(expr)`, `dsl.to_sql(expr, columns)`, `dsl.predicate_to_sql(expr, columns)`
    and `ExpressionError` (a `DeboxError` with a hint), with the old 10 functions.
    `to_python` is not ported: only mapping used it. Task 36 widens the DSL for the pipeline;
  - `rules`: the rule definitions (`RULES`), `parse_rules_toml(text, *, source)` and
    their validation (`load_rules(rules)`, which `dataset.read_rules` and, in Task 21,
    `dataset.contract` use in main);
  - `rules.compile_rule(rule, now, *, view, columns, views={}) -> Query(sql, binds, kind)`
    for all ten types (`kind` is `rows`, `count` or `schema`). `expect` compiles with `dsl`,
    and `freshness` reads its age with `debox.core.ages` (which takes `s` too);
  - `rules.evaluate(con, view, rules, now, *, sample, views={}) -> list[Verdict]` over a
    connection `Protocol` (`execute`, `fetchall`, `description`, `extract_statements`); core
    imports no driver. The `sql` rule uses `debox.core.sql` (Task 19):
    `single_select(con, sql, code="INVALID_RULES")` on the connection the caller opened with
    `sandbox_statements(allowed, temp)`, and `sql_error(exc)` for any other driver error, so
    no message with row values reaches a verdict. `rules.json_safe` makes samples JSON-safe.
- **Running the rules:** dataset's `check` here and its contracts in Task 21, and the
  pipeline's `check` step in Task 42, each open their own DuckDB under `types/duckdb/` and
  call `core.rules.evaluate` (Task 20a).

- [x] Step 1: Write the tests. Port them from the old code, then add:
  - `test_duplicate_keys_differ`;
  - `test_rules_file_read_in_main_and_answered`;
  - in `tests/unit/core/test_dsl.py`, the SQL cases of `main:tests/unit/test_mapping_dsl.py`;
  - in `tests/unit/core/test_rules.py`, `test_expect_rule_compiles_with_core_dsl` and
    `test_same_rules_compile_to_same_sql_for_both_users`: the same rules compiled for a
    dataset table's view and for a pipeline step's view give the same SQL, apart from the
    view name.
- [x] Steps 2–5: Fail, implement, pass (a core change: run what
  `uv run python scripts/affected_tests.py` selects), and commit
  `Add profile, check and reconcile, with the DSL and rule engine in core`.
- [x] Step 6: Update `AGENTS.md`'s list of core packages (`debox.core` gains `dsl` and
  `rules`), and commit `List the DSL and the rule engine among the core packages`.

### Task 21: Notes, contracts, doctor

**Files:** `plugins/dataset/src/debox_dataset/{catalog,contracts,handlers}.py`; Test:
`plugins/dataset/tests/test_contracts.py`, `test_doctor.py`. Notes and contracts were built
in Task 21a (the design's "Settled when it was built (Task 21a)"), the doctor in Task 21b
("Settled when it was built (Task 21b)").

**Interfaces:**
- **Run in main:**
  - `dataset.annotate(table, note)` and
    `dataset.contract(table, rules=None, rules_scope=None, rules_file=None, clear=False)`,
    kept in `DatasetCatalog` (one table, `entries(lake_id, folder, note, rules_json,
    updated_at, trash_id)`, keyed by the lake's scope id and the table's folder, so an alias
    change keeps them: ruling C5). Both refuse a missing table with `TABLE_NOT_FOUND`;
  - `dataset.contract_rules(table)` and `dataset.entry(table)` (what `show` plans): S0,
    hidden, child-only;
  - `dataset.doctor(lake=None, deep=False, repair=False)`: a lake folder's entries, catalog
    and artifact drift, and `CONTRACT_ORPHAN`, all in main, so `debox doctor` stays offline
    (ruling A8b). Only `deep=True` child-dispatches `dataset.inspect_tables(lake)`, a hidden
    runtime operation that opens each table (`BAD_TABLE`). `lake.toml` drift is
    `storage.doctor`'s (`LAKE_TOML_DRIFT`).
- **`dataset.show(table)`** now also plans the note and the contract (`ask
  dataset.entry`), and shows them.
- **`dataset.drop` marks the entry with the trash id, and `dataset.restore` unmarks it**
  (ruling C4): a restored table keeps its note and contract.
- **The contract is checked in the runtime** on every write, against the table as it would be
  after the write:
  - append: existing plus new; overwrite: new; merge: the merged result;
  - a failed error-level rule gives `CONTRACT_FAILED` ("<n> contract rule(s) failed on
    <table>: <types>"), with the verdicts in the report, and nothing is written;
  - a failed warn-level rule gives `CONTRACT_WARNING`;
  - `dataset.write(dry_run=True)` evaluates the contract only.
- **A dry-run parent passes `dry_run=True` to its `dataset.write` child** (note from Task
  18b). The child plans a read path and no register when the call or the child is a dry
  run. A child that is not a dry run under a call that is one is refused while planning,
  before a runtime starts, with `DRY_RUN_CHILD_WRITES` ("pass dry_run=True to
  dataset.write"): `planner.call_dry_run and not params.dry_run`. A top-level call's
  planner is a dry run exactly when the call is, so a top-level write and its explain are
  never refused (ruling C7, built in Task 21a).
- **`dataset.doctor` renames or archives stale `lake_table` artifacts after an alias change**
  (note from the PR 6a review). Artifacts are named `alias.table`, so `storage mark SCOPE
  --alias NEW` orphans them: the tables show `registered: false`, the next write registers a
  second artifact (`created: true`), and the old names stay active and offered by completion.
  The doctor finds an active `lake_table` artifact whose alias no lake has and whose folder
  is a table of a lake now under another alias, and renames it to the new name (or archives
  it when the new name already has one).
- **`dataset.doctor` removes archived `lake_table` artifacts whose trash entry is gone**
  (note from Task 18b). `dataset.drop` archives the table's artifact so `dataset.restore`
  can bring it back; `storage.gc` empties the trash but cannot remove another module's
  artifacts, so the doctor reports them and removes them as the owner.

The tests:
  - Contract cases:
    - `test_append_duplicate_in_existing_refused_version_unchanged`: a `unique` contract,
      and the duplicate sits in the existing rows, not the new batch. The write is refused
      with `CONTRACT_FAILED`, and the Delta version is unchanged;
    - `test_warn_rule_writes_with_warning`;
    - `test_overwrite_checks_new_only`;
    - `test_drop_hides_and_restore_brings_back_note_and_contract`;
    - `test_dry_run_reports_without_writing`.
  - `test_annotate_and_contract_refuse_missing_table` (`TABLE_NOT_FOUND`).
  - `test_contract_checked_in_runtime_with_rules_from_main`.
  - `test_doctor_dispatches_inspect_tables`.
  - `test_contract_orphan`.
- [x] Steps 1–5 for notes and contracts (Task 21a): every test above but the doctor's, in
  `test_contracts.py`, plus the alias change, the lock, staging, a relationship rule, C7 and
  `check` without rules; commits `Key a lake table by its lake's scope id`, `Add notes and
  contracts in the dataset catalog`, `Check a table's contract on every write`, `Refuse a
  dry-run parent's real child write` and `Document notes and contracts`.
- [x] Steps 1–5 for the doctor (Task 21b): the doctor's tests above, in `test_doctor.py`,
  plus the folder checks, `--deep`, the repairs and `debox doctor` offline; commits `Move the
  lake folder's known names into core`, `Check lake.toml drift in storage's doctor`, `Tag a
  lake table's artifact with its lake id`, `Add the dataset doctor and inspect_tables` and
  `Document the dataset doctor`.
- [x] Step 6: Open **PR 6b**, as two: PR 6b1 holds Task 20 (built as 20a, 20b and 20c), PR
  6b2 Task 21 (21a and 21b).

---

## Phase 7: files and fetchers

PRs: 7a covers Tasks 22–24, 7b Tasks 25–27, 7c Tasks 28–29, and 7d Tasks 30–31.

### Task 22: `storage.copy_in`: move when asked, and the size prompt

**Files:** Modify `src/debox/storage/{reading,handlers,configs,scopes}.py`,
`src/debox/runtimes/common.py`, `src/debox/cli/main.py`; Create `src/debox/core/sizes.py`,
`src/debox/storage/copying.py` (copy_in, moved out of `reading.py`);
Test: `tests/unit/storage/test_copy_in.py`, `tests/unit/core/test_sizes.py`,
`tests/unit/cli/test_cli.py`. Built as the design's "Settled when it was built (Task 22)"
(pre-flight phase 7a: C1-C4, C10, G1-G5, G29, G31, G32, G34, A1).

**Interfaces:**
- **`CopyInParams`** gains `mode: Literal["copy","move"] = "copy"`, `confirm: bool = False` and
  `dry_run: bool = False`; `if_exists: IfExists = "fail"` replaces `overwrite` (ruling C2), and
  `--overwrite` points at `--if-exists overwrite`.
- **`StorageConfig.copy_warn_bytes = 2**30`.** In a terminal, a copy above it asks first, after
  every check (`COPY_NOT_CONFIRMED` on no); `max_unpack_bytes` is renamed `max_copy_bytes`
  (ruling C10).
- **Progress** goes to a terminal's stderr above `copy_warn_bytes / 8`, at most once a second
  (`debox.core.sizes.Progress`, with `human_size`); `dry_run` reports `files`, `bytes`, `size`,
  `would_prompt` and `mode`.
- **Move** (outside sources only, `MOVE_NEEDS_OUTSIDE_SOURCE`; never into a temp scope,
  `MOVE_INTO_TEMP`):
  - on the same disk it is an `os.replace` (the `copying._rename` seam), group and other write
    bits cleared on POSIX; a busy file is `RESOURCE_BUSY`, a refused one `MOVE_NOT_PERMITTED`;
  - across disks (`errno.EXDEV`), and for a hard-linked file, it copies, checks the SHA-256
    and the original's size and time (`MOVE_VERIFY_FAILED`, `SOURCE_CHANGED`), then deletes
    the original (the `copying._delete_original` seam);
  - an original that can't be deleted makes the call PARTIAL with `ORIGINAL_KEPT`, through
    storage's `PARTIAL` report marker.
- **Links:** never created; a link, a junction or a folder holding one is never moved
  (`MOVE_SOURCE_HAS_LINKS`).

- [x] Step 1: Write the tests.
  - `test_move_same_disk_is_rename`.
  - `test_move_across_disks_verifies_then_deletes`.
  - `test_move_original_delete_fails_partial`.
  - `test_large_copy_prompts_in_tty`.
  - `test_dry_run_shows_size`.
  - `test_result_is_regular_file_not_link`.
  - The pre-flight's: `test_move_refuses_links`, `test_move_hard_linked_file_copies`,
    `test_move_needs_outside_source`, `test_move_into_temp_refused`,
    `test_move_hash_mismatch_keeps_original`, `test_move_source_changed_keeps_original`,
    `test_move_busy_source_is_resource_busy`, `test_move_clears_group_write_bits` (POSIX),
    `test_large_copy_not_asked_without_tty`, `test_confirm_skips_the_prompt`,
    `test_dry_run_never_prompts`, `test_progress_on_stderr_for_big_copies`, `test_if_exists`,
    the CLI's `copy-in` renamed-flag case and `tests/unit/core/test_sizes.py`; plus
    `test_move_folder_needs_a_free_destination`,
    `test_move_without_permission_keeps_original` and
    `test_original_kept_without_a_home_folder`.
- [x] Steps 2–5: Fail, implement, pass, commit: `Move the size helpers into core`, `Name
  copy_in's flags like the other storage writes`, `Let copy_in move a file from outside`, `Ask
  before a large copy, with dry run and progress` and `Document copy_in's move, prompt and dry
  run`, then the self-review's fix (`test_original_kept_without_a_home_folder`).
- [x] Review fix round 1, each test first: a `skip` that `write_atomic` skips deletes and
  counts nothing (`test_skip_when_the_file_appears_while_asked`); a folder moved across disks
  keeps its empty folders (`test_move_keeps_empty_folders`); an unreadable folder is
  `MOVE_NOT_PERMITTED` and a failed chmod after a rename a `MODE_NOT_CHANGED` warning
  (`test_move_unreadable_folder_not_permitted`, `test_move_unreadable_folder_for_real` (POSIX),
  `test_move_mode_not_changed_is_a_warning`); Windows access denied (5) is
  `MOVE_NOT_PERMITTED`, 32 and 33 `RESOURCE_BUSY` (both tests parametrized); a blocked merge is
  refused before the prompt (`test_merge_refusal_comes_before_the_prompt`); each file is looked
  at again before its delete (`test_move_keeps_a_file_changed_after_its_check`); a folder that
  changes during the copy has its own hint (`test_move_folder_changed_meanwhile_keeps_original`);
  junctions have their own test (`test_move_refuses_junctions`); a child call's
  `COPY_NOT_CONFIRMED` hint (`test_not_confirmed_in_a_child_call`); `if_exists` and `mode` are
  typed; then `copy_in` moves, alone, into `storage/copying.py`.

### Task 23: The files plugin: reading files into Arrow

**Files:** Create `plugins/files/`:
- `pyproject.toml`: `run` = nothing (pyarrow is debox's own); `excel` = openpyxl and
  defusedxml; `xml` = defusedxml;
- `src/debox_files/...`, with readers ported from main's old `file.ingest` (CSV rewritten on
  pyarrow: the old one was DuckDB).

Test: `plugins/files/tests/test_fetch.py`.

**Interfaces:**
- **Consumes:** `FetchHandler`, `FileSource`, `planner.stage`, `planner.fetch_targets`.
- **Produces:**
  - **`FilesConfig(FetchConfig)`:** `max_unpack_bytes = 10 * 2**30` and
    `max_shared_strings_bytes = 512 * 2**20`, added with Excel's size checks (Task 23b's fix
    round, amending A7); unpacking (Task 24) uses `max_unpack_bytes` too.
  - **`files.fetch_*(+FileSource)`,** run in a runtime. The plan:
    - `ask storage.path(scope, dir/name)`, or the folder for a pattern;
    - for `outside`, `stage(outside)`;
    - `.xlsx` adds `files[excel]` and `.xml` adds `files[xml]`.
  - **Patterns** read several files in name order. `add_file_column` records each row's file.
  - **Errors:**
    - files whose columns differ give `SCHEMA_MISMATCH`, naming the first one;
    - no match gives `FILE_NOT_FOUND` with close names.
  - **Classification:** a file read from a scope takes the scope's level. A file read from
    `outside` is `internal`, and the hint points to `storage.copy_in` for repeated reads.
  - **`files.fetch_all(..., to=table)`** replaces the old `dataset.ingest`.

- [x] Step 1: Write the tests.
  - `test_fetch_csv_with_options`.
  - `test_pattern_reads_in_name_order_with_file_column`.
  - `test_pattern_schema_mismatch_names_file`.
  - `test_no_match_suggests_close_names`.
  - `test_outside_staged_into_temp_and_classified_internal`.
  - `test_outside_not_copied_on_explain`.
  - `test_xlsx_plans_excel_feature`.
  - `test_fetch_all_to_lake`.
  - `test_other_tenant_path_refused`.
- [x] Steps 2–5: Fail, implement, pass `uv run pytest plugins/files -q`, then commit
  `Add the files plugin: reading files into Arrow` (built as Tasks 23a and 23b, below, with
  their own commits).
- [x] Task 23a (the pre-flight's split; scope in `task-23a-scope.md`): the plugin and its
  wiring (`modules.FIRST_PARTY`, the light-main test blocking each plugin's feature extras),
  `storage.path`'s `scope`, `kind` and `level`, the option classes' `types`, `flatten`,
  `sample_rows` and `skip_rows`, the CSV, JSON, JSON Lines and Parquet readers, patterns,
  outside reads (with `planner.stage`'s location checks) and `to=`. Every Step 1 test but
  `test_xlsx_plans_excel_feature`, plus the pre-flight's. Commits: `Say a path's scope, kind
  and level in storage.path`, `Give the file options what the readers need`, `Add the files
  plugin and wire it into main`, `Read CSV, JSON and JSON Lines files into Arrow`, `Read
  outside files and patterns, and write them to the lake`, `Document the files plugin's
  readers`.
- [x] Task 23b (scope in `task-23b-scope.md`): the Excel and XML readers behind the `excel`
  and `xml` features, `XmlOptions.records` as a path of element names (G28) with `types`,
  every XML parse through defusedxml (G30), and `test_xlsx_plans_excel_feature`. Commits:
  `Read Excel workbooks into Arrow`, `Read XML records into Arrow`, `Document the Excel and
  XML readers`.

### Task 24: files `show`, `write`, `pack`, `unpack`; retire `storage.write_parquet`

**Files:** Modify `plugins/files/src/debox_files/handlers.py` and
`src/debox/storage/handlers.py` (remove `write_parquet` and its tests; its cases move here);
Test: `plugins/files/tests/test_write.py`, `test_archives.py`.

**Interfaces (all run in main):**
- **`files.show(scope, dir, name)` (S0):** kind, size, members, and a preview of text, CSV,
  JSON or Parquet.
- **`files.write(value, format="parquet"|"csv", csv={}, parquet={}, +FileTarget)` (S1):**
  - writes into a temp scope (`storage.temp_create`), then `storage.write_file(staged=...)`
    with `if_exists`;
  - checks classification against the scope.
- **`files.pack(scope, dir, names, +FileTarget)` (S1).**
- **`files.unpack(scope, dir, name, to_scope, to_dir="", if_exists="fail", dry_run=False)`
  (S1):**
  - refuses zip-slip;
  - enforces `max_unpack_bytes`;
  - writes its members through `storage.write_files`, one check of every target and one
    write of them all;
  - lakes are refused.
- **`storage.write_files(scope, names, dir="", staged, if_exists, allow_classification,
  classification, dry_run)` (hidden; modules call it):** many staged files in one call,
  every target checked before the first write; a failure once one is written is `PARTIAL`.

- [ ] Step 1: Write the tests.
  - `test_write_parquet_via_storage`.
  - `test_write_csv_options`.
  - `test_write_classification_blocked_and_override_recorded`.
  - `test_write_if_exists_skip`.
  - `test_show_preview_csv_json_parquet`.
  - `test_unpack_zip_slip_refused`.
  - `test_unpack_size_limit`.
  - `test_unpack_into_lake_refused`.
  - `test_pack_unpack_round_trip`.
  - `test_storage_write_parquet_removed`.
- [ ] Steps 2–5: Fail, implement, pass `uv run pytest plugins/files tests/unit/storage -q`,
  then commit `Add files write, show, pack and unpack; retire storage.write_parquet`.
- [ ] Step 6: Open **PR 7a**, in two parts: **PR 7a1** (Tasks 22 and 23: `copy_in`, the files
  plugin's readers, and the lake-table write fixes its review found) and **PR 7a2** (Task 24).

### Task 25: The db plugin: engines, connector schema, probe, list, show

**Files:** Create `plugins/db/`:
- extras `oracle` (oracledb), `postgres` (psycopg[binary]), `sqlite` (none), `run` (pyarrow);
- `src/debox_db/types/{oracle,postgres,sqlite}/`, porting the adapters, catalog collectors,
  DDL export and probe from `main:src/debox/modules/database/`.

Test: `plugins/db/tests/` with fake drivers.

**Interfaces:**
- **Configs:**
  - `DbConfig(FetchConfig)`;
  - `OracleConfig(arraysize=10_000, prefetchrows=10_001, fetch_lobs=False,
    call_timeout_ms=None, number_scale=10)`;
  - `PostgresConfig(itersize=10_000, statement_timeout_ms=None, number_scale=10)`;
  - `SqliteConfig()`;
  - in `connector_configs`. Every field has a default (Task 17a: `Dispatcher.register`
    refuses one without, `CONNECTOR_FIELD_WITHOUT_DEFAULT`); dsn, host, service and user go
    in the profile's settings, not here.
- **Operations:**
  - `db.connector_schema(platform)` (main, hidden, S0): list
    `debox.dispatch.connector_schema_handler("db")` in the handlers;
  - `db.probe(profile)`, `db.list(profile, schema=None, pattern=None)` and
    `db.show(profile, object)` (runtime, S0, reports).
- **Precedence:** class default < the profile's `connector` < per call (`oracle={}`,
  `postgres={}`).
- **Offline installs (noted in PR 5's final review):** a call with a profile plans the
  feature `<plugin>[<platform>]` (`db[oracle]`, as `echo[echo]` in Task 17b). An extra with
  real drivers (`oracledb`, `psycopg[binary]`) is in the wheel store only once `debox
  runtimes fetch db[oracle]` (or `db[postgres]`) has run with the network; until then an
  offline runtime can't install it (`PACKAGES_UNAVAILABLE`, whose hint names `runtimes
  fetch`). The plugin's README says to fetch each platform's extra before working offline.

- [ ] Step 1: Write the tests. Port them, then add:
  - `test_connector_schema_lists_fields`;
  - `test_probe_plans_engine_feature`;
  - `test_connector_precedence`;
  - `test_list_and_show_are_reports`.
- [ ] Steps 2–5: Fail, implement, pass `uv run pytest plugins/db -q`, then commit
  `Add the db plugin: engines, probe, list and show`.

### Task 26: db `fetch_*` and `download`

**Files:** `plugins/db/src/debox_db/handlers.py`; Test: `plugins/db/tests/test_fetch.py`,
`test_download.py`.

**Interfaces:**
- **`DbSource(Params)`:** `profile` (`complete="profile"`), `sql`, `binds={}`, `oracle={}`,
  `postgres={}`.
- **`DbFetch(FetchHandler)`:**
  - `batches` uses the driver's server-side cursor (`arraysize` / `itersize`);
  - closing it cancels the query;
  - one connection per call or per open cursor.
- **`db.download(profile, sql=None, objects=(), format="parquet"|"csv"|"sql", csv={},
  parquet={}, +FileTarget)` (runtime, S1):**
  - planned with `download_targets`;
  - rows need `to_name` (a terminal prompts for it);
  - `sql` writes one `{object}.sql` per object.
- **Classification** comes from the profile.
- **An archived tenant (open question, from PR 6a):** the dispatcher refuses `vault.secret`
  (S2) on an archived tenant, so a profile-backed fetch fails there with `TENANT_ARCHIVED`
  even though `db.fetch_*` is S0. Decide whether reading a secret counts as changing the
  tenant before this task's tests are written, and pin the answer with a test.

- [ ] Step 1: Write the tests.
  - `test_fetch_all_returns_arrow_no_files_written`.
  - `test_fetch_all_to_lake_child_and_classification`.
  - `test_fetch_many_cursor_keeps_one_connection`.
  - `test_fetch_one_cancels_query`.
  - `test_binds_never_in_runs_errors_or_temp_files`.
  - `test_download_rows_require_to_name`.
  - `test_download_ddl_one_file_per_object`.
  - `test_download_if_exists_skip`.
- [ ] Steps 2–5: Fail, implement, pass, and commit `Add db fetch verbs and download`.

### Task 27: The query plugin

**Files:** Create `plugins/query/`, ported from `main:src/debox/queries/`; Test:
`plugins/query/tests/`.

**Interfaces (all run in main):**
- **Config:** `QueriesConfig(max_text_bytes=1_000_000)`.
- **Operations:**
  - `query.save(name, sql, engine, description=None)` registers a `query` artifact;
  - `show`, `list`, `search`, `diff(name, a, b)`, `rename`;
  - `query.text(name, rev=None)`: hidden, child-only. An unknown name or revision gives
    `QUERY_NOT_FOUND` (the old code's);
  - `query.fetch_*(name, profile, binds={}, rev=None)`:
    - checks the declared bind names against `binds` exactly;
    - child-dispatches the same verb on db, which goes to a runtime;
    - returns db's value: a table, or db's cursor.

- [ ] Step 1: Write the tests. Port them, then add:
  - `test_fetch_delegates_same_verb_to_db`;
  - `test_fetch_many_returns_db_cursor`;
  - `test_bind_names_checked_exactly`;
  - `test_text_child_only`.
- [ ] Steps 2–5: Fail, implement, pass, and commit `Add the query plugin`.
- [ ] Step 6: Open **PR 7b**.

### Task 28: The lookups plugin

**Files:** Create `plugins/lookups/`, ported from `main:src/debox/registry/lookups.py`; Test:
`plugins/lookups/tests/`.

**Interfaces:** `LookupCatalog`; `lookups.set`, `get`, `list`, `remove`, `search` (all in
main). Planners read values with `ask lookups.get(name)`.

- [ ] Steps 1–5: Port the tests and add `test_get_answers_a_plan`, then fail, implement, pass
  and commit `Add the lookups plugin`.

### Task 29: The httpapi plugin

**Files:** Create `plugins/httpapi/`, ported from `main:src/debox/modules/api/`; Test:
`plugins/httpapi/tests/` with a fake transport.

**Interfaces:**
- **Connector config:** `HttpConfig(timeout_s=30, retries=2, page_size=None)`.
- **Operations:**
  - `connector_schema` (main), `probe(profile)` (runtime).
  - `httpapi.fetch_*(profile, path, method="GET", params={}, body=None, paginate=None,
    format=None, ...FileSource read options)` (runtime):
    - JSON is flattened to Arrow;
    - `fetch_many` requests pages as it needs them, and `fetch_one` the first page only;
    - lookups in templates are planned with `ask lookups.get`;
    - with `format=` the call is a shortcut: `child httpapi.download` into the temp scope,
      then `child files.fetch_*`.
  - `httpapi.download(profile, path, method="GET", params={}, body=None, +FileTarget)`
    (runtime, S1): `to_name` defaults to `safe_name` of `Content-Disposition`, else the URL's
    last segment.

- [ ] Step 1: Write the tests.
  - `test_fetch_json_flattened`.
  - `test_fetch_many_requests_pages_lazily`.
  - `test_fetch_one_first_page_only`.
  - `test_format_csv_is_download_then_files_fetch`: two child runs under the parent; the
    temp scope is discarded.
  - `test_download_content_disposition_sanitized`.
  - `test_lookup_in_template_planned`.
  - `test_secret_header_never_in_report`.
- [ ] Steps 2–5: Fail, implement, pass, and commit `Add the httpapi plugin`.
- [ ] Step 6: Open **PR 7c**.

### Task 30: The transfer plugin

**Files:** Create `plugins/transfer/`, ported from `main:src/debox/modules/transfer/` (http,
sftp): `transfer` covers http, and `transfer[sftp]` adds paramiko. Test:
`plugins/transfer/tests/` with a fake SFTP.

**Interfaces:**
- **Operations:**
  - `connector_schema` (main), `probe(profile)` (runtime);
  - `transfer.list(profile, dir="", name=None)` (runtime, S0);
  - `transfer.download(profile, dir="", name, +FileTarget)` (runtime, S1): `name` may be a
    pattern, and `to_name` defaults to each remote name through `safe_name`;
  - `transfer.fetch_*(profile, dir="", name, format=None, ...read options)` (runtime, S0): a
    shortcut for one file. More than one match gives `MULTIPLE_FILES`, with the hint
    `download`, then `files.fetch_*` with a pattern.
- **The `local` platform is gone:** a `local` profile gives `PLATFORM_REMOVED`, with the hint
  `debox storage copy-in`.
- **Key material (noted in PR 5's final review):** an SFTP private key in PEM is several
  lines, and often longer than Windows' credential limit (2560 bytes as UTF-16, 1280
  characters: the vault refuses a longer secret with `SECRET_TOO_LONG` and never splits
  one), and `--secret -` reads one line from a pipe. This task decides how key material is
  given: a key file named in the profile's settings, or a multi-line secret read.

- [ ] Step 1: Write the tests.
  - `test_download_goes_through_storage_path_under`.
  - `test_download_report_lists_each_file`.
  - `test_download_pattern_many_files`.
  - `test_remote_name_untrusted_sanitized`.
  - `test_fetch_shortcut_multiple_files_refused_with_hint`.
  - `test_fetch_shortcut_temp_discarded`.
  - `test_local_platform_refused_hint_copy_in`.
- [ ] Steps 2–5: Fail, implement, pass, and commit `Add the transfer plugin`.

### Task 31: The mail plugin

**Files:** Create `plugins/mail/`, ported from main's transfer `owa` type: `mail` is OWA
over HTTP, and `mail[ews]` adds exchangelib. Test: `plugins/mail/tests/` with fakes.

**Interfaces:**
- `connector_schema`, `probe`.
- `mail.list(profile, folder="Inbox", since=None, query=None)`: a report.
- `mail.download(profile, messages=(), query=None, attachment=None, +FileTarget)` (S1).
- `mail.fetch_*(profile, messages=(), query=None, attachment=None, format=None, ...)`: a
  shortcut for one attachment.

- [ ] Step 1: Write the tests.
  - `test_attachments_downloaded_via_storage`.
  - `test_attachment_pattern_filter`.
  - `test_attachment_name_sanitized`.
  - `test_fetch_attachment_shortcut`.
- [ ] Steps 2–5: Fail, implement, pass, and commit `Add the mail plugin`.
- [ ] Step 6: Open **PR 7d**.

---

## Phase 8: toolkit, kits, projects and backup

PRs: 8a covers Task 32, 8b Task 33, 8c Task 34, and 8d Task 35.

### Task 32: The kit interface in the toolkit

**Files:**
- Modify:
  - `toolkit/template/kit_util.py` and `toolkit/template/kit_common.py` (`run_standalone`);
  - every copy through `template/sync_common.py`;
  - `toolkit/tests/tool_harness.py` (`load_interface`);
  - `toolkit/tools/README.md`, `toolkit/template/README.md`.
- Convert the first batch: csvdoctor, filecrypt, fixedwidth, pdftools, xmltable, jsonflatten,
  splitfile, regextest and netpath. Regenerate their READMEs.
- Test: `toolkit/tests/test_interface.py`, and each converted kit's own tests.

**Interfaces:**
- **Each converted `<kit>.py` defines:**
  - `Config` (frozen, kw_only; secret fields marked `metadata={"secret": True}`);
  - `Params` (frozen, kw_only; file fields marked `metadata={"file": "input"|"output"|
    "output_dir"}`);
  - `process(config: Config, params: Params) -> dict`, which never reads `.env`, parses
    arguments, prints or picks paths.
- **`run_standalone(config_cls, params_cls, process, argv=None, environ=None) -> int`:**
  `.env` → `Config` (key `<PREFIX>_<FIELD>`), the command line → `Params`, then `process`, then
  the report printed and the exit code as today.
- **`load_interface(path) -> tuple[type, type, Callable]`.**
- **The kit stays a quick-fix script:** `uv run <kit>.py` behaves as before.

- [ ] Step 1: Write the tests.
  - `test_interface_shape`: every kit that defines `process` also has frozen kw_only
    `Config` and `Params`, and valid file markers.
  - Per converted kit: `test_process_called_directly`.
  - Existing standalone tests pass unchanged.
- [ ] Steps 2–5: From `toolkit/`, run `uv run pytest -m "not integration" tests
  <kit dirs>`, `template/sync_common.py --check` and `template/gen_readmes.py --check` (FAIL,
  then PASS after implementing). Commit `Give kits an importable Config, Params and process`.
- [ ] Step 6: Open **PR 8a**. Later batches follow the same steps, most used first.

### Task 33: The toolkit plugin

**Files:**
- Create `plugins/toolkit/`: it depends on `debox-kit` (path source); one extra per kit whose
  dependencies main lacks; `src/debox_toolkit/{__init__,catalog,kits,handlers}.py`.
- Create `scripts/gen_kit_extras.py` (`--check` in CI). Declare conflicting kit extras in the
  root `[tool.uv] conflicts`.
- Core change: `Handler.load_params()`, and `OperationInfo.dry_run` computed lazily.
- Test: `plugins/toolkit/tests/`, `tests/unit/dispatch/test_lazy_params.py`.

**Interfaces:**
- **Core:**
  - `Handler.load_params(cls) -> type[Params]` (default: `params_cls`);
  - `operation_info` never touches params;
  - the CLI, completion and facades call `load_params()` only for the operation being
    described or run.
- **Catalog operations (main):**
  - `toolkit.list`, `show`, `bundle` (was `fetch`), `verify`, `cache`, `doctor`;
  - they call `debox_kit`;
  - the cache is `cache/` in the `toolkit` module scope;
  - zips go to `dist/` there, or to a user scope through `storage.write_file`.
- **One operation per kit, `toolkit.<kit>`,** generated from `[tool.kit]` with `tomllib`:
  - **params:** the kit's `Params`, loaded lazily when the operation is described, planned or
    run. A `file: input` field becomes a `FileSource`; outputs become one `FileTarget`.
  - **config:** from `profile=` by field name (`[tool.kit] config_map` for names that
    differ). Secrets come from the `vault.secret` answer.
  - **tier:** S0 without outputs, S1 with them.
  - **runs_in:** `main` when the kit's dependencies are all in
    `{requests, cryptography, defusedxml, duckdb, pyarrow}` or the standard library; otherwise
    `runtime`, with the feature `toolkit[<kit>]`.
  - **files:** inputs resolve through `ask storage.path`; outputs go into the temp scope and
    move into place by deferred `storage.write_file` (`path_under`).
  - **result:** the kit's report as an `Item`, plus the files written.
  - **The script** loads from the checkout (`toolkit/tools|utils/<kit>/<kit>.py`).
  - **A kit without `process`** gives `KIT_NOT_READY`, with the hint
    `uv run toolkit/tools/<kit>/<kit>.py`.
- **Kit features in a runtime:** the runtimes catalog offers `toolkit[<kit>]` for every kit
  (`runtimes install --kit KIT`), but real storage's `features_of` accepts it only when the
  toolkit plugin declares the extra `<kit>` and the workspace `uv.lock` has it. Give every
  kit an extra (empty when main already has its dependencies), or `toolkit[<kit>]` stays
  refused (`FEATURE_UNKNOWN` from storage) for the kits without one.
- **Kit profiles (from Task 17):** a profile's platform must be one a module declares in its
  `connector_configs` (`vault.add` refuses another with `PROFILE_PLATFORM_UNOWNED`, and so
  does the planner), so the toolkit plugin declares its kit platforms there. A profile has one
  secret: a kit whose `Config` has more than one secret field takes them from a JSON secret
  (an object by field name), or gets `KIT_NOT_READY`.

- [ ] Step 1: Write the tests.
  - `test_catalog_light_no_script_import`: after `toolkit.list` and `debox --help`, no kit
    module is in `sys.modules`.
  - `test_kit_params_mapped_with_file_fields`.
  - `test_kit_config_from_profile_secret_not_recorded`.
  - `test_kit_runs_in_main_when_deps_in_main`: every kit whose dependencies main has, none
    hard-coded.
  - `test_kit_in_runtime_plans_toolkit_feature`.
  - `test_kit_outputs_moved_into_to_scope_by_storage`.
  - `test_kit_not_ready_hint`.
  - `test_bundle_replaces_fetch`.
  - `test_kit_extras_in_sync`.
  - `test_every_kit_feature_is_accepted_by_storage`: storage's `features_of` on the real
    checkout accepts `toolkit[<kit>]` for every kit `runtimes plugins` lists.
  - `test_lazy_params_loaded_only_for_described_operation`.
- [ ] Steps 2–5: Fail, implement, pass `uv run pytest plugins/toolkit tests/unit -q`, then
  commit `Add the toolkit plugin with one operation per kit`.
- [ ] Step 6: Open **PR 8b**.

### Task 34: Projects as a Makefile

**Files:** Modify `src/debox/storage/{projects,configs,handlers}.py`; Test:
`tests/unit/storage/test_projects.py`, `tests/integration/test_project_template.py` (marker
`integration`).

**Interfaces:**
- **The scaffold adds:**
  - a `dev` group: `ruff>=0.8,<1`, `pytest>=8,<10`;
  - `[tool.ruff]` (line length 100, `E F I B UP SIM`);
  - `[tool.pytest.ini_options] testpaths = ["tests"]`;
  - tasks `lint = "ruff check ."`, `format = "ruff format ."` and `test = "pytest"`, merged
    with `ProjectConfig.tasks` (the owner's win);
  - `tests/` with one passing test.
- **Operations:**
  - `storage.lint(scope, args=())` (S0), `storage.format(scope, check=False)` (S1) and
    `storage.test(scope, args=())` (S0): `storage.run` with a fixed task. A missing task
    gives `TASK_NOT_FOUND`, with the line to add and `debox storage project_update SCOPE`.
  - `storage.git(scope, args)` (S1):
    - `args[0]` must be a git command, not an option (`INVALID_PARAMS`);
    - runs with the safe settings (`GIT_SAFE`: hooks and fsmonitor off);
    - without git, `NOT_INSTALLED`.
  - `storage.project_update(scope, dry_run=False)` (S1): adds only missing parts and commits
    nothing.
  - All of them refuse a non-project (`NOT_A_PROJECT`).
- **`storage.doctor`** also reports projects missing template parts. In a terminal,
  `storage.run` with no task lists the default tasks.

- [ ] Step 1: Write the tests.
  - `test_scaffold_has_dev_group_ruff_pytest_tests`.
  - `test_default_tasks_merged_owner_wins`.
  - `test_lint_format_test_run_fixed_task`.
  - `test_missing_task_hint_names_project_update`.
  - `test_git_refuses_option_first_and_runs_hooks_off`.
  - `test_git_not_installed`.
  - `test_project_update_adds_missing_keeps_existing`.
  - `test_project_update_dry_run_writes_nothing`.
  - `test_project_ops_refuse_non_project_incl_runtime`.
  - `test_doctor_reports_template_gaps`.
  - Integration: `test_new_project_lint_format_check_test_pass`.
- [ ] Steps 2–5: Fail, implement, pass `uv run pytest tests/unit/storage -q`, then commit
  `Give projects a ready template and Makefile-like storage operations`.
- [ ] Step 6: Open **PR 8c**.

### Task 35: The backup plugin

**Files:** Create `plugins/backup/` (all in main); Test: `plugins/backup/tests/`.

**Interfaces:**
- **Config:** `BackupConfig(dir="~/.debox-backups", keep_last=10)`.
- **Operations:** `backup.create(dry_run=False)`, `list`, `restore(name, dry_run=False)`,
  `prune`.
- **What a backup holds:**
  - catalogs, through SQLite's backup API;
  - keyring entries through `vault.export` (child);
  - runtime scopes, the store, temp scopes and `temp/` are skipped, but each `runtime.toml` is
    kept.
- **The vault's part (from Task 17, ruled in PR 5's final review):** `backup.create` and
  `backup.restore` take a `passphrase` param (secret, asked hidden). Create passes it to
  `vault.export` as a child without `path` and stores the encrypted bytes it gets as the
  call's value. The export holds each profile's `id`. Restore copies the catalogs back
  (`vault.sqlite` and `artifacts.sqlite` too, so each profile's row and artifact return with
  its id), then passes the bytes and the passphrase to a child-only vault operation that this
  task builds: it writes each entry's secret under its `id` when an active profile has that
  id, and reports the rest (an entry whose id no active profile has; a profile that needs a
  secret no entry gives). `vault.import` is not the restore path: it adds new profiles with
  new ids, for moving profiles to another tenant or machine. Neither the bytes nor the
  passphrase reach a run.

- [ ] Step 1: Write the tests.
  - `test_backup_restores_tenant_round_trip`.
  - `test_backup_skips_runtimes_store_temp_keeps_runtime_toml`.
  - `test_prune_keeps_last`.
  - `test_restore_dry_run`.
- [ ] Steps 2–5: Fail, implement, pass, and commit `Add the backup plugin`.
- [ ] Step 6: Open **PR 8d**.

---

## Phase 9: pipeline (PRs 9a, 9b, 9c, 9d)

PRs: 9a covers Tasks 36–39, 9b Tasks 40–42, 9c Tasks 44–48, and 9d Task 49. Task 43 is
dropped.

A pipeline helps with data. It chains processors (module operations and kits) in a saved,
reviewable JSON document, and shapes the data between them. Every step is also a direct
function on an Arrow table. It replaces main's `mapping.*`.

**Rules for every task in this phase:**
- **Package:** the plugin is `plugins/pipeline/` (`debox-pipeline`, `debox_pipeline`).
  - Its `run` extra holds pyarrow, duckdb and defusedxml.
  - Its catalog is `PipelineCatalog`.
  - Documents are files in the `pipeline` scope, and so are the run folders,
    `runs/<run_id>/`.
- **A catalog of DAGs, run by hand (owner).**
  - The list, chain and handle forms all save one DAG.
  - Saved pipelines run only when the owner runs them (`debox pipeline run NAME`, `p.run()`).
  - No scheduler code.
- **Runs in main:**
  - `save` (which pins the saved queries a document names), `load`, `list`, `show` (the step
    graph as text) and `diff`;
  - `record_run`: hidden, the deferred bookkeeping target, which also prunes old failed run
    folders;
  - the direct functions (`pipeline.trim(table)` and the like), through `pipeline.step`.

  The direct functions' DuckDB code lives in `debox_pipeline/types/duckdb/` and is imported
  lazily, so the light part stays driver-free.
- **`pipeline.run(name=None, rev=None, vars={}, dry_run=False, document=None, rows=None)`
  runs in a runtime.** It takes a saved `name`, or a draft `document` in a dry run only.
  Its `plan()` walks the document, as the design's table under "Running a pipeline:
  `pipeline.run`" says. Task 41 builds the plan, and the step tasks add their rows (lake read
  and `write`: Task 39; `source`, `api`, `file` and `check`: Task 42):

  | Step | Plans |
  |---|---|
  | `source` | profile; `child db.fetch_all`; a saved query's SQL from `ask query.text(name, rev=<pinned rev>)` |
  | `api` | profile; `child httpapi.fetch_all` |
  | `file` | `child files.fetch_all` |
  | lake read | `child dataset.fetch_all` |
  | `check` | no child: the rules, compiled by `debox.core.rules`, run on the step's Parquet with the run's DuckDB, in the runtime |
  | `write` | `child dataset.write`, without a write answer when `dry_run` |
  | run folder | `ask storage.path(pipeline, runs/<run_id>, write=not dry_run)`; a dry run puts its step files in the call's temp scope instead |
  | lookups in expressions | `ask lookups.get` |
  | bookkeeping | `defer pipeline.record_run`, `defer artifacts.link(type=produced_by)` |

  The sources are built in Task 42, with the core steps.
- **The gates:**
  - every operation is a handler reached through the Dispatcher, the direct functions
    included; the CLI holds no logic;
  - lakes change only through `dataset.write`, `dataset.drop`, `dataset.contract` and
    `dataset.annotate`, and contracts can't be bypassed;
  - a write's contract is checked by `dataset.write`. A `check` step compiles its rules with
    `debox.core.rules` and runs the SQL on the step's Parquet with the run's own DuckDB, in
    the pipeline's runtime; it makes no dataset call and copies no rule code;
  - the single-`SELECT` check, the expression DSL and the rule engine are `debox.core.sql`
    (Task 19), `debox.core.dsl` and `debox.core.rules` (Task 20) (owner). The pipeline
    imports them from core, and Task 36 widens the DSL;
  - a pipeline is strictly local. Only `source` and `api` steps reach external systems, and
    files are read through the files plugin. Slices and variables never reach a source query,
    and source binds are saved constants or `p.run` scalar overrides.
- **Nothing is held in memory between steps.** Each step's output is
  `runs/<run_id>/<step-id>.parquet`, and memory holds
  `StepRef(path, schema, rows, classification)`.
- **DuckDB runs sandboxed:** `enable_external_access=false`, autoload and autoinstall off,
  `allowed_directories` = the run folder only, and `temp_directory` inside it. DuckDB handles
  are released before a run folder is deleted (Windows).
- **Classification:** the strictest input classification travels to every step output. A
  saved document never stores `allow_classification`.
- **No secrets:** no credentials, connection strings or bound values in reports, errors, run
  history, logs or saved pipeline documents.
- **Config, artifacts and QoL:**
  - `PipelineConfig(dry_run_rows=1000, keep_failed_days=7)`;
  - pipelines are artifacts, and runs link `produced_by`;
  - `pipeline.show` renders the graph as text;
  - `p.dry_run()` renders a per-step table in Jupyter;
  - `debox pipeline run @last`.

**Review focus (pipeline):**
1. **A run that fails mid-way on Windows.** The run folder must be kept and its DuckDB
   connection closed, and a later prune must remove old folders without `PermissionError`
   (Tasks 39 and 41).
2. **A join of a `confidential` lake table with an `internal` one, written to an `internal`
   lake.** It must raise `CLASSIFICATION_BLOCKED` (Task 42).
3. **An expression using a function outside the allow-list** (`read_csv('x')`, `getvariable`,
   a subquery, attribute access). It must raise `ExpressionError` when saved and when loaded
   (Tasks 36 and 38).
4. **Loading a hand-edited saved document whose sha no longer matches its file name, or that
   has a cycle.** It must give `PIPELINE_CORRUPT` / `INVALID_PIPELINE`, not run (Task 38).

### Task 36: The pipeline plugin and its expression DSL

**Files:**
- Create `plugins/pipeline/`:
  - `pyproject.toml`: `debox-pipeline`; `run` = pyarrow, duckdb, defusedxml;
  - `src/debox_pipeline/{__init__,configs}.py`: `MODULE` with `PipelineConfig`, no operations
    yet.
- Modify `src/debox/core/dsl.py` (Task 20): widen it and add variables. `to_sql`'s new return
  value also changes the `expect` rule's call in `src/debox/core/rules.py`.
- Modify the root `main` extra and `src/debox/modules.py`, and generate the plugin's README,
  as for every new plugin (Phase 6).
- Test: `tests/unit/core/test_dsl.py` (the DSL) and `plugins/pipeline/tests/test_dsl.py` (each
  allowed function run in DuckDB).

**Interfaces:**
- **`debox.core.dsl.to_sql(expr: str, columns: Collection[str], *, variables:
  Mapping[str, VarKind] = {}) -> tuple[str, list[str]]`** returns the SQL and the names of
  the scalar parameters it uses, in order. `VarKind = Literal["scalar", "list"]`.
- **Variables:** `:name` becomes `$name` for a scalar. For a list it becomes
  `(SELECT v FROM read_parquet($__list_name))`, and the runner binds that path. `x in :ids`
  and `x in (1, 2)` are allowed.
- **Allowed functions:** the 10 that main's mapping DSL allows, plus:
  - strings: `lpad rpad replace regexp_extract regexp_replace split length starts_with
    ends_with contains`, and `slice(x, start, end)` (strings and lists, 1-based inclusive like
    DuckDB `array_slice`);
  - numbers: `floor ceil abs power sqrt ln log10 exp safe_divide`
    (→ `CASE WHEN b = 0 THEN NULL ELSE a / b END`);
  - dates: `strftime date_trunc date_add date_diff extract`;
  - conditions: `case(when, then, ..., else)`, `between`, `is_null`;
  - hashing: `md5 sha256`;
  - JSON: `json_get(x, path)` (→ `json_extract_string`), `to_json`, `parse_json`;
  - lists: `list_contains list_distinct len`.
- **Anything else** raises `ExpressionError`.
- **Shared (owner):** the DSL lives in `debox.core.dsl` (Task 20). The rule engine's `expect`
  rule (`debox.core.rules`) and the pipeline both use it from core, as the import boundary
  allows; neither plugin imports the other. `to_python` stays unported, and there is no
  mapping module to keep in step.

- [ ] Step 1: Write the tests.
  - `test_each_allowed_function_runs_in_duckdb` (in `plugins/pipeline/tests/test_dsl.py`):
    parametrized over the allow-list, executed on a one-row view.
  - In `tests/unit/core/test_dsl.py`:
    - `test_scalar_variable_is_parameter`: the SQL contains `$since` and no value;
    - `test_list_variable_is_parquet_subquery`;
    - `test_disallowed[read_csv('x')|getvariable('a')|x.attr|lambda|(select 1)|__import__]`;
    - `test_unknown_variable`.
- [ ] Steps 2–5: Run the affected tests and see them FAIL, implement, run them again (PASS)
  and ruff, then commit `Add the pipeline plugin and widen the DSL`. This is a core change,
  so `uv run python scripts/affected_tests.py` selects every unit and plugin test.

### Task 37: Document model and op registry

**Files:** Create `plugins/pipeline/src/debox_pipeline/{document,ops}.py`; Test:
`plugins/pipeline/tests/test_document.py`.

**Interfaces:**
- **`@dataclass(frozen=True) Step(id: str, op: str, inputs: tuple[str, ...], args: dict)`.**
- **`@dataclass Document(name: str, steps: list[Step], vars: dict = {},
  description: str | None = None, schema_version: int = 1)`,** with methods:
  - `to_json() -> str`: canonical
    `json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False)`;
  - `sha256() -> str`;
  - `from_json(text) -> Document`;
  - `validate() -> None`: acyclic, inputs exist, ids unique and matching
    `[a-z][a-z0-9_]{0,40}`, every op known, args valid per op, expressions compile against
    the input columns known at build time (otherwise when run). It raises
    `HandlerError(INVALID_INPUT, "INVALID_PIPELINE", ...)`;
  - `order() -> list[Step]` (topological, stable).
- **`ops.py`:**
  - `@dataclass(frozen=True) Op(name, kind, arity: int | None,
    args: dict[str, tuple[type, bool]], compile: Callable | None, run: Callable | None)`,
    with `kind: Literal["source","sql","python","check","write","slice"]`;
  - `OPS: dict[str, Op]`;
  - `register(op)`.
- **Forbidden keys** in any args: `allow_classification`, `password`, `dsn`, `connection` →
  `INVALID_PIPELINE`.

- [ ] Step 1: Write the tests.
  - `test_round_trip_and_sha_stable`.
  - `test_cycle_refused`.
  - `test_unknown_input_refused`.
  - `test_unknown_op_refused`.
  - `test_forbidden_arg_refused` (`allow_classification`).
  - `test_order_is_topological`.
- [ ] Steps 2–5: Fail, implement, pass `uv run pytest plugins/pipeline -q`, then commit
  `Add the pipeline document model and op registry`.

### Task 38: The catalog: save, load, list, show, diff

**Files:** Create `plugins/pipeline/src/debox_pipeline/{catalog,store}.py`; Modify the
plugin's `MODULE` (`owns_scope=True`, `artifact_types=("pipeline",)`; `on_init` makes the
scope through `storage.ensure_module_scope`); Test: `plugins/pipeline/tests/test_store.py`.

**Interfaces:**
- **`PipelineCatalog`** (`catalogs/pipeline.sqlite`) holds:
  - `pipelines(name PK, latest_rev, created_at, updated_at, description)`;
  - `pipeline_revisions(name, rev, sha256, path, created_at, PK(name, rev))`;
  - the run index, which `record_run` writes (Task 41).
- **`PipelineStore(catalog, folder)`,** where `folder` is the `pipeline` scope's path from
  `storage.path(pipeline, write=True)`, asked as its owner:
  - `save(doc: Document) -> dict`: writes `<name>.<sha[:12]>.json` into the scope with
    exclusive create, then returns `{"name", "rev", "sha256", "path"}`. Saving identical
    content returns the existing revision. A new pipeline registers a `pipeline` artifact
    (`artifacts.register`, as owner).
  - `load(name, rev: int | None = None) -> Document`: re-hashes the file and raises
    `PIPELINE_CORRUPT` on a mismatch, then validates.
  - `list() -> list[dict]` and `show(name) -> dict`, which lists revisions with step
    summaries (op and inputs).
  - `diff(name, a, b) -> dict`: what changed between two revisions, step by step.
- **Names** follow the query name rule (ported from `main:src/debox/queries/`).

- [ ] Step 1: Write the tests.
  - `test_save_then_load_same_document`.
  - `test_identical_save_reuses_revision`.
  - `test_edited_file_is_corrupt`.
  - `test_saved_file_holds_no_profile_secrets`: save a source step with a profile name, and
    assert the file has no keys beyond the document's.
  - `test_save_registers_pipeline_artifact`.
  - `test_diff_lists_changed_steps`.
- [ ] Steps 2–5: Fail, implement, pass `uv run pytest plugins/pipeline -q`, then commit
  `Add the pipeline catalog`.

### Task 39: The runner: run folders, Parquet refs, classification, dry run

**Files:**
- Create `plugins/pipeline/src/debox_pipeline/types/duckdb/runner.py` (DuckDB is imported
  only under `types/duckdb/`, lazily).
- Modify `plugins/dataset/src/debox_dataset/handlers.py`:
  - `dataset.write` accepts a `parquet` param instead of a value: a path inside a pipeline
    run folder or, when `dry_run=True`, inside the call's own temp scope, where a dry run's
    step files are. Any other path is refused. It streams the file with
    `pyarrow.dataset.dataset(path).scanner().to_reader()` into `write_deltalake`, and the
    contract view registers that Arrow dataset, as Task 21a's staged rows are (ruling C6:
    the contract's DuckDB reads no file, so never `read_parquet`);
  - classification comes from the internal `classification` param, which only a child
    dispatch (the pipeline's) sets. A user param of that name is refused.
- Test: `plugins/pipeline/tests/test_runner.py`.

**Interfaces:**
- **`@dataclass(frozen=True) StepRef(path: Path, columns: dict[str, str], rows: int,
  classification: str | None)`.**
- **`Runner(folder, context, run_id, *, dry_run: bool, sample_rows: int = 1000)`:**
  - `folder` is the run folder the plan granted, and `context` makes the planned child calls
    (a runtime never sees `DEBOX_HOME`). `sample_rows`, the rows a dry run reads from each
    source, comes from the call's `rows`, or else `PipelineConfig.dry_run_rows`;
  - `run(doc: Document, overrides: Mapping[str, Any]) -> dict`;
  - the report is `{"run_id", "dry_run", "steps": [{"id","op","rows","columns","seconds",
    "findings"?,"sample"? (dry run: 5 rows)}], "variables": {...},
    "writes": [{"table","version"}], "kept"?: path}`.
- **Behaviour:**
  - **The run folder** is `runs/<run_id>/` in the `pipeline` scope, from the plan's
    `ask storage.path(pipeline, runs/<run_id>, write=not dry_run)`. A dry run gets no write
    path, so its step files go in the call's temp scope. Each run has its own sandboxed
    DuckDB with `allowed_directories=[that folder]`.
  - **DuckDB ops:**
    `COPY (<compiled select over read_parquet(input paths)>) TO '<step>.parquet' (FORMAT parquet)`.
  - **Python ops:** batches.
  - **Write ops:** a child `dataset.write` with the `parquet` param, planned
    `child dataset.write`. In a dry run the child is `dataset.write(dry_run=True)`, which
    evaluates the contract only, so nothing is written.
  - **Classification** is the strictest of the inputs.
    - *Note from Task 18b:* before the runner reads a cursor step's level, add an optional
      `classification` to `BatchMessage` (additive, no schema bump) and set it on the first
      message and on both executors' open outcomes. Today an open cursor's batches carry no
      level; it reaches main only with the close.
  - **Clean-up:** close DuckDB, then delete the folder on success or a dry run. On failure
    keep it and name it in the report. The runner holds a lock file in the run folder while
    it runs. The runtime is granted only its own run folder, so pruning old folders is
    `record_run`'s job (Task 41). A dry run's folder is in the call's temp scope, so it also
    goes when that scope is discarded.
  - Run history records `dry_run: true` for dry runs.
- **Ops in this task** (to prove the runner): `lake(table)`, `table="alias.table@N"` for
  version N (a child `dataset.fetch_all`, written to Parquet; classification = the lake's), `filter(expr)`, and
  `write(table, mode="append"|"overwrite")`.

- [ ] Step 1: Write the tests.
  - `test_run_lake_filter_write`: the target gets rows, the report names the version, and the
    run folder is gone.
  - `test_no_arrow_table_held_between_steps`: patch `pyarrow.Table.from_batches`/`read_table`
    to raise inside the runner, and the run still succeeds.
  - `test_dry_run_writes_nothing_and_cleans_up`: the Delta version is unchanged, and run
    history says `dry_run`.
  - `test_dry_run_reports_contract_failure`.
  - `test_failed_run_keeps_folder_and_closes_duckdb`: a later `shutil.rmtree` succeeds.
  - `test_classification_param_not_user_settable`.
  - `test_parquet_param_outside_runs_refused`.
  - `test_dry_run_parquet_in_call_temp_scope_accepted`: a dry run's `dataset.write` takes a
    step file from the call's temp scope; the same path without `dry_run` is refused.
  - `test_confidential_join_into_internal_lake_blocked` needs `join`, so Task 42 adds it.
- [ ] Steps 2–5: Fail, implement, pass `uv run pytest plugins/pipeline plugins/dataset -q`,
  then commit `Run pipeline documents over Parquet step files`.
- [ ] Step 6: Open **PR 9a**.

### Task 40: Builder API (list, chain, handles) and direct functions

**Files:** Create `plugins/pipeline/src/debox_pipeline/{builder,facade}.py` (the session's
`pipeline` facade: `Pipeline`, `load`, `list`, `show`, and one direct function per registered
op, generated from `OPS`); Test: `plugins/pipeline/tests/test_builder.py`.

**Interfaces:**
- **`Pipeline(name: str, steps: list[StepSpec] | None = None, *, session=None)`,** where
  `StepSpec` is what `pipeline.<op>(**args)` returns when called without a table.
- **For every op `x`, `p.x(*inputs: Handle, **args) -> Handle`:**
  - with no handles given it takes the last step's output;
  - a `Handle` exposes every op as a method (`handle.x(...)` means `p.x(handle, ...)`), so
    `Pipeline(...).lake(...).filter(...).write(...)` chains, and `o = p.lake(...)` keeps a
    handle for branches;
  - `Handle.pipeline` returns the owner, so `.dry_run()`/`.save()` work at the end of a
    chain;
  - the list, chain and handle forms all save one DAG.
- **`p.dry_run(rows=None) -> Item`, `p.run(**vars) -> Item`, `p.save() -> Item`,
  `p.document -> Document`:**
  - `run` and `dry_run` dispatch `pipeline.run` (`dry_run=True` for a dry run). When `p` has
    no unsaved changes they pass its name and saved revision; otherwise they pass
    `document=p.document`. So `p.dry_run()` works on a draft, and `p.run()` on a draft is
    refused with the hint `p.save()`;
  - `p.dry_run(rows=...)` passes `rows`, the cap on rows read from each source, which
    defaults to `PipelineConfig.dry_run_rows`;
  - `p.dry_run()` renders a per-step table in Jupyter.
- **Direct call:** `pipeline.filter(table: pa.Table, expr)` (on a session's `pipeline`
  facade) dispatches `pipeline.step` with the Arrow value and returns an Arrow table.
  `pipeline.step` runs in main: the single op in a throwaway run folder (a temp scope from
  `storage.temp_create`), then it reads the result back.

- [ ] Step 1: Write the tests.
  - `test_three_forms_give_same_document`: list, chain and handles give equal `to_json()`.
  - `test_direct_function_on_arrow`: `pipeline.filter(t, "a > 1")` returns an Arrow table
    with 1 row.
  - `test_handles_allow_fan_in`: a union of two handles.
  - `test_run_on_draft_refused_with_save_hint`: `p.run()` on a draft that was never saved is
    refused, and the hint is `p.save()`.
- [ ] Steps 2–5: Fail, implement, pass `uv run pytest plugins/pipeline -q`, then commit
  `Add the pipeline builder and direct functions`.

### Task 41: Handlers, the run plan, CLI and README

**Files:**
- Create `plugins/pipeline/src/debox_pipeline/{handlers,cli}.py`.
- Modify the plugin's `MODULE` (its handlers) and `plugins/pipeline/README.md` (below the
  notes markers: the three forms and the dry run).
- Test: `plugins/pipeline/tests/test_handlers.py`.

**Interfaces:**
- **Run in main:**
  - `pipeline.save` (S1, `document`): validates the document and its expressions, then saves
    it (Task 38);
  - `pipeline.load(name, rev=None)`, `pipeline.list`, `pipeline.show(name)` and
    `pipeline.diff(name, a, b)` (S0); `show` renders the step graph as text;
  - `pipeline.step` (value in, value out): the direct functions;
  - `pipeline.record_run` (hidden, child-only), the deferred target: it writes the run index,
    then prunes failed run folders older than `keep_failed_days` (as owner, through
    `storage.path(write=True)`), skipping any whose lock file is held. Every real run asks
    for it once as it ends, failed or not (in a `finally`), so a run that fails early still
    records and prunes. A run whose worker never starts or crashes sends no effects; the
    next recorded run prunes its folder. A dry run defers nothing.
- **Runs in a runtime:** `pipeline.run(name=None, rev=None, vars={}, dry_run=False,
  document=None, rows=None)` (S1). There is no separate dry-run operation.
  - A dry run stays S1 (owner): it is a flag on `pipeline.run`, as the design has it, so an
    archived tenant refuses it like any run.
  - It takes exactly one of `name` (a saved revision) and `document` (a draft). `document`
    without `dry_run=True` is refused with `INVALID_PARAMS` and the hint to save first
    (`p.save()`).
  - `rows` caps the rows read from each source in this dry run, and defaults to
    `PipelineConfig.dry_run_rows`. It too is refused without `dry_run=True`.
  - Its `plan()` walks the document (the saved revision's, or the draft) by the table in this
    phase's rules: the run folder, each step's row, the lookups its expressions name
    (`ask lookups.get`), and the bookkeeping (`defer pipeline.record_run`,
    `defer artifacts.link(type=produced_by)`).
- **CLI:** `debox pipeline list|show NAME|diff NAME A B|run NAME [--var k=v] [--rev N]
  [--dry-run [--rows N]]`, and `debox pipeline run @last`. `--var k=v` values are parsed as
  JSON when valid, otherwise as strings. Lists are allowed only for variables declared as
  lists.

- [ ] Step 1: Write the tests.
  - `test_saved_pipeline_reruns_from_fresh_session`: save in one session, close it, then
    `pipeline.load(name).run()` in a new one.
  - `test_cli_run_and_dry_run`.
  - `test_run_history_has_no_bound_values`: run with `--var since=SECRET123` and assert it's
    absent from the stored run.
  - `test_unknown_pipeline` (`PIPELINE_NOT_FOUND`).
  - `test_old_run_folders_pruned`: `record_run` prunes failed folders older than
    `keep_failed_days` and keeps one whose lock file is held.
  - `test_failed_run_records_and_prunes`: a run that fails at its first step still writes
    the run index and prunes old failed folders.
  - `test_dry_run_draft_never_saved`: `p.dry_run()` on a pipeline never saved runs every
    step, writes nothing and saves no revision.
  - `test_document_without_dry_run_refused`: `pipeline.run(document=...)` without `dry_run`
    gives `INVALID_PARAMS` with the hint `p.save()`, and `rows` without `dry_run` is refused
    too.
  - `test_dry_run_rows_caps_each_source`: `rows=2` reads 2 rows from each source, whatever
    `dry_run_rows` says.
  - `test_cli_rows_reaches_dry_run`: `--dry-run --rows 2` dispatches `rows=2`.
  - `test_run_plan_names_folder_steps_and_bookkeeping`: `runtimes.explain` lists them.
  - `test_show_renders_step_graph_as_text`.
  - `test_run_at_last`.
- [ ] Steps 2–5: Fail, implement, pass `uv run pytest plugins/pipeline -q` and
  `ruff format --check .`, then commit `Add pipeline handlers, the run plan and the CLI`.

### Task 42: Core step catalogue and sources

**Files:** Create `plugins/pipeline/src/debox_pipeline/steps/{columns,cleaning,rows,combine,
checks,io,sources}.py` (each registers into `OPS`); Modify
`plugins/pipeline/src/debox_pipeline/handlers.py` (`pipeline.save` pins saved queries) and
`types/duckdb/runner.py` (runs a `check` step's compiled rules); Test:
`plugins/pipeline/tests/test_steps_core.py`, `test_sources.py`.

**Ops (args):**
- **columns:** `select(columns)`, `drop(columns)`, `rename(mapping)`, `map(mapping)` /
  `add(mapping)` (expressions; `map` keeps only the mapped columns plus `keep=[...]`, `add`
  keeps all), `cast(mapping)`, `reorder(columns)`.
- **cleaning:**
  - `trim(columns=None)`, `blank_to_null(columns=None)`, `fill_null(mapping)`,
    `standardize_case(columns, case="upper"|"lower"|"title")`;
  - `dedupe(keys, keep="first"|"last", order_by=None)`: `QUALIFY row_number()`, refusing
    `keep` without `order_by` unless `keep="first"` with input order kept through a `__row`
    column;
  - `drop_empty_rows()`.
- **rows:** `filter(expr)`, `sort(by, descending=False)`, `limit(n)`,
  `top_n(n, by, per=None)`, `sample(n | fraction, seed)`.
- **combine:**
  - `join(on, how=inner|left|full|anti|semi, suffix="_right")`, two inputs;
  - `union(by_name=True)`, any number of inputs;
  - `lookup(column, mapping | table, to, on_missing="error"|"null")`, where `error` uses
    DuckDB `error()` with `debox pipeline: a lookup has no entry for a source key`.
- **checks:** `check(rules)`, where error-level failures stop the run with `CHECK_FAILED` and
  the verdicts. The rules are compiled by `debox.core.rules` (Task 20), the engine dataset
  uses, and run on the step's Parquet with the run's own DuckDB, inside the pipeline's
  runtime (owner). The step makes no dataset call, plans no child and copies no rule code.
  The output is the input, unchanged; the step reuses the file.
- **io:**
  - `file(scope, path, format="csv"|"parquet"|"json")`: planned as `child files.fetch_all`
    (Task 23), with `path` split into `dir` and `name`, so the files plugin refuses paths
    that leave the scope;
  - `sql(query)`: one `SELECT`, checked with `debox.core.sql` (Task 19) as
    `dataset.fetch_*(sql=...)` is, with inputs visible as views named by step id: the run's
    DuckDB is opened with `sandbox_statements(allowed=[the run folder], temp=<the run
    folder>)`, the query passes `single_select`, and every DuckDB error goes through
    `sql_error`. None of the three is copied into the pipeline. The last of those SETs is
    `lock_configuration`, after which DuckDB refuses every `SET`: the pipeline runs every
    setting it needs (threads, memory limit, anything else) before `sandbox_statements`,
    never after, and passes every folder its steps read or write in `allowed` when it opens
    DuckDB (the run folder), because no folder can be added once the connection is locked.
- **sources:**
  - `source(profile, query | saved_query, binds)`: plans the profile and
    `child db.fetch_all`;
  - saved queries are pinned (owner). `pipeline.save` reads each saved query's current
    revision with a child call to `query.show(name)` and stores `saved_query` and `rev` in
    the step. The plan reads the SQL with `ask query.text(name, rev=<pinned rev>)` and puts
    it in the child's params. A pinned revision that is gone fails the plan with
    `QUERY_NOT_FOUND`, and the hint names the pipeline, the step and the revision and says
    to save the pipeline again. A draft's dry run reads the current revision;
  - `api(profile, ...)`: plans the profile and `child httpapi.fetch_all`;
  - `SOURCE_TRUNCATED` unless `max_rows` is set;
  - binds are only constants or scalar `p.run` overrides.
- **Dry runs** (note from Task 18b): a step that writes to the lake (a `write`, or a source
  fetched with `to=`) passes the run's `dry_run=True` to its `dataset.write` child. The child
  plans a read path and no register only when its own `dry_run` is set.

- [ ] Step 1: Write the tests. Each step test is parametrized, runs the op directly on a small
  Arrow table, and compares exact output rows. Include:
  - `test_lookup_missing_key_errors`;
  - `test_sql_step_refuses_non_select`;
  - `test_file_source_outside_scope_refused`;
  - `test_check_step_stops_run`;
  - `test_check_step_plans_no_child`;
  - `test_check_step_verdicts_match_dataset_check`: the same rules on the same rows give the
    same verdicts through a `check` step and through `dataset.check`;
  - `test_confidential_join_into_internal_lake_blocked` (deferred from Task 39): a join of a
    `confidential` lake table with an `internal` one, written to an `internal` lake, raises
    `CLASSIFICATION_BLOCKED`;
  - `test_source_plans_profile_and_db_fetch_all`;
  - `test_save_pins_saved_query_revision`: a query changed after the save doesn't change the
    rerun;
  - `test_saved_query_sql_asked_from_query_text` (at the pinned revision);
  - `test_pinned_query_revision_gone_fails_with_hint` (`QUERY_NOT_FOUND`);
  - `test_source_truncated_unless_max_rows`;
  - `test_api_plans_httpapi_fetch_all`.
- [ ] Steps 2–5: Fail, implement, pass `uv run pytest plugins/pipeline -q`, then commit
  `Add the core pipeline steps and sources`.
- [ ] Step 6: Open **PR 9b**.

### Task 43: Retire `mapping.*` (dropped)

Dropped: the rewrite has no mapping module, so there is nothing to retire.

### Task 44: `merge` writes

**Files:** Modify `plugins/dataset/src/debox_dataset/handlers.py` and `types/delta/` (the
`merge` mode that `dataset.write` declares in Task 18), the pipeline `write` op and both
plugins' READMEs; Test: `plugins/dataset/tests/test_merge.py`.

**Interfaces:**
- **`dataset.write(mode="merge")`** needs `keys`. It runs `DeltaTable.merge(source, predicate
  on keys).when_matched_update_all().when_not_matched_insert_all().execute()`.
- **The contract view** is the merged result, computed in DuckDB as existing anti-joined on
  keys `UNION ALL BY NAME` new.
- **Duplicate source keys** are refused with `MERGE_DUPLICATE_KEYS`.
- **The pipeline `write` op** takes `mode="merge"` and `keys`.

- [ ] Step 1: Write the tests.
  - `test_merge_updates_and_inserts`.
  - `test_merge_needs_keys`.
  - `test_merge_duplicate_source_keys_refused` (`MERGE_DUPLICATE_KEYS`).
  - `test_merge_checks_contract_on_result`.
- [ ] Steps 2–5: Fail, implement, pass `uv run pytest plugins/dataset plugins/pipeline -q`,
  then commit `Add merge writes`.

### Task 45: Shape and analytics

**Files:** Create `plugins/pipeline/src/debox_pipeline/steps/{shape,analytics}.py`; Test:
`plugins/pipeline/tests/test_steps_shape.py`.

**Ops:**
- `group_by(keys, agg: {out: "sum(x)" | "count(*)" | "geomean(x)" | ...}, rollup=False,
  cube=False, grouping_sets=None)`, which adds a `level` column from `GROUPING(...)` when a
  roll-up option is used;
- `pivot(on, values, agg)` and `unpivot(columns, name="name", value="value")`;
- `explode(column)` (`UNNEST`);
- `window(order_by, per=None, outputs={out: "row_number()" | "rank()" | "dense_rank()" |
  "lag(x, 1)" | "lead(x)" | "first(x)" | "last(x)" | "cumsum(x)" | "cumcount()" |
  "cummin(x)" | "cummax(x)" | "cumprod(x)" | "moving_avg(x, n)"})`;
- `ratio_to_total(column, per=None, out)`, `pct_change(column, order_by, per=None, out)`, and
  `cagr(start, end, periods, out)`.

**Aggregates** go in the DSL allow-list only inside `agg`/`outputs`: `sum avg min max count
count_distinct median geomean product`. `geomean` is `exp(avg(ln(x)))`, with non-positive
values giving NULL and the docs saying so. `cumprod` is `exp(sum(ln(x)))` over the window,
with the same rule.

- [ ] Step 1: Write exact-output tests per op.
  - `test_rollup_adds_subtotals_and_level`.
  - `test_cumsum_per_group`.
  - `test_geomean_ignores_nonpositive`.
  - `test_pct_change_first_row_null`.
- [ ] Steps 2–5: Fail, implement, pass `uv run pytest plugins/pipeline -q`, then commit
  `Add pipeline shape and analytics steps`.

### Task 46: Slices and variables

**Files:** Create `plugins/pipeline/src/debox_pipeline/steps/slices.py`; Modify
`types/duckdb/runner.py` (variables resolved in topological order and bound at compile time);
Test: `plugins/pipeline/tests/test_slices.py`.

**Ops:**
- `slice(name, from_=step | "alias.table", where=None, columns=None, offset=None,
  length=None, distinct=True)`; a lake table is planned as a lake read
  (`child dataset.fetch_all`):
  - one column gives a list variable, a Parquet file with column `v`;
  - a one-column, one-row result with `scalar=True` gives a scalar;
  - several columns give a temporary table, `name` usable as a view in later
    `sql`/`join`/`lookup` steps.
- `var(name, value)`: a constant (a JSON scalar or list; a list is written to Parquet when the
  run starts).

**Rules:**
- `p.run(name=value)` overrides a variable, but its kind must match.
- The dry run shows the first 20 values and a count.
- Slice outputs are not inputs to the chain: the `Handle` returned is the slice's input, so
  chaining continues.

- [ ] Step 1: Write the tests.
  - `test_list_slice_filters_later_step`.
  - `test_slice_table_usable_in_sql_step`.
  - `test_override_kind_mismatch` (`INVALID_VARIABLE`).
  - `test_variable_never_in_source_binds`: a `source` step arg that references `:x` is
    refused (`INVALID_PIPELINE`).
  - `test_dry_run_shows_truncated_list`.
- [ ] Steps 2–5: Fail, implement, pass `uv run pytest plugins/pipeline -q`, then commit
  `Add pipeline slices and variables`.

### Task 47: JSON steps

**Files:** Create `plugins/pipeline/src/debox_pipeline/steps/json.py`; Test:
`plugins/pipeline/tests/test_json.py`.

**Ops:**
- `json_flatten(column, prefix=None, depth=1)`: infer keys from the data (`json_keys` over the
  input), then one column per key, read with `json_extract_string`;
- `json_explode(column, path)`: `UNNEST(json_extract(col, path)::JSON[])`.

- [ ] Step 1: Write the tests.
  - `test_flatten_nested_object`.
  - `test_explode_array`.
  - `test_invalid_json_row_is_null_not_crash`.
- [ ] Steps 2–5: Fail, implement, pass `uv run pytest plugins/pipeline -q`, then commit
  `Add pipeline JSON steps`.

### Task 48: XML steps

**Files:** Create `plugins/pipeline/src/debox_pipeline/steps/xml.py` (defusedxml is in the
plugin's `run` extra and in main's `main` extra); Modify the plugin's README; Test:
`plugins/pipeline/tests/test_xml.py`.

**Ops** (Python, in batches of 10,000 rows):
- `xml_get(column, path, out)`;
- `xml_explode(column, path, fields: {out: relative path})`.

**Rules:**
- The path subset is `/a/b`, `//b`, `@attr`, `text()`, compiled by a small parser into
  `ElementTree.iterfind` paths. Anything else gives `INVALID_PIPELINE`.
- Parsing uses `defusedxml.ElementTree.fromstring`, imported lazily (`DRIVER_MISSING` if
  absent).
- A malformed document gives NULL for that row plus a count in the step findings.

- [ ] Step 1: Write the tests.
  - `test_xml_get_attribute_and_text`.
  - `test_xml_explode_lines`.
  - `test_entity_expansion_refused`: a billion-laughs document gives a NULL row and a
    finding, without hanging.
  - `test_unsupported_xpath_refused`.
- [ ] Steps 2–5: Fail, implement, pass `uv run pytest plugins/pipeline -q`, then commit
  `Add pipeline XML steps`.
- [ ] Step 6: Open **PR 9c**.

### Task 49: Each pipeline's own runtime

**Files:** Modify `plugins/pipeline/src/debox_pipeline/handlers.py` and
`src/debox/runtimes/handlers.py` (`runtimes.ensure`, `runtimes.conflicts`); Test:
`plugins/pipeline/tests/test_runtime.py`, `tests/unit/runtimes/test_ensure.py`.

**Interfaces:**
- **Consumes:** `planner.use_runtime`, `Planner.for_explain` (Task 4); dedicated runtimes in
  `RuntimeExecutor` (Task 15).
- **Produces:**
  - **The runtime `pipeline.run` uses:**
    - `pipeline.run`'s plan calls `use_runtime(f"pipeline-{name}",
      made_for=f"pipeline:{name}")`;
    - or, when the document has `runtime = "<name>"`, `use_runtime(name)`, which must have
      every planned feature (`FEATURE_MISSING` otherwise).
  - **`runtimes.ensure(operation: str, params: Mapping, dry_run=False)`:** hidden,
    child-only, S1. It plans the operation and creates or updates its runtime
    (`env_add` / `env_remove`) without running it. It returns the features and what it
    installed.
  - **`pipeline.prepare(name, rev=None, dry_run=False)` (S1, main)** child-dispatches
    `runtimes.ensure("pipeline.run", {name, rev}, dry_run)`.
  - **`runtimes.conflicts(features) -> {conflicts: [[feature, feature], ...]}`** (hidden, S0)
    reads the root `[tool.uv] conflicts`.
  - **`pipeline.save`** plans the new revision on `Planner.for_explain` and refuses a clash
    with `ENV_CONFLICT`, naming the features.
  - **Rules:**
    - a new revision also removes the features the pipeline no longer needs (`env_remove`):
      `ensure_runtime` (Task 15a) only ever adds to a pipeline's own runtime, so this task's
      revision step does the removing, and `test_new_revision_updates_runtime_features`
      covers a dropped feature;
    - an expired pipeline runtime is rebuilt before the next run;
    - two runs of one pipeline share its runtime;
    - `runtimes.gc` removes a pipeline runtime whose pipeline artifact is gone.

- [ ] Step 1: Write the tests.
  - `test_run_uses_own_runtime_never_default`.
  - `test_prepare_builds_runtime_without_running`.
  - `test_prepare_dry_run_lists_installs`.
  - `test_new_revision_updates_runtime_features`.
  - `test_same_features_leave_runtime_alone`.
  - `test_save_refuses_conflicting_features`.
  - `test_named_runtime_missing_feature_refused`.
  - `test_dry_run_uses_same_runtime_and_writes_nothing`.
  - `test_gc_removes_runtime_of_deleted_pipeline`.
- [ ] Steps 2–5: Fail, implement, pass `uv run pytest plugins/pipeline tests/unit/runtimes
  -q`, then commit `Run each pipeline in its own runtime`.
- [ ] Step 6: Open **PR 9d**.

---

## Phase 10: finish

### Task 50: Docs, measurement, QoL sweep, final review
- [ ] Rewrite `README.md` around tenants, workspaces (main, projects, runtimes), plugins and
  kits, and the data flows. Include one end-to-end example that really runs:
  1. create a tenant, a lake and a profile;
  2. `db.fetch_all(..., to=...)`;
  3. `dataset.check`;
  4. save a pipeline and run it by hand.

  Regenerate every plugin README.
- [ ] Measure start-up time. Record the numbers under "Left to the builder" in the
  design, with the warm-pool recommendation:
  - a cold `db.fetch_all` with pyarrow and the driver imported;
  - a `files.fetch_all` of a small CSV.
- [ ] Run the QoL sweep: check every operation against baseline items 1–9, then list and fix
  the gaps.
- [ ] Run the full suite, the e2e job and ruff on Linux, macOS and Windows (CI).
- [ ] Do a whole-branch review on the most capable model:
  - single gate, tickets single-use, no secrets, runtimes and projects apart;
  - Windows;
  - missing QoL.
- [ ] Update the design's status, then open the final PR. It needs the owner's OK.
