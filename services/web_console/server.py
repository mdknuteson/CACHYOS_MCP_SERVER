#!/usr/bin/env python3
"""Antigravity OS Control Center — Unified OS telemetry, control, terminal, files, and Antigravity AI."""

from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import html as html_lib
import http.client
import http.cookies
import json
import mimetypes
import os
import re
import secrets
import select
import shutil
import signal
import socket
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from bulletin import BulletinDispatcher, BulletinStore
from cloud import CLOUD_MANAGER
from cloud.base import CloudError
from engines import (
    CURSOR_MODEL_DEFAULT,
    ROUTER_SESSIONS,
    SESSION_CONTINUITY_CONTRACT,
    cursor_api_key,
    engine_catalog,
    fetch_cursor_models,
    format_session_state,
    normalize_engine,
    run_engine_audit,
    stream_cursor,
    load_sealed_secrets,
    stream_router,
)
import persona
from hw_ops import (
    VENICE_OPS_MODEL_DEFAULT,
    get_hardware_telemetry,
    run_aios_ctl,
    run_sudo_command,
    stream_venice_hw_agent,
)
from rea.engine import REA_ENGINE
from rea.gates import TailscaleRateLimiter, approve_gate, load_prefs, read_changes, reject_gate
from rea.media import MAX_UPLOAD_BYTES, safe_media_path, save_upload
from rea.router import ROUTE_MATRIX, VideoUnsupportedError
from rea.traits import health_payload as rea_health_payload
from rea.traits import models_payload as rea_models_payload

REA_RATE_LIMITER = TailscaleRateLimiter(max_requests=180, window_sec=60.0)

APP_DIR = Path(__file__).resolve().parent
INDEX_HTML = APP_DIR / "index.html"
DB_PATH = APP_DIR / "console.db"
USER_PREFS_PATH = APP_DIR / "USER_PREFS.md"
CONFIG_DIR = Path.home() / ".config" / "antigravity-web-console"
TOKEN_PATH = CONFIG_DIR / "token"
PEER_TOKENS_PATH = CONFIG_DIR / "peer_tokens.json"
_PEER_CACHE: dict[str, Any] = {"mtime": 0.0, "tokens": []}


def load_peer_tokens() -> list[str]:
    try:
        if not PEER_TOKENS_PATH.is_file():
            return []
        st = PEER_TOKENS_PATH.stat()
        if st.st_mtime != _PEER_CACHE["mtime"]:
            data = json.loads(PEER_TOKENS_PATH.read_text(encoding="utf-8"))
            toks: list[str] = []
            if isinstance(data, dict):
                for v in data.values():
                    if isinstance(v, dict) and v.get("token") and not v.get("revoked"):
                        toks.append(str(v["token"]).strip())
                    elif isinstance(v, str) and v.strip():
                        toks.append(v.strip())
            _PEER_CACHE["mtime"] = st.st_mtime
            _PEER_CACHE["tokens"] = toks
        return list(_PEER_CACHE["tokens"])
    except Exception:
        return []


def token_is_valid(candidate: str) -> bool:
    if not candidate:
        return False
    if hmac.compare_digest(candidate, AUTH_TOKEN):
        return True
    for pt in load_peer_tokens():
        if pt and hmac.compare_digest(candidate, pt):
            return True
    return False

HOST = os.environ.get("AGY_WEB_HOST", "0.0.0.0")
PORT = int(os.environ.get("AGY_WEB_PORT", "8110"))
DEFAULT_WORKSPACE = os.environ.get("AGY_WEB_WORKSPACE", "/mnt/nvme-fast/cloud-stack/AI_OS_LINUX")
DEFAULT_MODEL = os.environ.get("AGY_WEB_MODEL", "gemini-4-neon-high")
AGY_BIN = shutil.which("agy") or "/usr/bin/agy"
CURRENT_USER = getpass.getuser()
SELF_PID = os.getpid()

COOKIE_NAME = "agy_console_session"
TTYD_HOST = os.environ.get("AIOS_TTYD_HOST", "127.0.0.1")
TTYD_PORT = int(os.environ.get("AIOS_TTYD_PORT", "7681"))
SHARED_CLIP_FILE = Path(os.environ.get("AIOS_SHARED_CLIPBOARD", "/mnt/nvme-fast/scratch/shared_clipboard.txt"))
SHARED_CLIP_MAX = 65536
COCKPIT_BASE = os.environ.get("AIOS_COCKPIT_BASE", "http://127.0.0.1:8100").rstrip("/")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\r")
UNIT_RE = re.compile(r"^[a-zA-Z0-9@._:\\-]+$")
AIOS_CTL_BIN = "/usr/local/bin/aios-ctl"
AIOS_MANAGED_PREFIX_RE = re.compile(r"^(aios|antigravity)-[a-z0-9._-]+\.(service|timer)$")
AIOS_MANAGED_UNITS = frozenset(
    {
        "ollama.service",
        "avahi-daemon.service",
        "scx_loader.service",
        "docker.socket",
        "docker.service",
        "virtqemud.socket",
        "virtqemud.service",
        "tailscaled.service",
        "btrfs-scrub@-.timer",
        "btrfs-scrub@mnt-sas3008.timer",
        "paccache.timer",
        "fstrim.timer",
    }
)


def is_aios_ctl_managed_unit(unit: str) -> bool:
    return bool(AIOS_MANAGED_PREFIX_RE.match(unit) or unit in AIOS_MANAGED_UNITS)

DB_LOCK = threading.Lock()
ACTIVE_LOCK = threading.Lock()
ACTIVE_PROCS: dict[str, subprocess.Popen[str]] = {}
ACTIVE_CURSOR: dict[str, dict[str, Any]] = {}
ACTIVE_ROUTER: dict[str, dict[str, Any]] = {}
LIVE_LOCK = threading.Lock()
LIVE_TURNS: dict[str, "LiveTurnTracker"] = {}
AGY_BRAIN_DIR = Path.home() / ".gemini" / "antigravity-cli" / "brain"
TERM_LOCK = threading.Lock()
TERM_PROCS: dict[str, subprocess.Popen[str]] = {}
MODELS_LOCK = threading.Lock()
MODELS_CACHE: dict[str, Any] = {"fetched_at": 0.0, "models": []}
CURSOR_MODELS_CACHE: dict[str, Any] = {"fetched_at": 0.0, "models": []}
CPU_LOCK = threading.Lock()
CPU_SAMPLE: dict[str, Any] = {"percent": 0.0, "iowait": 0.0, "per_numa": []}
BRAIN_BRIEF_LOCK = threading.Lock()
BRAIN_BRIEF_CACHE: dict[str, Any] = {"fetched_at": 0.0, "text": ""}
BULLETIN_STORE = BulletinStore(DB_PATH, DB_LOCK)
BULLETIN_DISPATCHER: BulletinDispatcher | None = None


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_or_create_token() -> str:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if TOKEN_PATH.exists():
        token = TOKEN_PATH.read_text(encoding="utf-8").strip()
        if token:
            os.chmod(TOKEN_PATH, 0o600)
            return token
    token = secrets.token_urlsafe(24)
    TOKEN_PATH.write_text(token + "\n", encoding="utf-8")
    os.chmod(TOKEN_PATH, 0o600)
    return token


AUTH_TOKEN = load_or_create_token()


def session_signature(token: str) -> str:
    return hmac.new(token.encode("utf-8"), b"agy-web-console-v1", hashlib.sha256).hexdigest()


