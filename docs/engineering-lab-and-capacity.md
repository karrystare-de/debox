# Engineering laboratory and capacity planning

[Design proposal](design-proposal.md)

**Source material:** [Page 1](Pages/Page%201.md), [Page 2](Pages/Page%202.md)

Use reproducible labs to test ingestion, operation and recovery on synthetic fixtures. Use the same inputs and recording conventions to compare technology choices.

## Testing and failure simulation

Capture workload, seed, versions, configuration, result and expected recovery behavior. Measure idle and steady-state performance separately and repeat runs to separate variance from regressions.

| Script | Brief description | Priority |
| --- | --- | --- |
| `generate_test_dataset` | Generate deterministic data of configurable size and schema. | P0 |
| `generate_skewed_dataset` | Generate unevenly distributed keys. | P1 |
| `generate_dirty_dataset` | Generate nulls, invalid types, duplicates and malformed values. | P0 |
| `generate_schema_drift` | Generate compatible and incompatible schema changes. | P1 |
| `generate_late_arriving_data` | Generate out-of-order and delayed records. | P1 |
| `generate_large_dataset` | Generate high-volume datasets with bounded memory. | P0 |
| `test_sql_transformation` | Compare transformation results against expected records. | P0 |
| `test_pipeline_integration` | Test extraction, transformation and loading together. | P0 |
| `test_schema_contract` | Test schema compatibility scenarios. | P0 |
| `test_idempotent_load` | Run the same load multiple times and compare results. | P0 |
| `test_concurrent_loads` | Check overlapping and concurrent execution behavior. | P1 |
| `test_partial_failure` | Simulate failure after only some records have been processed. | P1 |
| `test_network_interruption` | Test recovery from connectivity failures in a lab. | P1 |
| `test_process_restart` | Verify durable state recovery after termination. | P1 |
| `test_transaction_rollback` | Verify failed transactions leave consistent state. | P1 |
| `test_atomic_publication` | Verify readers do not observe partially published datasets. | P1 |
| `benchmark_file_formats` | Compare CSV, Parquet, Arrow and other formats. | P0 |
| `benchmark_data_engines` | Compare supported analytical processing engines. | P1 |
| `benchmark_serialization` | Compare serialization formats and libraries. | P1 |
| `benchmark_memory_usage` | Measure memory use across processing approaches. | P0 |
| `benchmark_throughput` | Measure records and bytes processed per second. | P0 |
| `benchmark_scalability` | Compare execution behavior across input sizes. | P1 |
| `generate_benchmark_report` | Export repeatable benchmark results and environment metadata. | P1 |

## Synthetic data and service simulators

Use deterministic generators for expected relationships and seeded anomalies. Exercise API pagination and failures, event delivery, retry, and incomplete input using fixtures that can be reset.

| Utility | Description |
| --- | --- |
| `synth_generate_table` | Generate records from a supplied schema. |
| `synth_generate_relational` | Generate multiple related tables. |
| `synth_generate_transactions` | Generate artificial financial transactions. |
| `synth_generate_timeseries` | Generate time-series data. |
| `synth_generate_events` | Generate structured events. |
| `synth_generate_json` | Generate nested semi-structured records. |
| `synth_generate_large_file` | Generate large files with bounded memory. |
| `synth_generate_skew` | Generate uneven data distributions. |
| `synth_inject_duplicates` | Introduce configurable duplicate records. |
| `synth_inject_nulls` | Introduce missing values. |
| `synth_inject_invalid_types` | Introduce invalid data types. |
| `synth_inject_orphans` | Generate broken foreign key relationships. |
| `synth_inject_late_arrivals` | Simulate delayed records. |
| `synth_inject_schema_drift` | Generate changing schemas. |
| `synth_inject_outliers` | Introduce unusual values. |
| `synth_generate_cdc` | Generate change event sequences. |
| `synth_generate_history` | Generate slowly changing dimension history. |
| `synth_generate_workload` | Generate a repeatable ingestion workload. |
| `synth_generate_expected_results` | Generate known reconciliation and validation results. |

| Utility | Description |
| --- | --- |
| `mock_rest_api` | Run a mock API with configurable responses. |
| `mock_paginated_api` | Simulate pagination behavior. |
| `mock_incremental_api` | Simulate updated-record extraction. |
| `mock_rate_limited_api` | Simulate HTTP throttling. |
| `mock_unstable_api` | Simulate timeouts and intermittent failures. |
| `mock_schema_drift_api` | Simulate changing response schemas. |
| `mock_webhook_source` | Generate webhook events. |
| `mock_sftp_server` | Run a local file transfer test server. |
| `mock_smtp_server` | Capture test email without delivering it externally. |
| `mock_event_producer` | Generate Kafka or RabbitMQ messages. |
| `mock_slow_database` | Simulate slow operations in a disposable test environment. |
| `mock_duplicate_events` | Simulate at-least-once delivery. |
| `mock_out_of_order_events` | Simulate event ordering problems. |
| `mock_incomplete_file` | Simulate partially written files. |
| `mock_expired_credentials` | Test approved credential expiration scenarios. |

