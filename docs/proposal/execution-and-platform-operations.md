# Execution, operations and governance

[Design proposal](design-proposal.md)

**Source material:** [Page 1](Pages/Page%201.md), [Page 2](Pages/Page%202.md)

Keep operational commands usable on their own while sharing execution history, diagnostics and artifact references.

## Database performance and diagnosis

Use query plans, session activity, blocking, partition pruning, statistics and storage evidence to explain slow or failing work.

| Script | Brief description | Priority |
| --- | --- | --- |
| `explain_query` | Retrieve an estimated query execution plan. | P0 |
| `explain_analyze_query` | Retrieve actual execution statistics where supported and authorized. | P1 |
| `compare_execution_plans` | Detect plan changes between executions or environments. | P1 |
| `inspect_active_sessions` | Collect visible active database sessions. | P0 |
| `inspect_running_queries` | Identify currently executing SQL statements. | P0 |
| `inspect_long_running_queries` | Identify statements exceeding a duration threshold. | P0 |
| `inspect_blocking_sessions` | Identify blocked and blocking transactions. | P0 |
| `inspect_locks` | Collect database lock information. | P0 |
| `inspect_wait_events` | Identify database wait conditions. | P1 |
| `inspect_top_queries` | Identify expensive statements using available telemetry. | P1 |
| `inspect_connection_usage` | Measure active and idle connections. | P0 |
| `inspect_index_usage` | Examine available index usage statistics. | P1 |
| `inspect_partition_pruning` | Check whether a query benefits from partition elimination. | P1 |
| `inspect_stale_statistics` | Identify potentially outdated optimizer statistics. | P0 |
| `inspect_table_bloat` | Estimate excess storage or fragmentation where supported. | P1 |
| `inspect_temp_usage` | Identify temporary storage consumption. | P1 |
| `inspect_memory_usage` | Inspect database memory indicators. | P1 |
| `inspect_io_usage` | Collect available storage I/O metrics. | P1 |
| `inspect_log_usage` | Inspect transaction, redo or WAL generation indicators. | P1 |
| `benchmark_query` | Execute a controlled query benchmark. | P0 |
| `benchmark_fetch_size` | Compare client fetch sizes. | P0 |
| `benchmark_insert_batch` | Compare bulk insert batch sizes. | P0 |
| `benchmark_parallelism` | Measure throughput at different concurrency levels. | P1 |
| `benchmark_connection_pool` | Measure connection acquisition and execution throughput. | P1 |
| `generate_statistics_script` | Generate proposed statistics refresh commands. | P0 |
| `generate_performance_report` | Summarize bottlenecks and diagnostic evidence. | P1 |

## Monitoring and scheduling

Observe freshness, run duration, throughput and failures at the dataset and job levels. Keep local scheduling optional and expose the same commands to an established orchestrator.

| Script | Brief description | Priority |
| --- | --- | --- |
| `check_pipeline_health` | Summarize pipeline execution status. | P0 |
| `check_dataset_freshness` | Check the latest successfully published data version. | P0 |
| `check_ingestion_delay` | Measure source-to-ingestion delay. | P0 |
| `check_processing_delay` | Measure ingestion-to-publication delay. | P1 |
| `check_missing_loads` | Identify missing scheduled executions. | P0 |
| `check_duplicate_loads` | Identify overlapping or repeated executions. | P0 |
| `check_stuck_jobs` | Detect jobs exceeding expected durations. | P0 |
| `check_disk_space` | Check storage capacity and thresholds. | P0 |
| `check_process_health` | Verify process availability and resource use. | P0 |
| `check_service_endpoint` | Call health and readiness endpoints. | P0 |
| `check_certificate_expiry` | Identify certificates nearing expiration. | P1 |
| `parse_structured_logs` | Extract useful events from structured logs. | P0 |
| `aggregate_error_logs` | Group recurring errors by normalized signatures. | P0 |
| `correlate_job_logs` | Trace related events using correlation or job IDs. | P1 |
| `emit_prometheus_metrics` | Demonstrate standard metric exposure. | P1 |
| `emit_opentelemetry_trace` | Demonstrate distributed tracing instrumentation. | P1 |
| `calculate_sla_compliance` | Calculate pipeline completion compliance. | P0 |
| `calculate_failure_rate` | Calculate historical pipeline failure rates. | P0 |
| `calculate_runtime_percentiles` | Calculate p50, p95 and p99 execution durations. | P1 |
| `send_alert` | Deliver operational notifications to configured channels. | P1 |
| `generate_daily_health_report` | Consolidate pipeline and environment health indicators. | P1 |

