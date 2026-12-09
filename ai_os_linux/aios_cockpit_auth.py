#!/usr/bin/env python3
"""
aios_cockpit_auth.py - Authentication / trust model for the AI_OS cockpit (:8100).

Trust tiers (by TCP peer address; headers are never trusted for this):
  loopback  127.0.0.1 / ::1            (also what Tailscale Serve connects from)
  tailnet   100.64.0.0/10, fd7a:115c:a1e0::/48
  lan       everything else

Access rules for every non-public route:
  1. A valid service token (Authorization: Bearer <AIOS_SERVICE_TOKEN>) always passes. Used by the
     HMI bridge, the watchdog and other internal callers.
  2. If a PIN is configured, everyone else needs a valid session cookie (PBKDF2 PIN login).
  3. If no PIN is configured: loopback + tailnet pass; LAN peers pass only when
     AIOS_COCKPIT_LAN_POLICY=open. Default policy is "pin" -> LAN peers are locked until a PIN is set
     from the tailnet/localhost (Ops page -> Security).

Sessions are persisted (hashed) so restarts do not log everyone out. Login attempts are rate limited.
"""

from __future__ import annotations

import hashlib
import hmac
import http.cookies
import ipaddress
import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

PERSONA_DIR = Path(os.environ.get("AIOS_GROK_PERSONA_DIR", "/mnt/nvme-fast/scratch/grok_persona"))
PIN_FILE = PERSONA_DIR / "pin.json"
SESSIONS_FILE = PERSONA_DIR / "sessions.json"
COOKIE_NAME = "aios_session"
SESSION_TTL = 30 * 86400
LAN_POLICY = os.environ.get("AIOS_COCKPIT_LAN_POLICY", "open").strip().lower()  # open | pin
SERVICE_TOKEN = os.environ.get("AIOS_SERVICE_TOKEN", "").strip()

_TAILNET_V4 = ipaddress.ip_network("100.64.0.0/10")
_TAILNET_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")

_lock = threading.Lock()
_sessions: dict[str, float] | None = None  # sha256(token) -> expiry epoch
_fail: dict[str, list[float]] = {}

LOGIN_MAX_FAILS = 5
LOGIN_WINDOW_SEC = 300


# ---------------------------------------------------------------- helpers


