"""Session cold-start packet and 3-OS compute mesh inspection/benchmark."""
from __future__ import annotations

from typing import Any

import aios_mind

from aios import config, http
from aios.errors import ValidationError
from aios.mcp.registry import tool


@tool(
    name="aios_session_boot",
    description=(
        "Unified AI_OS session cold-start packet: Mack/persona contract, active goals/decisions/runbooks, "
        "masked privilege status, and trimmed live telemetry."
    ),
    schema={
        "type": "object",
        "properties": {
            "no_telemetry": {"type": "boolean", "default": False},
        },
        "additionalProperties": False,
    },
)
def aios_session_boot(no_telemetry: bool = False) -> dict[str, Any]:
    return aios_mind.build_enriched_packet(include_telemetry=not no_telemetry)


@tool(
    name="aios_mesh_compute",
    description=(
        "Inspect the 3-OS throughput-calibrated compute mesh (cachyos-hub, aios-nix, macbookpro) "
        "or dispatch a calibrated distributed Monte Carlo cluster benchmark."
    ),
    schema={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["status", "cluster_bench"], "default": "status"},
            "total_samples": {"type": "integer", "minimum": 10000000, "maximum": 500000000, "default": 100000000},
        },
        "additionalProperties": False,
    },
    timeout=90.0,
)
def aios_mesh_compute(action: str = "status", total_samples: int = 100_000_000) -> dict[str, Any]:
    act = (action or "status").strip().lower()
    if act == "status":
        health = http.request("GET", f"{config.BRIDGE_API}/health", timeout=10.0)
        nodes = http.request("GET", f"{config.BRIDGE_API}/v1/mesh/nodes", auth=http.Auth.BRIDGE, timeout=10.0)
        cal = config.read_json(config.CALIBRATION_FILE, default={}) or {}
        return {"bridge": health, "nodes": nodes, "calibration_msamples_s": cal}
    if act == "cluster_bench":
        total = min(max(int(total_samples), 10_000_000), 500_000_000)
        return http.request(
            "POST",
            f"{config.BRIDGE_API}/v1/compute/cluster-bench",
            auth=http.Auth.BRIDGE,
            body={"total_samples": total},
            timeout=90.0,
        )
    raise ValidationError("action must be 'status' or 'cluster_bench'")
