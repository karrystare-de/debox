# Extraction, dataset registry and analytical workbench

[Design proposal](design-proposal.md)

## Primary workflow

See [Transformation, data exploration and mapping](transformation-and-data-investigation.md) for extraction cache eligibility, recipes, dataset exploration and mapping review.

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


## Worked example from the scope discussion

This proposed API illustrates customer reconciliation. It reads a date-filtered Oracle customer snapshot, a PostgreSQL mapping dataset and an Excel adjustments file into one local DuckDB workspace.

```python
from debox import Vault, Workspace

vault = Vault()
ws = Workspace("customer_reconciliation")
```

```python
ws.extract(
    connection="oracle-dw-dev",
    query="""
        SELECT *
        FROM CUSTOMER
        WHERE RUNDATE = :run_date
    """,
    params={"run_date": "2026-12-04"},
    name="source_customers"
)
```

```python
ws.extract(
    connection="postgres-metadata",
    query="SELECT * FROM customer_mapping",
    name="customer_mapping"
)
```

```python
ws.load_file(
    path="manual_adjustments.xlsx",
    name="adjustments"
)
```

Save the following query in the workspace and pass its text as `sql` to the materialization step.

```sql
SELECT
    c.customer_id,
    c.customer_name,
    m.target_customer_id,
    a.adjusted_status
FROM source_customers c
LEFT JOIN customer_mapping m
    ON c.customer_id = m.source_customer_id
LEFT JOIN adjustments a
    ON c.customer_id = a.customer_id
```

```python
ws.materialize(
    name="customer_reconciliation",
    query=sql
)
```

```python
ws.export(
    dataset="customer_reconciliation",
    format="xlsx"
)
```

Once published, the three inputs are available on reopening the notebook. A later run can refresh the Oracle snapshot by changing the bound date without repeating credential setup.

### Dataset manifest example

The Oracle input carries its original connection profile, query fingerprint, date and output statistics. This abbreviated example illustrates those fields. The persisted contract also includes the version and run identifiers, paths, schema and checksums described above.

```json
{
  "dataset": "source_customers",
  "version": 3,
  "source": {
    "connection": "oracle-dw-dev",
    "query_hash": "example-query-hash",
    "run_date": "2026-12-04"
  },
  "format": "parquet",
  "row_count": 2400000,
  "size_bytes": 186000000,
  "schema_version": 1,
  "extracted_at": "2026-12-05T01:00:00Z"
}
```

### Workspace filesystem example

```text
workspaces/
└── customer_reconciliation/
    ├── workspace.toml
    ├── workspace.duckdb
    ├── notebooks/
    │   ├── exploration.ipynb
    │   └── reconciliation.ipynb
    ├── queries/
    ├── datasets/
    │   ├── raw/
    │   ├── intermediate/
    │   └── final/
    ├── manifests/
    ├── reports/
    ├── exports/
    ├── logs/
    └── temp/
```

### Workspace management operations

| Utility | Description |
|--------|--------|
| `workspace_create` | Create an isolated analytical workspace. |
| `workspace_open` | Open an existing workspace. |
| `workspace_list` | List available projects and workspaces. |
| `workspace_switch` | Switch the active workspace. |
| `workspace_clone` | Duplicate an investigation or transformation workspace. |
| `workspace_archive` | Archive a completed project and its permitted artifacts. |
| `workspace_restore` | Restore a previously archived workspace. |
| `workspace_clean` | Remove expired temporary data. |
| `workspace_snapshot` | Capture a reproducible workspace state. |
| `workspace_diff` | Compare two workspace snapshots. |
| `workspace_backup` | Back up project metadata and selected datasets. |
| `workspace_status` | Summarize dataset sizes, versions and recent activity. |
| `workspace_export` | Package a reproducible project for sharing. |
| `workspace_import` | Import an existing workspace package. |

### Dataset registry operations

| Utility | Description |
|--------|--------|
| `dataset_register` | Register an existing dataset. |
| `dataset_discover` | Discover local files and register selected datasets. |
| `dataset_list` | List datasets available to a workspace. |
| `dataset_search` | Search datasets by name, source or tags. |
| `dataset_describe` | Display schema, size and provenance. |
| `dataset_preview` | Preview a bounded number of records. |
| `dataset_version` | Create a new dataset version. |
| `dataset_refresh` | Refresh data using its original extraction definition. |
| `dataset_compare_versions` | Compare historical dataset versions. |
| `dataset_get_schema` | Retrieve its registered schema. |
| `dataset_get_lineage` | Identify its source and transformations. |
| `dataset_materialize` | Persist a query or transformation result. |
| `dataset_attach` | Expose the dataset to DuckDB. |
| `dataset_detach` | Remove its active workspace registration. |
| `dataset_validate` | Check integrity, schema and manifest. |
| `dataset_expire` | Mark data as stale or expired. |
| `dataset_purge` | Remove authorized expired dataset files. |
| `dataset_publish` | Publish a completed dataset version. |
| `dataset_export` | Export into another supported format. |
