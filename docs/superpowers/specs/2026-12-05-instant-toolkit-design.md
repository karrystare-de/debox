# Instant toolkit: design

Date: 2026-12-05 · Status: ready for approval · Branch: `claude/project-thread-kt1u9v`

## Intent

A box of small, self-contained scripts for quick checks such as "can I log in to this Oracle
database, and what can my account do?". Each one is meant to be copied anywhere and run with
almost no setup: a developer laptop with internet, or a locked-down Linux or Windows machine.
A small CLI, `kit`, lists, shows and fetches them as ready-made zips. It works on its own, and
debox exposes the same features through its handlers.

The point is speed and portability. When something needs checking now, the user opens the
repo, runs `kit fetch oracle`, gets `./dist/oracle-....zip`, copies it to the target, unzips,
fills in `.env` and runs it.

## Goals

- Each tool is one folder with exactly three files: `.env`, one script and `pyproject.toml`.
  `uv run <script>.py` is the only command needed (barebone mode).
- Three delivery modes, chosen at fetch time:
  1. **barebone:** the three files. The machine needs Python, uv and internet.
  2. **box:** the three files plus the uv binary for the target. uv downloads its own Python and
     the packages on first run, so it needs internet, but no Python or uv on the machine.
  3. **package:** everything, with no network: uv, a uv-managed standalone Python and the
     dependency wheels. The venv is built locally on first run from those files (see
     Approaches, decision 2).
- Targets: Linux x86_64 and Windows x86_64.
- Scripts know the common quirks of their database engine and fail with a clear message, a
  hint on what to fix and a distinct exit code.
- First tool: Oracle. Log in, `select 1 from dual`, and optionally print user and session info
  and permissions.
- `kit` works standalone (no debox installed). debox integrates it through
  `toolkit.list`, `toolkit.show` and `toolkit.fetch` handlers that follow the dispatcher rule.

## Non-goals

- Not a replacement for debox's own `db.connection_test` / `db.permissions` operations, which
  produce versioned contracts and run history. Toolkit scripts print for humans.
- No macOS or ARM builds for now.
- No publishing to PyPI or GitHub releases. Zips are built on demand from source.
- No credential storage. Credentials stay in the tool's own `.env` on the target machine.

## Anti-goals (would be failures even if it "works")

- A toolkit script that imports debox, or needs anything besides its three files (plus the
  bundled runtime in box and package mode).
- A zip that is stale compared with the source in Git.
- Real credentials ending up in Git or in a fetched zip.
- Changes that collide with the debox core work in progress on `main`.

## Constraints

- Project rule: in debox code every call goes through a handler and the Dispatcher, with the
  full lifecycle. `kit` itself is a separate package, and the rule applies to its debox wrapper.
- Git holds fresh source only. Zips, downloaded uv binaries and Python builds are never
  committed. `dist/` is already in `.gitignore`.
- The repository uses the SHA-256 Git object format (CI checks out with plain git).
- Python 3.12 (same as debox).
- A venv records absolute paths from where it was built, so a prebuilt venv breaks when moved.

## Approaches

### Decision 1: where zips come from (user chose: zip on fetch from source)

| Option | Trade-off |
|---|---|
| **Zip on fetch from source (chosen)** | Always matches the code, offline-capable for barebone, Git stays source-only. Fetching box/package needs a one-time download of uv and Python (cached). |
| Commit prebuilt zips | Fetch is a copy, but zips drift and Git holds binaries. |
| CI release assets | Clean, but fetch always needs GitHub access. |

### Decision 2: package mode runtime (user accepted the proposal)

The user asked for a prebuilt venv. Because venvs are not relocatable, the package zip carries
uv, uv's standalone CPython build (built to be relocatable) and the wheels. The run wrapper
points uv at them with offline settings, and uv creates `.venv` in a few seconds on first run
without network. Fallback, not planned: ship a venv and rewrite its paths on first run (more
fragile).

### Decision 3: how the CLI is built (user chose A)

| Option | Trade-off |
|---|---|
| **A. Separate package `toolkit/` (chosen)** | Truly standalone, thin debox wrapper, barely touches debox core. Two packages to keep in step. |
| B. Module inside debox with a `debox-kit` entry point | Rule-compliant even standalone, but standalone still means installing debox, and tool sources sit in `src/debox`. |
| C. Single-file `kit.py`, debox calls it as a subprocess | Simplest to copy; debox only gets text back and logic duplicates. |

