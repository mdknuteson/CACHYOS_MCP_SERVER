"""USCSS Nostromo // MU-TH-UR 6000 — Shared Runtime Paths, Constants & Low-Level Helpers."""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

AI_OS_DIR = Path("/home/mknuteson/AI_OS")
WEB_DIR = AI_OS_DIR / "web"
if str(AI_OS_DIR) not in sys.path:
    sys.path.insert(0, str(AI_OS_DIR))

import aios_cockpit_auth as auth
import aios_grok_archive

KNOWLEDGE_DB = AI_OS_DIR / "os_knowledge.db"
MEMORY_DB = AI_OS_DIR / "aios_memory.db"
ROUTER_CFG = AI_OS_DIR / "router_config.json"
ROUTER_CHAT_URL = "http://127.0.0.1:8099/v1/chat/completions"
TELEMETRY_DB = Path("/mnt/nvme-fast/scratch/telemetry.db")
ROUTER_DB = Path("/mnt/nvme-fast/scratch/router.db")
HMI_STATE_FILE = Path("/mnt/nvme-fast/scratch/aios_hmi_state.json")
FAVORITES_FILE = aios_grok_archive.DEFAULT_PERSONA_DIR / "favorites.json"
GROK_HOME = Path(os.environ.get("AIOS_GROK_HOME", "/home/arkan/.grok"))
GROK_BIN = Path(os.environ.get("AIOS_GROK_BIN", GROK_HOME / "bin" / "grok"))

MAX_BODY_BYTES = int(os.environ.get("AIOS_COCKPIT_MAX_BODY", str(32 * 1024 * 1024)))
SHARED_CLIP_MAX = 256 * 1024

PWA_MANIFEST = json.dumps(
    {
        "id": "/",
        "name": "USCSS Nostromo // MU-TH-UR 6000",
        "short_name": "MU-TH-UR",
        "description": "USCSS Nostromo MU-TH-UR 6000 Mainframe — Weyland-Yutani Interface 2037",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "display_override": ["window-controls-overlay", "standalone", "minimal-ui"],
        "background_color": "#080705",
        "theme_color": "#080705",
        "orientation": "any",
        "categories": ["utilities", "productivity"],
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "maskable"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
            {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"},
        ],
        "shortcuts": [
            {"name": "Matter Fabric Console", "short_name": "Matter", "url": "/matter"},
            {"name": "System Ops Deck", "short_name": "Ops", "url": "/ops"},
            {"name": "Terminal Console", "short_name": "Console", "url": "/console"},
        ],
    }
).encode("utf-8")

MATTER_PWA_MANIFEST = json.dumps(
    {
        "id": "/matter",
        "name": "MU-TH-UR 6000 // Matter Fabric Console",
        "short_name": "MATTER 6000",
        "description": "Deck 07 Habitat Matter, Thread, Google Home, Apple HomeKit & Bonjour Console",
        "start_url": "/matter",
        "scope": "/",
        "display": "standalone",
        "display_override": ["window-controls-overlay", "standalone", "minimal-ui"],
        "background_color": "#080705",
        "theme_color": "#080705",
        "orientation": "any",
        "categories": ["utilities", "lifestyle"],
        "icons": [
            {"src": "/matter/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/matter/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "maskable"},
            {"src": "/matter/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/matter/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
            {"src": "/matter/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"},
        ],
    }
).encode("utf-8")

PWA_ICON_SVG = b"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
  <rect width="512" height="512" fill="#080705"/>
  <rect x="20" y="20" width="472" height="472" fill="none" stroke="#ffb000" stroke-width="16"/>
  <rect x="44" y="44" width="424" height="424" fill="none" stroke="#ffb000" stroke-opacity="0.35" stroke-width="4"/>
  <polygon points="256,104 378,312 134,312" fill="none" stroke="#ffb000" stroke-width="16"/>
  <circle cx="256" cy="242" r="24" fill="#ffb000"/>
  <text x="256" y="408" text-anchor="middle" fill="#ffb000" font-family="ui-monospace,monospace" font-weight="800" font-size="56" letter-spacing="6">MU-TH-UR</text>
</svg>
"""


def get_compat_attr(name: str, default: Any) -> Any:
    """Resolve mutable runtime attributes so unittest patches on aios_cockpit take effect."""
    shim = sys.modules.get("aios_cockpit")
    if shim is not None and hasattr(shim, name):
        return getattr(shim, name)
    return default


def set_compat_attr(name: str, value: Any) -> None:
    """Keep runtime and aios_cockpit compatibility shim synchronized."""
    globals()[name] = value
    shim = sys.modules.get("aios_cockpit")
    if shim is not None:
        setattr(shim, name, value)


def ro_conn(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _decode_b64_image(raw_b64: str) -> bytes:
    s = (raw_b64 or "").strip()
    if "," in s and s[:40].lower().startswith("data:"):
        s = s.split(",", 1)[1]
    return base64.b64decode(s)


__all__ = [
    "AI_OS_DIR",
    "FAVORITES_FILE",
    "GROK_BIN",
    "GROK_HOME",
    "HMI_STATE_FILE",
    "KNOWLEDGE_DB",
    "MATTER_PWA_MANIFEST",
    "MAX_BODY_BYTES",
    "MEMORY_DB",
    "PWA_ICON_SVG",
    "PWA_MANIFEST",
    "ROUTER_CFG",
    "ROUTER_CHAT_URL",
    "ROUTER_DB",
    "SHARED_CLIP_MAX",
    "TELEMETRY_DB",
    "WEB_DIR",
    "_decode_b64_image",
    "auth",
    "get_compat_attr",
    "ro_conn",
    "set_compat_attr",
]
