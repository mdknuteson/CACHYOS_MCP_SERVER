#!/usr/bin/env python3
"""
aios_services.py - Shared AI_OS service registry + live probing.

Single source of truth is services.json next to this file. Consumers:
  - aios_watchdog.py       (self-healing, boot grace / cooldown / restart cap)
  - aios_cockpit.py        (/api/services, /api/network, deep /health)
  - aios_hmi_bridge.py     (Services page on the CrowPanel)
  - web/ops.html           (Services panel)

Stdlib only so it imports under both /usr/bin/python3 and the compute venv.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

AI_OS_DIR = Path(__file__).resolve().parent
REGISTRY_PATH = Path(os.environ.get("AIOS_SERVICES_JSON", AI_OS_DIR / "services.json"))

_FALLBACK_DEFAULTS = {"grace_sec": 90, "cooldown_sec": 600, "max_restarts_per_hour": 3, "boot_grace_sec": 240}


def load_registry() -> dict[str, Any]:
    try:
        data = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    data.setdefault("defaults", {})
    for k, v in _FALLBACK_DEFAULTS.items():
        data["defaults"].setdefault(k, v)
    data.setdefault("services", [])
    data.setdefault("endpoints", [])
    return data


def service_list(registry: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    reg = registry or load_registry()
    d = reg["defaults"]
    out = []
    for s in reg["services"]:
        item = dict(s)
        item.setdefault("label", item["unit"])
        item.setdefault("group", "misc")
        item.setdefault("watch", False)
        item.setdefault("manageable", True)
        item.setdefault("health", None)
        item.setdefault("health_ok_codes", None)
        item["grace_sec"] = int(item.get("grace_sec", d["grace_sec"]))
        out.append(item)
    return out


# ---------------------------------------------------------------- probes


def http_probe(url: str, timeout: float = 3.0, ok_codes: list[int] | None = None) -> bool:
    """True if URL answers 2xx (or any code in ok_codes)."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return (r.status in ok_codes) if ok_codes else (200 <= r.status < 300)
    except urllib.error.HTTPError as e:
        return bool(ok_codes and e.code in ok_codes)
    except Exception:
        return False


def _systemctl_show(units: list[str]) -> dict[str, dict[str, str]]:
    """Batch `systemctl show` -> {unit: {ActiveState, SubState, ActiveEnterTimestampMonotonic, ...}}."""
    props = "Id,ActiveState,SubState,ActiveEnterTimestampMonotonic,NRestarts,Result"
    try:
        proc = subprocess.run(
            ["systemctl", "show", "--property", props, *units],
            capture_output=True, text=True, timeout=6.0, check=False,
        )
    except Exception:
        return {}
    out: dict[str, dict[str, str]] = {}
    for block in (proc.stdout or "").strip().split("\n\n"):
        kv: dict[str, str] = {}
        for line in block.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                kv[k] = v
        if kv.get("Id"):
            out[kv["Id"]] = kv
    return out


def uptime_sec() -> float:
    try:
        return float(Path("/proc/uptime").read_text().split()[0])
    except Exception:
        return 1e9


def active_age_sec(show: dict[str, str]) -> float | None:
    """Seconds since the unit last entered 'active' (None if unknown / never)."""
    try:
        enter_us = int(show.get("ActiveEnterTimestampMonotonic") or 0)
    except ValueError:
        return None
    if enter_us <= 0:
        return None
    now_us = int(time.clock_gettime(time.CLOCK_MONOTONIC) * 1_000_000)
    return max(0.0, (now_us - enter_us) / 1_000_000)


def probe_services(timeout: float = 2.5, only_watch: bool = False) -> list[dict[str, Any]]:
    """Parallel live status for every registered service."""
    svcs = [s for s in service_list() if (s["watch"] or not only_watch)]
    shows = _systemctl_show([s["unit"] for s in svcs])

    def one(s: dict[str, Any]) -> dict[str, Any]:
        show = shows.get(s["unit"], {})
        state = show.get("ActiveState") or "unknown"
        sub = show.get("SubState") or ""
        http_ok: bool | None = None
        if s.get("health"):
            http_ok = http_probe(s["health"], timeout=timeout, ok_codes=s.get("health_ok_codes"))
        up = state == "active" and (http_ok is not False)
        if s.get("oneshot"):
            up = state in ("active", "inactive")  # oneshot units idle between timer runs
        return {
            "unit": s["unit"],
            "label": s["label"],
            "group": s["group"],
            "state": state,
            "substate": sub,
            "http_ok": http_ok,
            "up": up,
            "age_sec": active_age_sec(show) if state == "active" else None,
            "watch": s["watch"],
            "manageable": s["manageable"],
            "restarts": int(show.get("NRestarts") or 0) if (show.get("NRestarts") or "0").isdigit() else 0,
        }

    with ThreadPoolExecutor(max_workers=12) as ex:
        return list(ex.map(one, svcs))


# ---------------------------------------------------------------- network identity

_NET_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}


def network_identity(ttl: float = 60.0) -> dict[str, str]:
    """LAN IP, mDNS host and tailnet MagicDNS name, discovered at runtime (cached)."""
    now = time.time()
    if _NET_CACHE["data"] and now - _NET_CACHE["ts"] < ttl:
        return _NET_CACHE["data"]
    lan_ip = os.environ.get("AIOS_LAN_IP", "")
    if not lan_ip:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.5)
            s.connect(("192.168.8.1", 80))
            lan_ip = s.getsockname()[0]
            s.close()
        except Exception:
            lan_ip = "127.0.0.1"
    tailnet = os.environ.get("AIOS_TAILNET_HOST", "")
    ts_ip = ""
    if not tailnet:
        try:
            proc = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=3.0, check=False)
            self_node = (json.loads(proc.stdout or "{}").get("Self") or {})
            tailnet = str(self_node.get("DNSName") or "").rstrip(".")
            ips = self_node.get("TailscaleIPs") or []
            ts_ip = next((i for i in ips if "." in i), "")
        except Exception:
            pass
    data = {
        "lan_ip": lan_ip,
        "mdns_host": f"{socket.gethostname()}.local",
        "tailnet_host": tailnet,
        "tailnet_ip": ts_ip,
    }
    _NET_CACHE.update(ts=now, data=data)
    return data


def build_endpoints() -> list[dict[str, Any]]:
    ident = network_identity()
    out = []
    for e in load_registry()["endpoints"]:
        scheme = e.get("scheme", "http")
        path = e.get("path", "")
        port = e["port"]
        if e.get("host") == "tailnet" and ident["tailnet_host"]:
            url = f"{scheme}://{ident['tailnet_host']}:{port}{path}"
            mdns = "Tailnet encrypted everywhere"
        elif scheme == "tcp":
            url = f"tcp://{ident['lan_ip']}:{port}"
            mdns = f"tcp://{ident['tailnet_host'] or ident['mdns_host']}:{port}"
        else:
            url = f"{scheme}://{ident['lan_ip']}:{port}{path}"
            mdns = f"{scheme}://{ident['mdns_host']}:{port}{path}"
        item = {"name": e["name"], "port": port, "url": url, "mdns": mdns}
        if e.get("badge"):
            item["badge"] = e["badge"]
        out.append(item)
    return out
