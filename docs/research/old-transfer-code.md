# The old api, transfer and OWA code: what it did, where it goes, which secrets it used

Research for issue #22 (map #14), 2026-12-09.

**Sources.** Every source is in this repository.
- The old code at commit `dc3289409f21`, the last commit before the rewrite. Read it with
  `git show dc3289409f21:<path>`. Short names used below:
  - `api/x.py` is `src/debox/modules/api/x.py`;
  - `transfer/x.py` is `src/debox/modules/transfer/x.py`, and `http.py`, `sftp.py`,
    `owa.py`, `local.py` are in `src/debox/modules/transfer/types/`;
  - `old/x.py` is `src/debox/x.py` (`connectors.py`, `vault/...`, `queries/...`,
    `handlers/__init__.py`); `old/pyproject.toml` is the root `pyproject.toml`.
- `design:N` is line N of `docs/superpowers/specs/2026-12-08-debox-design.md`.
- `plan:N` is line N of `docs/superpowers/plans/2026-12-07-runtimes-and-plugins.md`.
- `src/...:N` is today's code on this branch.

## Short answer

- The old code had four operations. `api.fetch` ran a saved HTTP request template page by
  page into a scope. `transfer.test`, `transfer.list` and `transfer.fetch` worked over four
  platforms: `local`, `sftp`, `owa` (mail attachments) and `http` (old/handlers/__init__.py:52-57).
- The `http` platform was only the connection for `api.fetch` and `transfer.test`. It could
  not list or fetch files (http.py:243-244). So "transfer covers http" (design:3723) has no
  old code behind it, and it overlaps `httpapi.download`.
- Every profile held exactly one secret, one line of text: a bearer token, a password, an API
  key, an OAuth client secret, an OAuth refresh token, or an SSH key's passphrase. It came from
  the OS keyring or an environment variable (`password_env`). The SSH private key itself was
  never a secret: it stayed a file on disk, named by the `key_file` setting.
- SFTP was strict. A server's key had to match a pinned `host_key_sha256` setting or
  `~/.ssh/known_hosts`. debox never added a key on its own.
- The design ports the operations and their overall shape. It says nothing about sign-in
  methods, TLS checks, host keys or OAuth token rotation. A rotated token can't be saved from
  a runtime under today's one-way ticket.

## What each old thing becomes

"Not covered" means the design and the plan don't mention it. **Bold** marks gaps that look
like they matter.

### api → the httpapi plugin

| Old thing | Old code | New home |
|---|---|---|
| `api.fetch NAME` (S2): run a saved endpoint by name, page by page | api/handlers.py:35-37, 126-149 | `httpapi.fetch_*` (S0) and `httpapi.download` (S1) (design:3707-3708, 3717). They take the request inline (`path`, `method`, `params`, `body`, `paginate`), not a saved name. |
| Endpoint templates: JSON with method, path, query, body, records and pagination, saved with `query.save --engine http` | api/template.py:1-17; old/queries/handlers.py:37, 145-148 | "the request templates are ported" (design:3709-3710), but no operation runs one by name: `query.fetch_*` only child-dispatches db (design:3685-3687). **Not covered: where a template is saved and what runs it.** |
| Methods: GET and POST only | api/template.py:31, 42-44 | `method="GET"` (design:3707). The allowed methods aren't listed. |
| `{{bind}}` values are filled as values, never spliced as text. Path segments are percent-encoded, query values URL-encoded, and a body value that is just `{{name}}` keeps its JSON type | api/template.py:10-12, 63-85 | Not covered. New: a template may name a lookup, planned with `ask lookups.get` (design:3715-3716). |
| `binds` must match the template's names exactly (`BIND_MISMATCH`) | api/handlers.py:143-148 | Not covered for httpapi (query does it for SQL: design:3685-3687). |
| Pagination styles: `none`, `link_header`, `cursor` (`path`, `param`), `offset` (`param`, `limit_param`, `limit`), `page` (`param`, `start`) | api/template.py:12-15, 49-55; api/handlers.py:151-233 | The `paginate=None` param (design:3707). Styles aren't listed. `fetch_many` asks for pages as it needs them, and `fetch_one` asks for the first page only (design:3710-3711). |
| `records`: the dotted path to the record list | api/template.py:15-16, 88-97 | Not named for httpapi. The files `json` option `records` is the same idea (design:2182). |
| Each page is saved raw as `page-0001.json` in a scope, by default `api/<date>/<run>` | api/handlers.py:2-4, 80-82, 172-174; api/cli.py:35 | `fetch_*` returns Arrow and writes nothing. `httpapi.download` writes the response as a file through `FileTarget` (design:3717-3718, 2135-2143). |
| `responses.jsonl`: per page, the status, the URL without its query, the query keys, bytes and SHA-256 | api/handlers.py:176-187 | Not covered. A download's report lists each file's size and SHA-256 (design:2167-2172), but not the HTTP status or the URL. |
| `max_pages` (100) and `max_bytes` (1 GiB) stop a run as `partial` with `TRUNCATED` | api/handlers.py:4-5, 67-68, 90-98, 165-167, 188-189 | `fetch_all` stops at `max_rows` with `TRUNCATED` (design:2075-2076). **No page or byte cap for `download`.** |
| `--ingest --dataset`: then run `file.ingest` over the pages | api/handlers.py:69-70, 100-116 | `fetch_all(to=...)`, through `fetch_targets` (design:3715, 943-944). |
| A page that is not JSON while following a cursor: `NOT_JSON` | api/handlers.py:197-204 | Not covered. |
| (none: the old code read JSON only) | | New: `fetch_*(format=...)` for a CSV, xlsx or parquet response is `download`, then `files.fetch_*` (design:3712-3714). |

