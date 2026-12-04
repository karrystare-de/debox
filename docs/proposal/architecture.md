# Architecture and shared contracts

[Design proposal](design-proposal.md)

## Approaches

| Approach | Benefit | Cost |
| --- | --- | --- |
| Independent scripts with manual handoffs | Fast to start and easy to copy between environments | Each script can evolve its own configuration, output and error conventions |
| Local CLI and libraries with shared artifacts | Preserves standalone workflows and gives notebooks and a future interface the same inputs | Requires stable contracts, fixture tests and migrations |
| Service and web UI from the start | Centralizes execution and makes runs visible across clients | Introduces deployment, authentication and lifecycle work before the connector model is proven |

Proposed direction is the local CLI and libraries. Use Python as the initial integration language and native SQL where an engine needs it. Add a service boundary when a validated workflow requires one.

## Boundaries and ownership

The [integration workflows and contracts](integration-workflows-and-contracts.md) include the structured execution result, normalized catalog datasets and local storage layout.

| Boundary | Owns | Contract |
| --- | --- | --- |
| Connector adapter | Driver setup, authentication, native queries, type mapping | Profile reference, supported capabilities, tabular batches, normalized and native metadata |
| CLI and library | Input validation, operation options, output and exit status | Stable operation names, machine-readable result on request, diagnostics on stderr |
| SQLite registries | Profile references, lookup values, searchable run and asset indexes | Stable identifiers and schema migrations |
| Dataset store | Completed immutable files and manifests | Versioned manifest and checksums |
| Analytical workbench | Local SQL, notebooks and derived datasets | Published dataset version IDs and paths |
| Git | Fresh source only: code, tests, synthetic fixtures, docs and pristine templates | A clean checkout runs without any initialized state |
| Local state directory | Profiles, registries, saved queries, recipes, mapping projects, workspaces, datasets, snapshots and asset records | Stable IDs, versioned manifests and schema migrations |
| Backup store | Verified, content-addressed copies of local state, kept outside the state directory and outside any Git worktree | Backup manifest with per-file SHA-256 |

Use explicit flags over project defaults, and project defaults over user defaults. Include a schema version and operation ID in durable machine-readable outputs. Identify an engine object by source profile, catalog, schema, name and object type, retaining its native casing. Treat capability support and execute permission as separate observations.

## Repository and runtime layout

Use the directories in the proposal as features land. Put fixture configurations and synthetic data under version control alongside the utilities they exercise. Keep profile databases, DuckDB files, extracts, logs and private notebooks in a configurable workspace outside tracked source. The initial CLI should work from a fresh checkout with one pinned environment and document any separately installed driver or disposable database.

## State, backup and source control

Git holds fresh, non-initialized source only. Shipped templates (for example a notebook template or an example settings file) are committed in their pristine form, and `debox init` copies them into the local state directory before use. Tools never write into the source tree at runtime. They refuse a state directory, backup directory, output path or asset root inside a Git worktree, and a repository check fails CI when a tracked file looks like state (SQLite or DuckDB files, dataset manifests or asset records outside test fixtures, notebooks with outputs).

Every stateful item belongs to one of three classes:

| Class | Examples | Protection |
| --- | --- | --- |
| Primary state | Vault profiles, lookup values, saved queries and revisions, recipes, mapping projects, workspace definitions and notebooks, asset records and notes, settings | Dedicated local backup (default tier) |
| Immutable data | Published dataset versions, catalog snapshots, exports | Optional backup tier, deduplicated by checksum |
| Rebuildable | Search and dataset indexes, DuckDB workspace files, staging, cache, logs | Not backed up. Rebuilt from manifests and files |

Secrets are never backed up. The OS keyring or external provider owns them, and a restored profile reports that it needs a secret re-bound. Backups go to a local directory separate from the state directory. Each backup is a manifest of relative paths and SHA-256 values over a content-addressed object store, so repeated backups only copy changed files. SQLite files are copied through the SQLite backup API for a consistent snapshot. A backup counts as good only after it has been verified by restoring into a scratch location and running the health checks.

## Compatibility and execution

Adapters declare supported operations and database/driver combinations. Batch readers deliver schema, rows and counters without materializing entire results in memory. Commands distinguish invalid input, permission failure, unsupported operation, execution failure and quality-rule failure. Design the CLI so a caller can discover supported operations, preview intended execution and inspect a previous run. Additive fields should be tolerated by readers of the same manifest version.


## Cross-cutting capability map from the scope discussion

The database script inventory covers source systems. The following inventory covers the persistent infrastructure, local tools and applications that connect those scripts to day-to-day engineering workflows.

| Category | Main responsibility | Form |
|--------|--------|--------|
| Connection vault | Persistent connection profiles and credentials | Tool + library |
| Configuration registry | Reusable application and environment settings | Library |
| Personal knowledge store | Searchable technical information | Tool |
| SQL workspace | Saved queries, parameters and templates | Tool |
| Local analytical workspace | DuckDB-driven data processing | Application |
| Dataset registry | Discover and reuse previously extracted data | Library |
| Artifact management | Manage generated files and execution outputs | Library |
| Extraction manager | Reusable data acquisition and caching | Tool |
| Transformation workbench | Interactive manual data transformation | Application |
| File explorer | Explore and inspect unfamiliar files | Tool |
| Reconciliation workbench | Interactive dataset comparison | Application |
| API workbench | Test, explore and extract API data | Tool |
| Data mapping studio | Map heterogeneous data structures | Application |
| Execution manager | Run, track and replay engineering tasks | Library + tool |
| Local scheduler | Automate recurring personal engineering tasks | Tool |
| Notification toolkit | Email, Teams, Slack and webhook utilities | Library |
| Network diagnostics | Diagnose enterprise connectivity issues | Scripts |
| Environment manager | Portable runtimes and dependencies | Scripts |
| Synthetic data laboratory | Generate test datasets and scenarios | Tool |
| Service simulator | Simulate databases, APIs and message sources | Tool |
| Pipeline laboratory | Build reproducible integration environments | Application |
| Code generation toolkit | Generate repetitive engineering code | Scripts |
| Engineering calculator | Capacity, performance and planning calculations | Tool |
| Engineering dashboard | Discover and launch toolbox capabilities | Optional application |
