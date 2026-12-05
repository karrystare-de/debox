# Instant Toolkit Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build `debox-kit`, a standalone package with self-contained check scripts (Oracle first) and a `kit` CLI that lists, shows and fetches them as slim, box or package zips, plus thin debox handlers for the same operations.

**Architecture:** `toolkit/` is its own Python package with no runtime dependencies. A library facade (`debox_kit.api`) does all the work; the `kit` CLI and the debox `toolkit.*` handlers are both thin layers over it. Tool folders (`toolkit/tools/<name>/`) are three files each and never import anything from the package. Runtime downloads (uv, Python, wheels, Instant Client) sit behind a `RuntimeProvider` protocol so tests never touch the network.

**Tech Stack:** Python 3.12 standard library (argparse, zipfile, tomllib, urllib, subprocess), hatchling, uv, python-oracledb (tool script only), pytest, ruff.

**Spec:** `docs/superpowers/specs/2026-12-05-instant-toolkit-design.md` (merged in PR 28). Read it before starting; this plan argues from it.

## Global Constraints

- Python `>=3.12,<3.13` for `debox-kit`; tool scripts declare `requires-python = ">=3.12"`.
- `debox-kit` has **no runtime dependencies** (`dependencies = []`). Dev group: `pytest>=8`, `ruff>=0.8`.
- A tool folder contains exactly `.env`, its script and `pyproject.toml` (ignore `__pycache__/`, `.venv/`, `.python/`, `.uv-cache/` when checking).
- Tool scripts import only the standard library and their declared dependencies; never `debox` or `debox_kit`.
- Modes: `slim`, `box`, `package`. Targets: `linux` (`x86_64-unknown-linux-gnu`, glibc 2.17+, wheels for `manylinux2014_x86_64`) and `windows` (`x86_64-pc-windows-msvc`, wheels for `win_amd64`).
- Zip names: `<tool>-slim.zip`; `<tool>-<mode>-<target>.zip` for box and package. One top folder `<tool>/` inside.
- Defaults: mode `slim`, target = current OS, out dir `./dist` relative to the current directory.
- `.env` placeholder = empty value or a value matching `^<[^<>]+>$`. Fetch refuses any other value.
- Exit codes (both `kit` and the Oracle script) follow debox: 0 ok, 1 execution/network, 2 invalid input/settings, 3 auth/permission, 4 driver/unsupported.
- Passwords and connection strings never appear in output or error messages.
- debox rule: every debox call goes through the Dispatcher; handlers subclass `debox.runtime.Handler` with `on_init`/`on_handle`/`on_shutdown`. Only unit tests drive handlers directly.
- Git holds source only. Never commit zips, downloaded runtimes or caches. `dist/` is already git-ignored.
- Repo checks: `uv run ruff check . && uv run ruff format --check .` at the root (lints `toolkit/` too). Toolkit tests: `cd toolkit && uv run pytest`. debox tests: `uv run pytest -m "not integration"`.
- Commit messages end with the session attribution lines from the repo's current instructions.

## Review Focus

1. **A filled-in `.env` in the repo copy** (someone tested in place). Expected: fetch refuses with `ENV_NOT_PLACEHOLDER` naming the keys, never the values. Test: Task 4 `test_build_refuses_real_values`.
2. **Passwords with special characters (`@`, `/`, `"`, `#`) and quoted `.env` values.** Expected: parsed verbatim, never echoed, scrubbed from driver errors. Test: Task 2 `test_load_env_quotes_and_hash`, `test_classify_scrubs_password`.
3. **Running fetch on macOS (a dev machine outside the target list) without `--target`.** Expected: slim works (no target), box/package fail with `TARGET_REQUIRED`, exit 2. Test: Task 4 `test_default_target_on_unsupported_os`.
4. **Unzipped path containing spaces (Windows `C:\Users\Nguyen Van A\...`).** Expected: `run.cmd`/`run.sh` quote every path. Test: Task 6 `test_wrappers_quote_paths`.
5. **Info/permission queries denied for a minimal account.** Expected: each prints "not visible", exit stays 0. Test: Task 3 `test_info_denied_views_are_not_fatal` and the integration test with `DEBOX_MINIMAL`.

---

## File Structure

```
toolkit/
  pyproject.toml                    # Task 1
  README.md                         # Task 9
  src/debox_kit/
    __init__.py                     # Task 1: __version__
    errors.py                       # Task 1: KitError hierarchy
    catalog.py                      # Task 1: tool discovery + metadata + env entries
    bundle.py                       # Task 4 (slim), Task 6 (box/package)
    runtimes.py                     # Task 5
    api.py                          # Task 7: facade used by CLI and debox
    cli.py                          # Task 7
  tools/oracle/
    .env                            # Task 2
    oracle.py                       # Tasks 2-3
    pyproject.toml                  # Task 2
  tests/
    conftest.py                     # Task 1: make_tool fixture
    test_catalog.py                 # Task 1
    test_oracle_script.py           # Tasks 2-3
    test_bundle_slim.py             # Task 4
    test_runtimes.py                # Task 5
    test_bundle_runtime_modes.py    # Task 6
    test_cli.py                     # Task 7
src/debox/toolkit/
  __init__.py, handlers.py, cli.py  # Task 8
tests/unit/test_toolkit_handlers.py # Task 8
tests/integration/oracle/test_toolkit_oracle_script.py  # Task 3
.github/workflows/ci.yml, oracle.yml                    # Task 9
```

---

### Task 1: Package skeleton and tool catalog

**Files:**
- Create: `toolkit/pyproject.toml`, `toolkit/src/debox_kit/__init__.py`, `toolkit/src/debox_kit/errors.py`, `toolkit/src/debox_kit/catalog.py`
- Test: `toolkit/tests/conftest.py`, `toolkit/tests/test_catalog.py`

**Interfaces:**
- Produces (`errors.py`):
  - `class KitError(Exception)`: `__init__(self, code: str, message: str)`, attrs `code`, `message`, class attr `exit_code: int`.
  - `class InvalidInput(KitError)` (`exit_code = 2`), `class ExecutionFailed(KitError)` (`exit_code = 1`).
- Produces (`catalog.py`):
  - `@dataclass(frozen=True) class Tool`: `name: str, path: Path, title: str, summary: str, engine: str, script: str, tags: tuple[str, ...], client: str | None, dependencies: tuple[str, ...]`.
  - `@dataclass(frozen=True) class ToolsSource`: `path: Path, origin: Literal["override", "checkout", "installed"]`.
  - `@dataclass(frozen=True) class EnvEntry`: `key: str, value: str, comment: str` (comment = the `#` lines directly above the key, joined with spaces, `#` stripped).
  - `find_tools_dir(*, override: Path | None = None, cwd: Path | None = None) -> ToolsSource`
  - `list_tools(source: ToolsSource) -> list[Tool]` (sorted by name)
  - `get_tool(source: ToolsSource, name: str) -> Tool`
  - `env_entries(tool: Tool) -> list[EnvEntry]`
  - `is_placeholder(value: str) -> bool`

- [ ] **Step 1: Create `toolkit/pyproject.toml`**