### The http connection settings (old `http.py`)

| Old setting or feature | Old code | New home |
|---|---|---|
| `base_url`: http or https, with no user, password or query in it | http.py:253-261 | A profile setting, by the rule that connection details are settings (design:2483-2487). Not named. |
| `auth`: `none`, `bearer`, `basic`, `api_key_header`, `oauth_client` | http.py:3-9, 33, 89-121 | **Not covered.** |
| `user` (basic), `header_name` (default `X-API-Key`), `token_url`, `client_id`, `scope` (OAuth) | http.py:44-48, 265-268 | Not covered (they would be settings). |
| `headers`: extra headers. `Authorization`, `Proxy-Authorization` and `Cookie` are refused there | http.py:34, 269-280 | Not covered. Settings are scalars (design:2438-2439), so it would be JSON text, as before (old/vault/profiles.py:110-112). |
| `verify_tls` (default true). False also needs `allow_insecure_tls` on the run, else `INSECURE_TLS_REFUSED` | http.py:78-81, 281-282; api/handlers.py:72-78 | **Not covered.** |
| `timeout` (30 s) | http.py:52, 286 | `HttpConfig.timeout_s=30` (design:3703). |
| Retries: 5 tries on 429 and 5xx, with backoff, honouring `Retry-After` up to 60 s | http.py:35-36, 146-179 | `HttpConfig.retries=2` (design:3703). `Retry-After` isn't mentioned. |
| `rate_limit_per_s` | http.py:51, 147-151 | Not covered. |
| The sign-in header goes only to `base_url`'s host. A request anywhere else (a `Link` or cursor URL, say) fails `OFF_SITE_URL` | http.py:133-138 | **Not covered.** The plan's `test_secret_header_never_in_report` (plan:1743) tests a different thing. |
| `Accept: application/json`, `User-Agent: debox` | http.py:139-145 | Not covered. |
| `password_env` | http.py:7-9, 289-290 | Gone: the vault is the only source (design:2370-2372). |
| Probe: GET `base_url`. Only 401 or 403 fails; any other HTTP reply counts as reachable | http.py:187-197 | `httpapi.probe(profile)` (design:3706). The pass rule isn't stated. |
| Error codes: `ACCESS_DENIED`, `NOT_FOUND`, `RATE_LIMITED`, `HTTP_ERROR`, `TLS_FAILED`, `TRANSPORT_FAILED` | http.py:200-220 | Not covered. |
| Standard library only; no driver | http.py:246-247 | Same: "HTTP through the standard library as on main" (design:3701-3702). |
| (none) | | New: `HttpConfig.page_size=None` (design:3703). |

### transfer operations

