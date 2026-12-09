# AGENTS.md: rules for AI agents working on debox

This file is the single source of rules for every coding agent (Claude Code, Codex, Cursor,
Copilot and others). `CLAUDE.md` only imports it. Follow it for every change. When a person's
request in the conversation conflicts with it, ask, then do what the person says.

## Read first

- Design: `docs/superpowers/specs/2026-12-08-debox-design.md`, the one design. It merged
  the foundation, pipeline, runtimes, plugins and projects designs on 2026-12-08.
- Plan: `docs/superpowers/plans/2026-12-07-runtimes-and-plugins.md`. Phases 1–3 were built
  from an earlier plan, now removed; the old plans and designs stay readable with
  `git show c2b9c7d:docs/superpowers/<plans|specs>/<file>`.
- Setup and layout: `README.md`. Toolkit: `toolkit/README.md`, `toolkit/tools/README.md`,
  `toolkit/template/README.md`.
- Read the code you will touch and its tests before you change it. Copy the closest existing
  example (a handler, an adapter, a tool) instead of inventing a new shape.

## Architecture rules (never break these)

Design: `docs/superpowers/specs/2026-12-08-debox-design.md`. The old code stays readable
with `git show dc3289409f21:<path>` (the last commit before the rewrite merged into `main`).

- **Every call goes through a handler and the Dispatcher** (CLI, notebooks, scripts, sessions).
  Only unit tests may drive a handler or internals directly.
- **Handlers have a lifecycle.** Subclass `debox.dispatch.Handler`, give it a stable
  `<module>.<operation>` name, a `params_cls`, a `safety_tier`, a `module` and `runs_in`
  (`"main"` by default; `"runtime"` for anything that touches a driver, a Delta table or a
  remote system; `register` refuses other values with `INVALID_RUNS_IN`). Implement
  `on_init`, `on_handle` and `on_shutdown` (it must tolerate a partial init). Never call the
  hooks yourself. Raise `HandlerError` for expected failures; give it a `hint` that says how to fix it.
- **Params and configs are typed.** Every operation takes keyword-only `Params`
  (refused with `INVALID_PARAMS` on unknown, missing or mistyped keys). Every module and engine has a
  frozen `kw_only` `Config`. There is no settings file.
- **Errors are safe to persist.** No credentials, connection strings or bound values in results,
  messages, run history or logs.
- **Contracts are versioned** (`debox.contracts`). Readers ignore unknown fields and reject other
  schema versions; removing or changing a field needs a new schema version.
- **Git holds fresh source only.** State lives under `DEBOX_HOME`
  (`tenants.sqlite`, `tenants/<t>/{catalogs/<module>.sqlite, files/, temp/}`), never in the repo.

## Core packages and modules

- Core packages: `debox.core` (ages, catalog, checkout, classification, config, dsl, errors, ids,
  jupyter, locks, names, packages, params, paths, rules, shell, sizes, sql, tenant),
  `debox.dispatch` (Handler, Dispatcher, `ModuleSpec`) and `debox.contracts`. They are the only
  debox code a module or plugin may import.
- The repository is a uv workspace (`[tool.uv.workspace] members = ["plugins/*"]`). The managing
  modules (tenants, storage, notebook, runs, artifacts, vault, runtimes) live in `src/debox/`;
  every other feature is a **plugin**, `plugins/<name>/` (package `debox-<name>`, import name
  `debox_<name>`). Read `plugins/README.md` before you add or change one. Plugins that exist
  only for tests carry `[tool.debox] internal = true` (`plugins/echo/`).
- **Main's environment is light.** Base dependencies are `pyarrow` and `tzdata` (Windows only).
  The `main` extra adds what main itself uses (duckdb, keyring, requests, cryptography,
  defusedxml) and every first-party plugin (`debox-dataset`, a workspace source, never a base
  dependency); `notebook` adds JupyterLab. Runtimes install `debox` with no extras plus the
  plugin features a call needs. Drivers live in plugin extras, never in main's.
- `debox.modules.MANAGING` lists the managing modules; the worker reads it and loads a plugin
  by name. `MODULES` adds the `MODULE`s of the plugins `FIRST_PARTY` names, imported on its
  first read. A new first-party plugin goes in the `main` extra, `[tool.uv.sources]` and
  `FIRST_PARTY`.
- A module lives in `src/debox/<module>/` and exports `MODULE` (a `ModuleSpec`: name,
  `config_cls`, `handlers`, `owns_scope`, `artifact_types`, `connector_configs`). Engines live in
  `<module>/types/<engine>/`.
- Create tenants with `debox tenant create NAME`; every other operation runs in a tenant.

## Import boundary (enforced by `tests/unit/core/test_architecture.py`)

- A module or plugin imports only itself, `debox.core.*`, `debox.dispatch` and
  `debox.contracts`. Another module is reached through child dispatch (`context.dispatch`),
  never by import. A plugin's light part (everything outside `types/`) imports with only
  `debox` installed.
