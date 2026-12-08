# vault: connection profiles and their secrets

The vault keeps a tenant's **connection profiles**: a name, the platform that uses it (a
plugin provides each platform, e.g. `oracle` from the db plugin), settings that are no secret,
connector values for the plugin, a tag and a classification. Its secret (a password, a token)
is kept in the OS keyring, never in the vault's catalog, a report, run history or a log.

A call that takes a profile (`--profile erp`) gets it through the planner: in main, the
planner asks the vault for the profile and its secret and puts both in the call's ticket, so
the runtime that runs the call has neither a vault nor a keyring.

The examples use `oracle`, which comes with the db plugin, a later phase: until then no
installed plugin provides it, and `vault add` refuses it with `PROFILE_PLATFORM_UNOWNED`,
which lists the platforms there are.

```sh
uv run debox vault add erp --platform oracle --settings host=db1 --settings service=ERP \
    --tag prod --secret -          # - types the secret hidden; a terminal asks for it anyway
uv run debox vault list            # platform, tag, classification, whether each has a secret
uv run debox vault show erp        # never the secret: only has_secret
uv run debox vault edit erp --settings host=db2 --settings old_key=null   # null removes one
uv run debox vault edit erp --secret -                                    # a new secret
uv run debox --environment prod vault test erp   # its plugin connects, in a prod session
uv run debox vault archive erp     # no call can use it; the name is free again
uv run debox vault doctor          # what is wrong, each with the command that fixes it
```

In Python: `s.vault.add(name="erp", platform="oracle", settings={"host": "db1"},
secret=..., tag="prod")`, and so on. `vault import` is `s.vault.import_(...)` (`import` is a
Python keyword).

## Operations

| Operation | Tier | What it does |
|---|---|---|
| `add NAME --platform P` | S1 | Add a profile. `--settings`, `--connector` take `KEY=VALUE` (repeat the flag); `--secret`, `--tag`, `--classification` are optional. |
| `edit NAME` | S1 | Change settings, connector values (merged; `KEY=null` removes one), the secret, the tag (`''`: untagged) or the classification. |
| `show NAME` | S0 | The profile, with `has_secret` and never the secret. |
| `list [--tag T]` | S0 | The active profiles. |
| `archive NAME` | S1 | Archive it, and its artifact, and delete its secret from the keyring. |
| `test NAME` | S0 | Run the platform plugin's `probe` on it, in a runtime (see below). |
| `export --path FILE` | S1 | Write the active profiles, with their secrets, to a new file encrypted with a passphrase. |
| `import --path FILE` | S1 | Read an export back, in this tenant or another. |
| `doctor` | S0 | Check the profiles; `debox doctor` runs it with every module's check. |

`resolve`, `secret` and `secret_env` are hidden and child-only: the planner and storage ask
them. Every profile is an artifact of type `profile`, so a name argument takes `@last` and
Tab completes the names.

**Settings are never secrets.** A setting named like a secret (`password`, `passwd`, `pwd`,
`passphrase`, `secret...`, `token` or `..._token`, `api_key`, `private_key`, `credential(s)`;
any case, `apikey` and `privatekey` too) is refused with `SECRET_IN_SETTINGS`; give the
secret with `--secret`. `token_url` or `keyspace` are fine. A project gets each setting as
`<PREFIX>_<SETTING>` and the secret as `<PREFIX>_SECRET` (`debox storage approve_secrets`).

**Connector values** are checked by the plugin that provides the platform
(`<module>.connector_schema`): a wrong key is `INVALID_CONFIG`, with the close name. A
platform no installed plugin provides is `PROFILE_PLATFORM_UNOWNED`, with the platforms there
are.

## The environment rule

A profile's tag is the one session environment that may use it. An untagged profile works in
every session; `--tag prod` works only in a session opened with `--environment prod` (or
`debox.session(environment="prod")`, or `DEBOX_ENVIRONMENT=prod`). Anywhere else the call is
refused with `PROFILE_WRONG_ENVIRONMENT` while it is planned, before any worker starts:
running against prod is a deliberate choice. A new profile's classification follows its tag
(`prod`: confidential, else internal) unless `--classification` says otherwise.

## Secrets and the keyring

