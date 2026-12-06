# debox projects: a ready-made project, with storage as its Makefile

Status: approved by the owner, 2026-12-07. Companion to `2026-12-06-runtimes-design.md` and
`2026-12-06-plugins-design.md`. Decisions marked *(owner)* were made by the owner, and those
marked *(call)* were made without them.

## Intent

A project is the owner's own space: a storage scope of kind `project`, with full permission
inside it and no debox access. Today a new project gets a `pyproject.toml`, a `.gitignore`, a
README, a package folder, `inputs/`, `outputs/`, `notebooks/` and a first git commit, and
`storage.run` runs the tasks listed under `[tool.debox.tasks]`.

The owner wants more *(owner)*:
- **A full project template, configured in advance:** lint, format, test and git ready on day
  one.
- **Storage acts like a Makefile** for it: the common jobs are storage operations.

This stays storage's job because it is a folder's interface: storage runs the project's own
tools inside the project's folder, and never processes data itself.

## Goals

1. A new project can lint, format, test and use git with no setup.
2. The common jobs have short commands: `debox storage lint|format|test|git SCOPE`.
3. An existing project can get the same setup without losing anything it already has.

## Non-goals

- **debox access from a project.** A project still can't dispatch debox operations, reach a
  catalog or the keyring, except the secrets the owner approved, as today.
- **Installing from the package store.** A project's environment comes from the index, as
  today, and stays apart from runtimes *(owner: strict separation)*.
- **A plugin or kit inside a project.** Processors run in main or in runtimes only.

## Design

### The template *(call on the contents)*

`storage.create --kind project` writes, in addition to today's files:
- **In `pyproject.toml`:**
  - a `dev` dependency group: `ruff>=0.8,<1` and `pytest>=8,<10`;
  - `[tool.ruff]` with debox's own settings (line length 100, rules `E F I B UP SIM`);
  - `[tool.pytest.ini_options]` with `testpaths = ["tests"]`;
  - default tasks under `[tool.debox.tasks]`: `lint = "ruff check ."`,
    `format = "ruff format ."` and `test = "pytest"`. Tasks the owner passes in
    `ProjectConfig.tasks` are added next to them, and win on a clash.
- **`tests/`**, with one passing test for the package, so `test` succeeds from the start.

`uv run` installs the `dev` group the first time a task runs, from the index, as projects do
today.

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
- **A missing task** (a project made before this change) fails with `TASK_NOT_FOUND`. The hint
  shows the line to add, and names `debox storage project_update SCOPE`.
- **`storage.git`** runs the git on the machine, with debox's safe settings as today: the
  repository's hooks and fsmonitor stay off, so a copied-in project can't make debox run a
  command hidden in `.git/config` *(call)*.
  - The first argument must be a git command, not an option, so a call can't switch hooks
    back on with `-c`.
  - `push` and `pull` use the owner's own git setup (credential helper, SSH keys). debox
    stores no git credentials.
  - Without git installed, it fails with `NOT_INSTALLED` and a hint, as project creation does.
- **`storage.project_update`** adds only what is missing: the `dev` group, the ruff and pytest
  settings, the default tasks and `tests/`. It never changes a line the project already has,
  and `--dry-run` lists what it would add. It commits nothing; the owner reviews the change
  with `storage.git SCOPE diff`.

### QoL

- Scope names complete in the shell, `@last` works, and `--json` everywhere.
- In a terminal, `debox storage run SCOPE` with no task still asks which task to run, and now
  lists the default ones.
- `debox doctor` reports projects whose template is missing parts, with the
  `project_update` command.

## Tests

- A new project's `lint`, `format --check` and `test` pass straight away (an integration test
  that needs uv and the index, marked as such). Unit tests check the generated files.
- `project_update` adds what is missing, keeps everything that is there, and writes nothing
  with `--dry-run`.
- `storage.git` refuses an option as the first argument, and runs with hooks off.
- Every operation refuses a scope that is not a project (`NOT_A_PROJECT`), a runtime included.

## Left to the builder

- The exact sample test and its file name.
- The version bounds of ruff and pytest at build time (lower bound and a cap on the next
  major, as every dependency).
