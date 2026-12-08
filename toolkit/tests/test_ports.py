from __future__ import annotations

import contextlib
import json
import socket
import threading
import time
from collections.abc import Iterator

import psutil
import pytest

from ports import (
    PORT_TAKEN_ERRNOS,
    closed_port,
    listens_here,
    reported_port,
    serve_on_unused_port,
)


def test_a_closed_port_refuses_connections() -> None:
    with closed_port() as port, pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", port), timeout=5)


@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0"])
@pytest.mark.parametrize("reuse", [False, True])
def test_no_other_socket_can_bind_a_closed_port(host: str, reuse: bool) -> None:
    with closed_port() as port, socket.socket() as other:
        if reuse:
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        with pytest.raises(OSError) as refused:
            other.bind((host, port))
    assert refused.value.errno in PORT_TAKEN_ERRNOS


def test_no_connection_list_shows_a_closed_port() -> None:
    # What portwho reads: a port held this way is free to it.
    with closed_port() as port:
        listed = psutil.net_connections("tcp")
        assert [c for c in listed if c.laddr and c.laddr.port == port] == []


class FakeServer:
    """Stands in for a kit server run with --json: refuses the first `taken` ports it is
    given the way a kit server reports a taken port, then listens until the test ends."""

    def __init__(self, taken: int = 0, kind: socket.SocketKind = socket.SOCK_STREAM) -> None:
        self.taken, self.kind = taken, kind
        self.ports: list[int] = []
        self.refused = 0
        self.stop = threading.Event()
        self.threads: list[threading.Thread] = []

    def launch(self, port: int) -> threading.Thread:
        self.ports.append(port)
        thread = threading.Thread(target=self.run, args=(port,))
        thread.start()
        self.threads.append(thread)
        return thread

    def run(self, port: int) -> None:
        if self.refused < self.taken:
            self.refused += 1
            return self.report("PORT_IN_USE")
        with socket.socket(socket.AF_INET, self.kind) as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:  # really taken by another worker: what the helper is for
                return self.report("PORT_IN_USE")
            if self.kind == socket.SOCK_STREAM:
                sock.listen()
            self.stop.wait(10)

    def report(self, code: str) -> None:
        print(json.dumps({"ok": False, "error": {"code": code}}))


@pytest.fixture
def servers() -> Iterator[list[FakeServer]]:
    made: list[FakeServer] = []
    yield made
    for server in made:
        server.stop.set()
        for thread in server.threads:
            thread.join(10)


def fake(servers: list[FakeServer], **options) -> FakeServer:
    servers.append(FakeServer(**options))
    return servers[-1]


def test_serve_returns_the_port_the_server_listens_on(servers, capsys) -> None:
    server = fake(servers)
    port = serve_on_unused_port(server.launch, capsys)
    assert port == server.ports[-1] and listens_here(port)


def test_a_taken_port_is_dropped_and_another_one_tried(servers, capsys) -> None:
    server = fake(servers, taken=2)
    port = serve_on_unused_port(server.launch, capsys)
    assert server.refused == 2 and port == server.ports[-1] and listens_here(port)
    assert capsys.readouterr().out == ""  # the reports of the taken ports are gone


def test_output_printed_before_the_server_started_is_kept(servers, capsys) -> None:
    print("before")
    serve_on_unused_port(fake(servers, taken=1).launch, capsys)
    assert capsys.readouterr().out == "before\n"


def test_a_server_that_stops_for_another_reason_is_left_for_the_test(capsys) -> None:
    def launch(port: int) -> threading.Thread:
        report = json.dumps({"ok": False, "error": {"code": "BAD_INPUT"}})
        thread = threading.Thread(target=print, args=(report,))
        thread.start()
        return thread

    serve_on_unused_port(launch, capsys)
    assert '"BAD_INPUT"' in capsys.readouterr().out


def test_serve_gives_up_when_every_port_is_taken(servers, capsys) -> None:
    server = fake(servers, taken=99)
    with pytest.raises(AssertionError, match="no free port after 3 tries"):
        serve_on_unused_port(server.launch, capsys, tries=3)
    assert server.refused == 3


def test_a_udp_server_counts_once_it_is_bound(servers, capsys) -> None:
    server = fake(servers, kind=socket.SOCK_DGRAM)
    port = serve_on_unused_port(server.launch, capsys, kind=socket.SOCK_DGRAM)
    assert listens_here(port, socket.SOCK_DGRAM) and not listens_here(port)


START = {"time": "now", "event": "start", "port": 4242}


@contextlib.contextmanager
def announcing(delay: float = 0.0) -> Iterator[threading.Thread]:
    """A thread that prints a start event after `delay` s, then runs on like a server."""
    stop = threading.Event()

    def run() -> None:
        time.sleep(delay)
        print(json.dumps(START))
        stop.wait(10)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        yield thread
    finally:
        stop.set()
        thread.join(10)


def test_reported_port_reads_the_start_event_and_keeps_the_output(capsys) -> None:
    with announcing() as server:
        assert reported_port(capsys, server) == 4242
        assert capsys.readouterr().out == json.dumps(START) + "\n"


def test_reported_port_waits_for_the_start_event(capsys) -> None:
    with announcing(delay=0.3) as server:
        assert reported_port(capsys, server) == 4242


def test_a_server_that_stops_without_a_start_event_fails_at_once(capsys) -> None:
    report = json.dumps({"ok": False, "error": {"code": "PORT_IN_USE"}})
    thread = threading.Thread(target=print, args=(report,))
    thread.start()
    started = time.monotonic()
    with pytest.raises(AssertionError, match="no start event"):
        reported_port(capsys, thread)
    assert time.monotonic() - started < 5
    assert capsys.readouterr().out == report + "\n"
