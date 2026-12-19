"""AI overhaul MCP — bridge to AI_OS mind boot, MCP health, console."""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path
from typing import Any

AI_OS = Path("/srv/aicockpit/repo/services/ai_os")
sys.path.insert(0, str(AI_OS))

from aios.domains.memory import aios_memory_remember  # noqa: E402
import aios_mind  # noqa: E402


def mind_boot(*, oneline: bool = True) -> dict[str, Any]:
    pkt = aios_mind.build_enriched_packet()
    if oneline:
        return {"ritual_oneline": pkt.get("ritual_oneline"), "persona": pkt.get("contract", {}).get("persona")}
    return pkt


def aios_mcp_health() -> Any:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8109/health", timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def console_health() -> Any:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8110/api/health", timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def memory_remember_preference(key: str, value: str, rationale: str = "") -> dict[str, Any]:
    return aios_memory_remember(kind="preference", title=key, body=value, extra=rationale)


def cloud_stack_status() -> dict[str, Any]:
    cfg = json.loads((Path(__file__).resolve().parent.parent / "cloud_stack.json").read_text())
    return {
        "media_root": cfg.get("media_root"),
        "project_root": cfg.get("project_root"),
        "stash_mcp": "http://127.0.0.1:8112/health",
        "cloud_chat": "http://127.0.0.1:8113/health",
    }