Each secret is one keyring entry: service `debox/<tenant>`, user the profile's id. The id
stays the same when a profile is edited; a name added again after an archive is a new
profile with a new id, so an old entry never answers for it. Archive deletes the entry:
nothing reads an archived profile's secret again (a backup's restore puts secrets back from
its export). If the keyring refuses, the profile is archived anyway and the warning
`SECRET_NOT_DELETED` names the entry to remove with your keyring's tool.

- The keyring comes with main's extra (`uv sync --extra main`).
- macOS: Keychain grants access to the Python binary that stored the item. Recreating
  `.venv` changes that binary, so the next read asks for permission once.
- Linux without a desktop needs a Secret Service (for example `gnome-keyring` with a D-Bus
  session) or another backend (`keyring --list-backends`; set `PYTHON_KEYRING_BACKEND`).
  Without one, keyring uses its fail backend: `vault add --secret` fails with
  `KEYRING_UNAVAILABLE`, and `vault doctor` notes the store as unusable in its report. That is
  a finding (`SECRET_STORE_UNUSABLE`, and `debox doctor` exits 5) only once a profile has a
  secret the store should keep, so a machine whose profiles hold no secret stays clean.
- Windows: the keyring is Credential Manager, which keeps at most 2560 bytes per entry, and
  the secret is stored as UTF-16: 1280 characters, fewer when some take two code units
  (emoji). A longer secret is refused with `SECRET_TOO_LONG` before anything is kept (also
  when a second keyring backend is installed and keyring chains them); debox
  never splits a secret across entries. Key material that long (a private key) belongs in a
  file, not in the keyring.
- A secret with half of a character in it (a broken paste) is refused with
  `SECRET_NOT_TEXT` on every system: type or paste it again.
- Any error the keyring raises (a locked keyring, or Credential Manager's own errors) is
  `KEYRING_UNAVAILABLE`, naming the error's type only, and `vault doctor` reports it as one
  finding.
- Tests never touch the real keychain: `debox.testing.inline_session` gives the vault a
  `MemorySecrets`.

## Testing a profile

`debox vault test erp` dispatches the `probe` operation of the plugin that provides the
profile's platform, as any call with a profile: planned in main (the environment rule, the
secret in the ticket), run in a runtime. The report is `{name, platform, ok, ...}` plus what
the probe adds; a failed connection is the probe's own error and hint. A plugin without a
probe gives `PROBE_MISSING`: check the profile by using it in a call.

## Export and import

```sh
uv run debox vault export --path ~/acme.dbxvault       # asks for a passphrase twice, hidden
uv run debox --tenant other vault import --path ~/acme.dbxvault --dry-run
uv run debox --tenant other vault import --path ~/acme.dbxvault --on-conflict rename
```

**Export** writes every active profile, with its secret, to a **new** file: it never replaces
a file (`FILE_EXISTS`) and refuses a path inside a git worktree (`PATH_IN_SOURCE_TREE`): an
export holds secrets, and git holds source only. The file is written beside its place, then
moved there, readable by its owner only on Linux and macOS. A folder that refuses the write (a
protected or synced folder, a file another program holds open) is `EXPORT_NOT_WRITTEN`, and
nothing is left there. A profile whose keyring entry is gone is exported without its secret
and listed in `needs_secret`. A module (backup) can call `vault.export` without `path` and
gets the encrypted bytes as the call's value, which no run keeps; a person names a file
(`EXPORT_PATH_REQUIRED`).

In a terminal, `vault export` and `vault import` ask for the file when `--path` is left out,
then for the passphrase. Export asks for it twice, as `--passphrase -` typed in a terminal
does: a typo would seal the file with a passphrase nobody knows. After three pairs that differ
it stops with `CONFIRM_MISMATCH` and writes nothing. A passphrase piped in (`--passphrase - <
file`) is read once.

**Import** plans every profile before it writes any:

- A profile the vault would refuse (a bad name, tag, setting or classification, connector
  values its plugin refuses, a platform no plugin provides) is refused on its own, and the
  call is PARTIAL; the rest import. The report's `refused` lists each name and code, and
  each refusal is a warning with its fix.
- A name that exists here is a conflict. Without `--on-conflict` nothing is written and the
  call fails with `PROFILE_EXISTS`, listing the names. `skip` keeps the profile here;
  `rename` imports it as `NAME-2` (`-3`, ... when that is taken); `replace` archives the one
  here and adds the imported one, then deletes the old one's secret from the keyring, as an
  archive does. When the imported one needs a secret the file does not hold, it keeps the
  working secret of the one it replaces; one exported without a secret on purpose replaces
  it with none.
