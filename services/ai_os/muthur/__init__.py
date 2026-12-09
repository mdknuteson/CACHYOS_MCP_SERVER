"""
USCSS NOSTROMO // MU-TH-UR 6000 MAINFRAME (WEYLAND-YUTANI INTERFACE 2037)
Modular server package split by operational deck subdirectory.
"""

from __future__ import annotations

VESSEL = "USCSS NOSTROMO"
MAINFRAME = "MU-TH-UR 6000"
INTERFACE_CODE = "INTERFACE 2037"
CORP = "WEYLAND-YUTANI CORP."

DECK_MANIFEST: list[dict[str, str]] = [
    {
        "id": "core",
        "deck": "DECK 00 // KERNEL",
        "path": "muthur/core/",
        "summary": "HTTP framework, routing registry, PIN/token auth, static shell, PWA manifest, health & deck registry",
    },
    {
        "id": "bridge",
        "deck": "DECK 01 // BRIDGE OPS",
        "path": "muthur/bridge/",
        "summary": "Live telemetry pulse, services registry, watchdog, memory/FTS5, aios-ctl v5 & Antigravity OS backchannel ledger",
    },
    {
        "id": "comms",
        "deck": "DECK 02 // COMMS ARRAY",
        "path": "muthur/comms/",
        "summary": "Antigravity multi-LLM hub, Bulletin Board proxy & shared host/VM clipboard bus",
    },
    {
        "id": "pty_console",
        "deck": "DECK 03 // ENGINEERING PTY",
        "path": "muthur/pty_console/",
        "summary": "Loopback ttyd (:7681) interactive CachyOS terminal proxy & tmux paste/screen capture",
    },
    {
        "id": "cargo_stash",
        "deck": "DECK 04 // CARGO ARCHIVE",
        "path": "muthur/cargo_stash/",
        "summary": "Stash media archive, Stash MCP, AI Overhaul & Venice/Grok vision analysis",
    },
    {
        "id": "lab_rea",
        "deck": "DECK 05 // SCIENCE LAB (REA)",
        "path": "muthur/lab_rea/",
        "summary": "Reverse Engineer Anything CLI/MCP runner, history & target browser",
    },
    {
        "id": "synth_piano",
        "deck": "DECK 06 // ACOUSTIC DECK",
        "path": "muthur/synth_piano/",
        "summary": "Roland KR-177 piano bench, MIDI sequencer & RTP-MIDI/UDP wireless bridge",
    },
    {
        "id": "habitat_iot",
        "deck": "DECK 07 // HABITAT IOT",
        "path": "muthur/habitat_iot/",
        "summary": "Google Home Cast fabric, Matter controller, scenes & triggers orchestrator",
    },
    {
        "id": "telemetry_hmi",
        "deck": "DECK 08 // EXTERNAL SENSORS",
        "path": "muthur/telemetry_hmi/",
        "summary": "CrowPanel 7.0 remote touch HMI mirror & Galaxy Note 4 Eye mobile vision node",
    },
    {
        "id": "crew_studio",
        "deck": "DECK 09 // CREW STUDIO",
        "path": "muthur/crew_studio/",
        "summary": "Streaming SSE companion chat, Personal Mind, personas, avatars, Stones archive & voice TTS/STT",
    },
    {
        "id": "media_forge",
        "deck": "DECK 10 // VISUAL FORGE",
        "path": "muthur/media_forge/",
        "summary": "Visual vault favorites, reference uploads, workflows & Venice/Grok media generation",
    },
    {
        "id": "cloud_google",
        "deck": "DECK 11 // GOOGLE DRIVE & PHOTOS",
        "path": "muthur/cloud_google/",
        "summary": "Google Drive v3 browser/upload/export, Google Photos Picker & Library gallery, rclone FUSE sync & Studio ref import",
    },
]

__all__ = ["VESSEL", "MAINFRAME", "INTERFACE_CODE", "CORP", "DECK_MANIFEST"]