| Old thing | Old code | New home |
|---|---|---|
| `transfer.test` (S1): a probe in stages | transfer/handlers.py:81-112 | `transfer.probe(profile)` (design:3729). `vault.test` dispatches it (design:2387, 2513-2518). |
| `transfer.list` (S1): `location`, `pattern` (a glob) and `since`; files only, sorted; the report shows the first 1000 | transfer/handlers.py:31, 56-78, 115-140; transfer/cli.py:67-70 | `transfer.list(profile, dir="", name=None)` (S0) (design:3730). **`since` is not covered.** A cap isn't stated. |
| `transfer.fetch` (S2): copy the matches into a scope, by default `transfer/<date>/<run>` | transfer/handlers.py:143-243; transfer/cli.py:27 | `transfer.download(profile, dir="", name, +FileTarget)` (S1) (design:3731-3732). |
| Writes `<name>.part`, renamed once whole; `resume` continues a `.part` | transfer/handlers.py:3-4, 245-261 | **Not covered.** Files land in the temp scope and storage moves them (design:2159-2162). |
| `SIZE_MISMATCH` when the bytes differ from the listed size (the `.part` is kept) | transfer/handlers.py:254-260 | **Not covered.** |
| `fetched.jsonl` and `skip_fetched`: skip a file with the same id, size and modified time that is still there | transfer/handlers.py:4-6, 180-192, 215-216, 271-278 | `if_exists="skip"` skips by name only (design:2142). The report lists each file's size and SHA-256 (design:2167-2172). |
| `max_files` (1000) and `max_bytes` (10 GiB): `partial` with `TRUNCATED` | transfer/handlers.py:6-7, 165-166, 194-207 | **Not covered.** |
| Disk budget: refused when free space is below the need plus 512 MiB (`DISK_BUDGET`) | transfer/handlers.py:202, 281-289 | **Not covered.** |
| One file failing doesn't stop the rest; the run is `partial` | transfer/handlers.py:208-214, 221-226 | Not covered. |
| `since`: an age (`7d`) or an ISO date | transfer/handlers.py:317-335 | Not on transfer. `mail.list` has `since` (design:3748). |
| Remote names keep their relative path; folders are walked; links aren't followed | sftp.py:204-226; local.py:85 | A remote name keeps only its last segment, and characters Windows forbids are replaced (design:2153-2156). Walking subfolders and links isn't covered. |
| Transfers only read; nothing is uploaded | transfer/adapter.py:11 | Same: there is no upload operation (design:3727-3734). |
| (none) | | New: the `transfer.fetch_*` shortcut for one file (design:3733-3734). More than one match is `MULTIPLE_FILES` (plan:1759-1761). |

### Platforms

| Old platform | Old code | New home |
|---|---|---|
| `local`: copy from a local folder (`base_dir`) | local.py | Gone. Use `storage.copy_in` (design:3724-3725, 2196-2202). A `local` profile is `PLATFORM_REMOVED` (plan:1762-1763; design:2567). |
| `sftp`: paramiko, the `sftp` extra | sftp.py; old/pyproject.toml:26-28 | The transfer plugin's `transfer[sftp]` feature (design:3723). |
| `http` | http.py | Owned by httpapi (design:3698-3718). Transfer is also said to cover it (design:3723; plan:1749-1750), but the old http type had no lister or fetcher: **nothing to port.** |
| `owa`: Graph, or EWS with exchangelib (the `mail` extra) | owa.py; old/pyproject.toml:29-31 | The mail plugin: `mail` (Graph over HTTP) and `mail[ews]` (exchangelib) (design:3739-3744). |

### sftp settings

| Old setting or feature | Old code | New home |
|---|---|---|
| `host`, `port` (22), `user` | sftp.py:44-46, 307-311 | Profile settings (design:2483-2487). |
| `key_file`: a path; its passphrase is the secret | sftp.py:3-6, 146-150 | Open: Task 30 decides between "a key file named in the profile's settings, or a multi-line secret read" (plan:1764-1768). |
| `host_key_sha256` | sftp.py:8-11, 86-94 | **Not covered.** See "SFTP host keys" below. |
| `base_dir` (default `.`) | sftp.py:49, 67-70 | The `dir` param on each call (design:3730-3731). A default folder in the profile isn't covered. |
| `timeout` (10 s) | sftp.py:50, 311 | "Connector configs as on main (`SftpConfig`, ...)" (design:3726). Main had no `SftpConfig` (only `SftpSettings`, sftp.py:43), so its fields are still to be written. |
| Probe stages: tcp, ssh, host_key, login, list | sftp.py:169-201 | `transfer.probe` (design:3729). The stages aren't covered. |
| Errors: `AUTH_FAILED`, `KEY_LOCKED`, `NOT_FOUND`, `PERMISSION_DENIED`, `TRANSPORT_FAILED`, `HOST_KEY_UNKNOWN`, `HOST_KEY_CHANGED` | sftp.py:89-112, 237-269 | Not covered. |
| Reads 1 MiB chunks with prefetch; resumes from an offset | sftp.py:39, 228-234 | Not covered (and resume is gone, above). |

