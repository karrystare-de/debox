from __future__ import annotations

import json
import socket
import threading
import urllib.request

import pytest

from ports import reported_port
from tool_harness import load_util

wc = load_util("webhookcatch")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(wc, "DEFAULT_ENV", tmp_path / "none")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")


def start(capsys, argv, env=None):
    # Port 0 through the setting: webhookcatch reads --port 0 as no --port.
    environ = {"WEBHOOKCATCH_PORT": "0", **(env or {})}
    box = {}
    thread = threading.Thread(
        target=lambda: box.setdefault("code", wc.main(["--json", *argv], environ)), daemon=True
    )
    thread.start()
    return reported_port(capsys, thread), thread, box


def send(port, path, data=None, headers=None, method=None):
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data,
                                     headers=headers or {}, method=method)  # fmt: skip
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.status, response.read()


def output(capsys):
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    return lines[:-1], lines[-1]


def test_catches_prints_and_saves_with_secrets_hidden(tmp_path, capsys):
    token = "tok-" + "hook1"
    port, thread, box = start(capsys, ["--count", "2", "--save", str(tmp_path / "caught"),
                                       "--status", "202"])  # fmt: skip
    status, body = send(
        port,
        f"/hook?api_key={token}x",
        b'{"order": 42}',
        {"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    assert status == 202 and json.loads(body) == {"ok": True}
    send(port, "/second", b"a=1&b=2", {"Content-Type": "application/x-www-form-urlencoded"})
    thread.join(10)
    assert box["code"] == 0
    events, summary = output(capsys)
    requests = [e for e in events if e["event"] == "request"]
    assert requests[0]["body"] == {"order": 42} and requests[1]["body"] == {"a": "1", "b": "2"}
    assert summary["result"]["requests"] == 2
    saved = sorted((tmp_path / "caught").iterdir())
    assert [p.name for p in saved] == ["00001-post.json", "00002-post.json"]
    everything = json.dumps(events) + json.dumps(summary) + saved[0].read_text(encoding="utf-8")
    assert token not in everything


def test_duration_stops_without_requests(capsys):
    port, thread, box = start(capsys, ["--duration", "0.5"])
    thread.join(10)
    assert box["code"] == 0
    _, summary = output(capsys)
    assert summary["result"]["requests"] == 0 and summary["result"]["port"] == port


def test_port_in_use(capsys):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        code = wc.main(["--json", "--port", str(port), "--duration", "0.2"], {})
    data = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert code == 1 and data["error"]["code"] == "PORT_IN_USE"


def test_bad_status(capsys):
    code = wc.main(["--json", "--status", "700", "--duration", "0.1"], {})
    assert code == 2


def test_binary_body_is_summarised():
    assert wc.body_view(b"\x00\x01\x02", "application/octet-stream") == "<3 bytes of binary>"
    assert wc.body_view(b"plain words", "text/plain") == "plain words"
