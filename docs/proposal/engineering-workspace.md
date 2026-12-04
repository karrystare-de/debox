# Engineering workspace and component library

[Design proposal](design-proposal.md)

## Asset and relationship model

See [Asset storage, search and interactive development](engineering-asset-platform.md) for the asset manifest, index, interaction modes and AI development context.

Store an asset ID, type, title, summary, tags, status, maturity, paths and links in a versioned metadata file. Keep detailed design, source, tests and examples in ordinary files. SQLite indexes those files for title, tags, full-text search and related-asset queries. Rebuild the index on demand and report broken references after branch changes or file moves.

Support ideas, problems, research, designs, ADRs, patterns, snippets, scripts, components, libraries, contracts, templates, notebooks, prototypes, experiments, benchmarks, integrations, blueprints, reference implementations, projects, runbooks, case studies and knowledge notes. Model typed relationships such as implements, validates, depends on, used by, derived from, supersedes and alternative to. Preserve stable IDs through renames and record predecessor links when work splits into multiple assets.

Separate work status from design, implementation and integration maturity. An idea can remain under research with no executable artifact. Promote it by adding or linking a design, prototype and component. Support archives, restoration and supersession with history available through Git.

## Interaction and development

| Surface | First useful behavior | Later additions |
| --- | --- | --- |
| Idea inbox | Capture a title, problem, tags and optional link | Triage, duplicate suggestions, research questions and project promotion |
| Search and library | Filter by type, tag, status, language and linked project | Saved searches, dependency browsing and impact analysis |
| Asset page | Show summary, files, decisions, relationships, examples and history | Diagrams, test and benchmark results, usage references and version comparison |
| Development | Open the repository checkout or notebook in the configured editor | Git status, task shortcuts, isolated environments and run history |

Use VS Code, code-server and JupyterLab for their existing development functions. Evaluate a VS Code extension if navigation and editing dominate usage. Evaluate a local portal if discovery across many repositories dominates. Keep a CLI and file-based route for capture and lookup before either UI is built.

A reusable component should describe its public interface, host requirements, dependencies, compatible runtimes, test harness, integration examples, version history and known limitations. Candidate domains include authentication middleware, data contracts, idempotency, batching, serialization, retries, structured logging, artifact publication and scheduling.


## Workspace feature inventory from the scope discussion

### Asset types and representative examples

| Asset type | Description | Example |
|--------|--------|--------|
| Idea | An early engineering concept | Adaptive ETL scheduling |
| Research | Investigation into a technical topic | Iceberg vs Delta schema evolution |
| Design | Proposed technical architecture | Distributed cache architecture |
| Pattern | Reusable solution to a recurring problem | Atomic state transition guard |
| Algorithm | Reusable computational logic | Dependency-based job prioritization |
| Snippet | Small reusable code fragment | Oracle bulk insert |
| Script | Independently executable utility | Database connection tester |
| Component | Code intended to integrate into another system | HMAC authentication middleware |
| Library | Reusable packaged implementation | Rust Arrow-to-XLSX writer |
| Template | Starting point for another project | FastAPI service skeleton |
| Contract | Interface or behavioral specification | Dataset schema contract |
| Prototype | Experimental implementation | Redis-backed idempotency mechanism |
| Experiment | Investigation with measurable results | Parquet compression comparison |
| Benchmark | Performance testing implementation and results | Bulk loading throughput |
| Notebook | Interactive investigation or transformation | Cross-database reconciliation |
| Reference implementation | Complete example of an engineering pattern | Reliable incremental ingestion |
| Blueprint | Reusable system architecture | On-premise lakehouse |
| Project | Larger collection of related assets | Personal DE toolbox |
| Integration | Instructions and code connecting technologies | Purview and Unity Catalog |
| Decision record | Technical decision and its rationale | Separate control and data planes |
| Case study | Problem, investigation, solution and outcome | API blocking during Excel generation |
| Runbook | Repeatable operational procedure | Failed pipeline recovery |
| Knowledge note | Technical knowledge or explanation | Oracle privilege inheritance |
| External reference | Relevant documentation, article or repository | Apache Iceberg specification |
| Problem | An engineering problem awaiting a solution | Efficient historical change detection |
| Anti-pattern | An approach to avoid and why | Client-side-only concurrency protection |

### Sections of an asset page

