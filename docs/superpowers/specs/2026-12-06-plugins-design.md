# debox processors: modules and kits, and one way to move data

Status: approved by the owner, 2026-12-07. Companion to `2026-12-06-runtimes-design.md` (read that
first), `2026-12-07-projects-design.md` and `2026-12-06-foundation-design.md`. Decisions marked
*(owner)* were made by the owner, and those marked *(call)* were made without them. Behaviour
this spec names but doesn't restate comes from the old code
(`git show dc3289409f21:src/debox/...`), as the foundation spec says.

## Intent

The runtimes design splits managing from executing. This spec says who does the executing,
and how data moves:
- **Each part has one job *(owner)*.** Modules and kits process. Pipeline helps with data.
  Storage only manages files and folders.
- **Data moves one way everywhere *(owner)*.** Every module uses the same flows and the same
  verbs. There is no `db.extract`, `api.get` or `file.fetch`: someone who knows one module
  knows them all. Quick shortcuts exist, but each is built from the proper flows, and those
  flows stay exposed.
- **There are exactly two ways to add a processor *(owner)*:** a debox module (a plugin), or a
  toolkit kit. A kit gets an importable interface with a config, like a module.

The builders of Phases 5 to 10 build each module as a plugin, and each kit's interface, to
this shape.

## Who does what *(owner)*

| Part | Its job | It never |
|---|---|---|
| **Processors: modules (plugins) and kits** | Do the work: connect, fetch, download, read files into Arrow, convert and repair files, check data, write lake tables | choose where a file lives, or write into a folder except through storage |
| **Pipeline** | Helps with data: chains processors in saved, reviewable documents, and shapes the data between steps (SQL, map, trim) | owns files or folders, or reaches a source except through a processor |
| **Storage** | Manages files and folders: scopes, paths, copying files in, moving, trash, temp scopes, and each folder kind's interface (a project's tasks, like a Makefile; a runtime's environment) | reads, converts or reshapes data |
| **Runtimes** | Give processors an environment with their dependencies, and a single-use ticket | process data themselves |
| **Managing modules** (tenants, vault, runs, artifacts, notebook) | Hold the catalogs: who, which secrets, what ran, what exists | process data |

What follows from it *(call)*:
- **`storage.write_parquet` moves to `files.write`.** Turning Arrow into a Parquet file is
  processing. Storage keeps `storage.write_file`, which takes bytes or a staged file. The move
  happens when the files plugin is built; until then the existing operation stays.
- **Kits never pick paths.** debox gives a kit its input and output paths, and storage moves
  the outputs into place.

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
  `history`) return small reports (`Rows`, `Item`), as `runs.list` does today, even though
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

- **`fetch_all(...)`** returns the whole result. It stops at the module's `max_rows`: the call is
  then PARTIAL with `TRUNCATED`, and the hint suggests `fetch_many` or `to=`.
- **`fetch_one(...)`** returns the first row as a one-row table, then closes the source: a
  database cancels the query, and an API asks for the first page only. With no row it returns
  an empty table that keeps the columns *(call)*.