## Design

### Repository layout

```
toolkit/
  pyproject.toml              # package "debox-kit", script "kit", no runtime deps
  README.md
  src/debox_kit/
    __init__.py
    catalog.py                # discover tools, read their metadata
    bundle.py                 # build a zip for (tool, mode, target)
    runtimes.py               # download + cache uv binaries, Python builds, wheels
    cli.py                    # `kit list|show|fetch`
  tools/
    oracle/
      .env                    # placeholders only, commented
      oracle.py
      pyproject.toml          # deps + [tool.kit] metadata
  tests/
src/debox/toolkit/            # debox integration (handlers + CLI subcommand)
  __init__.py
  handlers.py
  cli.py
```

`toolkit/tools/` is shipped as package data, so an installed `kit` (`uv tool install ./toolkit`)
can fetch without the repo.

### Tool metadata

Kept in the tool's own `pyproject.toml` under `[tool.kit]`, so a tool stays three files:

```toml
[project]
name = "kit-oracle"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = ["oracledb>=3.4"]

[tool.uv]
package = false

[tool.kit]
title = "Oracle connection check"
summary = "Log in, select 1 from dual, print account info and permissions."
engine = "oracle"
script = "oracle.py"
tags = ["database", "connection"]
```

### `kit` CLI

- `kit list`: name, engine and summary of each tool.
- `kit show oracle`: metadata, files, the `.env` keys with their comments, and run commands for
  each mode. `--file oracle.py` prints a file.
- `kit fetch oracle [--mode barebone|box|package] [--target linux|windows] [--out DIR] [--force]`:
  defaults are barebone, the current OS and `./dist` in the current directory. Writes
  `dist/oracle-<mode>-<target>.zip` (barebone has no target: `oracle-barebone.zip`). Refuses to
  overwrite without `--force`. Prints the path and the run command.
- `--json` on every command, for scripts and for the debox wrapper.
- Exit codes: 0 ok, 2 bad input (unknown tool, mode, target), 1 other failures (for example a
  download failed).

The CLI is a thin layer over a library API (`catalog.list_tools()`, `catalog.get_tool()`,
`bundle.build(tool, mode, target, out_dir, force)`), which is what debox calls.

### Zip contents per mode

All zips unpack into one top folder, `oracle/`.

- **barebone:** `.env`, `oracle.py`, `pyproject.toml`.
- **box:** the above plus `uv` (`uv.exe` on Windows), plus `run.sh` / `run.cmd` that call the
  bundled uv with `UV_PYTHON_INSTALL_DIR=./.python` and `UV_CACHE_DIR=./.uv-cache`, so nothing
  leaks into the user profile. Python and packages download on first run.
- **package:** the box contents plus `python/` (uv-managed CPython 3.12 for the target),
  `wheels/` (all dependency wheels for the target) and a `pyproject.toml` rewritten at build time
  with `[tool.uv] offline = true`, `no-index = true`, `find-links = ["wheels"]` and
  `python-downloads = "never"`. The wrapper points uv at the bundled Python. The first run
  creates `.venv` offline.

**Oracle Instant Client (user decision: optional flag, off by default).** `kit fetch oracle
--mode package --with-client` also bundles Oracle Instant Client Basic Light for the target in
`instantclient/` (about 80 MB), and sets `ORACLE_CLIENT_LIB_DIR=./instantclient` as a commented
default in the zip's `.env`. When it is bundled, the thick-mode hints in the error table point
there. Without the flag, the hints say to install Instant Client. The flag is only valid with
package mode and tools whose `[tool.kit]` declares `client = "oracle-instantclient"`. The
download is cached like the other runtimes. Its licence terms are shown once at fetch time.

The source `pyproject.toml` stays unchanged. Only the copy in the package zip is rewritten.
Verified locally: uv 0.11 reads `offline`, `no-index`, `find-links` and `python-downloads` from
`[tool.uv]`.

### Runtime downloads (box and package builds)

- uv binary: from the pinned uv GitHub release for the target triple, checked against the
  release's SHA-256.