| Section | Content |
|--------|--------|
| Overview | Purpose, use cases and summary |
| Problem | What engineering problem it addresses |
| Requirements | Functional and non-functional requirements |
| Design | Architecture, diagrams and interfaces |
| Alternatives | Other approaches considered |
| Decisions | Why specific approaches were chosen |
| Source | Implementation files |
| Examples | Minimal usage examples |
| Integration | How to use it in another system |
| Dependencies | Required libraries, services and components |
| Tests | Unit, integration and failure tests |
| Benchmarks | Performance results and conditions |
| Limitations | Known weaknesses and unsupported cases |
| Roadmap | Outstanding work and proposed improvements |
| History | Changes and milestones |
| Relationships | Related assets and dependent projects |
| References | External documentation and research |
| Artifacts | Generated files, results and reports |

For a reusable HMAC middleware component, show its Rust or Python implementation, the host service integration contract, a small harness, test results and the projects that use it. An early idea can start with the problem and a proposed solution.

### Idea capture and research

| Feature | Description |
|--------|--------|
| Idea inbox | Quickly capture an idea without requiring detailed documentation. |
| Problem registry | Record unresolved engineering problems. |
| Idea board | Organize ideas by priority, domain and development status. |
| Research workspace | Collect references, observations and conclusions. |
| Hypothesis registry | Record assumptions to be tested. |
| Alternative comparison | Compare competing technical approaches. |
| Feasibility assessment | Record constraints and implementation feasibility. |
| Question tracker | Store unanswered technical questions. |
| Idea linking | Connect an idea to related designs, patterns and projects. |
| Idea promotion | Convert an idea into a prototype or project without losing its history. |
| Research timeline | Record how your understanding changes over time. |
| Technical watchlist | Maintain technologies and concepts worth investigating. |
| Rejected approaches | Preserve abandoned ideas and why they were rejected. |
| Future improvements | Record improvements that are not immediately necessary. |

An idea can start as a question about whether an ETL scheduler should prioritize widely shared dependencies using estimated runtime and downstream report count. Capture that question, link it to research and competing designs, then promote it when a prototype is worth building.

### Architecture and system design

| Feature | Description |
|--------|--------|
| Architecture document editor | Author structured system designs. |
| System context diagrams | Describe system boundaries and external integrations. |
| Component diagrams | Describe internal services and components. |
| Sequence diagrams | Document request, execution and data flows. |
| Data flow diagrams | Describe how data moves through a system. |
| ERD editor | Document relational data models. |
| State machine designer | Define valid states and transitions. |
| Deployment diagrams | Model runtime and infrastructure placement. |
| Interface definitions | Document service and component boundaries. |
| Contract editor | Define API, event and dataset contracts. |
| ADR registry | Maintain architecture decision records. |
| Threat modeling | Document threats, trust boundaries and mitigations. |
| Failure mode analysis | Examine potential component and system failures. |
| Trade-off matrix | Compare designs across complexity, cost and reliability. |
| Capacity model | Associate architecture with workload assumptions. |
| Dependency model | Identify internal and external dependencies. |
| Versioned architecture | Retain historical system designs. |
| Architecture diff | Compare changes between design versions. |
| Design review checklist | Evaluate correctness, security and operability. |
| Design-to-code linking | Link design components to implementation files. |

Keep Mermaid or PlantUML diagrams next to the asset they describe. Diagrams for a component's code live in that component's own repository, where Git retains their history. Diagrams in asset notes are covered by the local backup flow.

### Reusable component management

| Feature | Description |
|--------|--------|
| Component registration | Register reusable code that is not independently executable. |
| Component source browser | Browse implementation files. |
| Public interface documentation | Describe exposed functions and interfaces. |
| Dependency declaration | Document required runtime dependencies. |
| Integration contract | Specify what a host application must provide. |
| Integration examples | Demonstrate use inside different systems. |
| Component versioning | Preserve stable and experimental versions. |
| Compatibility matrix | Track tested languages, runtimes and frameworks. |
| Test harness | Execute a component within a minimal host environment. |
| Component packaging | Export or package the reusable implementation. |
| Component extraction | Extract reusable logic from a larger generic project. |
| Component dependency graph | Identify other components required for integration. |
| Component usage registry | Record which projects use a component. |
| Upgrade impact analysis | Identify projects affected by component changes. |
| Component changelog | Record behavioral and interface changes. |
| Component deprecation | Mark obsolete implementations and replacements. |
| Component comparison | Compare implementations of the same interface. |

### Component backlog by engineering domain

