# Connection vault and lookup registries

[Design proposal](design-proposal.md)

## Connection profiles

A profile has a stable ID, unique local name, adapter, environment, endpoint settings, authentication method, optional user identity, timeouts, labels and a secret reference. Profiles begin with Oracle service-name and wallet-style configurations, with engine-specific options validated by each adapter. Aliases and tags support lookup across environments. Renaming a profile keeps its ID and existing lineage links.

Create, list, search, inspect, edit, validate, export and archive profiles. Inspect displays safe fields with redaction where appropriate. Validation distinguishes configuration, driver, transport and login failures. Imports show name conflicts before writes and require an explicit merge choice. A profile can remain registered while its secret provider is unavailable.

## Secrets and portable use

Store secret references in SQLite. Resolve them at execution through the OS keyring or an approved provider. A portable encrypted-field backend is a later option with authenticated encryption, key versioning and a separately protected key. Keep profile export metadata-only by default and require secret re-binding after import. Apply restricted filesystem permissions to local state. Exclude credentials, credential-bearing URLs and sensitive bind data from logs and manifests.

Treat profile record and credential provider operations as separate failure domains. On rotation, validate the replacement and switch the reference before retiring the old one. Surface pending or orphaned records for retry and cleanup. Test keyring lock, missing reference, rotation failure, profile rename and backup restore using synthetic credentials.

## Lookup and snippet registries

- Store non-secret values by namespace and key with a type, tags and optional validation schema. Support search, history, import preview and export.
- Give snippets and queries an ID, revision, engine, parameter schema, description and source file. Keep immutable revisions in the local state directory, protected by the local backup flow rather than Git. Resolve bound parameter values at execution and retain references or safe summaries in history.
- Link query templates to compatible profiles and datasets. Provide preview and explicitly distinguish a saved query from a recorded run.
- Export registry entries independently so settings and templates can move between machines without moving credentials or analytical data.


## Vault and registry inventory from the scope discussion

### Connection profile operations

| Utility | Description |
|--------|--------|
| `vault_init` | Initialize the local connection registry and encryption configuration. |
| `vault_add` | Register a new connection profile. |
| `vault_get` | Retrieve a connection profile by name or identifier. |
| `vault_search` | Find connections using names, tags or environment. |
| `vault_update` | Update connection configuration or credentials. |
| `vault_delete` | Remove a stored connection profile. |
| `vault_list` | List connections without exposing credentials. |
| `vault_test` | Test connectivity using the appropriate adapter. |
| `vault_test_all` | Test a selected group of connections with bounded concurrency. |
| `vault_clone` | Copy an existing profile to another environment. |
| `vault_import` | Import profiles from supported configuration formats. |
| `vault_export` | Export sanitized profiles or explicitly encrypted backups. |
| `vault_rotate_key` | Rotate the local encryption key. |
| `vault_backup` | Generate a recoverable encrypted backup. |
| `vault_restore` | Restore and verify a vault backup. |
| `vault_check_expiry` | Identify known expiring credentials or certificates. |
| `vault_access_history` | Record local connection profile usage without recording secrets. |
| `vault_generate_dsn` | Generate platform-specific connection parameters. |
| `vault_resolve_secret` | Retrieve an authorized secret for immediate use. |
| `vault_connect` | Return a native connection object using a registered profile. |

### Connection types

| Category | Stored connection types |
|--------|--------|
| Database | Oracle, PostgreSQL, SQL Server, MySQL, MongoDB |
| Data warehouse | Snowflake, BigQuery, Redshift, Databricks |
| Storage | S3, MinIO, ADLS, GCS |
| Messaging | Kafka, RabbitMQ, Redis |
| File transfer | SFTP, FTP, SMB |
| HTTP services | REST, GraphQL, SOAP |
| Remote access | SSH, jump hosts |
| Notification | SMTP, Teams webhooks, Slack |
| Catalog | Iceberg REST, Nessie, Polaris |
| Infrastructure | Docker endpoints, approved Kubernetes contexts |

### Proposed SQLite entities

| Table | Purpose |
|--------|--------|
| `connections` | Name, type, environment, endpoint and connection settings |
| `secrets` | Encrypted secret payloads or external secret references |
| `connection_tags` | Searchable classification and organization |
| `connection_groups` | Group related source and target environments |
| `connection_tests` | Historical connectivity test results |
| `connection_dependencies` | Jump hosts, tunnels and related connection profiles |
| `access_history` | Local usage history |
| `vault_metadata` | Schema version and encryption configuration |

### Credential storage options

