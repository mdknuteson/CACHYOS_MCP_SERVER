"""USCSS Nostromo // MU-TH-UR 6000 — Deck 05 — Science Lab: REA Reverse Engineering Console."""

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


# ==================== REA (Reverse Engineer Anything) ====================


@route("GET", "/api/rea/status")
def r_rea_status(c: Ctx) -> None:
    force = c.q("refresh", "0") in ("1", "true", "yes")
    c.json(200, aios_rea.get_status(force=force))


@route("GET", "/api/rea/commands")
def r_rea_commands(c: Ctx) -> None:
    force = c.q("refresh", "0") in ("1", "true", "yes")
    c.json(200, aios_rea.get_commands(force=force))


@route("GET", "/api/rea/history")
def r_rea_history(c: Ctx) -> None:
    c.json(200, {"ok": True, "history": aios_rea.read_history(c.qi("limit", 25, 1, 100))})


@route("POST", "/api/rea/run")
def r_rea_run(c: Ctx) -> None:
    body = c.body
    cmd = str(body.get("command") or "").strip()
    if not cmd:
        raise HttpError(400, "command required")
    try:
        res = aios_rea.run_command(
            cmd,
            target=str(body.get("target") or ""),
            extra_args=body.get("args") or "",
            timeout=int(body.get("timeout") or 120),
        )
        c.json(200, res)
    except ValueError as exc:
        raise HttpError(400, str(exc))
    except RuntimeError as exc:
        raise HttpError(429 if "busy" in str(exc) else 502, str(exc))


@route("POST", "/api/rea/browse")
def r_rea_browse(c: Ctx) -> None:
    try:
        c.json(200, aios_rea.browse_path(str(c.body.get("path") or "")))
    except ValueError as exc:
        raise HttpError(400, str(exc))
    except FileNotFoundError as exc:
        raise HttpError(404, str(exc))
    except PermissionError as exc:
        raise HttpError(403, str(exc))
