"""AI Overhaul stack status and sibling health tools."""
from __future__ import annotations

from typing import Any

from aios.domains.stash import load_cloud_module
from aios.mcp.registry import tool


@tool(
    name="overhaul_mind_boot",
    description="Mack mind boot one-liner + persona contract.",
    schema={
        "type": "object",
        "properties": {"oneline": {"type": "boolean", "default": True}},
        "additionalProperties": False,
    },
)
def overhaul_mind_boot(oneline: bool = True) -> dict[str, Any]:
    return load_cloud_module("ai-overhaul", "overhaul_mcp_lib").mind_boot(oneline=bool(oneline))


@tool(
    name="overhaul_stack_status",
    description="Consolidated /srv/aicockpit stack paths and sibling health endpoints.",
    schema={"type": "object", "properties": {}, "additionalProperties": False},
)
def overhaul_stack_status() -> dict[str, Any]:
    st = load_cloud_module("ai-overhaul", "overhaul_mcp_lib").cloud_stack_status()
    st["unified_mcp"] = "http://127.0.0.1:8109/mcp"
    st["service_user"] = "aicockpit"
    st["root"] = "/srv/aicockpit"
    return st


@tool(
    name="overhaul_aios_health",
    description="Unified AI_OS MCP :8109 health check.",
    schema={"type": "object", "properties": {}, "additionalProperties": False},
)
def overhaul_aios_health() -> dict[str, Any]:
    return load_cloud_module("ai-overhaul", "overhaul_mcp_lib").aios_mcp_health()


@tool(
    name="overhaul_console_health",
    description="Antigravity web console :8110 health check.",
    schema={"type": "object", "properties": {}, "additionalProperties": False},
)
def overhaul_console_health() -> dict[str, Any]:
    return load_cloud_module("ai-overhaul", "overhaul_mcp_lib").console_health()
