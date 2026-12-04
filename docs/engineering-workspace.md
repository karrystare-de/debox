# Engineering workspace and component library

[Design proposal](design-proposal.md)

## Asset and relationship model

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