- Python: `uv python install cpython-3.12-<target> --install-dir <cache>`. The builder must
  confirm cross-platform installs work. Otherwise fetch the python-build-standalone archive
  directly and verify its checksum.
- Wheels: resolve with `uv pip compile --python-platform <target> --python-version 3.12`, then
  download binary wheels only for that platform.
- All three are cached in the user cache directory (`~/.cache/debox-kit`,
  `%LOCALAPPDATA%\debox-kit\cache`). The versions are pinned in `runtimes.py`. Once cached,
  package fetches work offline.

### Oracle script (`oracle.py`)

Standard library plus `oracledb`. It loads `.env` itself with a small parser: `KEY=VALUE`,
comments and quotes, and real environment variables win.

`.env` keys (placeholders and comments in the shipped file):

- `ORACLE_USER`, `ORACLE_PASSWORD`
- `ORACLE_DSN`: an Easy Connect string `host:port/service` or a TNS alias. Optional split form
  `ORACLE_HOST`, `ORACLE_PORT`, `ORACLE_SERVICE` or `ORACLE_SID`.
- `ORACLE_MODE=thin|thick` (default thin), `ORACLE_CLIENT_LIB_DIR` for thick mode.
- `ORACLE_CONFIG_DIR` (tnsnames.ora/sqlnet.ora), `ORACLE_WALLET_DIR`, `ORACLE_WALLET_PASSWORD`.
- `ORACLE_PRIVILEGE` (empty, SYSDBA, SYSOPER...), `ORACLE_TIMEOUT` (seconds, default 10).
- `SHOW_INFO=1`, `SHOW_PERMISSIONS=1` (also `--info`, `--perms`, `--all` flags).

Flow, printed as short labelled steps:

1. Check config: required keys present, port numeric, SID vs service not both.
2. Reach the server: TCP connect to host:port with a timeout (Easy Connect form only). Splits
   "network" from "database" failures.
3. Log in (thin, or thick if asked), then `select 1 from dual`, then the server version.
4. With `--info`: user, session user, current schema, container, service, instance, DB
   version, NLS character set, account status, expiry date and default tablespace
   (`user_users`).
5. With `--perms`: session roles, `user_role_privs`, `user_sys_privs`, object privileges
   (`user_tab_privs`, a count plus the first N rows), tablespace quotas (`user_ts_quotas`).
   Each query runs on its own. A denied view prints "not visible" and the rest continues.

The password is never printed. Errors show the Oracle code and its first line with the
password scrubbed.

#### Known Oracle quirks to handle

| Code / situation | Message and hint | Exit |
|---|---|---|
| ORA-01017 | Wrong user or password. Check case and special characters in `.env`. | 3 |
| ORA-28000 / ORA-28001 | Account locked / password expired. Ask the DBA. | 3 |
| ORA-28002 | Warning: password expires soon (continues). | 0 |
| ORA-01045 | Account lacks CREATE SESSION. | 3 |
| ORA-12514 / DPY-6001 | Service name unknown. Check the service, or set `ORACLE_SID` if it is a SID. | 2 |
| ORA-12505 | SID unknown. Try `ORACLE_SERVICE` instead. | 2 |
| ORA-12154 / DPY-4027 / DPY-4026 | Alias not resolved or tnsnames.ora missing. Set `ORACLE_CONFIG_DIR`. | 2 |
| ORA-12541 / DPY-6005 / TCP refused | No listener at host:port, or a firewall. | 1 |
| ORA-12170 / timeout | Connection timed out: network or firewall. | 1 |
| DPY-3010 | Database too old for thin mode (< 12.1). Set `ORACLE_MODE=thick` and install Instant Client. | 4 |
| DPY-3001 / native network encryption or checksumming required | Thin mode can't do it. Use thick mode. | 4 |
| DPY-3015 | 10G password verifier not supported in thin mode. Use thick mode or reset the password. | 4 |
| DPI-1047 | Thick mode: Oracle Client libraries not found. Set `ORACLE_CLIENT_LIB_DIR`. | 4 |
| `import oracledb` fails | Driver missing. Run with `uv run`, not `python`. | 4 |
| ORA-01031 / ORA-00942 in info queries | Not fatal: the item prints as "not visible". | 0 |