- **`fetch_many(..., size=None)`** opens a cursor and returns its first `size` rows (default:
  the module's `fetch_size`, 10,000 *(call)*). Each later call on the cursor returns the next
  `size` rows, until it is empty.
- **One implementation per module *(call)*.** A module writes one method, `batches(params,
  context)`, that yields `pyarrow.RecordBatch`es. A shared base in `debox.runtime`
  (`FetchHandler`) builds the three operations from it. No module writes its own cursor.
- **The cursor lives in the runtime's worker,** which stays open while the cursor does. See
  "Cursors" in the runtimes spec.
- **In the CLI *(call)*,** a cursor can't outlive the command. In a terminal,
  `debox db fetch-many --size 1000 ...` shows 1,000 rows and asks whether to show more. With
  `--json`, or outside a terminal, it returns the first batch only.

### Files: scope, folder and name

Every file a processor reads or writes is named the same way: the storage scope, the folder
inside it, and the file name *(owner: "path, file name and such")*. Two shared params classes
in `debox.runtime` hold them *(call on the names)*.

**Reading a file (`FileSource`):**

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
  fail with `SCHEMA_MISMATCH`, naming the first file that differs *(call)*. No match fails with
  `FILE_NOT_FOUND`, and close names are suggested.
- **Planning.** A read is planned as `ask storage.path(scope, dir/name)`, or
  `ask storage.path(scope, dir)` for a pattern. `OTHER_TENANT_PATH` and the scope's rules are
  checked there, as today.
- **`outside`** is planned with `planner.stage(path)`: storage copies the file into the call's
  temp scope (`storage.copy_in`, with its outside-path checks) before the worker starts. It
  never copies during `runtimes.explain` or a dry run.
- **In the CLI,** a file can be given as one `dir/name` argument, split at the last `/`
  *(call)*: `debox files fetch-all landing 2026/12/orders.csv`. The `json` options block is
  `--json-opts` there, because `--json` is the global flag. Only an option block (a `Config`
  field) may share a global flag's name (`json`, `tenant`, `environment`, `help`,
  `version`): `Dispatcher.register` refuses any other param named so with
  `PARAM_NAME_RESERVED`. An option block's lists arrive from the CLI's JSON as tuples, and
  the blocks cross to a runtime and back unchanged.

**Writing files (`FileTarget`):**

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

**Format options *(call)*.** Each format has a frozen options class in `debox.runtime`, passed
per call the way db takes `oracle={...}`. At least:
- `csv`: `delimiter=","`, `quote='"'`, `header=True`, `encoding="utf-8"`, `skip_rows=0`,
  `null_values=("",)`;
- `excel`: `sheet=None` (the first), `header_row=1`, `range=None`;
- `json`: `records=None`, the path to the list of records inside the document;
- `xml`: `records`, the XPath of the repeating element;
- `parquet` (writing only): `compression="zstd"`.

An option block that doesn't apply (an `excel` block for a CSV) is refused with
`INVALID_PARAMS`.

### The download verb

`<module>.download(<the module's source params>, +FileTarget)` brings files in from a source.
It works like `dataset.write` *(owner)*: storage is the gate, and the module never writes into
a user scope. Everything under "Writing files" applies.

### Files from outside debox *(owner)*

`storage.copy_in` already copies a file or folder from an outside path (a local folder, a
network share) into a scope. It streams, has a size cap, and refuses paths inside
`DEBOX_HOME` or another tenant. The owner decided: copy by default, move only when asked, no
links.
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

### Temp scopes *(owner)*

A temp scope is a storage scope that holds one call's buffers. The runtimes spec defines it
under "Storage". In short:
- storage creates one for every runtime call, and a shortcut buffers its download there;
- storage discards it when the fetch is done (the value or the cursor is released);
- every debox session discards leftovers when it starts and when it ends.

### Shared params and planning (no copies) *(call)*

`debox.runtime` holds the bases every module extends:
- **A module's source params** name what to read: a profile and a query, an endpoint, a remote
  file, a scope and a path. `FetchHandler` adds the verb's own params:
  - `fetch_many`: `size`;
  - `fetch_all`: `max_rows`, and the lake target `to`, `mode="append"`, `keys=()`;
  - all three: `allow_classification=None`.
- **`FileSource`, `FileTarget` and the format options:** see "Files: scope, folder and name".
- **`FetchConfig`:** `max_rows=1_000_000`, `fetch_size=10_000`. Every fetching module's config
  extends it.
- **`planner.fetch_targets(params)`:** `to` → `child("dataset.write", table=to, mode=mode,
  keys=keys)`. Until the fetch verbs write to the lake, `fetch_all` also refuses `to` at run
  time (`NEEDS_DATASET`), so it never returns rows it was told to write.
