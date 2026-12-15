#!/usr/bin/env python3
"""Thin Phase 3-4 compatibility shim for aios-mcp (deleted in Phase 5)."""
from __future__ import annotations

import argparse
import http.server
import json
import sys
from pathlib import Path
from typing import Any

_SERVICE_DIR = Path(__file__).resolve().parent
if str(_SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(_SERVICE_DIR))

from aios.mcp import registry  # noqa: E402
from aios.mcp.server import handle_rpc  # noqa: E402

TOOLS = registry.listing()


def run_stdio() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        resp = handle_rpc(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


def run_http(host: str, port: int) -> int:
    class MCPHandler(http.server.BaseHTTPRequestHandler):
        def _send(self, code: int, obj: Any | None = None) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8") if obj is not None else b""
            self.send_response(code)
            if obj is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == "/health":
                self._send(
                    200,
                    {
                        "status": "ok",
                        "service": "aios-mcp",
                        "version": "3.0.0",
                        "tools": [t["name"] for t in registry.listing()],
                    },
                )
                return
            self._send(404, {"error": "not found"})

        def do_DELETE(self) -> None:
            if self.path == "/mcp":
                self._send(204)
                return
            self._send(404, {"error": "not found"})

        def do_POST(self) -> None:
            if self.path != "/mcp":
                self._send(404, {"error": "not found"})
                return
            ln = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(min(ln, 4_000_000)).decode("utf-8", errors="replace")
            try:
                msg = json.loads(raw)
            except Exception as exc:
                self._send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})
                return
            if isinstance(msg, list):
                replies = [r for r in (handle_rpc(m) for m in msg if isinstance(m, dict)) if r is not None]
                self._send(200 if replies else 202, replies if replies else None)
                return
            resp = handle_rpc(msg)
            self._send(202 if resp is None else 200, resp)

        def log_message(self, *args: Any) -> None:
            pass

    print(
        f"[aios-mcp] Streamable HTTP MCP listening on http://{host}:{port}/mcp ({len(registry.REGISTRY)} tools)",
        file=sys.stderr,
        flush=True,
    )
    http.server.ThreadingHTTPServer((host, port), MCPHandler).serve_forever()
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS Local MCP Tool Server (Stdio + Streamable HTTP)")
    p.add_argument("--http", action="store_true", help="Run Streamable HTTP server instead of stdio")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8109)
    args = p.parse_args()
    if args.http:
        return run_http(args.host, args.port)
    return run_stdio()


if __name__ == "__main__":
    sys.exit(main())
