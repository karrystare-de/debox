"""Test servers that a client reaches as `localhost` at once.

On Windows `localhost` resolves to ::1 first, and a connection to a loopback port nobody
listens on is retried for about 2 s before the client tries 127.0.0.1. A test server on
127.0.0.1 only made every connection by name that much slower: three tlsinspect tests took
14 s each. These helpers listen where a client looks first.
"""

from __future__ import annotations

import errno
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Binding ::1 fails with these when the host has no IPv6 loopback; a client's ::1 attempt then
# fails at once too, so 127.0.0.1 alone is enough.
NO_IPV6_LOOPBACK = (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT)


def listen_on_loopback() -> list[socket.socket]:
    """Listening sockets on 127.0.0.1 and, where the host has an IPv6 loopback, ::1, both on
    one free port. For a server the tests reach as 127.0.0.1 and as localhost."""
    for _ in range(20):
        v4 = socket.create_server(("127.0.0.1", 0))
        if not socket.has_ipv6:
            return [v4]
        try:
            v6 = socket.create_server(("::1", v4.getsockname()[1]), family=socket.AF_INET6)
        except OSError as exc:
            if exc.errno in NO_IPV6_LOOPBACK:
                return [v4]
            # Free on 127.0.0.1 only: in use on ::1, or reserved there (Windows reserves port
            # ranges for IPv4 and IPv6 separately). Try another port.
            v4.close()
            continue
        return [v4, v6]
    raise OSError("no port is free on both 127.0.0.1 and ::1")


def localhost_http_server(handler: type[BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
    """A ThreadingHTTPServer on the first address `localhost` resolves to, the one a client
    tries first. For a server the tests reach only as localhost."""
    for family, _type, _proto, _name, address in socket.getaddrinfo(
        "localhost", 0, type=socket.SOCK_STREAM
    ):
        server_class = type("LocalhostServer", (ThreadingHTTPServer,), {"address_family": family})
        try:
            return server_class(address[:2], handler)
        except OSError:
            continue  # listed but not configured here (::1 without IPv6): the next one
    raise OSError("cannot listen on any address of localhost")