- **`planner.download_targets(params, classification=...)`:** checks that the scope
  exists (`ask storage.show`) and that the filled `to_dir` is a folder a grant can match, then
  `defer("storage.write_file", scope=to_scope, path=to_dir, path_under=to_dir,
  overwrite=if_exists == "overwrite", classification=<the source's level>,
  allow_classification=...)`. It returns the filled `to_dir`. `{date}` and `{time}` take the
  plan's time (`planner.planned_at`; a test patches `planner._local_now`). In the
  runtime, `planned_dir(params, request)` fills `to_dir` with the plan's run id and time
  (`request.planned`, from the ticket), so the handler writes under the granted folder,
  never one filled with the runtime's clock; `planned_name(params, request, source_name)`
  fills `to_name` the same way, and `planned_path(params, request, source_name)` joins them
  into the `storage.write_file` path (just the name when `to_dir` is empty). All raise
  `NOT_PLANNED` outside a planned call. The
  run-time `storage.write_file` repeats `overwrite`, `classification` and
  `allow_classification` exactly; only `path` and `from_file` differ, per file.
- **`planner.stage(path)`:** copy an outside file into the call's temp scope before the call.
- **Classification.** A fetch sets `Outcome.classification` from the profile (part of the
  `vault.resolve` answer), or from the scope or the lake for internal reads. A file copied in
  from outside is `internal`, as `copy_in` rates it today.

## Rules every plugin follows

