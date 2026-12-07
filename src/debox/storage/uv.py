"""Running uv for runtime environments: the `UvRunner` seam (tests inject a fake), the real
`SubprocessUv`, `Uv` (one operation's flags and environment) and what uv's failures mean
(the runtimes spec, "Environment operations").

uv's stderr can quote the proxy and index settings it read (`HTTPS_PROXY`, `UV_INDEX_URL`,
...), and those may hold `user:password@` or a token. `redact` strips them, and every
message built here from uv's words is redacted first, so nothing secret reaches an error, a
report, a log or run history."""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from debox.core.errors import DeboxError, ErrorCategory

TAIL = 8000  # characters of uv's stderr kept: its error is at the end
REASON = 400  # characters of uv's reason quoted in a message
# Settings that can carry credentials (any case); their values never appear in messages.
# NO_PROXY is not one: it names hosts, and hiding them would hide where uv failed to go.
SECRET_VARS = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "UV_INDEX_URL", "UV_EXTRA_INDEX_URL",
    "UV_DEFAULT_INDEX", "UV_INDEX", "PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL",
)  # fmt: skip
NAMED = re.compile(r"^[A-Za-z0-9_.-]+=")  # an index given as `name=URL` (UV_INDEX)
USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]+@")
TOO_LONG = re.compile(
    r"(?i)\(os error 206\)|filename or extension is too long|file name too long|path too long"
)
UNAVAILABLE = re.compile(
    r"(?i)not found in the provided package locations|not found in the cache|"
    r"not found in the package registry|network was disabled|there is no version of|"
    r"there are no versions of|"
    r"failed to fetch|failed to download|error sending request|request failed after|"
    r"dns error|tcp connect error|connection refused|timed out|could not connect|"
    r"no matching distribution|could not find a version that satisfies|proxyerror|"
    r"certificate verify failed|ssl error"
)
CONFLICT = re.compile(r"(?i)no solution found|unsatisfiable|are incompatible|conflicting")
FETCH_HINT = (
    "Fetch them while online: debox runtimes fetch {features}. Behind a proxy or a package "
    "mirror, set HTTPS_PROXY / UV_INDEX_URL (and SSL_CERT_FILE for its certificate) in the "
    "shell that starts debox."
)
LONG_HINT = (
    "Windows limits paths to 260 characters: enable long paths (as administrator: reg add "
    "HKLM\\SYSTEM\\CurrentControlSet\\Control\\FileSystem /v LongPathsEnabled /t REG_DWORD "
    "/d 1 /f, then sign in again), or set DEBOX_HOME to a shorter folder, e.g. C:\\debox."
)


@dataclass(frozen=True)
class UvResult:
    """How a uv run ended: its exit code and the end of what it wrote to stderr. What the
    program it ran printed (pytest's report) went to a terminal, or, when none shows this
    process's stderr (a notebook, a pipe), its end is kept in `stdout_tail`."""

    code: int
    stderr_tail: str = ""
    stdout_tail: str | None = None  # None: a terminal showed it


@runtime_checkable
class UvRunner(Protocol):
    """Runs uv with `args` (without the uv executable) in `cwd` with exactly `env`."""

    def run(self, args: Sequence[str], *, cwd: Path, env: Mapping[str, str]) -> UvResult: ...


class SubprocessUv:
    """The real uv. Its stderr is kept (the tail). What the program it runs prints on
    stdout (pytest's report) goes to this process's stderr when a terminal shows it, never
    to the result on stdout; otherwise its tail is kept in the result."""

    def __init__(self, exe: str) -> None:
        self.exe = exe

    def run(self, args: Sequence[str], *, cwd: Path, env: Mapping[str, str]) -> UvResult:
        shown = _terminal()
        try:
            done = subprocess.run(
                [self.exe, *args],
                cwd=cwd,
                env=dict(env),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE if shown is None else shown,
                stderr=subprocess.PIPE,
                check=False,
            )
        except OSError as exc:  # uv did not start (a path too long, a missing executable)
            number = getattr(exc, "winerror", None) or exc.errno
            return UvResult(-1, f"error: {exc.strerror or type(exc).__name__} (os error {number})")
        out = None if shown is not None else _tail(done.stdout)
        return UvResult(done.returncode, _tail(done.stderr), out)


