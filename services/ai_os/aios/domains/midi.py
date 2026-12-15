"""Wireless MIDI bridge control via Cockpit API."""
from __future__ import annotations

from typing import Any

from aios import config, http
from aios.errors import ValidationError
from aios.mcp.registry import tool


@tool(
    name="aios_wireless_midi",
    description=(
        "Control AI_OS Wireless MIDI Bridge (RFC 6295 RTP-MIDI/AppleMIDI UDP :5004/:5005 + "
        "Raw UDP :5006 for Pico 2 W / ESP32 + mDNS peer discovery)."
    ),
    schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["status", "discover", "start", "stop", "connect", "disconnect", "test", "panic"],
                "default": "status",
            },
            "discover": {"type": "boolean", "default": False},
            "kind": {"type": "string", "enum": ["rtp", "udp"], "default": "rtp"},
            "host": {"type": "string", "description": "Remote host or IP to connect/invite"},
            "port": {"type": "integer", "description": "UDP port (5004 for RTP-MIDI, 5006 for Raw UDP)"},
            "name": {"type": "string"},
            "save": {"type": "boolean", "default": False},
            "peer_id": {"type": "string", "description": "SSRC hex or ip:port for disconnect"},
        },
        "additionalProperties": False,
    },
)
def aios_wireless_midi(
    action: str = "status",
    discover: bool = False,
    kind: str = "rtp",
    host: str = "",
    port: int | None = None,
    name: str = "",
    save: bool = False,
    peer_id: str = "",
) -> dict[str, Any]:
    act = (action or "status").strip().lower()
    base = f"{config.COCKPIT_API}/api/midi/wireless"
    if act == "status":
        q = "?discover=1" if discover else ""
        return http.request("GET", f"{base}/status{q}", auth=http.Auth.SERVICE, timeout=10.0)
    if act == "discover":
        return http.request("GET", f"{base}/discover", auth=http.Auth.SERVICE, timeout=10.0)
    if act in ("start", "stop", "test", "panic"):
        return http.request("POST", f"{base}/{act}", auth=http.Auth.SERVICE, body={}, timeout=10.0)
    if act == "connect":
        return http.request(
            "POST",
            f"{base}/connect",
            auth=http.Auth.SERVICE,
            body={
                "kind": kind or "rtp",
                "host": host or "",
                "port": int(port) if port else (5006 if kind == "udp" else 5004),
                "name": name or "",
                "save": bool(save),
            },
            timeout=10.0,
        )
    if act == "disconnect":
        return http.request(
            "POST",
            f"{base}/disconnect",
            auth=http.Auth.SERVICE,
            body={"peer_id": peer_id or ""},
            timeout=10.0,
        )
    raise ValidationError(f"Unknown wireless_midi action: {act}")
