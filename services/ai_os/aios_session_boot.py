#!/usr/bin/env python3
"""
aios_session_boot.py - Unified cold-start packet for AI_OS agents (Cursor, MCP, mesh).

Assembles durable mental state, trimmed telemetry, persona/policy envelope, and
masked privilege status. Never embeds secrets.
"""

from __future__ import annotations

import datetime
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

AI_OS_DIR = Path("/home/mknuteson/AI_OS")
MEMORY_DB = AI_OS_DIR / "aios_memory.db"
KNOWLEDGE_DB = AI_OS_DIR / "os_knowledge.db"

PERSONA_KEYS = (
    "interface_persona",
    "interface_voice",
    "dream_exit_phrase",
    "dream_entry_protocol",
    "scene_do_not_reopen",
)
POLICY_KEYS = (
    "secret_hygiene",
    "desktop_headroom",
    "privilege_model",
    "intellectual_honesty",
    "collaboration_style",
    "shared_goal",
)

TELEMETRY_KEYS = (
    "cpu_model",
    "cpu_threads",
    "memory_total",
    "gpu_nvidia",
    "sched_ext",
    "ufw_status",
    "pulse_server",
)


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _privilege_status() -> dict[str, Any]:
    sys.path.insert(0, str(AI_OS_DIR))
    try:
        from aios_keys import read_env_file
        from aios_privilege import LINUX_KEY
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    data = read_env_file()
    accounts: dict[str, str] = {}
    for acct, key in sorted(LINUX_KEY.items()):
        val = data.get(key, "").strip()
        accounts[acct] = "set" if val else "unset"
    nopass = subprocess.run(
        ["sudo", "-n", "/usr/local/bin/aios-ctl", "version"],
        capture_output=True,
        text=True,
    )
    return {
        "ok": True,
        "linux_accounts": accounts,
        "aios_ctl_nopasswd": nopass.returncode == 0,
        "active_user": os.environ.get("USER", "unknown"),
        "primary_group": os.environ.get("GROUP", ""),
    }


def _telemetry_summary() -> dict[str, Any] | None:
    if not KNOWLEDGE_DB.is_file():
        return None
    conn = sqlite3.connect(f"file:{KNOWLEDGE_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    snap = conn.execute("SELECT captured_at, hostname, os_pretty, kernel_release FROM snapshots ORDER BY id DESC LIMIT 1").fetchone()
    facts: dict[str, str] = {}
    if snap:
        ph = ",".join("?" * len(TELEMETRY_KEYS))
        for r in conn.execute(f"SELECT key, value FROM kv_facts WHERE key IN ({ph})", TELEMETRY_KEYS):
            facts[r["key"]] = r["value"]
        failed = conn.execute("SELECT COUNT(*) AS c FROM v_failed_units").fetchone()
        facts["failed_systemd_units"] = str(failed["c"] if failed else 0)
    conn.close()
    if not snap:
        return None
    return {
        "captured_at": snap["captured_at"],
        "hostname": snap["hostname"],
        "os_pretty": snap["os_pretty"],
        "kernel_release": snap["kernel_release"],
        "facts": facts,
    }


def build_session_boot_packet(*, include_telemetry: bool = True) -> dict[str, Any]:
    if not MEMORY_DB.is_file():
        raise FileNotFoundError(f"Memory DB missing: {MEMORY_DB}")

    conn = sqlite3.connect(f"file:{MEMORY_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    preferences = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM preferences")}
    persona = {k: preferences[k] for k in PERSONA_KEYS if k in preferences}
    policy = {k: preferences[k] for k in POLICY_KEYS if k in preferences}

    goals = [dict(r) for r in conn.execute(
        "SELECT id, priority, status, title, notes FROM goals WHERE status IN ('active','blocked') ORDER BY priority, id"
    )]
    decisions = [dict(r) for r in conn.execute(
        "SELECT topic, decision, rationale FROM decisions WHERE status='active' ORDER BY id DESC LIMIT 16"
    )]
    runbooks = [dict(r) for r in conn.execute(
        "SELECT name, purpose, command, requires_root FROM runbooks ORDER BY name LIMIT 24"
    )]
    changes = [dict(r) for r in conn.execute(
        "SELECT timestamp, area, summary FROM change_log ORDER BY id DESC LIMIT 8"
    )]
    mesh_nodes: list[dict[str, Any]] = []
    try:
        mesh_nodes = [dict(r) for r in conn.execute(
            "SELECT node_id, hostname, os_name, arch, status, last_seen FROM mesh_nodes ORDER BY last_seen DESC LIMIT 12"
        )]
    except sqlite3.OperationalError:
        pass
    conn.close()

    packet: dict[str, Any] = {
        "packet_version": 1,
        "generated_at": utc_now(),
        "contract": {
            "persona": persona,
            "policy": policy,
            "mode_hints": {
                "default": "both",
                "tags": ["dream", "work", "both"],
                "exit_phrase": persona.get("dream_exit_phrase", "wake me up"),
            },
        },
        "mental_state": {
            "goals": goals,
            "decisions": decisions,
            "runbooks": runbooks,
            "recent_changes": changes,
            "mesh_nodes": mesh_nodes,
        },
        "privilege": _privilege_status(),
        "capabilities": {
            "cli": ["osq boot", "osq boot --json", "aios-priv status", "sudo -n aios-ctl"],
            "mcp_tool": "aios_session_boot",
            "bridge_path": "/v1/memory/boot",
            "workspace_live": str(AI_OS_DIR),
            "workspace_archive": "/mnt/sas3008/AI_OS",
            "workspace_mirror": "/mnt/sas3008/AI_OS/live-mirror",
            "workspace_manifest": "/mnt/sas3008/AI_OS/workspace_canonical.json",
            "interior_ledger": "/var/lib/aios/mack_interior.db",
        },
    }
    if include_telemetry:
        packet["telemetry"] = _telemetry_summary()
    return packet


def main() -> int:
    import argparse

    p = argparse.ArgumentParser(description="AI_OS unified session boot packet")
    p.add_argument("--json", action="store_true", help="Print JSON packet (default)")
    p.add_argument("--no-telemetry", action="store_true")
    args = p.parse_args()
    packet = build_session_boot_packet(include_telemetry=not args.no_telemetry)
    print(json.dumps(packet, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())