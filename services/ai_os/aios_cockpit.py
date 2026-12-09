#!/usr/bin/env python3
"""
aios_cockpit.py — Thin compatibility entrypoint for USCSS NOSTROMO // MU-TH-UR 6000.

All server subsystems have been split cleanly into modular operational deck subdirectories
under /home/mknuteson/AI_OS/muthur/:

  muthur/core/           Deck 00 — HTTP framework, auth, static shell, PWA, health, deck registry
  muthur/bridge/         Deck 01 — Ops, telemetry, services, watchdog, aios-ctl v5 & backchannel ledger
  muthur/comms/          Deck 02 — Antigravity multi-LLM hub, bulletin board & shared clipboard bus
  muthur/pty_console/    Deck 03 — Live CachyOS PTY terminal (ttyd + tmux)
  muthur/cargo_stash/    Deck 04 — Stash media archive, Stash MCP, AI Overhaul & Vision analysis
  muthur/lab_rea/        Deck 05 — Science lab: REA reverse engineering console
  muthur/synth_piano/    Deck 06 — Acoustic deck: Roland KR-177 piano & wireless MIDI bridge
  muthur/habitat_iot/    Deck 07 — Habitat systems: Google Home, Matter fabric & orchestrator
  muthur/telemetry_hmi/  Deck 08 — External sensors: CrowPanel 7.0 HMI & Note 4 Eye
  muthur/crew_studio/    Deck 09 — Crew studio: Companion chat, Personal Mind, personas, stones & voice
  muthur/media_forge/    Deck 10 — Visual forge: favorites, workflows & Venice/Grok media generation
  muthur/cloud_google/   Deck 11 — Google Cloud: Google Drive v3, Google Photos Picker/Library & rclone sync
  cloud_vault/           Deck 12 — Unified Cloud Vault: Google Drive, Google Photos & iCloud (Drive + Photos)
"""

from __future__ import annotations

import sys
from pathlib import Path

AI_OS_DIR = Path("/home/mknuteson/AI_OS")
if str(AI_OS_DIR) not in sys.path:
    sys.path.insert(0, str(AI_OS_DIR))

from muthur import CORP, DECK_MANIFEST, INTERFACE_CODE, MAINFRAME, VESSEL  # noqa: E402
from muthur.core.router import CockpitHandler, Ctx, HttpError, _EXACT, _PREFIX, find_route, route  # noqa: E402
from muthur.core.runtime import (  # noqa: E402
    FAVORITES_FILE,
    GROK_BIN,
    GROK_HOME,
    HMI_STATE_FILE,
    KNOWLEDGE_DB,
    MAX_BODY_BYTES,
    MEMORY_DB,
    PWA_ICON_SVG,
    PWA_MANIFEST,
    ROUTER_CFG,
    ROUTER_CHAT_URL,
    ROUTER_DB,
    TELEMETRY_DB,
    WEB_DIR,
    auth,
    ro_conn,
)
from muthur.server import DualStackHTTPServer, V4Server, load_all_decks, main  # noqa: E402

load_all_decks()
import cloud_vault.routes  # noqa: E402,F401 — Deck 12: Unified Cloud Vault & iCloud routes

# Re-export mutable sensor globals so unittest mock.patch.object(ck, ...) hooks stay transparent
from muthur.telemetry_hmi.routes import EYE_APK_PATH, _EYE_DOWN_UNTIL  # noqa: E402

__all__ = [
    "VESSEL",
    "MAINFRAME",
    "INTERFACE_CODE",
    "CORP",
    "DECK_MANIFEST",
    "AI_OS_DIR",
    "WEB_DIR",
    "auth",
    "MAX_BODY_BYTES",
    "EYE_APK_PATH",
    "_EYE_DOWN_UNTIL",
    "CockpitHandler",
    "Ctx",
    "HttpError",
    "DualStackHTTPServer",
    "V4Server",
    "route",
    "find_route",
    "load_all_decks",
    "main",
]


if __name__ == "__main__":
    sys.exit(main())
