#!/usr/bin/env python3
"""
cockpit_smoke.py - Post-deploy smoke test for the live cockpit (:8100).

  python3 cockpit_smoke.py [--base http://127.0.0.1:8100] [--lan http://192.168.8.222:8100] [--vision]

Checks public routes, auth tiers (LAN lock + service token), registry-driven endpoints, the Stash bridge
plugin, HMI bridge, watchdog state and the router's vision routes. --vision additionally sends a tiny
synthetic image through Venice + Grok (spends a few tokens; never sends library media).
Exit code 0 only if every check passes. The service token is read from the environment or
~/.config/aios/secrets.env and is never printed.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

RESULTS: list[tuple[bool, str]] = []


def load_token() -> str:
    tok = os.environ.get("AIOS_SERVICE_TOKEN", "").strip()
    if tok:
        return tok
    p = Path.home() / ".config/aios/secrets.env"
    if p.is_file():
        for line in p.read_text().splitlines():
            if line.startswith("AIOS_SERVICE_TOKEN="):
                return line.split("=", 1)[1].strip().strip("'\"")
    return ""


def http(method: str, url: str, token: str = "", body: dict | None = None, timeout: float = 15.0):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            code = r.status
    except urllib.error.HTTPError as e:
        raw, code = e.read(), e.code
    except Exception as exc:
        return 0, {"_error": str(exc)}
    try:
        return code, json.loads(raw or b"{}")
    except ValueError:
        return code, {"_raw_len": len(raw)}


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((ok, name))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8100")
    ap.add_argument("--lan", default="", help="LAN URL of the cockpit; verifies the LAN lock when policy=pin")
    ap.add_argument("--vision", action="store_true", help="also run a live synthetic-image vision call")
    a = ap.parse_args()
    tok = load_token()
    check("service token available", bool(tok))

    code, d = http("GET", f"{a.base}/health")
    check("/health", code == 200 and d.get("ok"))
    for page in ("/", "/ops", "/stash", "/hmi", "/eye"):
        code, _ = http("GET", f"{a.base}{page}")
        check(f"page {page}", code == 200)

    code, st = http("GET", f"{a.base}/api/auth/status")
    check("/api/auth/status", code == 200 and "tier" in st, f"tier={st.get('tier')} policy={st.get('lan_policy')} pin={st.get('pin_enabled')}")

    code, _ = http("GET", f"{a.base}/api/pulse", tok)
    check("/api/pulse (token)", code == 200)
    code, d = http("GET", f"{a.base}/ready", tok)
    check("/ready deep check", code == 200 and d.get("ok"), json.dumps(d.get("checks")))
    code, d = http("GET", f"{a.base}/api/services", tok)
    down = [s["unit"] for s in d.get("services", []) if not s.get("up")]
    check("/api/services", code == 200 and len(d.get("services", [])) >= 10, f"{len(d.get('services', []))} services, down={down}")
    code, d = http("GET", f"{a.base}/api/watchdog", tok)
    rep = d.get("report", {})
    check("/api/watchdog nominal", code == 200 and rep.get("status") in ("nominal", "starting", "healed"), f"status={rep.get('status')} alerts={rep.get('alerts')}")
    code, d = http("GET", f"{a.base}/api/network", tok)
    check("/api/network from registry", code == 200 and len(d.get("services", [])) >= 10)
    code, d = http("GET", f"{a.base}/api/stash/status", tok)
    check("/api/stash/status", code == 200 and d.get("stash_ok"), f"scenes={(d.get('stats') or {}).get('scene_count')}")
    code, d = http("GET", f"{a.base}/api/ops/rollup", tok)
    check("/api/ops/rollup", code == 200 and d.get("ok"), f"ctl={d.get('aios_ctl_version')} board={len(d.get('board_items', []))} changes={len(d.get('changes_log', []))}")
    code, d = http("POST", f"{a.base}/api/ops/ctl", tok, {"args": ["version"]})
    check("/api/ops/ctl version", code == 200 and d.get("ok"), (d.get("output") or "")[:60])
    code, d = http("GET", f"{a.base}/api/ops/backchannel/state", tok)
    check("/api/ops/backchannel/state", code == 200 and d.get("ok"), f"sha={(d.get('live_summary') or {}).get('overall_sha256')} pkgs={(d.get('live_summary') or {}).get('packages_count')} drift={(d.get('drift') or {}).get('change_count')}")
    code, d = http("GET", f"{a.base}/api/vision/catalog", tok)
    check("/api/vision/catalog", code == 200 and len(d.get("engines", [])) == 3)
    code, d = http("POST", f"{a.base}/api/vision/analyze", tok, {"source": {"kind": "nope"}})
    check("/api/vision/analyze rejects bad source", code == 400)
    code, _ = http("GET", f"{a.base}/api/media/file?path=/etc/passwd", tok)
    check("path traversal blocked", code in (403, 404))
    code, d = http("GET", "http://127.0.0.1:5002/status")
    check("HMI control API", code == 200)

    # Stash bridge plugin registered
    try:
        import subprocess

        cfg = Path("/mnt/nvme-fast/scratch/cloud-stack/stash-runtime/config/config.yml").read_text()
        key = next(l.split(":", 1)[1].strip().strip("'\"") for l in cfg.splitlines() if l.startswith("api_key:"))
        req = urllib.request.Request("http://127.0.0.1:9999/graphql", data=json.dumps({"query": "{ plugins { id enabled } }"}).encode(), headers={"ApiKey": key, "Content-Type": "application/json"})
        plugins = json.load(urllib.request.urlopen(req, timeout=8))["data"]["plugins"]
        check("Stash plugin AIOSCockpitBridge enabled", any(p["id"] == "AIOSCockpitBridge" and p["enabled"] for p in plugins))
    except Exception as exc:
        check("Stash plugin AIOSCockpitBridge enabled", False, str(exc)[:80])

    # router vision routes
    try:
        cfg = json.loads((Path(__file__).resolve().parent / "router_config.json").read_text())
        check("router vision routes", all(r in cfg["routes"] for r in ("vision-venice", "vision-grok", "vision-grok-deep")))
    except Exception as exc:
        check("router vision routes", False, str(exc)[:80])

    if a.lan:
        code, _ = http("GET", f"{a.lan}/api/pulse")
        expect_locked = st.get("lan_policy") == "pin" and not st.get("pin_enabled")
        check("LAN unauthenticated access", code in (401, 200), f"HTTP {code}")
        if expect_locked or st.get("pin_enabled"):
            check("LAN is locked without credentials", code == 401)
        code, _ = http("GET", f"{a.lan}/api/pulse", tok)
        check("LAN + service token", code == 200)

    if a.vision:
        from PIL import Image, ImageDraw

        im = Image.new("RGB", (320, 180), (30, 60, 140))
        ImageDraw.Draw(im).ellipse((60, 30, 160, 130), fill=(220, 40, 40))
        buf = io.BytesIO()
        im.save(buf, "JPEG")
        code, d = http("POST", f"{a.base}/api/vision/analyze", tok, {"source": {"kind": "frame", "image_b64": base64.b64encode(buf.getvalue()).decode()}, "engines": ["venice", "grok"], "max_tokens": 80}, timeout=120)
        for r in d.get("results", []):
            check(f"vision engine {r.get('engine')}", bool(r.get("ok")), f"{r.get('model')} {r.get('latency_ms')}ms {r.get('error', '')}")

    failed = [n for ok, n in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed" + (f"; FAILED: {failed}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
