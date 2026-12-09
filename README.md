# debox

> **Rewrite in progress.** debox is being rebuilt phase by phase on `main`: phases 1–3 have
> landed, and each later phase gets its own branch cut from `main` and merges back through a PR.
> The design is in [`docs/superpowers/specs/2026-12-08-debox-design.md`](docs/superpowers/specs/2026-12-08-debox-design.md).
> Most of the text below still describes the old code (readable with
> `git show dc3289409f21:<path>`, the last commit before the rewrite merged) and is rewritten in
> the final phase.

A portable data engineering toolbox: small, independently useful CLI tools and Python
libraries that share versioned, machine-readable contracts. Design: [`docs/superpowers/specs/2026-12-08-debox-design.md`](docs/superpowers/specs/2026-12-08-debox-design.md).

## CLI and Python session (rewrite)

What works on `main` today: tenants, the generated CLI and the Python session.
Other commands in this README are from the old code and come back phase by phase.

```sh
uv run debox tenant create acme      # then: tenant list | show | archive | unarchive
uv run debox tenant list --json      # --json prints the result contract on any command
uv run debox --tenant acme <group> <operation> --help
uv run debox doctor                  # every module's checks with fixes; exits 5 if any found
```

Errors print `error CODE: message` and then `hint: ...` with the fix. In a terminal, missing
required values are asked for (choices numbered, secrets hidden); a secret flag also takes
`-` to type it hidden or read one line from stdin. An argument that takes several values
takes one word each where it is positional (`runtimes install dev db dataset`) and a repeated
flag otherwise (`--kit a --kit b`). Positional words go together, before the flags
(`runtimes install dev db dataset --kit a`, not `... db --kit a dataset`). zsh needs a feature
with extras quoted: `"db[oracle]"` (it reads the brackets as a glob). One JSON list
(`'["a", "b"]'`) still works too, but not in cmd.exe. Run-id arguments accept `@last-run`;
name arguments accept `@last`: the newest artifact of that type a run touched (for a
scope argument, the newest scope, project or lake).

