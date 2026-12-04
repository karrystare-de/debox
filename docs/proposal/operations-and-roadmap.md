# Operations, delivery and design review

[Design proposal](design-proposal.md)

## Operations

Log operation ID, phase, safe error category, duration and row or byte counters. Keep exception samples bounded and apply the configured data classification and retention policy to extracts, reports and notebook outputs. Provide commands to list failed runs, check artifact integrity, retry a failed index entry, prune old staging files and preview retention actions. Git holds fresh source only. Back up private state with the dedicated local backup flow described in [State, backup and source control](architecture.md#state-backup-and-source-control): create, verify by restoring into a scratch location, list and prune. Test restoration of SQLite registries, manifests, mapping projects, asset records and profile references on a clean workspace.

Use synthetic fixtures for integration tests and benchmark scenarios. Compare CLI outputs and schemas across connectors, exercise an interrupted publication and registry rebuild, and verify that sample secrets never appear in rendered output. Record engine versions, driver versions and fixture revisions in test evidence.

## Delivery milestones

The [design review](design-review-and-open-questions.md) compares connector-first and workspace-first delivery. The current roadmap keeps the connector as the first implementation slice. Workspace foundations can begin with asset files, a manifest and local indexing before an asset browser or dashboard is required. IDE shortcuts, build and test tasks, interactive simulations and AI context assembly follow validated asset discovery and development workflows.

| Milestone | Scope | Acceptance evidence |
| --- | --- | --- |
| 1. Oracle standalone tools | Driver setup, disposable fixture, connection, capability report, catalog and bounded extract | A clean checkout can produce a catalog and extract with a scoped test account and machine-readable diagnostics |
| 2. Local analytical workflow | Profile registry, keyring lookup, versioned manifest, DuckDB and JupyterLab | Rerun a notebook offline from the same dataset and recover after an interrupted extract |
| 3. Cross-engine toolbox and mapping | Second adapter, normalized diffs, contracts, profiling, reconciliation and the manual mapping studio | Compare synthetic equivalent datasets with documented type differences and a localized mismatch report. An imported mapping with ambiguous keys stays in review and cannot generate an approved migration |
| 3b. State protection | Local backup flow for all stateful items, repository hygiene check | Restore a verified backup into an empty state directory and recover profiles (secrets re-bound), registries, mappings and workspaces. CI rejects tracked state files |
| 4. Engineering workspace | File-backed assets, relationships, search and IDE links | Capture an idea, connect it to a design and component, then rebuild search after moving files |
| 5. Advanced workflows | Incremental jobs, provider-backed credentials, integrations and UI candidates | Choose increments using observed usage and acceptance criteria for each workflow |

## Adversarial design review

| Scenario | Design response |
| --- | --- |
| A catalog account loses privileges between snapshots | Compare collector coverage and report uncertain removals |
| An expensive profile query reaches a large production table | Default to bounded modes and preview filters and limits |
| A driver silently truncates a decimal, LOB or timestamp | Preserve native type metadata and test fidelity with representative fixtures |
| Two extracts publish the same dataset concurrently | Allocate independent run and version IDs and index published artifacts transactionally |
| A notebook references an expired input | Surface the missing version and retain lineage so the user can regenerate it |
| A credential provider is unavailable or a portable backup has missing keys | Report the missing reference and support re-binding profiles |
| Git switches branches while a registry entry points to a moved asset | Rebuild from files and report unresolved relationships |
| The portal takes longer than expected | Deliver the independent CLI, file-backed registry and workflows first |
| A database adapter is used from an unfamiliar environment | Document the supported matrix and report unsupported operations explicitly |

## Open decisions

The initial proposal assumes one local user, Python-based integration, Oracle first, asset records kept as locally backed-up state, Git for fresh source only and optional UI. Validate the choice of second adapter after Oracle findings. Decide whether fully portable encrypted secrets are needed after testing external secret references. Choose a UI surface after observing real search and development workflows. Scheduling, remote multi-user execution and central hosting can be considered once local workflows have stable contracts.