### owa → the mail plugin

| Old thing | Old code | New home |
|---|---|---|
| `backend`: `graph` (default) or `ews` | owa.py:3-5, 51, 487-489 | The `mail` and `mail[ews]` features (design:3743-3744). |
| Graph settings: `tenant_id`, `client_id`, `mailbox`; `authority` and `graph_url` for national clouds | owa.py:7-8, 48-49, 63-64, 495-501 | **Not covered** (they would be settings). |
| EWS settings: `server`, `user`, `mailbox`; no autodiscover; delegate access | owa.py:9, 263-281, 495-501 | **Not covered** (they would be settings). |
| `auth`: `oauth_client` or `oauth_device` (Graph), `ntlm` (EWS) | owa.py:51, 490-494 | **Not covered.** |
| The folder: `location`, default `inbox`. EWS looks other folders up under "Top of Information Store" | owa.py:12, 297-301, 350 | `folder="Inbox"` (design:3748). |
| `since` and `until` (received time) | owa.py:9-10, 204-206, 305-308, 509-511 | `since` on `mail.list` (design:3748). `until` isn't covered, unless it goes in `query`. |
| `from` (the exact sender, any case) and `subject` (contains, any case) | owa.py:10, 349-354 | Perhaps `query=None` (design:3748-3753). What `query` means isn't stated. |
| `has_attachments` (default true) | owa.py:11, 202-203, 303-304 | Not covered. |
| `pattern`: a glob on attachment names | owa.py:12, 355-361 | The `attachment` pattern on `download` and `fetch_*` (design:3749-3753). |
| `max_messages` (500) | owa.py:11, 219, 234, 310 | **Not covered.** |
| `with_body`: also save `body.html` | owa.py:11, 20, 370-373 | **Not covered.** |
| `message.json` per message: subject, sender, received time, ids, attachment names | owa.py:19-20, 363-369 | **Not covered.** `mail.list` returns the messages as a report (design:3748). |
| One folder per message: `<received date>/<message id hash>/<attachment>` | owa.py:19-20, 362 | Not covered. `to_name` defaults to the attachment's name (design:3750-3751), and `to_dir` knows only the plan's `{date}`, `{time}` and `{run_id}` (design:2146-2150). Two messages with a `report.csv` each then collide, and `if_exists="fail"` refuses the second (design:2142, 2157-2158). |
| Attachment names are cleaned and made unique within a message | owa.py:374-384, 571-573 | Names from outside are untrusted: cleaned, or refused with `INVALID_NAME` (design:2153-2156). |
| Only file attachments (not attached mails or links) | owa.py:236-244, 329 | Not covered. |
| Read-only: nothing is marked read, moved or deleted | owa.py:1, 17 | Same in effect: there is no write operation (design:3745-3753). |
| Probe: sign in, then read one message from the inbox | owa.py:399-416 | `mail.probe(profile)` (design:3747). |
| (none) | | New: download chosen `messages=()` by id (design:3749). |

### Shared by all of them

| Old thing | Old code | New home |
|---|---|---|
| One secret per profile in the OS keyring (service `debox`, user the profile id) | old/vault/secrets.py:1-5 | One keyring entry per profile (service `debox/<tenant>`) (design:2370-2372, 2443-2446). |
| `password_env`: a named environment variable wins over the keyring | old/connectors.py:136-137 | Gone. |
| `vault bind` reads one line (`--stdin`) or a hidden prompt | old/vault/cli.py:70-83, 175-180 | `vault add` / `vault edit --secret` (design:2413-2414, 2488-2497). |
| `vault rotate`: keep a new secret only after the probe passes | old/vault/handlers.py:219-250 | Not covered. `vault.edit --secret` keeps it without a probe (design:2469-2471). |
| A rotated OAuth refresh token is written back to the keyring during the call | old/connectors.py:32-38, 178-180; owa.py:151-153 | **Not covered, and not possible in a runtime today** (see below). |

## Sign-in and secrets, per platform

### HTTP API (the old `http` platform)

