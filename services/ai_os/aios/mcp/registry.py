"""Tool registry. Schema and handler colocated; drift is impossible."""
from __future__ import annotations

import importlib
import inspect
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from aios.errors import ValidationError

Cost = Literal["free", "local", "paid"]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    schema: dict[str, Any]
    fn: Callable[..., Any]
    scopes: frozenset[str]
    cost: Cost
    timeout: float


REGISTRY: dict[str, Tool] = {}
_DOMAINS_LOADED = False


def _ensure_loaded() -> None:
    global _DOMAINS_LOADED
    if not _DOMAINS_LOADED:
        _DOMAINS_LOADED = True
        importlib.import_module("aios.domains")


def _check(schema: dict[str, Any], fn: Callable[..., Any]) -> None:
    params = set(inspect.signature(fn).parameters)
    allowed = set(schema.get("properties", {}))
    for name in schema.get("required", []):
        if name not in allowed:
            raise RuntimeError(f"{fn.__name__}: required {name!r} absent from schema")
        if name not in params:
            raise RuntimeError(f"{fn.__name__}: required {name!r} absent from signature")
    for name in allowed:
        if name not in params:
            raise RuntimeError(f"{fn.__name__}: schema arg {name!r} absent from signature")


def tool(*, name: str, description: str, schema: dict[str, Any],
         scopes: frozenset[str] = frozenset(), cost: Cost = "free",
         timeout: float = 60.0) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def register(fn: Callable[..., Any]) -> Callable[..., Any]:
        if name in REGISTRY:
            raise RuntimeError(f"duplicate tool: {name}")
        _check(schema, fn)
        REGISTRY[name] = Tool(name, description, schema, fn, scopes, cost, timeout)
        return fn
    return register


def listing() -> list[dict[str, Any]]:
    _ensure_loaded()
    return [{"name": t.name, "description": t.description, "inputSchema": t.schema}
            for t in REGISTRY.values()]


def dispatch(name: str, args: dict[str, Any]) -> Any:
    _ensure_loaded()
    t = REGISTRY.get(name)
    if t is None:
        raise ValidationError(f"unknown tool: {name}")
    return t.fn(**args)


_ensure_loaded()