Project `debox-kit`, version `0.1.0`, `requires-python = ">=3.12,<3.13"`, `dependencies = []`, script `kit = "debox_kit.cli:main"`, dev group `pytest>=8`, `ruff>=0.8`. Hatchling wheel: `packages = ["src/debox_kit"]` and `[tool.hatch.build.targets.wheel.force-include] "tools" = "debox_kit/tools"`. Pytest `testpaths = ["tests"]`, markers `integration`, `oracle` (same text as the root). Run `cd toolkit && uv lock` and commit `toolkit/uv.lock`.

- [ ] **Step 2: Write the failing tests** in `toolkit/tests/test_catalog.py`, with a `make_tool(tmp_path, name="demo", files=None, kit=None) -> Path` fixture in `conftest.py` that writes a valid three-file tool under `tmp_path/"tools"/name`.

```python
def test_list_tools_reads_tool_kit_metadata(make_tool, tmp_path):
    make_tool(kit={"title": "Demo", "summary": "S", "engine": "demo", "script": "demo.py", "tags": ["x"]})
    tools = list_tools(ToolsSource(tmp_path / "tools", "override"))
    assert [(t.name, t.title, t.script, t.tags) for t in tools] == [("demo", "Demo", "demo.py", ("x",))]

def test_get_tool_unknown_raises_invalid_input(tmp_path):
    with pytest.raises(InvalidInput) as e:
        get_tool(ToolsSource(tmp_path, "override"), "nope")
    assert e.value.code == "UNKNOWN_TOOL" and e.value.exit_code == 2

def test_tool_with_extra_file_is_rejected(make_tool, tmp_path):
    make_tool(files={"notes.txt": "x"})
    with pytest.raises(InvalidInput) as e:
        list_tools(ToolsSource(tmp_path / "tools", "override"))
    assert e.value.code == "BAD_TOOL" and "notes.txt" in e.value.message

def test_ignored_dirs_do_not_count(make_tool, tmp_path):
    p = make_tool(); (p / "__pycache__").mkdir(); (p / ".venv").mkdir()
    assert len(list_tools(ToolsSource(tmp_path / "tools", "override"))) == 1

def test_env_entries_keep_comments(make_tool, tmp_path):
    make_tool(files={".env": "# Database user\n# (case-sensitive)\nDB_USER=<user>\nEMPTY=\n"})
    t = get_tool(ToolsSource(tmp_path / "tools", "override"), "demo")
    assert env_entries(t) == [EnvEntry("DB_USER", "<user>", "Database user (case-sensitive)"), EnvEntry("EMPTY", "", "")]

@pytest.mark.parametrize("value,ok", [("", True), ("<user>", True), ("<a b>", True), ("scott", False), ("<a<b>", False), ("tiger>", False)])
def test_is_placeholder(value, ok):
    assert is_placeholder(value) is ok

def test_find_tools_dir_prefers_override_then_checkout(tmp_path):
    repo = tmp_path / "repo"; (repo / "toolkit" / "tools").mkdir(parents=True)
    (repo / "toolkit" / "pyproject.toml").write_text('[project]\nname = "debox-kit"\n')
    assert find_tools_dir(cwd=repo / "toolkit" / "tools").origin == "checkout"
    assert find_tools_dir(override=tmp_path, cwd=repo).origin == "override"

def test_find_tools_dir_falls_back_to_installed(tmp_path):
    src = find_tools_dir(cwd=tmp_path)
    assert src.origin == "installed" and (src.path / "oracle").is_dir()

def test_committed_tools_have_placeholder_env_only():
    src = find_tools_dir(cwd=Path(__file__).parent)
    for tool in list_tools(src):
        bad = [e.key for e in env_entries(tool) if not is_placeholder(e.value)]
        assert bad == [], f"{tool.name}: real values in .env for {bad}"
```

The last two tests need `tools/oracle`, which Task 2 adds. They stay failing until then; do not mark them xfail. Say so in the Task 1 commit message.

- [ ] **Step 3: Run tests to verify they fail**

Run: `cd toolkit && uv run pytest tests/test_catalog.py -v`
Expected: FAIL with `ModuleNotFoundError: debox_kit.catalog`.

- [ ] **Step 4: Implement `errors.py` and `catalog.py`**

`find_tools_dir` order: `override` if given; else walk up from `cwd` (default `Path.cwd()`) looking for a directory that has `toolkit/pyproject.toml` whose `[project].name == "debox-kit"` and a `toolkit/tools/` dir (also accept being inside `toolkit/` itself); else installed: `importlib.resources.files("debox_kit") / "tools"` if it is a directory, else `Path(debox_kit.__file__).parents[2] / "tools"` (editable/source install). Metadata is read with `tomllib` from `[tool.kit]` (`title`, `summary`, `engine`, `script`, `tags` default `[]`, `client` default None) and `[project].dependencies`. Missing `[tool.kit]` or missing `script` file → `InvalidInput("BAD_TOOL", ...)`. `.env` parsing for `env_entries` handles `KEY=VALUE`, `export KEY=VALUE`, single/double quoted values, blank lines reset the pending comment.

- [ ] **Step 5: Run tests** — `cd toolkit && uv run pytest tests/test_catalog.py -v`. Expected: all pass except the two that need `tools/oracle` (`test_find_tools_dir_falls_back_to_installed`, `test_committed_tools_have_placeholder_env_only`), which fail on the missing tool.

- [ ] **Step 6: Commit** — `git add toolkit && git commit -m "Add debox-kit package skeleton and tool catalog"`

---

### Task 2: Oracle tool — files, settings and error classification

**Files:**
- Create: `toolkit/tools/oracle/.env`, `toolkit/tools/oracle/pyproject.toml`, `toolkit/tools/oracle/oracle.py`
- Test: `toolkit/tests/test_oracle_script.py`

**Interfaces:**
- Consumes: nothing from `debox_kit` (the script is standalone). Tests import it by path: `importlib.util.spec_from_file_location("oracle_tool", TOOLS / "oracle" / "oracle.py")`.
- Produces (in `oracle.py`):
  - `class CheckError(Exception)`: `__init__(self, code: str, exit_code: int, message: str, hint: str = "")`.
  - `load_env(path: Path, environ: MutableMapping[str, str]) -> None` — sets keys not already in `environ`.
  - `@dataclass(frozen=True) class Settings`: `user, password, dsn: str; host: str | None; port: int | None; mode: Literal["thin", "thick"]; client_lib_dir, config_dir, wallet_dir, wallet_password, privilege: str | None; timeout: float`.
  - `read_settings(env: Mapping[str, str]) -> Settings`
  - `classify(exc: BaseException, password: str | None) -> CheckError`

- [ ] **Step 1: Write the tool files**

`pyproject.toml`: `[project] name = "kit-oracle"`, `version = "0.1.0"`, `requires-python = ">=3.12"`, `dependencies = ["oracledb>=3.4"]`; `[tool.uv] package = false`; `[tool.kit]` exactly as in the spec (`title = "Oracle connection check"`, `summary = "Log in, select 1 from dual, print account info and permissions."`, `engine = "oracle"`, `script = "oracle.py"`, `tags = ["database", "connection"]`, `client = "oracle-instantclient"`).