| Script | Brief description | Priority |
| --- | --- | --- |
| `validate_cron` | Validate cron schedule syntax. | P0 |
| `calculate_next_run` | Calculate upcoming execution times. | P0 |
| `generate_backfill_dates` | Generate dates or intervals for historical reprocessing. | P0 |
| `generate_business_calendar` | Generate business days from supplied holiday rules. | P0 |
| `run_date_range` | Execute a job over a controlled date range. | P0 |
| `run_dependency_graph` | Execute jobs in dependency order. | P1 |
| `run_parallel_tasks` | Execute independent tasks with bounded concurrency. | P0 |
| `test_distributed_lock` | Demonstrate safe distributed job exclusion. | P1 |
| `test_idempotency` | Verify repeated execution does not corrupt results. | P0 |
| `test_job_retry` | Verify failure and retry behavior. | P0 |
| `manage_job_checkpoint` | Persist intermediate job progress. | P1 |
| `manage_job_heartbeat` | Record active job progress and liveness. | P1 |
| `recover_stale_jobs` | Demonstrate recovery from abandoned executions. | P1 |
| `generate_airflow_dag` | Generate a minimal Airflow pipeline example. | P1 |
| `generate_dagster_asset` | Generate a minimal asset-oriented pipeline. | P2 |
| `generate_prefect_flow` | Generate a minimal Prefect workflow. | P2 |
| `generate_dbt_project` | Generate a minimal transformation project. | P1 |
| `validate_pipeline_config` | Validate declarative pipeline configuration. | P0 |
| `simulate_pipeline_schedule` | Simulate dependency completion, concurrency and scheduling. | P2 |

| Utility | Description |
| --- | --- |
| `task_register` | Register an executable script or workflow. |
| `task_run` | Execute a registered task. |
| `task_run_batch` | Execute multiple tasks. |
| `task_status` | Inspect current execution status. |
| `task_history` | Display previous executions. |
| `task_logs` | Retrieve execution logs. |
| `task_retry` | Retry a failed execution. |
| `task_replay` | Reproduce an earlier execution using saved parameters. |
| `task_cancel` | Request cancellation. |
| `task_timeout` | Enforce execution time limits. |
| `task_lock` | Prevent conflicting simultaneous executions. |
| `task_dependency` | Define simple task dependencies. |
| `task_capture_metrics` | Record execution duration and resource usage. |
| `task_capture_artifacts` | Register generated outputs. |
| `task_dry_run` | Display the planned operations without executing them. |
| `task_generate_report` | Generate an execution summary. |

| Utility | Description |
| --- | --- |
| `schedule_create` | Register a recurring local task. |
| `schedule_list` | Display registered schedules. |
| `schedule_pause` | Pause a schedule. |
| `schedule_resume` | Resume a schedule. |
| `schedule_next_run` | Calculate the next execution. |
| `schedule_trigger` | Trigger an immediate execution. |
| `schedule_backfill` | Generate missed execution intervals. |
| `schedule_history` | Inspect previous scheduled runs. |
| `schedule_export_cron` | Generate Linux cron configuration. |
| `schedule_export_windows` | Generate Windows Task Scheduler configuration. |
| `schedule_detect_overlap` | Identify potentially conflicting schedules. |

| Utility | Description |
| --- | --- |
| `notify_email` | Send email through a registered SMTP connection. |
| `notify_teams` | Deliver a Teams notification through an approved integration. |
| `notify_slack` | Deliver Slack notifications. |
| `notify_webhook` | Send generic webhook notifications. |
| `notify_desktop` | Generate local desktop notifications. |
| `notify_template` | Render reusable notification templates. |
| `notify_attach_artifact` | Attach an authorized generated artifact. |
| `notify_test` | Test notification connectivity. |
| `notify_rate_limit` | Prevent repeated notifications from overwhelming recipients. |
| `notify_digest` | Aggregate multiple events into a summary. |
| `notify_on_failure` | Send notifications for failed tasks. |
| `notify_on_completion` | Send completion notifications with execution metrics. |

## Run lifecycle

Proposed state model. A submitted run becomes queued, running, then succeeded, partial, failed or cancelled. A retry creates a linked attempt with its own logs. Capture timeout, progress, heartbeat and cancellation as distinct events, with an artifact listing independent of terminal status. Key scheduled runs by job and scheduled time to avoid duplicates.

## Governance and environment diagnostics

Distinguish read-only inspection from operations with side effects. Capture scope, authorization context and output classification in the result. Keep optional notifications configurable and pass only approved metadata to their destinations.

