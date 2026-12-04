# Toolbox and connector catalog

[Design proposal](design-proposal.md)

| Area | Proposed features | Expected result |
| --- | --- | --- |
| Connectivity | DNS, TCP, TLS, driver discovery, login, session identity, timezone and Unicode probes | Stage-specific connection report with latency and safe diagnostics |
| Disposable setup | Start/reset Oracle and a second engine, seed a shared synthetic schema, create scoped accounts | Reproducible fixtures for smoke tests and demos |
| Metadata collection | Schemas, table and column types, constraints, indexes, comments, views, routines, dependencies, storage and statistics | Normalized catalog plus native details and collection coverage |
| Capability checks | Declared roles and grants, effective session privileges, visible catalog, DDL export and routine execution using safe fixtures | Report with separate supported, denied, unverified and unsupported observations |
| DDL and evolution | Export native DDL and routines, compare versions, order dependencies, classify compatibility and generate proposed migrations | Reviewable diff and scripts with scoped coverage |
| Extraction and exchange | Query/table extracts, partition filters, chunked reads, CSV/JSON/Parquet conversion, checksums | Versioned dataset and manifest |
| Profiling and discovery | Nulls, distinct counts, patterns, ranges, candidate keys, skew and drift | Report labeled with sample, filters, method and coverage |
| Quality and contracts | Schema, nullability, uniqueness, relationships, range, freshness and business rules | Machine-readable rule results and bounded exception samples |
| Reconciliation | Row counts, key coverage, canonical hashes, mismatched values and tolerances | Match totals and reviewable mismatch extract |
| Pipeline operations | Watermarks, checkpoints, retry, cancellation, progress, logs and runbooks | Repeatable incremental workflows and observable runs |
| Extended adapters | Files, HTTP APIs, object storage, federated queries, CDC and optional catalog exports | Shared manifests with source-specific semantics |

Oracle is the first proposed adapter. PostgreSQL is a candidate second adapter to validate portable contracts. SQL Server, MySQL and warehouse adapters can follow based on actual use. Each adapter ships with authentication examples, required permissions, a minimal runnable example, a capability matrix and representative fixture results. Document where source semantics differ, including decimal precision, timestamps, identifiers, empty strings and large objects.

## Probe and comparison semantics

Inventory accessible objects with a collector coverage record. An object missing from a restricted snapshot can reflect reduced visibility. Compare coverage before classifying removal. Record each capability probe independently so one denied catalog query leaves other observations intact. Use safe read-only observations by default and disposable fixtures for operations that would mutate a database.

Support metadata-only, sampled, partitioned, approximate and exact profiling modes with explicit budgets. For reconciliation, require key mapping, duplicate-key handling and canonicalization of nulls, timestamps, numeric precision and string comparison before hashing. Report scope and tolerance alongside results.


## Script inventory from the scope discussion

The remaining inventory is organized by implementation area in [data movement and reconciliation](data-movement-and-reconciliation.md), [platform integration](platform-and-integration-catalog.md), [execution and operations](execution-and-platform-operations.md), and [engineering labs](engineering-lab-and-capacity.md).

These names describe candidate standalone utilities. **P0** covers frequently reusable essentials, **P1** covers advanced engineering and operations, and **P2** covers specialized tasks.

### Connectivity and session diagnostics

| Script | Brief description | Priority |
|--------|--------|--------|
| `test_connection` | Minimal database connection and query execution example. | P0 |
| `test_tcp_port` | Verify network-level connectivity to a database endpoint. | P0 |
| `test_dns_resolution` | Diagnose hostname resolution problems. | P0 |
| `test_tls_connection` | Inspect TLS connectivity and certificate validity. | P0 |
| `test_authentication` | Validate database authentication independently of application logic. | P0 |
| `test_odbc_connection` | Test ODBC drivers, DSNs and connection strings. | P0 |
| `test_jdbc_connection` | Minimal JDBC connection and execution test. | P1 |
| `test_connection_pool` | Validate pool sizing, acquisition latency and connection reuse. | P1 |
| `test_connection_timeout` | Check connection, query and socket timeout behavior. | P1 |
| `test_read_write` | Determine read/write capability using an authorized test object. | P0 |
| `test_transaction` | Verify commit, rollback and transaction behavior. | P0 |
| `test_unicode` | Test Unicode and multilingual character handling. | P0 |
| `test_timezone` | Compare client, server, session and database time zones. | P0 |
| `test_database_link` | Check remote database connectivity through federation or database links. | P0 |
| `test_bulk_operations` | Validate bulk read/write capabilities. | P1 |
| `test_large_object` | Verify handling of CLOB, BLOB and other large values. | P1 |
| `test_connection_concurrency` | Measure behavior under simultaneous connections. | P1 |
| `test_connection_recovery` | Verify reconnect behavior after connection interruption. | P1 |
| `inspect_connection_environment` | Collect client, driver, server and session version information. | P0 |
| `diagnose_connection_error` | Classify common network, authentication, driver and database errors. | P1 |