`.env`: every key from the spec section "Oracle script" with a comment line above it. `ORACLE_USER=<user>`, `ORACLE_PASSWORD=<password>`, `ORACLE_DSN=<host:port/service or TNS alias>`; all optional keys empty; `ORACLE_MODE=` with comment "thin (default) or thick"; `ORACLE_TIMEOUT=` with comment "seconds, default 10".

- [ ] **Step 2: Write the failing tests**

```python
def test_load_env_real_environment_wins(tmp_path):
    p = tmp_path / ".env"; p.write_text("A=1\nB=2\n"); env = {"A": "x"}
    oracle.load_env(p, env); assert env == {"A": "x", "B": "2"}

def test_load_env_quotes_and_hash(tmp_path):
    p = tmp_path / ".env"; p.write_text('P="p@ss/w#rd"\nQ=\'a b\'\nR=v # note\n')
    env = {}; oracle.load_env(p, env)
    assert env == {"P": "p@ss/w#rd", "Q": "a b", "R": "v"}

def test_read_settings_split_form_builds_dsn():
    s = oracle.read_settings({"ORACLE_USER": "u", "ORACLE_PASSWORD": "p", "ORACLE_HOST": "h", "ORACLE_PORT": "1522", "ORACLE_SERVICE": "svc"})
    assert (s.dsn, s.host, s.port, s.mode, s.timeout) == ("h:1522/svc", "h", 1522, "thin", 10.0)

def test_read_settings_sid_uses_descriptor():
    s = oracle.read_settings({"ORACLE_USER": "u", "ORACLE_PASSWORD": "p", "ORACLE_HOST": "h", "ORACLE_SID": "ORCL"})
    assert "(SID=ORCL)" in s.dsn and s.port == 1521

@pytest.mark.parametrize("env,code", [
    ({}, "MISSING_SETTING"),
    ({"ORACLE_USER": "<user>", "ORACLE_PASSWORD": "p", "ORACLE_DSN": "h/s"}, "PLACEHOLDER_SETTING"),
    ({"ORACLE_USER": "u", "ORACLE_PASSWORD": "p", "ORACLE_HOST": "h", "ORACLE_PORT": "x", "ORACLE_SERVICE": "s"}, "BAD_PORT"),
    ({"ORACLE_USER": "u", "ORACLE_PASSWORD": "p", "ORACLE_HOST": "h", "ORACLE_SERVICE": "s", "ORACLE_SID": "x"}, "SID_AND_SERVICE"),
    ({"ORACLE_USER": "u", "ORACLE_PASSWORD": "p", "ORACLE_DSN": "h/s", "ORACLE_MODE": "fat"}, "BAD_MODE"),
])
def test_read_settings_errors_exit_2(env, code):
    with pytest.raises(oracle.CheckError) as e: oracle.read_settings(env)
    assert (e.value.code, e.value.exit_code) == (code, 2)

@pytest.mark.parametrize("text,exit_code,hint_word", [
    ("ORA-01017: invalid username/password", 3, ".env"),
    ("ORA-28000: the account is locked", 3, "DBA"),
    ("ORA-28001: the password has expired", 3, "DBA"),
    ("ORA-01045: user lacks CREATE SESSION", 3, "CREATE SESSION"),
    ("ORA-12514: listener does not currently know of service", 2, "ORACLE_SID"),
    ("DPY-6001: cannot connect to database (CONNECTION_ID=x)", 2, "ORACLE_SID"),
    ("ORA-12505: listener does not currently know of SID", 2, "ORACLE_SERVICE"),
    ("DPY-4027: no configuration directory", 2, "ORACLE_CONFIG_DIR"),
    ("ORA-12541: TNS:no listener", 1, "firewall"),
    ("DPY-6005: cannot connect to database", 1, "firewall"),
    ("ORA-12170: TNS:Connect timeout occurred", 1, "firewall"),
    ("DPY-3010: connections to this database server version are not supported", 4, "ORACLE_MODE=thick"),
    ("DPY-3001: Native Network Encryption and Data Integrity is only supported in python-oracledb thick mode", 4, "ORACLE_MODE=thick"),
    ("DPY-3015: password verifier type 0x939 is not supported", 4, "ORACLE_MODE=thick"),
    ("DPI-1047: Cannot locate a 64-bit Oracle Client library", 4, "ORACLE_CLIENT_LIB_DIR"),
])
def test_classify_known_codes(text, exit_code, hint_word):
    err = oracle.classify(Exception(text), password="pw")
    assert err.exit_code == exit_code and hint_word in err.hint

def test_classify_unknown_reports_type_and_first_line():
    err = oracle.classify(ValueError("boom\nsecond"), password=None)
    assert (err.exit_code, err.message) == (1, "ValueError: boom")

def test_classify_scrubs_password():
    err = oracle.classify(Exception("ORA-01017: bad login for s3cr#t"), password="s3cr#t")
    assert "s3cr#t" not in err.message
```

- [ ] **Step 3: Run** `cd toolkit && uv run pytest tests/test_oracle_script.py -v` — Expected: FAIL (`oracle.py` missing).

- [ ] **Step 4: Implement** `load_env`, `Settings`, `read_settings`, `classify` in `oracle.py`. `load_env`: unquoted values drop a trailing ` # comment`; quoted values are taken verbatim. Settings rule: `ORACLE_DSN` wins; otherwise host + (`ORACLE_SERVICE` → `host:port/service`, or `ORACLE_SID` → `(DESCRIPTION=(ADDRESS=(PROTOCOL=TCP)(HOST=h)(PORT=p))(CONNECT_DATA=(SID=x)))`). For an Easy Connect `ORACLE_DSN`, parse `host`/`port` (default 1521) so the TCP step can run; for an alias or descriptor leave them `None`. Any required value that `is_placeholder`-style matches `<...>` → `PLACEHOLDER_SETTING`. `classify` uses a code table copied from the spec's quirk table (messages and hints as written there), matches the first `(ORA|DPY|DPI|TNS)-\d+` code, and scrubs the password from the message.

- [ ] **Step 5: Run** both `tests/test_oracle_script.py` and `tests/test_catalog.py` — Expected: all PASS (the catalog tests that needed `tools/oracle` now pass).

- [ ] **Step 6: Commit** — `git commit -m "Add Oracle tool: settings, .env loading and error classification"`

---

### Task 3: Oracle tool — connect, checks, info, permissions, output

**Files:**
- Modify: `toolkit/tools/oracle/oracle.py`
- Test: `toolkit/tests/test_oracle_script.py`, `tests/integration/oracle/test_toolkit_oracle_script.py`

**Interfaces:**
- Consumes: Task 2's `Settings`, `read_settings`, `classify`, `CheckError`, `load_env`.
- Produces:
  - `@dataclass class Item`: `name: str, value: Any, status: Literal["ok", "not visible", "error"]`.
  - `check_tcp(host: str, port: int, timeout: float) -> None`
  - `connect(settings: Settings, driver: ModuleType) -> Any`
  - `basic_check(conn) -> list[Item]` (`select 1 from dual` result, server version)
  - `account_info(conn) -> list[Item]`, `permissions(conn) -> list[Item]`
  - `main(argv: list[str] | None = None, *, driver: ModuleType | None = None, environ: MutableMapping[str, str] | None = None) -> int`
  - CLI flags: `--info`, `--perms`, `--all`, `--json`, `--env PATH` (default: `.env` next to the script). `SHOW_INFO=1` / `SHOW_PERMISSIONS=1` in the environment act like the flags.

