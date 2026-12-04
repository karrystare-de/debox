# Oracle standalone tools

Milestone 1 tools for Oracle: a staged **connection test**, an account
**permissions report** and a **catalog snapshot**, provided by the Oracle database adapter
(`debox.modules.database.types.oracle.adapter.OracleAdapter`). Both are read-only, use the thin
[python-oracledb](https://python-oracledb.readthedocs.io/) driver (no Oracle
Client install). Like every debox command they run as handlers through the
Dispatcher as the engine-neutral operations `db.connection_test`,
`db.permissions` and `db.catalog` with `platform` set to `oracle`, so the same operations are
available from Python:

```python
import debox

with debox.session() as d:  # handlers are shut down when the block exits
    out = d.dispatch(
        "db.permissions",
        {
            "platform": "oracle",
            "dsn": "localhost:1521/FREEPDB1",
            "user": "debox_reader",
            "tables": ["debox_owner.customers"],
        },
    )
print(out.result.status, out.report["proposed_grants"])
```

On the command line, stdout gets the operation's report as JSON and stderr
gets warnings, errors and a one-line status. With `--json` (before or after
the subcommand), stdout gets the structured execution result instead. The
exit code follows the shared contract: 2 for invalid settings, 3 for a
rejected login or missing privileges, 4 when the driver is missing, and 1 for
network and other failures.

## Setup

```sh
uv sync --extra oracle
```

### Connection settings

| Setting | Flag | Environment variable |
| --- | --- | --- |
| Database | `--dsn host:port/service` or `--host`, `--port`, `--service` | `DEBOX_ORACLE_DSN` |
| User | `--user` | `DEBOX_ORACLE_USER` |
| Password | none, by design | `DEBOX_ORACLE_PASSWORD`, or another variable named with `--password-env`; otherwise a prompt on a terminal |

`--dsn` accepts Easy Connect strings (`host:port/service`, `tcps://host:2484/service`)
and TNS aliases or descriptors. Network stages (DNS, TCP, TLS) only run for
Easy Connect strings, because the driver resolves aliases itself.

Passwords are never accepted as flags, never written to output, and are scrubbed
from driver error messages.

## Connection test

```sh
debox db test-connection --platform oracle --dsn localhost:1521/FREEPDB1 --user debox_reader
```

Stages run in order and later stages are skipped once one fails, so the
failing stage names the broken layer:

| Stage | Checks |
| --- | --- |
| `configuration` | DSN form, host, port, service and protocol |
| `dns` | Host name resolution |
| `tcp` | A TCP connection to the listener port |
| `tls` | TLS handshake and certificate (TCPS only) |
| `driver` | python-oracledb version and thin/thick mode |
| `login` | Authentication and server version |
| `session` | Session user, current schema, database, container, service and instance |
| `round_trip` | `SELECT 1 FROM dual` latency |
| `timezone` | Database and session time zones and clock skew to the client |
| `unicode` | Character sets and a multilingual round trip through VARCHAR2 and NVARCHAR2 |

Errors are classified as `network`, `authentication`, `invalid_input`
(for example an unknown service name), `permission` or `execution`, with the
Oracle error code and a hint.

## Permissions report

```sh
debox db permissions --platform oracle --dsn localhost:1521/FREEPDB1 --user debox_reader \
    --table debox_owner.customers --table debox_owner.transactions \
    --routine debox_owner.banking_api \
    --require-privilege "CREATE TABLE"
```

The report keeps what was **granted** apart from what was **observed**:

* Granted: roles (`USER_ROLE_PRIVS`), enabled session roles, direct and
  role-derived system privileges, effective session privileges, and direct
  and role-derived object grants.
* Observed: independent read-only probes, each reported as `supported`,
  `denied`, `unverified` or `unsupported`.
  * Catalog views (`ALL_*`, `DBA_*`) and monitoring views (`V$*`) with
    `SELECT ... WHERE 1 = 0`, which reads no rows.
  * DDL capabilities declared by system privileges. These are `unverified`
    when the privilege is held, because the report never runs DDL.
  * DDL export through `DBMS_METADATA.GET_DDL`, using the first `--table`
    with an owner, or a table the account owns.
  * `--table`: SELECT access to each table.
  * `--routine`: whether each package, procedure or function resolves for
    execution. The routine is not called.

