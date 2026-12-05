# debox-kit: the instant toolkit

Small, self-contained scripts for quick checks, such as "can I log in to this Oracle database,
and what can my account do?". Each tool is one folder with exactly three files:

```
oracle/
  .env            settings, with placeholders
  oracle.py       the script
  pyproject.toml  its dependencies, plus [tool.kit] metadata
```

`kit` lists, shows and fetches them as ready-to-copy zips. It needs nothing from debox. debox
offers the same commands as `debox toolkit list|show|fetch`.

## Quick start

From the repository:

```sh
uv run --project toolkit kit list
uv run --project toolkit kit show oracle
uv run --project toolkit kit fetch oracle          # writes ./dist/oracle-slim.zip
```

Or install `kit` once and use it from any folder:

```sh
uv tool install ./toolkit
kit fetch oracle
```

Inside a debox checkout, `kit` uses that checkout's `toolkit/tools/`. Anywhere else, it uses
the copy installed with it. `kit list` says which one, and `--tools-dir` picks a folder.

Then copy the zip to the machine, unzip it, fill in `.env` and run it.

## Modes

| Mode | `kit fetch oracle ...` | The machine needs | Run with |
|---|---|---|---|
| slim (default) | | Python 3.12+, uv, internet | `uv run oracle.py` |
| box | `--mode box --target linux\|windows` | internet | `./run.sh` or `run.cmd` |
| package | `--mode package --target linux\|windows` | nothing (offline) | `./run.sh` or `run.cmd` |

- **box** carries the uv binary. On the first run uv downloads its own Python 3.12 and the
  packages into the folder (`.python/`, `.uv-cache/`, `.venv/`) and never uses a Python
  already on the machine.
- **package** carries uv, a standalone Python 3.12 and the dependency wheels. On the first run
  uv builds `.venv` from them in a few seconds, with no network.
- `--target` defaults to the current OS (Linux or Windows). On macOS, box and package need it.
- Linux bundles need glibc 2.17 or newer (RHEL 7 and later). Alpine (musl) is not supported.
  Unzip Linux bundles with `unzip` or `tar`, which keep the symlinks inside them.
- Building box and package zips downloads uv, Python and wheels once, then caches them in
  `~/.cache/debox-kit` (`%LOCALAPPDATA%\debox-kit\cache` on Windows, or `DEBOX_KIT_CACHE`).

### Oracle Instant Client (`--with-client`)

Some Oracle setups need the driver's thick mode: databases older than 12.1, servers that
require native network encryption or checksumming, and accounts with 10G password verifiers.
`kit fetch oracle --mode package --with-client` adds Oracle Instant Client Basic Light (about
80 MB) in `instantclient/`. To use it, uncomment the two lines at the end of `.env`:

```
ORACLE_MODE=thick
ORACLE_CLIENT_LIB_DIR=./instantclient
```

`run.sh` puts the bundled client on `LD_LIBRARY_PATH`. Linux also needs the system library
`libaio` (package `libaio1`, or `libaio1t64` on Ubuntu 24.04, where `libaio.so.1t64` must be
linked to `libaio.so.1`). Instant Client is under Oracle's own licence, which `kit` shows the
first time it downloads it. The licence file is in the bundle.

### Proxies and mirrors

uv reads these from the environment, and the run wrappers pass the environment through:
`HTTPS_PROXY`, `UV_INDEX_URL` (an internal package mirror), `UV_PYTHON_INSTALL_MIRROR`,
`SSL_CERT_FILE` and `UV_NATIVE_TLS`. The same variables work when `kit` builds bundles.

## Settings are never shipped filled in

`kit fetch` refuses to build if a tool's `.env` has anything other than empty values or
`<placeholders>`, so real credentials cannot end up in a zip or in Git. Try a tool in an
unzipped copy, never by editing the files under `toolkit/tools/`. Each zip records the commit
it was built from in its archive comment (`unzip -z`), and `kit fetch` warns when the tool has
uncommitted changes.

## The Oracle check

```sh
uv run oracle.py            # settings, network, login, select 1 from dual, server version
uv run oracle.py --info     # plus user, schema, container, service, character set, account
uv run oracle.py --perms    # plus roles, system and object privileges, tablespace quotas
uv run oracle.py --all      # both
uv run oracle.py --json     # the same as JSON on stdout
```

`SHOW_INFO=1` and `SHOW_PERMISSIONS=1` in `.env` act like `--info` and `--perms`. Views the
account cannot see print "not visible" and do not fail the run. The password is never printed.
Relative folders in `.env` are relative to the script's folder.

| Exit | Meaning | Examples |
|---|---|---|
| 0 | ok (warnings allowed) | ORA-28002 password expires soon |
| 1 | network or other failure | ORA-12541, ORA-12170, DPY-6005, TCP refused or timed out |
| 2 | invalid settings | placeholders left, ORA-12514 / ORA-12505 wrong service or SID, ORA-12154 alias |
| 3 | login or permission | ORA-01017, ORA-28000, ORA-28001, ORA-01045 |
| 4 | driver, or needs thick mode | driver missing, DPY-3010, DPY-3001, DPY-3015, DPI-1047 |

Each error prints a hint that says what to change.

## Adding a tool

1. Create `toolkit/tools/<name>/` with `.env`, one script and `pyproject.toml`, nothing else.
2. In `pyproject.toml`, list the script's dependencies and add:

   ```toml
   [tool.uv]
   package = false

   [tool.kit]
   title = "..."
   summary = "..."
   engine = "..."
   script = "<name>.py"
   tags = ["..."]
   ```

3. Keep the script standard-library plus its declared dependencies. It must not import
   `debox` or `debox_kit`. Load `.env` yourself, like `oracle.py` does.
4. Put only empty values or `<placeholders>` in `.env`, with a comment above each key.
5. Add tests under `toolkit/tests/` and run `cd toolkit && uv run pytest`.
