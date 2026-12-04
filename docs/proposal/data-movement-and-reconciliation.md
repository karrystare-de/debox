# Data movement, reconciliation and migration

[Design proposal](design-proposal.md)

**Source material:** [Page 1](Pages/Page%201.md), [Page 2](Pages/Page%202.md)

Plan extraction, incremental ingestion, source-to-target validation and migration as composable workflows. These names and priorities describe candidate utilities from the scope discussion.

## Data comparison and reconciliation

Start with counts, schema and key coverage, then compare values and aggregates by partition or business group. For financial data, include branch, currency and product groupings and preserve exact decimal semantics.

| Script | Brief description | Priority |
| --- | --- | --- |
| `compare_row_count` | Compare record counts between datasets. | P0 |
| `compare_column_count` | Compare column counts and availability. | P0 |
| `compare_schema` | Compare logical data types and structures. | P0 |
| `compare_primary_keys` | Identify keys missing from either dataset. | P0 |
| `compare_rows` | Compare matching records column by column. | P0 |
| `compare_aggregates` | Compare sums, counts, minimums and maximums. | P0 |
| `compare_by_partition` | Reconcile datasets by date or partition. | P0 |
| `compare_by_group` | Reconcile business groups such as branch, currency or product. | P0 |
| `compare_hashes` | Compare canonical row hashes. | P1 |
| `compare_checksum` | Compare partition-level or dataset-level fingerprints. | P1 |
| `compare_duplicates` | Compare duplicate frequencies and multiplicities. | P0 |
| `compare_null_distribution` | Detect differences in missing values. | P0 |
| `compare_numeric_tolerance` | Compare numeric values using configurable tolerance. | P0 |
| `compare_datetime_tolerance` | Compare timestamps with precision and time-zone normalization. | P1 |
| `compare_files` | Compare CSV, Excel, Parquet or other structured files. | P0 |
| `compare_query_results` | Compare outputs from two SQL queries. | P0 |
| `compare_source_target_mapping` | Validate mappings between different source and target data models. | P0 |
| `reconcile_financial_balance` | Compare balances and financial totals at multiple aggregation levels. | P0 |
| `reconcile_incremental_load` | Verify inserted, updated and deleted records in incremental jobs. | P1 |
| `generate_difference_dataset` | Export detailed mismatched records. | P0 |
| `generate_reconciliation_report` | Produce a summary and drill-down reconciliation report. | P0 |

## Extract, transform and load

Share streaming adapters across snapshot, export and load workflows. Persist a manifest for each completed extract and use staging tables plus target reconciliation for loads.

| Script | Brief description | Priority |
| --- | --- | --- |
| `extract_query` | Execute a SQL query and stream its results. | P0 |
| `extract_table` | Extract a table with configurable columns and filters. | P0 |
| `extract_schema` | Extract multiple tables from a schema. | P1 |
| `extract_chunked` | Extract large datasets in bounded batches. | P0 |
| `extract_parallel` | Extract independent data ranges concurrently. | P1 |
| `extract_by_partition` | Extract selected database partitions. | P0 |
| `extract_to_arrow` | Convert database results into Arrow batches. | P0 |
| `extract_to_parquet` | Stream database results directly into Parquet. | P0 |
| `extract_to_csv` | Export data to CSV. | P0 |
| `extract_to_excel` | Export manageable datasets into Excel. | P0 |
| `load_append` | Append records to an existing table. | P0 |
| `load_replace` | Replace a table's contents in a controlled manner. | P0 |
| `load_upsert` | Insert or update records using supported native mechanisms. | P0 |
| `load_bulk` | Use database-native bulk loading mechanisms. | P0 |
| `load_from_parquet` | Load Parquet data into a database. | P0 |
| `load_from_csv` | Load CSV data with explicit type handling. | P0 |
| `load_from_arrow` | Load Arrow batches using supported drivers. | P1 |
| `load_with_staging` | Stage, validate and publish a dataset. | P0 |
| `load_partition_swap` | Demonstrate atomic or controlled partition replacement. | P1 |
| `load_scd_type1` | Implement dimension overwrite semantics. | P0 |
| `load_scd_type2` | Implement historical dimension versioning. | P0 |
| `load_snapshot` | Store point-in-time snapshots. | P0 |
| `transform_data_types` | Convert data between incompatible type systems. | P0 |
| `transform_deduplicate` | Deduplicate records using explicit ordering rules. | P0 |
| `transform_flatten_json` | Convert nested structures into relational datasets. | P0 |
| `transform_pivot_unpivot` | Reshape data between wide and long representations. | P1 |
| `transform_mask_columns` | Apply configured masking to sensitive fields. | P1 |
| `transform_currency_precision` | Normalize fixed-point financial values. | P1 |
| `resume_failed_load` | Resume a failed extraction or load from a durable checkpoint. | P1 |
| `generate_load_manifest` | Record dataset version, schema, row count and integrity metadata. | P0 |

## CDC and incremental loading

Proposed checkpoint contract. Store the source, extraction definition revision, partition and last committed cursor. Commit the next cursor only after the output is durable. For equal watermarks include a stable tie-breaker, and use idempotent writes or a deduplication window when replay is possible.

