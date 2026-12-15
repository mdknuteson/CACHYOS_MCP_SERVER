"""JSON-RPC dispatch. No tool knowledge."""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from aios import config
from aios.errors import AiosError
from aios.mcp import registry, validate


def handle_rpc(msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if req_id is None:
        return None

    if method == "initialize":
        asked = str(params.get("protocolVersion") or config.DEFAULT_VERSION)
        agreed = asked if asked in config.SUPPORTED_VERSIONS else config.DEFAULT_VERSION
        return {"jsonrpc": "2.0", "id": req_id, "result": {
            "protocolVersion": agreed,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "aios-mcp", "version": "3.0.0"},
        }}

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": registry.listing()}}

    if method == "tools/call":
        name = str(params.get("name") or "")
        tool = registry.REGISTRY.get(name)
        if tool is None:
            return {"jsonrpc": "2.0", "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown tool: {name}"}}
        try:
            args = validate.check(tool.schema, params.get("arguments") or {})
            out = registry.dispatch(name, args)
            return {"jsonrpc": "2.0", "id": req_id, "result": {
                "content": [{"type": "text",
                             "text": json.dumps(out, indent=2, ensure_ascii=False)}],
                "isError": False,
            }}
        except AiosError as exc:
            return {"jsonrpc": "2.0", "id": req_id, "result": {
                "content": [{"type": "text",
                             "text": json.dumps({"ok": False, "error": exc.message})}],
                "isError": True,
            }}
        except Exception as exc:  # noqa: BLE001
            return {"jsonrpc": "2.0", "id": req_id, "result": {
                "content": [{"type": "text",
                             "text": json.dumps({"ok": False, "error": str(exc)})}],
                "isError": True,
            }}

    return {"jsonrpc": "2.0", "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS MCP server")
    p.add_argument("--http", action="store_true")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8109)
    args = p.parse_args()
    if args.http:
        from aios.mcp.transport_http import run
        return run(args.host, args.port)
    from aios.mcp.transport_stdio import run
    return run()


if __name__ == "__main__":
    sys.exit(main())