- [ ] **Step 1: Write the failing tests** with a fake driver: a `types.SimpleNamespace` with `connect(**kw)`, `init_oracle_client(**kw)` (records calls), `__version__ = "3.4.0"`, and a fake connection/cursor whose `execute(sql)` looks up a dict `{sql_prefix: rows or Exception}`.

```python
def test_main_ok_prints_steps_and_exit_0(fake_driver, env, capsys):
    assert oracle.main([], driver=fake_driver, environ=env) == 0
    out = capsys.readouterr().out
    assert "select 1 from dual" in out.lower() and env["ORACLE_PASSWORD"] not in out

def test_main_thick_mode_inits_client(fake_driver, env):
    env |= {"ORACLE_MODE": "thick", "ORACLE_CLIENT_LIB_DIR": "/opt/ic"}
    oracle.main([], driver=fake_driver, environ=env)
    assert fake_driver.init_calls == [{"lib_dir": "/opt/ic"}]

def test_main_login_failure_exit_3(fake_driver, env, capsys):
    fake_driver.connect_error = Exception("ORA-01017: invalid username/password")
    assert oracle.main([], driver=fake_driver, environ=env) == 3
    assert "ORA-01017" in capsys.readouterr().err

def test_main_password_expiring_warns_and_continues(fake_driver, env, capsys):
    fake_driver.warning = "ORA-28002: the password will expire within 7 days"
    assert oracle.main([], driver=fake_driver, environ=env) == 0
    assert "expire" in capsys.readouterr().err

def test_main_missing_driver_exit_4(env, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "oracledb", None)
    assert oracle.main([], environ=env) == 4
    assert "uv run" in capsys.readouterr().err

def test_tcp_refused_exit_1_before_login(fake_driver, env, monkeypatch):
    monkeypatch.setattr(oracle.socket, "create_connection", raise_(ConnectionRefusedError()))
    assert oracle.main([], driver=fake_driver, environ=env) == 1 and fake_driver.connect_calls == 0

def test_info_denied_views_are_not_fatal(fake_driver, env, capsys):
    fake_driver.query_errors["select * from user_role_privs"] = Exception("ORA-00942: table or view does not exist")
    assert oracle.main(["--all"], driver=fake_driver, environ=env) == 0
    assert "not visible" in capsys.readouterr().out

def test_json_output_shape(fake_driver, env, capsys):
    oracle.main(["--all", "--json"], driver=fake_driver, environ=env)
    data = json.loads(capsys.readouterr().out)
    assert set(data) == {"ok", "exit_code", "steps", "info", "permissions", "warnings", "error"}
    assert data["ok"] is True and data["error"] is None
```

The `env` fixture is a dict with `ORACLE_USER`, `ORACLE_PASSWORD="pw-Secret#1"`, `ORACLE_DSN="localhost:1521/FREEPDB1"`, and `--env` pointing at an empty temp file. `socket.create_connection` is monkeypatched to succeed by default.

- [ ] **Step 2: Run** — Expected: FAIL (`main` not defined).

- [ ] **Step 3: Implement.** `main` flow per the spec's "Flow" list. Import `oracledb` lazily inside `main` when `driver` is None (`ImportError` → `CheckError("DRIVER_MISSING", 4, ..., hint="Run with `uv run oracle.py`, not `python oracle.py`.")`). `connect`: thick mode calls `driver.init_oracle_client(lib_dir=...)` (omit `lib_dir` when unset); pass `config_dir`, `wallet_location`, `wallet_password`, `tcp_connect_timeout=timeout`, and `mode=driver.AUTH_MODE_SYSDBA` etc. from `privilege`. ORA-28002 arrives as `connection.warning` in oracledb 3.x; print it to stderr as a warning. Queries for `account_info` and `permissions` are those listed in the spec, each in its own try: `ORA-00942`/`ORA-01031` → `Item(status="not visible")`; other errors → `Item(status="error", value=classify(...).message)`. Object privileges: count plus first 20 rows. Human output: one line per step, `[ok]`/`[fail]`/`[warn]` prefix; errors go to stderr as `error: <CODE>: <message>` then `hint: <hint>`.

- [ ] **Step 4: Run** `cd toolkit && uv run pytest tests/test_oracle_script.py -v` — Expected: PASS.

