# Design Proposal

**Project:** debox, a personal Data Engineering toolbox and workspace

**Status:** Proposed

**Source:** [Data Engineering Toolbox Scope](https://chatgpt.com/c/6b130871-4cb8-83ec-ac0e-3cb41745ceab)

**Pasted source material:** [Toolbox scope](Pages/Page%201.md), [Local workbench](Pages/Page%202.md), and [Engineering workspace](Pages/Page%203.md)

## Detailed proposals

| Design area | What it covers |
| --- | --- |
| [Architecture and shared contracts](architecture.md) | Approach trade-offs, module boundaries, storage ownership and compatibility |
| [Connection vault and lookup registries](vault-and-registries.md) | Profiles, secret providers, portability, lookup values and query templates |
| [Toolbox and connector catalog](toolbox-and-connectors.md) | Database and non-database utilities, adapter support, profiling and reconciliation |
| [Extraction and analytical workbench](analytical-workbench.md) | Dataset manifests, publication, recovery, incremental extracts and notebooks |
| [Engineering workspace and component library](engineering-workspace.md) | Asset model, lifecycle, relationships, discovery and development tools |
| [Operations, delivery and design review](operations-and-roadmap.md) | Diagnostics, retention, acceptance criteria, failure modes and open decisions |
| [Data movement, reconciliation and migration](data-movement-and-reconciliation.md) | ETL, incremental loading, lineage, migration and financial reconciliation |
| [Storage, platform and integration catalog](platform-and-integration-catalog.md) | Technology tiers, file formats, object storage, lakehouse, messaging and APIs |
| [Transformation, data exploration and mapping](transformation-and-data-investigation.md) | Extraction cache, reusable recipes, data explorer, mapping review and artifacts |
| [Execution, operations and governance](execution-and-platform-operations.md) | Performance, jobs, observability, scheduling, infrastructure and governance |
| [Engineering laboratory and capacity planning](engineering-lab-and-capacity.md) | Synthetic data, simulators, technology labs, benchmarking and sizing |
| [Asset storage, search and interactive development](engineering-asset-platform.md) | Asset manifest, indexing, interactive tools and AI development context |
| [Integration workflows and execution contracts](integration-workflows-and-contracts.md) | Result and catalog schemas, local storage and cross-tool workflows |
| [Design review and failure scenarios](design-review-and-open-questions.md) | Delivery alternatives, source review and proposed acceptance scenarios |

The detailed proposals assume a single-user, local-first workspace. They record proposed design choices for review, including Python as the initial integration language, Oracle as the first adapter and PostgreSQL as a candidate second adapter.

The linked documents also contain the original discussion's detailed inventories. Start with the [prioritized database scripts](toolbox-and-connectors.md#script-inventory-from-the-scope-discussion), [cross-cutting tools](architecture.md#cross-cutting-capability-map-from-the-scope-discussion), [vault and registry operations](vault-and-registries.md#vault-and-registry-inventory-from-the-scope-discussion), [worked reconciliation example](analytical-workbench.md#worked-example-from-the-scope-discussion), or [engineering workspace features](engineering-workspace.md#workspace-feature-inventory-from-the-scope-discussion).

## Goal

Build a portable collection of engineering utilities that can be run independently and combined into larger workflows. Use the same workspace to capture ideas, develop designs, and maintain reusable components that need a host application. The first integrated workflow should take a dataset from a configured source through extraction and into DuckDB for manual analysis and transformation.

## Architecture

| Layer | Responsibility | Examples |
| --- | --- | --- |
| 1. Personal infrastructure | Look up connections and shared settings | SQLite connection profiles and secret references, namespaced configuration, query and snippet registry |
| 2. Reusable toolbox | Perform individual engineering tasks from the command line or a script | Connection tests, metadata collection, capability checks, extracts, validation, profiling and reconciliation |
| 3. Engineering applications | Combine tools into repeatable workflows | Dataset registry, extraction manager, DuckDB and JupyterLab workbench |
| 4. Engineering workspace | Capture, discover, relate and develop engineering assets | Searchable registry, idea inbox, design documents, component library, history of referenced source repositories and IDE integration |

The toolbox should run without the workspace UI. An individual connector should document its prerequisites, authentication, minimum setup, a sample invocation, expected output, and common errors. Shared contracts make it possible to combine tools while retaining vendor-specific metadata where it matters.

## Personal infrastructure

- **Connection vault.** Store named profiles, tags, and secret references in SQLite. Resolve secrets through the OS keyring by default. For a portable vault, encrypt individual secret values using authenticated encryption, such as AES-GCM, with the key kept outside SQLite. Support references to approved external secret providers for managed environments. Keep credentials out of logs, command-line arguments, notebook outputs and Git.
- **Lookup registry.** Provide get, set, search, list, delete, import and export for namespaced non-sensitive values such as environment labels, dataset identifiers, schema aliases and reusable settings.
- **Query and snippet registry.** Store searchable SQL templates, code snippets and usage notes. Link each entry to its engine, parameters, related assets and applicable connection profiles.

## Toolbox backlog

| Capability | Candidate utilities | Priority |
| --- | --- | --- |
| Connectivity | Standalone per-engine connection tests, DNS, TCP, TLS and authentication checks, driver diagnostics, transaction, Unicode and timezone checks | P0 |
| Disposable environments | Bootstrap databases, create narrowly scoped test accounts, seed repeatable sample schemas and reset fixtures | P0 |
| Metadata and catalog | Inventory schemas, tables, columns, constraints, indexes, views, routines and dependencies. Normalize, snapshot, search, diff and export metadata | P0 |
| Capability assessment | Report identity, active roles, effective grants, visible catalog objects, DDL export and execution capabilities. Track declared grants and verified capabilities separately | P0 |
| DDL and schema management | Export native DDL and object source, order dependencies, compare snapshots and generate proposed migration scripts | P0 |
| Data extraction and exchange | Dump bounded extracts to Parquet, CSV or JSON, record manifests, import into DuckDB and export derived outputs | P0 |
| Profiling and quality | Profile nulls, cardinality and distributions. Validate keys, accepted values, freshness and partitions. Support metadata-only, sampled, partitioned, approximate and exact modes | P0 |
| Reconciliation | Compare counts, checksums, key coverage and mismatched rows across datasets or environments | P1 |
| Pipeline operations | Add watermark and checkpoint handling, incremental extraction, observability and repeatable recovery procedures | P1 |
| Specialized adapters and labs | Add CDC, federated queries, object storage integrations and benchmarks as concrete use cases arise | P2 |

Treat this inventory as a backlog. Use Oracle for the first end-to-end workflow given the source discussion's Oracle use cases. Add a second engine to validate the common contracts against real differences in drivers, types and catalogs.

## Local analytical workbench

1. Select a named connection profile and resolve credentials at execution time.
2. Run an extraction with a query or table reference and explicit limits or partition filters.
3. Write a local dataset and manifest containing the profile reference, extraction inputs, timestamps, format, schema and row count. Record failures and distinguish partial extracts from completed datasets.
4. Register the dataset so it can be searched and reused. Load it into a DuckDB workspace or query the extract in place.
5. Open the workspace in JupyterLab for manual transformation, validation and reconciliation. Save derived outputs and link them to their input datasets.

Use portable files such as Parquet for snapshots, DuckDB for local SQL, and SQLite for searchable registry metadata. A notebook should be able to find a prior extract and rerun its transformation without retrieving source credentials again.

## Engineering workspace

- **Asset registry.** Give each asset a stable identity, type, summary, tags, links and lifecycle metadata. Support ideas, research, designs, patterns, algorithms, snippets, scripts, components, libraries, templates, contracts, prototypes, experiments, benchmarks, notebooks, reference implementations, blueprints, projects, integrations, decision records, case studies, runbooks, knowledge notes, external references, problems and anti-patterns.
- **Asset pages.** Show applicable sections for the problem, requirements, design, alternatives, decisions, source, integration instructions, dependencies, examples, tests, benchmarks, limitations, history and generated artifacts.
- **Lifecycle and relationships.** Let an idea mature into a prototype or project with its history intact. Track development status alongside design, implementation and integration maturity. Store relationships such as `implements`, `depends_on`, `validates` and `supersedes` in SQLite.
- **Development.** Open an asset's actual files in VS Code or code-server. Use the IDE for editing, debugging, terminals, builds and tests. Link JupyterLab for notebook work and use Markdown and text-based diagrams for designs under version control.
- **Interface.** Start with asset search, filtering, an idea inbox and detailed asset pages. Evaluate a VS Code extension and a local web portal with IDE links once the registry and workflows are proven.

## Project layout

Keep the proposal and its source pages in `docs/proposal/` and implementation plans in `docs/plans/`. Introduce directories as the first assets land.

| Path | Contents |
| --- | --- |
| `docs/proposal/` | Proposal, design notes, decisions and source pages |
| `docs/plans/` | Implementation plans |
| `connections/<engine>/` | Standalone scripts, setup instructions and example configuration |
| `tools/` | Reusable metadata, validation, extraction and reconciliation utilities |
| `components/` | Reusable libraries and code intended for integration |
| `apps/` | Vault, workbench and workspace application code |
| `notebooks/` | Shareable examples and reproducible analyses, committed without outputs |

Git stores only fresh source: code, tests, synthetic fixtures, documentation and pristine templates, exactly as a new checkout needs them. Nothing that `debox init` or day-to-day use creates is committed. That includes profiles, registries, saved queries, recipes, mapping projects, workspaces, notebooks with outputs, datasets, catalog snapshots, asset records, logs and backups. All of it lives in the local state directory and is protected by a dedicated local backup flow, not by Git. See [State, backup and source control](architecture.md#state-backup-and-source-control).

## Delivery plan

1. **Standalone Oracle tools.** Document setup and deliver a connection test, account capability report, metadata snapshot and bounded extract. Verify each tool using an authorized account or a disposable fixture.
2. **Integrated analytical workflow.** Add SQLite profiles, keyring resolution, dataset manifests and one JupyterLab notebook that transforms an extract with DuckDB.
3. **Portability, reuse and mapping.** Add a second engine, compare normalized metadata across engines, add dataset reconciliation and the manual mapping studio with its approval gate. Extract shared library code where the two implementations establish reusable behavior.
4. **State protection.** Add the dedicated local backup flow (create, verify by restore, list, prune) for every stateful item, before user-authored assets accumulate.
5. **Engineering workspace.** Add the file-backed asset registry, search, lifecycle and relationship tracking. Link assets to their source, notebooks and IDE entry points.

## Design checks

The integrated workflow should produce a reusable, traceable extract without putting credentials in persisted artifacts. Database inspection should use scoped identities and report unsupported or unverified capabilities explicitly. Cost controls should be available before running large profiles or extracts. Native DDL and type details should remain available alongside the normalized representation. A fresh checkout should contain no initialized state, and every stateful item should be recoverable from a verified local backup. The early milestones should remain useful on their own if the workspace UI is deferred.
