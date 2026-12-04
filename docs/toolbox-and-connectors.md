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
