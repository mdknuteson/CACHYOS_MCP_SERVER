"""Browser-backed web research synthesis and DuckDB RAG ingestion."""
from __future__ import annotations

from typing import Any

import aios_research

from aios.errors import UpstreamError, ValidationError
from aios.mcp.registry import tool
from aios.router import policy


@tool(
    name="aios_research_ingest",
    description=(
        "Fetch 1..5 URLs (or capture the currently open noVNC tab) in the isolated Browser VM, "
        "synthesize a Markdown dossier via aios-router, and incrementally index it into local DuckDB RAG."
    ),
    schema={
        "type": "object",
        "properties": {
            "urls": {"type": "array", "items": {"type": "string"}, "maxItems": 5},
            "capture_current": {"type": "boolean", "default": False},
            "topic": {"type": "string"},
            "route": {"type": "string", "enum": ["local", "auto", "grok-fast", "venice"], "default": "grok-fast"},
        },
        "additionalProperties": False,
    },
    cost="paid",
    timeout=180.0,
)
def aios_research_ingest(
    urls: list[str] | str | None = None,
    capture_current: bool = False,
    topic: str = "",
    route: str = "grok-fast",
) -> dict[str, Any]:
    resolved_route = (route or "grok-fast").strip().lower()
    policy.resolve(resolved_route)
    clean_topic = (topic or "").strip()[:160]
    if capture_current:
        out = aios_research.capture_current_tab(route=resolved_route, topic=clean_topic)
        if not out.get("ok"):
            raise UpstreamError(out.get("error") or out.get("status") or "capture failed")
        return out

    raw_urls = urls or []
    if isinstance(raw_urls, str):
        raw_urls = [u.strip() for u in raw_urls.split() if u.strip()]
    clean_urls = [str(u).strip() for u in raw_urls if str(u).strip().startswith(("http://", "https://"))][:5]
    if not clean_urls:
        raise ValidationError("Provide 1..5 http(s) URLs or set capture_current=true")
    out = aios_research.ingest_urls(clean_urls, route=resolved_route, topic=clean_topic)
    if not out.get("ok"):
        raise UpstreamError(out.get("error") or out.get("status") or "ingest failed")
    return out
