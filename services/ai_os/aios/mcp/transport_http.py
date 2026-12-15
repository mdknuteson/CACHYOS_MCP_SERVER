"""Streamable HTTP transport: auth, origin, sessions, body limits, concurrency."""
from __future__ import annotations

import hmac
import json
import secrets as _secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from aios import config
from aios.mcp import registry
from aios.mcp.server import handle_rpc

_SESSIONS: dict[str, float] = {}
_SESS_LOCK = threading.Lock()
_GATE = threading.BoundedSemaphore(config.MAX_CONCURRENCY)


def _prune() -> None:
    cutoff = time.time() - config.SESSION_TTL
    with _SESS_LOCK:
        for sid in [s for s, t in _SESSIONS.items() if t < cutoff]:
            _SESSIONS.pop(sid, None)


def _token() -> str:
    import os
    return os.environ.get(config.MCP_TOKEN_ENV, "").strip()


def _origins() -> set[str]:
    import os
    return {o.strip() for o in os.environ.get(config.MCP_ORIGINS_ENV, "").split(",") if o.strip()}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = config.HANDLER_TIMEOUT

    # ---- plumbing ----
    def _send(self, code: int, obj: Any = None, headers: dict[str, str] | None = None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode() if obj is not None else b""
        self.send_response(code)
        if obj is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _authorized(self) -> bool:
        tok = _token()
        if not tok:
            return True
        hdr = self.headers.get("Authorization") or ""
        return hdr.startswith("Bearer ") and hmac.compare_digest(hdr[7:].strip(), tok)

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        if origin in _origins():
            return True
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        return urllib.parse.urlparse(origin).hostname == host

    def _read_body(self) -> tuple[bytes, bool]:
        limit = config.MAX_BODY_BYTES
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            out = bytearray()
            while True:
                line = self.rfile.readline(64).strip()
                if not line:
                    break
                size = int(line.split(b";")[0], 16)
                if size == 0:
                    self.rfile.readline(2)
                    break
                out += self.rfile.read(size)
                self.rfile.read(2)
                if len(out) > limit:
                    return bytes(out[:limit]), False
            return bytes(out), True
        try:
            ln = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            ln = 0
        if ln > limit:
            self.rfile.read(limit)
            return bytes(limit), False
        return self.rfile.read(ln), True

    def _session(self) -> str | None:
        sid = self.headers.get("Mcp-Session-Id")
        if not sid:
            return None
        with _SESS_LOCK:
            return sid if sid in _SESSIONS else None

    # ---- verbs ----
    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"status": "ok", "service": "aios-mcp", "version": "3.0.0",
                             "tools": len(registry.REGISTRY)})
            return
        self._send(404, {"error": "not found"})

    def do_DELETE(self):
        if self.path != "/mcp":
            self._send(404, {"error": "not found"})
            return
        sid = self.headers.get("Mcp-Session-Id")
        with _SESS_LOCK:
            if sid and sid not in _SESSIONS:
                self._send(404, {"error": "unknown session"})
                return
            _SESSIONS.pop(sid or "", None)
        self._send(204)

    def do_POST(self):
        if self.path != "/mcp":
            self._send(404, {"error": "not found"})
            return
        if not self._authorized():
            self._send(401, {"error": "unauthorized"}, {"Connection": "close"})
            return
        if not self._origin_ok():
            self._send(403, {"error": "bad origin"}, {"Connection": "close"})
            return
        if not _GATE.acquire(blocking=False):
            self._send(503, {"error": "busy"}, {"Connection": "close"})
            return
        try:
            raw, complete = self._read_body()
            if not complete:
                self._send(413, {"error": "body too large"}, {"Connection": "close"})
                return
            try:
                msg = json.loads(raw)
            except ValueError as exc:
                self._send(400, {"jsonrpc": "2.0", "id": None,
                                 "error": {"code": -32700, "message": str(exc)}})
                return

            extra: dict[str, str] = {}
            if isinstance(msg, dict) and msg.get("method") == "initialize":
                _prune()
                sid = _secrets.token_urlsafe(24)
                with _SESS_LOCK:
                    _SESSIONS[sid] = time.time()
                extra["Mcp-Session-Id"] = sid

            if isinstance(msg, list):
                replies = [r for r in (handle_rpc(m) for m in msg if isinstance(m, dict)) if r]
                self._send(200 if replies else 202, replies or None, extra)
                return
            resp = handle_rpc(msg)
            self._send(202 if resp is None else 200, resp, extra)
        finally:
            _GATE.release()

    def log_message(self, *a):
        pass


def run(host: str, port: int) -> int:
    print(f"[aios-mcp] http://{host}:{port}/mcp ({len(registry.REGISTRY)} tools)", flush=True)
    ThreadingHTTPServer((host, port), Handler).serve_forever()
    return 0
