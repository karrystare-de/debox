# Extraction, dataset registry and analytical workbench

[Design proposal](design-proposal.md)

## Primary workflow

Choose a saved profile and query or table. Preview filters, destination and limits, resolve the credential, stream the result into a staged directory, then publish data and register its manifest. Select the published version from DuckDB or JupyterLab, transform it locally and publish the derived output with input IDs. Rerun a notebook against the same inputs without reopening source connections.

## Dataset and run contracts

| Record | Fields |
| --- | --- |
| Dataset | Stable ID, name, tags, purpose, classification and retention preference |
| Run | Run ID, operation, profile/query revision references, sanitized scope and limits, timestamps, counters and terminal status |
| Version manifest | Schema version, dataset/version IDs, producing run, relative paths, format, bytes, checksums, row count, observed schema and type mappings |
| Derived version | Input version IDs, notebook or SQL revision, parameter summary, output schema and validation results |

Persist artifact manifests alongside files so SQLite can be rebuilt. Keep original snapshots immutable. Allow annotations and retention policy updates on dataset records. Query Parquet in place by default, with materialization in DuckDB for repeat access or transformations that benefit from it. Offer CSV and JSON for interoperability and document the type fidelity trade-offs.

## Publication and recovery

Write data and manifest to a staging directory on the same filesystem as the final location. Validate counts, schema and checksums before renaming the directory into a completed version. Index only complete versions. If indexing fails after publish, an idempotent rescan can recover it. Use unique run directories and version IDs so simultaneous attempts cannot overwrite each other. Preserve safe failure diagnostics and make interrupted stages eligible for cleanup. Record completed checkpoints only after publication.

For later incremental extracts, store the previous committed boundary and the next candidate independently. Define stable ordering and a tie-breaker for equal watermarks. Make late arrivals, updates and deletes explicit per source. Expose row, byte and duration limits and test disk exhaustion, lost connections, zero-row extracts and schema changes.

## Notebook experience

Provide a project template with a pinned environment, an input-version parameter, import and transformation cells, profile and quality summaries, and optional export. Add a CLI equivalent for unattended reruns once the interactive flow stabilizes. Users should be able to browse datasets by name, tag, source, date, or lineage and see when an artifact is missing, expired or inconsistent.
