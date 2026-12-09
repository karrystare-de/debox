# What the old database code does that the db and query plugins don't cover yet

Research for issue #20 (wayfinder map #14), 2026-12-09.

**How to read the citations.** The old code is at commit `dc3289409f21`; read a file with
`git show dc3289409f21:<path>`. A bare file name (`handlers.py:139`) is under
`src/debox/modules/database/`; `oracle/`, `postgres/` and `sqlite/` are under its `types/`.
`queries/`, `vault/`, `connectors.py` and `handlers/system.py` are under `src/debox/`.
**Design** is `docs/superpowers/specs/2026-12-08-debox-design.md` and **Plan** is
`docs/superpowers/plans/2026-12-07-runtimes-and-plugins.md`, both at `4abbe4c`.

## Short answer

- The design keeps the one-thing-at-a-time read path: test a login, list and show objects, fetch
  one query, download rows or DDL, and saved queries.
- It silently drops the whole-schema work: `db.dump`, `db.catalog` snapshots, `db.catalog_diff`.
- The `permissions` collectors are half covered: `db.probe(profile)` takes no required grants
  and proposes none, and Plan Task 25 doesn't list the collectors to port.
- `db.extract` shrinks to `sql` plus `binds`: table mode, `number_as`, `max_bytes`, the disk
  check, the dry-run plan and `run_date` have no new home.