SESSION_SIG = session_signature(AUTH_TOKEN)


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    with DB_LOCK:
        conn = get_db()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    agy_conversation_id TEXT,
                    title TEXT NOT NULL,
                    workspace TEXT NOT NULL,
                    model TEXT NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'default',
                    effort TEXT NOT NULL DEFAULT 'default',
                    skip_permissions INTEGER NOT NULL DEFAULT 0,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY,
                    conv_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    steps_json TEXT NOT NULL DEFAULT '[]',
                    usage_json TEXT NOT NULL DEFAULT '{}',
                    duration_seconds REAL,
                    status TEXT NOT NULL DEFAULT 'done',
                    model TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conv_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_convs_updated ON conversations(pinned DESC, updated_at DESC);
                """
            )
            cols = {row[1] for row in conn.execute("PRAGMA table_info(conversations)")}
            if "engine" not in cols:
                conn.execute("ALTER TABLE conversations ADD COLUMN engine TEXT NOT NULL DEFAULT 'agy'")
            if "route" not in cols:
                conn.execute("ALTER TABLE conversations ADD COLUMN route TEXT NOT NULL DEFAULT ''")
            if "cursor_agent_id" not in cols:
                conn.execute("ALTER TABLE conversations ADD COLUMN cursor_agent_id TEXT")
            if "last_engine" not in cols:
                conn.execute("ALTER TABLE conversations ADD COLUMN last_engine TEXT NOT NULL DEFAULT ''")
            if "session_state_json" not in cols:
                conn.execute("ALTER TABLE conversations ADD COLUMN session_state_json TEXT NOT NULL DEFAULT '{}'")
            if "persona" not in cols:
                conn.execute("ALTER TABLE conversations ADD COLUMN persona TEXT NOT NULL DEFAULT ''")
            if "persona_mode" not in cols:
                conn.execute("ALTER TABLE conversations ADD COLUMN persona_mode TEXT NOT NULL DEFAULT ''")
            msg_cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
            if "thinking_json" not in msg_cols:
                conn.execute("ALTER TABLE messages ADD COLUMN thinking_json TEXT NOT NULL DEFAULT '[]'")
            conn.commit()
        finally:
            conn.close()
    BULLETIN_STORE.init_schema()
    BULLETIN_STORE.recover_interrupted_items()


def db_fetchall(query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with DB_LOCK:
        conn = get_db()
        try:
            return [dict(r) for r in conn.execute(query, params).fetchall()]
        finally:
            conn.close()


def db_fetchone(query: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    with DB_LOCK:
        conn = get_db()
        try:
            row = conn.execute(query, params).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def db_execute(query: str, params: tuple[Any, ...] = ()) -> None:
    with DB_LOCK:
        conn = get_db()
        try:
            conn.execute(query, params)
            conn.commit()
        finally:
            conn.close()


def _read_proc_stat() -> tuple[int, int, int]:
    line = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0]
    parts = [int(x) for x in line.split()[1:]]
    idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
    iowait = parts[4] if len(parts) > 4 else 0
    total = sum(parts)
    return total, idle, iowait


def cpu_sampler_loop() -> None:
    prev_total, prev_idle, prev_iow = _read_proc_stat()
    while True:
        time.sleep(1.5)
        try:
            total, idle, iow = _read_proc_stat()
            dt = max(total - prev_total, 1)
            di = max(idle - prev_idle, 0)
            dw = max(iow - prev_iow, 0)
            pct = round(100.0 * (dt - di) / dt, 1)
            iow_pct = round(100.0 * dw / dt, 1)
            with CPU_LOCK:
                CPU_SAMPLE["percent"] = max(0.0, min(100.0, pct))
                CPU_SAMPLE["iowait"] = max(0.0, min(100.0, iow_pct))
            prev_total, prev_idle, prev_iow = total, idle, iow
        except Exception:
            pass


def run_cmd(args: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
        return p.returncode, p.stdout or "", p.stderr or ""
    except Exception as exc:
        return 1, "", str(exc)


def fetch_json_url(url: str, timeout: float = 1.5) -> Any | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def fetch_models(force: bool = False) -> list[dict[str, str]]:
    with MODELS_LOCK:
        now = time.time()
        if not force and MODELS_CACHE["models"] and (now - MODELS_CACHE["fetched_at"] < 600):
            return MODELS_CACHE["models"]

    models: list[dict[str, str]] = []
    rc, out, _ = run_cmd([AGY_BIN, "models"], timeout=25.0)
    if rc == 0:
        raw = ANSI_RE.sub("", out)
        for line in raw.splitlines():
            line = line.strip()
            if not line or "Fetching available models" in line:
                continue
            parts = re.split(r"\t+|\s{2,}", line, maxsplit=1)
            if len(parts) == 2 and re.match(r"^[a-z0-9._-]+$", parts[0]):
                models.append({"id": parts[0], "label": parts[1].strip()})

    if not models:
        models = [
            {"id": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"},
            {"id": "gemini-4-neon-xhigh", "label": "Gemini 4 Neon (XHigh)"},
            {"id": "gemini-4-neon-medium", "label": "Gemini 4 Neon (Medium)"},
            {"id": "gemini-4-neon-low", "label": "Gemini 4 Neon (Low)"},
            {"id": "gemini-4-carbon-high", "label": "Gemini 4 Carbon (High)"},
            {"id": "gemini-4-hydrogen-high", "label": "Gemini 4 Hydrogen (High)"},
            {"id": "claude-opus-5-5-high", "label": "Claude Opus 5.5 (High)"},
            {"id": "claude-sonnet-5-5-high", "label": "Claude Sonnet 5.5 (High)"},
        ]

    with MODELS_LOCK:
        MODELS_CACHE["models"] = models
        MODELS_CACHE["fetched_at"] = time.time()
    return models


def fetch_cursor_model_list(force: bool = False) -> list[dict[str, str]]:
    with MODELS_LOCK:
        now = time.time()
        if not force and CURSOR_MODELS_CACHE["models"] and (now - CURSOR_MODELS_CACHE["fetched_at"] < 600):
            return CURSOR_MODELS_CACHE["models"]
    try:
        models = fetch_cursor_models()
    except Exception:
        models = []
    if not models and cursor_api_key():
        models = [{"id": CURSOR_MODEL_DEFAULT, "label": "Composer 2.5"}]
    with MODELS_LOCK:
        CURSOR_MODELS_CACHE["models"] = models
        CURSOR_MODELS_CACHE["fetched_at"] = time.time()
    return models


def detect_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.168.8.1", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


_OVERVIEW_NVIDIA_FAIL_UNTIL = 0.0


def _query_overview_gpus() -> list[dict[str, Any]]:
    global _OVERVIEW_NVIDIA_FAIL_UNTIL
    gpus: list[dict[str, Any]] = []
    if not shutil.which("nvidia-smi") or time.monotonic() < _OVERVIEW_NVIDIA_FAIL_UNTIL:
        return gpus
    rc, out, _ = run_cmd(
        [
            "nvidia-smi",
            "--query-gpu=name,temperature.gpu,utilization.gpu,memory.used,memory.total,power.draw",
            "--format=csv,noheader,nounits",
        ],
        timeout=2.5,
    )
    if rc != 0:
        _OVERVIEW_NVIDIA_FAIL_UNTIL = time.monotonic() + 60.0
        return gpus
    for line in out.strip().splitlines():
        cols = [c.strip() for c in line.split(",")]
        if len(cols) >= 6:
            gpus.append(
                {
                    "name": cols[0],
                    "temp_c": cols[1],
                    "util_pct": cols[2],
                    "vram_used_mb": cols[3],
                    "vram_total_mb": cols[4],
                    "power_w": cols[5],
                }
            )
    return gpus


def get_os_overview() -> dict[str, Any]:
    # CPU & Load
    load1, load5, load15 = os.getloadavg()
    cpu_count = os.cpu_count() or 1
    cpu_model = "Unknown CPU"
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("model name"):
                cpu_model = line.split(":", 1)[1].strip()
                break
    except Exception:
        pass
    with CPU_LOCK:
        cpu_pct = CPU_SAMPLE["percent"]
        iow_pct = CPU_SAMPLE["iowait"]

    # Uptime
    uptime_sec = 0.0
    try:
        uptime_sec = float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
    except Exception:
        pass

    # Memory
    meminfo: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            k, v = line.split(":", 1)
            meminfo[k] = int(v.strip().split()[0]) * 1024
    except Exception:
        pass
    mem_total = meminfo.get("MemTotal", 0)
    mem_avail = meminfo.get("MemAvailable", 0)
    mem_used = max(mem_total - mem_avail, 0)
    swap_total = meminfo.get("SwapTotal", 0)
    swap_free = meminfo.get("SwapFree", 0)
    swap_used = max(swap_total - swap_free, 0)

    # GPU (with 60s backoff if driver is wedged)
    gpus = _query_overview_gpus()

    # Storage (deduplicated to primary mount per block device)
    disks: list[dict[str, Any]] = []
    rc, out, _ = run_cmd(
        ["df", "-B1", "-T", "--exclude-type=tmpfs", "--exclude-type=devtmpfs", "--exclude-type=efivarfs", "--exclude-type=overlay"],
        timeout=3.0,
    )
    if rc == 0:
        seen_devs: set[str] = set()
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) < 7:
                continue
            dev, fstype, size_b, used_b, avail_b, pct_s, mount = parts[0], parts[1], int(parts[2]), int(parts[3]), int(parts[4]), parts[5], parts[6]
            if dev in seen_devs and mount not in ("/", "/mnt/sas3008", "/mnt/nvme-fast", "/boot"):
                continue
            seen_devs.add(dev)
            disks.append(
                {
                    "device": dev,
                    "fstype": fstype,
                    "mount": mount,
                    "size_bytes": size_b,
                    "used_bytes": used_b,
                    "avail_bytes": avail_b,
                    "used_pct": int(pct_s.rstrip("%")) if pct_s.rstrip("%").isdigit() else 0,
                }
            )

    # Network
    net_ifaces: list[dict[str, Any]] = []
    rc, out, _ = run_cmd(["ip", "-j", "addr", "show"], timeout=3.0)
    if rc == 0:
        try:
            for iface in json.loads(out):
                name = iface.get("ifname", "")
                if name == "lo":
                    continue
                addrs = [
                    f"{a.get('local')}/{a.get('prefixlen')}"
                    for a in iface.get("addr_info", [])
                    if a.get("family") == "inet"
                ]
                net_ifaces.append(
                    {
                        "name": name,
                        "state": iface.get("operstate", "UNKNOWN"),
                        "ipv4": addrs,
                    }
                )
        except Exception:
            pass

    # Key services quick status
    key_services: list[dict[str, Any]] = []
    checks = [
        ("antigravity-web-console.service", "user", "Web Console"),
        ("app-org.kde.krdpserver.service", "user", "KRDP Server"),
        ("plasma-kwin_wayland.service", "user", "KWin Wayland"),
        ("aios-router.service", "system", "AI_OS Router"),
        ("aios-llama.service", "system", "llama.cpp (:8080)"),
        ("aios-bridge.service", "system", "AI_OS Mesh Bridge"),
        ("aios-cockpit.service", "system", "AI_OS Cockpit"),
        ("ollama.service", "system", "Ollama AI"),
        ("scx_loader.service", "system", "Sched-Ext (scx)"),
        ("ufw.service", "system", "UFW Firewall"),
        ("avahi-daemon.service", "system", "Avahi mDNS"),
        ("tailscaled.service", "system", "Tailscale"),
        ("docker.service", "system", "Docker"),
    ]
    for unit, scope, label in checks:
        cmd = ["systemctl", "--user", "is-active", unit] if scope == "user" else ["systemctl", "is-active", unit]
        _, st, _ = run_cmd(cmd, timeout=2.0)
        key_services.append(
            {
                "unit": unit,
                "scope": scope,
                "label": label,
                "state": st.strip() or "unknown",
            }
        )

    # Ollama, Mesh Bridge, AI_OS Router & Companion Studio Cockpit
    ollama_tags = fetch_json_url("http://127.0.0.1:11434/api/tags", timeout=1.2)
    ollama_ps = fetch_json_url("http://127.0.0.1:11434/api/ps", timeout=1.2)
    mesh_health = fetch_json_url("http://127.0.0.1:8105/health", timeout=1.2)
    router_health = fetch_json_url("http://127.0.0.1:8099/health", timeout=1.2)
    cockpit_health = fetch_json_url("http://127.0.0.1:8100/health", timeout=1.2)

    mem_used_pct = round(100.0 * mem_used / mem_total, 1) if mem_total else 0.0
    alerts: list[dict[str, Any]] = []
    for svc in key_services:
        if svc["state"] == "failed":
            alerts.append(
                {
                    "severity": "err",
                    "title": f"{svc['label']} failed",
                    "detail": f"{svc['unit']} ({svc['scope']}) is in failed state",
                    "prompt": f"Service `{svc['unit']}` ({svc['scope']}) is in `failed` state. Inspect its journalctl logs, diagnose the root cause, and suggest or apply a clean fix.",
                }
            )
    if mem_used_pct >= 90.0:
        alerts.append(
            {
                "severity": "warn",
                "title": f"High RAM usage ({mem_used_pct}%)",
                "detail": "System memory is above 90%",
                "prompt": f"System RAM usage is at {mem_used_pct}%. Check top memory-consuming processes, Ollama/llama.cpp VRAM/RAM residency, and advise what can be freed.",
            }
        )
    for d in disks:
        if d["used_pct"] >= 90:
            alerts.append(
                {
                    "severity": "warn",
                    "title": f"Disk {d['mount']} at {d['used_pct']}%",
                    "detail": f"{d['device']} ({d['fstype']}) is nearly full",
                    "prompt": f"Mount `{d['mount']}` ({d['device']}) is at {d['used_pct']}% capacity. Identify the largest directories/caches or old snapshots safe to clean.",
                }
            )
    wd = _read_json_file(Path("/mnt/nvme-fast/scratch/watchdog_state.json")) or {}
    wd_status = str(wd.get("status") or "")
    if wd_status and wd_status not in ("nominal", "healed"):
        alerts.append(
            {
                "severity": "warn",
                "title": f"Watchdog: {wd_status}",
                "detail": f"Last check {wd.get('ts') or '--'}",
                "prompt": f"AI_OS watchdog reports status `{wd_status}` (state: {json.dumps(wd)[:1200]}). Inspect affected services and diagnose why.",
            }
        )

    return {
        "hostname": socket.gethostname(),
        "user": CURRENT_USER,
        "lan_ip": detect_lan_ip(),
        "uptime_seconds": int(uptime_sec),
        "cpu": {
            "model": cpu_model,
            "threads": cpu_count,
            "percent": cpu_pct,
            "iowait": iow_pct,
            "load": [round(load1, 2), round(load5, 2), round(load15, 2)],
        },
        "memory": {
            "total": mem_total,
            "used": mem_used,
            "available": mem_avail,
            "used_pct": mem_used_pct,
            "swap_total": swap_total,
            "swap_used": swap_used,
        },
        "gpus": gpus,
        "disks": disks,
        "network": net_ifaces,
        "services": key_services,
        "alerts": alerts,
        "ollama": {
            "online": ollama_tags is not None,
            "models": [
                {
                    "name": m.get("name"),
                    "size": m.get("size", 0),
                    "params": (m.get("details") or {}).get("parameter_size", ""),
                    "quant": (m.get("details") or {}).get("quantization_level", ""),
                }
                for m in ((ollama_tags or {}).get("models") or [])
            ],
            "running": [m.get("name") for m in ((ollama_ps or {}).get("models") or [])],
        },
        "mesh": {
            "online": mesh_health is not None,
            "info": mesh_health,
        },
        "router": {
            "online": router_health is not None,
            "info": router_health,
        },
        "cockpit": {
            "online": cockpit_health is not None,
            "info": cockpit_health,
        },
    }


def list_systemd_services(scope: str) -> list[dict[str, Any]]:
    cmd = ["systemctl"]
    if scope == "user":
        cmd.append("--user")
    cmd += ["list-units", "--type=service", "--all", "--no-pager", "--no-legend", "--plain"]
    rc, out, _ = run_cmd(cmd, timeout=5.0)
    items: list[dict[str, Any]] = []
    if rc != 0:
        return items
    for line in out.splitlines():
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        unit, load, active, sub, desc = parts
        if load == "not-found":
            continue
        items.append(
            {
                "unit": unit,
                "load": load,
                "active": active,
                "sub": sub,
                "description": desc,
                "scope": scope,
                "controllable": (scope == "user" or is_aios_ctl_managed_unit(unit)),
            }
        )
    # Sort failed first, then active running, then alphabetical
    order = {"failed": 0, "activating": 1, "active": 2, "inactive": 3}
    items.sort(key=lambda x: (order.get(x["active"], 9), x["unit"].lower()))
    return items


def list_processes(sort_by: str = "cpu", limit: int = 60) -> list[dict[str, Any]]:
    sort_flag = "-%mem" if sort_by == "mem" else "-%cpu"
    rc, out, _ = run_cmd(
        ["ps", "-eo", "pid,user:20,pcpu,pmem,rss,stat,comm,args", f"--sort={sort_flag}", "--no-headers"],
        timeout=4.0,
    )
    procs: list[dict[str, Any]] = []
    if rc != 0:
        return procs
    for line in out.splitlines()[:limit]:
        parts = line.split(None, 7)
        if len(parts) < 7:
            continue
        pid = int(parts[0])
        user = parts[1]
        pcpu = float(parts[2])
        pmem = float(parts[3])
        rss_kb = int(parts[4])
        stat = parts[5]
        comm = parts[6]
        args = parts[7] if len(parts) > 7 else comm
        procs.append(
            {
                "pid": pid,
                "user": user,
                "cpu": pcpu,
                "mem": pmem,
                "rss_mb": round(rss_kb / 1024.0, 1),
                "stat": stat,
                "comm": comm,
                "args": args[:240],
                "can_kill": (user == CURRENT_USER and pid != SELF_PID and pid > 1),
            }
        )
    return procs


def find_latest_aios_memory_db() -> Path | None:
    live_db = Path("/home/mknuteson/AI_OS/aios_memory.db")
    if live_db.is_file() and os.access(live_db, os.R_OK):
        return live_db
    backups_dir = Path("/mnt/sas3008/AI_OS/backups")
    if not backups_dir.is_dir():
        return None
    candidates = sorted(backups_dir.glob("*/aios_memory.db"), reverse=True)
    return candidates[0] if candidates else None


def _read_json_file(path: Path) -> Any:
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return None


def _list_lab_vms() -> dict[str, Any]:
    vms_root = Path("/mnt/nvme-fast/vms")
    instances: list[dict[str, Any]] = []
    inst_dir = vms_root / "instances"
    if inst_dir.is_dir():
        for mp in sorted(inst_dir.glob("*/meta.json")):
            try:
                m = json.loads(mp.read_text(encoding="utf-8"))
                pid = m.get("pid")
                alive = False
                if isinstance(pid, int) and pid > 1:
                    try:
                        os.kill(pid, 0)
                        alive = True
                    except OSError:
                        alive = False
                snaps = sorted([s.stem for s in (mp.parent / "snaps").glob("*.qcow2")]) if (mp.parent / "snaps").is_dir() else []
                instances.append(
                    {
                        "name": m.get("name"),
                        "base": m.get("base"),
                        "state": "running" if alive else "stopped",
                        "pid": pid if alive else None,
                        "ssh_port": m.get("ssh_port"),
                        "vcpus": m.get("vcpus"),
                        "ram_mb": m.get("ram_mb"),
                        "numa_node": m.get("numa_node"),
                        "snaps": snaps,
                    }
                )
            except Exception:
                continue
    golden: list[dict[str, Any]] = []
    gdir = vms_root / ".golden"
    if gdir.is_dir():
        for f in sorted(gdir.iterdir()):
            if f.is_file() and f.suffix in (".qcow2", ".iso"):
                golden.append({"name": f.name, "size_mb": round(f.stat().st_size / (1024 * 1024), 1)})
    return {"instances": instances, "golden": golden}


def read_aios_brain() -> dict[str, Any]:
    db_file = find_latest_aios_memory_db()
    if not db_file:
        return {"available": False, "path": None}
    try:
        conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            goals = [dict(r) for r in conn.execute("SELECT title, status, priority, notes, updated_at FROM goals ORDER BY priority ASC").fetchall()]
            decisions = [dict(r) for r in conn.execute("SELECT id, topic, decision, rationale, status, updated_at FROM decisions ORDER BY id DESC LIMIT 20").fetchall()]
            runbooks = [dict(r) for r in conn.execute("SELECT name, purpose, command, requires_root FROM runbooks ORDER BY name ASC").fetchall()]
            changes = [dict(r) for r in conn.execute("SELECT id, timestamp, area, summary, verification FROM change_log ORDER BY id DESC LIMIT 20").fetchall()]
            mesh_nodes = [dict(r) for r in conn.execute("SELECT * FROM mesh_nodes ORDER BY node_id ASC").fetchall()]
            evolve_runs = [
                dict(r)
                for r in conn.execute(
                    "SELECT run_id, name, status, duration_sec, metrics_json, notes, created_at FROM experiments WHERE name LIKE 'aios_evolve_%' ORDER BY id DESC LIMIT 12"
                ).fetchall()
            ]
            vault_runs = [
                dict(r)
                for r in conn.execute(
                    "SELECT run_id, name, status, duration_sec, metrics_json, created_at FROM experiments WHERE name LIKE 'aios_vault_%' ORDER BY id DESC LIMIT 6"
                ).fetchall()
            ]
            cluster_runs = [
                dict(r)
                for r in conn.execute(
                    "SELECT run_id, name, status, duration_sec, metrics_json, created_at FROM experiments WHERE mode = 'mesh_cluster' ORDER BY id DESC LIMIT 5"
                ).fetchall()
            ]
        finally:
            conn.close()
        rag_db = Path("/mnt/nvme-fast/scratch/rag.duckdb")
        return {
            "available": True,
            "path": str(db_file),
            "goals": goals,
            "decisions": decisions,
            "runbooks": runbooks,
            "changes": changes,
            "mesh_nodes": mesh_nodes,
            "calibration": _read_json_file(Path("/mnt/nvme-fast/scratch/mesh_calibration.json")) or {},
            "watchdog": _read_json_file(Path("/mnt/nvme-fast/scratch/watchdog_state.json")),
            "briefing": _read_json_file(Path("/mnt/nvme-fast/scratch/latest_briefing.json")),
            "lab": _list_lab_vms(),
            "evolve_runs": evolve_runs,
            "vault_runs": vault_runs,
            "cluster_runs": cluster_runs,
            "rag": {
                "ready": rag_db.is_file(),
                "size_mb": round(rag_db.stat().st_size / (1024 * 1024), 2) if rag_db.is_file() else 0.0,
            },
        }
    except Exception as exc:
        return {"available": False, "path": str(db_file), "error": str(exc)}


def read_user_prefs() -> str:
    try:
        if USER_PREFS_PATH.is_file():
            return USER_PREFS_PATH.read_text(encoding="utf-8").strip()[:4000]
    except OSError:
        pass
    return ""


def get_brain_brief() -> str:
    """Build a compact cached summary of active goals, recent decisions, and changes from aios_memory.db."""
    now = time.time()
    with BRAIN_BRIEF_LOCK:
        if now - BRAIN_BRIEF_CACHE["fetched_at"] < 30.0:
            return str(BRAIN_BRIEF_CACHE["text"])

    db_file = find_latest_aios_memory_db()
    lines: list[str] = []
    if db_file:
        try:
            conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            try:
                goals = conn.execute(
                    "SELECT title, status FROM goals WHERE status != 'done' ORDER BY priority ASC LIMIT 5"
                ).fetchall()
                if goals:
                    lines.append("Active AI_OS goals: " + "; ".join(f"{r['title']} [{r['status']}]" for r in goals))
                decs = conn.execute(
                    "SELECT topic, decision FROM decisions ORDER BY id DESC LIMIT 4"
                ).fetchall()
                if decs:
                    lines.append("Recent decisions: " + "; ".join(f"{r['topic']}: {str(r['decision'])[:110]}" for r in decs))
                chgs = conn.execute(
                    "SELECT area, summary FROM change_log ORDER BY id DESC LIMIT 4"
                ).fetchall()
                if chgs:
                    lines.append("Recent OS changes: " + "; ".join(f"[{r['area']}] {str(r['summary'])[:110]}" for r in chgs))
            finally:
                conn.close()
        except Exception:
            pass

    text = "\n".join(lines)[:1800]
    with BRAIN_BRIEF_LOCK:
        BRAIN_BRIEF_CACHE["fetched_at"] = now
        BRAIN_BRIEF_CACHE["text"] = text
    return text


MACHINE_TRUTH_CACHE: dict[str, Any] = {"fetched_at": 0.0, "text": ""}
MACHINE_TRUTH_LOCK = threading.Lock()


def get_live_machine_truth() -> str:
    """Authoritative, cached 60s machine-truth packet so no engine hallucinates specs or shipped features."""
    now = time.time()
    with MACHINE_TRUTH_LOCK:
        if now - MACHINE_TRUTH_CACHE["fetched_at"] < 60.0 and MACHINE_TRUTH_CACHE["text"]:
            return str(MACHINE_TRUTH_CACHE["text"])
    lines: list[str] = []
    try:
        cpu_model = "unknown"
        cores = os.cpu_count() or 0
        for ln in Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="ignore").splitlines():
            if ln.startswith("model name"):
                cpu_model = ln.split(":", 1)[1].strip()
                break
        mem_tot = mem_avail = 0
        for ln in Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore").splitlines():
            if ln.startswith("MemTotal:"):
                mem_tot = int(ln.split()[1]) // (1024 * 1024)
            elif ln.startswith("MemAvailable:"):
                mem_avail = int(ln.split()[1]) // (1024 * 1024)
        lines.append(f"- Host: {socket.gethostname()} (CachyOS Linux, Dual-Socket NUMA) | CPU: {cpu_model} ({cores} threads)")
        lines.append(f"- RAM: {mem_tot} GiB total ({mem_avail} GiB available) | GPU: NVIDIA GeForce GTX 960 (2 GiB VRAM — desktop display only, zero local GPU AI)")
        lines.append("- Storage: OS NVMe (/ 1.9T), Fast NVMe (/mnt/nvme-fast 932G), Immutable RAID10 (/mnt/sas3008 15T)")
        svcs = ["aios-cockpit", "aios-router", "aios-grok-personal", "aios-mcp", "aios-bridge", "aios-llama", "aios-cloud-chat", "antigravity-web-console", "ufw"]
        active_svcs: list[str] = []
        for s in svcs:
            p = subprocess.run(["systemctl", "is-active", f"{s}.service"], capture_output=True, text=True, timeout=2)
            if p.stdout.strip() == "active":
                active_svcs.append(s)
        lines.append("- Active AI_OS services: " + ", ".join(active_svcs))
        lines.append("- Live Web Surfaces: Antigravity Console (https://cachyos.tail68d22d.ts.net/ -> :8110) | AI_OS V3 Companion Studio (https://cachyos.tail68d22d.ts.net:10000 & http://192.168.8.222:8100, Ops at /ops)")
        lines.append("- Shipped V3 Studio Features (DO NOT propose as missing): live SSE streaming, 500ms uncensored Visual Director, persistent inline media timeline (Re-roll/Edit/Animate 5s Wan 3.0), Him+You multi-ref casting, 1-tap + photo upload, local neural Whisper STT + Kokoro TTS voice, swipeable lightbox, ♥ favorites, 4 mood lighting themes, Spark Bar, optional PBKDF2 PIN lock.")
    except Exception:
        pass
    text = "\n".join(lines)
    with MACHINE_TRUTH_LOCK:
        MACHINE_TRUTH_CACHE["fetched_at"] = now
        MACHINE_TRUTH_CACHE["text"] = text
    return text


def _load_session_state(conv: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(conv, dict):
        return {}
    raw = conv.get("session_state_json")
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return {}


def _save_session_state(conv_id: str, state: dict[str, Any]) -> None:
    if not conv_id or not isinstance(state, dict):
        return
    try:
        db_execute(
            "UPDATE conversations SET session_state_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(state, ensure_ascii=False), utc_now(), conv_id),
        )
    except Exception:
        pass


FORGE_STOP = set("""the a an and or but if then than that this these those of to in on at for with from by as is are was were be been being it its you your i me my we our he she they them his her their not no so do does did doing have has had will would can could should may might must just now very really about into over under out up down off again more most some any all one two""".split())


def forge_persona_from_conv(conv_id: str, name: str, pid: str, mode_label: str = "Default") -> dict[str, Any]:
    """Mine a conversation's own assistant turns into a persona charter.

    Deterministic — no model call. Measures length, openers, lexicon, stage
    direction and beat habits, then keeps the two strongest real exchanges as
    exemplars. The result is a starting charter to edit, not a finished one.
    """
    import collections
    import re as _re

    rows = db_fetchall(
        "SELECT role, content FROM messages WHERE conv_id = ? AND status = 'done' ORDER BY created_at ASC",
        (conv_id,),
    )
    turns = [str(r["content"]).strip() for r in rows if r["role"] == "assistant" and str(r["content"]).strip()]
    if len(turns) < 3:
        raise ValueError(f"Need at least 3 assistant turns to forge from; found {len(turns)}.")

    lens = sorted(len(t) for t in turns)
    p50 = lens[len(lens) // 2]
    p90 = lens[min(len(lens) - 1, int(len(lens) * 0.9))]

    openers: collections.Counter[str] = collections.Counter()
    words: collections.Counter[str] = collections.Counter()
    italics = beats = 0
    for t in turns:
        first = t.split("\n")[0].strip()
        cleaned = _re.sub(r"[^A-Za-z .]", "", first).strip().lower()
        if cleaned and len(cleaned) <= 40:
            openers[cleaned] += 1
        if _re.search(r"\*[^*]{3,60}\*", t):
            italics += 1
        if "\n\n" in t:
            beats += 1
        for w in _re.findall(r"[a-z']{3,}", t.lower()):
            if w not in FORGE_STOP:
                words[w] += 1

    n = len(turns)
    top_openers = [o for o, c in openers.most_common(8) if c >= 2]
    lexicon = [w for w, c in words.most_common(40) if c / n >= 0.15][:24]

    exemplars = []
    for i, r in enumerate(rows):
        if r["role"] != "assistant":
            continue
        body = str(r["content"]).strip()
        if not (200 <= len(body) <= 1400):
            continue
        prior = next((str(rows[j]["content"]).strip() for j in range(i - 1, -1, -1) if rows[j]["role"] == "user"), "")
        if not prior:
            continue
        exemplars.append({"user": prior[:400], "assistant": body})
        if len(exemplars) >= 2:
            break

    charter = {
        "id": pid,
        "name": name,
        "tagline": f"Forged from conversation {conv_id} ({n} turns).",
        "source": f"Mined deterministically from {n} assistant turns on {utc_now()}.",
        "default_mode": "default",
        "modes": {
            "default": {
                "label": mode_label,
                "blurb": "Forged mode. Edit the rules to sharpen it.",
                "charge": "medium",
                "rules": [
                    f"You are {name}. Hold this voice for the whole turn.",
                    "Match the register of the exemplars below. Do not copy their content.",
                ],
            }
        },
        "voice": {
            "length": f"Median {p50} characters, p90 {p90}. Stay near that.",
            "beats": f"Blank line between beats, {round(beats / n * 100)}% of source turns.",
            "stage_direction": f"Italics for body and room, {round(italics / n * 100)}% of source turns.",
            "openers": top_openers,
            "negation": "",
            "imperatives": "",
        },
        "lexicon": {"measured": lexicon},
        "anti_patterns": [
            "No 'Certainly!', 'Great question', 'As an AI'.",
            "No closing 'Let me know if you need anything else'.",
        ],
        "exemplars": exemplars,
    }
    return charter


def build_shared_context(conv_id: str, include_handoff: bool = False) -> str:
    """Assemble persistent preferences, live machine truth, AI_OS brain brief, session state, and optional engine-switch handoff."""
    sections: list[str] = []
    truth = get_live_machine_truth()
    if truth:
        sections.append(f"## Live Machine Truth (verified from host — authoritative)\n{truth}")
    prefs = read_user_prefs()
    if prefs:
        sections.append(f"## User Preferences (USER_PREFS.md)\n{prefs[:2000]}")
    brief = get_brain_brief()
    if brief:
        sections.append(f"## Live AI_OS Memory Brief\n{brief}")
    conv_row = db_fetchone("SELECT workspace, session_state_json FROM conversations WHERE id = ?", (conv_id,))
    sess_block = format_session_state(_load_session_state(conv_row))
    persona_block = ""
    try:
        prow = db_fetchone("SELECT persona, persona_mode FROM conversations WHERE id = ?", (conv_id,))
        if prow and prow.get("persona"):
            persona_block = persona.render(str(prow["persona"]), str(prow.get("persona_mode") or ""))
    except Exception:
        persona_block = ""
    if persona_block:
        sections.append(persona_block)
    sections.append(SESSION_CONTINUITY_CONTRACT)
    if sess_block:
        sections.append(sess_block)
    try:
        board_ws = str(conv_row.get("workspace") or "") if conv_row else ""
        board_digest = BULLETIN_STORE.build_context_digest(workspace=board_ws)
        if board_digest:
            sections.append(f"## Live Bulletin Board (Thought Fairies)\n{board_digest}")
    except Exception:
        pass
    if include_handoff:
        rows = db_fetchall(
            "SELECT role, content, model, status FROM messages WHERE conv_id = ? ORDER BY created_at ASC",
            (conv_id,),
        )
        prior: list[str] = []
        # Exclude the just-inserted running assistant placeholder, failed error turns, and current user turn if present
        for r in rows[-12:]:
            if r.get("status") in ("running", "error"):
                continue
            body = str(r.get("content") or "").strip()
            if not body:
                continue
            if r["role"] == "assistant" and body.startswith("**Server Error:**"):
                continue
            tag = "User" if r["role"] == "user" else f"Assistant ({r.get('model') or 'ai'})"
            prior.append(f"- {tag}: {body[:600]}")
        # Keep the previous turns (drop the very last user turn since it is the prompt being sent now)
        if prior and prior[-1].startswith("- User:"):
            prior = prior[:-1]
        if prior:
            sections.append("## Prior Thread Handoff (from previous engine in this conversation)\n" + "\n".join(prior[-8:])[:4500])
    return "\n\n".join(sections).strip()


def _active_conv_ids() -> list[str]:
    with ACTIVE_LOCK:
        ids = set(ACTIVE_PROCS.keys())
        ids.update(k for k, v in ACTIVE_CURSOR.items() if v.get("run") is not None)
        ids.update(ACTIVE_ROUTER.keys())
    return sorted(ids)


def _is_conv_running(conv_id: str) -> bool:
    with ACTIVE_LOCK:
        proc = ACTIVE_PROCS.get(conv_id)
        if proc is not None and proc.poll() is None:
            return True
        if (ACTIVE_CURSOR.get(conv_id) or {}).get("run") is not None:
            return True
        if conv_id in ACTIVE_ROUTER:
            return True
    return False


def _cancel_active_turn(conv_id: str) -> bool:
    killed = False
    with ACTIVE_LOCK:
        cursor_run = (ACTIVE_CURSOR.get(conv_id) or {}).get("run")
        router_state = ACTIVE_ROUTER.get(conv_id)
        proc = ACTIVE_PROCS.get(conv_id)
    if cursor_run is not None and getattr(cursor_run, "status", "") == "running":
        try:
            if cursor_run.supports("cancel"):
                cursor_run.cancel()
                killed = True
        except Exception:
            pass
    if router_state is not None:
        cancel_ev = router_state.get("cancel")
        if cancel_ev is not None:
            cancel_ev.set()
            killed = True
        resp = router_state.get("resp")
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass
    if proc and proc.poll() is None:
        try:
            proc.send_signal(signal.SIGTERM)
            killed = True
        except Exception:
            pass
    return killed


def enrich_conv(conv: dict[str, Any]) -> dict[str, Any]:
    conv["is_running"] = _is_conv_running(conv["id"])
    conv["skip_permissions"] = bool(conv.get("skip_permissions"))
    conv["pinned"] = bool(conv.get("pinned"))
    return conv


def format_sse(event: str, payload: dict[str, Any]) -> bytes:
    data = json.dumps(payload, ensure_ascii=False)
    return f"event: {event}\ndata: {data}\n\n".encode("utf-8")


def _tool_target_preview(tool_name: str, params: dict[str, Any]) -> str:
    for key in ("Path", "path", "TargetFile", "file_path", "CommandLine", "command", "query", "route"):
        val = params.get(key)
        if val:
            s = str(val).strip()
            if len(s) > 72:
                s = s[:69] + "…"
            return s
    return ""


class LiveTurnTracker:
    """Thread-safe side-channel state, SSE serializer, and 1s heartbeat for an active turn."""

    def __init__(self, conv_id: str, engine: str, model: str, raw_emit) -> None:
        self.conv_id = conv_id
        self.engine = engine
        self.model = model
        self._raw_emit = raw_emit
        self._emit_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self.stop_ev = threading.Event()
        self.t0 = time.monotonic()
        self.started_at = utc_now()
        self.last_event_mono = self.t0
        self.phase = "initializing"
        self.detail = f"Starting {engine} ({model})…"
        self.active_tool: dict[str, Any] | None = None
        self.waiting_info: dict[str, Any] | None = None
        self.thinking_entries: list[dict[str, Any]] = []
        self.notices: list[dict[str, Any]] = []
        self.steps_by_index: dict[int, dict[str, Any]] = {}
        self._thinking_chars = 0
        self.response_text = ""
        self.assistant_msg_id = ""
        with LIVE_LOCK:
            LIVE_TURNS[conv_id] = self

    def emit(self, event_name: str, payload: dict[str, Any]) -> bool:
        with self._emit_lock:
            return bool(self._raw_emit(event_name, payload))

    def set_phase(
        self,
        phase: str,
        detail: str = "",
        active_tool: dict[str, Any] | None = None,
        clear_tool: bool = False,
    ) -> None:
        now = time.monotonic()
        with self._state_lock:
            self.phase = phase
            if detail:
                self.detail = detail
            if active_tool is not None:
                self.active_tool = active_tool
            elif clear_tool:
                self.active_tool = None
            self.last_event_mono = now
            snap_tool = dict(self.active_tool) if self.active_tool else None
            elapsed = round(now - self.t0, 2)
        self.emit(
            "phase",
            {
                "phase": phase,
                "detail": detail or self.detail,
                "active_tool": snap_tool,
                "elapsed_seconds": elapsed,
                "ts": utc_now(),
            },
        )

    def add_thinking(
        self,
        text: str,
        *,
        source: str = "",
        mode: str = "delta",
        step_index: int | None = None,
        duration_ms: int | None = None,
    ) -> None:
        if not text:
            return
        now = time.monotonic()
        ts = utc_now()
        with self._state_lock:
            self.last_event_mono = now
            self._thinking_chars += len(text)
            if self.phase in ("initializing", "streaming") and not self.active_tool:
                self.phase = "thinking"
                self.detail = f"{source or self.engine} reasoning…"
            elif self.phase == "thinking" and not self.active_tool:
                self.detail = f"{source or self.engine} reasoning…"
            if (
                mode == "delta"
                and self.thinking_entries
                and self.thinking_entries[-1].get("mode") == "delta"
                and self.thinking_entries[-1].get("source") == source
            ):
                self.thinking_entries[-1]["text"] += text
                self.thinking_entries[-1]["ts"] = ts
                if duration_ms is not None:
                    self.thinking_entries[-1]["duration_ms"] = duration_ms
            else:
                entry: dict[str, Any] = {
                    "text": text,
                    "source": source or self.engine,
                    "mode": mode,
                    "ts": ts,
                }
                if step_index is not None:
                    entry["step_index"] = step_index
                if duration_ms is not None:
                    entry["duration_ms"] = duration_ms
                self.thinking_entries.append(entry)
                if len(self.thinking_entries) > 200:
                    self.thinking_entries = self.thinking_entries[-200:]
        payload: dict[str, Any] = {
            "text": text,
            "source": source or self.engine,
            "mode": mode,
            "ts": ts,
            "elapsed_seconds": round(now - self.t0, 2),
        }
        if step_index is not None:
            payload["step_index"] = step_index
        if duration_ms is not None:
            payload["duration_ms"] = duration_ms
        self.emit("thinking", payload)

    def record_tool(self, step_rec: dict[str, Any]) -> None:
        now = time.monotonic()
        st_idx = int(step_rec.get("step_index") or 0)
        state = str(step_rec.get("state") or "")
        tname = str(step_rec.get("tool_name") or "tool")
        params = step_rec.get("parameters") if isinstance(step_rec.get("parameters"), dict) else {}
        preview = _tool_target_preview(tname, params)
        with self._state_lock:
            self.steps_by_index[st_idx] = step_rec
            self.last_event_mono = now
            if state == "ACTIVE":
                self.phase = "executing"
                self.active_tool = {"tool_name": tname, "preview": preview, "step_index": st_idx}
                self.detail = f"{tname}: {preview}" if preview else f"Running {tname}…"
            else:
                if self.active_tool and self.active_tool.get("step_index") == st_idx:
                    self.active_tool = None
                self.phase = "thinking"
                self.detail = (
                    f"Tool error ({tname}) — evaluating…"
                    if state == "ERROR"
                    else f"Completed {tname} — reasoning next step…"
                )
        self.emit("tool", step_rec)

    def record_delta(self, text: str, step_index: int | None = None) -> None:
        now = time.monotonic()
        with self._state_lock:
            self.last_event_mono = now
            self.phase = "streaming"
            self.detail = "Writing response…"
            self.active_tool = None
            if text:
                self.response_text += text
        payload: dict[str, Any] = {"text": text}
        if step_index is not None:
            payload["step_index"] = step_index
        self.emit("delta", payload)

    def record_notice(self, text: str, level: str = "info") -> None:
        clean = (text or "").strip()
        if not clean:
            return
        now = time.monotonic()
        rec = {"text": clean[:1200], "level": level, "ts": utc_now()}
        with self._state_lock:
            self.last_event_mono = now
            self.notices.append(rec)
            if len(self.notices) > 80:
                self.notices = self.notices[-80:]
        self.emit("notice", rec)

    def record_waiting(self, reason: str, detail: str, extra: dict[str, Any] | None = None) -> None:
        now = time.monotonic()
        info = {"reason": reason, "detail": detail, "ts": utc_now()}
        if extra:
            info.update(extra)
        with self._state_lock:
            self.last_event_mono = now
            self.phase = "waiting"
            self.detail = detail
            self.waiting_info = info
        self.emit("waiting", info)

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._state_lock:
            return {
                "conv_id": self.conv_id,
                "assistant_message_id": self.assistant_msg_id,
                "engine": self.engine,
                "model": self.model,
                "started_at": self.started_at,
                "phase": self.phase,
                "detail": self.detail,
                "active_tool": dict(self.active_tool) if self.active_tool else None,
                "waiting": dict(self.waiting_info) if self.waiting_info else None,
                "elapsed_seconds": round(now - self.t0, 2),
                "since_activity_seconds": round(max(now - self.last_event_mono, 0.0), 2),
                "stall_warning": bool(max(now - self.last_event_mono, 0.0) > 90.0 and not self.active_tool),
                "step_count": len(self.steps_by_index),
                "thinking_chars": self._thinking_chars,
                "content": self.response_text,
                "thinking": [dict(x) for x in self.thinking_entries],
                "steps": [self.steps_by_index[k] for k in sorted(self.steps_by_index)],
                "notices": [dict(x) for x in self.notices[-25:]],
            }

    def start_heartbeat(self) -> threading.Thread:
        def _loop() -> None:
            while not self.stop_ev.wait(1.0):
                now = time.monotonic()
                with self._state_lock:
                    since = round(max(now - self.last_event_mono, 0.0), 2)
                    payload = {
                        "phase": self.phase,
                        "detail": self.detail,
                        "active_tool": dict(self.active_tool) if self.active_tool else None,
                        "elapsed_seconds": round(now - self.t0, 2),
                        "since_activity_seconds": since,
                        "stall_warning": bool(since > 90.0 and not self.active_tool),
                        "step_count": len(self.steps_by_index),
                        "thinking_chars": self._thinking_chars,
                    }
                if not self.emit("heartbeat", payload):
                    # Client disconnected; keep backend state updating until turn ends
                    pass

        th = threading.Thread(target=_loop, daemon=True)
        th.start()
        return th

    def close(self) -> None:
        self.stop_ev.set()
        with LIVE_LOCK:
            if LIVE_TURNS.get(self.conv_id) is self:
                LIVE_TURNS.pop(self.conv_id, None)


class AgyTranscriptTailer:
    """Tails agy's transcript.jsonl side-channel to surface step thinking summaries in real time."""

    def __init__(
        self,
        agy_conv_id: str,
        *,
        start_offset: int,
        stop_ev: threading.Event,
        on_thinking,
        on_step_meta=None,
        brain_dir: Path | None = None,
    ) -> None:
        self.agy_conv_id = agy_conv_id
        self.brain_dir = brain_dir or AGY_BRAIN_DIR
        self.path = self.brain_dir / agy_conv_id / ".system_generated" / "logs" / "transcript.jsonl"
        self.offset = max(int(start_offset), 0)
        self.stop_ev = stop_ev
        self.on_thinking = on_thinking
        self.on_step_meta = on_step_meta
        self._seen_steps: set[int] = set()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    @classmethod
    def current_offset(cls, agy_conv_id: str | None, brain_dir: Path | None = None) -> int:
        if not agy_conv_id:
            return 0
        p = (brain_dir or AGY_BRAIN_DIR) / agy_conv_id / ".system_generated" / "logs" / "transcript.jsonl"
        try:
            return p.stat().st_size if p.is_file() else 0
        except OSError:
            return 0

    def drain_once(self) -> int:
        emitted = 0
        with self._lock:
            try:
                if not self.path.is_file():
                    return 0
                size = self.path.stat().st_size
                if size < self.offset:
                    self.offset = 0
                if size == self.offset:
                    return 0
                with self.path.open("rb") as fh:
                    fh.seek(self.offset)
                    chunk = fh.read()
            except OSError:
                return 0

            last_nl = chunk.rfind(b"\n")
            if last_nl == -1:
                return 0
            complete = chunk[: last_nl + 1]
            self.offset += len(complete)

            for raw_line in complete.splitlines():
                if not raw_line.strip():
                    continue
                try:
                    rec = json.loads(raw_line.decode("utf-8", errors="replace"))
                except Exception:
                    continue
                if rec.get("type") != "PLANNER_RESPONSE":
                    continue
                step_idx = int(rec.get("step_index") or 0)
                if step_idx in self._seen_steps:
                    continue
                thinking = str(rec.get("thinking") or "").strip()
                if thinking:
                    self._seen_steps.add(step_idx)
                    emitted += 1
                    self.on_thinking(step_idx, thinking)
                elif self.on_step_meta and rec.get("tool_calls"):
                    names = [str(t.get("name") or "") for t in rec.get("tool_calls") or [] if t.get("name")]
                    if names:
                        self.on_step_meta(step_idx, names)
        return emitted

    def start(self) -> threading.Thread:
        def _loop() -> None:
            while not self.stop_ev.wait(0.35):
                self.drain_once()

        self._thread = threading.Thread(target=_loop, daemon=True)
        self._thread.start()
        return self._thread


