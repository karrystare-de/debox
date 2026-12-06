"""Start, find and stop Jupyter servers through their runtime files (`jpserver-<pid>.json`
in JUPYTER_RUNTIME_DIR), for the main and the project workspaces. Liveness and shutdown go
over the server's HTTP API, so they work the same on every platform (no signals)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from debox.core.errors import DeboxError, ErrorCategory

TOKEN = re.compile(r"(token=)[^\s&]+")
START_TIMEOUT = 120  # seconds: a first `uv run --with jupyterlab` downloads it


def popen(argv: list[str], *, cwd: Path, env: Mapping[str, str], log: Path) -> Any:
    """Start a server in the background, detached from this process (its output to `log`)."""
    flags: dict[str, Any] = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}  # type: ignore[attr-defined]
        if os.name == "nt"
        else {"start_new_session": True}
    )
    with open(log, "ab") as out:
        return subprocess.Popen(
            argv, cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, stdout=out,
            stderr=subprocess.STDOUT, **flags,
        )  # fmt: skip


def run(argv: list[str], *, cwd: Path, env: Mapping[str, str]) -> int:
    """Run a server in the foreground (it prints its own URL); returns its exit code."""
    return subprocess.run(argv, cwd=cwd, env=dict(env), check=False).returncode


def _call(info: Mapping[str, Any], path: str, method: str = "GET") -> None:
    req = urllib.request.Request(
        info["url"].rstrip("/") + path,
        method=method,
        headers={"Authorization": f"token {info.get('token', '')}"},
    )
    with urllib.request.urlopen(req, timeout=2):  # noqa: S310 (a local server's own URL)
        pass


def alive(info: Mapping[str, Any]) -> bool:
    """Whether the server answers at all: an HTTP error (403, 5xx) is still a live server;
    only a failed connection means it is gone."""
    try:
        _call(info, "/api/status")
    except urllib.error.HTTPError:
        return True
    except OSError:
        return False
    return True


def log_tail(log: Path, lines: int = 5) -> str:
    """The log's last lines with tokens redacted (they can log their login URL)."""
    try:
        text = log.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
    except OSError:
        return ""
    return TOKEN.sub(r"\1***", " | ".join(t.strip() for t in text if t.strip()))


def shutdown(info: Mapping[str, Any]) -> None:
    _call(info, "/api/shutdown", "POST")


def public(info: Mapping[str, Any]) -> dict[str, Any]:
    """What a report may show: no token (the full URL is printed to the terminal only)."""
    return {
        "pid": info.get("pid"),
        "port": info.get("port"),
        "url": info["url"].rstrip("/") + "/lab",
        "root": info.get("root_dir"),
    }


def full_url(info: Mapping[str, Any]) -> str:
    return info["url"].rstrip("/") + "/lab?token=" + str(info.get("token", ""))


def servers(runtime: Path) -> list[dict[str, Any]]:
    """Running servers whose runtime file is in `runtime`; stale files are removed."""
    out = []
    for f in sorted(runtime.glob("jpserver-*.json")) if runtime.is_dir() else []:
        try:
            info = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if alive(info):
            out.append(info)
        else:
            f.unlink(missing_ok=True)
    return out


def start(
    argv: list[str], *, cwd: Path, env: Mapping[str, str], runtime: Path, wait: bool
) -> dict[str, Any]:
    """Start a server with its runtime files in `runtime`; in the background, wait until
    it has written its runtime file and return that file's content (with the token)."""
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = {**env, "JUPYTER_RUNTIME_DIR": str(runtime)}
    if wait:
        return {"exit_code": run(argv, cwd=cwd, env=env)}
    log = runtime / "server.log"
    before = set(runtime.glob("jpserver-*.json"))
    process = popen(argv, cwd=cwd, env=env, log=log)
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        for f in set(runtime.glob("jpserver-*.json")) - before:
            try:
                info = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue  # still being written
            if alive(info):
                return {**info, "log": str(log)}
        if process.poll() is not None:
            raise DeboxError(
                ErrorCategory.EXTERNAL,
                "NOTEBOOK_FAILED",
                f"Jupyter stopped while starting (exit code {process.poll()})",
                f"Its log ends: {log_tail(log)} (all of it: {log})",
            )
        time.sleep(0.5)
    raise DeboxError(
        ErrorCategory.EXTERNAL,
        "NOTEBOOK_SLOW",
        f"Jupyter did not start within {START_TIMEOUT}s (process {process.pid})",
        f"It may still be starting; see {log}, then list the running servers.",
    )
