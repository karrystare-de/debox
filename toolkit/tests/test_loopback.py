from __future__ import annotations

import errno
import itertools
import socket
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler

import pytest

from loopback import listen_on_loopback, localhost_http_server

# A client that met no listener on ::1 first would have waited about 2 s on Windows.
AT_ONCE_S = 1.5


def connect_s(host: str, port: int) -> float:
    start = time.monotonic()
    with socket.create_connection((host, port), timeout=5):
        return time.monotonic() - start


def test_loopback_sockets_share_one_port_and_answer_both_names() -> None:
    socks = listen_on_loopback()
    try:
        ports = {sock.getsockname()[1] for sock in socks}
        assert len(ports) == 1
        port = ports.pop()
        assert connect_s("127.0.0.1", port) < AT_ONCE_S
        assert connect_s("localhost", port) < AT_ONCE_S
    finally:
        for sock in socks:
            sock.close()


class Hello(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 (http.server's name)
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"hi")

    def log_message(self, *args: object) -> None:
        pass


def test_localhost_http_server_answers_by_name_at_once() -> None:
    server = localhost_http_server(Hello)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        start = time.monotonic()
        url = f"http://localhost:{server.server_port}/"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=5) as response:
            assert response.read() == b"hi"
        assert time.monotonic() - start < AT_ONCE_S
    finally:
        server.shutdown()
        server.server_close()


class FakeServer:
    def __init__(self, address: tuple[str, int]) -> None:
        self.address, self.closed = address, False

    def getsockname(self) -> tuple[str, int]:
        return self.address

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def binds(monkeypatch: pytest.MonkeyPatch) -> tuple[list[FakeServer], list[int]]:
    """Fake binds: 127.0.0.1 takes ports 50001, 50002, ...; ::1 fails with each errno queued
    in the second list, then succeeds."""
    made: list[FakeServer] = []
    ipv6_errors: list[int] = []
    ports = itertools.count(50001)

    def create_server(address, *, family=socket.AF_INET, **_options):
        if family == socket.AF_INET6 and ipv6_errors:
            raise OSError(ipv6_errors.pop(0), "bind failed")
        host, port = address
        made.append(FakeServer((host, port or next(ports))))
        return made[-1]

    monkeypatch.setattr(socket, "create_server", create_server)
    monkeypatch.setattr(socket, "has_ipv6", True)
    return made, ipv6_errors


def test_a_port_taken_or_reserved_on_ipv6_is_skipped(binds) -> None:
    made, ipv6_errors = binds
    # WSAEACCES: Windows reserves port ranges (Hyper-V), separately for IPv4 and IPv6.
    ipv6_errors += [errno.EADDRINUSE, getattr(errno, "WSAEACCES", errno.EACCES)]
    socks = listen_on_loopback()
    assert [s.getsockname() for s in socks] == [("127.0.0.1", 50003), ("::1", 50003)]
    assert [s.closed for s in made] == [True, True, False, False]


@pytest.mark.parametrize("code", [errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT])
def test_without_an_ipv6_loopback_it_listens_on_ipv4_only(binds, code: int) -> None:
    made, ipv6_errors = binds
    ipv6_errors.append(code)
    assert listen_on_loopback() == made == [made[0]]
    assert made[0].getsockname() == ("127.0.0.1", 50001) and not made[0].closed


def test_a_host_without_ipv6_listens_on_ipv4_only(binds, monkeypatch) -> None:
    monkeypatch.setattr(socket, "has_ipv6", False)
    assert [s.getsockname() for s in listen_on_loopback()] == [("127.0.0.1", 50001)]


def test_it_gives_up_when_no_port_is_free_on_both(binds) -> None:
    made, ipv6_errors = binds
    ipv6_errors += [errno.EADDRINUSE] * 100
    with pytest.raises(OSError, match="no port is free"):
        listen_on_loopback()
    assert made and all(s.closed for s in made)