The Oracle adapter can ship a minimal Python connector, SQL session test and ODBC variant alongside a driver requirements file, an example environment file and setup instructions. Repeat that structure only where the engine or driver warrants it.

### Disposable database bootstrap

| Script | Brief description | Priority |
|--------|--------|--------|
| `start_local_database` | Start a database using Docker Compose or another supported local runtime. | P0 |
| `initialize_database` | Create an initial database and schema. | P0 |
| `create_service_account` | Create a minimally privileged application account. | P0 |
| `create_readonly_account` | Provision a metadata and read-only data account. | P0 |
| `create_etl_account` | Provision a scoped account for extraction and loading. | P0 |
| `create_sample_schema` | Create representative fact, dimension and staging tables. | P0 |
| `seed_sample_data` | Populate deterministic sample datasets. | P0 |
| `setup_partitioned_table` | Demonstrate native database partitioning. | P1 |
| `setup_incremental_table` | Create a table with timestamps and incremental loading keys. | P1 |
| `setup_cdc_source` | Configure a disposable database for CDC experiments. | P1 |
| `setup_replication` | Demonstrate database-native replication in a lab. | P2 |
| `setup_connection_pooler` | Deploy a supported database connection pooler. | P2 |
| `setup_federated_connection` | Demonstrate database links, foreign tables or external tables. | P1 |
| `reset_test_environment` | Restore the environment to its initial state. | P0 |
| `backup_test_environment` | Create a reproducible backup of the sample environment. | P1 |
| `restore_test_environment` | Restore and verify a backup. | P1 |

Use the same synthetic banking or e-commerce model across engines. Include fact, dimension and staging tables, repeatable seed data, incremental keys and optional partitions to support comparable joins, change capture and reconciliation exercises.

### Metadata and catalog collection

| Script | Brief description | Priority |
|--------|--------|--------|
| `collect_database_info` | Collect database version, instance, configuration and identity. | P0 |
| `collect_schemas` | List visible databases, catalogs and schemas. | P0 |
| `collect_tables` | Inventory tables, types, owners and object status. | P0 |
| `collect_columns` | Collect column names, types, precision, scale and nullability. | P0 |
| `collect_constraints` | Extract primary, foreign, unique and check constraints. | P0 |
| `collect_indexes` | Extract index definitions, uniqueness and indexed columns. | P0 |
| `collect_views` | Retrieve view definitions and metadata. | P0 |
| `collect_materialized_views` | Extract materialized views and refresh configuration. | P0 |
| `collect_procedures` | Collect stored procedures and their source code. | P0 |
| `collect_functions` | Extract database functions and signatures. | P0 |
| `collect_packages` | Collect Oracle package specifications and bodies. | P0 |
| `collect_triggers` | Extract trigger definitions and enabled status. | P0 |
| `collect_sequences` | Inventory sequences and generation properties. | P1 |
| `collect_synonyms` | Resolve aliases and database synonyms. | P1 |
| `collect_partitions` | Extract partition boundaries, types and partition keys. | P0 |
| `collect_external_tables` | Inventory external table definitions and locations. | P1 |
| `collect_database_links` | Inventory visible remote database connection definitions. | P1 |
| `collect_scheduled_jobs` | Extract database-native scheduling metadata. | P0 |
| `collect_table_statistics` | Collect optimizer statistics and their freshness. | P0 |
| `collect_storage_usage` | Collect object sizes, allocated storage and growth indicators. | P0 |
| `collect_table_comments` | Extract table and column descriptions. | P0 |
| `collect_object_dependencies` | Retrieve database-native dependency relationships. | P0 |
| `collect_custom_types` | Inventory custom and user-defined data types. | P1 |
| `collect_extensions` | Inventory installed database extensions or optional features. | P1 |
| `collect_replication_metadata` | Collect available replication and CDC configuration. | P1 |
| `collect_policies` | Extract visible row-level security and masking policies. | P1 |
| `collect_data_classification` | Retrieve existing classification and sensitivity tags. | P1 |
| `collect_unused_objects` | Identify potentially unused objects from available telemetry. | P2 |
| `snapshot_catalog` | Save a complete point-in-time metadata snapshot. | P0 |
| `diff_catalog` | Detect metadata changes between catalog snapshots. | P0 |
| `search_catalog` | Search tables, columns, comments and source definitions. | P0 |
| `export_catalog` | Export collected metadata into JSON, Parquet, CSV or DuckDB. | P0 |
| `normalize_catalog` | Convert vendor-specific metadata to a common representation. | P0 |