| Domain | Example reusable components |
|--------|--------|
| Authentication | HMAC verifier, JWT validator, API key resolver |
| Authorization | RBAC evaluator, attribute policy adapter |
| Concurrency | State guards, distributed locks, bounded executors |
| Reliability | Retry policies, circuit breakers, heartbeat managers |
| Idempotency | Request fingerprints, durable deduplication |
| Caching | TTL cache, versioned cache, invalidation mechanisms |
| Job processing | Worker lifecycle, cancellation, progress tracking |
| Data ingestion | Batch readers, checkpoints, watermark managers |
| Data contracts | Schema validators, compatibility evaluators |
| Serialization | Arrow writers, CSV writers, XLSX writers |
| File handling | Atomic publication, manifest generation |
| Messaging | Retry middleware, DLQ processors, acknowledgement handlers |
| Observability | Structured logging, metric collectors, tracing middleware |
| Networking | HTTP clients, connection pools, timeout policies |
| Configuration | Configuration loaders, feature flags, environment resolvers |
| Security | Secret providers, authenticated encryption wrappers |
| API engineering | Request envelopes, pagination, error contracts |
| Storage | Artifact repositories, versioned dataset publication |
| Scheduling | Dependency resolvers, execution prioritization algorithms |
| Migration | Schema diff engines, ordered migration runners |
| Quality | Validation rule interfaces, exception collectors |
| Documentation | Metadata renderers, report generators |

### Development environment capabilities

| Feature | Description |
|--------|--------|
| Embedded or linked IDE | Open the asset's actual source directory. |
| File explorer | Browse and manage project files. |
| Code editor | Edit Python, SQL, Rust, YAML and other languages. |
| Terminal | Run development commands in the asset environment. |
| Git integration | View changes, commits, branches and history. |
| Environment management | Create an isolated runtime per project. |
| Dependency management | Install and maintain project dependencies. |
| Build runner | Execute configured build commands. |
| Test runner | Run unit and integration tests. |
| Benchmark runner | Execute registered performance experiments. |
| Notebook integration | Open Jupyter notebooks within the project context. |
| SQL execution | Execute authorized queries using vault connections. |
| Debugging | Debug code using language-specific tooling. |
| Container integration | Launch a project's disposable services. |
| Development tasks | Define repeatable build, run and cleanup commands. |
| Environment variables | Resolve approved project configuration. |
| Secret injection | Retrieve required secrets without storing them in source files. |
| Preview | Open generated HTML, diagrams and application interfaces. |
| Documentation preview | Render Markdown documentation and design diagrams. |
| Code search | Search implementations across registered projects. |
| Asset cloning | Create a new experiment from an existing implementation. |
| Project scaffolding | Create development projects from reusable templates. |
| AI coding integration | Allow a coding assistant to work with selected project context. |

### Development interface alternatives

| Approach | Development capability | Customization | Effort |
|--------|--------|--------|--------|
| Obsidian + VS Code + Git | Excellent | Moderate | Low |
| VS Code with a custom extension | Excellent | High | Medium |
| Custom web portal + code-server | Excellent | Very high | High |
| Custom desktop application + external IDE | Excellent | High | Medium–high |
| Custom web application with its own editor | Initially limited | Very high | Very high |
| JupyterLab with custom extensions | Strong for Python and data | High | Medium |

Use Obsidian for linked Markdown notes where useful and MkDocs as a candidate for publishing mature documentation. VS Code and code-server provide the editing environment, with JupyterLab for analytical exploration.

### Relationship vocabulary

| Relationship | Meaning |
|--------|--------|
| `implements` | Component implements a design or interface. |
| `depends_on` | Asset requires another asset. |
| `used_by` | Component is integrated into a project. |
| `derived_from` | Asset was developed from another asset. |
| `validates` | Test or experiment validates a design. |
| `benchmarks` | Experiment measures an implementation. |
| `alternative_to` | Competing solution to the same problem. |
| `supersedes` | Newer implementation replaces an older one. |
| `inspired_by` | Idea originated from another concept. |
| `documents` | Note or document describes an asset. |
| `integrates_with` | Components can work together. |
| `solves` | Implementation addresses an identified problem. |
| `contradicts` | Research challenges an earlier assumption. |
| `related_to` | General relevant relationship. |

A SQLite edge table can serve the first graph views. NetworkX is a candidate for later traversal and analysis. An archived asset can be reactivated, and a paused asset can carry a validated design, a prototype implementation and untested integration at the same time.