- Drivers (`oracledb psycopg paramiko exchangelib keyring deltalake duckdb`) are imported only in
  `<module>/types/<engine>/` (in a plugin: `plugins/<name>/src/debox_<name>/types/<engine>/`).
  `keyring` only in `vault`; `deltalake` and `duckdb` only in
  `dataset` and `pipeline`. Import drivers lazily.
- `debox.cli` and `debox.api` import only each module's `cli` and `facade` submodules and `MODULE`
  (a plugin's too, through `debox.modules`).
- The checker is `scripts/architecture.py`; run it with `uv run python scripts/architecture.py`.

## Quality of life is a requirement

Every operation meets the QoL baseline: errors say how to fix them (`hint`, close-name
suggestions), optional things have defaults, missing params are prompted for in a terminal,
`--json` everywhere, shell completion, `@last` / `@last-run`, notebook niceties
(`_repr_html_`, `to_arrow()`, real signatures), `dry_run=True` for multi-item changes, and
`debox doctor`. **Reviews flag missing QoL as a finding.**

## Instant toolkit and utility box

- `toolkit/` is a separate project (`debox-kit`). Tools never import debox or `debox_kit`.
- Each tool is one folder under `toolkit/tools/<name>/` with exactly: `.env`, `<name>.py`,
  `pyproject.toml`, optional generated `README.md`, and its tests in `tests/` (never
  bundled). It runs with `uv run`.
- Utilities live in their own folder, `toolkit/utils/<name>/`, with the same contract and
  `kind = "utility"` in `[tool.kit]` (see the utility box design).
- `.env` holds empty values or `<placeholders>` only. Never commit real values.
- The shared block (`template/kit_common.py`, and `kit_util.py` for utilities) is edited in
  the template, then copied with `template/sync_common.py`. Never edit a copy in a script.
- README text above the notes markers is generated by `template/gen_readmes.py`; regenerate
  after changing `.env`, `RULES`, the docstring or `[tool.kit]`.
- debox reaches the toolkit only through the `toolkit.*` handlers and the Dispatcher.
- Full rules: `toolkit/tools/README.md`.

## Coding standards

- Python 3.12 only (`>=3.12,<3.13`). `from __future__ import annotations` at the top.
- `ruff` is the law: line length 100, rules `E F I B UP SIM`. Format with `ruff format`.
- Type every public function. Prefer `dataclass`, `StrEnum`, `Protocol` and `Path` over dicts,
  bare strings and `str` paths.
- Small functions with one job. Name things after what they mean in the domain.
- Raise `HandlerError(category, CODE, message)` for expected failures, with a stable
  upper-case code. Do not catch broad `Exception` except at a boundary that reports it.
- Each dependency is an optional extra with a lower bound (toolkit: lower bound and a cap on
  the next major). Add it with `uv add --optional <extra>`, commit `uv.lock`.
- Code must work on Linux and Windows: `pathlib`, no shell-only tricks, explicit encodings.
- Write atomically: stage, then `os.replace`. Check paths stay inside their scope or home.
- Comments say why, not what. No commented-out code, no `TODO` without a plan task.

## Tests

- Test-driven: write the failing test, watch it fail, write the smallest code that passes,
  refactor, commit.
- Unit tests in `tests/unit/` (mirroring the package), integration tests in
  `tests/integration/` marked `integration` plus the engine marker (`oracle`, `postgres`,
  `sftp`). A toolkit tool's or utility's tests live in its own `tests/` folder
  (`toolkit/utils/<name>/tests/test_<name>.py`); the kit's own tests and the shared harness
  (`tool_harness.py`) live in `toolkit/tests/`. A plugin's tests live in `plugins/<name>/tests/`.
- Unit tests need no network, no database and no driver: inject fake adapters or fake
  drivers. Use `tmp_path`; the root `conftest.py` gives every test a temporary `DEBOX_HOME`.
- Test behaviour through the Dispatcher when you test an operation end to end; drive a
  handler directly only for lifecycle and edge cases.
- Cover the failure paths: invalid input, refused permission, partial init, and that no
  secret appears in output, errors or stored runs.
- A bug fix starts with a test that reproduces it.
- Never skip, delete, loosen or `xfail` a test to get green. Fix the cause.
- **Run only the tests your change can affect.** Tests mirror the package
  (`tests/unit/<module>/` for `src/debox/<module>/`), and a module depends only on itself and
  the core packages (`core`, `runtime`, `contracts`), so:
  - a change inside one module runs that module's tests (`uv run pytest tests/unit/<module>`);
  - a change inside a plugin runs that plugin's tests (`plugins/<name>/tests`);
  - a change to a core package runs every unit test and every plugin's tests, because
    everything depends on it;
  - a change to tests only runs the tests you changed.

  `uv run python scripts/affected_tests.py` prints this selection from `git diff` against the
  branch's base; pass it to pytest. Don't re-run the whole suite after every edit. CI runs
  the full suite on every pull request, so nothing is skipped before a merge. On Windows it
  splits that run over three runners (`--part I/N`, see `README.md`), each test file in
  exactly one part.
- Larger runs go in parallel with pytest-xdist: `-n logical --dist worksteal` (one worker
  per CPU thread; not `-n auto`, which counts only physical cores). Leave it out, or pass
  `-n0`, for one file or to debug with `pdb`. Each test has its own `tmp_path` and
  `DEBOX_HOME`, so a test must not rely on another test's files or on a fixed port.

## Docs

- Every package area and every toolkit folder has a README for the person using it.
- Update the README, the help text and the relevant proposal or plan in the same PR as the
  behaviour change. Tick the plan checkbox when a task lands.
- New features: a spec in `docs/superpowers/specs/YYYY-MM-DD-<topic>-design.md` and a plan in
  `docs/superpowers/plans/YYYY-MM-DD-<topic>.md` before code.
- Plain English, short sentences, concrete examples and commands that really run.

## Workflow

1. **Understand.** Read the request, the spec and the code. Ask only what the code and docs
   cannot answer.
2. **Brainstorm and design.** For anything beyond a small fix, write the spec (intent, goals,
   non-goals, anti-goals, approaches, design).
3. **Plan.** Break the work into small tasks, each with its own test and commit.
4. **Build test-first**, one task at a time.
5. **Verify.** Run the checks below (locally, the affected tests only) and read the output. Never claim "done" or "passing"
   without fresh evidence.
6. **Review and fix loop.** Review your own diff as a stranger would: correctness, the rules in
   this file, secrets, Windows, missing tests, docs. Fix every finding, re-run the checks,
   review again. Stop when a full pass finds nothing. For large changes ask a second reviewer
   (a fresh agent or a person).
7. **PR.** Small, focused, one topic. Describe what changed, why, and how it was verified.

## Choosing between approaches (A/B)

- For any non-trivial choice (a new interface, a library, a data format, a layout), sketch at
  least two real options, A and B.
- Compare them on named criteria: fit with these rules, simplicity, safety, testability,
  performance, cost to change later.
- When the answer is unclear, spike both briefly or measure (time, memory, rows/s) on the same
  input, and keep the numbers.
- Recommend one, record the options and the reason in the spec or PR description, and let the
  person override. Delete the losing spike.

## Anti-patterns (do not do these)

- Calling a handler's internals, an adapter or a core function directly from the CLI, a script
  or a notebook instead of dispatching.
- A handler that imports a driver, or leaks resources when `on_init` or `on_handle` fails.
- A service without an interface, or a dependency created inside the class instead of
  injected.
- Secrets in code, `.env`, fixtures, logs, error messages, test output or run history.
- Committing state from `DEBOX_HOME`, generated outputs, notebooks with outputs, or `dist/`.
- Editing generated text (README above the notes markers, the shared block inside a tool).
- Mocking the thing under test, asserting on log text instead of results, or tests that need
  the network to pass.
- Silent fallbacks and swallowed exceptions; broad `except Exception: pass`.
- Speculative features, options nobody asked for, and drive-by refactors in an unrelated PR.
- Copy-pasting a block that already exists instead of reusing it (except the toolkit's
  deliberately copied shared block).
- Removing or redefining a contract field without bumping its schema version.

## Git and pull requests

- The repository uses SHA-256 Git objects. `actions/checkout` cannot fetch it; workflows check
  out with plain git (see `.github/workflows/ci.yml`).
- Work on a branch, never on `main`. Commit after each green task with a message that says
  what and why.
- Keep PRs small and on one topic. Do not touch files another open PR is changing unless the
  work requires it.
- CI must be green before merge. Never disable a check to get there.

## Definition of done

- Behaviour matches the spec; every rule in this file holds.
- New and changed code has tests; the checks below pass locally and in CI.
- Docs, help text, generated READMEs and plan checkboxes are updated.
- The review-and-fix loop found nothing on its last pass.

## Checks

```sh
uv sync --all-packages --all-extras                                            # main plus every plugin
uv run ruff check . && uv run ruff format --check .
uv run python scripts/architecture.py && uv run python scripts/gen_plugin_readmes.py --check
sel=$(uv run python scripts/affected_tests.py) && [ -n "$sel" ] && uv run pytest -m "not integration and not e2e" -n logical --dist worksteal $sel   # local: affected tests only
uv run pytest -m "not integration and not e2e" -n logical --dist worksteal     # full suite: CI, or before the final PR
uv run pytest -m e2e                       # end to end, on its own: needs the network once and builds a runtime's venv
# toolkit changes, from toolkit/ (all tests, or only the items you changed):
uv run pytest -m "not integration" -n logical --dist worksteal
uv run pytest -m "not integration" -n logical --dist worksteal tests utils/<name>/tests
uv run python template/sync_common.py --check
uv run python template/gen_readmes.py --check
```