| `auth` | How it signs in | The secret | Other settings |
|---|---|---|---|
| `none` | nothing | none | `base_url` |
| `bearer` | header `Authorization: Bearer <secret>` | a token | |
| `basic` | header `Authorization: Basic base64(user:secret)` | a password | `user` |
| `api_key_header` | header `<header_name>: <secret>` | an API key | `header_name` (default `X-API-Key`) |
| `oauth_client` | OAuth 2 client credentials: POST `grant_type=client_credentials`, `client_id`, `client_secret` and an optional `scope` to `token_url`, then `Bearer <access token>` | the client secret | `token_url`, `client_id`, `scope` |

Sources: http.py:89-121, 265-268.
- The access token lived in memory for one run (http.py:83, 106-121).
- The secret only ever went in a header, never in a URL, result or file (http.py:8-9). A
  `base_url` with a query or a user is refused (http.py:260-261), and the header goes only to
  the `base_url` host (http.py:133-138).
- Not supported: an API key in the query string, client certificates (mTLS), digest, NTLM,
  and OAuth on behalf of a person (authorization code or device code).
- Shape: one short line of text in every case.

### HTTP transfer

The old code had none. `transfer.list` and `transfer.fetch` over `http` failed
`UNSUPPORTED_OPERATION` (http.py:243-244; old/connectors.py:150-156). Only
`transfer.test --platform http` worked, and it ran the HTTP API probe. Sign-in and secrets
would be the HTTP API's.

### SFTP

- **Password:** `auth_password(user, secret)` when there is no `key_file` (sftp.py:151-152).
- **Key file:** `PKey.from_path(key_file, passphrase=secret)`, then `auth_publickey`
  (sftp.py:146-150). `~` in the path expands (sftp.py:148). The secret is the key's
  passphrase, or nothing for a key without one.
- Neither: `MISSING_SECRET` (sftp.py:153-158). A `password_env` that isn't set fails at once
  (sftp.py:314-317).
- Not supported: an SSH agent, keyboard-interactive (one-time codes), SSH certificates.
- Shape: one short line. The private key was never held as a secret; it stayed a file.
- Driver: `paramiko>=3.5`, the `sftp` extra (old/pyproject.toml:26-28).

### OWA through Microsoft Graph (`backend=graph`)

- **`oauth_client`** (app-only): client credentials at
  `<authority>/<tenant_id>/oauth2/v2.0/token` with scope
  `https://graph.microsoft.com/.default` (owa.py:111-129). The secret is the app
  registration's client secret. The app needs `Mail.Read` (owa.py:17, 437).
- **`oauth_device`** (a person signs in):
  - The first time, a device-code sign-in on a terminal: it prints Microsoft's message and
    polls until the person has signed in (owa.py:156-187). Outside a terminal it fails
    `SIGN_IN_REQUIRED` (owa.py:157-163).
  - The secret is the refresh token. Each run trades it for an access token, scope
    `offline_access https://graph.microsoft.com/Mail.Read` (owa.py:50, 130-141).
  - When the reply holds a new refresh token, it is written back to the keyring at once,
    never to a file (owa.py:15-16, 151-153; old/connectors.py:178-180).
  - A refused token is `SIGN_IN_EXPIRED`, with the command to sign in again (owa.py:142-149).
- Shape: a client secret is one short line. A refresh token is one line of opaque text; this
  code says nothing about its length.

### OWA through EWS (`backend=ews`, on-premises Exchange)

- NTLM: `exchangelib.Credentials(user, secret)` against `server`, no autodiscover, delegate
  access to `mailbox` (owa.py:263-281). The secret is the user's password.
- Driver: `exchangelib>=5.5`, the `mail` extra (old/pyproject.toml:29-31). The old docstring
  notes that Microsoft retires EWS in Exchange Online from October 2026 (owa.py:4-5); #23
  checks that.

### local

No sign-in and no secret (local.py:113-130).

### What this means for the new vault

- Every old platform used one text secret per profile, and the new vault holds exactly that
  (design:2370-2372, 2419-2422). No old platform needed several secret values: the OAuth
  client id, tenant id, token URL and user name were plain settings.
- No old setting name matches today's secret-name rule (src/debox/core/params.py:30-33), so
  they can all be settings. The design names `token_url` as allowed (design:2432-2434).
- No old secret had more than one line. Holding SSH key material in the vault would be new,
  and it meets the 1280-character Windows limit (design:2456-2459; plan:1764-1768).
