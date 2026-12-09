# Long secrets in OS keyrings: the real limits, and how to keep a longer secret safe

Research for issue #26 (map #14), 2026-12-09.

**Sources.** Each claim cites its source.
- `design:N` is line N of `docs/superpowers/specs/2026-12-08-debox-design.md`. `src/...:N` is
  today's code on this branch.
- `keyring/...:N` is line N of the `keyring` 25.7.0 wheel, the version `uv.lock` pins
  (`keyring >=25,<26`, resolved to 25.7.0). `win32ctypes/...:N` is `pywin32-ctypes` 0.2.3, the
  version keyring uses on Windows. Both were read from uv's cache of the locked wheels.
- Web pages are linked where they are used. They were read on 2026-12-09.
- Key sizes were measured on this machine with throwaway keys from `ssh-keygen`
  (OpenSSH_9.9p1, OpenSSL 3.2.3). The keys were deleted after measuring.
- No keyring was written to for this note. The macOS and Linux limits come from docs and
  source, not from a test on those systems.

## Short answer

- Only Windows has a small limit. Credential Manager keeps at most 2560 bytes per credential,
  and keyring writes text as UTF-16, so 1280 characters. The macOS Keychain and the Linux
  Secret Service document no size limit anywhere near a key's size.
- keyring 25.7.0 neither checks the size nor splits a value. Splitting has been an open
  request since 2021 and is still not merged. debox already refuses a long secret before
  writing it (`SECRET_TOO_LONG`).
- No RSA private key fits on Windows: the default 3072-bit OpenSSH key is 2602 characters. An
  Ed25519 key (411) or an ECDSA key (748) does fit.
- The usual way out is **envelope encryption**. A small random key lives in the OS keyring,
  and the secret is stored elsewhere, encrypted with it. Electron's `safeStorage` (and VS Code
  through it), the Granted AWS tool, and Microsoft's MSAL and Git Credential Manager (with
  DPAPI files on Windows) all do this in some form. Splitting over several entries is the
  other way. It has no atomic write, and keyring's maintainer has put it off.
- For debox, the closest fit is one random 256-bit key per tenant in the keyring. Each secret
  would be sealed with AES-GCM, which the export already uses, and bound to its profile id. It
  would be a new `SecretStore`, so export, import, restore and `vault.secret` stay as they are.
  The main risk is that the key and the sealed secrets can come apart (another machine, a
  reset keyring). The passphrase-sealed export therefore stays the only way to move or back
  up secrets.

## Limits per backend

| Backend (keyring class) | Real limit | How keyring writes the value | What keyring does at the limit |
|---|---|---|---|
| Windows Credential Manager (`WinVaultKeyring`) | 2560 bytes per credential blob | UTF-16, so 1280 characters (fewer with emoji) | Nothing: `CredWrite` fails, and debox catches it first |
| macOS Keychain (`macOS.Keyring`), the file-based login keychain | None documented | UTF-8 | Nothing to do |
| Secret Service (`SecretService.Keyring`): GNOME Keyring, KWallet, KeePassXC | None in the spec; D-Bus caps a message at 128 MiB | UTF-8 | Nothing to do |
| libsecret (`libsecret.Keyring`) | None documented | A NUL-terminated UTF-8 string | Nothing to do |
| KWallet (`kwallet.DBusKeyring`) | None found | Text over D-Bus | Nothing to do |

### Windows Credential Manager