### Layout (the toolkit is the template *(owner)*)
```
plugins/<name>/
  pyproject.toml     name "debox-<name>"; base dependency: debox only
                     [project.optional-dependencies]: `run` (execution dependencies) and one
                     extra per engine, named after its platform (`oracle`, `postgres`, `sftp`)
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
  This is what main installs and imports *(owner: an importable catalog interface plus config)*.
  - A CI job installs main without any plugin extras, imports every plugin's `MODULE`, and
    builds the CLI and completion from it (`test_plugins_import_without_drivers`).
- **The README is generated** from `[tool.debox]` and the `MODULE`'s operations. Its table has
  a "runs in" column. The generator is ported from `toolkit/template/gen_readmes.py`, and
  `--check` runs in CI *(call)*.

### Features
- **The base feature `<plugin>` installs the plugin with its `run` extra.** A plugin with no
  execution dependencies has an empty `run` extra.
- **An engine feature is `<plugin>[<platform>]`.** A profile's platform names the feature
  directly. The plugin whose `ModuleSpec.connector_configs` contains that platform owns it, so
  `planner.profile("erp")` on an `oracle` profile adds `db[oracle]`.
- **A kit's feature is `toolkit[<kit>]`:** its own dependencies (see "Kits").
- **Dependency bounds.** Every dependency has a lower bound and a cap on the next major (as in
  the toolkit). The versions runtimes install are the ones in the repository's lock (runtimes
  spec, *owner: A*).

### The same verbs for every module that connects to something *(call)*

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

### Calls between processors
- **A runtime operation child-dispatched from main** (for example `vault.test` → `db.probe`,
  or `query.fetch_all` → `db.fetch_all`) is planned and ticketed exactly like a top-level call.
- **A child planned inside a runtime call runs in that same runtime,** for example a shortcut's
  `download` and `files.fetch_*`.
- **A deferred write may grant a folder** (`path_under=`) instead of one path, so a `download`
  or a kit, whose file names are known only at run time, can write any file under it, once
  per file. Every other match is exact, and each exact grant allows one write.
  *(Addition to the runtimes spec.)*

## Kits: the toolkit as the second entry point *(owner)*

A kit is a toolkit item (`toolkit/tools/<name>/` or `toolkit/utils/<name>/`). There are 183
today: 51 connection tools and 132 utilities.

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
    dependencies and records that the runtime can run it.
- **The catalog is light *(call)*.** `toolkit.list`, completion and `debox --help` read
  `[tool.kit]` with `tomllib`. A kit's script is imported only when its operation is planned or
  called: importing 183 scripts at start-up would be slow.
- **A kit without the interface yet** is listed, but calling it fails with `KIT_NOT_READY` and a
  hint to run it standalone (`uv run`). Kits get the interface in batches, the most used first
  *(call)*.
- **Pins.** Kits' dependencies are pinned like plugins' (option A): the builder adds them to the
  locked set CI tests, for example as one dependency group per kit in the workspace.

### The main notebook's kits *(owner)*
- **Main adds `requests` and `cryptography`.** `re` is part of Python already.
- **Then 76 kits need nothing more:** 61 use only the standard library, 5 use `requests`, 6 use
  `cryptography` and 4 use DuckDB. The main notebook can call them with no install:
  `s.toolkit.regextest(...)`, `s.toolkit.netpath(...)`.
- **The others** run in a runtime, after `debox runtimes install NAME --kit fixedwidth` or
  automatically, as any call does.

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

## The plugins at a glance

| Plugin | Features (dependencies) | Runs in a runtime | Runs in main | Catalog, scope | Artifact types |
|---|---|---|---|---|---|
| db | `db` (pyarrow), `db[oracle]` (oracledb), `db[postgres]` (psycopg), `db[sqlite]` (none) | probe, list, show, fetch_*, download | connector_schema | none | none |
| dataset | `dataset` (pyarrow, deltalake, duckdb) | fetch_*, write, show, history, profile, check, reconcile, inspect_tables | tables, annotate, contract, contract_rules, drop, doctor | DatasetCatalog; lakes | lake_table |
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

## Each plugin

### db (`debox-db`), ported from `main:src/debox/modules/database/`

- **Configs.** `DbConfig(FetchConfig)`. Connector configs:
  - `OracleConfig(arraysize=10_000, prefetchrows=10_001, fetch_lobs=False,
    call_timeout_ms=None, number_scale=10)`;
  - `PostgresConfig(itersize=10_000, statement_timeout_ms=None, number_scale=10)`;
  - `SqliteConfig()`.

  Precedence: class default < the profile's `connector` values < per call (`oracle={...}`,
  `postgres={...}`).

**Operations:**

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
  archived tenant still refuses the child `dataset.write`.
- **Connections.** One connection per call, or per open cursor. The worker exits afterwards,
  so there is no pool to manage.
- **Not ported *(call)*:** the old `--reuse` extraction cache. Extracts land in the lake, which
  keeps versions.

### dataset (`debox-dataset`), ported from `main:src/debox/lake/` and `datasets/quality.py`

- **Config.** `DatasetConfig(FetchConfig)`: `write_batch_rows=100_000`, `sample_rows=20`.
- **Catalog.** `DatasetCatalog` (`notes`, `contracts`), written only in main.
- **Lakes** are storage scopes of kind `lake`, owned by `dataset`.

**In main:**
- `tables(lake=None)`: from `artifacts.find(type=lake_table)` and `storage.list(kind=lake)`.
- `annotate(table, note)`.
- `contract(table, rules=None, rules_file=None, clear=False)`. Rules are parsed and validated
  in main. The rule schema is plain Python.
- `contract_rules(table)`: S0, hidden, child-only. It is what the planner asks for.
- `drop(table)`: `storage.trash(lake_table=True)` as owner, `artifacts.remove`, and the
  catalog rows. Delta handles live in short-lived workers, so `RESOURCE_BUSY` on Windows
  becomes rare. It stays mapped.
- `doctor(lake=None)`: catalog and artifact drift, and `CONTRACT_ORPHAN`. It child-dispatches
  the hidden runtime operation `dataset.inspect_tables(lake)` for the Delta checks.

**In a runtime (all plan read paths with `ask storage.path(lake, name)` as dataset):**

| Operation | Plans as well | Was |
|---|---|---|
| `fetch_*(table=None, sql=None, version=None)` | exactly one of `table` or `sql`. `sql` plans read paths for every lake of the tenant (views over every table, as on main). | `read`, `sql` |
| `write(table, value, mode="append", keys=(), dry_run=False, allow_classification=None)` | the lake's classification (`ask storage.show`); `ask storage.path(..., write=True)` unless `dry_run`; `ask dataset.contract_rules(table)`; for a new table, `defer artifacts.register(type=lake_table, name=table, id=<allocated>)` | |
| `show(table)` | the note and the contract | `describe` |
| `history(table)`, `profile(table)` | | |
| `check(table, rules=None, rules_file=None, version=None)` | the rules (inline, or the file read in main) | |
| `reconcile(left, right, keys, group_by=(), measures=(), exclude=(), float_tolerance=1e-9)` | both tables' read paths | |
| `inspect_tables(lake)` | hidden; read paths | |

- **`ingest` is gone.** Reading a file into the lake is `files.fetch_all(scope, dir, name,
  to=table)`, a shortcut over `files.fetch_all` and `dataset.write`.
- **The contract is checked in the runtime,** against the table as it would be after the
  write, with rules that came from main. There is still no bypass.
- **Classification.** The value's classification is the producer's (a parent's
  `Outcome.classification`, or `internal` for a top-level value). It is compared with the
  lake's level, which came from the plan.

### files (`debox-files`), ported from `main:src/debox/modules/files/`

- **Config.** `FilesConfig(FetchConfig)`: `max_unpack_bytes=10 * 2**30`, the files module's
  own guard for unpacking *(call)*. `StorageConfig.max_unpack_bytes` stays as the cap
  `storage.copy_in` uses today; renaming it `max_copy_bytes` is left to the builder.
- **In a runtime:** `fetch_*(+FileSource)`. Internal or outside file → Arrow.
  - Formats: CSV, JSON, JSON Lines and Parquet (pyarrow); `.xlsx` with `files[excel]`; XML
    with `files[xml]`. The readers are main's old `file.ingest` readers.
  - It plans the read path as `FileSource` says. Inside a shortcut, the file is in the call's
    own temp scope, which the ticket already holds.
  - Why a runtime, even for CSV *(call)*: one route for every format (Excel and XML need
    packages main never installs), and a shortcut runs it as a child in the runtime it is
    already in. A notebook reading a CSV pays for a worker start; measure it along with the
    warm-worker question in the runtimes spec.
- **In main:**
  - `show(scope, dir, name)` (S0): kind, size, members, and a preview for text, CSV, JSON and
    Parquet (pyarrow is in main). It was `inspect`.
  - `write(value, format="parquet", csv={}, parquet={}, +FileTarget)` (S1): Arrow → a file.
    It replaces `storage.write_parquet` *(call: storage only manages files)*. pyarrow is in
    main, so a notebook's table never travels to a runtime to be saved.
  - `pack(scope, dir, names, +FileTarget)` (S1). `to_name` is the archive's name.
  - `unpack(scope, dir, name, to_scope, to_dir="", if_exists="fail", dry_run=False)` (S1):
    `FileTarget` without `to_name`, because members keep their names. It guards against
    zip-slip and the size limit, writes each member through `storage.write_file`, and storage
    refuses lakes.
- **Large files.** `storage.write_file` accepts a staged file as well as bytes, so large files
  are never held in memory.

### query (`debox-query`), ported from `main:src/debox/queries/`

- **Runs in main.** It has no execution part of its own.
- **Config.** `QueriesConfig(max_text_bytes=1_000_000)`. `max_rows` and `fetch_size` are db's,
  because db does the fetching.
- **Storage.** `QueryCatalog` indexes revisions, and the SQL files live in the `query` scope
  (owner).
- **Operations:**
  - `save(name, sql, engine, description=None)`, which registers a `query` artifact;
  - `show`, `list`, `search`, `diff(name, a, b)`, `rename`;
  - `text(name, rev=None)`: hidden, child-only, for the pipeline planner;
  - `fetch_*(name, profile, binds={}, rev=None)`, which replaces `run`. It reads the SQL,
    checks the declared bind names against `binds` exactly, then child-dispatches the same
    verb on db (`db.fetch_many` for `fetch_many`), which goes to a runtime. It returns db's
    result: the table, or the cursor.

### httpapi (`debox-httpapi`), ported from `main:src/debox/modules/api/`

- **Feature.** `httpapi`, with HTTP through the standard library as on main, and pyarrow for
  the result.
- **Connector config.** `HttpConfig(timeout_s=30, retries=2, page_size=None)`.
- **Operations:**
  - `connector_schema` (main);
  - `probe(profile)` (runtime);
  - `fetch_*(profile, path, method="GET", params={}, body=None, paginate=None, format=None)`
    (runtime). It replaces `fetch`.
    - JSON is flattened to Arrow as on main, and the request templates are ported. `fetch_many`
      asks for pages as it needs them, and `fetch_one` asks for the first page only.
    - With `format=` (`csv`, `xlsx`, `parquet`, ...), the response is a file, and the call is a
      shortcut: `download` into the temp scope, then `files.fetch_*`. It takes the format's
      options (`csv={...}`, ...).
    - It plans the profile and `fetch_targets`. If a template refers to a lookup, it plans
      `ask lookups.get(name)`.
  - `download(profile, path, method="GET", params={}, body=None, +FileTarget)` (runtime, S1).
    `to_name` defaults to the name in `Content-Disposition`, else the URL's last segment.

### transfer (`debox-transfer`), ported from `main:src/debox/modules/transfer/` (http, sftp)

- **Features.** `transfer` covers the `http` platform. `transfer[sftp]` adds paramiko.
- **The `local` platform is gone *(call)*.** Outside files have one route, `storage.copy_in`,
  which reads local folders and network shares and already checks the path.
- **Connector configs** as on main (`SftpConfig`, ...).
- **Operations:**
  - `connector_schema` (main);
  - `probe(profile)` (runtime), the old `test`;
  - `list(profile, dir="", name=None)` (runtime, S0). `name` may be a pattern;
  - `download(profile, dir="", name, +FileTarget)` (runtime, S1), the old `fetch`. `name` may be
    a pattern, and `to_name` defaults to each remote file's own name;
  - `fetch_*(profile, dir="", name, format=None, ...)` (runtime, S0): the shortcut for one
    remote file, with `FileSource`'s read options.

  The remote side is named like a file in storage, with `dir` and `name`, so the two read
  alike *(call)*.

### mail (`debox-mail`), ported from main's transfer `owa` type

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

### toolkit (`debox-toolkit`)

- **Catalog operations, in main:** `list`, `show`, `bundle`, `verify`, `cache` and `doctor`,
  as on main. `bundle` was `fetch` *(call: "fetch" now means fetch_*)*.
- **One operation per kit:** `toolkit.<kit>`, in main or in a runtime (see "Kits").
- **Bundles.** `toolkit.bundle` downloads uv, Python and wheels to build zips for other
  machines. That is its purpose, not a runtime install, so it isn't routed through
  `storage.env_fetch` *(call)*.
  - Its cache (`DEBOX_KIT_CACHE`) is `cache/` in the `toolkit` module scope.
  - Zips go to `dist/` in that scope, or to a user scope through `storage.write_file`.
  - Both stay under `DEBOX_HOME`.

### backup (`debox-backup`)

- **Everything runs in main.**
- **Config.** `BackupConfig(dir="~/.debox-backups", keep_last=10)`.
- **Operations:** `create(dry_run=False)`, `list`, `restore(name, dry_run=False)`, and
  `prune`, which keeps `keep_last`.
- **What a backup holds.** One tenant folder:
  - catalogs are copied with SQLite's backup API, which is safe while they are open;
  - keyring entries are exported encrypted through `vault.export` (child);
  - runtime scopes, the package store, temp scopes and `temp/` are skipped. They are
    rebuildable or throwaway, and each `runtime.toml` is kept *(call)*.

### lookups (`debox-lookups`), ported from `main:src/debox/registry/lookups.py`

- **Everything runs in main.** `LookupCatalog`.
- **Operations:** `set`, `get`, `list`, `remove` and `search`. Planners read values with
  `ask lookups.get(name)`.

### pipeline (`debox-pipeline`), per `2026-12-06-pipeline-design.md` and its plan

- **Its job: helping with data *(owner)*.** A pipeline chains processors (module operations and
  kits) in a saved, reviewable document, and shapes the data between steps. It reaches sources
  and files only through those processors.
- **A catalog of DAGs, run by hand *(owner)*.** A pipeline is a DAG of steps (handles give
  fan-in, fan-out and joins). Saved pipelines are kept in the catalog and run when the owner
  runs them: `debox pipeline run NAME`, or `p.run()` in a notebook. There is no scheduler.
- **Feature.** `pipeline`: pyarrow, duckdb, and defusedxml for the XML steps.
- **Config.** `PipelineConfig(dry_run_rows=1000, keep_failed_days=7)`.
- **Storage.** `PipelineCatalog` holds documents, revisions and the run index. The `pipeline`
  scope holds documents and the `runs/<run_id>/` folders.
- **Artifacts.** Pipelines are artifacts, and runs link to them with `produced_by`.

**In main:**
- `save`, which validates the document and its DSL expressions (plain Python);
- `load`, `list`, `show` (the step graph as text) and `diff`;
- `prepare(name, rev=None, dry_run=False)` (S1): builds or updates the pipeline's own runtime
  for that revision, through `runtimes` (and so through storage), so the first run doesn't
  wait for an install. `dry_run` lists what it would install;
- `record_run`: hidden, the deferred target that writes the run index.

**`pipeline.run(name, rev=None, vars={}, dry_run=False)`, in a runtime.** Its `plan()` walks
the saved document, which names everything:

| Step | Plans |
|---|---|
| `source(profile, query \| saved_query, binds)` | profile; `child db.fetch_all`. A saved query's SQL comes from `ask query.text(name, rev)` and goes into the child's params. |
| `api(...)` source | profile; `child httpapi.fetch_all` |
| lake read | `child dataset.fetch_all` |
| `write(table, mode)` | `child dataset.write`, without a write answer when `dry_run` |
| run folder | `ask storage.path(pipeline, runs/<run_id>, write=not dry_run)` as pipeline |
| lookups in expressions | `ask lookups.get` |
| bookkeeping | `defer pipeline.record_run(...)`, `defer artifacts.link(type=produced_by, ...)` |

- **Its own runtime, one ticket *(owner)*.** Each pipeline runs in `pipeline-<name>`, a runtime
  only it uses, holding exactly the features its document needs (runtimes spec, "Pipelines").
  `pipeline.prepare(name)` builds or updates it ahead of time. Anything the document doesn't
  name is `NOT_GRANTED`: a pipeline can't reach a profile, table or file that isn't in its
  saved document.
- **A dry run writes nothing by construction:** it has no write answers and no deferred
  writes.

## Managing modules that change

- **vault** (main):
  - `vault.resolve` and `vault.secret` stay child-only. In a runtime they are answered from the
    ticket.
  - `vault.test` child-dispatches `<module>.probe`, which goes to a runtime.
  - `vault.add` and `vault.edit` check connector values with `<module>.connector_schema`. The
    module is found from `connector_configs` in the registered specs (`dispatcher.modules()`,
    as storage reads `owns_scope`).
- **storage** (main): only files and folders. It gains temp scopes, `path_under` for deferred
  writes, staged files for `storage.write_file`, `mode="move"` and the size prompt on
  `copy_in`, and the project interface (`2026-12-07-projects-design.md`).
  `write_parquet` moves to `files.write`.
- **notebook** (main): unchanged. Every session, a notebook's included, sweeps temp scopes
  when it opens and closes (runtimes spec).

## Decided by the owner

- **Direct pipeline functions run in the main notebook.** For example `pipeline.trim(table)` or
  `pipeline.map(table, {...})`. They only shape data the notebook already holds, and they need
  only DuckDB, pyarrow and defusedxml, so main adds defusedxml (pure Python). No process start
  per call. Saved pipelines still run in their own runtime.
- **Outside files: copy by default, move only when asked, no links** (see "Files from outside
  debox").

## Left to the builder

- Exact params of the ported operations beyond those named here: follow the old code.
- Which old error codes are kept. New ones follow the `AGENTS.md` rules.
- How `dataset.fetch_*(sql=...)` builds its views over many lakes: as on main.
- File formats and format options beyond those named.
- How a kit with several input or output fields names them as debox params, and how
  `[tool.kit]` maps profile fields to `Config` fields.
- The order in which kits get the interface.
