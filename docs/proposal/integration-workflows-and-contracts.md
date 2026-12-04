# Integration workflows and execution contracts

[Design proposal](design-proposal.md)

**Source material:** [Page 1](Pages/Page%201.md), [Page 2](Pages/Page%202.md), [Page 3](Pages/Page%203.md)

Combine small utilities using durable run results, catalog snapshots and manifests. The first release should prove the handoffs before adding a universal interface.

## Structured execution result

Preserve the status, target reference, warnings, metrics and artifact paths. A partial result can be useful when an account has limited catalog visibility.

```json
{
  "tool": "oracle.collect_tables",
  "tool_version": "0.1.0",
  "run_id": "example-run-id",
  "status": "partial",
  "started_at": "2026-12-05T01:00:00Z",
  "duration_ms": 125,
  "target": {
    "platform": "oracle",
    "profile": "development",
    "schema": "DEMO"
  },
  "metrics": {
    "objects_collected": 150
  },
  "warnings": [
    {
      "code": "LIMITED_CATALOG_VISIBILITY",
      "message": "DBA_TABLES is not accessible."
    }
  ],
  "artifacts": [
    {
      "type": "metadata",
      "format": "parquet",
      "path": "tables.parquet"
    }
  ]
}
```

## Normalized catalog datasets

Keep references to native records for features that cannot be normalized losslessly. Make coverage and collection errors queryable so consumers can distinguish a missing object from an unobserved one.

| Metadata dataset | Contents |
| --- | --- |
| `systems` | Platform, instance and environment identity |
| `catalogs` | Database and catalog definitions |
| `schemas` | Schema names, owners and descriptions |
| `objects` | Tables, views, procedures and other assets |
| `columns` | Data types, constraints and descriptions |
| `constraints` | Primary, unique, foreign and check constraints |
| `constraint_columns` | Column-level constraint membership |
| `indexes` | Index definitions and characteristics |
| `index_columns` | Indexed column order and expressions |
| `partitions` | Partition keys, bounds and properties |
| `statistics` | Row estimates, object sizes and freshness |
| `source_code` | View, procedure and function definitions |
| `dependencies` | Object and column relationships |
| `principals` | Users, accounts and roles |
| `grants` | Permission assignments |
| `jobs` | Schedules and job definitions |
| `job_runs` | Available historical execution metadata |
| `classifications` | Sensitivity and governance information |
| `capabilities` | Verified and declared account capabilities |
| `collection_errors` | Unavailable or incomplete metadata collection |

## Local control state, analytics and files

Store profiles in a separate vault, ordinary control state in SQLite, analytical tables in per-workspace DuckDB files, and portable datasets and reports in the filesystem. Extraction processes publish Parquet and update the registry. Coordinate access when multiple processes need the same writable analytical database.

```text
~/.debox/
├── vault/
│   └── credentials.sqlite
├── state/
│   └── registry.sqlite
├── config/
│   └── settings.toml
├── workspaces/
├── cache/
├── artifacts/
├── logs/
├── templates/      # copied from the pristine templates in the source tree by `debox init`
├── queries/        # saved query revisions
├── recipes/
├── mappings/       # mapping projects and revisions
└── assets/         # asset records and notes

~/.debox-backups/   # dedicated local backup store, outside the state directory and any Git worktree
├── objects/        # content-addressed by SHA-256
└── <backup-id>/manifest.json
```

## Composable workflows

- **New environment discovery.** Inspect drivers and connectivity, collect identity and object visibility, export DDL and dependencies, and produce a queryable catalog, data dictionary and snapshot.

- **New ingestion.** Preflight source and target, profile schema, generate contract and staging DDL, benchmark the run, reconcile and test retries or failure recovery.

- **Database migration.** Inventory and map source and target, identify incompatibilities, generate migration batches, perform catch-up, and collect cutover evidence.

- **Production data incident.** Inspect freshness, run history, sessions and schema changes. Scope affected partitions and downstream dependencies, reconcile affected records, and verify recovery with recorded evidence.

## Release slices

The Database Explorer is the reconnaissance slice. The Dataset Inspector and Reconciler add checks across data sources. The Pipeline Lab uses those capabilities to verify ingestion, failures and recovery against fixtures. The workbench can demonstrate the shared data path with Oracle, PostgreSQL and a local Excel file.

| Component | Technology |
| --- | --- |
| Connection vault | SQLite + OS keyring or encrypted fields |
| Configuration registry | SQLite |
| Connection adapters | Native Python drivers |
| Extraction engine | Native drivers + PyArrow |
| Dataset storage | Parquet |
| Analytical workspace | DuckDB |
| User interface | JupyterLab + simple CLI |
