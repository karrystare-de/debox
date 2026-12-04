# Connection vault and lookup registries

[Design proposal](design-proposal.md)

## Connection profiles

A profile has a stable ID, unique local name, adapter, environment, endpoint settings, authentication method, optional user identity, timeouts, labels and a secret reference. Profiles begin with Oracle service-name and wallet-style configurations, with engine-specific options validated by each adapter. Aliases and tags support lookup across environments. Renaming a profile keeps its ID and existing lineage links.

Create, list, search, inspect, edit, validate, export and archive profiles. Inspect displays safe fields with redaction where appropriate. Validation distinguishes configuration, driver, transport and login failures. Imports show name conflicts before writes and require an explicit merge choice. A profile can remain registered while its secret provider is unavailable.

## Secrets and portable use

Store secret references in SQLite. Resolve them at execution through the OS keyring or an approved provider. A portable encrypted-field backend is a later option with authenticated encryption, key versioning and a separately protected key. Keep profile export metadata-only by default and require secret re-binding after import. Apply restricted filesystem permissions to local state. Exclude credentials, credential-bearing URLs and sensitive bind data from logs and manifests.

Treat profile record and credential provider operations as separate failure domains. On rotation, validate the replacement and switch the reference before retiring the old one. Surface pending or orphaned records for retry and cleanup. Test keyring lock, missing reference, rotation failure, profile rename and backup restore using synthetic credentials.

## Lookup and snippet registries

- Store non-secret values by namespace and key with a type, tags and optional validation schema. Support search, history, import preview and export.
- Give snippets and queries an ID, revision, engine, parameter schema, description and source file. Save reproducible revisions in Git. Resolve bound parameter values at execution and retain references or safe summaries in history.
- Link query templates to compatible profiles and datasets. Provide preview and explicitly distinguish a saved query from a recorded run.
- Export registry entries independently so settings and templates can move between machines without moving credentials or analytical data.
