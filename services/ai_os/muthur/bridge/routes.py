"""USCSS Nostromo // MU-TH-UR 6000 — Deck 01 — Bridge / Command Ops, Telemetry, Services, Watchdog, aios-ctl v5 & Backchannel Ledger."""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import aios_cockpit_auth as auth
import aios_grok_archive
import aios_grok_media
import aios_home_orchestrator
import aios_piano
import aios_rea
import aios_services
import aios_telemetry
import aios_vision
import aios_voice
import aios_wireless_midi

from muthur.core.router import CockpitHandler, Ctx, HttpError, route
from muthur.core.runtime import (
    AI_OS_DIR,
    FAVORITES_FILE,
    GROK_BIN,
    GROK_HOME,
    HMI_STATE_FILE,
    KNOWLEDGE_DB,
    MAX_BODY_BYTES,
    MEMORY_DB,
    ROUTER_CFG,
    ROUTER_CHAT_URL,
    ROUTER_DB,
    SHARED_CLIP_MAX,
    TELEMETRY_DB,
    WEB_DIR,
    _decode_b64_image,
    get_compat_attr,
    ro_conn,
    set_compat_attr,
)
from muthur.comms.routes import _proxy_console_board
from muthur.crew_studio.routes import load_chat_models


def get_lan_network_payload() -> dict[str, Any]:
    ident = aios_services.network_identity()
    ts_host = ident["tailnet_host"]
    return {
        "lan_ip": ident["lan_ip"],
        "mdns_host": ident["mdns_host"],
        "tailscale_https": f"https://{ts_host}:10000" if ts_host else "",
        "tailnet_host": ts_host,
        "subnet": "192.168.8.0/24",
        "services": aios_services.build_endpoints(),
    }

def get_pulse_payload() -> dict[str, Any]:
    live = aios_telemetry.collect_sample()
    sample_count = 0
    if TELEMETRY_DB.exists():
        c = ro_conn(TELEMETRY_DB)
        sample_count = c.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
        c.close()
    router_events = 0
    if ROUTER_DB.exists():
        c = ro_conn(ROUTER_DB)
        router_events = c.execute("SELECT COUNT(*) FROM routing_events").fetchone()[0]
        c.close()
    return {"live": live, "sample_count": sample_count, "router_events": router_events}


def get_memory_payload() -> dict[str, Any]:
    if not MEMORY_DB.exists():
        return {"experiments": [], "journal": [], "lessons": [], "decisions": []}
    c = ro_conn(MEMORY_DB)
    exps = [dict(r) for r in c.execute("SELECT run_id, name, numa_policy, status, duration_sec, metrics_json FROM experiments ORDER BY id DESC LIMIT 10")]
    jrn = [dict(r) for r in c.execute("SELECT ts, state, summary, reflection FROM timeline_journal ORDER BY id DESC LIMIT 10")]
    les = [dict(r) for r in c.execute("SELECT domain, title, detail FROM lessons ORDER BY id DESC LIMIT 12")]
    dec = [dict(r) for r in c.execute("SELECT topic, decision FROM decisions WHERE status='active' ORDER BY id DESC LIMIT 10")]
    c.close()
    return {"experiments": exps, "journal": jrn, "lessons": les, "decisions": dec}


def run_fts_search(q: str) -> list[dict[str, Any]]:
    if not q or not KNOWLEDGE_DB.exists():
        return []
    c = ro_conn(KNOWLEDGE_DB)
    try:
        rows = [
            dict(r)
            for r in c.execute(
                "SELECT entity_type, entity_id, title FROM fts_index WHERE fts_index MATCH ? ORDER BY rank LIMIT 15",
                (q,),
            )
        ]
    except Exception:
        rows = []
    c.close()
    return rows

# ==================== SERVICES / NETWORK / TELEMETRY ====================


@route("GET", "/v1/models")
def r_v1_models(c: Ctx) -> None:
    c.json(200, {"object": "list", "data": aios_grok_archive.available_personal_models()})


@route("GET", "/api/network")
def r_network(c: Ctx) -> None:
    c.json(200, get_lan_network_payload())


