"""Antigravity OS Backchannel state, baseline snapshots, audited exec, and ledger history."""
from __future__ import annotations

from typing import Any

from aios import config, http
from aios.errors import ValidationError
from aios.mcp.registry import tool


def _backchannel(
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    timeout: float = 30.0,
) -> dict[str, Any]:
    return http.request(method, f"{config.OPS_AGENT_API}{path}", auth=http.Auth.SERVICE, body=body, timeout=timeout)


@tool(
    name="aios_backchannel_state",
    description=(
        "Antigravity OS Backchannel: inspect live OS configuration fingerprint (kernel, packages, systemd units, "
        "/etc configs, sysctls, UFW, Snapper) and real-time config drift against the latest recorded baseline."
    ),
    schema={"type": "object", "properties": {}, "additionalProperties": False},
)
def aios_backchannel_state() -> dict[str, Any]:
    return _backchannel("GET", "/backchannel/state", timeout=25.0)


@tool(
    name="aios_backchannel_snapshot",
    description=(
        "Antigravity OS Backchannel: capture and persist a new OS configuration baseline snapshot "
        "and return the exact diff since the previous baseline."
    ),
    schema={
        "type": "object",
        "properties": {
            "reason": {"type": "string", "description": "Why this baseline snapshot is being captured"},
            "caller": {"type": "string", "default": "antigravity-mcp"},
        },
        "additionalProperties": False,
    },
)
def aios_backchannel_snapshot(reason: str = "mcp snapshot", caller: str = "antigravity-mcp") -> dict[str, Any]:
    return _backchannel(
        "POST",
        "/backchannel/snapshot",
        {"reason": reason or "mcp snapshot", "caller": caller or "antigravity-mcp"},
        timeout=25.0,
    )


@tool(
    name="aios_backchannel_exec",
    description=(
        "Antigravity OS Backchannel: execute an audited transactional OS update or config change via "
        "`aios-ctl v5` (pkg-install, pkg-remove, pkg-upgrade, unit-install, unit-remove, daemon, ufw-lan, "
        "sysctl-tune, mdns-ad, ssh, scx, usb, flash, tool, udev-install, btrfs-maint, snapshot, rollback, "
        "refresh, backup, doctor, audit) with automatic before/after config diffing, Snapper pre/post capture, "
        "and ledger recording."
    ),
    schema={
        "type": "object",
        "properties": {
            "args": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Arguments passed to aios-ctl (e.g. ['doctor'], ['pkg-upgrade'], "
                    "['sysctl-tune', 'vm.swappiness', '10'])"
                ),
            },
            "reason": {
                "type": "string",
                "description": "Audit reason recorded in backchannel ledger, aios_memory.db, and changes.log",
            },
            "caller": {"type": "string", "default": "antigravity-mcp"},
            "dry_run": {"type": "boolean", "default": False, "description": "Preview validated command without executing"},
            "timeout": {"type": "number", "default": 180},
        },
        "required": ["args"],
        "additionalProperties": False,
    },
    timeout=190.0,
)
def aios_backchannel_exec(
    args: list[str],
    reason: str = "",
    caller: str = "antigravity-mcp",
    dry_run: bool = False,
    timeout: float = 180.0,
) -> dict[str, Any]:
    if not isinstance(args, list) or not args:
        raise ValidationError("args must be a non-empty list of aios-ctl v5 arguments")
    t = float(timeout or 180.0)
    return _backchannel(
        "POST",
        "/backchannel/exec",
        {
            "args": [str(x) for x in args],
            "reason": reason or "",
            "caller": caller or "antigravity-mcp",
            "dry_run": bool(dry_run),
            "timeout": t,
        },
        timeout=t + 10.0,
    )


@tool(
    name="aios_backchannel_history",
    description=(
        "Antigravity OS Backchannel: list recorded OS updates, config diffs, Snapper pre/post IDs, "
        "rollback commands, and config baseline snapshots."
    ),
    schema={
        "type": "object",
        "properties": {
            "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
        },
        "additionalProperties": False,
    },
)
def aios_backchannel_history(limit: int = 20) -> dict[str, Any]:
    lim = max(1, min(100, int(limit or 20)))
    return _backchannel("GET", f"/backchannel/history?limit={lim}", timeout=15.0)
