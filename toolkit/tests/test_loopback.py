from __future__ import annotations

import socket
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler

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