@route("GET", "/api/services")
def r_services(c: Ctx) -> None:
    c.json(200, {"ok": True, "ts": time.time(), "services": aios_services.probe_services(), "watchdog": _read_watchdog_state(brief=True)})


def _read_watchdog_state(brief: bool = False) -> dict[str, Any]:
    try:
        import aios_watchdog  # lazy: only needs the path constants

        data = json.loads(aios_watchdog.STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"status": "unknown"}
    if brief:
        return {k: data.get(k) for k in ("ts", "status", "alerts", "healed", "starting", "skipped")}
    return data


@route("GET", "/api/watchdog")
def r_watchdog(c: Ctx) -> None:
    try:
        import aios_watchdog

        hist = aios_watchdog.load_history()
    except Exception:
        hist = {}
    c.json(200, {"ok": True, "report": _read_watchdog_state(), "restart_history": hist})


# ==================== EMERGENCY ACCESS: LOOPBACK CONSOLE + SSH TOGGLE + RDP VM ====================

OPS_AGENT_URL = os.environ.get("AIOS_OPS_AGENT_URL", "http://127.0.0.1:8119").rstrip("/")
TTYD_HOST = "127.0.0.1"
TTYD_PORT = int(os.environ.get("AIOS_TTYD_PORT", "7681"))