- Oracle and Postgres use one password each; SQLite uses none. No wallet, TNS folder, thick mode
  or Postgres TLS files were ever supported (the toolkit's own tools support them).

## Old thing → where the design puts it

"Not covered" means neither the design nor the plan names it.

### Operations

| Old | What it did | New home |
|---|---|---|
| `db.connection_test` (S1) | Staged test: configuration, DNS, TCP, TLS (Oracle `tcps` only), driver, login, session identity, round trip, time zone and clock skew, Unicode round trip; warns `VARCHAR_UNICODE_LOSSY` (`oracle/connection_test.py:41-201`, `postgres/connection_test.py:38-197`). SQLite adds `PRAGMA quick_check` (`sqlite/adapter.py:53-96`). | `db.probe(profile)`, S0 (Design 3651). Probe "logs in, runs one trivial call, and says what the login may do" (Design 1997). The network stages, clock skew and Unicode check aren't mentioned. **Partly covered.** |
| `db.permissions` (S1) | Grants, roles and read-only capability probes, checked against required tables, routines and privileges; proposes grants. See below. | Named in `db.probe`'s "Was" column (Design 3651). **Partly covered**; see below. |
| `db.catalog` (S1) | Writes a snapshot folder: 11 JSON Lines datasets (schemas, objects, columns, constraints, constraint_columns, indexes, index_columns, partitions, statistics, source_code, dependencies) and `snapshot.json` with per-dataset coverage and visibility; default `$DEBOX_HOME/artifacts/catalog/<run_id>`; staged, then renamed (`handlers.py:259-393`, `catalog.py:86-156`, old `src/debox/contracts/catalog.py:39-58`). | `db.list(profile, schema=None, pattern=None)` and `db.show(profile, object)`, both small reports (Design 3652-3653, 2060-2063). A whole-schema snapshot on disk, coverage and visibility: **not covered**. The `debox.contracts.catalog` contract is gone (`src/debox/contracts/` now holds `issue`, `result`, `ticket`). |
| `db.extract` (S2) | A table or a query into a new Parquet dataset version, exact types, limits always on (`handlers.py:396-717`). | `db.fetch_*(profile, sql, binds, oracle, postgres)` (Design 3654); `fetch_all(to=)` writes a lake table (Design 2339, 2344-2348); `db.download(sql, format="parquet"\|"csv")` writes a file (Design 3655, 3658-3659). **Partly covered**; see "db.extract in detail". |
| `db.ddl` (S1) | Every object of the given schemas (default: every visible user schema), one file each at `ddl/<schema>/<type>/<name>.sql`, plus `order.txt` in dependency order; cycles warned (`DEPENDENCY_CYCLE`); a failed object makes it partial (`handlers.py:720-870`, `ddl.py:12-49`). Oracle via `DBMS_METADATA` (`oracle/ddl.py:1-29`); SQLite from stored `sqlite_schema.sql` (`sqlite/catalog.py:1-4`); Postgres: none (`postgres/adapter.py:7-9, 75`). | `db.download(objects=..., format="sql")`, one `{object}.sql` per object (Design 3655, 3660-3661), and DDL text in `db.show` (Design 3653). Dependency order, `order.txt`, cycle warnings and "a whole schema" by default: **not covered**. Postgres DDL has no old code to port. |
| `db.dump` (S2) | Every table of a schema into a storage scope, with `dump.json`. See below. | **Not covered.** |
| `db.catalog_diff` (S0) | What changed between two catalog snapshots. See below. | **Not covered.** |
| `system.operations` platforms | Listed each platform and its capabilities (`handlers/system.py:31-35`). | `runtimes.plugins` lists plugins and features (Design 2017-2021); `db.connector_schema(platform)` (Design 3650). Covered. |
| `query.save` | Saves SQL as an immutable revision (sha256) at `$DEBOX_HOME/queries/<engine>/<name>.<rev12>.sql`; records declared bind names; `tags`; engines `oracle`, `postgres`, `sqlite`, `http`; `ENGINE_MISMATCH` if re-saved for another engine (`queries/handlers.py:128-192`, `33-38`). | `query.save(name, sql, engine, description=None)` in the `query` scope (Design 3678-3681). Covered, except `tags` (not a param; artifacts carry tags, Design 821) and the `http` engine (not mentioned). |
| `query.list` (`--text` full-text search) | FTS5 over name, description, tags and SQL (`queries/handlers.py:195-218`). | `query.list` and `query.search` (Design 3682). Covered. |
| `query.show` (`NAME@REV`) | Text and every revision (`queries/handlers.py:96-111, 221-242`). | `query.show`; `query.text(name, rev)` child-only (Design 3682-3684). Covered. |
| `query.rename` | Keeps every revision (`queries/handlers.py:58-92`). | `query.rename` (Design 3682). Covered. |
| `query.run` | Checks binds exactly (`BIND_MISMATCH`), refuses `http` queries and a profile of another engine (`ENGINE_MISMATCH`), then dispatches `db.extract`; the dataset defaults to the query's name (`queries/handlers.py:245-300`). | `query.fetch_*(name, profile, binds={}, rev=None)` child-dispatches `db.fetch_*` (Design 3685-3688). The engine-versus-profile check isn't mentioned. |
| none | | `query.diff(name, a, b)` is new (Design 3682). |

### db.extract in detail

| Old feature | Old cite | New home |
|---|---|---|
| `sql` plus `binds` (scalars only) | `handlers.py:909-923` | `fetch_*(sql, binds)` (Design 3654). Covered. |
| `table` (`OWNER.NAME`) with `where`, `columns`, `exclude_columns` | `handlers.py:913-917, 955-969`; `cli.py:125-150` | **Not covered**: `fetch_*` takes `sql` only. |
| Row limit pushed into the SQL for tables (`FETCH FIRST :debox_limit` / `LIMIT`) | `oracle/extract.py:79`; `postgres/extract.py:73` | Not mentioned. |
| Oracle zoned timestamps turned into UTC in table mode (`SYS_EXTRACT_UTC`); query mode only warns `TZ_OFFSET_DROPPED` | `oracle/extract.py:63-66, 95-96, 124-125` | Not mentioned. With `sql` only, every Oracle fetch is "query mode" and loses the offset. |
| `max_rows` (1,000,000), `TRUNCATED`, PARTIAL | `handlers.py:944, 686-692` | `FetchConfig.max_rows=1_000_000`; `fetch_all` is PARTIAL with `TRUNCATED` (Design 2342, 2075-2076). Covered. |
| `max_bytes` (2 GiB of Arrow) | `handlers.py:945, 631-633` | **Not covered.** |
| `DISK_BUDGET`: refuse unless free space is twice `max_bytes` | `handlers.py:972-983` | **Not covered.** |
| `batch_size` (10,000) | `handlers.py:946` | `fetch_size=10_000`, `OracleConfig.arraysize`, `PostgresConfig.itersize` (Design 2342, 3640-3642). Covered. |
| `number_as=decimal\|double` for unconstrained `NUMBER` / `numeric` | `oracle/extract.py:143-162, 252-259`; `postgres/extract.py:8-10` | **Not covered**: both connector configs have `number_scale` only (Design 3640-3642). |
| `number_scale` (10) | `oracle/extract.py:26, 256-258` | `number_scale=10` (Design 3640-3642). Covered. |
| `call_timeout` (Oracle per round trip, Postgres statement timeout) | `oracle/extract.py:262-268`; `postgres/extract.py:66` | `call_timeout_ms`, `statement_timeout_ms` (Design 3640-3642). Covered. |
| `dry_run`: the SQL, bind names and column types, no rows | `handlers.py:492-508` | **Not covered** for fetches. |
| `UNSUPPORTED_COLUMN_TYPE` lists the columns to exclude; `SCHEMA_DRIFT` | `adapter.py:89-95`; `handlers.py:475-478, 643-649` | Not mentioned. With no `exclude_columns`, the fix is to edit the SQL. |
| `run_date`, the profile and a hash of the SQL in the manifest | `handlers.py:663-668` | Not mentioned. The design doesn't say what a lake write records about its source. |
| Extraction cache: `reuse`, `ttl`, `freshness_sql`, `verify` | `cache.py:1-10`; `handlers.py:509-517, 540-601` | Not ported, by call (Design 3669-3670). |
| Stop a running statement when cut short | `handlers.py:443-448`; `adapter.py:145-147` | `fetch_one` cancels; closing a cursor cancels (Design 2077-2078; Plan 1655). Covered. |

### CLI and connection fields

| Old | Old cite | New home |
|---|---|---|
| `debox db test-connection`, `permissions`, `catalog`, `extract`, `dump`, `catalog-diff`, `ddl` | `cli.py:22-271` | Commands follow the new operations (`debox db fetch-many ...`, Design 2088-2090). No command for dump, catalog-diff or a permissions check. |
| `--platform` | `cli.py:323-326` | The profile's platform (Design 2370-2374). |
| `--dsn`, `--host`, `--port`, `--service`, `--database`, `--user`, `--path` | `cli.py:327-337` | The profile's settings (Design 2483-2486). |
| Per-call override of a profile's values ("other options override its values") | `cli.py:345-348`; `connectors.py:111-140` | **Not covered.** Only connector values have a per-call layer (`oracle={...}`, Design 2391-2392). |
| `--timeout` (connect timeout; 10 s, SQLite 5 s) | `cli.py:344`; `oracle/settings.py:53`; `sqlite/adapter.py:150` | Not named. No connector config has it (Design 3640-3643); it could be a setting. |
| `--password-env VAR` (defaults `DEBOX_ORACLE_PASSWORD`, `DEBOX_POSTGRES_PASSWORD`) and a hidden terminal prompt; an explicit `--password-env` beat the keyring | `cli.py:338-343`; `oracle/settings.py:158-166`; `postgres/settings.py:134-142`; `connectors.py:136-137` | Dropped. Every secret comes from the vault (owner ruling in #16); configuration from ad hoc places is an anti-goal (Design 301). |
| `DEBOX_ORACLE_DSN`, `DEBOX_ORACLE_USER`, `DEBOX_POSTGRES_DSN`, `DEBOX_POSTGRES_USER` | `oracle/settings.py:20-21, 150-156`; `postgres/settings.py:20-21, 123-132` | Dropped (Design 301). |
| Connecting with no profile at all | `connectors.py:116-118` | **Not covered**: every db operation takes `profile` (Design 3651-3655). |
| `--profile` | `cli.py:345-348` | `profile` (Design 3651-3655). Covered. |
| SQLite `--path scope:<scope>/<file>` (the scope had to be writable) | `connectors.py:169-171, 197-215` | Not mentioned. |
| `--json` after the subcommand | `cli.py:349-355` | `--json` everywhere (`AGENTS.md`, QoL). Covered. |

### Engine features

| Old feature | Old cite | New home |
|---|---|---|
| Oracle thin driver only | `oracle/adapter.py:3-4`; mode only reported, `oracle/connection_test.py:204-208` | `db[oracle]` installs oracledb (Design 2027). Thick mode not mentioned. |
| Oracle DSN forms: Easy Connect, TNS alias, descriptor; results never hold the raw DSN | `oracle/settings.py:23-31, 80-121` | DSN in settings (Design 2485); the scrubbing rule stands (Design 302-303). |
| Oracle error table (ORA, DPY, TNS codes to a category and hint); password scrubbed | `oracle/errors.py:33-98` | Not named; port it (errors must say how to fix them, `AGENTS.md`). |
| Postgres error table (SQLSTATE and message patterns) | `postgres/errors.py:21-76` | Not named; port it. |
| Postgres DSN narrowed to `host[:port]/database` | `postgres/settings.py:3-5, 23-25, 79-94` | Not mentioned. |
| Postgres session read-only (`default_transaction_read_only=on`), autocommit, `application_name=debox` | `postgres/settings.py:42-55` | **Not mentioned.** |
| SQLite opened read-only (`mode=ro`, `PRAGMA query_only`) | `sqlite/adapter.py:99-106` | **Not mentioned.** |
| Oracle: no read-only session; only the describe step refuses a statement that isn't a query | `oracle/extract.py:224-232` | Not mentioned. |
| Postgres server-side (named) cursor | `postgres/extract.py:97-119` | Plan 1654. Covered. |
| Oracle DataFrame fetch with an explicit Arrow schema (oracledb 3.4 or later) | `oracle/extract.py:1-9, 105-114` | `arraysize`, `prefetchrows`, `fetch_lobs` (Design 3640-3641); the read method is the builder's. |
| Type rules: Oracle `NUMBER`, dates, LOBs; Postgres numeric to decimal, `timestamptz` to UTC, other types as text; SQLite storage-class scan (`SQLITE_MIXED_TYPES`) | `oracle/extract.py:143-211`; `postgres/extract.py:8-12`; `sqlite/extract.py:1-13` | Not mentioned; port them. |
| Catalog visibility: Oracle reads `ALL_*` views (only what the account can see, unless it can read the whole dictionary); Postgres reads `pg_catalog` (everything) | `oracle/catalog.py:1-11, 244`; `postgres/catalog.py:1-8` | `db.list` doesn't say whether it reports that a listing may be incomplete. |
| SQL*Plus fixture loader for Oracle integration tests | `oracle/fixture.py:1-46`; used by old `tests/integration/oracle/conftest.py` | Tests are ported (Plan 1611, 1637). The workflows are ticket #33. |

### Vault operations that drove db

| Old | Old cite | New home |
|---|---|---|
| `vault.test --tag/--environment --jobs`: test many profiles in parallel | `vault/handlers.py:253-289` | `vault.test(name)`: one profile (Design 2513-2518). |
| `vault.rotate`: keeps a new password only once a db probe passes with it | `vault/handlers.py:219-250` | **Not covered** (vault operations: Design 2381-2382). |
| `vault.bind` | `vault/handlers.py:207-216` | `vault.edit --secret` (Design 2413-2416). |

## dump.py, catalog_diff.py and the permissions collectors

None of the three is in the design's "Was" column, the operation tables or the plan.

### `db.dump` (`dump.py`, 461 lines)

- Lists one schema's tables through the catalog capability, so it refuses a platform without
  one (`dump.py:78-83, 285-298`). `include` and `exclude` are case-insensitive globs
  (`dump.py:300-303`).
- An exact name in `include` that the account can't see becomes a failed table,
  `TABLE_NOT_VISIBLE`, not a silent gap (`dump.py:304-309, 170-186`). `VISIBILITY_REDUCED`
  warns when the account sees only part of the schema (`dump.py:206-213`).
- Reads each table with the extract rules and limits into
  `<SCHEMA>/<TABLE>/part-0000.parquet`, staged in a hidden `.partial` folder, then renamed
  (`dump.py:84-101, 320-386`).
- Writes into a storage scope `dumps/<profile or platform>/<yyyy-mm-dd>-<run8>`
  (`dump.py:262-275`).
- Runs `jobs` tables at once, one connection each: 1 to 8, default 2 (`dump.py:42, 102-104,
  163-169`).
- `dump.json` records, per table: status (`ok`, `truncated`, `failed`), rows, columns with
  native types, files with sha256 and size, warnings and the error (`dump.py:188-200,
  362-372`).
- `resume RUN_ID` reopens that run's scope and skips tables whose files still match their
  sha256 (`dump.py:148-149, 276-283, 447-453`).
- `with_ddl` adds `ddl.sql` per table (`dump.py:311-317, 356-358`); `publish` also makes each
  table a dataset version `<schema>.<table>`, hard-linked from the scope (`dump.py:216-224,
  388-420`).
- One failed table makes the run partial; all failed makes it failed (`dump.py:234-240`).

**Now:** nothing. The nearest pieces are `db.download(sql=..., format="parquet")`, one query at
a time with a required `to_name` (Design 3655, 3658-3659), and `db.download(objects=...,
format="sql")` (Design 3660-3661). A notebook loop or a pipeline could rebuild part of it, but
not the resume, the sha256 manifest, the parallel connections or the visibility report.

### `db.catalog_diff` (`catalog_diff.py`, 217 lines)

- Takes two `db.catalog` snapshot folders, `a` older and `b` newer, and checks both against
  their manifests first (`INTEGRITY_FAILED`) (`catalog_diff.py:121-138, 165-176`).
- Matches objects on schema, name and type, and columns on schema, table and column,
  ignoring case (`catalog_diff.py:3-4, 50-61`).
- Statuses: `added`, `removed`, `changed`, and `uncertain_removal` for something missing from
  a snapshot that couldn't see everything (`catalog_diff.py:5-8, 34-40`).
- Across engines it compares logical types and lists the native type pairs
  (`catalog_diff.py:10-11, 47-48, 113-116`).
- Publishes the rows as a Parquet dataset version `catalog-diff.<a8>.<b8>`; S0, local files
  only (`catalog_diff.py:12-13, 124, 140-145, 179-195`).

**Now:** nothing, and its input (`db.catalog` snapshots) is gone too. The toolkit's
`schemadiff` compares the tables and columns of two live schemas, by type family across
engines (`toolkit/utils/schemadiff/schemadiff.py:1-8`). It doesn't read snapshots, cover other
object types or know about coverage.

### The permissions collectors (`oracle/permissions.py`, 362 lines; `postgres/permissions.py`, 410 lines)

- **Inputs:** `tables`, `routines` and `required_privileges` (`handlers.py:180-198`;
  `cli.py:42-65`).
- **Oracle:** roles, session roles, system and object privileges (direct and through roles),
  session privileges (`oracle/permissions.py:149-194`). It probes 15 metadata and 6 monitoring
  views with `SELECT ... WHERE 1 = 0` (`34-58, 197-204, 276-289`), reports DDL rights as
  declared but not exercised (`62-69, 206-220`), and tries `DBMS_METADATA.GET_DDL`
  (`325-362`). Each required table gets a SELECT probe; each routine is resolved with
  `DBMS_UTILITY.NAME_RESOLVE`, never called (`226-237, 292-322`). It proposes `GRANT` lines and
  never runs them (`224-241`), and warns `LIMITED_CATALOG_VISIBILITY` without `DBA_*` views
  (`243-255`).
- **Postgres:** role memberships, role attributes (`SUPERUSER` to `BYPASSRLS`), database and
  object privileges, view probes (`postgres/permissions.py:26-53, 119-221`); proposes
  `GRANT USAGE ON SCHEMA`, `GRANT SELECT`, `GRANT EXECUTE ON FUNCTION` and database grants
  (`275-303`).
- **SQLite:** none; a file has no grants (`sqlite/adapter.py:5-6, 128`).
- **Result:** a missing privilege is FAILED with `MISSING_PRIVILEGE`; a source that couldn't be
  read is PARTIAL (`handlers.py:231-248`). Report shape: `reports.py:91-124`.

**Now:** `db.probe` is said to replace it (Design 3651) and to say "what the login may do"
(Design 1997). But `probe(profile)` takes no requirements, so no `missing` list and no proposed
grants. Plan Task 25 ports "the adapters, catalog collectors, DDL export and probe" and doesn't
name the permissions collectors (Plan 1608-1609). Nearby kits: `grantdiff` compares two
accounts' grants (`toolkit/utils/grantdiff/grantdiff.py:1-7`); the `oracle` and `postgres` tools
print permissions with `--all` (`toolkit/tools/oracle/oracle.py:1-8`).

## Secrets and sign-in material per engine

### Oracle (old db module)

- **User:** a setting, not a secret (`oracle/settings.py:51`).
- **Password:** the only secret. From the vault's keyring when the profile had one, else the
  variable named by `--password-env` (default `DEBOX_ORACLE_PASSWORD`), else a hidden terminal
  prompt (`oracle/settings.py:18-19, 158-166`; `connectors.py:136-137, 172-177`). Never a flag
  (`oracle/settings.py:3-5`); scrubbed from error text (`oracle/errors.py:86-87`).
- **DSN:** Easy Connect, TNS alias or full descriptor (`oracle/settings.py:23-31, 105-121`). Not
  a secret, but never stored raw (`oracle/settings.py:80-102`).
- **TNS config:** no `config_dir` reaches the driver (`oracle/settings.py:61-67`), so an alias
  resolves only where python-oracledb finds `tnsnames.ora` by itself. `DPY-4026` ("tnsnames.ora
  file could not be found") is a known error (`oracle/errors.py:60`).
- **Wallet:** not supported. `connect_params` has no wallet location or wallet password
  (`oracle/settings.py:61-67`). An Easy Connect string can carry `?wallet_location=...` through
  to the driver (old `tests/unit/oracle/test_settings.py:80`), but no wallet password can. The
  old vault proposal planned "wallet-style configurations"
  (`docs/proposal/vault-and-registries.md:7` at `dc3289409f21`).
- **Thick mode, Instant Client, SYSDBA-style privileges:** not supported (`oracle/adapter.py:3-4`).
- **For comparison,** the toolkit's `oracle` tool takes `ORACLE_MODE`, `ORACLE_CLIENT_LIB_DIR`,
  `ORACLE_CONFIG_DIR`, `ORACLE_WALLET_DIR`, `ORACLE_WALLET_PASSWORD` and `ORACLE_PRIVILEGE`
  (`toolkit/tools/oracle/.env:18-27`).

### Postgres

- **User:** a setting. **Password:** the only secret, from the same three places, default
  variable `DEBOX_POSTGRES_PASSWORD` (`postgres/settings.py:18-21, 134-142`).
- **DSN:** only `host[:port]/database`, so it can't carry a password
  (`postgres/settings.py:3-5, 79-94`).
- **TLS:** no `sslmode`, root certificate, client certificate or key (`postgres/settings.py:42-55`).
  libpq negotiates TLS on its defaults, and the session stage reports whether it was used
  (`postgres/connection_test.py:88-90, 148-153`).
- **For comparison,** the toolkit's `postgres` tool takes `PG_SSLMODE`, `PG_SSLROOTCERT`,
  `PG_SSLCERT` and `PG_SSLKEY` (`toolkit/tools/postgres/.env:19-23`).

### SQLite

- No user, no password, no secret. Only `path` (a file, or `scope:<scope>/<file>`) and
  `timeout` (`sqlite/adapter.py:4-5, 29-34, 139-157`).

### How the vault held them

- One keyring entry per profile: service `debox`, user the profile's id
  (`vault/secrets.py:1-5, 15-21`), plus a short-lived `:next` entry while rotating
  (`vault/secrets.py:17`; `vault/handlers.py:230-248`). A profile's params could never use a
  secret-looking key (`vault/profiles.py:57, 95-113`).
- The new vault also keeps one keyring entry per profile (Design 2370-2372, 2443-2446). That fits
  every old db engine. It wouldn't fit an Oracle wallet (files plus a wallet password) or a
  Postgres client key, if those ship.

## What looks like an owner decision

1. **Whole-schema work.** `db.dump`, `db.catalog` snapshots and `db.catalog_diff` have no home.
   Drop them, port them as db operations, or leave them to kits (`ddldump`, `schemadiff`) and
   pipelines? (Ticket #21 asks which operations ship.)
2. **Permissions checks.** Should `db.probe` take required tables, routines and privileges, and
   propose grants, as `db.permissions` did? Should it keep the staged DNS, TCP and TLS checks?
   Either way, Task 25's port list needs the collectors added. (#21)
3. **Table extracts.** `fetch_*` takes `sql` only. That drops `where`, `columns`,
   `exclude_columns`, the pushed-down row limit and Oracle's time-zone fix. `number_as`,
   `max_bytes`, the disk check and a dry-run plan are gone too. (#21)
4. **Postgres DDL.** The old code never had it. `download(format="sql")` and DDL in `show` for
   Postgres would be new work. (#21)
5. **Read-only sessions.** The old Postgres and SQLite connections refused writes at the session
   level; Oracle didn't. The design runs any SQL through `fetch_*` at S0 and says nothing about
   writes. Must every db session be read-only? *(Not on the map.)*
6. **Where a SQLite file lives.** A profile's `path` outside debox, or a file in a storage scope?
   How does a runtime get it? The old code resolved `scope:` itself and wanted a writable scope.
   *(Not on the map.)*
7. **Lineage.** Old dataset manifests recorded the profile, a hash of the SQL and a business date.
   The design doesn't say what a lake write from db records. *(Not on the map.)*
8. **Sign-in material beyond a password.** Wallets, TNS config folders, thick mode and Postgres
   TLS files were never in the db module. Ruling #16 says no secret comes from a file named in
   settings, so a wallet would have to live in the vault. (#27)
9. **Connecting without a profile, per-call overrides, environment-variable passwords.** All
   dropped by the design and ruling #16. Worth confirming for SQLite, which has no secret.
10. **`vault.rotate` and bulk `vault.test`.** Both drove db's probe; neither is in the new vault.
11. **Saved HTTP templates.** The old `query` module saved `http` templates; the design doesn't
    say whether `query` keeps that engine. (#22, #24)

Docs note: `README.md` (lines 1049-1053, 1147-1190) and `connections/oracle/README.md` still
describe the old `db.*` operations. The db plugin's PR should rewrite them.
