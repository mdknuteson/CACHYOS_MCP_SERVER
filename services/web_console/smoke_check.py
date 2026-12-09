#!/usr/bin/env python3
"""Post-edit and post-restart smoke check for Antigravity OS Control Center (:8110)."""

from __future__ import annotations

import json
import py_compile
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
TOKEN_PATH = Path.home() / ".config" / "antigravity-web-console" / "token"
BASE_URL = "http://127.0.0.1:8110"


def check_static() -> None:
    for fname in ("server.py", "engines.py", "hw_ops.py", "bulletin.py", "bulletin_cli.py", "test_bulletin.py"):
        py_compile.compile(str(APP_DIR / fname), doraise=True)
    for rea_py in sorted((APP_DIR / "rea").glob("*.py")):
        py_compile.compile(str(rea_py), doraise=True)
    for rtr_py in sorted((APP_DIR / "router").glob("*.py")):
        py_compile.compile(str(rtr_py), doraise=True)
    for cld_py in sorted((APP_DIR / "cloud").glob("*.py")):
        py_compile.compile(str(cld_py), doraise=True)
    html = (APP_DIR / "index.html").read_text(encoding="utf-8")
    assert "<title>Antigravity OS Control Center</title>" in html, "index.html missing expected title!"
    assert "Folder path" not in html[:4000], "index.html looks like a directory listing!"
    assert "view-hwops" in html and "/api/hw/chat" in html, "index.html missing Venice HW & Ops dashboard!"
    assert "view-rea" in html and "/rea/stream" in html, "index.html missing REA Dispatcher tab!"
    assert "view-board" in html and "fairyDrawer" in html and "/api/board/items" in html, "index.html missing Bulletin Board UI!"
    assert "view-cloud" in html and "/api/cloud/overview" in html and "cloudPhotoGrid" in html, "index.html missing Cloud domain UI!"
    assert "thoughtPanel" in html and "thoughtFeed" in html and "turnStateBanner" in html, "index.html missing Live Side Channel thinking panel!"
    srv_src = (APP_DIR / "server.py").read_text(encoding="utf-8")
    assert "thinking_json" in srv_src and "/live" in srv_src and "AgyTranscriptTailer" in srv_src, "server.py missing Live Side Channel backend wiring!"
    assert "/rea/stream" in srv_src and "/rea/health" in srv_src, "server.py missing REA endpoints!"
    assert "/api/board/items" in srv_src and "BULLETIN_DISPATCHER" in srv_src, "server.py missing Bulletin Board backend wiring!"
    assert "/api/cloud/overview" in srv_src and "CLOUD_MANAGER" in srv_src, "server.py missing Cloud domain backend wiring!"
    assert len(html.encode("utf-8")) > 50_000, f"index.html unexpectedly small ({len(html)} chars)"
    assert (APP_DIR / "USER_PREFS.md").is_file(), "USER_PREFS.md missing"
    print(f"[OK] static checks: py_compile passed (incl. bulletin/*, rea/*, router/*, cloud/*), index.html={len(html.encode('utf-8'))} bytes")


def check_live() -> None:
    for path in ("/", "/hwops", "/rea", "/board", "/cloud"):
        with urllib.request.urlopen(f"{BASE_URL}{path}", timeout=5) as r:
            body = r.read().decode("utf-8")
            assert r.status == 200, f"GET {path} returned {r.status}"
            assert "<title>Antigravity OS Control Center</title>" in body, f"Live {path} does not serve Console UI"

    # Unauthenticated /rea/health, /api/board/items, /api/cloud/overview must reject with 401
    for unauth_ep in ("/rea/health", "/api/board/items", "/api/cloud/overview"):
        try:
            urllib.request.urlopen(f"{BASE_URL}{unauth_ep}", timeout=5)
            raise AssertionError(f"Unauthenticated GET {unauth_ep} unexpectedly succeeded!")
        except urllib.error.HTTPError as exc:
            assert exc.code == 401, f"Expected 401 on unauth {unauth_ep}, got {exc.code}"

    with urllib.request.urlopen(f"{BASE_URL}/api/auth/status", timeout=5) as r:
        st = json.loads(r.read().decode("utf-8"))
        assert "authenticated" in st, "Bad /api/auth/status payload"

    token = TOKEN_PATH.read_text(encoding="utf-8").strip() if TOKEN_PATH.is_file() else ""
    if not token:
        print("[WARN] No token file found; skipping authenticated endpoint checks")
        return

    headers = {"Authorization": f"Bearer {token}"}
    for ep in ("/api/health", "/api/engines", "/api/preferences", "/api/os/overview", "/api/conversations", "/api/hw/telemetry", "/api/hw/chat/history", "/api/board/items", "/api/board/status", "/api/board/settings", "/api/cloud/overview", "/api/cloud/providers", "/rea/health", "/rea/models"):
        req = urllib.request.Request(f"{BASE_URL}{ep}", headers=headers)
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8"))
            assert r.status == 200, f"GET {ep} returned {r.status}"
            if ep == "/api/health":
                assert data.get("ok") is True, "/api/health ok != True"
            elif ep == "/rea/health":
                assert data.get("key") == "ok", f"/rea/health key != ok: {data}"
                assert data.get("port") == 8110, "/rea/health port != 8110"
            elif ep == "/rea/models":
                assert "models" in data and "classes" in data, "/rea/models missing models/classes"
                assert len(data["classes"]) == 23, f"Expected 23 REA classes, got {len(data['classes'])}"
                assert "…" in str((data.get("keys") or {}).get("VENICE_API_KEY") or ""), "VENICE_API_KEY must be fingerprinted"
            elif ep == "/api/preferences":
                assert isinstance(data.get("content"), str), "/api/preferences missing content"
            elif ep == "/api/os/overview":
                assert "alerts" in data and "cockpit" in data, "/api/os/overview missing alerts/cockpit"
            elif ep == "/api/hw/telemetry":
                assert data.get("venice", {}).get("ready") is True, "/api/hw/telemetry venice not ready"
                assert data.get("sudo", {}).get("aios_ctl_ready") is True, "/api/hw/telemetry aios_ctl not ready"
            elif ep == "/api/conversations":
                convs = data.get("conversations") or []
                if convs:
                    cid = convs[0]["id"]
                    lreq = urllib.request.Request(f"{BASE_URL}/api/conversations/{cid}/live", headers=headers)
                    with urllib.request.urlopen(lreq, timeout=10) as lr:
                        ldata = json.loads(lr.read().decode("utf-8"))
                        assert lr.status == 200 and "is_running" in ldata, f"Bad /api/conversations/{cid}/live payload"
    print("[OK] live HTTP checks: /, /hwops, /rea, /rea/health (401 unauth + 200 auth), /rea/models, /api/auth/status, /api/health, /api/engines, /api/preferences, /api/os/overview, /api/conversations (+ /live), /api/hw/telemetry, /api/hw/chat/history")


def main() -> int:
    check_static()
    if "--static-only" not in sys.argv:
        check_live()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