def _ops_agent_call(method: str, path: str, body: dict[str, Any] | None = None, timeout: float = 45.0) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs: dict[str, str] = {"Content-Type": "application/json"}
    if auth.SERVICE_TOKEN:
        hdrs["Authorization"] = f"Bearer {auth.SERVICE_TOKEN}"
    req = urllib.request.Request(f"{OPS_AGENT_URL}{path}", data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8", errors="replace"))
        except Exception:
            return exc.code, {"ok": False, "error": f"ops-agent HTTP {exc.code}"}
    except Exception as exc:
        return 502, {"ok": False, "error": f"ops-agent unreachable: {exc}"}


@route("GET", "/api/ops/access")
def r_ops_access(c: Ctx) -> None:
    code, data = _ops_agent_call("GET", "/login-planes", timeout=6.0)
    c.json(code, data)


@route("POST", "/api/ops/ssh")
def r_ops_ssh(c: Ctx) -> None:
    action = str(c.body.get("action") or "").strip().lower()
    if action not in ("on", "off"):
        raise HttpError(400, "action must be 'on' or 'off'")
    code, data = _ops_agent_call("POST", "/ssh", {"action": action}, timeout=25.0)
    c.json(code, data)


@route("POST", "/api/ops/rdp-vm")
def r_ops_rdp_vm(c: Ctx) -> None:
    action = str(c.body.get("action") or "").strip().lower()
    if action not in ("wake", "stop"):
        raise HttpError(400, "action must be 'wake' or 'stop'")
    code, data = _ops_agent_call("POST", "/rdp-vm", {"action": action}, timeout=50.0)
    c.json(code, data)


@route("POST", "/api/ops/heal")
def r_ops_heal(c: Ctx) -> None:
    code, data = _ops_agent_call("POST", "/heal", {}, timeout=30.0)
    c.json(code, data)


# ==================== LEVEL 5 AIOS-CTL & CROSS-SYSTEM ROLLUP ====================

AIOS_CTL_BIN = "/usr/local/bin/aios-ctl"
ALLOWED_CTL_SUBCMDS = frozenset(
    {
        "version",
        "doctor",
        "telemetry",
        "audit",
        "scx",
        "snapshot",
        "btrfs-maint",
        "rollback-info",
        "refresh",
        "daemon",
        "service",
        "ssh",
        "usb",
        "flash",
        "tool",
        "udev-install",
        "log",
    }
)
CHANGES_LOG_FILE = AI_OS_DIR / "changes.log"
STATE_MD_FILE = AI_OS_DIR / "state.md"
VERSION_FILE = AI_OS_DIR / "VERSION.json"
WEB_CONSOLE_DIR = Path("/home/arkan/antigravity-web-console")
REA_CHANGES_FILE = WEB_CONSOLE_DIR / "rea_data" / "CHANGES.md"


def _read_version_meta() -> dict[str, Any]:
    if VERSION_FILE.is_file():
        try:
            return json.loads(VERSION_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"version": "v5.0", "codename": "Iron Ledger", "tag": "v5.0-iron-ledger"}


def _run_aios_ctl_safe(args: list[str], timeout: float = 45.0) -> dict[str, Any]:
    clean = [str(a).strip() for a in args if str(a).strip()]
    if not clean:
        return {"ok": False, "returncode": 2, "output": "aios-ctl subcommand required"}
    sub = clean[0]
    if sub not in ALLOWED_CTL_SUBCMDS:
        return {"ok": False, "returncode": 2, "output": f"Disallowed aios-ctl subcommand: {sub}"}
    if len(clean) >= 2 and sub == "usb" and clean[1] == "watch":
        return {"ok": False, "returncode": 2, "output": "'aios-ctl usb watch' streams indefinitely; use 'usb list' or open /console."}
    _, data = _ops_agent_call("POST", "/ctl", {"args": clean}, timeout=timeout)
    return data


@route("POST", "/api/ops/ctl")
def r_ops_ctl(c: Ctx) -> None:
    raw = c.body.get("args")
    if isinstance(raw, str):
        import shlex

        args = shlex.split(raw)
    elif isinstance(raw, list):
        args = [str(x) for x in raw]
    else:
        raise HttpError(400, "args (list or string) required")
    res = _run_aios_ctl_safe(args, timeout=45.0)
    c.json(200 if res.get("ok") else 400, res)


@route("GET", "/api/ops/rollup")
def r_ops_rollup(c: Ctx) -> None:
    out: dict[str, Any] = {
        "ok": True,
        "release": _read_version_meta(),
        "aios_ctl_version": "",
        "changes_log": [],
        "rea_changes": [],
        "db_changes": [],
        "goals": [],
        "mesh_nodes": [],
        "board_items": [],
        "board_ok": False,
        "state_checkpoint": "",
        "web_console_git": [],
        "audit_tail": [],
    }

    ver = _run_aios_ctl_safe(["version"], timeout=5.0)
    if ver.get("ok"):
        out["aios_ctl_version"] = ver.get("output", "").splitlines()[0] if ver.get("output") else ""

    aud = _run_aios_ctl_safe(["audit", "20"], timeout=6.0)
    if aud.get("ok") and aud.get("output"):
        lines = [ln for ln in aud["output"].splitlines() if "args=ssh status" not in ln]
        out["audit_tail"] = lines[-15:]

    if CHANGES_LOG_FILE.is_file():
        try:
            lines = [ln.strip() for ln in CHANGES_LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
            out["changes_log"] = list(reversed(lines[-25:]))
        except OSError:
            pass

    if REA_CHANGES_FILE.is_file():
        try:
            lines = [ln.strip() for ln in REA_CHANGES_FILE.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip().startswith("- ")]
            out["rea_changes"] = list(reversed(lines[-20:]))
        except OSError:
            pass

    if STATE_MD_FILE.is_file():
        try:
            out["state_checkpoint"] = STATE_MD_FILE.read_text(encoding="utf-8", errors="replace")[:1400]
        except OSError:
            pass

    if WEB_CONSOLE_DIR.is_dir():
        try:
            gp = subprocess.run(["git", "-C", str(WEB_CONSOLE_DIR), "status", "-sb"], text=True, capture_output=True, timeout=4)
            if gp.returncode == 0:
                out["web_console_git"] = [ln for ln in gp.stdout.splitlines() if ln.strip()][:20]
        except Exception:
            pass

    if MEMORY_DB.is_file():
        try:
            conn = sqlite3.connect(f"file:{MEMORY_DB}?mode=ro", uri=True, timeout=2.0)
            conn.row_factory = sqlite3.Row
            out["db_changes"] = [
                dict(r) for r in conn.execute("SELECT id, timestamp AS ts, area AS scope, area AS title, summary, verification, rollback_note FROM change_log ORDER BY id DESC LIMIT 15").fetchall()
            ]
            out["goals"] = [
                dict(r) for r in conn.execute("SELECT id, title, status, priority, notes, updated_at FROM goals ORDER BY CASE WHEN status='active' THEN 0 ELSE 1 END, priority ASC, id DESC LIMIT 12").fetchall()
            ]
            out["mesh_nodes"] = [
                dict(r) for r in conn.execute("SELECT node_id, hostname, os_name, cpu_threads, ram_gb, worker_url, status, last_seen FROM mesh_nodes ORDER BY node_id").fetchall()
            ]
            conn.close()
        except Exception as exc:
            out["memory_db_error"] = str(exc)

    code, board = _proxy_console_board("GET", suffix="?limit=20")
    if code == 200 and isinstance(board, dict):
        out["board_ok"] = True
        items = board.get("items") or []
        out["board_items"] = [
            {
                "id": it.get("id"),
                "status": it.get("status"),
                "priority": it.get("priority"),
                "mode": it.get("mode"),
                "source_surface": it.get("source_surface"),
                "title": it.get("title") or (str(it.get("body") or "")[:90]),
                "updated_at": it.get("updated_at") or it.get("created_at") or "",
            }
            for it in items[:20]
        ]

    try:
        import aios_cloud_hub

        cst = aios_cloud_hub.get_hub().status(probe=False)
        out["cloud_vault"] = {
            "google_connected": bool((cst.get("providers", {}).get("google") or {}).get("connected")),
            "icloud_connected": bool((cst.get("providers", {}).get("icloud") or {}).get("connected")),
            "icloud_needs_2fa": bool((cst.get("providers", {}).get("icloud") or {}).get("needs_2fa")),
            "icloud_ttl_days": (cst.get("providers", {}).get("icloud") or {}).get("ttl_days", 0),
            "indexed_items": int((cst.get("index") or {}).get("total_items") or 0),
            "alerts": cst.get("alerts") or [],
        }
    except Exception:
        pass

    c.json(200, out)


@route("GET", "/api/ops/backchannel/state")
def r_bc_state(c: Ctx) -> None:
    code, data = _ops_agent_call("GET", "/backchannel/state", timeout=25.0)
    c.json(code, data)


@route("GET", "/api/ops/backchannel/history")
def r_bc_history(c: Ctx) -> None:
    lim = int((c.qs.get("limit") or ["25"])[0])
    code, data = _ops_agent_call("GET", f"/backchannel/history?limit={lim}", timeout=15.0)
    c.json(code, data)


@route("POST", "/api/ops/backchannel/snapshot")
def r_bc_snapshot(c: Ctx) -> None:
    payload = {
        "reason": str(c.body.get("reason") or "cockpit baseline").strip(),
        "caller": str(c.body.get("caller") or "cockpit-ops").strip(),
    }
    code, data = _ops_agent_call("POST", "/backchannel/snapshot", payload, timeout=25.0)
    c.json(code, data)


@route("POST", "/api/ops/backchannel/exec")
def r_bc_exec(c: Ctx) -> None:
    raw = c.body.get("args")
    if isinstance(raw, str):
        import shlex

        args = shlex.split(raw)
    elif isinstance(raw, list):
        args = [str(x) for x in raw]
    else:
        raise HttpError(400, "args (list or string) required")
    payload = {
        "args": args,
        "reason": str(c.body.get("reason") or "").strip(),
        "caller": str(c.body.get("caller") or "cockpit-ops").strip(),
        "dry_run": bool(c.body.get("dry_run", False)),
        "timeout": float(c.body.get("timeout") or 180.0),
    }
    code, data = _ops_agent_call("POST", "/backchannel/exec", payload, timeout=float(payload["timeout"]) + 10.0)
    c.json(code, data)

@route("GET", "/api/pulse")
def r_pulse(c: Ctx) -> None:
    c.json(200, get_pulse_payload())


@route("GET", "/api/memory")
def r_memory(c: Ctx) -> None:
    c.json(200, get_memory_payload())


@route("GET", "/api/search")
def r_search(c: Ctx) -> None:
    c.json(200, run_fts_search(c.q("q")))