- Each profile goes in as `vault add` adds one (row, secret, artifact); if any step fails,
  that profile is undone, refused, and the others stay. A failed replace brings the old
  profile back.
- A profile exported without the secret it needs (listed in `needs_secret`) keeps saying so:
  `vault show` says `has_secret`, a call that uses it fails with `SECRET_UNAVAILABLE`, and
  `vault doctor` lists it, until you set it: `debox vault edit NAME --secret -`.
- `--dry-run` reports `added`, `renamed`, `replaced`, `skipped`, `refused`, `needs_secret`
  and `conflicts`, and writes nothing.
- A file larger than 10 MiB is refused unread; a file that can't be read (another program
  holds it open, a protected folder) is `IMPORT_NOT_READ`.
- A module passes the bytes it got from `vault.export` as `data` (child-only) instead of a
  path.

An old debox's export (plain JSON, schema version 1, profiles without secrets) imports
without a passphrase: its `params` become settings and its `environment` the tag, and each
profile that had a secret (`rebind_required`) is listed in `needs_secret` (fix: `debox vault
edit NAME --secret -`). A setting that looks like a secret is refused, never dropped
silently; a `local` profile is `PLATFORM_REMOVED` (copy its files into a storage scope
instead: `debox storage copy-in`).

### The export format

```text
DBXVAULT | version 1 | scrypt log2 N, r, p (one byte each) | salt (16 bytes) | nonce (12 bytes)
| AES-256-GCM ciphertext of the document, with its 16-byte tag
```

The key is scrypt (N = 2^17, r = 8, p = 1) of the passphrase (Unicode NFC, UTF-8) and the
salt. The whole 40-byte header is the cipher's associated data, so a changed header fails
like a changed body. A reader accepts version 1, r 8, p 1 and log2 N from 14 to 20 only, and
refuses anything else before it derives a key (`EXPORT_UNSUPPORTED`). A wrong passphrase and
a damaged file are one error, `EXPORT_NOT_DECRYPTED` (AES-GCM can't tell them apart).

The document is JSON: `format` `debox.vault.profiles`, `schema_version` 2, `exported_at`, and
`profiles`, each with `id`, `name`, `platform`, `environment` (the tag), `settings`,
`connector`, `classification`, `secret` (null for none) and `needs_secret`. The `id` is for
backup's restore, which puts each secret back under the profile's id; `vault import` adds new
profiles with new ids and ignores it. A reader ignores fields it
does not know and refuses other schema versions. `cryptography` (main's extra) is imported
only when a file is sealed or opened.

## Doctor

`debox vault doctor` reads, never writes, and never shows a secret. Each finding has its fix:

| Code | What | Fix |
|---|---|---|
| `SECRET_STORE_UNUSABLE` | A profile has a secret, and the keyring can keep none: its backend is keyring's fail or null one, or the one `PYTHON_KEYRING_BACKEND` names does not load. | Install or choose a backend (`keyring --list-backends`, `PYTHON_KEYRING_BACKEND`). |
| `SECRET_UNAVAILABLE` | A profile has a secret, and the keyring has no entry for it. | `debox vault edit NAME --secret -` |
| `PROFILE_PLATFORM_UNOWNED` | No installed plugin provides the profile's platform. | Install the plugin, or `debox vault archive NAME`. |
| `PROFILE_CONNECTOR_INVALID` | The plugin refuses the profile's connector values now (an upgrade). | `debox vault edit NAME --connector KEY=VALUE` (`KEY=null` removes one). |
| `PROFILE_ARTIFACT_MISSING` | The profile has no artifact, so `@last` and completion miss it. | `debox artifacts doctor` |

A keyring that fails to answer (locked) is one finding with its code, not one per profile.
The report's `secret_store` (`usable`, and when it is not, `code`, `why` and `fix`) always
says how the store is, also when no profile has a secret and that is no finding.

## Files

- `handlers.py`: the profile operations, `test`, and the child-only answers.
- `exports.py`: `export` and `import`; `portable.py`: the envelope and the document.
- `doctor.py`: `vault.doctor`.
- `profiles.py`: the rules of a profile (name, settings, tag, environment, variables).
- `catalog.py`: `catalogs/vault.sqlite`, one row per profile, never a secret.
- `store.py`: the `SecretStore` protocol; `types/keyring/store.py`: the OS keyring.