- [ ] **Step 5: Write the integration test** `tests/integration/oracle/test_toolkit_oracle_script.py` (uses the existing `oracle_fixture` and `ACCOUNTS` from that folder's `conftest.py`). Runs `subprocess.run([sys.executable, SCRIPT, "--all", "--json", "--env", empty_env], env=os.environ | {...})` for:
  - `reader` account → exit 0, `steps` all ok, `permissions` non-empty;
  - `minimal` account → exit 0, at least one item "not visible";
  - wrong password → exit 3, stderr contains `ORA-01017`, and the password string not in stdout or stderr.

- [ ] **Step 6: Run locally if Docker is available** (`docker compose -f connections/oracle/docker-compose.yml up -d --wait`, `DEBOX_TEST_ORACLE_DSN=localhost:1521/FREEPDB1 uv run pytest tests/integration/oracle/test_toolkit_oracle_script.py -m oracle -v`). Expected: 3 passed. Without Docker: expected SKIPPED; CI covers it (Task 9).

- [ ] **Step 7: Commit** — `git commit -m "Oracle tool: login check, account info and permissions"`

---

### Task 4: Slim bundles

**Files:**
- Create: `toolkit/src/debox_kit/bundle.py`
- Test: `toolkit/tests/test_bundle_slim.py`

**Interfaces:**
- Consumes: `Tool`, `env_entries`, `is_placeholder` (Task 1); `InvalidInput` (Task 1).
- Produces:
  - `Mode = Literal["slim", "box", "package"]`, `Target = Literal["linux", "windows"]`
  - `@dataclass(frozen=True) class BuildResult`: `path: Path, tool: str, mode: Mode, target: Target | None, files: int, bytes: int, commit: str | None, dirty: bool, warnings: tuple[str, ...], run_command: str`; method `to_dict() -> dict` (path as str).
  - `default_target() -> Target | None` (`linux` on Linux, `windows` on Windows, else None)
  - `zip_name(tool: str, mode: Mode, target: Target | None) -> str`
  - `git_state(path: Path) -> tuple[str | None, bool]`
  - `build(tool: Tool, *, mode: Mode = "slim", target: Target | None = None, out_dir: Path = Path("dist"), force: bool = False, with_client: bool = False, runtimes: "RuntimeProvider | None" = None, progress: Callable[[str], None] | None = None) -> BuildResult` — this task implements `mode="slim"` only; other modes raise `InvalidInput("UNSUPPORTED_MODE")` until Task 6.

- [ ] **Step 1: Write the failing tests**

```python
def test_slim_zip_has_three_files_under_tool_folder(oracle_tool, tmp_path):
    r = build(oracle_tool, out_dir=tmp_path)
    assert r.path == tmp_path / "oracle-slim.zip" and r.files == 3 and r.run_command == "uv run oracle.py"
    assert sorted(zipfile.ZipFile(r.path).namelist()) == ["oracle/.env", "oracle/oracle.py", "oracle/pyproject.toml"]

def test_out_dir_is_created_relative_to_cwd(oracle_tool, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path); r = build(oracle_tool)
    assert r.path == tmp_path / "dist" / "oracle-slim.zip"

def test_build_refuses_existing_without_force(oracle_tool, tmp_path):
    build(oracle_tool, out_dir=tmp_path)
    with pytest.raises(InvalidInput) as e: build(oracle_tool, out_dir=tmp_path)
    assert e.value.code == "EXISTS"
    build(oracle_tool, out_dir=tmp_path, force=True)

def test_build_refuses_real_values(make_tool, tmp_path):
    tool = load(make_tool(files={".env": "DB_USER=scott\nDB_PASSWORD=tiger\nOK=\n"}))
    with pytest.raises(InvalidInput) as e: build(tool, out_dir=tmp_path / "out")
    assert e.value.code == "ENV_NOT_PLACEHOLDER"
    assert "DB_USER" in e.value.message and "tiger" not in e.value.message and "scott" not in e.value.message
    assert not (tmp_path / "out").exists()

def test_zip_comment_records_git_state(oracle_tool, tmp_path):
    r = build(oracle_tool, out_dir=tmp_path)
    comment = zipfile.ZipFile(r.path).comment.decode()
    assert comment.startswith("kit:oracle mode=slim") and f"commit={r.commit}" in comment and f"dirty={str(r.dirty).lower()}" in comment

def test_dirty_tool_warns(make_tool_in_git_repo, tmp_path):
    tool = make_tool_in_git_repo(); (tool.path / "demo.py").write_text("# changed\n")
    r = build(tool, out_dir=tmp_path / "out")
    assert r.dirty and any("uncommitted" in w for w in r.warnings)

def test_git_state_without_git(monkeypatch, tmp_path):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    assert git_state(tmp_path) == (None, False)

def test_default_target_on_unsupported_os(oracle_tool, tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    assert default_target() is None
    assert build(oracle_tool, out_dir=tmp_path).target is None  # slim needs no target

def test_with_client_requires_package_mode(oracle_tool, tmp_path):
    with pytest.raises(InvalidInput) as e: build(oracle_tool, out_dir=tmp_path, with_client=True)
    assert e.value.code == "CLIENT_NOT_ALLOWED"
```

`oracle_tool` fixture: `get_tool(find_tools_dir(cwd=Path(__file__).parent), "oracle")`. `make_tool_in_git_repo` runs `git init --object-format=sha256`, commits the tool, and returns the `Tool` (skip the test if `git` is missing).

- [ ] **Step 2: Run** `cd toolkit && uv run pytest tests/test_bundle_slim.py -v` — Expected: FAIL (no `bundle`).

- [ ] **Step 3: Implement** `bundle.py` slim path. Order: validate (mode, client flag, target rules, placeholders, existing file) before writing anything; write to `<name>.tmp` in `out_dir`, then `os.replace`. Zip comment format: `kit:<tool> mode=<mode> target=<target or ->` ` commit=<sha or -> dirty=<true|false> kit=<__version__>`. `git_state` runs `git -C <path> rev-parse HEAD` and `git -C <path> status --porcelain -- .` with a 5-second timeout; any failure → `(None, False)`. Warning text: `"<tool> has uncommitted changes; the zip contains them"`.

- [ ] **Step 4: Run** — Expected: PASS.

- [ ] **Step 5: Commit** — `git commit -m "Build slim tool bundles with placeholder and freshness checks"`

---

### Task 5: Runtime provider (uv, Python, wheels, Instant Client)

**Files:**
- Create: `toolkit/src/debox_kit/runtimes.py`
- Test: `toolkit/tests/test_runtimes.py`

**Interfaces:**
- Consumes: `Tool`, `Target`, `ExecutionFailed`, `InvalidInput`.
- Produces:
  - `class RuntimeProvider(Protocol)`: `uv_binary(target: Target) -> Path` (the executable file); `python_dir(target: Target) -> Path` (a uv managed-Python install dir, to be copied as `python/`); `wheels(tool: Tool, target: Target) -> Path` (dir of `.whl`); `instant_client(target: Target) -> Path` (dir with the client libraries).
  - `class DownloadingRuntimes`: `__init__(self, cache_dir: Path | None = None, *, fetch: Callable[[str, Path], None] = http_fetch, run: Callable[[list[str]], None] = run_checked, notice: Callable[[str], None] = print_to_stderr)`; implements the protocol.
  - `default_cache_dir() -> Path`
  - Constants: `UV_VERSION = "0.11.32"`, `PYTHON_VERSION = "3.12"`, `TRIPLES = {"linux": "x86_64-unknown-linux-gnu", "windows": "x86_64-pc-windows-msvc"}`, `WHEEL_PLATFORMS = {"linux": "manylinux2014_x86_64", "windows": "win_amd64"}`, `INSTANT_CLIENT = {target: (url, sha256)}` (builder pins a versioned Basic Light URL per target and records its SHA-256).

- [ ] **Step 1: Write the failing tests** (no network: `fetch` and `run` are fakes that create files and record calls)

```python
def test_cache_dir_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("DEBOX_KIT_CACHE", str(tmp_path)); assert default_cache_dir() == tmp_path

def test_uv_binary_downloads_once_and_verifies_checksum(tmp_path):
    rt = DownloadingRuntimes(tmp_path, fetch=fake_fetch_uv_archive(valid=True), run=no_run)
    p1 = rt.uv_binary("linux"); p2 = rt.uv_binary("linux")
    assert p1 == p2 and p1.name == "uv" and fetch_count(rt) == 2  # archive + .sha256, once

def test_uv_binary_checksum_mismatch(tmp_path):
    rt = DownloadingRuntimes(tmp_path, fetch=fake_fetch_uv_archive(valid=False), run=no_run)
    with pytest.raises(ExecutionFailed) as e: rt.uv_binary("windows")
    assert e.value.code == "CHECKSUM_MISMATCH" and not any((tmp_path).rglob("uv.exe"))

def test_python_dir_uses_uv_python_install(tmp_path):
    calls = []; rt = DownloadingRuntimes(tmp_path, fetch=no_fetch, run=record(calls))
    rt.python_dir("windows")
    assert calls[0][1:4] == ["python", "install", "cpython-3.12-windows-x86_64-none"] and "--install-dir" in calls[0]

def test_wheels_resolve_for_target_platform(tmp_path, oracle_tool):
    calls = []; rt = DownloadingRuntimes(tmp_path, fetch=no_fetch, run=record(calls))
    rt.wheels(oracle_tool, "linux")
    flat = " ".join(" ".join(c) for c in calls)
    assert "--python-platform x86_64-manylinux2014" in flat and "--platform manylinux2014_x86_64" in flat and "--only-binary=:all:" in flat

def test_instant_client_licence_notice_shown_once(tmp_path):
    notes = []; rt = DownloadingRuntimes(tmp_path, fetch=fake_fetch_zip(), run=no_run, notice=notes.append)
    rt.instant_client("linux"); rt.instant_client("linux")
    assert len(notes) == 1 and "licen" in notes[0].lower()
```

- [ ] **Step 2: Run** `cd toolkit && uv run pytest tests/test_runtimes.py -v` — Expected: FAIL.

- [ ] **Step 3: Implement.** Cache layout `<cache>/uv/<version>/<target>/`, `<cache>/python/<target>/`, `<cache>/wheels/<tool>-<sha256 of pyproject>/<target>/`, `<cache>/instantclient/<target>/`. Downloads go to a temp file and are moved into place only after checksum verification. uv archive URL: `https://github.com/astral-sh/uv/releases/download/{UV_VERSION}/uv-{triple}.{tar.gz|zip}` plus `.sha256`. `default_cache_dir`: `DEBOX_KIT_CACHE`, else `%LOCALAPPDATA%\debox-kit\cache` on Windows, else `$XDG_CACHE_HOME/debox-kit` or `~/.cache/debox-kit`. `http_fetch` uses `urllib.request` (honours `HTTPS_PROXY`). Python: `[host_uv, "python", "install", f"cpython-3.12-{'linux-x86_64-gnu' if linux else 'windows-x86_64-none'}", "--install-dir", dir]`, where `host_uv` is `shutil.which("uv")` or `self.uv_binary(default_target())`. Wheels: `uv pip compile <tool>/pyproject.toml --python-platform {x86_64-manylinux2014|x86_64-pc-windows-msvc} --python-version 3.12 -o reqs.txt`, then `uvx pip download -r reqs.txt --only-binary=:all: --platform <WHEEL_PLATFORMS[target]> --python-version 3.12 --implementation cp -d <dir>`.

- [ ] **Step 4: Run** — Expected: PASS.

- [ ] **Step 5: Manual check of cross-platform Python install** (the spec leaves this to the builder): `uv python install cpython-3.12-windows-x86_64-none --install-dir /tmp/pyw` on Linux. Expected: a `cpython-3.12.*-windows-x86_64-none/python.exe` under `/tmp/pyw`. If uv refuses a foreign platform, change `python_dir` to download the matching `python-build-standalone` `install_only` archive (URL and SHA-256 pinned next to `UV_VERSION`) and update `test_python_dir_uses_uv_python_install` to assert the URL instead. Record which path was taken in the commit message.

- [ ] **Step 6: Commit** — `git commit -m "Add cached runtime downloads for box and package bundles"`

---

### Task 6: Box and package bundles (with optional Instant Client)

**Files:**
- Modify: `toolkit/src/debox_kit/bundle.py`
- Test: `toolkit/tests/test_bundle_runtime_modes.py`

**Interfaces:**
- Consumes: `RuntimeProvider` (Task 5), `build`/`BuildResult` (Task 4).
- Produces:
  - `package_pyproject(text: str) -> str` — returns the tool's pyproject with `[tool.uv]` gaining `offline = true`, `no-index = true`, `find-links = ["wheels"]`, `python-downloads = "never"` (existing keys like `package = false` kept).
  - `wrapper_sh(script: str, mode: Mode) -> str`, `wrapper_cmd(script: str, mode: Mode) -> str`.
  - `build(...)` now supports `box` and `package`; `with_client=True` with `package` and `tool.client == "oracle-instantclient"`.

- [ ] **Step 1: Write the failing tests** (use a `FakeRuntimes` that returns small temp files/dirs)

```python
def test_box_linux_contents_and_exec_bits(oracle_tool, tmp_path, fake_runtimes):
    r = build(oracle_tool, mode="box", target="linux", out_dir=tmp_path, runtimes=fake_runtimes)
    z = zipfile.ZipFile(r.path); names = set(z.namelist())
    assert r.path.name == "oracle-box-linux.zip" and r.run_command == "./run.sh"
    assert {"oracle/uv", "oracle/run.sh", "oracle/.env", "oracle/oracle.py", "oracle/pyproject.toml"} <= names
    assert (z.getinfo("oracle/uv").external_attr >> 16) & 0o111 and (z.getinfo("oracle/run.sh").external_attr >> 16) & 0o111

def test_box_windows_uses_exe_and_cmd(oracle_tool, tmp_path, fake_runtimes):
    r = build(oracle_tool, mode="box", target="windows", out_dir=tmp_path, runtimes=fake_runtimes)
    names = set(zipfile.ZipFile(r.path).namelist())
    assert {"oracle/uv.exe", "oracle/run.cmd"} <= names and r.run_command == "run.cmd"

def test_package_contains_python_and_wheels_and_offline_toml(oracle_tool, tmp_path, fake_runtimes):
    r = build(oracle_tool, mode="package", target="linux", out_dir=tmp_path, runtimes=fake_runtimes)
    z = zipfile.ZipFile(r.path)
    assert any(n.startswith("oracle/python/") for n in z.namelist()) and any(n.startswith("oracle/wheels/") and n.endswith(".whl") for n in z.namelist())
    uv = tomllib.loads(z.read("oracle/pyproject.toml").decode())["tool"]["uv"]
    assert uv == {"package": False, "offline": True, "no-index": True, "find-links": ["wheels"], "python-downloads": "never"}

def test_source_pyproject_untouched(oracle_tool, tmp_path, fake_runtimes):
    before = (oracle_tool.path / "pyproject.toml").read_bytes()
    build(oracle_tool, mode="package", target="linux", out_dir=tmp_path, runtimes=fake_runtimes)
    assert (oracle_tool.path / "pyproject.toml").read_bytes() == before

def test_with_client_adds_instantclient_and_env_hint(oracle_tool, tmp_path, fake_runtimes):
    r = build(oracle_tool, mode="package", target="windows", out_dir=tmp_path, runtimes=fake_runtimes, with_client=True)
    z = zipfile.ZipFile(r.path)
    assert any(n.startswith("oracle/instantclient/") for n in z.namelist())
    assert "# ORACLE_CLIENT_LIB_DIR=./instantclient" in z.read("oracle/.env").decode()

def test_box_and_package_need_target(oracle_tool, tmp_path, fake_runtimes, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(InvalidInput) as e: build(oracle_tool, mode="box", out_dir=tmp_path, runtimes=fake_runtimes)
    assert e.value.code == "TARGET_REQUIRED"

def test_wrappers_quote_paths():
    sh, cmd = wrapper_sh("oracle.py", "package"), wrapper_cmd("oracle.py", "package")
    assert '"$here/uv"' in sh and 'UV_PYTHON_INSTALL_DIR="$here/python"' in sh and "UV_OFFLINE=1" in sh
    assert '"%~dp0uv.exe"' in cmd and 'set "UV_PYTHON_INSTALL_DIR=%~dp0python"' in cmd

def test_symlinks_in_python_dir_are_stored_as_files(oracle_tool, tmp_path, fake_runtimes_with_symlink):
    r = build(oracle_tool, mode="package", target="linux", out_dir=tmp_path, runtimes=fake_runtimes_with_symlink)
    infos = zipfile.ZipFile(r.path).infolist()
    assert not any(((i.external_attr >> 16) & 0o170000) == 0o120000 for i in infos)
```

- [ ] **Step 2: Run** `cd toolkit && uv run pytest tests/test_bundle_runtime_modes.py -v` — Expected: FAIL.

- [ ] **Step 3: Implement.** Wrappers: box sets `UV_PYTHON_INSTALL_DIR=<here>/.python` and `UV_CACHE_DIR=<here>/.uv-cache`; package sets `UV_PYTHON_INSTALL_DIR=<here>/python`, `UV_CACHE_DIR=<here>/.uv-cache`, `UV_PYTHON_DOWNLOADS=never`, `UV_OFFLINE=1`, `UV_PYTHON_PREFERENCE=only-managed`. Both end with `exec "$here/uv" run "$here/<script>" "$@"` (sh, `here="$(cd "$(dirname "$0")" && pwd)"`) / `"%~dp0uv.exe" run "%~dp0<script>" %*` (cmd, with `cd /d "%~dp0"` first). Executable bit (`0o755 << 16`) on `uv` and `run.sh`; regular files `0o644 << 16`. Symlinks in runtime dirs are dereferenced (store the target's bytes). `with_client`: copy the provider's dir to `instantclient/` and append to the zipped `.env` a comment block `# Bundled Oracle Instant Client (thick mode):` / `# ORACLE_MODE=thick` / `# ORACLE_CLIENT_LIB_DIR=./instantclient`. Use `progress("downloading uv")` etc. around provider calls.

- [ ] **Step 4: Run** — Expected: PASS. Also re-run `tests/test_bundle_slim.py` — Expected: PASS.

- [ ] **Step 5: Real offline smoke test on Linux** (not in the unit suite): `uv run kit fetch oracle --mode package --target linux --out /tmp/k --force` (after Task 7, or call `build` from a Python one-liner now), `cd /tmp && unzip -q k/oracle-package-linux.zip -d pk && cd pk/oracle && unshare -rn ./run.sh` (or run without network another way). Expected: uv creates `.venv` without network, then the script exits 2 with `PLACEHOLDER_SETTING` (the `.env` still has placeholders), which proves the runtime works offline. If `.venv` creation fails because of absolute paths in the bundled Python, fix in `bundle.py` and add a unit test for the cause.

- [ ] **Step 6: Commit** — `git commit -m "Build box and package bundles with optional Instant Client"`

---

### Task 7: Library facade and `kit` CLI

**Files:**
- Create: `toolkit/src/debox_kit/api.py`, `toolkit/src/debox_kit/cli.py`
- Test: `toolkit/tests/test_cli.py`

**Interfaces:**
- Consumes: Tasks 1, 4, 5, 6.
- Produces (`api.py`, all return JSON-serialisable dicts; errors raise `KitError`):
  - `list_tools(*, tools_dir: Path | None = None, cwd: Path | None = None) -> dict` → `{"source": {"path", "origin"}, "tools": [{"name", "title", "summary", "engine", "tags"}]}`
  - `show_tool(name: str, *, file: str | None = None, tools_dir=None, cwd=None) -> dict` → `{"source", "name", "title", "summary", "engine", "tags", "client", "dependencies", "files", "env": [{"key", "comment"}], "run": {"slim": "uv run oracle.py", "box": {"linux": "./run.sh", "windows": "run.cmd"}, "package": {...}}}`; with `file`, adds `"content"` (must be one of the three file names, else `InvalidInput("UNKNOWN_FILE")`).
  - `fetch_tool(name: str, *, mode: str = "slim", target: str | None = None, out_dir: Path | None = None, force: bool = False, with_client: bool = False, tools_dir=None, cwd=None, runtimes: RuntimeProvider | None = None, progress=None) -> dict` → `BuildResult.to_dict()`. `out_dir` default `cwd / "dist"`. Unknown mode/target → `InvalidInput("BAD_MODE" | "BAD_TARGET")`.
- Produces (`cli.py`): `main(argv: list[str] | None = None) -> int`. Global `--json`, `--tools-dir PATH`. Subcommands `list`, `show NAME [--file NAME]`, `fetch NAME [--mode] [--target] [--out] [--force] [--with-client]`.

- [ ] **Step 1: Write the failing tests**

```python
def test_list_human_and_json(capsys, monkeypatch, repo_toolkit_dir):
    monkeypatch.chdir(repo_toolkit_dir)
    assert main(["list"]) == 0 and "oracle" in capsys.readouterr().out
    assert main(["--json", "list"]) == 0
    assert json.loads(capsys.readouterr().out)["tools"][0]["name"] == "oracle"

def test_show_lists_env_keys_without_values(capsys):
    assert main(["--json", "show", "oracle"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert "ORACLE_PASSWORD" in [e["key"] for e in data["env"]]
    assert all(set(e) == {"key", "comment"} for e in data["env"])

def test_show_file(capsys):
    assert main(["show", "oracle", "--file", "oracle.py"]) == 0 and "def main" in capsys.readouterr().out

def test_fetch_slim_into_cwd_dist(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["fetch", "oracle"]) == 0
    assert (tmp_path / "dist" / "oracle-slim.zip").is_file() and "uv run oracle.py" in capsys.readouterr().out

@pytest.mark.parametrize("argv,code,exit_code", [
    (["fetch", "nope"], "UNKNOWN_TOOL", 2), (["fetch", "oracle", "--mode", "fat"], "BAD_MODE", 2),
    (["fetch", "oracle", "--target", "mac"], "BAD_TARGET", 2), (["show", "oracle", "--file", "x"], "UNKNOWN_FILE", 2),
])
def test_errors_map_to_exit_codes(argv, code, exit_code, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["--json", *argv]) == exit_code
    assert json.loads(capsys.readouterr().out)["error"]["code"] == code

def test_fetch_twice_without_force_exit_2(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path); main(["fetch", "oracle"]); assert main(["fetch", "oracle"]) == 2

def test_installed_entry_point_runs():
    out = subprocess.run(["uv", "run", "kit", "--json", "list"], cwd=TOOLKIT_DIR, capture_output=True, text=True, check=True)
    assert json.loads(out.stdout)["tools"]
```

(`--mode`/`--target` use plain `str` arguments, not argparse `choices`, so the error goes through `KitError` and the JSON shape.)

- [ ] **Step 2: Run** `cd toolkit && uv run pytest tests/test_cli.py -v` — Expected: FAIL.

- [ ] **Step 3: Implement** `api.py` and `cli.py`. Human output for fetch: `wrote dist/oracle-slim.zip (3 files, N bytes)`, any warnings as `warning: ...` on stderr, then `run: unzip it, fill in .env, then <run_command>`. Errors: human → `kit: error: <CODE>: <message>` on stderr; `--json` → `{"error": {"code", "message"}}` on stdout. Unexpected exceptions → exit 1 with the type name only. Progress messages go to stderr.

- [ ] **Step 4: Run the full toolkit suite** — `cd toolkit && uv run pytest -v`. Expected: all PASS.

- [ ] **Step 5: Commit** — `git commit -m "Add kit CLI: list, show and fetch"`

---

### Task 8: debox integration (`toolkit.*` handlers)

**Files:**
- Create: `src/debox/toolkit/__init__.py`, `src/debox/toolkit/handlers.py`, `src/debox/toolkit/cli.py`
- Modify: `src/debox/handlers/__init__.py` (one `toolkit_handlers.register(dispatcher)` line after `storage_handlers.register`), `src/debox/cli.py` (import `toolkit` cli and call `toolkit_cli.register(sub)`), root `pyproject.toml` (extra + uv source), `uv.lock`
- Test: `tests/unit/test_toolkit_handlers.py`

**Interfaces:**
- Consumes: `debox_kit.api.list_tools`, `show_tool`, `fetch_tool` (Task 7); `debox_kit.errors.KitError`.
- Produces: operations `toolkit.list` (S0), `toolkit.show` (S0), `toolkit.fetch` (S0, local files only) with params mirroring the api keyword arguments (`name`, `file`, `mode`, `target`, `out_dir`, `force`, `with_client`, `tools_dir`); `register(dispatcher: Dispatcher) -> None`; CLI `debox toolkit list|show|fetch` with the same flags as `kit`.

- [ ] **Step 1: Update root `pyproject.toml`**: `[project.optional-dependencies] toolkit = ["debox-kit"]` and `[tool.uv.sources] debox-kit = { path = "toolkit", editable = true }`. Run `uv lock`, then `uv sync --all-extras`. Expected: `debox-kit` installed editable.

- [ ] **Step 2: Write the failing tests**

```python
def test_operations_registered():
    with build_dispatcher() as d:
        assert {"toolkit.list", "toolkit.show", "toolkit.fetch"} <= set(d.operations())

def test_fetch_through_dispatcher_returns_artifact(tmp_path):
    with build_dispatcher() as d:
        out = d.dispatch("toolkit.fetch", {"name": "oracle", "out_dir": str(tmp_path)})
    assert out.result.status == Status.SUCCESS
    assert out.result.artifacts[0].path.endswith("oracle-slim.zip") and out.result.metrics["files"] == 3

def test_unknown_tool_is_invalid_input(tmp_path):
    with build_dispatcher() as d:
        out = d.dispatch("toolkit.fetch", {"name": "nope", "out_dir": str(tmp_path)})
    assert out.result.status == Status.FAILED and out.result.errors[0].category == ErrorCategory.INVALID_INPUT
    assert out.result.errors[0].code == "UNKNOWN_TOOL"

def test_missing_package_refuses_at_init(monkeypatch):
    monkeypatch.setitem(sys.modules, "debox_kit", None); monkeypatch.setitem(sys.modules, "debox_kit.api", None)
    h = ToolkitList()
    with pytest.raises(HandlerError) as e: h.init(HandlerContext())
    assert e.value.category == ErrorCategory.UNSUPPORTED and "--extra toolkit" in e.value.message
    assert h.state == HandlerState.FAILED

def test_shutdown_after_failed_init_is_safe(monkeypatch):
    monkeypatch.setitem(sys.modules, "debox_kit", None)
    h = ToolkitFetch()
    with pytest.raises(HandlerError): h.init(HandlerContext())
    h.shutdown()

def test_cli_fetch_goes_through_dispatcher(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert debox_main(["toolkit", "fetch", "oracle"]) == 0 and (tmp_path / "dist" / "oracle-slim.zip").exists()
```

- [ ] **Step 3: Run** `uv run pytest tests/unit/test_toolkit_handlers.py -v` — Expected: FAIL.

- [ ] **Step 4: Implement.** A shared base `_ToolkitHandler(Handler)` whose `on_init` imports `debox_kit.api` into `self._api` (ImportError → `HandlerError(ErrorCategory.UNSUPPORTED, "TOOLKIT_MISSING", "debox-kit is not installed; run `uv sync --extra toolkit`")`) and whose `on_shutdown` sets `self._api = None` (tolerates partial init). `on_handle` maps `KitError` by its `exit_code`: 2 → `INVALID_INPUT`, else `EXECUTION`, re-raised as `HandlerError(category, err.code, err.message)`. Fetch passes `progress=lambda msg: self.context.progress(step=...)` only as counters (`downloads=n`), returns `Outcome(report=result, metrics={"files": ..., "bytes": ...}, artifacts=(Artifact("toolkit_bundle", "zip", result["path"]),), warnings=tuple(Issue("UNCOMMITTED_CHANGES", w, ErrorCategory.QUALITY) for w in result["warnings"]))`. `out_dir` default resolved in the CLI builder to `str(Path.cwd() / "dist")`, so the handler always receives an explicit path.

- [ ] **Step 5: Run** `uv run pytest tests/unit/test_toolkit_handlers.py -v`, then the full checks: `uv run ruff check . && uv run ruff format --check . && uv run pytest -m "not integration"`. Expected: all PASS.

- [ ] **Step 6: Commit** — `git commit -m "Expose the toolkit through debox handlers"`

---

### Task 9: CI and docs

**Files:**
- Modify: `.github/workflows/ci.yml`, `.github/workflows/oracle.yml`
- Create: `toolkit/README.md`
- Modify: `README.md` (one short "Instant toolkit" section linking to `toolkit/README.md`)

- [ ] **Step 1: `ci.yml`** — in the existing `test` job (all three OSes), after "Unit tests", add "Toolkit tests": `cd toolkit && uv sync --locked && uv run pytest -m "not integration"`. Add a separate `toolkit-offline` job on `ubuntu-latest` (same SHA-256 checkout steps, `setup-uv`) that runs `uv run --project toolkit kit fetch oracle --mode package --target linux --out "$RUNNER_TEMP/k"`, unzips it, and runs `unshare -rn ./run.sh`; it passes when the exit code is 2 and stderr contains `PLACEHOLDER_SETTING`.

- [ ] **Step 2: `oracle.yml`** — add `toolkit/tools/oracle/**` to both `paths` filters. The existing `uv run pytest -m oracle` step picks up `tests/integration/oracle/test_toolkit_oracle_script.py`.

- [ ] **Step 3: `toolkit/README.md`** — sections: what it is; quick start (`uv run --project toolkit kit fetch oracle`, `uv tool install ./toolkit`); the three modes with what each needs on the target and its run command; `--with-client` and the Instant Client licence note; proxy and mirror variables uv honours (`HTTPS_PROXY`, `UV_INDEX_URL`, `UV_PYTHON_INSTALL_MIRROR`, `SSL_CERT_FILE`, `UV_NATIVE_TLS`); Linux baseline (glibc 2.17+, no Alpine); "never fill in the repo copy of `.env`"; adding a new tool (three files plus `[tool.kit]`); the Oracle exit-code table from the spec.

- [ ] **Step 4: Verify** — `uv run ruff check . && uv run ruff format --check .`, `uv run pytest -m "not integration"`, `cd toolkit && uv run pytest`. Expected: all PASS. Push and confirm both CI workflows are green on the PR.

- [ ] **Step 5: Commit** — `git commit -m "Run toolkit tests in CI and document the toolkit"`