| Script | Brief description | Priority |
| --- | --- | --- |
| `inventory_users_roles` | Collect visible account and role inventories. | P0 |
| `inventory_grants` | Collect visible privilege assignments. | P0 |
| `audit_excessive_permissions` | Flag privileges exceeding a supplied access policy. | P1 |
| `audit_public_grants` | Identify permissions granted to public roles. | P1 |
| `audit_service_accounts` | Review authorized service account configuration. | P1 |
| `audit_inactive_accounts` | Identify potentially inactive accounts from available evidence. | P2 |
| `detect_sensitive_columns` | Identify potentially sensitive fields from names and metadata. | P0 |
| `classify_data_samples` | Classify approved samples using configurable detection rules. | P1 |
| `detect_secrets_in_config` | Detect accidentally embedded credentials in local configurations. | P0 |
| `mask_sensitive_data` | Apply configurable partial or full masking. | P0 |
| `tokenize_identifiers` | Demonstrate consistent tokenization of identifiers. | P1 |
| `hash_sensitive_fields` | Apply keyed or unkeyed hashing appropriate to the use case. | P1 |
| `generate_synthetic_data` | Generate realistic but artificial development data. | P0 |
| `encrypt_file` | Demonstrate authenticated encryption using established libraries. | P1 |
| `decrypt_file` | Verify and decrypt an authorized encrypted file. | P1 |
| `sign_manifest` | Generate authenticated dataset manifest signatures. | P1 |
| `verify_manifest_signature` | Validate authenticity and integrity. | P1 |
| `check_transport_encryption` | Inspect transport encryption configuration. | P0 |
| `check_storage_encryption` | Inspect available storage encryption metadata. | P1 |
| `check_row_level_security` | Validate row filtering using authorized test identities. | P1 |
| `check_column_masking` | Verify expected masking behavior. | P1 |
| `check_retention_policy` | Compare retention configuration with an expected policy. | P1 |
| `generate_access_matrix` | Produce a user-role-object permission matrix. | P0 |
| `generate_governance_report` | Summarize ownership, classification, access and policy findings. | P1 |

| Script | Brief description | Priority |
| --- | --- | --- |
| `inspect_system_resources` | Collect CPU, RAM, storage and OS information. | P0 |
| `inspect_container_resources` | Inspect container resource limits and utilization. | P0 |
| `inspect_python_installations` | Discover available Python interpreters. | P0 |
| `inspect_database_drivers` | Discover installed database drivers and versions. | P0 |
| `inspect_runtime_dependencies` | Validate required libraries and native dependencies. | P0 |
| `inspect_environment_variables` | Check required configuration without exposing secrets. | P0 |
| `check_file_permissions` | Diagnose file and directory access. | P0 |
| `check_disk_write` | Verify write capability in an authorized test directory. | P0 |
| `check_network_routes` | Inspect routes relevant to data connectivity. | P0 |
| `check_proxy_configuration` | Diagnose configured HTTP and network proxies. | P1 |
| `check_mount_points` | Inspect storage mounts and filesystem properties. | P0 |
| `check_container_network` | Diagnose inter-container connectivity. | P1 |
| `check_system_clock` | Check system time consistency and synchronization. | P0 |
| `benchmark_disk_io` | Measure controlled sequential and random I/O performance. | P1 |
| `benchmark_network_io` | Measure authorized network throughput. | P1 |
| `bootstrap_python_environment` | Create a minimal reproducible Python environment. | P0 |
| `build_offline_dependencies` | Prepare dependency packages for restricted networks. | P0 |
| `generate_dockerfile` | Generate minimal utility container definitions. | P1 |
| `generate_compose_environment` | Generate local multi-service test environments. | P1 |
| `generate_kubernetes_job` | Generate minimal Kubernetes batch-job manifests. | P1 |
| `generate_environment_report` | Produce a sanitized environment diagnostic report. | P0 |

| Utility | Description |
| --- | --- |
| `network_dns_lookup` | Resolve hostnames. |
| `network_test_port` | Test a specific authorized TCP endpoint. |
| `network_trace_route` | Inspect the route to an endpoint. |
| `network_inspect_routes` | Display local routing configuration. |
| `network_inspect_interfaces` | Inspect available network adapters. |
| `network_check_proxy` | Inspect configured proxy behavior. |
| `network_test_tls` | Diagnose TLS negotiation and certificates. |
| `network_inspect_certificate` | Display certificate chain and expiration. |
| `network_test_http` | Diagnose HTTP status and timing. |
| `network_test_ssh` | Validate SSH authentication and connectivity. |
| `network_open_ssh_tunnel` | Establish an authorized configured tunnel. |
| `network_test_sftp` | Diagnose remote file transfer connectivity. |
| `network_measure_latency` | Measure connectivity latency. |
| `network_measure_throughput` | Measure authorized transfer throughput. |
| `network_list_listeners` | Identify local listening ports. |
| `network_generate_report` | Generate sanitized network diagnostics. |