Anything requested with `--table`, `--routine` or `--require-privilege` that
is missing is listed under `missing`, with `proposed_grants` for review. The
tool never runs a grant. When something required is missing the command exits
with the permission exit code.

## Catalog snapshot

```sh
debox db catalog --platform oracle --dsn localhost:1521/FREEPDB1 --user debox_reader \
    --schema debox_owner --output ./catalog-dev
```

Reads only dictionary views and writes a snapshot directory (see the catalog
snapshot contract in the main README). Without `--schema`, every non-Oracle-maintained
schema that owns a visible object is collected. Without `--output`, the snapshot goes
to `$DEBOX_HOME/artifacts/catalog/<run id>` (`DEBOX_HOME` defaults to `~/.debox`). An
existing non-empty output directory is refused.

| Dataset | Oracle sources |
| --- | --- |
| `schemas` | `ALL_USERS` |
| `objects` | `ALL_OBJECTS`, `ALL_TAB_COMMENTS` (partitions, LOB segments and recycle-bin objects left out) |
| `columns` | `ALL_TAB_COLS` (visible columns), `ALL_COL_COMMENTS`; DDL type spelling plus a logical type |
| `constraints`, `constraint_columns` | `ALL_CONSTRAINTS`, `ALL_CONS_COLUMNS`; `NOT NULL` checks are typed `not_null` |
| `indexes`, `index_columns` | `ALL_INDEXES`, `ALL_IND_COLUMNS`, `ALL_IND_EXPRESSIONS` (descending keys resolved to their column) |
| `partitions` | `ALL_PART_TABLES`, `ALL_PART_KEY_COLUMNS`, `ALL_TAB_PARTITIONS` |
| `statistics` | `ALL_TAB_STATISTICS`; sizes from `DBA_SEGMENTS`, or `USER_SEGMENTS` for the account's own schema |
| `source_code` | `ALL_VIEWS`, `ALL_MVIEWS`, `ALL_SOURCE`, with a SHA-256 per object |
| `dependencies` | `ALL_DEPENDENCIES` |

`ALL_*` views show only what the account can access, so coverage marks visibility
as `accessible` unless the session holds `SELECT ANY DICTIONARY` or
`SELECT_CATALOG_ROLE`. Package bodies owned by another schema are not visible to
an account that only has EXECUTE. When the catalog covers other schemas with
limited visibility the result carries a `LIMITED_CATALOG_VISIBILITY` warning. A
denied view is recorded in `collection_errors` and its dataset's coverage, and the
result is `partial`; if the object inventory itself cannot be read the run fails
with the permission exit code. `DATE` and `TIMESTAMP` values without a time zone
are written as they are stored, with no offset.

## Disposable test database

`docker-compose.yml` runs Oracle Database Free and `fixture/setup.sql` creates
a small synthetic banking schema and three accounts:

| Account | Access |
| --- | --- |
| `DEBOX_OWNER` | Owns `CUSTOMERS`, `ACCOUNTS`, `TRANSACTIONS`, a range-partitioned `DAILY_BALANCES`, a view, a package, a sequence, a trigger and extra indexes and constraints, with gathered statistics; can create tables, views and procedures |
| `DEBOX_READER` | `CREATE SESSION` plus `DEBOX_READ_ROLE`: SELECT on `CUSTOMERS`, `ACCOUNTS` and the view, EXECUTE on the package, and deliberately no access to `TRANSACTIONS` |
| `DEBOX_MINIMAL` | `CREATE SESSION` only |

The passwords in the fixture are throwaway values for this container only.

```sh
cd connections/oracle
docker compose up -d --wait
docker compose exec -T oracle sqlplus -s -L system/debox_system@localhost/FREEPDB1 < fixture/setup.sql

# then, from the repository root
DEBOX_TEST_ORACLE_DSN=localhost:1521/FREEPDB1 uv run pytest -m oracle
```

The test session reloads the fixture itself, so the `sqlplus` step is only
needed to try the tools by hand. Without `DEBOX_TEST_ORACLE_DSN` the Oracle
tests are skipped. Set `DEBOX_ORACLE_PORT` or `DEBOX_ORACLE_SYSTEM_PASSWORD`
before `docker compose up` to change the port or SYSTEM password, and
`DEBOX_TEST_ORACLE_SYSTEM_PASSWORD` to match it for the tests.

```sh
docker compose down   # removes the container and its data
```
