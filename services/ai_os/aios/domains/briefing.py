"""Daily Intelligence Briefing retrieval and refresh."""
from __future__ import annotations

from typing import Any

import aios_briefing

from aios.errors import UpstreamError
from aios.mcp.registry import tool
from aios.router import policy


@tool(
    name="aios_briefing_latest",
    description=(
        "Return the latest automated Daily Intelligence Briefing (Arch/CachyOS, NixOS, DuckDB, llama.cpp), "
        "or pass refresh=true to generate a fresh briefing immediately."
    ),
    schema={
        "type": "object",
        "properties": {
            "refresh": {"type": "boolean", "default": False},
            "route": {"type": "string", "enum": ["grok-fast", "local", "auto", "venice"], "default": "grok-fast"},
        },
        "additionalProperties": False,
    },
    cost="paid",
    timeout=120.0,
)
def aios_briefing_latest(refresh: bool = False, route: str = "grok-fast") -> dict[str, Any]:
    resolved_route = (route or "grok-fast").strip().lower()
    policy.resolve(resolved_route)
    if refresh:
        out = aios_briefing.run_daily_briefing(route=resolved_route)
        if not out.get("ok"):
            raise UpstreamError(out.get("error") or "briefing run failed")
        return out
    return aios_briefing.latest_briefing_dict()