- **The limit.** Microsoft's `CREDENTIALW` page says `CredentialBlobSize` "cannot be larger
  than CRED_MAX_CREDENTIAL_BLOB_SIZE (5\*512) bytes", so 2560 bytes
  ([CREDENTIALW](https://learn.microsoft.com/en-us/windows/win32/api/wincred/ns-wincred-credentialw)).
  The other limits are large: `TargetName` up to 32767 characters for a generic credential,
  `UserName` 513, and 64 attributes (same page).
- **Why 1280 characters.** keyring passes the value as text (`keyring/backends/Windows.py:136-145`).
  pywin32-ctypes copies it into a wide-character buffer and sends its size without the
  trailing NUL (`win32ctypes/core/ctypes/_authentication.py:57-65`). That is UTF-16LE: two
  bytes for each character, four for a character outside the BMP (an emoji). The keyring
  issue that asks for longer values confirms the 1280-character limit. It also notes that a
  split must count encoded bytes, not characters
  ([jaraco/keyring#540](https://github.com/jaraco/keyring/issues/540), comment of
  2021-11-14).
- **What keyring does.** It does not check the size (`Windows.py:136-145`), and its README
  does not mention the limit. Microsoft does not document which error an oversized blob gets.
  A Go library that also calls `CredWrite` got "The stub received bad data" on every write,
  while a truncated value (about 2500 bytes) was kept anyway
  ([99designs/keyring#99](https://github.com/99designs/keyring/issues/99), 2021-12-18 and
  2022-03-24). zalando/go-keyring refuses anything over 2560 bytes before writing
  ([keyring_windows.go](https://github.com/zalando/go-keyring/blob/master/keyring_windows.go)),
  as debox does (`src/debox/vault/types/keyring/store.py:108-123`).
- **UTF-8 would double it, but keyring can't read it back safely.** The maintainer's preferred
  fix is to write UTF-8 instead of splitting ("my preference would be to migrate to UTF-8",
  [jaraco/keyring#544](https://github.com/jaraco/keyring/pull/544), 2022-02-12). In 25.7.0
  only the reader has moved: it tries UTF-16 first and falls back to UTF-8 with a warning
  (`Windows.py:47-62`). ASCII text such as a PEM key, stored as UTF-8 at an even length,
  always decodes as UTF-16 into other characters (checked: `-----BEGIN` comes back as
  U+2D2D...). So a UTF-8 value written outside keyring would come back as garbage, with no
  error, whenever its length is even.
- **Every write moves the previous entry.** `set_password` first reads the credential named
  after the service. If one is there, it saves it again as `<user>@<service>`, then writes the
  new value under the service name (`Windows.py:123-134`). So one keyring write is up to two
  `CredWrite`s, and they are not atomic together.
- **The entry roams.** keyring writes with `CRED_PERSIST_ENTERPRISE` by default
  (`Windows.py:30-32`). With a roaming profile, such a credential is "visible ... to logon
  sessions for this user on other computers" (`CREDENTIALW`, `Persist`).
- **No keyring over SSH.** `CredWrite` returns `ERROR_NO_SUCH_LOGON_SESSION` in a network
  logon session: "Network logon sessions do not have an associated credential set"
  ([CredWriteW](https://learn.microsoft.com/en-us/windows/win32/api/wincred/nf-wincred-credwritew)).
  Git Credential Manager documents the same thing for SSH
  ([credstores.md](https://github.com/git-ecosystem/git-credential-manager/blob/main/docs/credstores.md)).
- **One credential is replaced in one call.** When a credential with the same name and type
  exists, "the new specified credential replaces the existing one" (CredWriteW, Remarks).
  Nothing makes several credentials change together.

### macOS Keychain

- **Which keychain.** keyring calls `SecItemAdd` and `SecItemCopyMatching` without
  `kSecUseDataProtectionKeychain` (`keyring/backends/macOS/api.py:141-173`). On macOS the
  SecItem API "defaults to targeting the file-based keychain"
  ([TN3137](https://developer.apple.com/documentation/technotes/tn3137-on-mac-keychains)).
  The data protection keychain needs code-signing entitlements authorized by a provisioning
  profile, in an app-like bundle (same note), which a plain Python program doesn't have.
- **No documented limit.** Apple's docs give no maximum item size. Apple's open-source code for
  the *data protection* keychain only logs a warning when an item's secret data is over 32 KiB.
  The comment reads "Many clients store a plist with secret data. Complain only if it exceeds
  32KiB", and the check warns without refusing
  ([SecDbKeychainItemV7.m:51-53, 602-605](https://github.com/apple-oss-distributions/Security/blob/db15acbe6a7f257a859ad9a3bb86097bfe0679d9/keychain/securityd/SecDbKeychainItemV7.m),
  Security-61901.0.87.0.1). That is the other implementation, so it is a hint, not keyring's
  limit. A library maintainer saw an iPhone fail at 1 MB
  ([square/Valet#246](https://github.com/square/Valet/issues/246), 2020-09-14). A PEM key of
  3–4 KB is far below both numbers. This was not tested on a Mac.
- **The 4 KB "macOS limit" is a tool's, not the Keychain's.** go-keyring talks to the
  Keychain through `security -i` and refuses a command line over 4095 bytes, "the longest line
  ... that `security -i` reads whole"
  ([keyring_darwin.go](https://github.com/zalando/go-keyring/blob/master/keyring_darwin.go)).
  Python keyring calls the Security framework directly, so this limit does not apply.
- **Text only.** keyring writes UTF-8 and decodes the data as UTF-8 (`api.py:86-91, 105-108`).
- **A replace is delete-then-add.** `set_generic_password` deletes the item, then adds the new
  one (`api.py:161-173`). If the add fails, the old value is gone.

### Linux: Secret Service, libsecret, KWallet

- **The spec has no limit.** A secret's `value` is an `Array<Byte>`, and the spec names no
  maximum ([Secret Service, Types](https://specifications.freedesktop.org/secret-service/latest/types.html)).
  D-Bus caps a message at 128 MiB and an array at 64 MiB
  ([D-Bus specification](https://dbus.freedesktop.org/doc/dbus-specification.html), "Message
  Format" and "Marshalling containers").
- **SecretService backend** (priority 5): one `CreateItem` call with `replace=True`
  (`keyring/backends/SecretService.py:86-92`). The spec defines `replace` as "Whether to
  replace an item with the same attributes or not"
  ([Collection](https://specifications.freedesktop.org/secret-service/latest/org.freedesktop.Secret.Collection.html)).
  Reads decode UTF-8 (`SecretService.py:77-84`).
- **libsecret backend** (priority 4.8): `Secret.password_store_sync`
  (`keyring/backends/libsecret.py:83-100`). Its password is "a NUL terminated UTF-8 string"
  ([password_store_sync](https://gnome.pages.gitlab.gnome.org/libsecret/func.password_store_sync.html)).
  Binary values need `password_store_binary_sync` (libsecret 0.19), which keyring doesn't use.
- **KWallet backend** (priority 4.9, or 5.1 under KDE): `writePassword` over D-Bus
  (`keyring/backends/kwallet.py:137-142`). No size limit was found in its docs.
- **A host with no Secret Service** (a headless server, a container, WSL) gets keyring's fail
  backend. The vault then reports `SECRET_STORE_UNUSABLE` (design:2590-2605). This has
  nothing to do with size, but no keyring scheme helps there.

### How big the secrets are

Measured with `ssh-keygen` (throwaway keys, no passphrase). The default RSA size is 3072
bits ([ssh-keygen(1)](https://man.openbsd.org/ssh-keygen), `-b`), and new keys are written in
OpenSSH's own format by default (same page, `-m`).

| Key | Characters | Bytes as UTF-16 | Fits Windows (2560 B)? | Would fit as UTF-8 (2560 chars)? |
|---|---|---|---|---|
| Ed25519, OpenSSH format | 411 | 822 | yes | yes |
| ECDSA P-521, OpenSSH format | 748 | 1496 | yes | yes |
| RSA 2048, OpenSSH format | 1831 | 3662 | no | yes |
| RSA 2048, PKCS#8 PEM | 1704 | 3408 | no | yes |
| RSA 3072 (the default), OpenSSH format | 2602 | 5204 | no | no |
| RSA 3072, PKCS#8 PEM | 2484 | 4968 | no | yes |
| RSA 4096, OpenSSH format | 3381 | 6762 | no | no |
| RSA 4096, PKCS#8 PEM | 3268 | 6536 | no | no |

Tokens can also be too long. The keyring issue was opened for JWTs over 1280 characters
(#540), and an `aws login` token hit the same limit (99designs/keyring#99, 2026-11-16). A
few named values (an OAuth client id plus its secret) usually fit, but nothing bounds them.

## The options, and their risks

### 1. Envelope encryption: a key in the keyring, the secret sealed elsewhere

A random 256-bit key goes in the keyring. As base64 it is 44 characters, which fits on
Windows. Each secret is sealed with an AEAD cipher under that key and kept in a file or a
database row.

**Who does this.**
- Electron's `safeStorage`: "Encryption keys are stored for your app in Keychain Access" on
  macOS, and are "generated via DPAPI" on Windows. On Linux they live in kwallet or
  gnome-libsecret. `encryptString` gives the app bytes to store itself
  ([safeStorage](https://www.electronjs.org/docs/latest/api/safe-storage)). VS Code moved its
  `SecretStorage` from keytar, which kept secrets in the OS keyring, to `safeStorage` in 1.80
  ([VS Code 1.80](https://code.visualstudio.com/updates/v1_80)).
- Granted (an AWS sign-in tool built on 99designs/keyring) met the Windows limit with
  `aws login` tokens. Its fix pairs wincred with the file backend: the long token is sealed on
  disk (JWE, A256GCM), and a random password is kept "protected in the keychain"
  (99designs/keyring#99, comment of 2026-11-16).
- A comment on keyring's own issue proposes the same thing: a symmetric key "stored in the
  credentials manager and the ciphertext somewhere else", and notes it belongs outside
  keyring (#540, 2026-02-03).
- Microsoft's MSAL extensions keep the whole token cache in a DPAPI-encrypted file on Windows,
  not in Credential Manager. On macOS and Linux they keep it in the Keychain and libsecret
  ([persistence.py:86-99, 194-216, 248-270](https://github.com/AzureAD/microsoft-authentication-extensions-for-python/blob/2aed3bc0f921cb7e5ed388fa58c76a7b9eb7bf2f/msal_extensions/persistence.py)).
- Git Credential Manager's `dpapi` store keeps credentials as files in
  `%USERPROFILE%\.gcm\dpapi_store`, each with its secret "protected by DPAPI" (credstores.md).
- keyrings.cryptfile keeps every secret in one AES-GCM file, with the key derived by Argon2id
  from a keyring password. The password is typed at a prompt or set in
  `KEYRING_CRYPTFILE_PASSWORD`
  ([README](https://github.com/frispete/keyrings.cryptfile)). Because someone has to supply
  it, it does not suit unattended runs.

**Which primitive.** `cryptography`'s `AESGCM`, which `vault/portable.py:90-96` already uses
(`cryptography` 51.0.1 in `uv.lock`, in main's extra):
- a 32-byte key from `os.urandom` (or `AESGCM.generate_key(256)`), and a fresh random 12-byte
  nonce for every seal. The docs say "NEVER REUSE A NONCE with a key"
  ([AEAD](https://cryptography.io/en/latest/hazmat/primitives/aead/));
- associated data that names the format version, the tenant and the profile id. A sealed
  secret copied onto another profile then fails to open, and the label stays readable
  ("authenticated with the key, but ... not encrypted", same page);
- with random nonces, NIST allows at most 2^32 seals per key ("shall not exceed 2^32",
  [SP 800-38D](https://nvlpubs.nist.gov/nistpubs/Legacy/SP/nistspecialpublication800-38d.pdf),
  §8.3). A tenant's secret writes come nowhere near that.

Alternatives:
- `AESGCMSIV` (RFC 8452, cryptography 42.0.0 and later) also survives a repeated nonce. It
  needs an OpenSSL that has it (AEAD page).
- `ChaCha20Poly1305` is equivalent, with a 32-byte key and a 12-byte nonce.
- `Fernet` is simpler: AES-128-CBC with HMAC-SHA256. But it takes no associated data, and "The
  encrypted message contains the current time when it was generated in plaintext"
  ([Fernet](https://cryptography.io/en/latest/fernet/)). It fits less well.

**Variants.**
- *One key per tenant.* One keyring entry per tenant. A secret edit changes only the sealed
  copy.
- *One key per profile.* One keyring entry per profile, as today, holding that profile's key.
  The sealed copy lives elsewhere.
- *Hybrid.* Short secrets stay in the keyring as today, and only long ones are sealed.

**Risks.**
- **Two stores can't change together.** With one key per tenant, an edit writes only the
  sealed copy. That is one atomic step (a staged file and `os.replace`, or one SQLite
  transaction), and the keyring is written once per tenant. With one key per profile, every
  edit writes both the keyring and the sealed copy. A crash between the two leaves a key that
  doesn't open the copy, unless writes are versioned (write the new pair, then switch).
- **The key and the sealed secrets can come apart.** Copying `DEBOX_HOME`, or restoring a
  backup, onto another machine brings the sealed secrets without their key. Resetting the
  keyring (a forgotten macOS login password, a new GNOME keyring) loses the key. With one key
  per tenant, that loses every sealed secret of the tenant at once. Today it loses every entry
  too, so the end state is the same. A roaming Windows entry (`CRED_PERSIST_ENTERPRISE`) can
  even move the key without the files.
- **Backups.** A sealed secret in a backup is safe as long as the backup doesn't also hold the
  key in the clear.
- **Deleting.** With one key per tenant, archiving a profile must delete its sealed copy.
  SQLite leaves deleted content in the file unless `secure_delete` is on or `VACUUM` runs
  ([PRAGMA secure_delete](https://www.sqlite.org/pragma.html#pragma_secure_delete)). Older
  backups keep it too, readable only with the key. With one key per profile, deleting the
  keyring entry makes every leftover copy unreadable (crypto-erase).
- **Rotating the key** means sealing every secret again. To survive a failure halfway, write
  the new key under a new name first, re-seal, switch, then delete the old key.
- **The length shows.** AEAD hides the content, not the size, so a sealed RSA key looks like
  an RSA key. Padding fixes that if it matters.
- **Windows' own alternative.** DPAPI (`CryptProtectData`) needs no keyring entry and no small
  limit. But "only a user with the same logon credential ... can decrypt the data", and
  "decryption usually can only be done on the computer where the data was encrypted", except
  with a roaming profile
  ([CryptProtectData](https://learn.microsoft.com/en-us/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata)).
  So it has the same other-machine risk, and it is Windows-only code.

### 2. Split a secret over several keyring entries

Chunks go under names such as `<id>#0`, `<id>#1` and so on, with a count or manifest kept in a
first entry.

**Who does this.** Only proposals so far:
- keyring's maintainer welcomed it, asking for a naming scheme that doesn't clash with the
  `<user>@<service>` one and a safe upgrade path (#540, 2021-11-09). On the PR he later wrote
  "let's defer sharding for as long as possible" (#544, 2021-11-28). He also called it "the
  safest approach, though ... less elegant than transitioning to UTF-8" (2022-02-12). The PR
  was closed unmerged that day.
- An open PR, with no review yet, splits values over 2000 bytes into `service::shard::N`
  entries and marks the first one `::SHARDED::<count>`
  ([jaraco/keyring#763](https://github.com/jaraco/keyring/pull/763), 2026-07-30).
- 99designs/keyring#99 asked whether that library should split values. Nothing was done.

**Risks.**
- **No atomic write.** Each chunk is its own `CredWrite`. A failure after k chunks leaves new
  and old chunks mixed. Without a digest or a generation number, a mix can decode into a wrong
  secret with no error.
- **Two writes per chunk** on Windows, because keyring re-saves the previous entry each time
  (`Windows.py:123-134`).
- **Leftovers.** keyring can't list entries (`keyring/backend.py:125-181`: get, set, delete
  and get_credential only), so the manifest is the only way to find stale chunks after a
  shorter secret replaces a longer one.
- **Counting.** Chunks must be measured in UTF-16 bytes, not characters (#540).
- **Clutter.** Each chunk shows in Credential Manager's window, and deleting one there breaks
  the secret.
- **A format only Windows needs.** macOS and Linux have no small limit, so the split format
  exists for one OS.
- It does nothing for a host with no keyring.

### 3. Other ways, and why they help less

- **Write UTF-8 on Windows.** That gives 2560 ASCII characters. It is still too small for an
  RSA 3072 OpenSSH key or any RSA 4096 key (table above). It needs a writer outside keyring,
  and keyring's reader can misread the value (see Windows above).
- **Compress.** A PEM key is already base64. An RSA 4096 key is about 2.4 KB even as raw DER
  bytes, and keyring stores text, so it still doesn't fit.
- **Smaller keys.** An Ed25519 key fits (411 characters). It is worth recommending, but it
  doesn't help with a server that needs RSA, or with long tokens.
- **A passphrase-protected file** (keyrings.cryptfile). It needs the passphrase at every
  start, so it doesn't suit unattended runs.
- **A key file named in settings.** The owner ruled this out: every secret comes from the
  vault (#16).
- **Plaintext files.** Git Credential Manager's plaintext store warns: "Secrets and credentials
  are stored in plaintext files _without any security_!" (credstores.md). Not an option.

## How each fits debox's vault

- **The seam already exists.** Every read and write of a secret goes through `SecretStore`
  (`get`, `set`, `delete`, `unusable`; `src/debox/vault/store.py:18-38`). The handlers
  (`src/debox/vault/handlers.py:211, 265, 287, 330, 494-503`) and the export and import
  (`src/debox/vault/exports.py:91, 391`) only call the store. An envelope store would be a new
  `SecretStore` that keeps its key through `KeyringStore`. Callers still see plain text, so
  `vault.secret`, `vault.export`, `vault.import` and backup's restore need no change.
  `SECRET_TOO_LONG` goes away. Splitting could hide behind the same seam, inside
  `KeyringStore`, with the risks above.
- **The key's entry name.** A keyring user such as `vault-key` under `debox/<tenant>` can't
  collide with a profile, whose key is a 26-character upper-case ULID
  (`src/debox/core/ids.py:12-28`).
- **Where the sealed copies live.**
  - *A table in `catalogs/vault.sqlite`* (profile id, nonce, ciphertext). The profile row and
    its sealed secret change in one transaction. Today `vault.add` and `vault.edit` undo the
    row and the keyring by hand (design:2467-2473, `handlers.py:248-290, 488-506`). Backup's
    SQLite copy also takes the sealed secrets with it. But the vault's code says its catalog
    holds "never a secret" (`src/debox/vault/catalog.py:1`, `store.py:3`), so this changes a rule.
  - *One file per profile under `tenants/<t>/`*, staged and moved into place with
    `os.replace`. The catalog rule stays, but the row and the file can't change together, and
    the folder needs a home in storage's scope rules.
- **Export.** No change. It reads plain text through the store and seals it with the
  passphrase (design:2523-2558). Its 10 MiB import cap (`portable.py:50`) holds thousands of
  PEM keys.
- **Backup and restore** (design:2606-2614, 4212-4226). A backup copies the catalogs and the
  passphrase-sealed export, and restore writes each secret back by id through the store.
  - With sealed copies in `vault.sqlite`, a restore on the same machine works even before
    that step. On a new machine the copied ciphertext can't be opened (no key), and the
    restore's writes seal each secret again under the new key. So restore must still write
    every secret from the export.
  - On a new machine, a profile the restore doesn't write keeps a sealed copy no key opens.
    That must read as `SECRET_UNAVAILABLE` (a failed decrypt is "unavailable", never a
    crash), and `vault doctor` must list it.
  - The tenant key should not go into a backup in the clear. If a backup carries it at all,
    it belongs inside the passphrase-sealed export.
- **Doctor** (design:2590-2605) gains two findings: sealed secrets but no key, and a sealed
  secret the key doesn't open.
- **Archive** (design:2446-2452) deletes the sealed copy instead of the keyring entry. Turn
  `secure_delete` on for that catalog if the bytes must not linger.
- **A mismatch today.** A long secret added on macOS or Linux exports fine, but `vault.import`
  on Windows refuses it with `SECRET_TOO_LONG` (design:2456-2459). The import goes through
  `store.set`. An envelope store removes the mismatch.
- **Uniform or hybrid.**
  - *Uniform*: every secret sealed, and the keyring holds one key per tenant. One code path on
    every OS. It needs a one-time move of today's entries (read, seal, delete), which must be
    safe to run again after a failure.
  - *Hybrid*: today's entries stay as they are. But there are two paths, and each profile
    needs a flag that says where its secret is.
- **Several named values** (an OAuth client id and secret) can be one sealed secret, for
  example a JSON object, once size stops mattering. The shape `vault.secret` returns, and how a
  multi-line PEM is entered (`--secret -` reads one line), are #27's questions.
- **Not solved by any option.** A host with no usable keyring: headless Linux, containers, or
  Windows reached over SSH (no credential set). Envelope encryption still needs a key store.

## What looks like an owner decision

1. **Envelope or split?** This note favours the envelope: it is uniform across OSes, it is the
   pattern well-known tools use, and edits are atomic with one key per tenant. (#27)
2. **One key per tenant or per profile?** Per tenant gives atomic edits and one keyring write.
   Per profile gives crypto-erase on archive. (#27)
3. **Sealed copies in `vault.sqlite` or in files?** The first changes the "catalog never holds
   a secret" rule. (#27)
4. **Uniform or hybrid, and the move of today's entries.** (#27)
5. **Does a backup carry the tenant key**, sealed inside the export, or only the secrets, as
   now? Not yet a ticket.
6. **Should the vault's entries roam?** keyring's Windows default is `CRED_PERSIST_ENTERPRISE`.
   `LOCAL_MACHINE` keeps the key on the machine that holds `DEBOX_HOME`. Not yet a ticket.
7. **Where do secrets come from on a host with no keyring** (headless Linux, a container,
   Windows over SSH), now that every secret must come from the vault? Not yet a ticket.