The output flow is native catalog queries → normalized metadata with vendor attributes preserved → portable DuckDB, Parquet or JSON snapshots. Treat OpenMetadata, DataHub and Purview as downstream integrations.

### Account capability preflight

| Script | Brief description | Priority |
|--------|--------|--------|
| `check_current_identity` | Identify current login, effective user and active schema. | P0 |
| `check_granted_roles` | List roles assigned to the account. | P0 |
| `check_effective_privileges` | Inspect permissions inherited through active roles where supported. | P0 |
| `check_schema_access` | Determine visible and accessible schemas. | P0 |
| `check_table_access` | Check access to a supplied list of tables. | P0 |
| `check_column_access` | Detect column-specific permission restrictions. | P1 |
| `check_object_privileges` | Inspect SELECT, INSERT, UPDATE, DELETE and other object grants. | P0 |
| `check_system_privileges` | Inspect database-level privileges. | P0 |
| `check_ddl_capabilities` | Determine whether objects can be created or altered. | P0 |
| `check_execute_permission` | Validate procedure, function and package execution rights. | P0 |
| `check_metadata_access` | Identify accessible system catalog views. | P0 |
| `check_source_access` | Check whether stored object source definitions are readable. | P0 |
| `check_ddl_export_access` | Check access to native metadata and DDL extraction functions. | P0 |
| `check_crypto_access` | Verify access to supported database cryptographic functions. | P1 |
| `check_scheduler_access` | Check database scheduling permissions. | P1 |
| `check_external_storage_access` | Check privileges for external tables and storage integrations. | P1 |
| `check_cdc_permissions` | Identify missing permissions required for change capture. | P1 |
| `check_monitoring_permissions` | Determine whether diagnostic and performance views are accessible. | P0 |
| `check_quota` | Inspect account storage limits and resource restrictions. | P1 |
| `generate_missing_grants` | Produce proposed grant statements without executing them. | P0 |
| `compare_user_permissions` | Compare privilege inventories between authorized accounts. | P1 |
| `generate_capability_report` | Summarize all supported, denied and unverified capabilities. | P0 |

Record the context of each observation. A role may allow a statement in an interactive session while the same grant is unavailable to a definer-rights procedure. Report denied and unverified capabilities separately and present any proposed grants for review.

### DDL, schema evolution and migration proposals

| Script | Brief description | Priority |
|--------|--------|--------|
| `export_table_ddl` | Export native CREATE TABLE definitions. | P0 |
| `export_schema_ddl` | Export supported objects for an entire schema. | P0 |
| `export_object_source` | Export packages, functions, procedures and views into individual files. | P0 |
| `export_grants` | Export object and schema permission definitions. | P0 |
| `export_indexes` | Generate index recreation scripts. | P0 |
| `export_constraints` | Generate constraint recreation scripts. | P0 |
| `export_partition_ddl` | Generate partitioning definitions. | P1 |
| `compare_table_schema` | Compare two table structures. | P0 |
| `compare_schema_objects` | Compare schemas across databases or environments. | P0 |
| `compare_object_source` | Detect stored procedure, package and view definition differences. | P0 |
| `generate_create_table` | Generate table DDL from metadata or an Arrow schema. | P0 |
| `generate_alter_table` | Generate proposed ALTER statements from schema differences. | P1 |
| `generate_staging_table` | Generate staging tables from a source definition. | P0 |
| `generate_history_table` | Generate historical storage tables. | P0 |
| `generate_audit_columns` | Add standard lineage and load audit column definitions. | P1 |
| `generate_partition_script` | Generate daily or monthly partition maintenance scripts. | P0 |
| `generate_ddl_dependency_order` | Determine dependency-aware object creation order. | P1 |
| `validate_schema_contract` | Check actual structures against an expected schema. | P0 |
| `classify_schema_change` | Classify changes as compatible, incompatible or potentially destructive. | P1 |
| `track_schema_version` | Store and compare intentional schema versions. | P1 |
| `validate_migration_script` | Detect potentially unsafe changes before execution. | P1 |
| `check_invalid_objects` | Identify invalid database objects. | P0 |
| `generate_rollback_ddl` | Generate rollback plans where reversal is possible. | P2 |

