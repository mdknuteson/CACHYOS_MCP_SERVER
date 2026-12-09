#!/usr/bin/env python3
"""AI overhaul MCP HTTP (127.0.0.1 — shares cloud chat port tooling)."""

from __future__ import annotations

import argparse
import http.server
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import overhaul_mcp_lib as lib  # noqa: E402

TOOLS = [
    {"name": "overhaul_mind_boot", "description": "Mack mind boot one-liner + persona", "inputSchema": {"type": "object", "properties": {}}},
    {
        "name": "overhaul_stack_status",
        "description": "Cloud-stack paths and sibling MCP health URLs",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {"name": "overhaul_aios_health", "description": "AI_OS MCP :8109 health", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "overhaul_console_health", "description": "Antigravity web console :8110 health", "inputSchema": {"type": "object", "properties": {}}},
]
HANDLERS = {
    "overhaul_mind_boot": lambda a: lib.mind_boot(oneline=True),
    "overhaul_stack_status": lambda a: lib.cloud_stack_status(),
    "overhaul_aios_health": lambda a: lib.aios_mcp_health(),
    "overhaul_console_health": lambda a: lib.console_health(),
}


def handle_rpc(msg: dict[str, Any]) -> dict[str, Any] | None:
    req_id = msg.get("id")
    if req_id is None:
        return None
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}}, "serverInfo": {"name": "overhaul-mcp", "version": "1.0.0"}}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        fn = HANDLERS.get(str(name))
        if not fn:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "unknown tool"}}
        try:
            res = fn(params.get("arguments") or {})
            return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": json.dumps(res, indent=2)}], "isError": False}}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": json.dumps({"error": str(exc)})}], "isError": True}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "not found"}}


def run_http(host: str, port: int) -> int:
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/health":
                body = json.dumps({"service": "overhaul-mcp", "tools": list(HANDLERS)}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            if self.path != "/mcp":
                self.send_response(404)
                self.end_headers()
                return
            ln = int(self.headers.get("Content-Length") or 0)
            msg = json.loads(self.rfile.read(ln).decode())
            resp = handle_rpc(msg)
            if resp:
                body = json.dumps(resp).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

    http.server.ThreadingHTTPServer((host, port), H).serve_forever()
    return 0


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--http", action="store_true")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8114)
    args = p.parse_args()
    if args.http:
        return run_http(args.host, args.port)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())