def _get_active_turns_info() -> list[dict[str, Any]]:
    """Snapshot currently running interactive turns for async Thought Fairy fit triage."""
    out: list[dict[str, Any]] = []
    active_ids = _active_conv_ids()
    for cid in active_ids:
        if BULLETIN_DISPATCHER is not None and BULLETIN_DISPATCHER.is_board_conv(cid):
            continue
        conv = db_fetchone("SELECT id, title, workspace, engine, model FROM conversations WHERE id = ?", (cid,))
        with LIVE_LOCK:
            tr = LIVE_TURNS.get(cid)
            snap = tr.snapshot() if tr else {}
        out.append(
            {
                "conv_id": cid,
                "title": (conv or {}).get("title") or cid,
                "workspace": (conv or {}).get("workspace") or DEFAULT_WORKSPACE,
                "phase": snap.get("phase") or "running",
                "detail": snap.get("detail") or "",
            }
        )
    return out


def _get_busy_interactive_workspaces() -> set[str]:
    """Return canonical workspaces held by active mutating interactive turns (agy/cursor)."""
    busy: set[str] = set()
    with ACTIVE_LOCK:
        mutating_cids = set(ACTIVE_PROCS.keys())
        mutating_cids.update(k for k, v in ACTIVE_CURSOR.items() if v.get("run") is not None)
    for cid in mutating_cids:
        if BULLETIN_DISPATCHER is not None and BULLETIN_DISPATCHER.is_board_conv(cid):
            continue
        conv = db_fetchone("SELECT workspace FROM conversations WHERE id = ?", (cid,))
        if conv and conv.get("workspace"):
            busy.add(os.path.realpath(str(conv["workspace"])))
    return busy


def _board_triage_llm(messages: list[dict[str, str]], route: str) -> str:
    """Fast bounded router call used exclusively by async Thought Fairy fit triage."""
    active: dict[str, Any] = {"cancel": threading.Event()}
    timer = threading.Timer(25.0, active["cancel"].set)
    timer.daemon = True
    timer.start()
    chunks: list[str] = []
    try:
        for ev, payload in stream_router(messages, route, active=active):
            if ev == "delta":
                chunks.append(str(payload.get("text") or ""))
            elif ev == "result" and payload.get("text") and not "".join(chunks).strip():
                chunks = [str(payload.get("text") or "")]
    finally:
        timer.cancel()
    return "".join(chunks).strip()


