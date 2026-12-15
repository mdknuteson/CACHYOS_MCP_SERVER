"""Stash GraphQL MCP tools backed by cached cloud_stack loader."""
from __future__ import annotations

import functools
import importlib.util
from types import ModuleType
from typing import Any

from aios import config
from aios.errors import NotFound
from aios.mcp.registry import tool


@functools.lru_cache(maxsize=8)
def load_cloud_module(subdir: str, mod_name: str) -> ModuleType:
    """Load and cache a sibling cloud_stack module from the repo."""
    p = config.REPO / "services" / "cloud_stack" / subdir / f"{mod_name}.py"
    spec = importlib.util.spec_from_file_location(mod_name, str(p))
    if spec is None or spec.loader is None:
        raise NotFound(f"Cannot load {p}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@tool(
    name="stash_health",
    description="Check Stash GraphQL API reachability and version.",
    schema={"type": "object", "properties": {}, "additionalProperties": False},
)
def stash_health() -> dict[str, Any]:
    return load_cloud_module("stash-mcp", "stash_mcp_lib").stash_health()


@tool(
    name="stash_stats",
    description="Return Stash library counts (scenes, studios, performers, tags).",
    schema={"type": "object", "properties": {}, "additionalProperties": False},
)
def stash_stats() -> dict[str, Any]:
    return load_cloud_module("stash-mcp", "stash_mcp_lib").stash_stats()


@tool(
    name="stash_find_scenes",
    description="Search Stash scenes by text query and optional tag names.",
    schema={
        "type": "object",
        "properties": {
            "query": {"type": "string", "default": ""},
            "tags": {"type": "array", "items": {"type": "string"}},
            "per_page": {"type": "integer", "default": 10},
            "page": {"type": "integer", "default": 1},
        },
        "additionalProperties": False,
    },
)
def stash_find_scenes(
    query: str = "",
    tags: list[str] | None = None,
    per_page: int = 10,
    page: int = 1,
) -> dict[str, Any]:
    return load_cloud_module("stash-mcp", "stash_mcp_lib").stash_find_scenes(
        query=query or "",
        tags=tags if isinstance(tags, list) else None,
        per_page=int(per_page or 10),
        page=int(page or 1),
    )


@tool(
    name="stash_taste_rank",
    description=(
        "Return Stash scenes ranked against Eros taste profile tags "
        "(Hairy, Bear, Daddy Roleplay, Leather, Beard)."
    ),
    schema={
        "type": "object",
        "properties": {"limit": {"type": "integer", "default": 12}},
        "additionalProperties": False,
    },
)
def stash_taste_rank(limit: int = 12) -> dict[str, Any]:
    return load_cloud_module("stash-mcp", "stash_mcp_lib").stash_taste_rank(limit=int(limit or 12))
