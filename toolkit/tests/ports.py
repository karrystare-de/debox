"""Ports for tests that run side by side.

The kit's tests run in parallel worker processes (pytest-xdist), and the workers share the
machine's ports. A port a test binds, reads and closes is free only for that moment: another
worker can take it before the test uses it, so a "closed" port answers or a later bind fails.
So a test keeps the port while it needs it (`closed_port`), lets a server take port 0 and
reads the port the server reports (`reported_port`), or, for a server that must be told its
port in advance, tries another port when the first one is taken (`serve_on_unused_port`).
"""

from __future__ import annotations

import contextlib
import errno
import json
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator

import psutil
import pytest

# A bind to a port another socket holds fails with EADDRINUSE; on Windows with EACCES when
# that socket holds it with SO_EXCLUSIVEADDRUSE.
PORT_TAKEN_ERRNOS = (errno.EADDRINUSE, errno.EACCES)
# How a kit server reports a port it cannot listen on; Windows says "access denied" for a port
# another socket holds with SO_EXCLUSIVEADDRUSE.
PORT_TAKEN_CODES = ("PORT_IN_USE", "PORT_DENIED")
WAIT_S = 10.0


@contextlib.contextmanager
def closed_port() -> Iterator[int]:
    """A TCP port that refuses connections on 127.0.0.1 for as long as the block runs.

    A socket holds it bound and never listens, so connections are refused and no other socket
    can bind the port, even with SO_REUSEADDR. It is bound on every IPv4 address because on
    Windows a listener on 0.0.0.0 would still take connections to 127.0.0.1, and with
    SO_EXCLUSIVEADDRUSE because Windows lets a socket with SO_REUSEADDR share it otherwise.
    Connection lists (netstat, psutil) do not show a socket that is only bound, so tools that
    read them see the port as free.
    """
    with socket.socket() as sock:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("0.0.0.0", 0))
        yield sock.getsockname()[1]


def reported_port(capsys: pytest.CaptureFixture[str], server: threading.Thread) -> int:
    """The port a kit server started with --json and port 0 took: the `port` of its `start`
    event. Waits until the server, running in the `server` thread, has printed it; call it
    before the test talks to the server. What it read is written back, so the test still finds
    the server's whole output in capsys.
    """
    out = err = ""
    deadline = time.monotonic() + WAIT_S
    try:
        while time.monotonic() < deadline:
            running = server.is_alive()  # before reading, so a last line is not missed
            captured = capsys.readouterr()
            out, err = out + captured.out, err + captured.err
            port = start_port(out)
            if port is not None:
                return port
            if not running:
                break
            time.sleep(0.01)
    finally:
        sys.stdout.write(out)
        sys.stderr.write(err)
    raise AssertionError(f"the server reported no start event:\n{out}{err}")


def start_port(out: str) -> int | None:
    """The port in the first `start` event among the whole JSON lines of `out`."""
    for line in out.splitlines(keepends=True):
        if line.endswith("\n") and line.strip():
            event = json.loads(line)
            if event.get("event") == "start":
                return int(event["port"])
    return None


def serve_on_unused_port(
    launch: Callable[[int], threading.Thread],
    capsys: pytest.CaptureFixture[str],
    kind: socket.SocketKind = socket.SOCK_STREAM,
    tries: int = 5,
) -> int:
    """Start a kit server that cannot take port 0, and return the port it listens on.

    `launch(port)` starts the server with --json in a thread and returns the thread. The port
    was free a moment before, but another worker may take it first: when the server then stops
    and reports PORT_IN_USE or PORT_DENIED, that report is dropped and another port is tried.
    A server that stops for another reason is left for the test to see.
    """
    kept = capsys.readouterr()  # printed before: kept, while a taken port's report is dropped
    out, err = kept.out, kept.err
    try:
        for _ in range(tries):
            port = unused_port(kind)
            server = launch(port)
            while server.is_alive():
                if listens_here(port, kind):
                    return port
                time.sleep(0.01)
            stopped = capsys.readouterr()  # the server has ended, so nothing writes any more
            if error_code(stopped.out) not in PORT_TAKEN_CODES:
                out, err = out + stopped.out, err + stopped.err
                return port
        raise AssertionError(f"no free port after {tries} tries")
    finally:
        sys.stdout.write(out)
        sys.stderr.write(err)


def unused_port(kind: socket.SocketKind) -> int:
    """A port on 127.0.0.1 that was free a moment ago. Nothing holds it now, so only
    `serve_on_unused_port` uses it."""
    with socket.socket(socket.AF_INET, kind) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def listens_here(port: int, kind: socket.SocketKind = socket.SOCK_STREAM) -> bool:
    """Whether a socket of this process listens on `port` (a UDP socket: is bound to it)."""
    if kind == socket.SOCK_DGRAM:
        sockets = psutil.Process().net_connections("udp")
        return any(s.laddr and s.laddr.port == port for s in sockets)
    sockets = psutil.Process().net_connections("tcp")
    return any(s.laddr and s.laddr.port == port and s.status == psutil.CONN_LISTEN for s in sockets)


def error_code(out: str) -> str | None:
    """The error code in the report a kit server printed last, if any."""
    lines = [line for line in out.splitlines() if line.strip()]
    return (json.loads(lines[-1]).get("error") or {}).get("code") if lines else None