def _run_board_item_turn(
    item: dict[str, Any],
    prompt: str,
    is_auto_exec: bool,
    timeout_sec: float,
) -> dict[str, Any]:
    """Execute a queued Brainstorm or Auto-Execute Thought Fairy through LiveTurnTracker."""
    item_id = str(item["id"])
    workspace = str(item.get("workspace") or DEFAULT_WORKSPACE).strip() or DEFAULT_WORKSPACE
    if not Path(workspace).is_dir():
        workspace = DEFAULT_WORKSPACE

    raw_engine = str(item.get("engine") or "agy").strip().lower()
    if raw_engine == "rea":
        engine, route = "rea", "rea"
        model = str(item.get("model") or "").strip() or "rea-auto"
    else:
        engine, route = normalize_engine(raw_engine, raw_engine if raw_engine in ("grok", "venice") else "")
        model = str(item.get("model") or "").strip()
        if engine == "cursor":
            model = model or CURSOR_MODEL_DEFAULT
        elif engine == "router":
            model = route
        else:
            model = model or DEFAULT_MODEL

    mode = "accept-edits" if is_auto_exec else "plan"
    skip_perm = bool(is_auto_exec)
    now = utc_now()

    conv = None
    existing_cid = item.get("linked_conv_id")
    if existing_cid:
        conv = db_fetchone("SELECT * FROM conversations WHERE id = ?", (str(existing_cid),))

    if conv is None:
        conv_id = uuid.uuid4().hex[:12]
        prefix = "Exec" if is_auto_exec else "Brainstorm"
        title = f"[Board {item_id} · {prefix}] {item['title']}"[:120]
        db_execute(
            """
            INSERT INTO conversations
                (id, agy_conversation_id, title, workspace, model, mode, effort, skip_permissions, pinned, created_at, updated_at, engine, route, last_engine)
            VALUES (?, NULL, ?, ?, ?, ?, 'default', ?, 0, ?, ?, ?, ?, ?)
            """,
            (conv_id, title, workspace, model, mode, 1 if skip_perm else 0, now, now, engine, route, engine),
        )
        conv = db_fetchone("SELECT * FROM conversations WHERE id = ?", (conv_id,))
        assert conv is not None
    else:
        conv_id = str(conv["id"])
        db_execute(
            """
            UPDATE conversations
            SET workspace = ?, model = ?, mode = ?, skip_permissions = ?, engine = ?, route = ?, last_engine = ?, updated_at = ?
            WHERE id = ?
            """,
            (workspace, model, mode, 1 if skip_perm else 0, engine, route, engine, now, conv_id),
        )

    BULLETIN_STORE.update_item(item_id, {"linked_conv_id": conv_id})
    if BULLETIN_DISPATCHER is not None:
        BULLETIN_DISPATCHER.set_running_conv(item_id, conv_id)

    user_msg_id = uuid.uuid4().hex[:12]
    assistant_msg_id = uuid.uuid4().hex[:12]
    db_execute(
        """
        INSERT INTO messages (id, conv_id, role, content, steps_json, usage_json, duration_seconds, status, model, created_at)
        VALUES (?, ?, 'user', ?, '[]', '{}', NULL, 'done', ?, ?)
        """,
        (user_msg_id, conv_id, prompt, model, now),
    )
    db_execute(
        """
        INSERT INTO messages (id, conv_id, role, content, steps_json, usage_json, duration_seconds, status, model, created_at)
        VALUES (?, ?, 'assistant', '', '[]', '{}', NULL, 'running', ?, ?)
        """,
        (assistant_msg_id, conv_id, model, utc_now()),
    )

    agent_prompt = prompt
    if engine in ("agy", "cursor"):
        ctx = build_shared_context(conv_id, include_handoff=False)
        if ctx:
            agent_prompt = f"[AI_OS Shared Context]\n{ctx}\n\n[User Request]\n{prompt}"

    tracker = LiveTurnTracker(conv_id, engine, model, lambda _ev, _p: True)
    tracker.assistant_msg_id = assistant_msg_id
    tracker.start_heartbeat()

    timed_out = threading.Event()

    def _on_timeout() -> None:
        timed_out.set()
        _cancel_active_turn(conv_id)

    watchdog = threading.Timer(max(30.0, float(timeout_sec)), _on_timeout)
    watchdog.daemon = True
    watchdog.start()

    response_chunks: list[str] = []
    final_usage: dict[str, Any] = {}
    final_duration: float | None = None
    final_status = "done"
    err_text = ""
    rea_run_id: str | None = None
    rea_gate_id: str | None = None
    agy_conv_id = conv.get("agy_conversation_id")
    external_id = conv.get("cursor_agent_id")
    tailer: AgyTranscriptTailer | None = None
    proc: subprocess.Popen[str] | None = None

    try:
        if engine == "rea":
            tracker.set_phase("thinking", "Board dispatching via REA Auto-Router…")
            rea_run = REA_ENGINE.start_run(packet=prompt)
            rea_run_id = rea_run.run_id
            BULLETIN_STORE.update_item(item_id, {"rea_run_id": rea_run_id})
            route_header = ""
            for raw_chunk in rea_run.iter_sse(last_event_id=0):
                if timed_out.is_set():
                    final_status = "timeout"
                    break
                block = raw_chunk.decode("utf-8", errors="replace")
                ev_name = ""
                ev_data = ""
                for ln in block.splitlines():
                    if ln.startswith("event:"):
                        ev_name = ln.split(":", 1)[1].strip()
                    elif ln.startswith("data:"):
                        ev_data = ln.split(":", 1)[1].strip()
                if not ev_name or not ev_data:
                    continue
                try:
                    payload = json.loads(ev_data)
                except Exception:
                    continue
                if ev_name == "route":
                    cls_name = payload.get("class") or "auto"
                    trait_name = payload.get("trait") or ""
                    route_header = f"*[REA Route: `{cls_name}` · trait `{trait_name}` · run `{rea_run_id}`]*\n\n"
                    tracker.set_phase("thinking", f"REA routed → {cls_name} ({trait_name})")
                elif ev_name == "delta":
                    txt = str(payload.get("text") or payload.get("summary") or "")
                    if txt:
                        response_chunks.append(txt)
                        tracker.record_delta(txt)
                elif ev_name == "gate":
                    rea_gate_id = str(payload.get("id") or rea_run_id)
                    q_txt = str(payload.get("question") or "Approval required.")
                    response_chunks.append(f"\n\n> **REA Approval Gate (`{rea_gate_id}`):** {q_txt}\n")
                    tracker.record_waiting("rea_gate", q_txt, extra=payload)
                elif ev_name == "error":
                    final_status = "error"
                    err_text = str(payload.get("message") or "REA error")
                    if not "".join(response_chunks).strip():
                        response_chunks.append(f"**REA Error:** `{err_text}`")
                elif ev_name == "done":
                    st_val = str(payload.get("status") or "ok").lower()
                    if st_val == "gated":
                        final_status = "gated"
                        rea_gate_id = str(payload.get("gate_id") or rea_gate_id or rea_run_id)
                    elif st_val not in ("ok", "done", "success"):
                        final_status = st_val
            if route_header:
                response_chunks.insert(0, route_header)
        elif engine in ("cursor", "router"):
            active: dict[str, Any] = {"cancel": threading.Event()}
            tracker.set_phase("thinking", f"Board running {engine} ({model})…")
            if engine == "cursor":
                with ACTIVE_LOCK:
                    ACTIVE_CURSOR[conv_id] = active
                iterator = stream_cursor(
                    prompt=agent_prompt,
                    model=model,
                    workspace=workspace,
                    mode=mode,
                    conv_id=conv_id,
                    agent_id=conv.get("cursor_agent_id"),
                    active=active,
                )
            else:
                with ACTIVE_LOCK:
                    ACTIVE_ROUTER[conv_id] = active
                shared = build_shared_context(conv_id, include_handoff=False)
                sys_prompt = "You are answering inside the AI_OS control console Bulletin Board runner. Be direct and concrete."
                if shared:
                    sys_prompt = f"{sys_prompt}\n\n{shared}"
                iterator = stream_router(
                    [{"role": "system", "content": sys_prompt}, {"role": "user", "content": prompt}],
                    route,
                    active=active,
                    agentic=True,
                    workspace=workspace,
                    mode=str(conv.get("mode") or "default"),
                    conv_id=conv_id,
                    session_state=_load_session_state(conv),
                )
            try:
                for ev, payload in iterator:
                    if ev == "session":
                        _save_session_state(conv_id, payload)
                    elif ev == "agent":
                        external_id = payload.get("cursor_agent_id") or external_id
                        if external_id:
                            db_execute(
                                "UPDATE conversations SET cursor_agent_id = ?, updated_at = ? WHERE id = ?",
                                (external_id, utc_now(), conv_id),
                            )
                    elif ev == "thinking":
                        tracker.add_thinking(
                            payload.get("text") or "",
                            source=str(payload.get("source") or engine),
                            mode=str(payload.get("mode") or "delta"),
                            duration_ms=payload.get("duration_ms"),
                        )
                    elif ev == "phase":
                        tracker.set_phase(str(payload.get("phase") or "thinking"), str(payload.get("detail") or ""))
                    elif ev == "delta":
                        txt = str(payload.get("text") or "")
                        response_chunks.append(txt)
                        tracker.record_delta(txt)
                    elif ev == "tool":
                        tracker.record_tool(payload)
                    elif ev == "usage":
                        final_usage = payload.get("usage") or final_usage
                    elif ev == "error":
                        final_status = "error"
                        err_text = str(payload.get("message") or "error")
                        if not "".join(response_chunks).strip():
                            response_chunks.append(f"**Error:**\n```\n{err_text}\n```")
                    elif ev == "result":
                        final_status = str(payload.get("status") or final_status)
                        if payload.get("duration") is not None:
                            final_duration = float(payload["duration"])
                        if payload.get("usage"):
                            final_usage = payload["usage"]
                        ftxt = str(payload.get("text") or "")
                        if ftxt.strip():
                            response_chunks = [ftxt]
            finally:
                with ACTIVE_LOCK:
                    if engine == "cursor":
                        ACTIVE_CURSOR.pop(conv_id, None)
                    else:
                        ACTIVE_ROUTER.pop(conv_id, None)
        else:
            cmd = [AGY_BIN, "--output-format", "stream-json", "--model", model]
            if mode in ("accept-edits", "plan"):
                cmd += ["--mode", mode]
            if skip_perm:
                cmd.append("--dangerously-skip-permissions")
            if agy_conv_id:
                cmd += ["--conversation", str(agy_conv_id)]
            cmd.append(f"--print={agent_prompt}")

            env = os.environ.copy()
            env["PYTHONUNBUFFERED"] = "1"
            env["NO_COLOR"] = "1"
            stderr_lines: list[str] = []

            def _ensure_tailer(cid: str, start_offset: int) -> None:
                nonlocal tailer
                if tailer is not None or not cid:
                    return
                tailer = AgyTranscriptTailer(
                    cid,
                    start_offset=start_offset,
                    stop_ev=tracker.stop_ev,
                    on_thinking=lambda sidx, txt: tracker.add_thinking(txt, source="agy", mode="step", step_index=sidx),
                    on_step_meta=lambda sidx, names: tracker.set_phase("thinking", f"Planned step {sidx}: {', '.join(names[:3])}"),
                )
                tailer.start()

            if agy_conv_id:
                _ensure_tailer(str(agy_conv_id), AgyTranscriptTailer.current_offset(str(agy_conv_id)))

            tracker.set_phase("thinking", f"Board launching agy ({model})…")
            proc = subprocess.Popen(
                cmd,
                cwd=workspace,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=env,
            )
            with ACTIVE_LOCK:
                ACTIVE_PROCS[conv_id] = proc

            def _drain_err() -> None:
                assert proc is not None and proc.stderr is not None
                for raw_err in proc.stderr:
                    clean = ANSI_RE.sub("", raw_err).strip()
                    if clean:
                        stderr_lines.append(clean)
                        tracker.record_notice(clean, level="warn" if "error" in clean.lower() else "info")

            err_th = threading.Thread(target=_drain_err, daemon=True)
            err_th.start()

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ev_type = ev.get("event")
                if ev_type == "init":
                    cid = ev.get("conversation_id")
                    if cid and cid != agy_conv_id:
                        agy_conv_id = cid
                        db_execute(
                            "UPDATE conversations SET agy_conversation_id = ?, updated_at = ? WHERE id = ?",
                            (agy_conv_id, utc_now(), conv_id),
                        )
                    if agy_conv_id:
                        _ensure_tailer(str(agy_conv_id), 0)
                    tracker.set_phase("thinking", f"Board agy ready — reasoning ({model})…")
                elif ev_type == "step_update":
                    su = ev.get("step_update") or {}
                    st_type = su.get("step_type")
                    st_idx = int(su.get("step_index") or 0)
                    state = su.get("state") or ""
                    if st_type == "tool":
                        tool_info = su.get("tool_info") or {}
                        err_obj = tool_info.get("error")
                        err_msg = err_obj.get("message") if isinstance(err_obj, dict) else (str(err_obj) if err_obj else None)
                        output_val = tool_info.get("output") or (f"[Error] {err_msg}" if err_msg else None)
                        tracker.record_tool(
                            {
                                "step_index": st_idx,
                                "type": "tool",
                                "state": state,
                                "tool_name": su.get("tool_name") or tool_info.get("name") or "tool",
                                "parameters": tool_info.get("parameters") or {},
                                "output": output_val,
                                "error": err_msg,
                                "duration_seconds": su.get("duration_seconds"),
                            }
                        )
                        if tailer is not None:
                            tailer.drain_once()
                    elif st_type == "agent_response":
                        delta = su.get("text_delta") or ""
                        if delta:
                            response_chunks.append(delta)
                            tracker.record_delta(delta, step_index=st_idx)
                        if su.get("usage"):
                            final_usage = su["usage"]
                        if state == "DONE" and tailer is not None:
                            tailer.drain_once()
                elif ev_type == "result":
                    res = ev.get("result") or {}
                    cid = res.get("conversation_id")
                    if cid and cid != agy_conv_id:
                        agy_conv_id = cid
                        db_execute(
                            "UPDATE conversations SET agy_conversation_id = ?, updated_at = ? WHERE id = ?",
                            (agy_conv_id, utc_now(), conv_id),
                        )
                    if res.get("usage"):
                        final_usage = res["usage"]
                    if res.get("duration_seconds") is not None:
                        final_duration = float(res["duration_seconds"])
                    full_resp = res.get("response")
                    if full_resp and not "".join(response_chunks).strip():
                        response_chunks = [full_resp]
                        tracker.record_delta(full_resp, step_index=-1)
                    if res.get("status") not in (None, "SUCCESS"):
                        final_status = str(res.get("status")).lower()

            proc.wait()
            err_th.join(timeout=2.0)
            if proc.returncode != 0:
                if timed_out.is_set():
                    final_status = "timeout"
                    err_text = f"Board task exceeded timeout ({int(timeout_sec // 60)} min)."
                elif proc.returncode in (-signal.SIGTERM, -signal.SIGINT, 130, 143):
                    final_status = "cancelled"
                else:
                    final_status = "error"
                    err_text = "\n".join(stderr_lines[-20:]) or f"agy exited with code {proc.returncode}"
                    if not "".join(response_chunks).strip():
                        response_chunks.append(f"**Error:**\n```\n{err_text}\n```")
    except Exception as exc:
        final_status = "error"
        err_text = str(exc)
        response_chunks.append(f"\n**Server Error:** `{exc}`")
    finally:
        watchdog.cancel()
        if tailer is not None:
            tailer.drain_once()
        if proc is not None:
            with ACTIVE_LOCK:
                if ACTIVE_PROCS.get(conv_id) is proc:
                    ACTIVE_PROCS.pop(conv_id, None)
        tracker.close()
        if final_duration is None:
            final_duration = round(time.monotonic() - tracker.t0, 3)
        final_text = "".join(response_chunks)
        ordered_steps = [tracker.steps_by_index[k] for k in sorted(tracker.steps_by_index)]
        thinking_list = list(tracker.thinking_entries)
        db_execute(
            """
            UPDATE messages
            SET content = ?, steps_json = ?, thinking_json = ?, usage_json = ?, duration_seconds = ?, status = ?
            WHERE id = ?
            """,
            (
                final_text,
                json.dumps(ordered_steps, ensure_ascii=False),
                json.dumps(thinking_list, ensure_ascii=False),
                json.dumps(final_usage, ensure_ascii=False),
                final_duration,
                final_status,
                assistant_msg_id,
            ),
        )
        db_execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (utc_now(), conv_id))
        # Keep shared persistent session ledger synced for agy & cursor turns too
        if tracker.engine in ("agy", "cursor"):
            conv_now = db_fetchone("SELECT workspace, session_state_json FROM conversations WHERE id = ?", (conv_id,))
            st = _load_session_state(conv_now)
            st.setdefault("session_id", uuid.uuid4().hex[:12])
            st["turn_count"] = int(st.get("turn_count") or 0) + 1
            st["sticky_provider"] = tracker.engine
            st["sticky_model"] = tracker.model
            st["cwd"] = (conv_now or {}).get("workspace") or st.get("cwd") or DEFAULT_WORKSPACE
            st["status"] = "done" if final_status == "done" else final_status
            recent = list(st.get("recent_tools") or [])
            for step in ordered_steps[-6:]:
                if isinstance(step, dict) and step.get("type") == "tool":
                    recent.append(
                        {
                            "tool": str(step.get("tool_name") or "tool"),
                            "ok": step.get("state") != "ERROR",
                            "summary": str(step.get("output") or step.get("parameters") or "")[:180],
                            "ts": utc_now(),
                        }
                    )
            st["recent_tools"] = recent[-16:]
            st["updated_at"] = utc_now()
            _save_session_state(conv_id, st)

    return {
        "ok": final_status in ("done", "success", "gated") and not timed_out.is_set(),
        "status": "timeout" if timed_out.is_set() else final_status,
        "conv_id": conv_id,
        "content": "".join(response_chunks),
        "duration_seconds": final_duration,
        "error": err_text,
        "rea_run_id": rea_run_id,
        "rea_gate_id": rea_gate_id,
    }


def _init_bulletin_dispatcher() -> BulletinDispatcher:
    global BULLETIN_DISPATCHER
    if BULLETIN_DISPATCHER is None:
        BULLETIN_DISPATCHER = BulletinDispatcher(
            store=BULLETIN_STORE,
            get_active_conv_ids=_active_conv_ids,
            get_active_turns_info=_get_active_turns_info,
            run_board_turn=_run_board_item_turn,
            cancel_conv=_cancel_active_turn,
            triage_fn=_board_triage_llm,
            get_busy_interactive_workspaces=_get_busy_interactive_workspaces,
            get_active_rea_runs=REA_ENGINE.active_runs_snapshot,
        )
    return BULLETIN_DISPATCHER


VOICE_PY = Path("/mnt/nvme-fast/venvs/compute/bin/python")
_VOICE_RUNNER = r"""
import base64, json, os, sys
sys.path.insert(0, "/home/mknuteson/AI_OS")
import aios_voice
req = json.load(sys.stdin)
mode = str(req.get("mode") or "")
if mode == "status":
    print(json.dumps(aios_voice.voice_status()))
elif mode == "stt":
    raw_b64 = str(req.get("audio_b64") or "")
    if "," in raw_b64 and raw_b64.startswith("data:"):
        raw_b64 = raw_b64.split(",", 1)[1]
    audio = base64.b64decode(raw_b64)
    print(json.dumps(aios_voice.transcribe_audio(audio, str(req.get("filename") or "mic.webm"))))
elif mode == "tts":
    wav, meta = aios_voice.synthesize_wav(
        str(req.get("text") or ""),
        voice=str(req.get("voice") or aios_voice.DEFAULT_VOICE),
        speed=float(req.get("speed") or 0.96),
    )
    dest = os.environ.get("AIOS_VOICE_OUT") or ""
    if not dest:
        raise SystemExit("AIOS_VOICE_OUT missing")
    with open(dest, "wb") as fh:
        fh.write(wav)
    print(json.dumps({"ok": True, **meta}))
else:
    print(json.dumps({"ok": False, "error": "unknown voice mode"}))
"""