def chmod_private(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _h(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def trust_tier(peer: str) -> str:
    try:
        ip = ipaddress.ip_address(peer.split("%", 1)[0])
    except ValueError:
        return "lan"
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return "loopback"
    if (ip.version == 4 and ip in _TAILNET_V4) or (ip.version == 6 and ip in _TAILNET_V6):
        return "tailnet"
    return "lan"


# ---------------------------------------------------------------- PIN


def read_pin_cfg() -> dict[str, Any]:
    if not PIN_FILE.is_file():
        return {"enabled": False}
    try:
        return json.loads(PIN_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"enabled": False}


def pin_enabled() -> bool:
    return bool(read_pin_cfg().get("enabled"))


def _hash_pin(pin: str, salt_hex: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), bytes.fromhex(salt_hex), 120_000).hex()


def verify_pin(pin: str) -> bool:
    cfg = read_pin_cfg()
    if not cfg.get("enabled"):
        return True
    salt, expected = str(cfg.get("salt") or ""), str(cfg.get("hash") or "")
    if not salt or not expected:
        return False
    return hmac.compare_digest(_hash_pin((pin or "").strip(), salt), expected)


def set_pin(pin: str) -> dict[str, Any]:
    PERSONA_DIR.mkdir(parents=True, exist_ok=True)
    clean = (pin or "").strip()
    if not clean:
        if PIN_FILE.is_file():
            PIN_FILE.unlink()
        _clear_sessions()
        return {"ok": True, "pin_enabled": False}
    if len(clean) < 4 or len(clean) > 24:
        return {"ok": False, "error": "PIN must be 4-24 characters"}
    salt = secrets.token_hex(16)
    PIN_FILE.write_text(json.dumps({"enabled": True, "salt": salt, "hash": _hash_pin(clean, salt)}, indent=2) + "\n", encoding="utf-8")
    chmod_private(PIN_FILE)
    _clear_sessions()
    return {"ok": True, "pin_enabled": True}


# ---------------------------------------------------------------- sessions (persisted, hashed)


def _load_sessions() -> dict[str, float]:
    global _sessions
    if _sessions is None:
        try:
            raw = json.loads(SESSIONS_FILE.read_text(encoding="utf-8"))
            _sessions = {k: float(v) for k, v in raw.items()}
        except Exception:
            _sessions = {}
    now = time.time()
    for k in [k for k, exp in _sessions.items() if exp < now]:
        del _sessions[k]
    return _sessions


def _save_sessions() -> None:
    try:
        PERSONA_DIR.mkdir(parents=True, exist_ok=True)
        SESSIONS_FILE.write_text(json.dumps(_sessions or {}), encoding="utf-8")
        chmod_private(SESSIONS_FILE)
    except Exception:
        pass


def _clear_sessions() -> None:
    global _sessions
    with _lock:
        _sessions = {}
        _save_sessions()


def new_session() -> str:
    tok = secrets.token_urlsafe(32)
    with _lock:
        _load_sessions()[_h(tok)] = time.time() + SESSION_TTL
        _save_sessions()
    return tok


def session_valid(token: str | None) -> bool:
    if not token:
        return False
    with _lock:
        return _h(token) in _load_sessions()


def cookie_header(token: str, secure: bool) -> str:
    return f"{COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL}" + ("; Secure" if secure else "")


# ---------------------------------------------------------------- rate limit


def login_allowed(peer: str) -> tuple[bool, int]:
    now = time.time()
    with _lock:
        recent = [t for t in _fail.get(peer, []) if now - t < LOGIN_WINDOW_SEC]
        _fail[peer] = recent
        if len(recent) >= LOGIN_MAX_FAILS:
            return False, int(LOGIN_WINDOW_SEC - (now - recent[0])) + 1
    return True, 0


def login_failed(peer: str) -> None:
    with _lock:
        _fail.setdefault(peer, []).append(time.time())


def login_ok(peer: str) -> None:
    with _lock:
        _fail.pop(peer, None)


# ---------------------------------------------------------------- request evaluation


def _service_token_from(headers: Any) -> str:
    auth = headers.get("Authorization", "") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (headers.get("X-AIOS-Token", "") or "").strip()


def session_from_headers(headers: Any) -> str | None:
    raw = headers.get("Cookie", "") or ""
    if not raw:
        return None
    jar = http.cookies.SimpleCookie()
    try:
        jar.load(raw)
    except Exception:
        return None
    m = jar.get(COOKIE_NAME)
    return m.value if m else None


def evaluate(peer: str, headers: Any) -> dict[str, Any]:
    """Return {authorized, via, tier, pin_enabled, locked_reason}."""
    tier = trust_tier(peer)
    token = _service_token_from(headers)
    if SERVICE_TOKEN and token and hmac.compare_digest(token, SERVICE_TOKEN):
        return {"authorized": True, "via": "service-token", "tier": tier, "pin_enabled": pin_enabled(), "locked_reason": ""}
    pin_on = pin_enabled()
    if pin_on:
        ok = session_valid(session_from_headers(headers))
        return {"authorized": ok, "via": "session" if ok else "", "tier": tier, "pin_enabled": True, "locked_reason": "" if ok else "PIN required"}
    if tier in ("loopback", "tailnet"):
        return {"authorized": True, "via": f"trust:{tier}", "tier": tier, "pin_enabled": False, "locked_reason": ""}
    if LAN_POLICY == "open":
        return {"authorized": True, "via": "policy:open", "tier": tier, "pin_enabled": False, "locked_reason": ""}
    return {
        "authorized": False,
        "via": "",
        "tier": tier,
        "pin_enabled": False,
        "locked_reason": "LAN access is locked: set a PIN from localhost or the tailnet (Ops -> Security), or set AIOS_COCKPIT_LAN_POLICY=open",
    }
