"""Isolated Browser KVM VM fetch and live tab inspection with SSRF guard."""
from __future__ import annotations

from typing import Any

from aios import config, http
from aios.mcp.registry import tool


@tool(
    name="aios_browser_fetch",
    description=(
        "Fetch and extract readable text/links from a live web page using the isolated aios-browser KVM VM "
        "(Chromium + Playwright). Pauses cleanly with a noVNC link if a login/CAPTCHA gate is detected."
    ),
    schema={
        "type": "object",
        "properties": {
            "url": {"type": "string"},
            "wait_ms": {"type": "integer", "minimum": 0, "maximum": 8000, "default": 800},
            "max_chars": {"type": "integer", "minimum": 500, "maximum": 30000, "default": 10000},
        },
        "required": ["url"],
        "additionalProperties": False,
    },
    timeout=75.0,
)
def aios_browser_fetch(url: str, wait_ms: int = 800, max_chars: int = 10000) -> dict[str, Any]:
    clean_url = url.strip()
    http.guard_url(clean_url)
    return http.request(
        "POST",
        f"{config.BROWSER_API}/v1/browse/fetch",
        auth=http.Auth.BRIDGE,
        body={
            "url": clean_url,
            "wait_ms": min(max(int(wait_ms), 0), 8000),
            "max_chars": min(max(int(max_chars), 500), 30000),
            "screenshot": False,
        },
        timeout=75.0,
    )


@tool(
    name="aios_browser_state",
    description=(
        "Inspect the currently open browser tab in the isolated aios-browser KVM VM "
        "(e.g. after a user completes login or verification in noVNC)."
    ),
    schema={
        "type": "object",
        "properties": {
            "max_chars": {"type": "integer", "minimum": 500, "maximum": 30000, "default": 10000},
        },
        "additionalProperties": False,
    },
)
def aios_browser_state(max_chars: int = 10000) -> dict[str, Any]:
    clamped = min(max(int(max_chars), 500), 30000)
    return http.request(
        "GET",
        f"{config.BROWSER_API}/v1/browse/state?max_chars={clamped}&screenshot=0",
        auth=http.Auth.BRIDGE,
        timeout=30.0,
    )