def run_voice(req: dict[str, Any], timeout: float = 70.0) -> tuple[dict[str, Any], bytes]:
    """Run Kokoro/Whisper in the compute venv. Console's own venv does not ship those libs."""
    if not VOICE_PY.is_file():
        raise RuntimeError(f"voice python missing: {VOICE_PY}")
    out_path = ""
    env = os.environ.copy()
    if req.get("mode") == "tts":
        import tempfile
        fd, out_path = tempfile.mkstemp(prefix="agy-voice-", suffix=".wav")
        os.close(fd)
        env["AIOS_VOICE_OUT"] = out_path
    try:
        proc = subprocess.run(
            [str(VOICE_PY), "-c", _VOICE_RUNNER],
            input=json.dumps(req).encode("utf-8"),
            capture_output=True,
            timeout=timeout,
            env=env,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(err[-500:] or f"voice runner exited {proc.returncode}")
        text = proc.stdout.decode("utf-8", errors="replace").strip()
        meta = json.loads(text.splitlines()[-1] if text else "{}")
        wav = Path(out_path).read_bytes() if out_path else b""
        return meta, wav
    finally:
        if out_path:
            try:
                os.unlink(out_path)
            except OSError:
                pass


class ConsoleHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        print(f"[{ts}] {self.address_string()} {fmt % args}", flush=True)

    def _is_authenticated(self) -> bool:
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            candidate = auth[7:].strip()
            if token_is_valid(candidate):
                return True

        cookie_header = self.headers.get("Cookie", "")
        if cookie_header:
            jar = http.cookies.SimpleCookie()
            try:
                jar.load(cookie_header)
                if COOKIE_NAME in jar and hmac.compare_digest(jar[COOKIE_NAME].value, SESSION_SIG):
                    return True
            except Exception:
                pass

        parsed = urllib.parse.urlsplit(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        q_tok = (qs.get("token") or [""])[0]
        if q_tok and token_is_valid(q_tok):
            return True

        return False

    def _send_json(
        self,
        data: Any,
        status: int = HTTPStatus.OK,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(
        self,
        body: bytes,
        content_type: str,
        status: int = HTTPStatus.OK,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 4_000_000))
        return json.loads(raw.decode("utf-8"))

    def _proxy_cockpit_json(self, method: str, target_path: str, payload: dict[str, Any] | None = None, timeout: float = 8.0) -> None:
        """Forward clipboard/tmux-bridge calls to loopback Cockpit (:8100) so PrivateTmp/ReadWritePaths on :8110 never block them."""
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        # Internal caller: present the service token so a cockpit PIN never locks the bridge out.
        _svc = (os.environ.get("AIOS_SERVICE_TOKEN") or "").strip()
        if _svc:
            headers["Authorization"] = f"Bearer {_svc}"
        req = urllib.request.Request(f"{COCKPIT_BASE}{target_path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                self._send_bytes(raw, "application/json; charset=utf-8", status=resp.status)
        except urllib.error.HTTPError as exc:
            raw = exc.read() or json.dumps({"ok": False, "error": f"Cockpit HTTP {exc.code}"}).encode("utf-8")
            self._send_bytes(raw, "application/json; charset=utf-8", status=exc.code)
        except Exception as exc:
            self._send_json({"ok": False, "error": f"Cockpit bridge unreachable: {exc}"}, HTTPStatus.BAD_GATEWAY)

    def _proxy_ttyd(self, method: str) -> None:
        """Reverse-proxy /api/os/pty/* (HTTP + WebSocket Upgrade) to loopback ttyd (127.0.0.1:7681 /ops/console/*)."""
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/api/os/pty":
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", "/api/os/pty/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        suffix = parsed.path[len("/api/os/pty"):]
        if not suffix:
            suffix = "/"
        target_path = "/ops/console" + suffix
        if parsed.query:
            target_path += "?" + parsed.query

        upgrade = (self.headers.get("Upgrade") or "").strip().lower()
        if upgrade == "websocket":
            upstream: socket.socket | None = None
            try:
                upstream = socket.create_connection((TTYD_HOST, TTYD_PORT), timeout=5.0)
                upstream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                lines = [f"{method} {target_path} HTTP/1.1\r\n"]
                for k, v in self.headers.items():
                    if k.lower() == "host":
                        lines.append(f"Host: {TTYD_HOST}:{TTYD_PORT}\r\n")
                    else:
                        lines.append(f"{k}: {v}\r\n")
                lines.append("\r\n")
                upstream.sendall("".join(lines).encode("latin-1"))

                client_sock = self.connection
                client_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.close_connection = True

                socks = [client_sock, upstream]
                while True:
                    rlist, _, xlist = select.select(socks, [], socks, 60.0)
                    if xlist:
                        break
                    if not rlist:
                        continue
                    for s in rlist:
                        other = upstream if s is client_sock else client_sock
                        data = s.recv(65536)
                        if not data:
                            return
                        other.sendall(data)
            except OSError:
                return
            finally:
                if upstream is not None:
                    try:
                        upstream.close()
                    except OSError:
                        pass
            return

        conn = http.client.HTTPConnection(TTYD_HOST, TTYD_PORT, timeout=10.0)
        try:
            fwd_headers = {
                k: v
                for k, v in self.headers.items()
                if k.lower() not in ("host", "connection", "accept-encoding")
            }
            fwd_headers["Host"] = f"{TTYD_HOST}:{TTYD_PORT}"
            body = b""
            cl = int(self.headers.get("Content-Length") or "0")
            if cl > 0:
                body = self.rfile.read(min(cl, 1048576))
            conn.request(method, target_path, body=body if body else None, headers=fwd_headers)
            resp = conn.getresponse()
            payload = resp.read()
            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() in ("transfer-encoding", "connection", "content-length"):
                    continue
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except Exception as exc:
            self._send_json({"ok": False, "error": f"ttyd loopback console unavailable: {exc}"}, HTTPStatus.BAD_GATEWAY)
        finally:
            conn.close()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/" and "token" in qs:
            q_tok = (qs.get("token") or [""])[0]
            if hmac.compare_digest(q_tok, AUTH_TOKEN):
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", "/")
                self.send_header(
                    "Set-Cookie",
                    f"{COOKIE_NAME}={SESSION_SIG}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000",
                )
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

        if path in ("/", "/index.html", "/hwops", "/rea", "/board", "/cloud"):
            self._send_bytes(INDEX_HTML.read_bytes(), "text/html; charset=utf-8")
            return

        if path == "/api/cloud/oauth/google/callback":
            self._handle_cloud_oauth_callback(qs)
            return

        if path == "/api/auth/status":
            self._send_json({"authenticated": self._is_authenticated(), "hostname": socket.gethostname()})
            return

        if path == "/health" and (self.client_address and self.client_address[0] in ("127.0.0.1", "::1")):
            self._send_json({"ok": True, "service": "antigravity-web-console", "port": PORT})
            return

        if not self._is_authenticated():
            self._send_json({"error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
            return

        if path == "/api/voice/status":
            try:
                meta, _wav = run_voice({"mode": "status"}, timeout=20.0)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_GATEWAY)
                return
            self._send_json(meta)
            return

        if path == "/api/health":
            self._send_json(
                {
                    "ok": True,
                    "hostname": socket.gethostname(),
                    "user": CURRENT_USER,
                    "lan_ip": detect_lan_ip(),
                    "port": PORT,
                    "agy_bin": AGY_BIN,
                    "default_workspace": DEFAULT_WORKSPACE,
                    "default_model": DEFAULT_MODEL,
                    "active_conversations": _active_conv_ids(),
                }
            )
            return

        if path == "/api/preferences":
            self._send_json({"path": str(USER_PREFS_PATH), "content": read_user_prefs()})
            return

        if path == "/api/models":
            force = (qs.get("refresh") or ["0"])[0] in ("1", "true")
            engine = (qs.get("engine") or ["agy"])[0]
            if engine == "cursor":
                self._send_json(
                    {
                        "models": fetch_cursor_model_list(force=force),
                        "ready": bool(cursor_api_key()),
                        "default_model": CURSOR_MODEL_DEFAULT,
                    }
                )
                return
            self._send_json({"models": fetch_models(force=force), "ready": True, "default_model": DEFAULT_MODEL})
            return

        if path == "/api/engines":
            self._send_json({"engines": engine_catalog(AGY_BIN)})
            return

        if path == "/api/router/policy":
            router_dir = APP_DIR / "router"
            if str(router_dir) not in sys.path:
                sys.path.insert(0, str(router_dir))
            try:
                import refuse as router_refuse

                models_cfg = router_refuse.load_simple_yaml(router_refuse.MODELS_YAML)
                classes_cfg = router_refuse.load_simple_yaml(router_refuse.CLASSES_YAML)
                demotions = router_refuse.load_demotions()
                recent_refusals = router_refuse.read_recent_refusals(25)
                self._send_json(
                    {
                        "ok": True,
                        "models": models_cfg,
                        "classes": classes_cfg,
                        "demotions": demotions,
                        "recent_refusals": recent_refusals,
                    }
                )
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path == "/api/clipboard":
            self._proxy_cockpit_json("GET", "/api/clipboard")
            return

        if path == "/api/os/pty/capture":
            self._proxy_cockpit_json("GET", "/api/ops/console/capture")
            return

        if path == "/api/os/pty" or path.startswith("/api/os/pty/"):
            self._proxy_ttyd("GET")
            return

        if path == "/api/os/overview":
            self._send_json(get_os_overview())
            return

        if path == "/api/os/services":
            scope = (qs.get("scope") or ["user"])[0]
            if scope not in ("user", "system"):
                scope = "user"
            self._send_json({"scope": scope, "services": list_systemd_services(scope)})
            return

        if path == "/api/os/services/logs":
            scope = (qs.get("scope") or ["user"])[0]
            unit = (qs.get("unit") or [""])[0].strip()
            lines = min(max(int((qs.get("lines") or ["120"])[0]), 10), 500)
            cmd = ["journalctl", "--no-pager", "-n", str(lines)]
            if scope == "user":
                cmd.append("--user")
            if unit == "__errors__":
                cmd += ["-p", "err"]
            elif unit:
                if not UNIT_RE.match(unit):
                    self._send_json({"error": "Invalid unit name"}, HTTPStatus.BAD_REQUEST)
                    return
                cmd += ["-u", unit]
            rc, out, err = run_cmd(cmd, timeout=5.0)
            self._send_json({"unit": unit or "all", "scope": scope, "logs": ANSI_RE.sub("", out or err)})
            return

        if path == "/api/os/processes":
            sort_by = (qs.get("sort") or ["cpu"])[0]
            limit = min(max(int((qs.get("limit") or ["70"])[0]), 10), 200)
            self._send_json({"processes": list_processes(sort_by=sort_by, limit=limit)})
            return

        if path == "/api/os/brain":
            self._send_json(read_aios_brain())
            return

        if path == "/api/hw/telemetry":
            self._send_json(get_hardware_telemetry())
            return

        if path == "/api/hw/chat/history":
            conv_id = self._ensure_hwops_conv()
            msgs = db_fetchall(
                "SELECT * FROM messages WHERE conv_id = ? ORDER BY created_at ASC",
                (conv_id,),
            )
            for msg in msgs:
                try:
                    msg["steps"] = json.loads(msg.pop("steps_json") or "[]")
                except Exception:
                    msg["steps"] = []
                try:
                    msg["thinking"] = json.loads(msg.pop("thinking_json") or "[]")
                except Exception:
                    msg["thinking"] = []
                try:
                    msg["usage"] = json.loads(msg.pop("usage_json") or "{}")
                except Exception:
                    msg["usage"] = {}
            with LIVE_LOCK:
                live_snap = LIVE_TURNS[conv_id].snapshot() if conv_id in LIVE_TURNS else None
            self._send_json({"conv_id": conv_id, "messages": msgs, "is_running": _is_conv_running(conv_id), "live": live_snap})
            return

        if path == "/api/personas":
            self._send_json({"personas": persona.list_public()})
            return

        m_pprev = re.match(r"^/api/personas/([a-zA-Z0-9_-]+)/preview$", path)
        if m_pprev:
            pid = m_pprev.group(1)
            qs = urllib.parse.parse_qs(parsed.query)
            mode = (qs.get("mode") or [""])[0]
            block = persona.render(pid, mode)
            if not block:
                self._send_json({"error": f"Unknown persona: {pid}"}, HTTPStatus.NOT_FOUND)
                return
            self._send_json({"persona": pid, "mode": mode, "chars": len(block), "block": block})
            return

        if path == "/api/conversations":
            rows = db_fetchall(
                """
                SELECT c.*,
                       (SELECT COUNT(*) FROM messages m WHERE m.conv_id = c.id) AS message_count
                FROM conversations c
                WHERE c.id != 'hwops-venice'
                ORDER BY c.pinned DESC, c.updated_at DESC
                """
            )
            self._send_json({"conversations": [enrich_conv(r) for r in rows]})
            return

        m_sess = re.match(r"^/api/conversations/([a-zA-Z0-9_-]+)/session$", path)
        if m_sess:
            conv_id = m_sess.group(1)
            conv = db_fetchone("SELECT id, engine, route, model, workspace, session_state_json FROM conversations WHERE id = ?", (conv_id,))
            if not conv:
                self._send_json({"error": "Conversation not found"}, HTTPStatus.NOT_FOUND)
                return
            self._send_json({"ok": True, "conv_id": conv_id, "session": _load_session_state(conv)})
            return

        m_live = re.match(r"^/api/conversations/([a-zA-Z0-9_-]+)/live$", path)
        if m_live:
            conv_id = m_live.group(1)
            with LIVE_LOCK:
                tracker = LIVE_TURNS.get(conv_id)
                snap = tracker.snapshot() if tracker else None
            self._send_json(
                {
                    "conv_id": conv_id,
                    "is_running": _is_conv_running(conv_id),
                    "live": snap,
                }
            )
            return

        m = re.match(r"^/api/conversations/([a-zA-Z0-9_-]+)$", path)
        if m:
            conv_id = m.group(1)
            conv = db_fetchone("SELECT * FROM conversations WHERE id = ?", (conv_id,))
            if not conv:
                self._send_json({"error": "Conversation not found"}, HTTPStatus.NOT_FOUND)
                return
            msgs = db_fetchall(
                "SELECT * FROM messages WHERE conv_id = ? ORDER BY created_at ASC",
                (conv_id,),
            )
            for msg in msgs:
                try:
                    msg["steps"] = json.loads(msg.pop("steps_json") or "[]")
                except Exception:
                    msg["steps"] = []
                try:
                    msg["thinking"] = json.loads(msg.pop("thinking_json") or "[]")
                except Exception:
                    msg["thinking"] = []
                try:
                    msg["usage"] = json.loads(msg.pop("usage_json") or "{}")
                except Exception:
                    msg["usage"] = {}
            with LIVE_LOCK:
                live_snap = LIVE_TURNS[conv_id].snapshot() if conv_id in LIVE_TURNS else None
            self._send_json({"conversation": enrich_conv(conv), "messages": msgs, "live": live_snap})
            return

        if path == "/api/workspace/list":
            target_str = (qs.get("path") or [DEFAULT_WORKSPACE])[0]
            self._handle_workspace_list(target_str)
            return

        if path == "/api/workspace/file":
            target_str = (qs.get("path") or [""])[0]
            self._handle_workspace_file(target_str)
            return

        if path.startswith("/api/board"):
            if self._handle_board_get(path, qs):
                return

        if path.startswith("/api/cloud"):
            if self._handle_cloud_get(path, qs):
                return

        if path.startswith("/rea/"):
            if self._handle_rea_get(path, qs):
                return

        self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if path == "/api/auth/login":
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return
            tok = str(body.get("token") or "").strip()
            if not tok or not hmac.compare_digest(tok, AUTH_TOKEN):
                self._send_json({"error": "Invalid access token"}, HTTPStatus.UNAUTHORIZED)
                return
            self._send_json(
                {"ok": True},
                extra_headers={
                    "Set-Cookie": f"{COOKIE_NAME}={SESSION_SIG}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000"
                },
            )
            return

        if path == "/api/auth/logout":
            self._send_json(
                {"ok": True},
                extra_headers={
                    "Set-Cookie": f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
                },
            )
            return

        if not self._is_authenticated():
            self._send_json({"error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
            return

        if path == "/api/voice/stt":
            length = int(self.headers.get("Content-Length") or 0)
            if length > 4_000_000:
                self._send_json({"ok": False, "error": "Audio clip too large"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                return
            try:
                body = self._read_json()
                meta, _wav = run_voice(
                    {
                        "mode": "stt",
                        "audio_b64": str(body.get("audio_b64") or ""),
                        "filename": str(body.get("filename") or "mic.webm"),
                    },
                    timeout=70.0,
                )
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_GATEWAY)
                return
            self._send_json(meta)
            return

        if path == "/api/voice/tts":
            try:
                body = self._read_json()
                meta, wav = run_voice(
                    {
                        "mode": "tts",
                        "text": str(body.get("text") or "")[:1200],
                        "voice": str(body.get("voice") or ""),
                        "speed": body.get("speed") or 0.96,
                    },
                    timeout=70.0,
                )
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_GATEWAY)
                return
            if not wav:
                self._send_json({"ok": False, "error": "empty audio"}, HTTPStatus.BAD_GATEWAY)
                return
            self._send_bytes(
                wav,
                "audio/wav",
                extra_headers={
                    "X-Voice-Id": str(meta.get("voice") or ""),
                    "X-Voice-Ms": str(meta.get("elapsed_ms") or ""),
                },
            )
            return

        if path == "/api/clipboard":
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return
            self._proxy_cockpit_json("POST", "/api/clipboard", {"text": str(body.get("text") or "")[:SHARED_CLIP_MAX]})
            return

        if path == "/api/os/pty/paste":
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return
            text = str(body.get("text") or "")[:SHARED_CLIP_MAX]
            if not text:
                self._send_json({"ok": False, "error": "text required"}, HTTPStatus.BAD_REQUEST)
                return
            self._proxy_cockpit_json("POST", "/api/ops/console/paste", {"text": text})
            return

        if path.startswith("/api/os/pty/"):
            self._proxy_ttyd("POST")
            return

        if path == "/api/os/services/action":
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return
            scope = str(body.get("scope") or "user")
            unit = str(body.get("unit") or "").strip()
            action = str(body.get("action") or "").strip()
            if scope not in ("user", "system"):
                self._send_json({"error": "Invalid service scope"}, HTTPStatus.BAD_REQUEST)
                return
            if not UNIT_RE.match(unit):
                self._send_json({"error": "Invalid unit name"}, HTTPStatus.BAD_REQUEST)
                return
            if scope == "system":
                if action not in ("start", "stop", "restart", "reload", "enable", "disable"):
                    self._send_json({"error": "Invalid system service action"}, HTTPStatus.BAD_REQUEST)
                    return
                if not is_aios_ctl_managed_unit(unit):
                    self._send_json(
                        {"error": f"Unit '{unit}' is outside aios-ctl managed allowlist. Run in Terminal: sudo systemctl {action} {unit}"},
                        HTTPStatus.FORBIDDEN,
                    )
                    return
                rc, out, err = run_cmd(["sudo", "-n", AIOS_CTL_BIN, "daemon", action, unit], timeout=15.0)
                if rc != 0:
                    self._send_json({"error": (err or out or f"exit {rc}").strip()}, HTTPStatus.INTERNAL_SERVER_ERROR)
                    return
                self._send_json({"ok": True, "unit": unit, "action": action, "via": "aios-ctl"})
                return
            if action not in ("start", "stop", "restart"):
                self._send_json({"error": "Invalid action"}, HTTPStatus.BAD_REQUEST)
                return
            if unit == "antigravity-web-console.service" and action == "stop":
                self._send_json({"error": "Refusing to stop the Web Console from inside itself"}, HTTPStatus.BAD_REQUEST)
                return
            rc, out, err = run_cmd(["systemctl", "--user", action, unit], timeout=12.0)
            if rc != 0:
                self._send_json({"error": (err or out or f"exit {rc}").strip()}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            self._send_json({"ok": True, "unit": unit, "action": action})
            return

        if path == "/api/os/mission/cluster-bench":
            try:
                body = self._read_json()
            except Exception:
                body = {}
            tok_file = Path("/mnt/nvme-fast/scratch/.aios_bridge_token")
            if not tok_file.is_file():
                self._send_json({"error": "Bridge token not available"}, HTTPStatus.SERVICE_UNAVAILABLE)
                return
            tok = tok_file.read_text(encoding="utf-8").strip()
            samples = min(max(int(body.get("total_samples", 300_000_000)), 10_000_000), 1_000_000_000)
            req = urllib.request.Request(
                "http://127.0.0.1:8105/v1/compute/cluster-bench",
                data=json.dumps({"total_samples": samples}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    self._send_json(json.loads(resp.read().decode("utf-8")))
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_GATEWAY)
            return

        if path == "/api/os/mission/vm-action":
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return
            name = str(body.get("name") or "").strip()
            action = str(body.get("action") or "").strip()
            if not re.match(r"^[a-z0-9][a-z0-9_-]{0,31}$", name) or action not in ("start", "stop", "snap"):
                self._send_json({"error": "Invalid VM name or action"}, HTTPStatus.BAD_REQUEST)
                return
            cmd = ["python3", "/home/mknuteson/AI_OS/aios_lab.py", action, name]
            if action == "snap":
                snap_name = str(body.get("snap_name") or f"ui_{int(time.time())}").strip()
                if not re.match(r"^[a-z0-9][a-z0-9_-]{0,31}$", snap_name):
                    self._send_json({"error": "Invalid snapshot name"}, HTTPStatus.BAD_REQUEST)
                    return
                cmd.append(snap_name)
            rc, out, err = run_cmd(cmd, timeout=20.0)
            if rc != 0:
                self._send_json({"error": (err or out or f"exit {rc}").strip()}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            self._send_json({"ok": True, "output": out.strip()})
            return

        if path == "/api/os/mission/rag-search":
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return
            query = str(body.get("query") or "").strip()
            if not query or len(query) > 400:
                self._send_json({"error": "Query must be 1..400 chars"}, HTTPStatus.BAD_REQUEST)
                return
            rc, out, err = run_cmd(["/home/mknuteson/AI_OS/aios_rag.py", "search", query, "--top", "5"], timeout=30.0)
            if rc != 0:
                self._send_json({"error": (err or out or f"exit {rc}").strip()}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            try:
                self._send_json({"ok": True, "results": json.loads(out)})
            except Exception:
                self._send_json({"error": "Malformed RAG output"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path == "/api/os/mission/research-ingest":
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return
            mode = str(body.get("mode") or "ingest").strip()
            topic = str(body.get("topic") or "").strip()[:160]
            route = str(body.get("route") or "local").strip()
            if route not in ("local", "auto", "grok-fast", "venice"):
                route = "local"
            if mode == "capture":
                cmd = ["python3", "/home/mknuteson/AI_OS/aios_research.py", "capture-current", "--route", route]
                if topic:
                    cmd += ["--topic", topic]
            else:
                raw_urls = body.get("urls") or []
                if isinstance(raw_urls, str):
                    raw_urls = [u.strip() for u in re.split(r"[\s,]+", raw_urls) if u.strip()]
                urls = [str(u).strip() for u in raw_urls if str(u).strip().startswith(("http://", "https://"))][:5]
                if not urls:
                    self._send_json({"error": "Provide 1..5 valid http(s) URLs"}, HTTPStatus.BAD_REQUEST)
                    return
                cmd = ["python3", "/home/mknuteson/AI_OS/aios_research.py", "ingest", *urls, "--route", route]
                if topic:
                    cmd += ["--topic", topic]
            rc, out, err = run_cmd(cmd, timeout=180.0)
            try:
                parsed_out = json.loads(out)
                self._send_json(parsed_out, HTTPStatus.OK if parsed_out.get("ok") or parsed_out.get("status") == "human_action_required" else HTTPStatus.BAD_GATEWAY)
            except Exception:
                self._send_json({"ok": False, "error": (err or out or f"exit {rc}").strip()}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path == "/api/os/mission/briefing-run":
            try:
                body = self._read_json()
            except Exception:
                body = {}
            route = str(body.get("route") or "grok-fast").strip()
            if route not in ("grok-fast", "local", "auto", "venice"):
                route = "grok-fast"
            rc, out, err = run_cmd(["python3", "/home/mknuteson/AI_OS/aios_briefing.py", "run", "--route", route], timeout=240.0)
            try:
                self._send_json(json.loads(out), HTTPStatus.OK if rc == 0 else HTTPStatus.BAD_GATEWAY)
            except Exception:
                self._send_json({"ok": False, "error": (err or out or f"exit {rc}").strip()}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path == "/api/os/processes/kill":
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return
            pid = int(body.get("pid") or 0)
            sig_name = str(body.get("signal") or "TERM").upper()
            if pid <= 1 or pid == SELF_PID:
                self._send_json({"error": "Refusing to signal protected PID"}, HTTPStatus.BAD_REQUEST)
                return
            sig = signal.SIGKILL if sig_name == "KILL" else signal.SIGTERM
            try:
                os.kill(pid, sig)
                self._send_json({"ok": True, "pid": pid, "signal": sig_name})
            except PermissionError:
                self._send_json({"error": "Permission denied (process not owned by current user)"}, HTTPStatus.FORBIDDEN)
            except ProcessLookupError:
                self._send_json({"error": "Process already exited"}, HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path == "/api/os/terminal/exec":
            self._handle_terminal_stream()
            return

        if path == "/api/os/terminal/cancel":
            try:
                body = self._read_json()
            except Exception:
                body = {}
            run_id = str(body.get("run_id") or "")
            killed = False
            with TERM_LOCK:
                proc = TERM_PROCS.get(run_id)
                if proc and proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                        killed = True
                    except Exception:
                        try:
                            proc.terminate()
                            killed = True
                        except Exception:
                            pass
            self._send_json({"ok": True, "cancelled": killed})
            return

        if path == "/api/hw/aios-ctl":
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return
            raw_args = body.get("args")
            if isinstance(raw_args, str):
                args = raw_args.split()
            elif isinstance(raw_args, list):
                args = [str(x) for x in raw_args if str(x).strip()]
            else:
                args = []
            if not args:
                self._send_json({"error": "args is required"}, HTTPStatus.BAD_REQUEST)
                return
            res = run_aios_ctl(args)
            self._send_json(res, HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/hw/sudo":
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return
            command = str(body.get("command") or "").strip()
            if not command:
                self._send_json({"error": "command is required"}, HTTPStatus.BAD_REQUEST)
                return
            res = run_sudo_command(command)
            self._send_json(res, HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/hw/chat":
            self._handle_hw_venice_chat()
            return

        if path == "/api/hw/chat/cancel":
            killed = _cancel_active_turn("hwops-venice")
            self._send_json({"ok": True, "cancelled": killed})
            return

        if path == "/api/hw/chat/reset":
            _cancel_active_turn("hwops-venice")
            db_execute("DELETE FROM messages WHERE conv_id = ?", ("hwops-venice",))
            self._send_json({"ok": True})
            return

        if path == "/api/preferences":
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return
            content = body.get("content")
            if not isinstance(content, str) or len(content) > 16384:
                self._send_json({"error": "content must be a string <= 16 KiB"}, HTTPStatus.BAD_REQUEST)
                return
            try:
                USER_PREFS_PATH.write_text(content, encoding="utf-8")
                self._send_json({"ok": True, "path": str(USER_PREFS_PATH), "size": USER_PREFS_PATH.stat().st_size})
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path == "/api/workspace/save":
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return
            target_str = str(body.get("path") or "").strip()
            content = body.get("content")
            if not target_str or not isinstance(content, str):
                self._send_json({"error": "path and content are required"}, HTTPStatus.BAD_REQUEST)
                return
            try:
                target = Path(target_str).expanduser().resolve()
                target.write_text(content, encoding="utf-8")
                self._send_json({"ok": True, "path": str(target), "size": target.stat().st_size})
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.FORBIDDEN)
            return

        if path == "/api/personas/forge":
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return
            self._handle_persona_forge(body)
            return

        if path == "/api/conversations":
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return
            conv_id = uuid.uuid4().hex[:12]
            now = utc_now()
            title = str(body.get("title") or "New Conversation").strip()[:120] or "New Conversation"
            workspace = str(body.get("workspace") or DEFAULT_WORKSPACE).strip() or DEFAULT_WORKSPACE
            if not Path(workspace).is_dir():
                workspace = DEFAULT_WORKSPACE
            model = str(body.get("model") or DEFAULT_MODEL).strip() or DEFAULT_MODEL
            mode = str(body.get("mode") or "default").strip()
            if mode not in ("default", "accept-edits", "auto", "plan"):
                mode = "default"
            effort = str(body.get("effort") or "default").strip()
            if effort not in ("default", "low", "medium", "high", "xhigh", "max"):
                effort = "default"
            skip_perm = 1 if body.get("skip_permissions") else 0
            engine, route = normalize_engine(str(body.get("engine") or "cursor"), str(body.get("route") or ""))
            if engine == "cursor":
                model = str(body.get("model") or CURSOR_MODEL_DEFAULT).strip() or CURSOR_MODEL_DEFAULT
            elif engine == "router":
                model = route

            db_execute(
                """
                INSERT INTO conversations
                    (id, agy_conversation_id, title, workspace, model, mode, effort, skip_permissions, pinned, created_at, updated_at, engine, route)
                VALUES (?, NULL, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                """,
                (conv_id, title, workspace, model, mode, effort, skip_perm, now, now, engine, route),
            )
            conv = db_fetchone("SELECT * FROM conversations WHERE id = ?", (conv_id,))
            assert conv is not None
            conv["message_count"] = 0
            self._send_json({"conversation": enrich_conv(conv)}, HTTPStatus.CREATED)
            return

        m_chat = re.match(r"^/api/conversations/([a-zA-Z0-9_-]+)/chat$", path)
        if m_chat:
            self._handle_chat_stream(m_chat.group(1))
            return

        m_cancel = re.match(r"^/api/conversations/([a-zA-Z0-9_-]+)/cancel$", path)
        if m_cancel:
            conv_id = m_cancel.group(1)
            killed = _cancel_active_turn(conv_id)
            self._send_json({"ok": True, "cancelled": killed})
            return

        m_sess_reset = re.match(r"^/api/conversations/([a-zA-Z0-9_-]+)/session/reset$", path)
        if m_sess_reset:
            conv_id = m_sess_reset.group(1)
            ROUTER_SESSIONS.pop(conv_id, None)
            _save_session_state(conv_id, {})
            self._send_json({"ok": True, "conv_id": conv_id, "session": {}})
            return

        if path == "/api/router/demotions/clear":
            router_dir = APP_DIR / "router"
            if str(router_dir) not in sys.path:
                sys.path.insert(0, str(router_dir))
            try:
                import refuse as router_refuse

                self._send_json(router_refuse.clear_demotions())
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path == "/api/engines/test":
            try:
                body = self._read_json()
            except Exception:
                body = {}
            targets = body.get("targets") if isinstance(body.get("targets"), list) else None
            include_agents = bool(body.get("include_agents", True))
            res = run_engine_audit(
                AGY_BIN,
                DEFAULT_WORKSPACE,
                targets=targets,
                include_agents=include_agents,
            )
            self._send_json(res)
            return

        if path.startswith("/api/board"):
            if self._handle_board_post(path):
                return

        if path.startswith("/api/cloud"):
            qs = urllib.parse.parse_qs(parsed.query)
            if self._handle_cloud_post(path, qs):
                return

        if path.startswith("/rea/"):
            if self._handle_rea_post(path):
                return

        self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    def do_PATCH(self) -> None:
        if not self._is_authenticated():
            self._send_json({"error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
            return
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path.startswith("/api/board"):
            if self._handle_board_patch(parsed.path):
                return
        m = re.match(r"^/api/conversations/([a-zA-Z0-9_-]+)$", parsed.path)
        if not m:
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            return
        conv_id = m.group(1)
        conv = db_fetchone("SELECT * FROM conversations WHERE id = ?", (conv_id,))
        if not conv:
            self._send_json({"error": "Conversation not found"}, HTTPStatus.NOT_FOUND)
            return
        try:
            body = self._read_json()
        except Exception:
            self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
            return

        updates: list[str] = []
        values: list[Any] = []
        if "title" in body:
            updates.append("title = ?")
            values.append(str(body["title"]).strip()[:120] or "Untitled")
        if "workspace" in body:
            ws = str(body["workspace"]).strip()
            if ws and Path(ws).is_dir():
                updates.append("workspace = ?")
                values.append(ws)
            else:
                self._send_json({"error": f"Workspace directory does not exist: {ws}"}, HTTPStatus.BAD_REQUEST)
                return
        if "model" in body:
            updates.append("model = ?")
            values.append(str(body["model"]).strip())
        if "mode" in body and body["mode"] in ("default", "accept-edits", "auto", "plan"):
            updates.append("mode = ?")
            values.append(str(body["mode"]))
        if "effort" in body and body["effort"] in ("default", "low", "medium", "high", "xhigh", "max"):
            updates.append("effort = ?")
            values.append(str(body["effort"]))
        if "skip_permissions" in body:
            updates.append("skip_permissions = ?")
            values.append(1 if body["skip_permissions"] else 0)
        if "pinned" in body:
            updates.append("pinned = ?")
            values.append(1 if body["pinned"] else 0)
        if "persona" in body:
            pid = str(body["persona"] or "").strip()
            if pid and not persona.get(pid):
                self._send_json({"error": f"Unknown persona: {pid}"}, HTTPStatus.BAD_REQUEST)
                return
            updates.append("persona = ?")
            values.append(pid)
            if not pid:
                updates.append("persona_mode = ?")
                values.append("")
        if "persona_mode" in body:
            updates.append("persona_mode = ?")
            values.append(str(body["persona_mode"] or "").strip())
        if "engine" in body or "route" in body:
            engine, route = normalize_engine(
                str(body.get("engine") if "engine" in body else conv.get("engine") or "agy"),
                str(body.get("route") if "route" in body else conv.get("route") or ""),
            )
            updates.append("engine = ?")
            values.append(engine)
            updates.append("route = ?")
            values.append(route)

        if updates:
            updates.append("updated_at = ?")
            values.append(utc_now())
            values.append(conv_id)
            db_execute(f"UPDATE conversations SET {', '.join(updates)} WHERE id = ?", tuple(values))

        updated = db_fetchone("SELECT * FROM conversations WHERE id = ?", (conv_id,))
        assert updated is not None
        self._send_json({"conversation": enrich_conv(updated)})

    def do_DELETE(self) -> None:
        if not self._is_authenticated():
            self._send_json({"error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
            return
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path.startswith("/api/board"):
            if self._handle_board_delete(parsed.path):
                return
        if parsed.path.startswith("/api/cloud"):
            if self._handle_cloud_delete(parsed.path, urllib.parse.parse_qs(parsed.query)):
                return
        m = re.match(r"^/api/conversations/([a-zA-Z0-9_-]+)$", parsed.path)
        if not m:
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            return
        conv_id = m.group(1)
        _cancel_active_turn(conv_id)
        db_execute("DELETE FROM conversations WHERE id = ?", (conv_id,))
        self._send_json({"ok": True})

    def _handle_workspace_list(self, target_str: str) -> None:
        try:
            target = Path(target_str).expanduser().resolve()
            if not target.exists() or not target.is_dir():
                self._send_json({"error": f"Not a directory: {target_str}"}, HTTPStatus.BAD_REQUEST)
                return
            entries: list[dict[str, Any]] = []
            for item in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
                try:
                    st = item.stat()
                    entries.append(
                        {
                            "name": item.name,
                            "path": str(item),
                            "is_dir": item.is_dir(),
                            "size": st.st_size,
                            "mtime": int(st.st_mtime),
                            "writable": os.access(item, os.W_OK),
                        }
                    )
                except OSError:
                    continue
            self._send_json(
                {
                    "path": str(target),
                    "parent": str(target.parent) if target.parent != target else None,
                    "writable": os.access(target, os.W_OK),
                    "entries": entries[:500],
                }
            )
        except Exception as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _handle_workspace_file(self, target_str: str) -> None:
        try:
            target = Path(target_str).expanduser().resolve()
            if not target.exists() or not target.is_file():
                self._send_json({"error": f"File not found: {target_str}"}, HTTPStatus.NOT_FOUND)
                return
            max_bytes = 256 * 1024
            raw = target.read_bytes()[:max_bytes]
            truncated = target.stat().st_size > max_bytes
            try:
                text = raw.decode("utf-8")
                is_binary = False
            except UnicodeDecodeError:
                text = ""
                is_binary = True
            mime, _ = mimetypes.guess_type(str(target))
            self._send_json(
                {
                    "path": str(target),
                    "name": target.name,
                    "size": target.stat().st_size,
                    "mime": mime or "text/plain",
                    "truncated": truncated,
                    "is_binary": is_binary,
                    "writable": os.access(target, os.W_OK),
                    "content": text,
                }
            )
        except Exception as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _handle_terminal_stream(self) -> None:
        try:
            body = self._read_json()
        except Exception:
            self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
            return

        command = str(body.get("command") or "").strip()
        cwd = str(body.get("cwd") or DEFAULT_WORKSPACE).strip() or DEFAULT_WORKSPACE
        if not Path(cwd).is_dir():
            cwd = str(Path.home())
        if not command:
            self._send_json({"error": "Empty command"}, HTTPStatus.BAD_REQUEST)
            return

        run_id = uuid.uuid4().hex[:10]
        marker = f"__AGY_CWD_{run_id}__"
        wrapped = f"{command}\n__rc=$?\nprintf '\\n{marker}%s\\n' \"$PWD\"\nexit $__rc"

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        def emit(event_name: str, payload: dict[str, Any]) -> bool:
            try:
                self.wfile.write(format_sse(event_name, payload))
                self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionResetError, OSError):
                return False

        emit("started", {"run_id": run_id, "cwd": cwd, "command": command})
        proc: subprocess.Popen[str] | None = None
        new_cwd = cwd
        t0 = time.monotonic()

        try:
            env = os.environ.copy()
            env["TERM"] = "dumb"
            env["NO_COLOR"] = "1"
            proc = subprocess.Popen(
                ["/bin/bash", "-lc", wrapped],
                cwd=cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                start_new_session=True,
                env=env,
            )
            with TERM_LOCK:
                TERM_PROCS[run_id] = proc

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                clean = ANSI_RE.sub("", raw_line)
                if marker in clean:
                    idx = clean.index(marker)
                    before = clean[:idx]
                    if before:
                        emit("out", {"text": before})
                    new_cwd = clean[idx + len(marker) :].strip() or new_cwd
                else:
                    if not emit("out", {"text": clean}):
                        break
            proc.wait()
            rc = proc.returncode
        except Exception as exc:
            emit("out", {"text": f"\n[Error: {exc}]\n"})
            rc = 1
        finally:
            with TERM_LOCK:
                TERM_PROCS.pop(run_id, None)
            emit("done", {"run_id": run_id, "returncode": rc, "cwd": new_cwd, "duration_seconds": round(time.monotonic() - t0, 2)})

    def _ensure_hwops_conv(self) -> str:
        conv_id = "hwops-venice"
        existing = db_fetchone("SELECT id FROM conversations WHERE id = ?", (conv_id,))
        if not existing:
            now = utc_now()
            db_execute(
                """
                INSERT INTO conversations
                    (id, agy_conversation_id, title, workspace, model, mode, effort, skip_permissions, pinned, created_at, updated_at, engine, route, last_engine)
                VALUES (?, NULL, 'OS & Hardware Control (Venice)', ?, ?, 'default', 'default', 0, 0, ?, ?, 'router', 'venice', 'router')
                """,
                (conv_id, DEFAULT_WORKSPACE, VENICE_OPS_MODEL_DEFAULT, now, now),
            )
        return conv_id

    def _handle_hw_venice_chat(self) -> None:
        conv_id = self._ensure_hwops_conv()
        try:
            body = self._read_json()
        except Exception:
            self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
            return

        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            self._send_json({"error": "Prompt cannot be empty"}, HTTPStatus.BAD_REQUEST)
            return

        if _is_conv_running(conv_id):
            self._send_json({"error": "Venice OS & Hardware operator is already running a turn"}, HTTPStatus.CONFLICT)
            return

        model = str(body.get("model") or VENICE_OPS_MODEL_DEFAULT).strip() or VENICE_OPS_MODEL_DEFAULT
        sudo_enabled = bool(body.get("sudo_enabled", True))
        now = utc_now()
        user_msg_id = uuid.uuid4().hex[:12]
        assistant_msg_id = uuid.uuid4().hex[:12]

        db_execute(
            "UPDATE conversations SET model = ?, updated_at = ? WHERE id = ?",
            (model, now, conv_id),
        )
        db_execute(
            """
            INSERT INTO messages (id, conv_id, role, content, steps_json, usage_json, duration_seconds, status, model, created_at)
            VALUES (?, ?, 'user', ?, '[]', '{}', NULL, 'done', ?, ?)
            """,
            (user_msg_id, conv_id, prompt, model, now),
        )
        db_execute(
            """
            INSERT INTO messages (id, conv_id, role, content, steps_json, usage_json, duration_seconds, status, model, created_at)
            VALUES (?, ?, 'assistant', '', '[]', '{}', NULL, 'running', ?, ?)
            """,
            (assistant_msg_id, conv_id, model, utc_now()),
        )

        # Build Venice OS & Hardware operator messages with live shared context
        shared = build_shared_context(conv_id, include_handoff=False)
        sudo_note = (
            "Sudo abilities are ENABLED: you may call `run_aios_ctl` for transactional Snapper-protected root operations "
            "(daemon, scx, btrfs-maint, sysctl-tune, ufw-lan, pkg-install/upgrade, snapshot, doctor, audit, rollback) "
            "or `run_sudo` for privileged commands."
            if sudo_enabled
            else "Sudo abilities are currently toggled OFF (read-only mode). Use read-only inspection tools only and advise if root action is needed."
        )
        sys_prompt = (
            "You are the dedicated **Venice OS & Hardware Control Operator** running directly on the user's "
            "CachyOS Linux Dell Precision 7910 workstation (`cachyos`, dual Xeon 64T/2 NUMA nodes, 251 GiB RAM, "
            "Btrfs + Snapper + Limine, NVIDIA GPU, sched-ext, AI_OS stack).\n"
            f"{sudo_note}\n"
            "Always inspect real live telemetry/output via tools instead of guessing. Be direct, concrete, and verify changes after running them."
        )
        if shared:
            sys_prompt = f"{sys_prompt}\n\n{shared}"

        rows = db_fetchall(
            "SELECT role, content, status FROM messages WHERE conv_id = ? ORDER BY created_at ASC",
            (conv_id,),
        )
        messages: list[dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
        for row in rows[-20:]:
            if row["role"] not in ("user", "assistant"):
                continue
            if row["role"] == "assistant" and row.get("status") == "running":
                continue
            content = str(row.get("content") or "").strip()
            if content:
                messages.append({"role": row["role"], "content": content[:12000]})

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        def emit(event_name: str, payload: dict[str, Any]) -> bool:
            try:
                self.wfile.write(format_sse(event_name, payload))
                self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionResetError, OSError):
                return False

        tracker = LiveTurnTracker(conv_id, "venice-hw", model, emit)
        tracker.assistant_msg_id = assistant_msg_id
        tracker.start_heartbeat()
        tracker.emit(
            "started",
            {
                "conv_id": conv_id,
                "user_message_id": user_msg_id,
                "assistant_message_id": assistant_msg_id,
                "model": model,
                "sudo_enabled": sudo_enabled,
            },
        )
        tracker.set_phase("thinking", f"Venice {model} inspecting request…")

        response_chunks: list[str] = []
        final_usage: dict[str, Any] = {}
        final_duration: float | None = None
        final_status = "done"
        active: dict[str, Any] = {"cancel": threading.Event()}
        with ACTIVE_LOCK:
            ACTIVE_ROUTER[conv_id] = active
        try:
            for ev, payload in stream_venice_hw_agent(
                messages=messages,
                model=model,
                sudo_enabled=sudo_enabled,
                active=active,
            ):
                if ev == "thinking":
                    tracker.add_thinking(
                        payload.get("text") or "",
                        source=str(payload.get("source") or model),
                        mode=str(payload.get("mode") or "delta"),
                    )
                elif ev == "phase":
                    tracker.set_phase(str(payload.get("phase") or "thinking"), str(payload.get("detail") or ""))
                elif ev == "delta":
                    txt = payload.get("text") or ""
                    response_chunks.append(txt)
                    tracker.record_delta(txt)
                elif ev == "tool":
                    tracker.record_tool(payload)
                elif ev == "usage":
                    final_usage = payload.get("usage") or final_usage
                    tracker.emit("usage", {"usage": final_usage, "duration_seconds": payload.get("duration")})
                elif ev == "error":
                    final_status = "error"
                    message = str(payload.get("message") or "error")
                    if not "".join(response_chunks).strip():
                        response_chunks.append(f"**Error:**\n```\n{message}\n```")
                    tracker.emit("error", {"message": message})
                elif ev == "result":
                    final_status = str(payload.get("status") or final_status)
                    if payload.get("duration") is not None:
                        final_duration = payload.get("duration")
                    if payload.get("usage"):
                        final_usage = payload["usage"]
                    final_text = str(payload.get("text") or "")
                    if final_text.strip():
                        response_chunks = [final_text]
        except Exception as exc:
            final_status = "error"
            response_chunks.append(f"\n**Server Error:** `{exc}`")
            tracker.emit("error", {"message": str(exc)})
        finally:
            with ACTIVE_LOCK:
                ACTIVE_ROUTER.pop(conv_id, None)
            self._finish_stream(
                tracker,
                conv_id,
                assistant_msg_id,
                response_chunks,
                final_usage,
                final_duration,
                final_status,
                None,
            )

    def _router_messages(self, conv_id: str) -> list[dict[str, str]]:
        rows = db_fetchall(
            "SELECT role, content, status FROM messages WHERE conv_id = ? ORDER BY created_at ASC",
            (conv_id,),
        )
        shared = build_shared_context(conv_id, include_handoff=False)
        sys_prompt = "You are answering inside the AI_OS control console on this workstation. Be direct and concrete."
        if shared:
            sys_prompt = f"{sys_prompt}\n\n{shared}"
        messages = [{"role": "system", "content": sys_prompt}]
        for row in rows[-24:]:
            if row["role"] not in ("user", "assistant"):
                continue
            if row["role"] == "assistant" and row.get("status") in ("running", "error"):
                continue
            content = str(row.get("content") or "").strip()
            if not content:
                continue
            if row["role"] == "assistant" and content.startswith("**Server Error:**"):
                continue
            messages.append({"role": row["role"], "content": content[:12000]})
        return messages

    def _finish_stream(
        self,
        tracker: LiveTurnTracker,
        conv_id: str,
        assistant_msg_id: str,
        response_chunks: list[str],
        final_usage: dict[str, Any],
        final_duration: float | None,
        final_status: str,
        external_id: str | None = None,
        agy_conv_id: str | None = None,
    ) -> None:
        tracker.close()
        if final_duration is None:
            final_duration = round(time.monotonic() - tracker.t0, 3)
        final_text = "".join(response_chunks)
        ordered_steps = [tracker.steps_by_index[k] for k in sorted(tracker.steps_by_index)]
        thinking_list = list(tracker.thinking_entries)
        db_execute(
            """
            UPDATE messages
            SET content = ?, steps_json = ?, thinking_json = ?, usage_json = ?, duration_seconds = ?, status = ?
            WHERE id = ?
            """,
            (
                final_text,
                json.dumps(ordered_steps, ensure_ascii=False),
                json.dumps(thinking_list, ensure_ascii=False),
                json.dumps(final_usage, ensure_ascii=False),
                final_duration,
                final_status,
                assistant_msg_id,
            ),
        )
        db_execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (utc_now(), conv_id))
        # Keep shared persistent session ledger synced for agy & cursor turns too
        if tracker.engine in ("agy", "cursor"):
            conv_now = db_fetchone("SELECT workspace, session_state_json FROM conversations WHERE id = ?", (conv_id,))
            st = _load_session_state(conv_now)
            st.setdefault("session_id", uuid.uuid4().hex[:12])
            st["turn_count"] = int(st.get("turn_count") or 0) + 1
            st["sticky_provider"] = tracker.engine
            st["sticky_model"] = tracker.model
            st["cwd"] = (conv_now or {}).get("workspace") or st.get("cwd") or DEFAULT_WORKSPACE
            st["status"] = "done" if final_status == "done" else final_status
            recent = list(st.get("recent_tools") or [])
            for step in ordered_steps[-6:]:
                if isinstance(step, dict) and step.get("type") == "tool":
                    recent.append(
                        {
                            "tool": str(step.get("tool_name") or "tool"),
                            "ok": step.get("state") != "ERROR",
                            "summary": str(step.get("output") or step.get("parameters") or "")[:180],
                            "ts": utc_now(),
                        }
                    )
            st["recent_tools"] = recent[-16:]
            st["updated_at"] = utc_now()
            _save_session_state(conv_id, st)
        done_payload: dict[str, Any] = {
            "assistant_message_id": assistant_msg_id,
            "status": final_status,
            "duration_seconds": final_duration,
            "usage": final_usage,
            "steps": ordered_steps,
            "thinking": thinking_list,
            "content": final_text,
        }
        if external_id is not None:
            done_payload["cursor_agent_id"] = external_id
        if agy_conv_id is not None:
            done_payload["agy_conversation_id"] = agy_conv_id
        tracker.emit("done", done_payload)
        if BULLETIN_DISPATCHER is not None and not BULLETIN_DISPATCHER.is_board_conv(conv_id):
            BULLETIN_DISPATCHER.notify_interactive_finished()

    def _run_integrated_turn(
        self,
        *,
        engine: str,
        route: str,
        tracker: LiveTurnTracker,
        conv: dict[str, Any],
        conv_id: str,
        prompt: str,
        model: str,
        mode: str,
        workspace: str,
        assistant_msg_id: str,
    ) -> None:
        response_chunks: list[str] = []
        final_usage: dict[str, Any] = {}
        final_duration: float | None = None
        final_status = "done"
        external_id = conv.get("cursor_agent_id")
        active: dict[str, Any] = {"cancel": threading.Event()}
        tracker.set_phase("thinking", f"Waiting on {engine} ({model})…")
        if engine == "cursor":
            with ACTIVE_LOCK:
                ACTIVE_CURSOR[conv_id] = active
        else:
            with ACTIVE_LOCK:
                ACTIVE_ROUTER[conv_id] = active
        try:
            iterator = (
                stream_cursor(
                    prompt=prompt,
                    model=model,
                    workspace=workspace,
                    mode=mode,
                    conv_id=conv_id,
                    agent_id=conv.get("cursor_agent_id"),
                    active=active,
                )
                if engine == "cursor"
                else stream_router(
                    self._router_messages(conv_id),
                    route,
                    active=active,
                    agentic=True,
                    workspace=workspace,
                    mode=mode,
                    conv_id=conv_id,
                    session_state=_load_session_state(conv),
                )
            )
            for ev, payload in iterator:
                if ev == "session":
                    _save_session_state(conv_id, payload)
                    tracker.emit("session", payload)
                elif ev == "agent":
                    external_id = payload.get("cursor_agent_id") or external_id
                    if external_id:
                        db_execute(
                            "UPDATE conversations SET cursor_agent_id = ?, updated_at = ? WHERE id = ?",
                            (external_id, utc_now(), conv_id),
                        )
                    tracker.emit("init", {"cursor_agent_id": external_id})
                elif ev == "thinking":
                    tracker.add_thinking(
                        payload.get("text") or "",
                        source=str(payload.get("source") or engine),
                        mode=str(payload.get("mode") or "delta"),
                        duration_ms=payload.get("duration_ms"),
                    )
                elif ev == "phase":
                    tracker.set_phase(str(payload.get("phase") or "thinking"), str(payload.get("detail") or ""))
                elif ev == "waiting":
                    tracker.record_waiting(
                        str(payload.get("reason") or "waiting"),
                        str(payload.get("detail") or "Waiting for user input"),
                        extra=payload,
                    )
                elif ev == "delta":
                    txt = payload.get("text") or ""
                    response_chunks.append(txt)
                    tracker.record_delta(txt)
                elif ev == "tool":
                    tracker.record_tool(payload)
                elif ev == "usage":
                    final_usage = payload.get("usage") or final_usage
                    tracker.emit("usage", {"usage": final_usage, "duration_seconds": payload.get("duration")})
                elif ev == "error":
                    final_status = "error"
                    message = str(payload.get("message") or "error")
                    if not "".join(response_chunks).strip():
                        response_chunks.append(f"**Error:**\n```\n{message}\n```")
                    tracker.emit("error", {"message": message})
                elif ev == "result":
                    final_status = str(payload.get("status") or final_status)
                    if payload.get("duration") is not None:
                        final_duration = payload.get("duration")
                    if payload.get("usage"):
                        final_usage = payload["usage"]
                    final_text = str(payload.get("text") or "")
                    if final_text.strip():
                        response_chunks = [final_text]
        except Exception as exc:
            final_status = "error"
            response_chunks.append(f"\n**Server Error:** `{exc}`")
            tracker.emit("error", {"message": str(exc)})
        finally:
            if engine == "cursor":
                with ACTIVE_LOCK:
                    ACTIVE_CURSOR.pop(conv_id, None)
            else:
                with ACTIVE_LOCK:
                    ACTIVE_ROUTER.pop(conv_id, None)
            self._finish_stream(
                tracker,
                conv_id,
                assistant_msg_id,
                response_chunks,
                final_usage,
                final_duration,
                final_status,
                external_id=external_id if engine == "cursor" else None,
            )

    def _handle_chat_stream(self, conv_id: str) -> None:
        conv = db_fetchone("SELECT * FROM conversations WHERE id = ?", (conv_id,))
        if not conv:
            self._send_json({"error": "Conversation not found"}, HTTPStatus.NOT_FOUND)
            return

        try:
            body = self._read_json()
        except Exception:
            self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
            return

        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            self._send_json({"error": "Prompt cannot be empty"}, HTTPStatus.BAD_REQUEST)
            return

        if _is_conv_running(conv_id):
            self._send_json(
                {"error": "This conversation already has an active turn running"},
                HTTPStatus.CONFLICT,
            )
            return

        prev_engine = str(conv.get("last_engine") or "")
        engine, route = normalize_engine(
            str(body.get("engine") or conv.get("engine") or "agy"),
            str(body.get("route") or conv.get("route") or ""),
        )
        switched_engine = bool(prev_engine and prev_engine != engine)
        model = str(body.get("model") or conv["model"]).strip() or conv["model"]
        if engine == "cursor":
            known_list = CURSOR_MODELS_CACHE["models"] or fetch_cursor_model_list()
            known = {item["id"] for item in known_list}
            if not model or (known and model not in known):
                model = CURSOR_MODEL_DEFAULT
        if engine == "router":
            model = route
        mode = str(body.get("mode") or conv["mode"]).strip()
        if mode not in ("default", "accept-edits", "auto", "plan"):
            mode = conv["mode"]
        effort = str(body.get("effort") or conv["effort"]).strip()
        if effort not in ("default", "low", "medium", "high", "xhigh", "max"):
            effort = conv["effort"]
        skip_perm = bool(body.get("skip_permissions")) if "skip_permissions" in body else bool(conv["skip_permissions"])
        workspace = str(body.get("workspace") or conv["workspace"]).strip() or DEFAULT_WORKSPACE
        if not Path(workspace).is_dir():
            workspace = DEFAULT_WORKSPACE

        title = conv["title"]
        if title == "New Conversation":
            first_line = prompt.splitlines()[0].strip()
            title = (first_line[:60] + ("…" if len(first_line) > 60 else "")) or "Conversation"

        now = utc_now()
        user_msg_id = uuid.uuid4().hex[:12]
        assistant_msg_id = uuid.uuid4().hex[:12]

        db_execute(
            """
            UPDATE conversations
            SET title = ?, workspace = ?, model = ?, mode = ?, effort = ?, skip_permissions = ?, engine = ?, route = ?, last_engine = ?, updated_at = ?
            WHERE id = ?
            """,
            (title, workspace, model, mode, effort, 1 if skip_perm else 0, engine, route, engine, now, conv_id),
        )
        db_execute(
            """
            INSERT INTO messages (id, conv_id, role, content, steps_json, usage_json, duration_seconds, status, model, created_at)
            VALUES (?, ?, 'user', ?, '[]', '{}', NULL, 'done', ?, ?)
            """,
            (user_msg_id, conv_id, prompt, model, now),
        )
        db_execute(
            """
            INSERT INTO messages (id, conv_id, role, content, steps_json, usage_json, duration_seconds, status, model, created_at)
            VALUES (?, ?, 'assistant', '', '[]', '{}', NULL, 'running', ?, ?)
            """,
            (assistant_msg_id, conv_id, model, utc_now()),
        )

        # Build shared context for agent turns on first turn or engine switch
        agent_prompt = prompt
        if engine == "agy" and (not conv.get("agy_conversation_id") or switched_engine):
            ctx = build_shared_context(conv_id, include_handoff=switched_engine)
            if ctx:
                agent_prompt = f"[AI_OS Shared Context]\n{ctx}\n\n[User Request]\n{prompt}"
        elif engine == "cursor" and (not conv.get("cursor_agent_id") or switched_engine):
            ctx = build_shared_context(conv_id, include_handoff=switched_engine)
            if ctx:
                agent_prompt = f"[AI_OS Shared Context]\n{ctx}\n\n[User Request]\n{prompt}"

        cmd = [AGY_BIN, "--output-format", "stream-json", "--model", model]
        if mode in ("accept-edits", "auto", "plan"):
            cmd += ["--mode", mode]
        if effort != "default":
            cmd += ["--effort", effort]
        if skip_perm:
            cmd.append("--dangerously-skip-permissions")
        if conv.get("agy_conversation_id"):
            cmd += ["--conversation", str(conv["agy_conversation_id"])]
        cmd.append(f"--print={agent_prompt}")

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        def emit(event_name: str, payload: dict[str, Any]) -> bool:
            try:
                self.wfile.write(format_sse(event_name, payload))
                self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionResetError, OSError):
                return False

        tracker = LiveTurnTracker(conv_id, engine, model, emit)
        tracker.assistant_msg_id = assistant_msg_id
        tracker.start_heartbeat()
        tracker.emit(
            "started",
            {
                "conv_id": conv_id,
                "title": title,
                "user_message_id": user_msg_id,
                "assistant_message_id": assistant_msg_id,
                "model": model,
                "workspace": workspace,
                "engine": engine,
                "route": route,
            },
        )

        if engine in ("cursor", "router"):
            self._run_integrated_turn(
                engine=engine,
                route=route,
                tracker=tracker,
                conv=conv,
                conv_id=conv_id,
                prompt=agent_prompt if engine == "cursor" else prompt,
                model=model,
                mode=mode,
                workspace=workspace,
                assistant_msg_id=assistant_msg_id,
            )
            return

        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["NO_COLOR"] = "1"

        proc: subprocess.Popen[str] | None = None
        response_chunks: list[str] = []
        final_usage: dict[str, Any] = {}
        final_duration: float | None = None
        final_status = "done"
        agy_conv_id = conv.get("agy_conversation_id")
        stderr_lines: list[str] = []
        tailer: AgyTranscriptTailer | None = None

        def _ensure_tailer(cid: str, start_offset: int) -> None:
            nonlocal tailer
            if tailer is not None or not cid:
                return
            tailer = AgyTranscriptTailer(
                cid,
                start_offset=start_offset,
                stop_ev=tracker.stop_ev,
                on_thinking=lambda sidx, txt: tracker.add_thinking(
                    txt,
                    source="agy",
                    mode="step",
                    step_index=sidx,
                ),
                on_step_meta=lambda sidx, names: tracker.set_phase(
                    "thinking",
                    f"Planned step {sidx}: {', '.join(names[:3])}",
                ),
            )
            tailer.start()

        # If resuming an existing agy conversation, capture file offset before spawn so only new thoughts stream
        if agy_conv_id:
            _ensure_tailer(str(agy_conv_id), AgyTranscriptTailer.current_offset(str(agy_conv_id)))

        tracker.set_phase("thinking", f"Launching agy ({model})…")

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=workspace,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=env,
            )
            with ACTIVE_LOCK:
                ACTIVE_PROCS[conv_id] = proc

            def drain_stderr() -> None:
                assert proc is not None and proc.stderr is not None
                for raw_err in proc.stderr:
                    clean = ANSI_RE.sub("", raw_err).strip()
                    if clean:
                        stderr_lines.append(clean)
                        lvl = "warn" if ("denied" in clean.lower() or "error" in clean.lower() or "permission" in clean.lower()) else "info"
                        tracker.record_notice(clean, level=lvl)

            err_thread = threading.Thread(target=drain_stderr, daemon=True)
            err_thread.start()

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                if not line.startswith("{"):
                    tracker.record_notice(ANSI_RE.sub("", line), level="info")
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    tracker.record_notice(line, level="info")
                    continue

                ev_type = ev.get("event")
                if ev_type == "init":
                    cid = ev.get("conversation_id")
                    if cid and cid != agy_conv_id:
                        agy_conv_id = cid
                        db_execute(
                            "UPDATE conversations SET agy_conversation_id = ?, updated_at = ? WHERE id = ?",
                            (agy_conv_id, utc_now(), conv_id),
                        )
                    if agy_conv_id:
                        _ensure_tailer(str(agy_conv_id), 0)
                    tracker.set_phase("thinking", f"agy session ready — reasoning ({model})…")
                    tracker.emit("init", {"agy_conversation_id": agy_conv_id, "init": ev.get("init") or {}})
                elif ev_type == "step_update":
                    su = ev.get("step_update") or {}
                    st_type = su.get("step_type")
                    st_idx = int(su.get("step_index") or 0)
                    state = su.get("state") or ""

                    if st_type == "tool":
                        tool_info = su.get("tool_info") or {}
                        err_obj = tool_info.get("error")
                        err_msg = (
                            err_obj.get("message")
                            if isinstance(err_obj, dict)
                            else (str(err_obj) if err_obj else None)
                        )
                        output_val = tool_info.get("output")
                        if not output_val and err_msg:
                            output_val = f"[Error] {err_msg}"
                        step_rec = {
                            "step_index": st_idx,
                            "type": "tool",
                            "state": state,
                            "tool_name": su.get("tool_name") or tool_info.get("name") or "tool",
                            "parameters": tool_info.get("parameters") or {},
                            "output": output_val,
                            "error": err_msg,
                            "duration_seconds": su.get("duration_seconds"),
                        }
                        tracker.record_tool(step_rec)
                        if tailer is not None:
                            tailer.drain_once()
                    elif st_type == "agent_response":
                        delta = su.get("text_delta") or ""
                        if delta:
                            response_chunks.append(delta)
                            tracker.record_delta(delta, step_index=st_idx)
                        elif state == "DONE":
                            tracker.set_phase("thinking", "Evaluating next step…", clear_tool=True)
                        if su.get("usage"):
                            final_usage = su["usage"]
                            tracker.emit("usage", {"usage": final_usage, "duration_seconds": su.get("duration_seconds")})
                        if state == "DONE" and tailer is not None:
                            tailer.drain_once()
                elif ev_type == "result":
                    res = ev.get("result") or {}
                    cid = res.get("conversation_id")
                    if cid and cid != agy_conv_id:
                        agy_conv_id = cid
                        db_execute(
                            "UPDATE conversations SET agy_conversation_id = ?, updated_at = ? WHERE id = ?",
                            (agy_conv_id, utc_now(), conv_id),
                        )
                    if res.get("usage"):
                        final_usage = res["usage"]
                    if res.get("duration_seconds") is not None:
                        final_duration = float(res["duration_seconds"])
                    denied = res.get("denied_actions") or []
                    if denied:
                        names = ", ".join(str(a.get("action") or a.get("display_name") or "tool") for a in denied if isinstance(a, dict))
                        tracker.record_waiting(
                            "permission_denied",
                            f"Blocked by permission gate ({names or 'tool'}) — toggle Auto-Approve ON or grant rule.",
                            extra={"denied_actions": denied},
                        )
                    full_resp = res.get("response")
                    if full_resp and not "".join(response_chunks).strip():
                        response_chunks = [full_resp]
                        tracker.record_delta(full_resp, step_index=-1)
                    if res.get("status") not in (None, "SUCCESS"):
                        final_status = str(res.get("status")).lower()

            proc.wait()
            err_thread.join(timeout=2.0)

            if proc.returncode != 0:
                if proc.returncode in (-signal.SIGTERM, -signal.SIGINT, 130, 143):
                    final_status = "cancelled"
                else:
                    final_status = "error"
                    err_text = "\n".join(stderr_lines[-20:]) or f"agy exited with code {proc.returncode}"
                    if not "".join(response_chunks).strip():
                        response_chunks.append(f"**Error:**\n```\n{err_text}\n```")
                    tracker.emit("error", {"message": err_text, "returncode": proc.returncode})

        except Exception as exc:
            final_status = "error"
            response_chunks.append(f"\n**Server Error:** `{exc}`")
            tracker.emit("error", {"message": str(exc)})
        finally:
            if tailer is not None:
                tailer.drain_once()
            with ACTIVE_LOCK:
                if ACTIVE_PROCS.get(conv_id) is proc:
                    ACTIVE_PROCS.pop(conv_id, None)
            self._finish_stream(
                tracker,
                conv_id,
                assistant_msg_id,
                response_chunks,
                final_usage,
                final_duration,
                final_status,
                agy_conv_id=agy_conv_id,
            )

    def _rea_rate_ok(self) -> bool:
        peer = self.client_address[0] if self.client_address else "unknown"
        ok, _, retry_after = REA_RATE_LIMITER.allow(peer, self.headers)
        if not ok:
            self._send_json(
                {"error": "Rate limit exceeded", "retry_after": retry_after},
                HTTPStatus.TOO_MANY_REQUESTS,
                extra_headers={"Retry-After": str(retry_after)},
            )
            return False
        return True

    def _stream_rea_run(self, run: Any, last_event_id: int = 0) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Rea-Id", run.run_id)
        self.end_headers()
        self.close_connection = True
        try:
            for chunk in run.iter_sse(last_event_id=last_event_id):
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _handle_rea_get(self, path: str, qs: dict[str, list[str]]) -> bool:
        if not self._rea_rate_ok():
            return True
        if path == "/rea/health":
            force = (qs.get("force") or ["0"])[0] in ("1", "true", "yes")
            self._send_json(rea_health_payload(force=force))
            return True
        if path == "/rea/models":
            force = (qs.get("force") or ["0"])[0] in ("1", "true", "yes")
            payload = rea_models_payload(force=force)
            payload["classes"] = list(ROUTE_MATRIX.keys())
            self._send_json(payload)
            return True
        if path == "/rea/prefs":
            self._send_json({"prefs": load_prefs()})
            return True
        if path == "/rea/changes":
            self._send_json({"content": read_changes()})
            return True
        m_stream = re.match(r"^/rea/stream/([a-zA-Z0-9_-]+)$", path)
        if m_stream:
            run = REA_ENGINE.get_run(m_stream.group(1))
            if run is None:
                self._send_json({"error": "REA run not found"}, HTTPStatus.NOT_FOUND)
                return True
            raw_lei = self.headers.get("Last-Event-ID") or (qs.get("last_event_id") or ["0"])[0]
            try:
                lei = int(raw_lei or 0)
            except ValueError:
                lei = 0
            self._stream_rea_run(run, last_event_id=lei)
            return True
        m_media = re.match(r"^/rea/media/([^/]+)$", path)
        if m_media:
            media_path = safe_media_path(urllib.parse.unquote(m_media.group(1)))
            if media_path is None:
                self._send_json({"error": "Media not found"}, HTTPStatus.NOT_FOUND)
                return True
            ctype = mimetypes.guess_type(str(media_path))[0] or "application/octet-stream"
            self._send_bytes(
                media_path.read_bytes(),
                ctype,
                extra_headers={"Cache-Control": "private, max-age=3600"},
            )
            return True
        return False

    def _handle_rea_post(self, path: str) -> bool:
        if not self._rea_rate_ok():
            return True
        if path == "/rea/upload":
            import base64

            ctype = (self.headers.get("Content-Type") or "").lower()
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0 or length > MAX_UPLOAD_BYTES + 2_000_000:
                self._send_json({"error": "Invalid upload size"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE if length > 0 else HTTPStatus.BAD_REQUEST)
                return True
            raw_body = self.rfile.read(length)
            try:
                if "application/json" in ctype:
                    obj = json.loads(raw_body.decode("utf-8"))
                    fname = str(obj.get("filename") or obj.get("name") or "upload.bin")
                    mime = str(obj.get("mime") or "")
                    b64_data = str(obj.get("data_base64") or "")
                    if "," in b64_data and b64_data.startswith("data:"):
                        b64_data = b64_data.split(",", 1)[1]
                    att = save_upload(fname, base64.b64decode(b64_data), mime=mime)
                else:
                    fname = urllib.parse.unquote(self.headers.get("X-Filename") or "upload.bin")
                    att = save_upload(fname, raw_body, mime=ctype.split(";")[0].strip())
                self._send_json({"ok": True, "attachment": att}, HTTPStatus.CREATED)
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return True

        if path == "/rea/stream":
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return True
            packet = str(body.get("packet") or body.get("message") or "").strip()
            explicit_class = str(body.get("class") or "").strip() or None
            attachments = body.get("attachments") if isinstance(body.get("attachments"), list) else []
            nsfw = bool(body.get("nsfw", False))
            context_facts = body.get("facts") if isinstance(body.get("facts"), list) else None
            generate_media = str(body.get("generate_media") or "").strip().lower() or None
            pass_num = int(body.get("pass_num") or 1)
            if not packet and not attachments:
                self._send_json({"error": "packet or attachments required"}, HTTPStatus.BAD_REQUEST)
                return True
            try:
                run = REA_ENGINE.start_run(
                    packet=packet,
                    attachments=attachments,
                    explicit_class=explicit_class,
                    nsfw=nsfw,
                    context_facts=context_facts,
                    generate_media=generate_media,
                    pass_num=pass_num,
                )
            except VideoUnsupportedError as exc:
                self._send_json(
                    {"code": 415, "error": str(exc), "next": exc.next_class},
                    HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                )
                return True
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return True
            self._stream_rea_run(run, last_event_id=0)
            return True

        m_app = re.match(r"^/rea/approve/([a-zA-Z0-9_-]+)$", path)
        if m_app:
            try:
                res = approve_gate(m_app.group(1))
                self._send_json(res)
            except FileNotFoundError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return True

        m_rej = re.match(r"^/rea/reject/([a-zA-Z0-9_-]+)$", path)
        if m_rej:
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return True
            reason = str(body.get("reason") or "").strip()
            try:
                res = reject_gate(m_rej.group(1), reason=reason)
                self._send_json(res)
            except FileNotFoundError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return True

        return False

    def _board_dispatcher(self) -> BulletinDispatcher:
        return _init_bulletin_dispatcher()

    def _handle_board_get(self, path: str, qs: dict[str, list[str]]) -> bool:
        disp = self._board_dispatcher()
        if path == "/api/board/status":
            self._send_json(disp.status_snapshot())
            return True
        if path == "/api/board/settings":
            self._send_json({"settings": BULLETIN_STORE.get_settings()})
            return True
        if path == "/api/board/items":
            status = (qs.get("status") or [""])[0].strip() or None
            mode = (qs.get("mode") or [""])[0].strip() or None
            category = (qs.get("category") or [""])[0].strip() or None
            q = (qs.get("q") or [""])[0].strip() or None
            try:
                limit = int((qs.get("limit") or ["200"])[0])
            except ValueError:
                limit = 200
            items = BULLETIN_STORE.list_items(status=status, mode=mode, category=category, q=q, limit=limit)
            self._send_json(
                {
                    "items": items,
                    "dispatcher": disp.status_snapshot(),
                }
            )
            return True
        m_item = re.match(r"^/api/board/items/([a-zA-Z0-9_-]+)$", path)
        if m_item:
            item = BULLETIN_STORE.get_item(m_item.group(1), include_comments=True)
            if not item:
                self._send_json({"error": "Board item not found"}, HTTPStatus.NOT_FOUND)
                return True
            live_snap = None
            lcid = item.get("linked_conv_id")
            if lcid:
                with LIVE_LOCK:
                    tr = LIVE_TURNS.get(str(lcid))
                    if tr is not None:
                        live_snap = tr.snapshot()
            self._send_json({"item": item, "live": live_snap, "dispatcher": disp.status_snapshot()})
            return True
        return False

    def _handle_board_post(self, path: str) -> bool:
        disp = self._board_dispatcher()
        if path == "/api/board/items":
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return True
            try:
                item = BULLETIN_STORE.create_item(body)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return True
            triage_started = False
            if item.get("integrate_if_fit") and _get_active_turns_info():
                triage_started = disp.trigger_async_fit_triage(str(item["id"]))
            if item.get("status") == "queued":
                disp.wake()
            self._send_json(
                {"item": item, "triage_started": triage_started, "dispatcher": disp.status_snapshot()},
                HTTPStatus.CREATED,
            )
            return True

        m_com = re.match(r"^/api/board/items/([a-zA-Z0-9_-]+)/comments$", path)
        if m_com:
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return True
            try:
                comment = BULLETIN_STORE.add_comment(
                    m_com.group(1),
                    author=str(body.get("author") or "user"),
                    content=str(body.get("content") or ""),
                    kind=str(body.get("kind") or "note"),
                )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return True
            if comment is None:
                self._send_json({"error": "Board item not found"}, HTTPStatus.NOT_FOUND)
                return True
            self._send_json({"comment": comment}, HTTPStatus.CREATED)
            return True

        m_act = re.match(r"^/api/board/items/([a-zA-Z0-9_-]+)/action$", path)
        if m_act:
            item_id = m_act.group(1)
            item = BULLETIN_STORE.get_item(item_id, include_comments=False)
            if not item:
                self._send_json({"error": "Board item not found"}, HTTPStatus.NOT_FOUND)
                return True
            try:
                body = self._read_json()
            except Exception:
                body = {}
            action = str(body.get("action") or "").strip().lower()
            now = utc_now()

            if action == "queue_exec":
                updated = BULLETIN_STORE.update_item(item_id, {"mode": "auto_exec", "auto_execute": True, "status": "queued"})
                disp.wake()
                self._send_json({"ok": True, "item": updated, "dispatcher": disp.status_snapshot()})
                return True
            if action == "queue_brainstorm":
                updated = BULLETIN_STORE.update_item(item_id, {"mode": "brainstorm", "auto_execute": False, "status": "queued"})
                disp.wake()
                self._send_json({"ok": True, "item": updated, "dispatcher": disp.status_snapshot()})
                return True
            if action == "run_now":
                target_mode = item["mode"] if item["mode"] in ("auto_exec", "brainstorm") else "brainstorm"
                updated = BULLETIN_STORE.update_item(
                    item_id,
                    {"mode": target_mode, "auto_execute": target_mode == "auto_exec", "status": "queued"},
                )
                disp.request_immediate_run(item_id)
                self._send_json({"ok": True, "item": updated, "dispatcher": disp.status_snapshot()})
                return True
            if action == "cancel":
                cancelled = disp.cancel_item(item_id)
                updated = BULLETIN_STORE.get_item(item_id, include_comments=True)
                self._send_json({"ok": True, "cancelled": cancelled, "item": updated, "dispatcher": disp.status_snapshot()})
                return True
            if action == "mark_integrated":
                summary = str(body.get("summary") or "Folded into active task.").strip()[:1500]
                patch: dict[str, Any] = {"status": "integrated", "result_summary": summary, "finished_at": now}
                if body.get("conv_id"):
                    patch["linked_conv_id"] = str(body["conv_id"]).strip()
                updated = BULLETIN_STORE.update_item(item_id, patch)
                BULLETIN_STORE.add_comment(item_id, author="ai", kind="integration", content=f"**Folded into active work:** {summary}")
                self._send_json({"ok": True, "item": updated, "dispatcher": disp.status_snapshot()})
                return True
            if action == "reopen":
                updated = BULLETIN_STORE.update_item(item_id, {"mode": "review", "auto_execute": False, "status": "open"})
                self._send_json({"ok": True, "item": updated, "dispatcher": disp.status_snapshot()})
                return True
            if action == "dismiss":
                if item.get("status") == "running":
                    disp.cancel_item(item_id)
                updated = BULLETIN_STORE.update_item(item_id, {"status": "dismissed", "finished_at": now})
                self._send_json({"ok": True, "item": updated, "dispatcher": disp.status_snapshot()})
                return True
            if action == "promote_to_chat":
                lcid = item.get("linked_conv_id")
                existing = db_fetchone("SELECT id FROM conversations WHERE id = ?", (str(lcid),)) if lcid else None
                if existing:
                    conv_id = str(existing["id"])
                else:
                    conv_id = uuid.uuid4().hex[:12]
                    engine, route = normalize_engine(str(item.get("engine") or "agy"), "")
                    model = str(item.get("model") or "") or (CURSOR_MODEL_DEFAULT if engine == "cursor" else DEFAULT_MODEL)
                    ws = str(item.get("workspace") or DEFAULT_WORKSPACE)
                    if not Path(ws).is_dir():
                        ws = DEFAULT_WORKSPACE
                    db_execute(
                        """
                        INSERT INTO conversations
                            (id, agy_conversation_id, title, workspace, model, mode, effort, skip_permissions, pinned, created_at, updated_at, engine, route, last_engine)
                        VALUES (?, NULL, ?, ?, ?, 'default', 'default', 0, 0, ?, ?, ?, ?, ?)
                        """,
                        (conv_id, f"[Board {item_id}] {item['title']}"[:120], ws, model, now, now, engine, route, engine),
                    )
                    seed_text = f"Continuing Bulletin Board item `{item_id}` — **{item['title']}**\n\n{item.get('body') or ''}"
                    db_execute(
                        """
                        INSERT INTO messages (id, conv_id, role, content, steps_json, usage_json, duration_seconds, status, model, created_at)
                        VALUES (?, ?, 'assistant', ?, '[]', '{}', NULL, 'done', ?, ?)
                        """,
                        (uuid.uuid4().hex[:12], conv_id, seed_text, model, now),
                    )
                    BULLETIN_STORE.update_item(item_id, {"linked_conv_id": conv_id})
                self._send_json({"ok": True, "conv_id": conv_id, "item": BULLETIN_STORE.get_item(item_id, include_comments=True)})
                return True
            if action == "restart_console":
                BULLETIN_STORE.update_item(item_id, {"needs_restart": False})
                BULLETIN_STORE.add_comment(item_id, author="system", kind="execution", content="Triggered `aios-ctl daemon restart antigravity-web-console.service`.")
                def _delayed_restart() -> None:
                    time.sleep(0.6)
                    run_cmd(["sudo", "-n", AIOS_CTL_BIN, "daemon", "restart", "antigravity-web-console.service"], timeout=15.0)
                threading.Thread(target=_delayed_restart, daemon=True).start()
                self._send_json({"ok": True, "restarting": True})
                return True

            self._send_json({"error": f"Unknown board action: {action}"}, HTTPStatus.BAD_REQUEST)
            return True

        return False

    def _handle_persona_forge(self, body: dict[str, Any]) -> None:
        conv_id = str(body.get("conv_id") or "").strip()
        name = str(body.get("name") or "").strip()
        if not conv_id or not name:
            self._send_json({"error": "conv_id and name are required"}, HTTPStatus.BAD_REQUEST)
            return
        pid = re.sub(r"[^a-z0-9_-]+", "-", str(body.get("id") or name).strip().lower()).strip("-") or "persona"
        mode_label = str(body.get("mode_label") or "Default").strip() or "Default"
        try:
            charter = forge_persona_from_conv(conv_id, name, pid, mode_label)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        except Exception as exc:
            self._send_json({"error": f"Forge failed: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        target = persona.ensure_user_dir() / f"{pid}.json"
        if target.exists() and not body.get("overwrite"):
            self._send_json({"error": f"Persona '{pid}' already exists", "path": str(target)}, HTTPStatus.CONFLICT)
            return
        try:
            target.write_text(json.dumps(charter, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except Exception as exc:
            self._send_json({"error": f"Write failed: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if body.get("apply"):
            db_execute(
                "UPDATE conversations SET persona = ?, persona_mode = 'default', updated_at = ? WHERE id = ?",
                (pid, utc_now(), conv_id),
            )
        self._send_json({
            "ok": True,
            "persona": pid,
            "path": str(target),
            "applied": bool(body.get("apply")),
            "turns_mined": len(charter.get("exemplars") or []),
            "preview": persona.render(pid, "default"),
        })

    def _handle_board_patch(self, path: str) -> bool:
        disp = self._board_dispatcher()
        if path == "/api/board/settings":
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return True
            settings = BULLETIN_STORE.update_settings(body)
            disp.wake()
            self._send_json({"settings": settings, "dispatcher": disp.status_snapshot()})
            return True

        m_item = re.match(r"^/api/board/items/([a-zA-Z0-9_-]+)$", path)
        if m_item:
            try:
                body = self._read_json()
            except Exception:
                self._send_json({"error": "Invalid JSON"}, HTTPStatus.BAD_REQUEST)
                return True
            updated = BULLETIN_STORE.update_item(m_item.group(1), body)
            if not updated:
                self._send_json({"error": "Board item not found"}, HTTPStatus.NOT_FOUND)
                return True
            if updated.get("status") == "queued":
                disp.wake()
            self._send_json({"item": updated, "dispatcher": disp.status_snapshot()})
            return True
        return False

    def _handle_board_delete(self, path: str) -> bool:
        disp = self._board_dispatcher()
        m_item = re.match(r"^/api/board/items/([a-zA-Z0-9_-]+)$", path)
        if m_item:
            item_id = m_item.group(1)
            disp.cancel_item(item_id)
            deleted = BULLETIN_STORE.delete_item(item_id)
            if not deleted:
                self._send_json({"error": "Board item not found"}, HTTPStatus.NOT_FOUND)
                return True
            self._send_json({"ok": True, "dispatcher": disp.status_snapshot()})
            return True
        return False

    # -------------------- Cloud Domain (/api/cloud/*) --------------------

    def _cloud_origin(self) -> str:
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip()
        host = (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or f"127.0.0.1:{PORT}").split(",")[0].strip()
        if not proto:
            proto = "https" if host.endswith(".ts.net") else "http"
        return f"{proto}://{host}"

    def _send_cloud_error(self, exc: Exception) -> None:
        if isinstance(exc, CloudError):
            http_status = 424 if exc.status == 401 else exc.status
            self._send_json(exc.to_dict(), http_status)
        else:
            self._send_json({"error": str(exc), "code": "cloud_error"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _handle_cloud_oauth_callback(self, qs: dict[str, list[str]]) -> None:
        err = (qs.get("error") or [""])[0].strip()
        if err:
            safe_err = html_lib.escape(err)
            page = (
                "<!doctype html><html><body style='background:#0b0907;color:#ffb000;font-family:monospace;padding:32px'>"
                f"<h2>Google OAuth cancelled or failed</h2><p>{safe_err}</p>"
                "<p><a href='/cloud' style='color:#ffd27d'>Return to Cloud domain</a></p></body></html>"
            )
            self._send_bytes(page.encode("utf-8"), "text/html; charset=utf-8", HTTPStatus.BAD_REQUEST)
            return
        state = (qs.get("state") or [""])[0].strip()
        code = (qs.get("code") or [""])[0].strip()
        if not state or not code:
            self._send_json({"error": "Missing OAuth state or code"}, HTTPStatus.BAD_REQUEST)
            return
        try:
            acc = CLOUD_MANAGER.complete_google_oauth_callback(state=state, code=code)
            acc_id = urllib.parse.quote(str(acc.get("id") or ""))
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", f"/cloud?connected={acc_id}")
            self.send_header("Content-Length", "0")
            self.end_headers()
        except Exception as exc:
            safe_msg = html_lib.escape(str(exc))
            page = (
                "<!doctype html><html><body style='background:#0b0907;color:#f87171;font-family:monospace;padding:32px'>"
                f"<h2>Google OAuth exchange failed</h2><p>{safe_msg}</p>"
                "<p><a href='/cloud' style='color:#ffd27d'>Return to Cloud domain</a></p></body></html>"
            )
            self._send_bytes(page.encode("utf-8"), "text/html; charset=utf-8", HTTPStatus.BAD_REQUEST)

    def _handle_cloud_get(self, path: str, qs: dict[str, list[str]]) -> bool:
        try:
            if path == "/api/cloud/overview":
                self._send_json(CLOUD_MANAGER.overview())
                return True
            if path == "/api/cloud/providers":
                self._send_json({"providers": CLOUD_MANAGER.list_providers()})
                return True
            if path == "/api/cloud/accounts":
                self._send_json({"accounts": CLOUD_MANAGER.list_accounts()})
                return True
            if path == "/api/cloud/oauth/google/start":
                acc_id = (qs.get("account_id") or [""])[0].strip()
                if not acc_id:
                    self._send_json({"error": "account_id is required"}, HTTPStatus.BAD_REQUEST)
                    return True
                custom_redirect = (qs.get("redirect_uri") or [""])[0].strip()
                redirect_uri = custom_redirect or f"{self._cloud_origin()}/api/cloud/oauth/google/callback"
                readonly_q = (qs.get("readonly") or [""])[0].strip().lower()
                readonly = True if readonly_q in ("1", "true") else (False if readonly_q in ("0", "false") else None)
                self._send_json(CLOUD_MANAGER.start_google_oauth(acc_id, redirect_uri=redirect_uri, readonly=readonly))
                return True

            m = re.match(r"^/api/cloud/accounts/([a-zA-Z0-9_.-]+)/(status|files|photos|albums|download|thumb)$", path)
            if not m:
                return False
            acc_id, action = m.group(1), m.group(2)

            if action == "status":
                self._send_json(CLOUD_MANAGER.account_status(acc_id))
                return True

            if action == "files":
                rel_path = (qs.get("path") or [""])[0]
                query = (qs.get("q") or [""])[0]
                page_token = (qs.get("page_token") or [""])[0]
                limit = min(max(int((qs.get("limit") or ["120"])[0]), 1), 300)
                self._send_json(
                    CLOUD_MANAGER.list_files(acc_id, path=rel_path, query=query, page_token=page_token, limit=limit)
                )
                return True

            if action == "photos":
                album_id = (qs.get("album_id") or [""])[0]
                query = (qs.get("q") or [""])[0]
                source = (qs.get("source") or ["auto"])[0]
                page_token = (qs.get("page_token") or [""])[0]
                limit = min(max(int((qs.get("limit") or ["80"])[0]), 1), 200)
                self._send_json(
                    CLOUD_MANAGER.list_photos(
                        acc_id,
                        album_id=album_id,
                        query=query,
                        source=source,
                        page_token=page_token,
                        limit=limit,
                    )
                )
                return True

            if action == "albums":
                self._send_json(CLOUD_MANAGER.list_albums(acc_id))
                return True

            if action == "download":
                file_id = (qs.get("file_id") or [""])[0]
                rel_path = (qs.get("path") or [""])[0]
                media_url = (qs.get("media_url") or [""])[0]
                inline = (qs.get("inline") or ["0"])[0] in ("1", "true")
                data, mime_type, filename = CLOUD_MANAGER.download_file(
                    acc_id,
                    file_id=file_id,
                    path=rel_path,
                    media_url=media_url,
                )
                safe_name = re.sub(r'["\\\r\n]', "_", filename or "download.bin")
                disp = "inline" if inline else "attachment"
                self._send_bytes(
                    data,
                    mime_type or "application/octet-stream",
                    extra_headers={
                        "Content-Disposition": f'{disp}; filename="{safe_name}"',
                        "Cache-Control": "private, max-age=120",
                    },
                )
                return True

            if action == "thumb":
                file_id = (qs.get("file_id") or [""])[0]
                rel_path = (qs.get("path") or [""])[0]
                thumb_url = (qs.get("thumb_url") or [""])[0]
                size = min(max(int((qs.get("size") or ["360"])[0]), 64), 1024)
                data, mime_type = CLOUD_MANAGER.get_thumbnail(
                    acc_id,
                    file_id=file_id,
                    path=rel_path,
                    thumb_url=thumb_url,
                    size=size,
                )
                self._send_bytes(
                    data,
                    mime_type or "image/jpeg",
                    extra_headers={"Cache-Control": "private, max-age=300"},
                )
                return True
            return False
        except Exception as exc:
            self._send_cloud_error(exc)
            return True

    def _handle_cloud_post(self, path: str, qs: dict[str, list[str]]) -> bool:
        try:
            if path == "/api/cloud/accounts":
                body = self._read_json()
                acc = CLOUD_MANAGER.create_account(body)
                self._send_json({"ok": True, "account": acc}, HTTPStatus.CREATED)
                return True

            if path == "/api/cloud/rclone/discover":
                added = CLOUD_MANAGER.discover_and_sync_rclone_remotes()
                self._send_json(
                    {
                        "ok": True,
                        "added": added,
                        "accounts": CLOUD_MANAGER.list_accounts(),
                        "remotes": CLOUD_MANAGER.rclone.discover_remotes(),
                    }
                )
                return True

            m_oauth_cfg = re.match(r"^/api/cloud/accounts/([a-zA-Z0-9_.-]+)/oauth/config$", path)
            if m_oauth_cfg:
                body = self._read_json()
                acc = CLOUD_MANAGER.update_google_oauth_config(m_oauth_cfg.group(1), body)
                self._send_json({"ok": True, "account": acc})
                return True

            m_oauth_ex = re.match(r"^/api/cloud/accounts/([a-zA-Z0-9_.-]+)/oauth/exchange$", path)
            if m_oauth_ex:
                body = self._read_json()
                redirect_uri = str(body.get("redirect_uri") or f"{self._cloud_origin()}/api/cloud/oauth/google/callback").strip()
                acc = CLOUD_MANAGER.manual_google_oauth_exchange(
                    m_oauth_ex.group(1),
                    code=str(body.get("code") or ""),
                    redirect_uri=redirect_uri,
                )
                self._send_json({"ok": True, "account": acc})
                return True

            m_ic_auth = re.match(r"^/api/cloud/accounts/([a-zA-Z0-9_.-]+)/icloud/auth/(start|2fa|disconnect)$", path)
            if m_ic_auth:
                acc_id, ic_act = m_ic_auth.group(1), m_ic_auth.group(2)
                body = self._read_json()
                if ic_act == "start":
                    res = CLOUD_MANAGER.start_icloud_auth(
                        acc_id,
                        apple_id=str(body.get("apple_id") or ""),
                        password=str(body.get("password") or ""),
                    )
                elif ic_act == "2fa":
                    res = CLOUD_MANAGER.verify_icloud_2fa(
                        acc_id,
                        code=str(body.get("code") or ""),
                        challenge_id=str(body.get("challenge_id") or ""),
                    )
                else:
                    res = CLOUD_MANAGER.disconnect_icloud(acc_id)
                self._send_json(res)
                return True

            m_act = re.match(r"^/api/cloud/accounts/([a-zA-Z0-9_.-]+)/(test|mkdir|upload|pull|push)$", path)
            if not m_act:
                return False
            acc_id, action = m_act.group(1), m_act.group(2)

            if action == "test":
                self._send_json(CLOUD_MANAGER.account_status(acc_id))
                return True

            if action == "mkdir":
                body = self._read_json()
                res = CLOUD_MANAGER.create_folder(
                    acc_id,
                    parent_path=str(body.get("parent_path") or ""),
                    name=str(body.get("name") or ""),
                )
                self._send_json({"ok": True, "folder": res}, HTTPStatus.CREATED)
                return True

            if action == "upload":
                ct = (self.headers.get("Content-Type") or "").lower()
                if "application/json" in ct:
                    body = self._read_json()
                    filename = str(body.get("filename") or "").strip()
                    parent_path = str(body.get("parent_path") or "")
                    mime_type = str(body.get("mime_type") or "")
                    raw_b64 = str(body.get("content_b64") or "")
                    if "," in raw_b64 and raw_b64.startswith("data:"):
                        raw_b64 = raw_b64.split(",", 1)[1]
                    data = base64.b64decode(raw_b64) if raw_b64 else b""
                else:
                    length = int(self.headers.get("Content-Length") or 0)
                    if length > 52 * 1024 * 1024:
                        raise CloudError("Upload exceeds 50 MiB limit", code="too_large", status=413)
                    data = self.rfile.read(length) if length > 0 else b""
                    filename = (qs.get("filename") or [self.headers.get("X-Cloud-Filename") or "upload.bin"])[0]
                    parent_path = (qs.get("parent_path") or [self.headers.get("X-Cloud-Parent") or ""])[0]
                    mime_type = ct.split(";")[0].strip()
                res = CLOUD_MANAGER.upload_file(
                    acc_id,
                    parent_path=parent_path,
                    filename=filename,
                    data=data,
                    mime_type=mime_type,
                )
                self._send_json({"ok": True, "file": res}, HTTPStatus.CREATED)
                return True

            if action == "pull":
                body = self._read_json()
                res = CLOUD_MANAGER.pull_to_local(
                    acc_id,
                    file_id=str(body.get("file_id") or ""),
                    path=str(body.get("path") or ""),
                    media_url=str(body.get("media_url") or ""),
                    filename=str(body.get("filename") or ""),
                    dest_dir=str(body.get("dest_dir") or ""),
                )
                self._send_json(res)
                return True

            if action == "push":
                body = self._read_json()
                res = CLOUD_MANAGER.push_from_local(
                    acc_id,
                    local_path=str(body.get("local_path") or ""),
                    parent_path=str(body.get("parent_path") or ""),
                )
                self._send_json({"ok": True, "file": res}, HTTPStatus.CREATED)
                return True
            return False
        except Exception as exc:
            self._send_cloud_error(exc)
            return True

    def _handle_cloud_delete(self, path: str, qs: dict[str, list[str]]) -> bool:
        try:
            m_acc = re.match(r"^/api/cloud/accounts/([a-zA-Z0-9_.-]+)$", path)
            if m_acc:
                deleted = CLOUD_MANAGER.delete_account(m_acc.group(1))
                if not deleted:
                    self._send_json({"error": "Cloud account not found"}, HTTPStatus.NOT_FOUND)
                    return True
                self._send_json({"ok": True, "accounts": CLOUD_MANAGER.list_accounts()})
                return True

            m_file = re.match(r"^/api/cloud/accounts/([a-zA-Z0-9_.-]+)/files$", path)
            if m_file:
                res = CLOUD_MANAGER.delete_file(
                    m_file.group(1),
                    file_id=(qs.get("file_id") or [""])[0],
                    path=(qs.get("path") or [""])[0],
                )
                self._send_json(res)
                return True
            return False
        except Exception as exc:
            self._send_cloud_error(exc)
            return True


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> None:
    load_sealed_secrets()  # populate AIOS_SERVICE_TOKEN etc. for internal cockpit calls
    init_db()
    _init_bulletin_dispatcher().start()
    threading.Thread(target=cpu_sampler_loop, daemon=True).start()
    threading.Thread(target=fetch_models, daemon=True).start()
    server = ReusableThreadingHTTPServer((HOST, PORT), ConsoleHandler)
    lan_ip = detect_lan_ip()
    print(f"Antigravity OS Control Center listening on http://{HOST}:{PORT}", flush=True)
    print(f"Local URL:  http://127.0.0.1:{PORT}/?token={AUTH_TOKEN}", flush=True)
    print(f"LAN URL:    http://{lan_ip}:{PORT}/?token={AUTH_TOKEN}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