- The new vault has no `password_env` and no `rotate` (design:2411-2422).
- The refresh-token write-back has no path. In a runtime the secret is an answer read from
  the ticket (design:2383-2384, 969). A write from a runtime must be planned as a `defer` and
  match its params exactly (design:1190-1195, 1209-1214), and a new token is only known at run
  time. The device sign-in would also fail there: the worker's stderr is copied by main
  (design:1146-1150), so it is probably not a terminal, and the old check needs one
  (owa.py:157).

## SFTP host keys (old policy)

**Verified, never added** (sftp.py:8-11). In order:
1. **A pinned key first.** If the profile has `host_key_sha256`, the server key's fingerprint
   must equal it (sftp.py:86-94). The format is `SHA256:<base64 without padding>`, as
   `ssh-keygen -l` prints it (sftp.py:73-74); a trailing `=` is ignored (sftp.py:87).
2. **Else `~/.ssh/known_hosts`** (sftp.py:38, 95-107). The host is looked up as `host`, or
   `[host]:port` when the port isn't 22 (sftp.py:97). The key type and bytes must match
   (sftp.py:99-101).
3. **An unknown key** fails `HOST_KEY_UNKNOWN` (a permission error). The message gives the
   fingerprint and the fix: confirm it with the server's administrator, then
   `debox vault edit <profile> --param host_key_sha256=<fingerprint>` (sftp.py:81-85,
   108-112).
4. **A different key** fails `HOST_KEY_CHANGED`: "Do not connect until the change is
   explained" (sftp.py:89-94, 102-107).
5. debox never writes `known_hosts` (sftp.py:11). There is no auto-add and no "trust on first
   use".
6. The key is checked before login, so no password or key is sent to an unchecked server (the
   stage order, sftp.py:142-160).
7. Limits: one pinned key per profile, and the system-wide known-hosts file isn't read.

**In the new design** nothing is said about host keys. Two facts help whichever way it goes:
the worker keeps `HOME` and `USERPROFILE` (src/debox/storage/configs.py:20-23), so a runtime
can still find `~/.ssh/known_hosts`; and `host_key_sha256` isn't a secret name
(src/debox/core/params.py:30-33), so it can stay a profile setting.

## What looks like an owner decision

1. **OAuth refresh tokens and device sign-in under the one-way ticket.** The old Graph
   `oauth_device` route signed in on a terminal and wrote rotated refresh tokens back to the
   keyring mid-call. Neither works in a runtime today (see "What this means for the new
   vault"). Options:
   - (a) ship Graph with `oauth_client` only;
   - (b) a main-side sign-in operation for the device flow, plus a new kind of grant that lets
     a runtime replace its profile's secret;
   - (c) main trades the refresh token while planning, saves any new one itself, and puts only
     the short-lived access token in the ticket.

   #27 asks how each secret is entered; writing a secret back from a runtime isn't on the map.
   #28 researches what a runtime may dispatch.
2. **Does transfer need an `http` platform?** The old one couldn't list or fetch, and
   `httpapi.download` already downloads a URL. If both plugins own `http`, `vault.add` checks
   connector values against both owners' configs (design:2474-2481;
   src/debox/dispatch/connectors.py:73-78), and `vault.test` uses only the first owner's probe
   (design:2513-2514). This feeds #24.
3. **Which sign-in methods ship.** HTTP: `bearer`, `basic`, `api_key_header`, `oauth_client`.
   Graph: `oauth_client`, `oauth_device`. EWS: `ntlm`. SFTP: password, key file with an
   optional passphrase. The design names none of them. This feeds #24 and #27 (and #23 for
   whether EWS and NTLM still work).
4. **Security rails the design doesn't mention.** Keep the old strict SFTP host-key policy;
   refuse `verify_tls=false` unless the run allows it; send the sign-in header only to the
   profile's host (`OFF_SITE_URL`). "Ported" may cover these, but they are security policy,
   so they're worth confirming in Tasks 29–31.
5. **SFTP key material.** Already open in plan:1764-1768, #26 and #27. The old answer was a
   key file on disk, named in the settings, with only its passphrase in the keyring.
6. **Builder calls, listed so they aren't lost:** where saved request templates live and what
   runs one by name; download caps (`max_files`, `max_bytes`, the disk budget), `.part`
   resume and the size check; `since` on `transfer.list`; walking subfolders; mail's
   `until`, `from`, `subject`, `has_attachments`, `max_messages`, `with_body`,
   `message.json` and one folder per message (or another way for same-named attachments
   not to collide).
