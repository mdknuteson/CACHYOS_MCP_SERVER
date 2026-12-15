"""Typed calls to the local router. Walks the resolved chain."""
from __future__ import annotations

import time
from typing import Any

from aios import config, http
from aios.errors import UpstreamError
from aios.router import policy, telemetry


def health() -> dict[str, Any]:
    return http.request("GET", f"{config.ROUTER_API}/health", timeout=4.0)


def chat(route: str, messages: list[dict[str, str]], *,
         max_tokens: int = 1024, need: frozenset[str] = frozenset(),
         allow_paid: bool = True, timeout: float = 120.0) -> dict[str, Any]:
    attempts: list[str] = []
    for provider in policy.resolve(route, need, allow_paid=allow_paid):
        started = time.monotonic()
        try:
            out = http.request(
                "POST", f"{config.ROUTER_API}/v1/chat/completions",
                body={"provider": provider.name, "messages": messages,
                      "max_tokens": max_tokens},
                timeout=timeout, retries=0,
            )
            telemetry.record(provider.name, True, time.monotonic() - started)
            return out
        except UpstreamError as exc:
            telemetry.record(provider.name, False, time.monotonic() - started)
            attempts.append(f"{provider.name}: {exc}")
    raise UpstreamError("all providers failed: " + "; ".join(attempts))