| Approach | Description | Recommendation |
|--------|--------|--------|
| OS keyring | SQLite stores profiles; OS credential storage holds secrets. | Preferred default |
| Encrypted SQLite fields | Encrypt individual secret payloads using authenticated encryption. | Portable alternative |
| Encrypted database | Encrypt the entire SQLite file using SQLCipher or equivalent. | Optional |
| External secret provider | Store references to an approved enterprise secret manager. | Enterprise use |

An encrypted-field backend can derive its key from a master passphrase using Argon2id or retrieve a key from the OS keyring. A portable profile export can retain a placeholder for the secret reference and prompt for re-binding on import.

### Example connection profile

```python
{
    "name": "oracle-dw-dev",
    "type": "oracle",
    "environment": "dev",
    "host": "dw-dev.example.local",
    "port": 1521,
    "database": "DW",
    "username": "etl_reader",
    "secret_ref": "secret_001",
    "tags": ["warehouse", "source"],
    "options": {
        "timeout": 30,
        "fetch_size": 10000
    }
}
```

### Lookup operations

| Utility | Description |
|--------|--------|
| `registry_set` | Store a named configuration value. |
| `registry_get` | Retrieve a value by namespace and key. |
| `registry_search` | Search stored names, descriptions and tags. |
| `registry_delete` | Remove an entry. |
| `registry_list` | List values in a namespace. |
| `registry_import` | Import YAML, JSON or TOML configuration. |
| `registry_export` | Export selected configuration namespaces. |
| `registry_history` | Track historical changes to registered values. |
| `registry_resolve` | Resolve references between registered configurations. |
| `registry_validate` | Validate configuration against a supplied schema. |
| `registry_diff` | Compare environment configurations. |
| `registry_watch` | Detect local configuration changes. |

### Lookup namespaces

| Namespace | Example content |
|--------|--------|
| `paths` | Frequently used directories |
| `environments` | DEV, UAT and local environment settings |
| `endpoints` | Service URLs |
| `defaults` | Default fetch sizes, encodings and timeouts |
| `calendars` | Business calendars |
| `mappings` | Frequently reused value mappings |
| `schemas` | Expected dataset schemas |
| `contracts` | Data contract definitions |
| `templates` | SQL and code templates |
| `projects` | Project-specific configuration |
| `preferences` | Personal tool preferences |
| `references` | Documentation and technical resource locations |

```python
registry.set("defaults", "oracle.fetch_size", 10000)

registry.set("paths", "workspace", "D:/data/workspace")

registry.set("mappings", "currency", {
    "704": "VND",
    "840": "USD"
})

fetch_size = registry.get("defaults", "oracle.fetch_size")
```

### Searchable engineering knowledge

| Utility | Description |
|--------|--------|
| `knowledge_add` | Save a technical note or reference. |
| `knowledge_search` | Search notes by keywords, technology or tags. |
| `knowledge_get` | Retrieve a saved technical entry. |
| `knowledge_tag` | Organize notes into searchable categories. |
| `knowledge_import_markdown` | Import technical Markdown documentation. |
| `knowledge_export` | Export selected knowledge entries. |
| `knowledge_add_error` | Record an error, root cause and verified resolution. |
| `knowledge_find_error` | Find previous resolutions for an error message. |
| `knowledge_add_snippet` | Save reusable code snippets. |
| `knowledge_add_command` | Save shell or administration commands. |
| `knowledge_add_decision` | Record an architectural decision and rationale. |
| `knowledge_add_benchmark` | Record benchmark results and testing conditions. |
| `knowledge_add_runbook` | Store repeatable operational procedures. |
| `knowledge_find_related` | Find related entries through tags or explicit links. |

Use a local full-text index such as SQLite FTS5 for terms like `ORA-01031`, `postgres partition swap`, or `rabbitmq retry`. A troubleshooting entry can link to a test script or a reusable SQL template.

### Query and snippet operations

| Utility | Description |
|--------|--------|
| `query_save` | Save a reusable SQL query. |
| `query_search` | Search by description, tables or SQL content. |
| `query_run` | Execute a saved query using a connection alias. |
| `query_parameterize` | Register reusable query parameters. |
| `query_format` | Format SQL using the appropriate dialect. |
| `query_validate` | Perform syntax or static validation. |
| `query_version` | Track changes to saved SQL definitions. |
| `query_compare` | Compare two versions of a query. |
| `query_explain` | Retrieve its execution plan. |
| `query_dependencies` | Identify referenced database objects. |
| `query_export` | Export SQL to standalone files. |
| `query_generate` | Generate SQL from a parameterized template. |
| `query_favorite` | Mark frequently used queries. |
| `query_history` | Record sanitized execution history and duration. |

### Parameterized query example

```bash
debox query run oracle.find_missing_columns \
    --connection oracle-dw-dev \
    --param schema=DEMO \
    --param column=RUNDATE
```
