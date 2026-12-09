#!/usr/bin/env python3
"""
aios_browser.py - Host CLI client for the isolated AI_OS Browser VM (127.0.0.1:8108)

Usage:
  aios_browser.py status
  aios_browser.py fetch <url> [--wait 800] [--screenshot /path/to/out.png]
  aios_browser.py state [--screenshot /path/to/out.png]
  aios_browser.py interact [--url <url>] --actions '<json-list>' [--screenshot /path/to/out.png]
  aios_browser.py reset [--clear-profile]
  aios_browser.py vnc-url
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API_BASE = "http://127.0.0.1:8108"
NOVNC_URL = "http://127.0.0.1:6080/vnc.html?autoconnect=1&resize=scale"
TOKEN_FILE = Path("/mnt/nvme-fast/scratch/.aios_bridge_token")


def load_token() -> str:
    if not TOKEN_FILE.is_file():
        raise FileNotFoundError(f"Bridge token not found: {TOKEN_FILE}")
    return TOKEN_FILE.read_text(encoding="utf-8").strip()


def api_call(method: str, path: str, payload: dict | None = None, auth: bool = True, timeout: int = 80) -> dict:
    headers = {"Accept": "application/json"}
    if auth:
        headers["Authorization"] = f"Bearer {load_token()}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(f"{API_BASE}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return json.loads(body)
        except Exception:
            return {"ok": False, "http_status": exc.code, "error": body}


def maybe_save_screenshot(resp: dict, out_path: str) -> None:
    if not out_path:
        return
    res = resp.get("result") if isinstance(resp, dict) else None
    if isinstance(res, dict) and res.get("screenshot_b64"):
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(base64.b64decode(res.pop("screenshot_b64")))
        res["screenshot_saved"] = str(p)


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS Isolated Browser VM Client")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Check Browser VM health")
    sub.add_parser("vnc-url", help="Print live noVNC human takeover URL")

    pf = sub.add_parser("fetch", help="Navigate visible VM browser to URL and extract text/links")
    pf.add_argument("url")
    pf.add_argument("--wait", type=int, default=800, help="Post-load settle wait in ms")
    pf.add_argument("--max-chars", type=int, default=12000)
    pf.add_argument("--screenshot", default="", help="Optional PNG output path")

    ps = sub.add_parser("state", help="Inspect current open browser tab (e.g. after human login in noVNC)")
    ps.add_argument("--max-chars", type=int, default=12000)
    ps.add_argument("--screenshot", default="", help="Optional PNG output path")

    pi = sub.add_parser("interact", help="Run explicit browser actions in visible VM window")
    pi.add_argument("--url", default="")
    pi.add_argument("--actions", required=True, help="JSON list of action dicts")
    pi.add_argument("--max-chars", type=int, default=12000)
    pi.add_argument("--screenshot", default="", help="Optional PNG output path")

    pr = sub.add_parser("reset", help="Reset browser tab (or wipe persistent profile)")
    pr.add_argument("--clear-profile", action="store_true")

    args = p.parse_args()
    if args.cmd == "vnc-url":
        print(NOVNC_URL)
        return 0
    if args.cmd == "status":
        print(json.dumps(api_call("GET", "/health", auth=False, timeout=10), indent=2))
        return 0
    if args.cmd == "fetch":
        resp = api_call(
            "POST",
            "/v1/browse/fetch",
            {
                "url": args.url,
                "wait_ms": args.wait,
                "max_chars": args.max_chars,
                "screenshot": bool(args.screenshot),
            },
        )
        maybe_save_screenshot(resp, args.screenshot)
        print(json.dumps(resp, indent=2))
        return 0 if resp.get("ok") else 1
    if args.cmd == "state":
        qs = urllib.parse.urlencode({"max_chars": args.max_chars, "screenshot": "1" if args.screenshot else "0"})
        resp = api_call("GET", f"/v1/browse/state?{qs}")
        maybe_save_screenshot(resp, args.screenshot)
        print(json.dumps(resp, indent=2))
        return 0 if resp.get("ok") else 1
    if args.cmd == "interact":
        actions = json.loads(args.actions)
        payload = {
            "actions": actions,
            "max_chars": args.max_chars,
            "screenshot": bool(args.screenshot),
        }
        if args.url:
            payload["url"] = args.url
        resp = api_call("POST", "/v1/browse/interact", payload)
        maybe_save_screenshot(resp, args.screenshot)
        print(json.dumps(resp, indent=2))
        return 0 if resp.get("ok") else 1
    if args.cmd == "reset":
        resp = api_call("POST", "/v1/browse/reset", {"clear_profile": bool(args.clear_profile)})
        print(json.dumps(resp, indent=2))
        return 0 if resp.get("ok") else 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
