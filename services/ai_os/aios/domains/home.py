"""Google Home Matter interface and smart-home orchestrator via Cockpit API."""
from __future__ import annotations

from typing import Any

from aios import config, http
from aios.errors import ValidationError
from aios.mcp.registry import tool


@tool(
    name="aios_home_orchestrator",
    description=(
        "Google Home Matter Interface & Smart Home Orchestrator: discover LAN Nest/Cast devices, "
        "speaker groups, Matter nodes & Thread Border Routers; control local Cast v2 volume/stop/Kokoro TTS "
        "intercom; decode Matter pairing codes; run scenes or natural-language orchestration."
    ),
    schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "status",
                    "discover",
                    "cast_status",
                    "cast_volume",
                    "cast_stop",
                    "cast_speak",
                    "matter_decode",
                    "matter_command",
                    "list_scenes",
                    "run_scene",
                    "nl",
                ],
                "default": "status",
            },
            "force": {"type": "boolean", "default": False},
            "eureka": {"type": "boolean", "default": False},
            "target": {
                "type": "string",
                "description": "Google Home device/group name (e.g. 'Office Display', 'East Side') or IP[:port]",
            },
            "level": {"type": "number", "description": "Volume 0..100 or 0.0..1.0"},
            "muted": {"type": "boolean"},
            "text": {"type": "string", "description": "Text to speak via local Kokoro TTS"},
            "voice": {"type": "string"},
            "code": {"type": "string", "description": "Matter QR ('MT:...') or 11/21-digit manual code"},
            "node_id": {"type": "string"},
            "cluster": {"type": "string"},
            "command": {"type": "string"},
            "args": {"type": "object"},
            "scene_id": {"type": "string"},
            "overrides": {"type": "object"},
            "prompt": {"type": "string", "description": "Natural language command for orchestrator"},
            "execute": {"type": "boolean", "default": False},
        },
        "additionalProperties": False,
    },
)
def aios_home_orchestrator(
    action: str = "status",
    force: bool = False,
    eureka: bool = False,
    target: str = "",
    level: float | None = None,
    muted: bool | None = None,
    text: str = "",
    voice: str = "",
    code: str = "",
    node_id: str = "",
    cluster: str = "onoff",
    command: str = "toggle",
    args: dict[str, Any] | None = None,
    scene_id: str = "",
    overrides: dict[str, Any] | None = None,
    prompt: str = "",
    execute: bool = False,
) -> dict[str, Any]:
    act = (action or "status").strip().lower()
    base = f"{config.COCKPIT_API}/api/home"
    if act == "status":
        q = f"?force={1 if force else 0}&eureka={1 if eureka else 0}"
        return http.request("GET", f"{base}/status{q}", auth=http.Auth.SERVICE, timeout=15.0)
    if act == "discover":
        q = f"?eureka={1 if eureka else 0}"
        return http.request("GET", f"{base}/discover{q}", auth=http.Auth.SERVICE, timeout=15.0)
    if act == "cast_status":
        return http.request("POST", f"{base}/cast/status", auth=http.Auth.SERVICE, body={"target": target or ""}, timeout=12.0)
    if act == "cast_volume":
        payload: dict[str, Any] = {"target": target or ""}
        if level is not None:
            payload["level"] = level
        if muted is not None:
            payload["muted"] = bool(muted)
        return http.request("POST", f"{base}/cast/volume", auth=http.Auth.SERVICE, body=payload, timeout=12.0)
    if act == "cast_stop":
        return http.request("POST", f"{base}/cast/stop", auth=http.Auth.SERVICE, body={"target": target or ""}, timeout=12.0)
    if act == "cast_speak":
        return http.request(
            "POST",
            f"{base}/cast/speak",
            auth=http.Auth.SERVICE,
            body={"target": target or "", "text": text or "", "voice": voice or ""},
            timeout=30.0,
        )
    if act == "matter_decode":
        return http.request("POST", f"{base}/matter/decode", auth=http.Auth.SERVICE, body={"code": code or ""}, timeout=10.0)
    if act == "matter_command":
        return http.request(
            "POST",
            f"{base}/matter/command",
            auth=http.Auth.SERVICE,
            body={
                "node_id": node_id or "",
                "cluster": cluster or "onoff",
                "command": command or "toggle",
                "args": args if isinstance(args, dict) else {},
            },
            timeout=15.0,
        )
    if act == "list_scenes":
        return http.request("GET", f"{base}/scenes", auth=http.Auth.SERVICE, timeout=10.0)
    if act == "run_scene":
        return http.request(
            "POST",
            f"{base}/scenes/run",
            auth=http.Auth.SERVICE,
            body={"id": scene_id or "", "overrides": overrides or {}},
            timeout=30.0,
        )
    if act == "nl":
        return http.request(
            "POST",
            f"{base}/nl",
            auth=http.Auth.SERVICE,
            body={"prompt": prompt or "", "execute": bool(execute)},
            timeout=60.0,
        )
    raise ValidationError(f"Unknown home_orchestrator action: {act}")
