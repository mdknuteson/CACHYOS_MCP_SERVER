"""Local DuckDB RAG search and grounded Q&A."""
from __future__ import annotations

from typing import Any

from aios.errors import ValidationError
from aios.mcp.registry import tool
from aios.router import policy


@tool(
    name="aios_rag_search",
    description=(
        "Semantic + keyword search over the private local AI_OS DuckDB RAG knowledge base "
        "(code, memory, and researched web dossiers)."
    ),
    schema={
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "top": {"type": "integer", "minimum": 1, "maximum": 15, "default": 5},
        },
        "required": ["query"],
        "additionalProperties": False,
    },
)
def aios_rag_search(query: str, top: int = 5) -> dict[str, Any]:
    q = query.strip()
    if not q or len(q) > 400:
        raise ValidationError("query must be 1..400 chars")
    import aios_rag

    return {"query": q, "hits": aios_rag.retrieve(q, min(max(int(top), 1), 15))}


@tool(
    name="aios_rag_ask",
    description="Ask a grounded question answered strictly from the local AI_OS DuckDB RAG index via aios-router.",
    schema={
        "type": "object",
        "properties": {
            "question": {"type": "string"},
            "route": {"type": "string", "enum": ["local", "auto", "grok-fast", "venice"], "default": "grok-fast"},
            "top": {"type": "integer", "minimum": 1, "maximum": 12, "default": 5},
        },
        "required": ["question"],
        "additionalProperties": False,
    },
    cost="paid",
)
def aios_rag_ask(question: str, route: str = "grok-fast", top: int = 5) -> dict[str, Any]:
    q = question.strip()
    if not q or len(q) > 600:
        raise ValidationError("question must be 1..600 chars")
    resolved_route = (route or "grok-fast").strip().lower()
    policy.resolve(resolved_route)
    import aios_rag

    return aios_rag.ask_dict(q, resolved_route, min(max(int(top), 1), 12))
