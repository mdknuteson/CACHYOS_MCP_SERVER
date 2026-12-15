import json
import socket
import threading
import time
import urllib.error
import urllib.request

import pytest

from aios.mcp import transport_http


@pytest.fixture()
def server(monkeypatch):
    monkeypatch.setenv("AIOS_MCP_TOKEN", "t0ken")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    threading.Thread(
        target=transport_http.run, args=("127.0.0.1", port), daemon=True
    ).start()
    for _ in range(50):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1)
            break
        except OSError:
            time.sleep(0.1)
    yield port


def _post(port, body, headers=None):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/mcp", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", **(headers or {})}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.headers


def test_401_without_token(server):
    assert _post(server, {})[0] == 401


def test_200_with_token(server):
    code, _ = _post(server, {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                    {"Authorization": "Bearer t0ken"})
    assert code == 200


def test_session_header_on_initialize(server):
    _, headers = _post(server, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                "params": {}}, {"Authorization": "Bearer t0ken"})
    assert headers.get("Mcp-Session-Id")


def test_bad_origin_403(server):
    code, _ = _post(server, {}, {"Authorization": "Bearer t0ken",
                                 "Origin": "https://evil.example"})
    assert code == 403


def test_large_body_413(server):
    code, _ = _post(server, {"pad": "x" * 9_000_000}, {"Authorization": "Bearer t0ken"})
    assert code == 413