| Script | Brief description | Priority |
| --- | --- | --- |
| `extract_by_watermark` | Extract changes using a timestamp or sequence watermark. | P0 |
| `extract_by_composite_watermark` | Handle records sharing the same timestamp. | P0 |
| `extract_with_overlap` | Re-read a small overlapping range to accommodate late-arriving changes. | P0 |
| `extract_changed_keys` | Collect changed primary keys for downstream refresh. | P1 |
| `extract_snapshot_diff` | Detect changes by comparing consecutive snapshots. | P1 |
| `consume_cdc_events` | Consume database change events. | P1 |
| `decode_cdc_events` | Normalize insert, update and delete messages. | P1 |
| `apply_cdc_changes` | Apply captured changes to a destination. | P1 |
| `apply_delete_events` | Propagate hard and soft deletes. | P1 |
| `manage_checkpoint` | Read, persist and advance durable processing checkpoints. | P0 |
| `check_cdc_lag` | Monitor source-to-target replication delay. | P1 |
| `detect_missing_events` | Detect sequence or offset gaps where the source supports it. | P1 |
| `detect_duplicate_events` | Identify repeated CDC deliveries. | P1 |
| `handle_out_of_order_events` | Demonstrate ordering and version-based conflict handling. | P1 |
| `bootstrap_cdc_snapshot` | Coordinate an initial snapshot with incremental capture. | P1 |
| `replay_change_events` | Safely replay a selected change range. | P1 |
| `validate_cdc_consistency` | Compare source and target state at a consistent boundary. | P1 |
| `simulate_cdc_workload` | Generate inserts, updates and deletes for testing. | P1 |

## Lineage and impact analysis

Preserve evidence for each edge, such as a native dependency, verified query reference or inferred source-to-target mapping. Distinguish column lineage from object and dataset lineage.

| Script | Brief description | Priority |
| --- | --- | --- |
| `extract_sql_table_references` | Identify source and destination tables in SQL. | P0 |
| `extract_sql_column_references` | Identify referenced columns using dialect-aware parsing. | P1 |
| `extract_table_lineage` | Construct table-level lineage relationships. | P0 |
| `extract_column_lineage` | Derive supported column-level transformations. | P1 |
| `extract_procedure_dependencies` | Analyze stored procedure dependencies. | P0 |
| `extract_package_dependencies` | Analyze package-level object relationships. | P0 |
| `extract_view_lineage` | Resolve dependencies within view definitions. | P0 |
| `extract_job_lineage` | Collect source and target relationships from pipeline definitions. | P1 |
| `extract_report_dependencies` | Map reports to underlying datasets and tables. | P1 |
| `build_dependency_graph` | Combine collected dependencies into a graph. | P0 |
| `find_upstream_objects` | Identify all relevant upstream dependencies. | P0 |
| `find_downstream_objects` | Identify downstream consumers. | P0 |
| `detect_dependency_cycles` | Find circular dependencies. | P0 |
| `detect_broken_dependencies` | Identify missing or invalid referenced objects. | P0 |
| `calculate_execution_order` | Produce a valid dependency-aware execution sequence. | P0 |
| `calculate_critical_path` | Identify dependency chains controlling completion time. | P1 |
| `calculate_dependency_centrality` | Identify highly shared and influential upstream datasets. | P1 |
| `suggest_execution_groups` | Group independent jobs while prioritizing shared upstream dependencies. | P1 |
| `analyze_change_impact` | Estimate affected objects when a table or column changes. | P1 |
| `detect_orphan_datasets` | Identify datasets without known downstream consumers. | P2 |
| `export_lineage_graph` | Export graph data or a visual representation. | P1 |
| `export_openlineage_events` | Generate standard-compatible lineage event records. | P1 |

## Migration and cutover

Sequence work from source inventory and target capability checks through mapping, incompatible object review, migration batches and catch-up. Produce reconciliation, cutover and rollback evidence. Proposed cutover gate. Require an explicit snapshot boundary and reconciliation coverage for agreed business totals, keys and unresolved exceptions.

| Script | Brief description | Priority |
| --- | --- | --- |
| `inventory_migration_scope` | Identify objects and datasets within migration scope. | P0 |
| `map_data_types` | Map source types to target types and flag incompatible conversions. | P0 |
| `map_schema_names` | Apply explicit source-to-target naming conventions. | P0 |
| `validate_column_mapping` | Validate completeness of source-to-target mappings. | P0 |
| `generate_target_ddl` | Generate target schema definitions. | P0 |
| `translate_sql_dialect` | Translate supported SQL expressions between dialects. | P1 |
| `detect_unsupported_sql` | Identify expressions requiring manual conversion. | P1 |
| `detect_precision_loss` | Identify potentially lossy type conversions. | P0 |
| `detect_identifier_conflicts` | Detect reserved words, naming collisions and case-sensitivity issues. | P1 |
| `estimate_migration_volume` | Calculate migration row counts and byte volumes. | P0 |
| `estimate_migration_duration` | Estimate migration time from measured throughput. | P1 |
| `generate_migration_batches` | Split migration scope into executable batches. | P0 |
| `generate_migration_order` | Sort migration objects according to dependencies. | P1 |
| `execute_table_migration` | Transfer a table using explicit mappings. | P1 |
| `execute_incremental_migration` | Transfer changes during a migration window. | P1 |
| `validate_migration` | Compare source and target datasets and metadata. | P0 |
| `generate_cutover_checklist` | Generate a structured migration readiness checklist. | P1 |
| `generate_rollback_plan` | Produce rollback requirements and decision points. | P1 |
| `generate_migration_assessment` | Summarize compatibility, risks, effort and exceptions. | P1 |