Exit codes follow debox's contract (0 ok, 1 network/other, 2 invalid settings, 3
auth/permission, 4 driver/unsupported). Unknown errors print their type name and first line,
exit 1. `--json` prints the same steps as JSON for scripting.

### debox integration

- debox gets an optional extra `toolkit = ["debox-kit"]`, with
  `[tool.uv.sources] debox-kit = { path = "toolkit", editable = true }`.
- `src/debox/toolkit/handlers.py` defines `ToolkitList`, `ToolkitShow` and `ToolkitFetch`
  (`toolkit.list`, `toolkit.show`, `toolkit.fetch`) as `debox.runtime.Handler` subclasses:
  - `on_init`: import `debox_kit`. If it is missing, raise `HandlerError(UNSUPPORTED)` with an
    install hint.
  - `on_handle`: call the library and return an `Outcome` with a `report`. Fetch adds the zip as
    an `Artifact` and reports metrics (bytes, file count). It uses `context.progress` while
    downloading runtimes.
  - `on_shutdown`: nothing to release, tolerates partial init.
  - Safety tier: list/show read-only, fetch writes local files.
- Registered through a `register(dispatcher)` function called from `build_dispatcher`. A
  `debox toolkit list|show|fetch` subcommand maps arguments to these operations.
- Where fetch writes: the explicit `out_dir` param, defaulting to `./dist` in the current
  directory, the same as `kit`, because that is what the user asked for. `dist/` is
  git-ignored, so running it from the repo root does not dirty the source tree.

This is the only change to debox core: one new module, one line in `build_dispatcher`, one CLI
registration and the extra in `pyproject.toml`. It goes in last, so it can be rebased onto
whatever `main` looks like then.

### Testing

- `toolkit/tests`: catalog discovery and metadata, `.env` contains placeholders only (guard
  against committed secrets), zip contents per mode with a fake runtime provider (no network),
  the package-mode toml rewrite, CLI argument handling and exit codes, refusal to overwrite.
- Oracle script: unit tests for the `.env` parser and error classification (synthetic
  exception messages), run with the script imported by path. An integration test against the
  existing disposable database in `connections/oracle` (marked `integration`, `oracle`) runs
  `uv run oracle.py --all` from an unzipped barebone bundle.
- debox: handler tests driving the handlers directly (allowed for unit tests) and one
  dispatcher-level test through `debox toolkit fetch`.
- CI: add `toolkit` lint and unit tests to `ci.yml`. A slower job builds box/package zips for
  Linux and checks a package zip runs offline (network disabled with `unshare -n` or an
  equivalent).

## Calls made after the builder check (marked as Claude's calls)

- **`.env` safety.** The committed `.env` holds placeholders only: empty values or `<...>`.
  `bundle.build` checks every value and refuses to build if any value is not a placeholder, so a
  filled-in `.env` can never ship. A unit test checks the committed files the same way. Try a
  tool by fetching and unzipping it, not by editing the repo copy.
- **Freshness.** Fetch zips the tool folder as it is on disk. When the folder is inside a Git
  checkout, the zip's archive comment records the commit and a `dirty` flag (no extra file), and
  `kit fetch` warns when the tool has uncommitted changes. An installed `kit` uses its bundled
  copy of `tools/`, but if the current directory is inside a debox checkout it prefers that
  checkout's `toolkit/tools/` (override with `--tools-dir`). `kit show` says which source it used.
- **Proxies and mirrors in box mode.** uv already honours `HTTPS_PROXY`, `UV_INDEX_URL`,
  `UV_PYTHON_INSTALL_MIRROR`, `SSL_CERT_FILE` and `UV_NATIVE_TLS` from the environment, and the
  wrappers pass the environment through. The tool README documents them. No extra hooks.
- **Linux baseline.** glibc builds (`x86_64-unknown-linux-gnu`), glibc 2.17 or newer (RHEL 7
  era), wheels resolved for `manylinux2014_x86_64`. Alpine/musl is out of scope.

## Left to the builder

- Exact pinned uv and Python patch versions, and the cache directory helper (no extra deps).
- Whether cross-platform `uv python install` works or the archive is fetched directly.
- Wrapper script details (quoting, `%~dp0` on Windows).
- Output formatting of the Oracle script's human-readable steps.