```text
collect metadata
    → export source and DDL
    → normalize metadata
    → compare with previous snapshot
    → generate migration proposal
    → validate changes
```

### Profiling and discovery

| Script | Brief description | Priority |
|--------|--------|--------|
| `profile_table` | Generate a general statistical profile of a table. | P0 |
| `profile_column` | Calculate column-level statistics. | P0 |
| `count_rows` | Calculate exact or estimated row counts. | P0 |
| `count_nulls` | Calculate null counts and percentages. | P0 |
| `count_distinct` | Calculate exact or approximate distinct counts. | P0 |
| `detect_duplicates` | Identify duplicated values or composite keys. | P0 |
| `detect_candidate_keys` | Identify possible primary and unique keys. | P1 |
| `detect_candidate_foreign_keys` | Identify potential relationships between tables. | P1 |
| `profile_distribution` | Generate value frequency distributions. | P0 |
| `profile_numeric` | Calculate min, max, mean, percentiles and other statistics. | P0 |
| `profile_datetime` | Analyze date ranges, gaps and unusual dates. | P0 |
| `profile_string` | Analyze string lengths, whitespace and empty values. | P0 |
| `profile_patterns` | Detect recurring formats such as account or transaction identifiers. | P1 |
| `profile_cardinality` | Identify high and low cardinality columns. | P0 |
| `profile_partition` | Calculate statistics per partition. | P0 |
| `profile_json` | Discover nested JSON structures and key distributions. | P1 |
| `infer_data_types` | Infer logical types from raw strings or files. | P0 |
| `detect_constant_columns` | Identify columns containing only one value. | P1 |
| `detect_empty_columns` | Identify columns without meaningful data. | P1 |
| `detect_outliers` | Identify statistical anomalies for investigation. | P1 |
| `detect_data_skew` | Identify uneven key or partition distributions. | P1 |
| `detect_correlated_columns` | Find potentially redundant or correlated attributes. | P2 |
| `detect_data_drift` | Compare distributions between periods. | P1 |
| `sample_dataset` | Extract deterministic or random samples. | P0 |
| `estimate_row_width` | Estimate average record size for capacity calculations. | P1 |
| `generate_profile_report` | Export a standardized dataset profiling report. | P0 |

| Mode | Behavior |
|--------|--------|
| Metadata only | Read existing database statistics. |
| Sampled | Profile a limited representative sample. |
| Partitioned | Profile selected date ranges or partitions. |
| Approximate | Use database-native approximate aggregations. |
| Exact | Perform full calculations with explicit authorization. |

### Quality rules and dataset contracts

| Script | Brief description | Priority |
| --- | --- | --- |
| `validate_not_null` | Enforce required field completeness. | P0 |
| `validate_uniqueness` | Check uniqueness of single or composite keys. | P0 |
| `validate_primary_key` | Validate primary key uniqueness and non-nullability. | P0 |
| `validate_foreign_key` | Identify orphan records. | P0 |
| `validate_data_type` | Check expected data types and convertibility. | P0 |
| `validate_string_length` | Enforce minimum and maximum lengths. | P0 |
| `validate_numeric_range` | Validate permitted numeric ranges. | P0 |
| `validate_allowed_values` | Check values against an approved domain. | P0 |
| `validate_regex` | Validate structured string patterns. | P0 |
| `validate_date_range` | Detect impossible or unexpected dates. | P0 |
| `validate_date_sequence` | Detect missing dates or sequence gaps. | P0 |
| `validate_business_rule` | Execute configurable cross-column business checks. | P0 |
| `validate_cross_table_rule` | Validate business relationships across datasets. | P1 |
| `validate_row_count` | Detect unexpected record volume changes. | P0 |
| `validate_data_freshness` | Check whether a dataset was updated within its SLA. | P0 |
| `validate_partition_completeness` | Verify required partitions exist and are populated. | P0 |
| `validate_schema_compatibility` | Detect incompatible source schema changes. | P0 |
| `validate_file_integrity` | Detect unreadable, corrupt or incomplete files. | P0 |
| `validate_aggregation` | Validate expected business-level totals. | P0 |
| `validate_distribution_drift` | Detect significant changes in distributions. | P1 |
| `validate_data_contract` | Execute a complete declarative dataset contract. | P1 |
| `generate_rejected_records` | Isolate records failing validation. | P0 |
| `generate_quality_report` | Summarize test results, failures and coverage. | P0 |
| `track_quality_history` | Track recurring quality failures and historical metrics. | P1 |
