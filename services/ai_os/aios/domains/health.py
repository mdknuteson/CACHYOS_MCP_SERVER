"""Workstation health pulse across watchdog, VMs, router, RAG, and briefing."""
from __future__ import annotations

from typing import Any

import aios_lab

from aios import config, http
from aios.mcp.registry import tool
from aios.router import client as router_client


@tool(
    name="aios_os_health",
    description=(
        "Get live AI_OS workstation health: 9-service watchdog status, disk usage, "
        "KVM VMs, Browser VM status, router providers, RAG stats, and latest briefing."
    ),
    schema={"type": "object", "properties": {}, "additionalProperties": False},
)
def aios_os_health() -> dict[str, Any]:
    watchdog = config.read_json(config.WATCHDOG_STATE)
    briefing = config.read_json(config.LATEST_BRIEFING)
    calibration = config.read_json(config.CALIBRATION_FILE)

    try:
        router_health: Any = router_client.health()
    except Exception as exc:  # noqa: BLE001
        router_health = {"status": "unreachable", "error": str(exc)}

    try:
        browser_health: Any = http.request("GET", f"{config.BROWSER_API}/health", timeout=4.0)
    except Exception as exc:  # noqa: BLE001
        browser_health = {"status": "unreachable", "error": str(exc)}

    try:
        import aios_rag

        rag_stats: Any = aios_rag.stats_dict()
    except Exception as exc:  # noqa: BLE001
        rag_stats = {"error": str(exc)}

    try:
        vms: Any = aios_lab.list_vms()
    except Exception as exc:  # noqa: BLE001
        vms = [{"error": str(exc)}]

    return {
        "watchdog": watchdog,
        "vms": vms,
        "browser_vm": browser_health,
        "router_providers": [
            {"name": p["name"], "status": p["status"]}
            for p in (router_health or {}).get("providers", [])
            if p.get("status") in ("ready", "key_ready")
        ],
        "mesh_calibration_msamples_s": calibration,
        "rag": rag_stats,
        "latest_briefing": {
            "date": briefing.get("date"),
            "file": briefing.get("file"),
            "sources_ok": briefing.get("sources_ok"),
            "sources_total": briefing.get("sources_total"),
        }
        if isinstance(briefing, dict)
        else None,
    }