**Artifacts:** every scope storage makes is registered as an artifact (`scope`, `project`
or `lake`; its id is the scope's id), and the run that made or changed it lists it. Rename
and move follow it, trash archives it, restore reactivates it and `storage gc` removes it.
Anyone can tag, describe, archive and link artifacts; only the module that registered one
renames or removes it. Links go to another artifact or to a run (`run:RUN_ID`).

```sh
uv run debox artifacts find --text finance            # name, description, tags; any case
uv run debox artifacts find --name sales.orders --exact   # that whole name only, case too
uv run debox artifacts get work/q3                    # an id, its first characters or a name
uv run debox artifacts tag @last finance,q3
uv run debox artifacts link sales derived_from work/q3
uv run debox artifacts related work/q3 --depth 2     # links both ways as a small tree
uv run debox artifacts unlink sales derived_from work/q3   # or a link id prefix
uv run debox artifacts doctor                        # lists what --repair would fix
uv run debox artifacts doctor --repair               # drop broken links, sync scopes
```

**Run history:** every operation run in a tenant is recorded in its `catalogs/runs.sqlite`
(params with secrets, bind values and task arguments redacted). Results are not kept:
only the status, error codes, artifacts and a few counts the operation chooses; never
messages, file lines or paths. A run whose process died shows as `interrupted`; `debox
doctor` counts those and lists runs still going after 24h. `runs gc` removes every run
past its cutoff, running or not.

```sh
uv run debox runs list                       # top-level runs, newest first, with child counts
uv run debox runs list --all                 # child runs too
uv run debox runs list storage --failed --since 2d   # operation prefix, filters
uv run debox runs list runtimes.gc --where dry_run=false  # a value its history keeps
uv run debox runs show @last-run             # params, result codes and child runs as a tree
uv run debox runs gc --older-than 90d --dry-run
```

**Vault:** connection profiles per tenant: a platform (a plugin provides it), settings that
are no secret, connector values, a tag and a classification. The secret goes to the OS
keyring (main's extra), never into the catalog, a report or run history. A tagged profile
works only in a session of that environment (`--environment prod`), an untagged one in
every session. Export and import carry the profiles with their secrets, in a file encrypted
with a passphrase. See [`src/debox/vault/README.md`](src/debox/vault/README.md). (`oracle`
comes with the db plugin, a later phase; until then `vault add` refuses it with
`PROFILE_PLATFORM_UNOWNED`, which lists the platforms installed.)

```sh
uv run debox vault add erp --platform oracle --settings host=db1 --tag prod --secret -
uv run debox vault list                       # never a secret: only has_secret
uv run debox vault edit erp --settings host=db2
uv run debox --environment prod vault test erp   # its plugin connects, in a runtime
uv run debox vault export --path ~/acme.dbxvault          # asks for a passphrase twice
uv run debox --tenant other vault import --path ~/acme.dbxvault --on-conflict rename
uv run debox vault doctor                     # keyring, lost secrets, plugins, artifacts
```

**Exit codes:** 0 ok, 2 invalid input, 3 not found, 4 permission, 5 partial (or quality),
1 anything else, 130 interrupted.

**Shell completion:** `eval "$(debox completion bash)"` in `~/.bashrc`,
`eval "$(debox completion zsh)"` in `~/.zshrc`, or
`debox completion powershell | Out-String | Invoke-Expression` in your PowerShell `$PROFILE`.
It completes commands, flags, choices and tenant names.

**Python session:** the same operations, with signatures and docstrings for `?` and Tab in
Jupyter. Results are `Item` (a record) or `Rows` (records, shown as a table, with
`.to_arrow()` and `.to_pandas()`); a failure raises `OperationError` with its hint. The
fetch verbs return data: `fetch_one` and `fetch_all` a `pyarrow.Table`, and `fetch_many` a
`Cursor` that works like a DB-API cursor (`cur.fetch_many()`, `cur.fetch_one()`,
`cur.fetch_all()`, `cur.close()`, or `with ... as cur:`). In the CLI, `fetch-many` shows one
batch and, in a terminal, asks `more? [y/N]`.

```python
import debox

with debox.session("acme") as s:  # tenant: argument, else DEBOX_TENANT, else the only one
    s.tenant.list()
```

## Setup

Requires [uv](https://docs.astral.sh/uv/). Python is pinned to 3.12 (`.python-version`)
and dependencies are locked in `uv.lock`.

```sh
uv sync --all-packages --all-extras   # .venv with the pinned interpreter, main and every plugin
uv run debox --version
uv run pytest -m "not integration and not e2e" -n logical --dist worksteal   # unit tests, in parallel
uv run pytest -m e2e   # end to end, on its own: needs the network once and builds a runtime's venv
uv run ruff check . && uv run ruff format --check .
```

CI runs the Windows unit tests in three parts on three runners at once. `--part I/N` keeps
the whole test files dealt to part I of N by their stored times in `tests/durations.json`, so
the parts together run every test exactly once. To run one part as CI does:

```sh
uv run pytest -m "not integration and not e2e" -n logical --dist worksteal --part 2/3
```

A test file missing from `tests/durations.json` counts as the mean time. It still runs in
exactly one part, but the parts drift apart as files are added. To refresh the times, run the
whole suite once with `--store-durations` and commit the file:

```sh
uv run pytest -m "not integration and not e2e" -n logical --dist worksteal --store-durations
```

Main's base dependencies are `pyarrow` (and `tzdata` on Windows). The `main` extra adds what
main itself uses (duckdb, keyring, requests, cryptography, defusedxml) and the first-party
plugins (`debox-dataset`, `debox-files`), and `notebook` adds JupyterLab; `run.sh` and `run.bat` install both. Database drivers return as plugin extras
(for example `debox-db[oracle]`), installed in a runtime. Disposable test databases run in Docker; tests that need them are marked `integration` and are skipped
unless selected. See [`connections/oracle/`](connections/oracle/README.md) for the Oracle tools.

PostgreSQL works the same way with `--platform postgres` (a plugin extra, a later phase): start
the disposable database with `docker compose -f connections/postgres/docker-compose.yml up -d
--wait` (port 5433), then connect with `--dsn localhost:5433/debox` (or `--host`, `--port`,
`--database`) and `--user`, or set `DEBOX_POSTGRES_DSN` and `DEBOX_POSTGRES_USER`; the
password comes from `DEBOX_POSTGRES_PASSWORD`, the vault or a prompt. Run its tests with
`DEBOX_TEST_POSTGRES_DSN=localhost:5433/debox uv run pytest -m postgres`. See
[`connections/postgres/`](connections/postgres/README.md).

`uv run debox init` creates the debox home (`$DEBOX_HOME`, default `~/.debox`, mode 0700)
with `config/settings.toml` copied from the pristine `src/debox/templates/`. It never
overwrites a file and reports unknown or mistyped settings. The home must be outside every
Git worktree. Every kind of file kept there is declared with its backup class in
`debox.state.inventory`.

`debox registry set mappings currency '{"704": "VND"}' --json-value` keeps a namespaced lookup
value in `$DEBOX_HOME/state/registry.sqlite`, with history. `get`, `list`, `search`, `delete`,
`history`, `diff` (two namespaces), `export` and `import` (preview first, `--apply` writes)
manage them. Lookups never hold secrets.

`debox storage` manages storage scopes: persistent folders under `$DEBOX_HOME/files/` for files that
tools fetch or write. Scopes nest (`downloads/bank/2026-12`), carry a purpose, classification and
status (`open`, `done`, `archived`), and support `list`, `show`, `ls`, `search` (name, age, size or
text), `mkdir`, `move`, `delete` (to a trash), `restore`, `mark` (status, or a lake's alias) and
`gc`. A scope's kind (`folder`, `project` or `lake`) is set when it is created and never changes
(`KIND_FIXED`): to make files a project or a lake, create one and move them in. Three more kinds are
made by debox itself, never with `storage create` (`KIND_RESERVED`): `runtime` and `store` (the
runtimes' environments and package store, under `runtimes/`; you can `list` and `show` them, but
only the runtimes operations change them, `ENV_MANAGED`) and `temp` (one runtime call's scratch
files). `storage run`, `notebook` and `approve_secrets` work only on projects (`NOT_A_PROJECT`). In
code, `scope.path("a/b.csv")` returns a plain `Path` checked to stay inside the scope.

`debox storage write-file SCOPE PATH --from-file FILE` writes a file's bytes into a scope,
atomically; `--if-exists overwrite` or `skip` for a name that exists (`FILE_EXISTS` otherwise,
with free names). A path through a file (`a.txt/b.txt`) is `NOT_A_FOLDER`, for `mkdir` too.
A path longer than Windows allows while long paths are off (its default, 260 characters) is
`PATH_TOO_LONG`, its hint saying how to turn them on; no folder made for it stays.
A name Windows refuses or would change (`b.csv:stream`, `b?.csv`, `nul`, `com0.txt`, a trailing
dot or space) is `INVALID_NAME`, on every platform, before anything is written: for
`write-file`, `mkdir` and `copy-in` (every name in a copied folder too), dry runs included. A
new scope name may not end in a dot either. The one list of Windows device names
(`core/names.py`: `con`, `nul`, `com0`-`com9`, `conin$`...) covers scope, tenant, dataset
table, runtime and environment names too (`INVALID_NAME`); a name made before the list grew
(a runtime named `com0`) is refused as well.
`--dry-run` runs the same checks (the scope, never a lake or a module's,
its level, `--if-exists`, and the source given) and reports `would_write`,
`would_overwrite` or `would_skip`, writing nothing. Modules write many files at once with
the hidden `storage.write_files` (`files.unpack` does): every target is checked before the
first write, each staged file is then moved into place, and a failure once one is written is
`PARTIAL`, naming the files written; run history keeps the counts, never the names. A table
goes into a scope with
`s.files.write(table, to_scope="work", to_name="orders.parquet")` (Parquet or CSV; see
`plugins/files/README.md`), which replaced `storage.write_parquet`. `debox files show raw
2026/orders.csv` looks at a file: its kind, size and level, and a preview. `debox files unpack
raw in/batch.zip --to-scope work` writes a zip's or tar's members into a scope, refusing links,
unsafe paths, bombs and lakes before the first write; `debox files pack raw in a.csv 2026
--to-scope work` makes `work/in.zip` of a folder's files and folders, links left out.

`debox storage copy-in SCOPE SOURCE [--path P]` brings a file or folder from outside debox (a
local folder, a network share), or from another scope (`raw:2026/a.csv`), into a scope:

```sh
uv run debox storage copy-in inbox ~/drop/orders.csv --dry-run    # files, bytes, size, would_prompt
uv run debox storage copy-in inbox ~/drop/orders.csv --path 2026/orders.csv
uv run debox storage copy-in inbox ~/drop/2026-12 --mode move     # a drop folder: move it in
```

It streams, refuses paths inside `DEBOX_HOME` or another tenant, and copies at most
`StorageConfig.max_copy_bytes` (10 GiB, `COPY_TOO_LARGE`). A source file another program holds
open (Excel holds a CSV it shows) is `RESOURCE_BUSY`, and one you may not read
`SOURCE_NOT_READABLE`; both name the file, and nothing is copied. A name that exists is `FILE_EXISTS`
unless `--if-exists overwrite` (a folder is merged, and put back as it was if the merge fails) or
`--if-exists skip` (what is there stays, listed under `skipped`, even a file that appears while
the prompt below waits or the copy runs; `files` and `bytes` count only what was copied). A
folder that appears at the destination meanwhile is refused as one there before would be
(`FILE_EXISTS`), or merged under `overwrite` and `skip`. A merge is refused (`FILE_EXISTS`) before anything is asked or copied
when a folder or link sits where the source has a file, or a file where it has a folder. Nothing
in a scope is ever a link: a folder's links are copied as the files they point at when those are
inside it, else skipped (`skipped_links`). In a terminal, a copy of more than
`StorageConfig.copy_warn_bytes` (1 GiB) asks first, `Copy 3.4 GiB from ~/drop/big.csv into
inbox:big.csv? [y/N]`, once every check has passed, so a yes is never followed by a refusal (no
is `COPY_NOT_CONFIRMED`; when a run stages an outside file this way, it asks `Copy
~/drop/big.csv (3.4 GiB) into this call's temp folder, to read it? [y/N]`, and its hint says to
copy the file in first with `--confirm`); `--confirm` skips the question, and scripts, CI and
notebooks are never asked. A copy of more than
an eighth of it shows `copying 1.2 GiB of 3.4 GiB (35%)` on the terminal, at most once a second.
`--dry-run` runs the same checks and reports `files`, `bytes`, `size`, `would_prompt` and `mode`,
copying nothing.

A copy leaves the original as it was. `--mode move` is for drop folders: it takes only an outside
file or folder (`MOVE_NEEDS_OUTSIDE_SOURCE`; inside debox, copy, then `storage trash` the
original), never into a temp scope (`MOVE_INTO_TEMP`), never a link, a junction or a folder
holding one (`MOVE_SOURCE_HAS_LINKS`), and a folder only to a free name, whole: its empty
folders too. On one disk it is a rename, so it is instant and keeps the file's permissions: on
POSIX the group and other write bits are cleared (if that fails, the move still succeeds, with a
`MODE_NOT_CHANGED` warning: run `chmod go-w` on it yourself), on Windows the file keeps its own
ACL (a copy, the default, takes the scope folder's). Across disks, and for a file another name
shares (a hard link) or, on POSIX, another user owns, it copies, checks the copy's SHA-256
(`sha256` in the report, for one file) and that the original did not change meanwhile, nor a
folder gain or lose a file, then deletes the original; a copy that does not match is removed and
the original kept (`MOVE_VERIFY_FAILED`, `SOURCE_CHANGED`). Each file is looked at again just
before it is deleted. An original that changed by then, or can't be deleted (open, read-only),
stays, and the call is PARTIAL with `ORIGINAL_KEPT`: the copy is complete and checked, and
`original_kept` says where the original is. A file another program holds open is
`RESOURCE_BUSY`; a rename refused for permission, or a folder in the source you can't read, is
`MOVE_NOT_PERMITTED`, before anything moves. On Windows a folder holding a file that is open
is refused as access denied, so it is `MOVE_NOT_PERMITTED` too: close the program first.

A temp scope lives in `tenants/<t>/temp/scopes/<id>/`, named by its id. Storage makes one for each
runtime call and removes it when the call's value is released, its cursor closes or the call
ends; you can only `list --kind temp` and `show` them (`TEMP_MANAGED`). Every session holds a lock
file, `temp/sessions/<session>.lock`, while it is open, and sweeps when it opens and closes: it
removes its own temp scopes when it closes, and those of sessions that are gone (no one holds
their lock), so a crashed notebook's leftovers go with the next debox command. On Windows a file
still open in a temp scope can keep it from going: it stays for the next sweep, and `debox
doctor` (`storage.doctor`) lists it with the fix: close the session that holds it (or, when
debox may not delete it, check the folder's permissions). Sessions don't print about what
stays; the doctor does.

A runtime is built by storage's environment operations, which only the runtimes module may call
(anyone else gets `SCOPE_OWNED`; a scope that is not a runtime gets `NOT_A_RUNTIME`). The one
exception is `env_fetch`, which storage's own operations also call, as a child run, to fetch what
they need. The operations: `storage.env_fetch`, `env_add`, `env_remove`, `env_sync`, `env_reset`
(`--dry-run` lists what it would delete; it fetches first and deletes nothing when that fails; a
`.venv` still in use gives `RESOURCE_BUSY`: close the session or notebook kernel using the runtime,
then reset it again, as it is half-deleted until then), `env_check` (the worker's `--self-test`,
compared with main's versions and the checkout), `env_test` (a plugin's tests from the checkout, run
in the runtime through a `uv run --with pytest` overlay; when they fail, `TESTS_FAILED` says where
their output is: above in a terminal, else its end is kept in the tenant's `temp/envs/`),
`env_spawn` (starts the runtime's Python isolated, `-I`, with a clean environment and `TEMP` in the
call's temp scope, its stdin, stdout and stderr as pipes; its handle's `kill()` ends it and
everything it started, through a job object on Windows, where a venv's `python.exe` is only a
launcher, and its process group on POSIX; a temp folder that vanished gives `TEMP_SCOPE_GONE`:
run the call again) and
`env_status` (what `runtimes show` reads, from the runtime's files alone, with no process started:
its definition, whether it is built, what makes it stale, the versions its `uv.lock` installs, and
the hand-added packages the workspace lock does not pin; a lock it can't read warns
`LOCK_UNREADABLE`, as does one of another shape). `env_gc_store` (for `runtimes gc`) deletes the
store's wheels that no runtime that exists uses, and wheel files `store.toml` does not record (a
fetch that died), once they were fetched `--keep-days` (30; `runtimes gc` passes
`keep_unused_days`) or more days ago: `store.toml` records when a fetch last needed each wheel
(`fetched_at`; a file it does not record counts from the file's time, and a wheel recorded
before debox kept the time counts as fetched now). `--dry-run` lists them with their size and
age, the younger ones under `kept` with why, and `gone` counts runtimes as removed already. Trashing a runtime (`storage.trash`, for the runtimes module only: `runtimes remove`) also
drops it from `store.toml`'s users and clears its `env_test` logs; what can't be done then (a busy
store, a `store.toml` another program has open, a store folder that is a link out of the tenant, a
log open in an editor) is a warning (`STORE_USERS_STALE`, `TEST_LOG_LEFT`), never a failed trash.
Its disk is freed by `storage gc`. A runtime's folder holds `runtime.toml` (its
whole definition: features, packages, expiry, when it was built, Python 3.12, the checkout it
came from and each plugin's `pyproject.toml` hash), a generated `pyproject.toml` that installs
`debox` and its plugins as editable path installs from the checkout
and locks for this system only (`[tool.uv] environments`, as the store holds this system's wheels),
`uv.lock` and `.venv/`. A runtime built from another checkout, or whose plugins' `pyproject.toml`
changed, is stale: `env_check` reports it (`RUNTIME_STALE`), `env_remove` rebuilds it rather than
change it in place, and `env_test` refuses it until it is reset. Only `env_fetch` downloads: it
takes the versions from the checkout's `uv.lock` (`uv export --frozen`), resolves plain packages
within them, adds the build backend (hatchling, editables), and keeps a wheel in
`runtimes/store/wheels/` only once it matches its hash (`HASH_MISMATCH` keeps none). It resolves
from the store first, so a full store needs no network; `refresh=True` asks the index first for
newer releases of packages without an exact `==` version (`env_reset` sets it, and so does `env_add`
when it adds such a package). `runtimes/store/store.toml` lists each wheel's hash and the runtimes
that use it: the wheels their `uv.lock` installs and the build backend's wheels their fetch needed
(when another process holds the store after an install, `STORE_USERS_STALE` warns and the next env
operation records them). Everything else installs offline from the store (`--offline --no-index
--find-links`), with the store's own uv cache. uv reads no config file (`UV_NO_CONFIG=1`): your own
`uv.toml` never moves a runtime away from the lock. uv's failures say what to do: `ENV_CONFLICT`
(features that can't share a runtime), `PACKAGES_UNAVAILABLE` (offline or not in the store: `debox
runtimes fetch FEATURES`, behind a proxy set `HTTPS_PROXY` / `UV_INDEX_URL`), `PATH_TOO_LONG`
(Windows: enable long paths or use a shorter `DEBOX_HOME`), else `UV_FAILED`. Errors and run history
never show a proxy's or index's password or token: uv's output is redacted first (a `name=URL`
index's URL too).

`debox runtimes` makes and changes runtimes. It never touches a runtime's folder itself: every
change is one of storage's environment operations, and the module keeps its own record in
`catalogs/runtimes.sqlite` (status, how it was made, features, packages, when it was built and
expires, the last error's code). Runtimes made by hand:

```sh
uv run debox runtimes plugins             # what a runtime can install: plugins, kits, features
uv run debox runtimes plugins --kind kit  # only the kits (toolkit/tools, toolkit/utils)
uv run debox runtimes create dev          # runtimes/dev with debox alone (the store comes first)
uv run debox runtimes install dev "db[oracle]" dataset --kit fixedwidth --package requests
uv run debox runtimes show dev            # definition, installed versions, "not pinned" packages
uv run debox runtimes list                # status, features, size, when built and last used
uv run debox runtimes uninstall dev --package requests
```

`install NAME [FEATURES...] [--kit KIT ...] [--package PKG ...]` (and `uninstall`) take one word
per feature and a repeated flag per kit or package; `create NAME --features F --features G` takes
features the same way. NAME is the runtime's folder, `runtimes/NAME`: lower case letters, digits,
`_`, `.` and `-`, not `store` (the package store's) and no Windows device name (`con`, `nul`...);
any other is `INVALID_NAME` before anything is made, with a name to try. A feature is a plugin,
with its extras in brackets (`db[oracle]`); a kit (`--kit fixedwidth`) is the toolkit plugin's
feature `toolkit[fixedwidth]`, and until the checkout has that plugin it is `KIT_NOT_READY` (run
the kit on its own: `uv run --project toolkit kit show fixedwidth`). A plain library
(`--package`) marks nothing as runnable and is not pinned by the lock: `show` marks it "not
pinned", unless it names one exact version (`requests==2.32.3`). A name that is not in the catalog is `FEATURE_UNKNOWN`, with the close names (a kit given
as a feature says `--kit`); `--internal` lists plugins only tests use (echo). A plugin or kit whose
`pyproject.toml` is broken is left out of the catalog with a `BAD_PROCESSOR` warning; only
installing that one fails. An unknown runtime is `RUNTIME_NOT_FOUND` (with the close name and the
`create` command), a taken name `RUNTIME_EXISTS`.

A runtime is `building` while storage changes it. When storage refuses before it changes anything
(`ENV_CONFLICT`, `PACKAGES_UNAVAILABLE`, `INVALID_PARAMS`, `FEATURE_UNKNOWN`, `NOT_IN_RUNTIME`) the
runtime keeps its status; any other failure marks it `broken`, a stopped run (Ctrl-C) too. Either
way `list` shows the `last_error_code` (`INTERRUPTED` for a stopped run). When the change worked
but reading the runtime back did not, it is `ready` with what the change reported, and a
`RUNTIME_UNREAD` warning says why its build time and expiry are not up to date. A `create` that
fails keeps the runtime, broken, and its hint gives the `runtimes install` command that finishes
it (and says when the expiry it asked for was not set); one stopped before it was recorded is
taken over by the next `create` of that name (`RUNTIME_ADOPTED`). `create --expires-after DAYS`
(or the `expire_after_days` config; none by default) sets its expiry, counted from its last
build; `install NAME --expires-after DAYS` sets it later, with or without features to install,
and `0` means it never expires (`create --expires-after 0` too, whatever the config says, and
`expire_after_days = 0` in the config). Each
runtime is a `runtime` artifact, so `debox runtimes show @last` works; a change registers the
artifact when a failed `create` could not.

Each runtime operation runs in a runtime that debox chooses and makes ready for it, as
described here (`src/debox/runtimes/ensure.py`). It takes one that already has every
feature the call needs: ready, not past its expiry,
built for main's debox version and not a pipeline's own; `default` first, then the one with
the fewest extra features, then the most recently used. Otherwise it installs what is missing
into `default`, which the first runtime call makes, with debox alone. When uv can't install
them next to what `default` holds (`ENV_CONFLICT`), they get a runtime of their own, made with
exactly those features and named `auto-` and 8 hex digits of their SHA-256 (sorted, one per
line), for example `auto-3f2a9c1b`; missing packages (`PACKAGES_UNAVAILABLE`) never make one.
Before a call uses it, a runtime is rebuilt (`env_reset`) when its last change failed or was
interrupted, when it is past its expiry, or when it was built from another checkout, and synced
(`env_sync`) when it was built for another debox version or a plugin's `pyproject.toml`
changed. One whose first build storage refused before changing anything (`ENV_CONFLICT`,
`PACKAGES_UNAVAILABLE`) is not rebuilt: that build is tried again. Whether a ready runtime
drifted is checked before its change lock, so calls with nothing to change never wait for each
other just to look. Each step says what it does and why, on stderr, and so does a wait (see
the locks below), before the step it waits for:

```text
runtime default: creating it with debox only (first runtime call)
runtime default: waiting for 1 call or open cursor using it to end (up to 60 s)
runtime default: installing db[oracle] (first use)
runtime default: rebuilding it, as it expired on 2026-01-31
runtime default: syncing it, as plugins/db/pyproject.toml changed
```

With the `auto_install` config off a call installs nothing into `default` (one the call makes
holds debox alone), and with `auto_create` off it makes neither `default` nor an `auto-*`
runtime: it fails with `FEATURE_MISSING`, whose hint is the command that would (`debox
runtimes install default "db[oracle]"`, or `debox runtimes create default --features
"db[oracle]"`). A pipeline's plan names a runtime of its own, made and filled with exactly the
pipeline's features on its run whatever these flags say, and never chosen for another call; a
plan that names a runtime it does not make for itself gets `RUNTIME_NOT_FOUND` when it is
missing and `FEATURE_MISSING` when it lacks a feature.

How a call runs (`src/debox/runtimes/executor.py`): main makes the call a temp scope, plans it,
makes the runtime ready and holds it, then starts `python -m debox.worker` in the runtime with a
clean environment, in the temp scope. It sends the worker the call's ticket and receives one
result, applies the effects the worker asked for (an artifact to register, a file to write),
and reads the call's value from its file in the temp scope. The report says where it ran:
`runtime`, `installed` (what was installed for this call, comma separated, often empty; a long
list ends "and N more") and `ticket_id`, each under a key the operation's own report does not
use (its own `runtime` stays as it is). Run history keeps those three, never the ticket. A
first query that needed `db[oracle]` installed would end its `--json` report with
`"runtime": "default", "installed": "db[oracle]", "ticket_id": "01JF..."`, and `debox runs
show @last-run` keeps them. They don't change a report's shape: a listing is still `Rows` in a
notebook and a table in the terminal. Calls run inline (`debox.testing.inline_session`) carry
none of them: there is no runtime, and a plugin's tests compare its reports whole.

- What the worker and the plugin print goes to stderr, never into the channel, and main copies
  it to its own stderr as it comes: your terminal, or in a notebook the cell's output.
- A worker that exits without a result is `RUNTIME_CRASHED`: what it printed is above the
  error, and the hint says so, then `debox runtimes check NAME, then debox runtimes reset
  NAME`. The run is recorded as failed.
- Ctrl-C stops the call at once: the worker is killed, the run recorded as `cancelled`, the
  temp scope removed, the runtime let go, and the KeyboardInterrupt goes on. Ctrl-C reaches
  main only (the worker runs in a process group of its own, with no console window on
  Windows), and main decides.
- A worker that sends its result but does not exit within 30 s is killed, and its result
  still counts: `WORKER_NOT_EXITED` is a warning, the effects it asked for were applied, so
  don't run the call again for it. Killing a worker ends everything it started too, the real
  Python behind a Windows venv's launcher included. On Windows that holds after a normal exit
  too; on POSIX a process the worker leaves running after it exits normally keeps running
  (no plugin starts one today).
- A value main can't read back (a file outside the temp scope, or not Arrow) fails the call,
  but what was applied stays in its report: the effects, and the files written.
- With `DEBOX_DEBUG=1`, main starts the worker with `--debug` (its clean environment has no
  `DEBOX_*` variable), so a bug in the runtime prints where it happened, file and line only.
- `fetch_many` keeps its cursor open in the worker: each `cur.fetch_many()` is one request to
  that worker, and the run stays `running` until the cursor closes (it runs out, you call
  `cur.close()`, you drop the cursor object, or its session ends). What the cursor writes is
  applied when it closes. While it is open it holds the worker (and the secrets its call
  needed), the runtime (a change waits for it: `RUNTIME_BUSY` says to close the cursor) and
  the call's temp folder. A batch's file is removed once you let go of the batch.
- A cursor that gets no request for `cursor_idle_s` (600 s) is closed: its worker stops at
  once and the runtime is free, and your next debox call applies what it wrote and finishes
  its run, with a `CURSOR_IDLE_CLOSED` warning. The next `cur.fetch_many()` says so
  (`CURSOR_NOT_FOUND`, "it got no request for 600 s"). To keep cursors open longer, raise
  `cursor_idle_s` in the runtimes config (above 0; at most `threading.TIMEOUT_MAX`, about 49
  days on Windows, as for `busy_wait_s`).
- Ctrl-C during a batch kills the worker and drops the cursor without its writes (the run is
  `cancelled`). A worker that dies mid-cursor fails it (`RUNTIME_CRASHED`). `cur.close()`
  waits for the source to close, however long that takes, as a one-shot call does; only the
  idle close gives the worker 30 s to answer, and one that does not is killed
  (`CURSOR_NOT_CLOSED`): the rows you fetched are complete, but what it would have written is
  not done.

A runtime never changes while a call runs in it. Each call, and each cursor it leaves open,
holds a use lock on its runtime; a change (`create`, `install`, `uninstall`, and the builds
above) holds the runtime's change lock, which lets no new call in and waits for the running
ones to end. The `busy_wait_s` config (60 s) bounds each wait: for another command changing
the runtime, then for the calls and open cursors using it, in this process too (a notebook's
own open cursor counts). After that it fails with `RUNTIME_BUSY`: close the notebook or cursor
using the runtime, or let its calls end, then run it again. Two
first calls at once build `default` once: the second waits for the first, then uses what it
built. The locks are OS locks, which the OS drops when a process dies, in the tenant's
`temp/runtimes/NAME/` (`change.lock`, and one `use-<id>.lock` per holder, removed when it is
released); they hold between threads of one process as they do between processes. When the
lock can't be taken at all (a full disk, a permission), the error is `RUNTIME_LOCK_FAILED`,
naming that folder; one whose path is too long (Windows) is `PATH_TOO_LONG`: enable long paths
or use a shorter `DEBOX_HOME`.

Keeping runtimes in shape (`src/debox/runtimes/maintenance.py`):

```sh
uv run debox runtimes list                  # each runtime's size too: 1.2 GiB (bytes in --json)
uv run debox runtimes show dev              # ... and its last 10 runs (recent_runs)
uv run debox runtimes check dev             # the worker's self-test: drivers import, versions match
uv run debox runtimes test dev db           # the db plugin's tests, inside runtime dev
uv run debox runtimes reset dev --dry-run   # what a reset would delete
uv run debox runtimes reset dev             # delete it and rebuild it from its runtime.toml
uv run debox runtimes fetch "db[oracle]" dataset  # fill the package store before going offline
uv run debox runtimes remove dev --dry-run  # what would go, and its size
uv run debox runtimes remove dev            # into the tenant's trash; debox storage gc frees the disk
uv run debox runtimes gc --dry-run          # what gc would remove, each with why and its size
uv run debox runtimes gc
uv run debox runtimes doctor                # what is wrong with them, each with the command that fixes it
uv run debox runtimes explain runtimes.install dev --package requests  # a main-side call: no runtime, nothing planned (see below)
```

- `list`'s `size` is the runtime's folder, its venv included, as `storage.show --size` measures
  it: one walk of each runtime's folder per list (about 0.2 s for 13,000 files, a runtime with
  pyarrow and a database driver). A runtime storage can't measure has none, with a
  `SIZE_UNKNOWN` warning. uv installs a package's files as hard links to the store's uv cache
  where it can, so a file several runtimes share counts once in each runtime's size: the
  sizes `list`, `remove` and `gc` report can be more than `debox storage gc` then frees (it
  frees a file only once nothing else links it). `show`'s `recent_runs` are the runs whose history records
  `runtime=NAME`, newest first; `debox runs list --where runtime=NAME --all` lists more.
- `check` and `test` hold the runtime as a call does, so no change runs meanwhile (one
  removed just before is `RUNTIME_NOT_FOUND`, with close names; one being removed,
  `RUNTIME_BEING_REMOVED`). A `check` whose self-test did
  not pass is partial (exit 5), with what to do; `test` runs the plugin's
  `pytest -m "not integration"` from the checkout, and its failure says where the output is.
  The pytest wheels it fetches stay in the store for `keep_unused_days` after that fetch, so a
  gc soon after keeps them.
- `reset` is a change: it waits for the calls and cursors using the runtime (as `remove`
  does), deletes everything but `runtime.toml` and rebuilds from it, so its expiry counts from
  the new build.
- `fetch` fills `runtimes/store` (made first if missing) with what features, kits (`--kit`)
  and packages (`--package`) need, so installing them later needs no network. No runtime uses
  those wheels yet: `runtimes gc` keeps them for `keep_unused_days` (30) after this fetch,
  then deletes the ones no runtime installed. Fetching them again starts that count again.
- `remove` waits like a change (`RUNTIME_BUSY` after `busy_wait_s`: close the cursor or
  notebook using it; nothing is killed), marks the runtime `broken` (`REMOVING`) so no call
  picks it, then moves its folder to the tenant's trash, removes its artifact and, last, its
  record. The package store stops listing it as a user, and its test logs go. Its disk is
  freed only by `debox storage gc` (trash older than `trash_days`; `--older-than 0m` empties
  it now). `default` can only be reset (`DEFAULT_RESET_ONLY`). When storage refuses the trash,
  the runtime is put back as it was; a remove that stopped any other way (an unexpected
  error, Ctrl-C, a killed process) leaves it marked (`broken`, `REMOVING`). Nothing else
  touches a marked runtime: a call that needs it (the plan's runtime, a pipeline's own, an
  `auto-*` one after `ENV_CONFLICT`), `check`, `test`, `reset`, `install`, `uninstall` and
  `create` refuse it with `RUNTIME_BEING_REMOVED` and leave it as it is. Run `remove` again to
  finish, or `gc`, which finishes it too. Its lock folder goes too; one another process holds
  stays, the report's `note` says why, and the next gc deletes it.
- A removed runtime is not restored: `debox storage restore` refuses its folder
  (`SCOPE_OWNED`: only the runtimes module writes there), and the trash only keeps the files
  until `storage gc`. Make it again instead; the report's `note` gives the commands, e.g.
  `debox runtimes create dev --features db --features dataset --expires-after 7`, then
  `debox runtimes install dev --package "requests>=2.31"` for its packages. `--expires-after`
  comes only for a runtime that had an expiry: the days it was made with, or, when its record
  has no build time, the days it had left, rounded up (the note says which). The build installs
  from the package store (offline while its wheels are still there) and lists the runtime as
  their user again.
- `gc` removes expired runtimes (but `default` and pipeline runtimes, which are rebuilt
  instead), `auto-*` runtimes unused for `keep_unused_days` (30), the runtimes of pipelines
  that are gone (an archived pipeline keeps its runtime, so it can be restored), the
  runtimes a remove that stopped left marked (`REMOVING`; reason "a remove that did not
  finish"), and the package store's wheels no runtime uses once their last fetch is
  `keep_unused_days` old (the younger ones are listed under `kept`, with their age). Its
  `bytes` add up the runtimes' sizes as `list` measures them, hard links once per runtime, so
  they can overstate what `debox storage gc` frees. It removes each runtime as `remove` does,
  looking at it again as soon as it holds it, so one a call took meanwhile stays at once,
  without waiting for that call. A busy runtime is skipped with a warning naming it (exit 5);
  the next gc tries again.
- Runtime names complete in the shell, and `@last` names the runtime last made or changed:
  `debox runtimes check @last`.
- `doctor` reports, for each runtime, its first problem and the command that fixes it: one a
  remove left half done (`RUNTIME_HALF_REMOVED`: `debox runtimes remove NAME`, or `gc`),
  expired (`RUNTIME_EXPIRED`: `reset NAME` for `default` and pipeline runtimes, which their
  next use rebuilds anyway; `gc` for the others), unused (`RUNTIME_UNUSED`: what `gc` would
  remove, with its reason), broken (`RUNTIME_BROKEN`: `reset NAME`), out of date
  (`RUNTIME_STALE`: `reset NAME`; its next use syncs or rebuilds it first anyway) and packages
  no lock pins (`RUNTIME_UNPINNED`: `debox runtimes install NAME --package "requests==2.32.3"`,
  the versions installed now; a package given one exact version counts as pinned, and `show`
  marks it so). A file storage can't read (`LOCK_UNREADABLE`: `reset NAME`) is a finding too.
  It also gives the package store's size, a finding (`STORE_LARGE`: `gc --dry-run`, then
  `gc`) past 2 GiB. `--json` lists every finding in `findings`. It changes nothing and takes
  no lock. `debox doctor` runs it with the other checks and exits 5 when it finds something.
  A temp folder a call could not remove is `storage.doctor`'s.
- The fix lines (doctor's and a remove's `note`) put each package in double quotes, so the
  same line pastes into bash, zsh, cmd.exe and PowerShell. A package whose marker holds double
  quotes (`python_version >= "3.12"`) gets single quotes instead, which bash and zsh take but
  cmd.exe and PowerShell 5.1 do not: there, write the marker's quotes as single quotes and put
  the package in double quotes (`--package "idna; python_version >= '3.12'"`).
- `explain OPERATION [--param value ...]` plans a call as the executor would and works out the
  runtime it would use by the same rules, without taking a step: nothing is made, installed,
  rebuilt or locked, no secret is fetched and no write is granted. It names the features, the
  runtime, what it would install (or where it would stop: `would` starts with `stop:`, and the
  warning is the error the call would give, with its fix), the `auto-*` runtime an
  `ENV_CONFLICT` would make instead (`on_conflict`), and the profiles, scopes and operations
  the call would be allowed. Names only, never values: the params are kept out of its result
  and of the run history. The words after OPERATION are its own flags and words, read
  exactly as its own command reads them, `@last` included (`debox runtimes explain OPERATION
  --help` lists them), so the line needs no quotes and runs the same in bash, cmd.exe and
  PowerShell; what its command refuses (a misspelled flag: the close one is named) is the
  operation's own `INVALID_PARAMS`, and a word it does not take is never shown. `--params JSON` is the fallback (one
  JSON value, quoted as your shell needs); Python passes a dict:
  `runtimes.explain(operation, params={"name": "x"})`. For the echo test plugin on a new
  tenant (made with echo registered: the CLI does not load plugins yet):

  ```sh
  uv run debox runtimes explain echo.register --name x
  ```

  ```text
  operation: echo.register
  runs_in: runtime
  features: echo
  runtime: default
  would: create runtime default with debox only (first runtime call); then install echo into it
  install: echo
  on_conflict: auto-092c79e8
  profiles: none
  scopes: none
  reads: none
  children: none
  writes: artifacts.register
  ```

  An operation that runs in main says so (`runs_in: main`); an unknown one suggests the close
  name (`UNKNOWN_OPERATION`), and bad params are the operation's own `INVALID_PARAMS`, without
  their values. Operation names complete in the shell.

A scope can be a **project**, a git-versioned folder with its own uv runtime:

```sh
debox storage create jobs/fx --kind project \
  --project '{"purpose": "Monthly FX load", "dependencies": ["httpx"],
              "tasks": {"run": "python -m fx"}, "env": {"FX_BASE": "EUR"},
              "secrets": {"API": "fx-api"}}'
```

Creating one writes `pyproject.toml`, `.python-version`, `README.md`, `.gitignore`,
`src/<package>/__init__.py` and `inputs/`, `outputs/` and `notebooks/` (each with a
`.gitkeep`; the contents of `inputs/` and `outputs/` and `.venv/` are git-ignored); files that
already exist are kept (`kept` in the report). If debox made the repo, it runs `git init` and
commits those files as `debox <debox@localhost>` (no git config needed), so a fresh project
has nothing unsaved; in a folder that is already a repo it commits nothing. Without git the
project is made anyway, with a note. If anything fails, what the create made is removed.

From then on `pyproject.toml` is the project's settings, yours to edit:
`[tool.debox.tasks]`, `[tool.debox.env]` (plain variables) and `[tool.debox.secrets]` (a
variable prefix -> a vault profile). Names debox owns or that change how Python starts
(`DEBOX_*`, `UV_*`, `PYTHON*`, `LD_*`, `DYLD_*`, `PATH`, `HOME`, `TEMP` and the other
passed-through variables) can't be set, and no secret prefix may overwrite another variable.
`debox storage show SCOPE` adds the tasks, the secrets asked for and approved, the scaffold
commit, the branch and HEAD, and how many unsaved items there are.

`debox storage run SCOPE TASK [-- --day 1]` (or `--args '["--day", "1"]'`; without TASK it
asks in a terminal and lists the tasks elsewhere; Tab completes task names) runs a task with `uv run` in the
project's own environment (`uv` must be installed; `NOT_INSTALLED` says how). The process
gets a **clean environment**: only `PATH` (without debox's own `bin`), `HOME` and the
Windows and locale basics, `TEMP`/`TMP`/`TMPDIR` in the tenant's
`temp/projects/<id>/`, your proxy, certificate and uv index settings (`HTTP(S)_PROXY`,
`NO_PROXY`, `SSL_CERT_FILE`, `UV_INDEX_URL`, `UV_CACHE_DIR` and the like), the project's
`env` and its approved secrets. No `DEBOX_*` variable
reaches it, and debox is not on its path (also no folder holding a `debox` command, such
as one installed with `uv tool`). Secret values reach only the process, never run history. Output goes to your terminal; a non-zero exit is
`TASK_FAILED`.

Because `pyproject.toml` is project code, its secrets are used only once approved: `debox
storage approve_secrets SCOPE` lists the profiles and asks in a terminal; scripts and
notebooks pass `--confirm` (`confirm=True`). The report shows the previous and the new
approvals, and a changed `[tool.debox.secrets]` needs a new approval (`SECRET_NOT_APPROVED`).
Approvals live in debox's catalog, never in the project. Anything that can run debox in your
main workspace can approve: the boundary prevents mistakes, it is not a sandbox. The values
come from the vault (`vault.secret_env`): for prefix `API` and its profile, `API_<SETTING>`
for each of the profile's settings (`API_HOST`) and `API_SECRET` when it has a secret. A
profile tagged for another environment is refused (`PROFILE_WRONG_ENVIRONMENT`) before the
task starts.

Trashing a project (or a scope holding one) with work that exists only there is refused with
`PROJECT_HAS_WORK`, naming what was found: commits other than the scaffold commit, other
branches, tags, stashes, a detached HEAD, linked worktrees, and changed, untracked or
git-ignored files, including commits only the reflog still reaches. `.venv` and caches
don't count; an untracked `uv.lock` and files in `inputs/` are listed as `rebuildable` and
don't block. `--dry-run` lists it all; `--force` trashes anyway (`storage restore` brings it
back). A project whose notebook is running is refused (`PROJECT_NOTEBOOK_RUNNING`) unless
`--force`, which stops the notebook first. Without git, or in a repo debox did not make,
anything there counts, so trashing needs `--force`.

A scope can also be a **lake** (`storage create SCOPE --kind lake [--alias A]
[--classification C]`): a folder whose direct sub-folders are Delta tables, plus a `lake.toml`
debox writes so the folder describes itself (alias, classification, purpose; rewritten when
they change). A lake changes only through Datasets (`ds.write`, `ds.drop`): storage commands
that would write into one (`mkdir`, `move` in or out, deleting or restoring a path,
fetch/api/load outputs, `file.unpack`, a SQLite `scope:` path) fail with `LAKE_READ_ONLY`.
Deleting or renaming the whole lake still works. `debox dataset drop sales.orders` moves a
table to the storage trash (`debox dataset restore TRASH_ID` brings it back, while its lake
still exists). `debox dataset doctor` checks the lakes' health (see "The lake doctor"
below), and `debox doctor` (`storage.doctor`) finds a `lake.toml` that is missing or out of
step with its scope (`LAKE_TOML_DRIFT`; `storage mark SCOPE --alias ALIAS` rewrites it).
Each lake has an alias, its schema name in
DuckDB, which defaults to the last segment of the scope name (`work/2026.q3` becomes
`2026_q3`); `storage mark SCOPE --alias NAME` changes it, and two lakes can't share one. A
lake's tables are registered under its alias (`sales.orders` is a `lake_table` artifact), so
changing the alias leaves them unregistered under the new name until `debox dataset doctor
--repair` renames them: change it before the lake has tables, or repair after. Their notes and
contracts are kept by the lake's id, not its alias, so they stay with the tables (but a
relationship rule names its other table by alias: see "Notes and contracts"). Like
projects, lakes hold plain folders only. Deleting the scope deletes its tables; their notes
and contracts stay in main's dataset catalog, under an id no other lake gets, until `debox
dataset doctor --repair` removes them (`CONTRACT_ORPHAN`).

**Lakes and datasets.** The dataset plugin writes and reads a lake's tables. A table is
named `alias.table` (`sales.orders`), and `alias.table@3` is its version 3. Writing and
reading run in a runtime, which gets the `dataset` feature (deltalake, duckdb) on first use;
listing, dropping and restoring run in main. Rows go in from Python (or with a fetch's
`to`): the CLI cannot hand rows to `dataset write`, and `VALUE_REQUIRED` says so before
anything is planned or prompted for.

```sh
uv run debox storage create work/sales --kind lake    # a lake; its alias is `sales`
```

```python
import debox
import pyarrow as pa

with debox.session() as s:
    s.dataset.write(table="sales.orders", value=pa.table({"id": [1, 2]}))  # makes it: version 0
    s.dataset.write(table="sales.orders", value=pa.table({"id": [3]}))  # appends: version 1
    s.dataset["sales.orders"]  # a pyarrow.Table, the latest version
    s.dataset["sales.orders@0"]  # version 0
    s.dataset.fetch_all(table="sales.orders", to="sales.copy")  # copies it in the runtime

with debox.Datasets() as ds:  # the same, on a session of its own
    ds["sales.orders"]
```

```sh
uv run debox dataset fetch-all sales.orders               # the latest version, printed
uv run debox dataset fetch-all sales.orders@0             # version 0, as it was
uv run debox dataset fetch-all sales.orders --to sales.copy2  # any module's fetch-all takes --to
uv run debox dataset show sales.orders        # version, rows, files, columns, level, artifact,
                                              # note and contract
uv run debox dataset history sales.orders     # every version, newest first, with its run
uv run debox dataset tables --lake sales      # the lake's tables and their artifacts
uv run debox dataset show @last               # the table a run touched last (sales.copy2)
uv run debox dataset drop sales.orders --dry-run   # what would go to the trash
uv run debox dataset drop sales.orders        # to the trash; prints the restore command
uv run debox dataset restore TRASH_ID         # back, every version, artifact active again
```

**SQL over the lakes.** `fetch_*(sql=...)` runs one `SELECT` over every active lake's tables
at once. Each table is a view `"<alias>"."<table>"` (`sales.orders` for short), so one query can
join tables of different lakes; each is read at its latest version, and the report's
`versions` says which. A name with a `-`, or one that starts with a digit, needs its double
quotes: the lake `2026_q3`'s table `daily-totals` is `"2026_q3"."daily-totals"`. The
`SELECT` is the only statement allowed (anything else, or two statements joined by `;`, is
`READ_ONLY_SQL`), and it runs in a DuckDB sandbox of its own: no files, extensions or
attached databases (`SQL_SANDBOX_REFUSED`), only DuckDB's built-in functions, spill files
only in the call's temp folder, and timestamps in UTC. The result is as strict as the
strictest lake the query can see, even for `SELECT 1` (fail-closed): when the tenant has a
confidential lake, writing the result into an internal lake with `to=` needs
`allow_classification`. An archived lake is not visible, and a table that cannot be read is
left out with a `TABLE_SKIPPED` warning.

```python
with debox.session() as s:
    s.dataset.fetch_all(sql="SELECT count(*) AS n FROM sales.orders")  # a pyarrow.Table
    s.dataset.fetch_all(sql="SELECT * FROM sales.orders WHERE id > 1", to="sales.recent")
```

```sh
uv run debox dataset fetch-all --sql "SELECT id FROM sales.orders ORDER BY id DESC"
uv run debox dataset fetch-one --sql "SELECT max(id) AS newest FROM sales.orders"
```

**Profile and check.** `profile` summarizes every column of a table version (type, range,
distinct count, nulls, quartiles); `check` runs quality rules over it and gives one verdict
per rule, with up to `sample_rows` (default 20, 0 to 1000 in the dataset config) violating
rows. The rule types are `not_null`, `unique`, `accepted_values`, `range`, `relationship`,
`freshness`, `sql`, `row_count`, `columns` and `expect`; a rule's `level` is `error` (the
default) or `warn`. A `sql` rule selects the violating rows from the view `data`, the table
being checked, plus the views of the relationship targets the same check reads (`__to_N`);
every target's level counts in the result's classification. It never sees other lake tables.
The metrics count `rules`, `failed` (failed `error` rules) and `warned` (failed `warn` rules).
Rules come inline or from a TOML file of
`[[rules]]` tables in a scope; a relationship's other table is read at its current version.
`alias.table@N` profiles or checks version N. A failed `error` rule fails the call (exit 1)
and the report keeps every verdict; a failed `warn` rule is a `RULE_WARNING` and the call
succeeds.

```sh
uv run debox dataset profile sales.orders
uv run debox dataset check sales.orders --rules '[{"type": "not_null", "column": "id"}]'
# put a rules file into a scope first (orders.toml holds [[rules]] tables); the scope
# `work` is there already: making work/sales made it
uv run debox storage write_file work rules/orders.toml --from-file orders.toml
uv run debox dataset check sales.orders --rules-scope work --rules-file rules/orders.toml
uv run debox dataset check sales.orders@0 --rules-scope work --rules-file rules/orders.toml --json
```

```python
with debox.session() as s:
    s.dataset.profile(table="sales.orders")  # Rows, one per column
    rows = s.dataset.check(table="sales.orders", rules=[{"type": "row_count", "min": 1}])
    # a failed rule raises OperationError; its .result.report["verdicts"] has them all
```

**Notes and contracts.** `annotate` keeps a note with a table, and `contract` keeps quality
rules with it, in `check`'s form (inline, or a TOML file in a scope), which every write to
the table must pass. A write checks the contract on the table as the write would leave it,
before it commits: an append's rows already there plus the new ones, an overwrite's new rows
alone. A failed `error` rule writes nothing and fails the call with `CONTRACT_FAILED` (exit 1):
its message names the rules and their violation counts, never a value, and the report's
`verdicts` hold every rule's result with up to `sample_rows` violating rows. A failed `warn`
rule writes, with a `CONTRACT_WARNING`. A dry run (`dry_run=True`) checks the contract too
and writes nothing; its report's `version` is the version the write would make, or, on
`CONTRACT_FAILED`, the table's current version. `check` with no rules checks the table's
contract. A table with a
contract takes one write at a time: another write waits for the first, up to a minute, then
gives `TABLE_BUSY`. A write to a table with no contract works as before.

A `fetch-all --to` that the contract refuses keeps the write's report, verdicts too, under
`written`. Data with other columns is refused before a row is read (`SCHEMA_MISMATCH`). A
rule that cannot run on the table, such as one naming a column it does not have, is
`INVALID_RULES` naming the contract's rule ("rule 1:not_null of sales.orders's contract:
..."), with the engine's close names. `drop` waits a few seconds for a running write, then
gives `TABLE_BUSY`; a write that finds its table dropped right before it commits writes
nothing (`TABLE_GONE`). A contract the catalog cannot read, damaged, is
`CONTRACT_UNREADABLE`: every write and `check` of the contract are refused until you set it
again or `--clear` it, and `show` reports `"contract": {"unreadable": true}`.

Notes and contracts are kept in main's dataset catalog, by the lake's id and the table's
folder name, so they survive `storage mark SCOPE --alias NAME`, except a `relationship`
rule's `to`: it names its other table by alias, so after that lake's alias changes, every
write to the table is refused (`LAKE_NOT_FOUND`, naming the rule) until you update the
contract to name the table as it is now. `contract` looks the other table up when you set
it: one that is not there is `TABLE_NOT_FOUND` (or `LAKE_NOT_FOUND`), with the close name.
`show` prints them, `drop` hides them with the table, and `restore` brings them back. A
contract replaces the last one, and `--clear` removes it; an empty note clears the note. A
write is checked in its runtime with the rules main read; a relationship rule's other table
is read at its current version.

```sh
uv run debox dataset annotate sales.orders "The web shop's orders, one row per order."
uv run debox dataset contract sales.orders --rules-scope work --rules-file rules/orders.toml
uv run debox dataset contract sales.orders --rules '[{"type": "unique", "columns": ["id"]}]'
uv run debox dataset show sales.orders        # "note", and "contract": its count and rules
uv run debox dataset check sales.orders       # no rules given: the table's contract
uv run debox dataset fetch-all sales.orders --to sales.orders   # exit 1: CONTRACT_FAILED,
                                              # every id would be there twice
uv run debox dataset contract sales.orders --clear
```

```python
import pyarrow as pa
from debox.api import OperationError

with debox.session() as s:
    s.dataset.contract(table="sales.orders", rules=[{"type": "unique", "columns": ["id"]}])
    try:
        s.dataset.write(table="sales.orders", value=pa.table({"id": [3]}))  # 3 is there
    except OperationError as e:  # nothing was written
        e.result.report["verdicts"]  # [{"rule": "1:unique", "passed": False, "violations": 1,
        # "sample": [{"id": 3, "duplicates": 2}], ...}, ...]
    s.dataset.write(table="sales.orders", value=pa.table({"id": [4]}), dry_run=True)
```

**Reconcile.** `reconcile` compares two lake tables, or two versions of one
(`sales.orders@3` against `sales.orders`), and reports what differs. Rows match by `keys`
(column names compare without regard to case). Values compare in a canonical form: NULL is not
`''`, decimals compare at the wider scale, timestamps as UTC (so `+01:00` equals the same
instant in UTC), text in NFC, and floats within `float_tolerance` (a finite number, 0 or more;
default 1e-9). `group_by` with `measures` also compares each measure's exact sum per group;
`exclude` skips columns that differ by design. The report holds `summary` (exact counts),
`duplicate_keys`, `mismatches` and `groups`, each list capped at `sample_rows`. Any
difference, duplicate keys included, fails the call with `TABLES_DIFFER` (exit 1; the message
holds counts only) and the report stays; a key, group or measure column that is not in both
tables is `UNKNOWN_COLUMNS`. The result is as strict as the stricter of the two lakes.

```sh
uv run debox dataset reconcile sales.orders@0 sales.orders --keys id        # exit 1 if they differ
uv run debox dataset reconcile sales.orders sales.orders_copy --keys id --group-by region --measures amount --json   # illustrative: your own tables and columns
```

```python
with debox.session() as s:
    s.dataset.reconcile(left="sales.orders@0", right="sales.orders", keys=["id"])
    # a difference raises OperationError; its .result.report has the details
```

A write appends (or `mode="overwrite"` replaces the table, columns too; older versions stay
readable), refuses other columns, or a column whose values the table's type would change
(`1.5` into `int64`: `SCHEMA_MISMATCH`; a value too large for its column:
`VALUE_DOES_NOT_FIT`; a null in a required one: `NULL_IN_REQUIRED_COLUMN`), refuses a column
of a type Delta has none for (a time of day, a duration, float16: `TYPE_NOT_IN_DELTA`), cuts a timestamp
to the microsecond Delta keeps (warning `TIMESTAMP_TRUNCATED`), and refuses rows whose level
is above the lake's (`CLASSIFICATION_BLOCKED`, unless `allow_classification`): a `fetch_all(to=...)`
passes its source's level to the write, so a confidential lake's rows never land in an
internal lake by accident. `dry_run=True` checks the table (and its contract) and counts the
rows without writing; an operation that is a dry run passes it on to its own write
(`DRY_RUN_CHILD_WRITES` otherwise, before anything runs). Each table is a `lake_table`
artifact; `drop` archives it and `restore` makes it active again. Run history keeps names,
versions and counts, never rows.

**The lake doctor.** `dataset doctor` checks every lake (`--lake ALIAS` for one) in main,
without a runtime, so `debox doctor`, which runs it with the other doctors, stays offline.
Each finding is a warning with its fix. The plain run lists what `--repair` would do;
`--repair` does it and lists what it did (`TENANT_ARCHIVED` on an archived tenant). It never
changes a folder or a contract: their findings say what to do by hand.

- **A lake's folder.** `STRAY_ENTRY`: something that is not a Delta table (move it out of the
  folder). `BAD_TABLE_NAME`: a table whose folder name is no table name (rename the folder).
  Both quote the name as it is. `lake.toml`, what file browsers leave (`.DS_Store`,
  `Thumbs.db`, `desktop.ini`) and a table's `_debox_write.lock` are known; `lake.toml` itself
  is `storage.doctor`'s. `LAKE_FOLDER_MISSING`: the lake's folder is gone (put it back, or
  `storage trash` the lake); until it is back, `--repair` changes nothing of that lake.
  `LAKE_UNREADABLE`: debox cannot list the lake's folder or look into it (the error's type
  only; check its permissions); the doctor goes on with the other lakes, and `--repair`
  changes nothing of that lake until it can read it.
- **A lake in the trash** (`storage trash`) can come back with its tables, so `--repair`
  changes nothing of it: its findings name the trash item to restore (`debox storage
  restore ID`). Once the trash is emptied, the lake is gone and `--repair` does its work.
- **Notes and contracts.** `CONTRACT_ORPHAN`: a note or contract whose table, or whole lake,
  is gone (`--repair` removes it; while the lake is in the trash it is kept).
  `ENTRY_TRASH_GONE`: a dropped table's note or contract whose trash item is gone
  (`--repair` removes it; a new table of the name never gets it, and a table that was
  restored gets its note and contract set again with `dataset annotate` and `dataset
  contract`). `CONTRACT_TARGET_GONE`: a relationship rule names a
  table that is not there, so every write to the table is refused (update the contract with
  `dataset contract`). `CONTRACT_UNREADABLE`: a contract the catalog cannot read, damaged
  (set it again with `dataset contract`, or `--clear` it); the other checks still run.
- **`lake_table` artifacts.** `ARTIFACT_TRASH_GONE`: a dropped table's archived artifact
  whose trash item is gone (`--repair` removes it). `ALIAS_ORPHAN`: an artifact still named
  after a lake's old alias (`--repair` renames it `NEWALIAS.table`, or archives it when that
  name has an artifact already or no lake holds its table; while its lake is in the trash
  it is kept). `ALIAS_ORPHAN_AMBIGUOUS`: an
  older artifact with no lake tag, whose table two lakes hold: never repaired; archive it
  (`debox artifacts set_status ID archived`) and the table's next write registers it.
  `DOCTOR_LIST_CUT`: only the newest 10000 artifacts of a status were checked. Debox tags a
  table's artifacts `lake-<id>` and `trash-<id>`; a tag of yours such as `trash-later`, with
  no id after the dash, is never taken for one.
- **`--deep`** also opens each table with deltalake, in a runtime (the `dataset` feature):
  `BAD_TABLE` names a table it cannot open and the error's type only (put the folder back
  from a backup, or `dataset drop` it). A runtime that cannot start is `INSPECT_SKIPPED` for
  every lake left, a warning, and the other checks still run. A lake whose tables could not
  be opened for another reason (its folder cannot be read, the worker crashed) is
  `INSPECT_FAILED`, and the next lake is still opened. Without `--deep` the report's
  `not_opened` counts the tables it did not open.

```sh
uv run debox dataset doctor                     # every lake: what is wrong, what --repair would do
uv run debox dataset doctor --lake sales --deep # one lake, each table opened in a runtime
uv run debox dataset doctor --repair            # does it, and lists what it did
uv run debox doctor                             # every doctor, dataset's too; exit 5 if one finds
```

From Python the same operations take typed configs:

```python
import debox
from debox.storage.configs import ProjectConfig

with debox.session() as s:
    s.storage.create(
        scope="jobs/fx",
        kind="project",
        project=ProjectConfig(tasks={"run": "python -m fx"}, env={"FX_BASE": "EUR"}),
    )
    s.storage.run(scope="jobs/fx", task="run")
```

A module that keeps files of its own gets a `module` scope the first time it needs one:
`notebooks` (the notebook module's) and `runtimes` (each runtime's environment). Only its
module changes that scope or anything in it (`SCOPE_OWNED` for anyone else), and no other
scope may take its name (`SCOPE_RESERVED`). If you already have a scope with that name,
debox asks you to rename yours (`SCOPE_EXISTS`) rather than taking it over. There is no
DuckDB scratch file: an SQL fetch's DuckDB lives in memory for one call.

Lake tables are Delta tables (Parquet plus a `_delta_log/` of JSON commits), written and read
as Arrow with exact types; "Lakes and datasets" above shows the operations, SQL over every
lake table at once, notes and contracts and the lake doctor among them. The design,
`docs/superpowers/specs/2026-12-08-debox-design.md`, describes them.

**Notebook.** `run.sh TENANT` (Linux, macOS) or `run.bat TENANT` (Windows) opens debox in a
notebook for one tenant, with the folder you start it from as the debox home: run it from your
work folder, for example `cd ~/work && ~/src/debox/run.sh acme`. TENANT may be left out when
exactly one tenant exists or `DEBOX_TENANT` is set; a wrong name stops the script with the fix.
It sets `DEBOX_HOME` to that folder and `DEBOX_TENANT`, points `TEMP`, `TMP` and `TMPDIR` at
`tenants/<tenant>/temp/`, and runs `debox notebook start --wait`, which runs JupyterLab in the
`notebooks` scope (`files/notebooks/`, owned by the notebook module) until you press Ctrl-C.

`debox notebook start [--port N]` starts it in the background instead (needs `uv sync
--extra main --extra notebook`, else `NOT_INSTALLED`): it prints the login URL with its token to the
terminal only, while the result shows the URL without it; a second `start` reuses the running
server (and says so if you asked for another port). `debox notebook list` shows the running servers (pid, port, URL) and `debox notebook
stop` stops them. The server runs in debox's own environment with `DEBOX_HOME`,
`DEBOX_TENANT`, `DEBOX_ENVIRONMENT` (when the session has one; `debox.session()` reads it
like `DEBOX_TENANT`) and the tenant's temp folder, so `debox.session()` in a notebook opens
the same tenant.

In a notebook, the lakes are `s.dataset` (or `debox.Datasets()`):

```python
import debox

with debox.session() as s:
    s.dataset.tables()  # every lake table
    t = s.dataset.fetch_all(sql="SELECT * FROM sales.orders o JOIN crm.customer c USING (id)")
    s.dataset.write(table="sales.orders_clean", value=t, mode="overwrite")
    s.dataset.history(table="sales.orders_clean")
    s.dataset["sales.orders@3"]  # version 3
```

*Rewrite in progress: the rest of this section describes the old code.*

Notebooks are saved without outputs while the `notebooks` scope is classified `internal` or
above (its default); execution counts are always cleared.

Data reaches a project only by copy, with `storage copy-in` (see `debox storage` above): an
outside file, or a scope's file or folder (`storage copy-in proj downloads:bank/stmt.csv --path
inputs/stmt.csv`) at that scope's level, so confidential or restricted data is refused into a
laxer project (`CLASSIFICATION_BLOCKED`) unless `--allow-classification`.

`debox storage notebook SCOPE [--port N] [--wait]` starts JupyterLab inside the project's own
uv environment (`uv run --with jupyterlab`), with the same clean environment as `storage run`:
no `DEBOX_*`, no debox, only the approved secrets. The project reaches no debox data; bring
data in with `storage copy_in`. `--stop` stops the project's servers.

`debox items` keeps the pile findable. `items recent [--kind K] [--scope S]` lists the
profiles, saved queries, scopes, datasets and workspaces you used last (read from the run
history, so nothing extra is logged; `--scope` shows what was used together with that
scope). `items find TEXT` searches all of them plus your notes and categories. `items get
KIND NAME` shows one item: its record, last use, use count and what it was used with.
`items set KIND NAME [--pin|--unpin] [--category C] [--note N]` is the setter, and `items
list [--pinned] [--category C]` browses what you marked.

Things change shape without losing their links. `storage rename SCOPE NEW` moves a scope
with its children, records, project state and marks (a running project is refused; a moved
`.venv` needs `storage sync`). `query rename NAME NEW` keeps every revision. Runs recorded
under an old name still count toward the new one in `items`. `items archive KIND NAME
[--undo]` hides an item from `items recent` and `items find` (add `--all` to see it);
nothing is deleted and it still works by name. `items supersede KIND OLD NEW` records that
NEW replaces OLD and archives OLD; `items get` shows `superseded_by` and `supersedes`.

In a notebook the same helpers are `debox.Items()` (or `ws.items` on a `Workspace`), and
their results render as tables:

```python
from debox import Items

items = Items()
items.recent(kind="query")  # what you used last
items.find("ledger")  # every registry, notes and categories
items.set("query", "orders", pin=True, category="finance", note="Q3 close")
items.get("query", "orders")  # record, marks, uses, used with
```

Once `DEBOX_HOME` exists, every operation is recorded in the run history with its params
(bind values and secrets stored only as hashes), progress and result. `debox runs list
[--failed]`, `debox runs show RUN_ID` and `debox runs retry RUN_ID [--bind NAME=VALUE]` read
and repeat runs; a run whose process died shows as `abandoned`.

Every published dataset version is indexed. `debox dataset list|search|show|preview|validate|
annotate|expire` find and inspect them (`customers`, `customers@2` or a version id), and
`debox dataset rebuild` re-creates the index from the manifests on disk.

`debox db extract ... --reuse [--ttl 24h] [--freshness-sql "SELECT max(updated_at) FROM t"]`
returns the newest identical, intact version instead of extracting again. When it cannot,
`report.cache.reason` says why (for example `PARAMS_CHANGED:run_date` or `SCHEMA_CHANGED:AMOUNT`).

`debox dataset profile sales.orders` summarizes every column of a lake table version;
`debox dataset check sales.orders --rules-scope work --rules-file rules/orders.toml` (the file
is in the scope: `debox storage write_file work rules/orders.toml --from-file orders.toml`) runs
quality rules (`not_null`, `unique`, `accepted_values`, `range`, `relationship`, `freshness`,
`sql`, `row_count`, `columns`, `expect`) and exits 1 when an error-level rule fails; a `sql`
rule sees the checked table as `data` and the relationship targets the same check reads
(`__to_N`), never other lake tables.
`debox dataset reconcile A B --keys id [--group-by branch --group-by currency --measures balance]`
compares two lake tables, or two versions of one, after normalizing types, and reports each
differing key, column and group (see "Reconcile" in the dataset section above).

`debox query save NAME query.sql --engine postgres` keeps revisioned SQL in
`$DEBOX_HOME/queries/`; `debox query run NAME --profile P --bind k=v` extracts it, refusing
binds that differ from the names the query declares.

`debox mapping create PROJECT --source DATASET --target catalog:<snapshot>/SCHEMA.TABLE`
starts a mapping project; `mapping edit --patch FILE` adds an immutable draft revision of
field rules (direct, expression, lookup) and `mapping compare PROJECT 1 2` shows what changed.
Expressions use a small whitelisted language (`trim`, `upper`, `substr`, `concat`,
`coalesce`, `cast`, `parse_date`, `nullif`, `round`, ...) that compiles to DuckDB SQL and Python.
`mapping validate` reports conflicts, ambiguous lookup keys, unknown columns, type
mismatches and unmapped columns or values; `mapping submit` then `mapping approve` refuses
(exit 5) while any error remains. `mapping export-review PROJECT --to review.xlsx` hands a revision to
business reviewers; `mapping import-review review.xlsx` brings their edits back as a new draft. Once approved, `mapping generate PROJECT REV --format sql|python` emits
the transformation, and `mapping apply PROJECT REV --dataset NAME` publishes the mapped
data as a new dataset version.

Files come in through storage scopes: `debox transfer fetch --platform local --path DIR
--glob '*.csv' --scope inbox` copies them (originals untouched, logged in `fetched.jsonl`),
`debox file inspect inbox data.csv` shows the detected format, encoding, columns and a
sample, and `debox file ingest inbox --glob '*.csv' --dataset NAME` publishes a version.
CSV leading zeros survive; a non-UTF-8 file is reported (`ENCODING_ASSUMED`), never guessed
silently. Archives are listed by `file inspect`, read in place with a
member path (`--path 'batch.zip!/data/a.csv'`) or extracted with `debox file unpack inbox
batch.zip`; unsafe paths, links, bombs and oversized archives are refused.

`debox db dump --profile P --schema S [--include 'CUST*'] [--with-ddl] [--publish]` copies
every table of a schema into a `dumps/...` storage scope with a `dump.json`; a failed table
makes the run partial, `--resume RUN_ID` finishes it, and `debox ws attach W --scope
dumps/... --as-schema legacy` queries it at once. SQLite files work as a platform too:
`--platform sqlite --path scope:inbox/legacy.db`. Remote files come over `--platform sftp` (host keys pinned,
never auto-added) or from Exchange mail attachments (`--platform owa`, read-only). HTTP
APIs are saved as JSON endpoint templates (`debox query save NAME --engine http --file
endpoint.json`) and fetched page by page with `debox api fetch NAME --profile P --bind
k=v [--ingest --dataset D]`.

`debox ws create|attach|sql|materialize|load-file|export` is a DuckDB workbench. A
workspace pins exact dataset versions and scope files in `workspace.toml`; `ws sql` is
read-only and can only see files in DEBOX_HOME. Deleting `workspace.duckdb` loses nothing:
`debox ws attach NAME --all` rebuilds it.

From Python, `debox.Workspace("name")` wraps the same operations (`extract`, `load_file`,
`materialize`, `sql`, `export`); every call still goes through the Dispatcher.

`debox ws notebook NAME` copies a notebook template into the workspace and starts
JupyterLab (`notebook` extra). `debox recipe save NAME --from DATASET` turns a materialized
result into steps; `debox recipe run NAME --param run_date=2026-12-04` re-runs them
headless. `debox nb reproduce PATH` re-runs a notebook in a fresh kernel.

## Instant toolkit

`toolkit/` holds self-contained check scripts for databases, file transfer and object
storage, mail, LDAP, Exchange, HTTP and gRPC APIs, message brokers, caches, ZooKeeper, Spark
and Flink. Each one is a folder with `.env`, a script, `pyproject.toml` and a README, runnable
with `uv run`. Fetch one as a ready-to-copy zip with the standalone CLI,
`uv run --project toolkit kit fetch <tool>`. `kit fetch` writes `./dist/<tool>-slim.zip`; the `toolkit` plugin
(`plugins/toolkit/`, a later phase) will write the same file through debox. Box and package modes
add uv, Python and the wheels for offline machines. See [toolkit/README.md](toolkit/README.md).

## Layout

| Path | Contents |
| --- | --- |
| `src/debox/` | Package source: core, runtime, contracts, cli, api and the managing modules |
| `plugins/<name>/` | One plugin per folder (`debox-<name>`), a uv workspace member; see [plugins/README.md](plugins/README.md) |
| `plugins/dataset/` | Lake tables: Delta tables in lake scopes, written, read and versioned (`debox-dataset`) |
| `plugins/files/` | Files into Arrow and back: CSV, JSON, JSON Lines, Parquet, Excel and XML from a scope (a file or a pattern) or from outside debox; a table written as Parquet or CSV (`files.write`); a look at a file (`files.show`); zip and tar archives unpacked and zips packed (`files.unpack`, `files.pack`) (`debox-files`) |
| `plugins/echo/` | Test fixture plugin that proves runtime routing; never installed for users |
| `src/debox/contracts/` | Execution result and dataset manifest contracts, error categories and exit codes |
| `src/debox/dispatch/` | Handler base class (lifecycle and state), the Dispatcher, and the ticket path to runtimes: planner, grants, stand-ins, effects, the inline executor, the worker channel (`channel`, framed messages over a worker's stdin and stdout) and value files (`values`, Arrow IPC in the call's temp folder) |
| `src/debox/worker/` | `python -m debox.worker`: runs one ticket inside a runtime and sends its result back over the channel; `--self-test` checks the runtime's packages import |
| `src/debox/testing.py` | `inline_session()`: a session that runs runtime operations in-process, for plugin tests |
| `src/debox/handlers/` | Built-in handlers and `build_dispatcher()` registration |
| `src/debox/api.py` | `debox.run()` and `debox.session()` for notebooks and scripts |
| `src/debox/cli.py` | `debox` command entry point, which dispatches every command |
| `src/debox/registry/` | Lookup registry (`registry.*`) in `state/registry.sqlite` |
| `src/debox/runtimes/` | Runtimes (`runtimes.*`): the processor catalog (`plugins.py`: plugins and kits from the checkout), the runtimes catalog and runtimes made by hand, every change through storage's environment operations; choosing a runtime for a call (`select.py`), making it ready (`ensure.py`) and the runtime locks (`locks.py`); maintenance (`maintenance.py`), `explain.py` and `doctor.py` |
| `src/debox/storage/` | Storage scopes (`storage.*`): persistent, searchable folders under `files/`; runtime environments (the operations in `envs.py`, a runtime's definition in `envdef.py`, uv through `uv.py`, the package store's wheels in `wheels.py`, what a trashed runtime leaves and the store's gc in `envgc.py`) |
| `src/debox/lake/` | Lakes (`lake.*`): Delta tables in lake scopes, read and written as Arrow |
| `src/debox/items/` | Everyday helpers (`items.*`): recents, pins, categories, notes and one search |
| `src/debox/vault/` | Connection profiles (`vault.*`): their secrets in the OS keyring, the planner's answers, encrypted export and import, and `vault doctor`; see its [README](src/debox/vault/README.md) |
| `src/debox/modules/` | Feature modules, one per kind of source (`database` now; files, APIs and others later) |
| `src/debox/modules/database/` | Database adapter interface, adapter registry, engine-neutral `db.*` handlers, catalog snapshot writer and `debox db ...` CLI |
| `src/debox/modules/database/types/oracle/` | Oracle adapter: settings, error diagnosis, connection test, permissions probes and catalog collector |
| `connections/oracle/` | Oracle setup notes, disposable Docker database and fixture SQL |
| `src/debox/modules/database/types/postgres/` | PostgreSQL adapter: settings, error diagnosis, connection test, permissions probes, catalog collector and batch reader |
| `connections/postgres/` | PostgreSQL setup notes, disposable Docker database and fixture SQL |
| `tests/unit/` | Fast tests with no external services |
| `tests/e2e/` | End-to-end tests (marker `e2e`): a call through a real runtime; the first run fetches packages |
| `tests/fixtures/` | Synthetic, version-controlled fixtures |
| `docs/superpowers/specs/` | Design specs (newest only) |
| `docs/superpowers/plans/` | Implementation plans (newest only) |

Other directories from the design proposal (`tools/`, `components/`,
`apps/`, `notebooks/`) are added as the first assets land.

Local state (profiles, registries, DuckDB files, extracts, logs) lives in a workspace
outside the repository, by default `~/.debox/`, and is protected by the local backup flow
(`debox backup`), not by Git. Git holds fresh source only: never commit credentials, private
data or anything `debox init` or day-to-day use creates.

## Handlers and dispatch

Every operation is a handler, and every call (CLI, notebook or script) runs through the
Dispatcher, which initializes handlers on first use, tracks active handlers and runs, turns
failures into a structured result, and shuts everything down at the end, including on
Ctrl-C. See [`CLAUDE.md`](CLAUDE.md) for the rules.

An operation with `runs_in="runtime"` is not run by its handler in main. The Dispatcher hands
it to the executor one module provides: main plans the call, the runtime runs it with only
what its single-use ticket grants, and main applies the writes it deferred and records its
child runs. Tests run the same path in-process with `debox.testing.inline_session()`.

```sh
uv run debox operations          # report on stdout, status on stderr
uv run debox --json operations   # structured execution result on stdout
```

```python
import debox

out = debox.run("system.operations")  # out.result (ExecutionResult), out.report
```

## Database adapters

Database operations (`db.connection_test`, `db.permissions`, `db.catalog`) are engine-neutral handlers.
Each engine implements `debox.modules.database.DatabaseAdapter` (driver check, settings,
connect, error diagnosis, plus optional capability components) and the adapters are
injected into the handlers through an `AdapterRegistry`. Requests name the engine with
the `platform` param (`--platform` on the CLI); a platform without a capability reports
`unsupported` (exit 4). `debox operations` lists the platforms and their capabilities.

```python
import debox
from debox.modules.database import AdapterRegistry
from debox.modules.database.types.oracle.adapter import OracleAdapter

with debox.session(adapters=AdapterRegistry([OracleAdapter()])) as d:
    out = d.dispatch("db.connection_test", {"platform": "oracle", "dsn": "...", "user": "..."})
```

To add an engine, subclass `DatabaseAdapter` in `src/debox/modules/database/types/<platform>/` and add it to
`debox.handlers.default_adapters()`. Unit tests inject fake adapters the same way.

## Contracts

**Execution result** (`debox.contracts.ExecutionResult`): emitted by every tool on request.
Fields: `schema_version`, `tool`, `tool_version`, `run_id`, `status`
(`success` / `partial` / `failed`), `started_at` (UTC), `duration_ms`, `target`
(platform plus a profile reference, never credentials), `metrics`, `warnings`, `errors`,
`artifacts` (relative paths), and optionally `safety_tier` (`S0`–`S5`, declared per
operation and listed by `debox operations`) and `classification`. `target` may carry the
`user` the operation ran as. See
[`tests/fixtures/contracts/result_partial.json`](tests/fixtures/contracts/result_partial.json).

**Dataset manifest** (`debox.contracts.DatasetManifest`): written as `manifest.json`
beside each published dataset version so registries can be rebuilt from disk. Fields:
`schema_version`, `dataset`, `dataset_id`, `version`, `version_id`, `run_id`, `source`
(profile name, query hash, run date, input version IDs), `format`, `row_count`,
`size_bytes`, `extracted_at`, `columns` (mapped and native types), `files` (relative path,
bytes, SHA-256). `DatasetManifest.verify()` checks files against it. See
[`tests/fixtures/contracts/dataset_v3/`](tests/fixtures/contracts/dataset_v3/).

Readers ignore unknown fields within the same `schema_version` and reject other versions.

**Catalog snapshot** (`debox.contracts.CatalogSnapshot`): a directory written by
`db.catalog` with one JSON Lines file per normalized dataset (`schemas`, `objects`,
`columns`, `constraints`, `constraint_columns`, `indexes`, `index_columns`,
`partitions`, `statistics`, `source_code`, `dependencies`) and a `snapshot.json` index:
`schema_version`, `snapshot_id`, `run_id`, `tool`, `collected_at`, `target`, `scope`,
`system`, `datasets` (path, rows, bytes, SHA-256) and `coverage`. Coverage records, per
dataset, the sources read, a status (`collected` / `partial` / `denied` /
`unsupported`), the visibility (`all`, or `accessible` when only what the account can access is visible) and
notes, so a consumer can tell a missing object from an unobserved one. Rows keep
normalized fields and put engine attributes under `native`. Snapshots are published
atomically and `CatalogSnapshot.verify()` checks files and row counts.

**Exit codes**: 0 ok (including partial results), 1 execution failure, 2 invalid input,
3 permission failure, 4 unsupported operation, 5 quality-rule failure.
