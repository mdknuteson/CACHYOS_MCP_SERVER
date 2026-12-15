"""Route catalog derived from router_config.json.

The config already encodes capability (provider tags) and fallback (route
chains). Nothing here is maintained twice.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cached_property

from aios import config
from aios.errors import NotFound


@dataclass(frozen=True)
class Provider:
    name: str
    kind: str
    base_url: str
    model: str
    api_key_env: str
    local: bool
    priority: int
    tags: frozenset[str]


class Catalog:
    def __init__(self, raw: dict) -> None:
        self.providers = {
            p["name"]: Provider(
                name=p["name"], kind=p["kind"], base_url=p["base_url"],
                model=p["model"], api_key_env=p.get("api_key_env", ""),
                local=bool(p.get("local")), priority=int(p.get("priority", 999)),
                tags=frozenset(p.get("tags", [])),
            )
            for p in raw.get("providers", [])
        }
        self.routes: dict[str, tuple[str, ...]] = {
            k: tuple(v) for k, v in raw.get("routes", {}).items()
        }

    @cached_property
    def route_names(self) -> frozenset[str]:
        return frozenset(self.routes)

    def chain(self, route: str) -> tuple[Provider, ...]:
        if route not in self.routes:
            raise NotFound(f"unknown route: {route}")
        return tuple(self.providers[n] for n in self.routes[route] if n in self.providers)

    def capabilities(self, route: str) -> frozenset[str]:
        return frozenset().union(*(p.tags for p in self.chain(route)))


def load(path=config.ROUTER_CONFIG) -> Catalog:
    try:
        return Catalog(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        raise NotFound(f"router config unreadable: {path} ({exc})") from exc


CATALOG = load()