class Uv:
    """uv for one operation: `env` is the clean environment it runs with (the caller's
    `ENV_ALLOW` names and the store's own `UV_CACHE_DIR`), `wheels` the store's folder that
    every install reads offline."""

    def __init__(self, runner: UvRunner, wheels: Path, env: Mapping[str, str]) -> None:
        self.runner, self.wheels, self.env = runner, wheels, dict(env)

    @property
    def offline(self) -> list[str]:
        return ["--offline", "--no-index", "--find-links", str(self.wheels)]

    @property
    def python(self) -> list[str]:
        """Main's Python 3.12 (uv takes the interpreter it was made from): no download."""
        return ["--python", sys.executable, "--no-python-downloads"]

    def run(self, args: Sequence[str], cwd: Path, env: Mapping[str, str] | None = None) -> UvResult:
        """Run uv with `env` (default: this operation's). It reads no config file
        (`UV_NO_CONFIG`): a user's uv.toml (prereleases, lowest versions, exclude-newer, an
        index) would move a runtime away from the lock. A project's own `[tool.uv]`
        (`package`, `environments`, sources, conflicts) still applies."""
        given = env if env is not None else self.env
        return self.runner.run(args, cwd=cwd, env={**given, "UV_NO_CONFIG": "1"})

    def install(self, args: Sequence[str], root: Path) -> UvResult:
        """`uv add|remove|sync` for the project in `root`, offline from the store."""
        return self.run([*args, *self.offline, *self.python, "--project", str(root)], root)

    def pip_env(self) -> dict[str, str]:
        """`env` for pip, which reads the index, its mirror and certificate from its own
        variables."""
        env = dict(self.env)
        given = {k.upper(): v for k, v in self.env.items()}
        for pip, names in (
            ("PIP_INDEX_URL", ("UV_INDEX_URL", "UV_DEFAULT_INDEX")),
            ("PIP_EXTRA_INDEX_URL", ("UV_EXTRA_INDEX_URL",)),
            ("PIP_CERT", ("SSL_CERT_FILE",)),
        ):
            value = next((given[n] for n in names if given.get(n)), None)
            if value:
                env[pip] = value
        return {**env, "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_INPUT": "1"}


def _terminal() -> int | None:
    """This process's stderr when it is a terminal, where a person sees what is printed.
    A notebook's stderr is not (its descriptor, if any, goes to the kernel's log)."""
    try:
        return sys.stderr.fileno() if sys.stderr.isatty() else None
    except (AttributeError, OSError, ValueError):  # a captured stderr has no descriptor
        return None


def _tail(data: bytes | None) -> str:
    return (data or b"").decode("utf-8", errors="replace")[-TAIL:]


# -- redaction ------------------------------------------------------------------------------


def redact(text: str, env: Mapping[str, str]) -> str:
    """`text` without the values of the network settings in `env` and without the
    `user:password@` part of any URL."""
    for key, value in env.items():
        if key.upper() not in SECRET_VARS or not value:
            continue
        for part in sorted(_quoted_as(value), key=len, reverse=True):
            text = text.replace(part, f"<{key.upper()}>")
    return USERINFO.sub(r"\1***@", text)


def _quoted_as(value: str) -> set[str]:
    """How uv may quote a setting's value: whole, each list item, and only the URL of a
    `name=URL` item (a token may sit in its path); each without a trailing slash, as uv
    adds paths after it."""
    parts = {value, *re.split(r"[\s,]+", value)}
    parts |= {NAMED.sub("", p) for p in parts}
    return {p.rstrip("/") for p in parts if len(p.rstrip("/")) >= 4}


def reason(text: str) -> str:
    """uv's reason in a line: its `error:` line and its last cause, shortened."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    told = [ln for ln in lines if re.match(r"(?i)(error|caused by|cause|ERROR):", ln)]
    picked = [told[0], told[-1]] if len(told) > 1 else told or lines[-1:]
    said = " / ".join(dict.fromkeys(picked))
    return said if len(said) <= REASON else said[: REASON - 3] + "..."


# -- what a failure means -------------------------------------------------------------------


def failure(
    result: UvResult,
    *,
    what: str,
    features: Sequence[str] = (),
    packages: Sequence[str] = (),
    runtime: str | None = None,
    env: Mapping[str, str] | None = None,
) -> DeboxError:
    """The error a failed uv run means. `what` names the step (`add`, `sync`, ...), the
    features and packages are the ones being installed, `env` is what uv ran with."""
    text = redact(result.stderr_tail, env or {})
    why = reason(text)
    name = runtime.rsplit("/", 1)[-1] if runtime else "NAME"
    where = f" in runtime {name}" if runtime else ""
    if TOO_LONG.search(text):
        return DeboxError(
            ErrorCategory.RESOURCE,
            "PATH_TOO_LONG",
            f"a path{where} is longer than the system allows ({what})",
            LONG_HINT,
        )
    if UNAVAILABLE.search(text):
        return DeboxError(
            ErrorCategory.EXTERNAL,
            "PACKAGES_UNAVAILABLE",
            f"the packages{where} could not be found or downloaded ({what}): {why}",
            FETCH_HINT.format(features=" ".join(features) or "FEATURES"),
        )
    if CONFLICT.search(text):
        named = ", ".join([*features, *packages]) or "the runtime's features"
        return DeboxError(
            ErrorCategory.CONFLICT,
            "ENV_CONFLICT",
            f"{named} can't be installed together{where}: {why}",
            "Install them in separate runtimes: debox runtimes create NAME, then debox "
            "runtimes install NAME FEATURE. A call that needs them together gets its own "
            "auto-* runtime.",
        )
    return DeboxError(
        ErrorCategory.EXTERNAL,
        "UV_FAILED",
        f"uv {what} failed{where} (exit {result.code}): {why}",
        f"Check that uv works (uv --version), then rebuild the runtime: debox runtimes reset "
        f"{name}.",
    )
