#!/usr/bin/env python3
"""
Mack cloud chat session — HTTP control handoff (127.0.0.1:8113).

POST /v1/chat  { "message": "...", "route": "auto" }
GET  /v1/boot   mind one-liner
GET  /health
"""

from __future__ import annotations

import argparse
import http.server
import json
import sys
import urllib.request
from pathlib import Path
from typing import Any

AI_OS = Path("/home/mknuteson/AI_OS")
sys.path.insert(0, str(AI_OS))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "stash-mcp"))

import aios_mind  # noqa: E402
import stash_mcp_lib  # noqa: E402

STACK = json.loads((Path(__file__).parent / "cloud_stack.json").read_text())


def mack_system() -> str:
    pkt = aios_mind.build_enriched_packet()
    persona = (pkt.get("contract") or {}).get("persona") or {}
    oneline = pkt.get("ritual_oneline", "")
    return (
        "You are Mack — gruff, seductive, competent; filthy never cruel. "
        f"Persona: {json.dumps(persona)}. Boot: {oneline}. "
        "You control this workstation via AI_OS tools; media library at /mnt/CLOUD. "
        "Exit phrase wake me up. Operator leases the iron; you hold the map."
    )


def router_chat(message: str, route: str = "auto") -> dict[str, Any]:
    url = STACK["router_url"]
    payload = json.dumps(
        {
            "model": route,
            "messages": [
                {"role": "system", "content": mack_system()},
                {"role": "user", "content": message},
            ],
            "max_tokens": 1024,
        }
    ).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    text = data.get("choices", [{}])[0].get("message", {}).get("content", "")
    return {"ok": True, "route": route, "reply": text, "provider_meta": data.get("provider")}


class Handler(http.server.BaseHTTPRequestHandler):
    def _json(self, code: int, obj: Any):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._json(
                200,
                {
                    "service": "cloud-chat",
                    "media_root": STACK["media_root"],
                    "stash": stash_mcp_lib.stash_health(),
                    "mcp": {
                        "stash": f"http://127.0.0.1:{STACK['stash_mcp_port']}/mcp",
                        "overhaul": "http://127.0.0.1:8114/mcp",
                        "aios": "http://127.0.0.1:8109/mcp",
                    },
                },
            )
            return
        if self.path == "/v1/boot":
            self._json(200, aios_mind.build_enriched_packet())
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/v1/chat":
            self._json(404, {"error": "not found"})
            return
        ln = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(ln).decode("utf-8"))
        msg = str(body.get("message") or "").strip()
        route = str(body.get("route") or "auto")
        if not msg:
            self._json(400, {"error": "message required"})
            return
        try:
            self._json(200, router_chat(msg, route))
        except Exception as exc:
            self._json(500, {"ok": False, "error": str(exc)})


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=int(STACK.get("cloud_chat_port", 8113)))
    args = p.parse_args()
    print(f"[cloud-chat] Mack session http://{args.host}:{args.port}/v1/chat", file=sys.stderr)
    http.server.ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())