| Lab | Technologies and purpose |
| --- | --- |
| Relational ETL | PostgreSQL + Python + DuckDB |
| Enterprise database | Oracle + Python + Parquet |
| Cross-database migration | PostgreSQL + MySQL + reconciliation |
| CDC | PostgreSQL + Debezium + Kafka |
| Streaming | Kafka + Spark or Flink |
| Lakehouse | MinIO + Iceberg + Spark + Trino |
| Data warehouse | dbt + PostgreSQL or DuckDB |
| Distributed analytics | ClickHouse or StarRocks |
| Object storage | MinIO + PyArrow + DuckDB |
| API ingestion | Mock API + incremental extraction |
| File ingestion | SFTP + file watcher + processing |
| Data quality | Synthetic data + validation contracts |
| Observability | OpenTelemetry + Prometheus + Grafana |
| Data governance | Local datasets + catalog integration |
| Orchestration | Airflow + simple ETL tasks |
| Event-driven processing | RabbitMQ + worker + retries |
| Schema evolution | Iceberg or relational migrations |
| Disaster recovery | Backup, restore and reconciliation |
| Performance tuning | Generated workloads + benchmark suite |

## Capacity calculators

Return assumptions and units alongside estimates. A daily batch model should derive rows per second from the batch window, bytes per day from row width, and retained bytes from retention and compression. Include a range for uncertain row width or throughput.

Proposed experiment record. Save the input assumptions, tool version, environment, measured data, sensitivity ranges and conclusion as an asset. Distinguish a model estimate from a benchmark measurement.

| Script | Brief description | Priority |
| --- | --- | --- |
| `estimate_daily_ingestion` | Calculate expected daily record and byte volumes. | P0 |
| `estimate_storage_growth` | Model storage growth from ingestion and retention. | P0 |
| `estimate_compression_savings` | Estimate storage savings from measured compression ratios. | P1 |
| `estimate_backfill_duration` | Estimate historical processing time. | P0 |
| `estimate_pipeline_throughput` | Calculate throughput required to meet a batch window. | P0 |
| `estimate_worker_count` | Estimate required processing concurrency from measured workloads. | P1 |
| `estimate_connection_budget` | Calculate database connection demand across services. | P1 |
| `estimate_partition_size` | Estimate partition sizes and counts. | P1 |
| `estimate_file_size` | Calculate expected output size and file count. | P0 |
| `estimate_network_bandwidth` | Calculate transfer bandwidth requirements. | P1 |
| `estimate_queue_capacity` | Model backlog growth and drain time. | P1 |
| `estimate_compute_cost` | Estimate cost using supplied compute pricing and utilization. | P2 |
| `estimate_storage_cost` | Model storage and retention costs. | P2 |
| `estimate_query_cost` | Estimate scan-related query costs. | P2 |
| `simulate_batch_window` | Simulate whether jobs can complete within a target window. | P1 |
| `simulate_dependency_schedule` | Simulate alternative scheduling strategies. | P1 |
| `simulate_failure_recovery` | Model recovery time and backlog after interruption. | P2 |
| `generate_capacity_report` | Consolidate workload and infrastructure estimates. | P1 |
| `generate_architecture_assessment` | Summarize known systems, constraints and architectural risks. | P2 |

| Calculator | Purpose |
| --- | --- |
| `storage_calculator` | Estimate storage from rows, size and retention. |
| `compression_calculator` | Estimate compressed storage requirements. |
| `throughput_calculator` | Calculate required ingestion throughput. |
| `backfill_calculator` | Estimate historical reprocessing time. |
| `bandwidth_calculator` | Estimate required network capacity. |
| `worker_calculator` | Estimate processing worker requirements. |
| `connection_pool_calculator` | Estimate database connection demand. |
| `queue_backlog_calculator` | Calculate queue growth and recovery time. |
| `batch_size_calculator` | Estimate batch sizes against memory constraints. |
| `partition_calculator` | Estimate partition sizes and counts. |
| `parquet_file_calculator` | Estimate file counts and target sizes. |
| `excel_capacity_calculator` | Calculate workbook and worksheet splitting requirements. |
| `retention_calculator` | Estimate retained data volumes. |
| `retry_calculator` | Calculate retry delays and worst-case completion time. |
| `availability_calculator` | Estimate downtime permitted by an availability target. |
| `recovery_calculator` | Estimate RTO-related restoration requirements. |
| `cloud_cost_calculator` | Estimate costs from configurable unit pricing. |
| `batch_window_simulator` | Simulate competing pipeline workloads. |
| `dependency_scheduler_simulator` | Compare execution ordering strategies. |