| Utility | Description |
| --- | --- |
| `env_find_python` | Discover installed Python versions. |
| `env_find_java` | Discover JVM installations. |
| `env_find_odbc` | Identify installed ODBC drivers. |
| `env_find_native_libraries` | Locate required native dependencies. |
| `env_inspect_packages` | Inventory installed Python packages. |
| `env_compare` | Compare two runtime environments. |
| `env_create_venv` | Create a reproducible virtual environment. |
| `env_build_wheelhouse` | Prepare offline Python dependencies. |
| `env_install_offline` | Install from an approved local wheel repository. |
| `env_export_requirements` | Export dependencies. |
| `env_validate_requirements` | Verify installed dependency compatibility. |
| `env_check_permissions` | Inspect execution and filesystem permissions. |
| `env_test_write` | Test an authorized output location. |
| `env_check_memory` | Inspect memory availability. |
| `env_check_disk` | Inspect available disk capacity. |
| `env_inspect_process` | Inspect process resource usage. |
| `env_inspect_service` | Inspect registered local services. |
| `env_inspect_container` | Inspect container configuration. |
| `env_generate_diagnostics` | Package sanitized environment information. |

## Git, scaffolding and documentation

Generate artifacts such as data dictionaries, migration templates and project skeletons from structured inputs. Keep generated documents linked to source snapshots or template versions.

| Script | Brief description | Priority |
| --- | --- | --- |
| `generate_data_dictionary` | Generate human-readable table and column documentation. | P0 |
| `generate_schema_documentation` | Document database objects and relationships. | P0 |
| `generate_erd` | Generate entity relationship diagrams from known constraints. | P0 |
| `generate_lineage_documentation` | Document upstream and downstream dependencies. | P1 |
| `generate_pipeline_documentation` | Document pipeline inputs, outputs, schedules and dependencies. | P1 |
| `generate_source_target_mapping` | Generate a mapping template from source and destination schemas. | P0 |
| `generate_sql_documentation` | Extract available metadata and descriptions from SQL assets. | P1 |
| `generate_change_report` | Summarize differences between metadata snapshots. | P0 |
| `generate_permission_documentation` | Document database access requirements. | P0 |
| `generate_connection_readme` | Generate sanitized connection instructions. | P0 |
| `generate_test_evidence` | Package test results into a shareable report. | P1 |
| `generate_operational_runbook` | Generate a runbook skeleton from known job configuration. | P1 |
| `generate_incident_summary` | Consolidate execution and error evidence. | P1 |
| `generate_asset_inventory` | Produce a searchable inventory of technical assets. | P0 |
| `generate_architecture_inventory` | Summarize systems, databases, integrations and dependencies. | P1 |
| `export_metadata_to_catalog` | Export metadata to supported external catalog systems. | P2 |

| Utility | Description |
| --- | --- |
| `git_check_identity` | Inspect repository-specific Git identity. |
| `git_config_identity` | Configure a repository's Git identity. |
| `git_compare_branches` | Compare commits and changes. |
| `git_create_bundle` | Create a portable repository bundle. |
| `git_verify_bundle` | Validate a bundle before import. |
| `git_import_bundle` | Import commits without direct network access. |
| `git_detect_divergence` | Identify branch divergence. |
| `git_generate_changelog` | Generate summaries of changes. |
| `git_export_source` | Export a clean source snapshot. |
| `git_find_large_files` | Identify excessive repository file sizes. |
| `git_find_secrets` | Scan local repository content for accidental secrets. |
| `git_generate_release_manifest` | Record source revision and build information. |
| `git_inventory_repositories` | Inventory local engineering repositories. |

| Utility | Description |
| --- | --- |
| `generate_python_project` | Scaffold a minimal Python project. |
| `generate_etl_project` | Scaffold an ingestion or transformation project. |
| `generate_fastapi_service` | Generate a minimal API service. |
| `generate_database_adapter` | Scaffold a toolbox database adapter. |
| `generate_api_adapter` | Scaffold a new API source adapter. |
| `generate_cli_command` | Generate a standard CLI utility structure. |
| `generate_sql_template` | Generate parameterized SQL templates. |
| `generate_pydantic_model` | Generate models from a known schema. |
| `generate_arrow_schema` | Generate Arrow definitions from metadata. |
| `generate_dataclass` | Generate Python data structures. |
| `generate_dockerfile` | Generate minimal container build configurations. |
| `generate_compose` | Generate a local service environment. |
| `generate_ci_pipeline` | Generate basic CI configurations. |
| `generate_unit_tests` | Scaffold test cases. |
| `generate_readme` | Generate standardized project documentation. |
| `generate_env_example` | Generate configuration templates without secrets. |
| `generate_config_schema` | Generate configuration validation definitions. |
