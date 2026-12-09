#!/usr/bin/env python3
"""
aios_mind.py - Phase C session ritual: one-line + brief human boot from unified packet.
"""

from __future__ import annotations

import json
from typing import Any

import aios_session_boot


def format_boot_oneline(packet: dict[str, Any]) -> str:
    contract = packet.get("contract") or {}
    persona = contract.get("persona") or {}
    hints = contract.get("mode_hints") or {}
    name = persona.get("interface_persona", "agent")
    mode = hints.get("default", "both")
    exit_p = hints.get("exit_phrase", "wake me up")
    voice = (persona.get("interface_voice") or "")[:48]

    tel = packet.get("telemetry") or {}
    host = tel.get("hostname", "?")
    facts = tel.get("facts") or {}
    cpu = facts.get("cpu_threads", "?")
    mem = facts.get("memory_total", "?")
    failed = facts.get("failed_systemd_units", "?")

    mental = packet.get("mental_state") or {}
    goals = mental.get("goals") or []
    active_goals = sum(1 for g in goals if g.get("status") == "active")
    blocked_goals = sum(1 for g in goals if g.get("status") == "blocked")
    decisions = mental.get("decisions") or []
    priv = packet.get("privilege") or {}
    ctl = "yes" if priv.get("aios_ctl_nopasswd") else "no"
    user = priv.get("active_user", "?")

    return (
        f"AI_OS mind boot v{packet.get('packet_version', 1)} | persona={name} mode={mode} "
        f"exit={exit_p!r} user={user} aios_ctl_nopasswd={ctl} | "
        f"host={host} {cpu}T ram={mem} failed_units={failed} | "
        f"goals active={active_goals} blocked={blocked_goals} decisions={len(decisions)} | "
        f"voice={voice!r}"
    )


def format_boot_brief(packet: dict[str, Any]) -> str:
    lines = [format_boot_oneline(packet), ""]
    persona = (packet.get("contract") or {}).get("persona") or {}
    if persona:
        lines.append("[Persona contract]")
        for k, v in sorted(persona.items()):
            lines.append(f"  {k}: {v}")
    mental = packet.get("mental_state") or {}
    if mental.get("goals"):
        lines.append("\n[Active / blocked goals]")
        for g in mental["goals"][:8]:
            lines.append(f"  (p{g.get('priority')}) [{g.get('status')}] {g.get('title')}")
    if mental.get("decisions"):
        lines.append("\n[Active decisions]")
        for d in mental["decisions"][:6]:
            lines.append(f"  [{d.get('topic')}] {(d.get('decision') or '')[:120]}")
    if mental.get("recent_changes"):
        lines.append("\n[Recent changes]")
        for c in mental["recent_changes"][:5]:
            lines.append(f"  {str(c.get('timestamp', ''))[:16]} [{c.get('area')}] {c.get('summary')}")
    tel = packet.get("telemetry")
    if tel:
        lines.append(
            f"\n[Telemetry @ {tel.get('captured_at')}] {tel.get('os_pretty')} kernel={tel.get('kernel_release')}"
        )
        for key in ("cpu_model", "sched_ext", "ufw_status"):
            val = (tel.get("facts") or {}).get(key)
            if val:
                lines.append(f"  {key}: {val}")
    return "\n".join(lines)


def build_enriched_packet(*, include_telemetry: bool = True) -> dict[str, Any]:
    packet = aios_session_boot.build_session_boot_packet(include_telemetry=include_telemetry)
    packet["ritual_oneline"] = format_boot_oneline(packet)
    packet["ritual_brief"] = format_boot_brief(packet)
    caps = packet.setdefault("capabilities", {})
    caps["cli"] = list(dict.fromkeys([*caps.get("cli", []), "aios mind boot", "aios mind boot --oneline", "aios mind boot --json"]))
    return packet


def run_boot(*, json_out: bool = False, oneline: bool = False, include_telemetry: bool = True) -> int:
    packet = build_enriched_packet(include_telemetry=include_telemetry)
    if json_out:
        print(json.dumps(packet, indent=2, ensure_ascii=False))
    elif oneline:
        print(packet["ritual_oneline"])
    else:
        print(packet["ritual_brief"])
    return 0