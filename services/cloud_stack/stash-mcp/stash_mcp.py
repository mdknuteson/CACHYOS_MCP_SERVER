#!/usr/bin/env python3
"""Stash MCP HTTP server (127.0.0.1:8112/mcp)."""

from __future__ import annotations

import argparse
import http.server
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import stash_mcp_lib as lib  # noqa: E402

TOOLS = [
    {
        "name": "stash_health",
        "description": "Check Stash GraphQL API reachability and version",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "stash_stats",
        "description": "Library counts (scenes, studios, performers, tags)",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "stash_find_scenes",
        "description": "Search Stash scenes by text and optional tags",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": ""},
                "tags": {"type": "array", "items": {"type": "string"}},
                "per_page": {"type": "integer", "default": 10},
                "page": {"type": "integer", "default": 1},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "stash_taste_rank",
        "description": "Rank scenes using default handoff Eros tags (Hairy, Bear, Leather, Daddy, Beard)",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "default": 12}},
            "additionalProperties": False,
        },
    },
]

HANDLERS = {
    "stash_health": lambda a: lib.stash_health(),
    "stash_stats": lambda a: lib.stash_stats(),
    "stash_find_scenes": lambda a: lib.stash_find_scenes(
        query=str(a.get("query") or ""),
        tags=a.get("tags"),
        per_page=int(a.get("per_page") or 10),
        page=int(a.get("page") or 1),
    ),
    "stash_taste_rank": lambda a: lib.stash_taste_rank(limit=int(a.get("limit") or 12)),
}


def handle_rpc(msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}
    if req_id is None:
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "stash-mcp", "version": "1.0.0"},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        fn = HANDLERS.get(name)
        if not fn:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"Unknown tool: {name}"}}
        try:
            res = fn(args)
            text = json.dumps(res, indent=2, ensure_ascii=False)
            return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": text}], "isError": False}}
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)})}], "isError": True},
            }
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown method: {method}"}}


def run_http(host: str, port: int) -> int:
    class H(http.server.BaseHTTPRequestHandler):
        def _send(self, code: int, obj: Any | None = None):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8") if obj is not None else b""
            self.send_response(code)
            if obj is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health":
                self._send(200, {"status": "ok", "service": "stash-mcp", "tools": [t["name"] for t in TOOLS]})
                return
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/mcp":
                self._send(404, {"error": "not found"})
                return
            ln = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(min(ln, 2_000_000)).decode("utf-8", errors="replace")
            msg = json.loads(raw)
            resp = handle_rpc(msg)
            if resp is not None:
                self._send(200, resp)

    http.server.ThreadingHTTPServer((host, port), H).serve_forever()
    return 0


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--http", action="store_true")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8112)
    args = p.parse_args()
    if args.http:
        print(f"[stash-mcp] http://{args.host}:{args.port}/mcp", file=sys.stderr)
        return run_http(args.host, args.port)
    p.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())