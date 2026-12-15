"""USCSS Nostromo // MU-TH-UR 6000 — Deck 07 — Habitat Systems: Google Home, Matter Fabric & Orchestrator."""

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


# ==================== GOOGLE HOME MATTER INTERFACE & ORCHESTRATOR ====================


@route("GET", "/api/home/tts/", public=True, prefix=True)
def r_home_tts_clip(c: Ctx) -> None:
    fp = aios_home_orchestrator.get_orchestrator().get_tts_clip_path(c.tail)
    if not fp:
        raise HttpError(404, "TTS clip not found")
    c.h.send_bytes(200, "audio/wav", fp.read_bytes(), {"Cache-Control": "no-store"})


@route("GET", "/api/home/status")
def r_home_status(c: Ctx) -> None:
    force = c.q("force", "0") in ("1", "true", "yes")
    eureka = c.q("eureka", "0") in ("1", "true", "yes")
    c.json(200, aios_home_orchestrator.get_orchestrator().get_status(force_discover=force, probe_eureka=eureka))


@route("GET", "/api/home/discover")
def r_home_discover(c: Ctx) -> None:
    eureka = c.q("eureka", "0") in ("1", "true", "yes")
    c.json(200, aios_home_orchestrator.get_orchestrator().discover(force=True, probe_eureka=eureka))


@route("GET", "/api/home/bonjour")
def r_home_bonjour(c: Ctx) -> None:
    c.json(200, aios_home_orchestrator.list_bonjour_services())


@route("POST", "/api/home/cast/status")
def r_home_cast_status(c: Ctx) -> None:
    res = aios_home_orchestrator.get_orchestrator().cast_action("status", str(c.body.get("target") or ""))
    c.json(200 if res.get("ok") else 400, res)


@route("POST", "/api/home/cast/volume")
def r_home_cast_volume(c: Ctx) -> None:
    body = c.body
    res = aios_home_orchestrator.get_orchestrator().cast_action(
        "volume",
        str(body.get("target") or ""),
        level=body.get("level"),
        muted=body.get("muted"),
    )
    c.json(200 if res.get("ok") else 400, res)


@route("POST", "/api/home/cast/stop")
def r_home_cast_stop(c: Ctx) -> None:
    res = aios_home_orchestrator.get_orchestrator().cast_action("stop", str(c.body.get("target") or ""))
    c.json(200 if res.get("ok") else 400, res)


@route("POST", "/api/home/cast/speak")
def r_home_cast_speak(c: Ctx) -> None:
    body = c.body
    res = aios_home_orchestrator.get_orchestrator().cast_action(
        "speak",
        str(body.get("target") or ""),
        text=str(body.get("text") or ""),
        voice=str(body.get("voice") or ""),
        speed=float(body.get("speed") or 0.96),
    )
    c.json(200 if res.get("ok") else 400, res)


@route("POST", "/api/home/cast/media")
def r_home_cast_media(c: Ctx) -> None:
    body = c.body
    res = aios_home_orchestrator.get_orchestrator().cast_action(
        "play_media",
        str(body.get("target") or ""),
        url=str(body.get("url") or ""),
        content_type=str(body.get("content_type") or "audio/wav"),
        title=str(body.get("title") or "AI_OS Audio"),
    )
    c.json(200 if res.get("ok") else 400, res)


@route("POST", "/api/home/matter/decode")
def r_home_matter_decode(c: Ctx) -> None:
    res = aios_home_orchestrator.get_orchestrator().matter_decode(str(c.body.get("code") or ""))
    c.json(200 if res.get("ok") else 400, res)


@route("POST", "/api/home/matter/command")
def r_home_matter_cmd(c: Ctx) -> None:
    body = c.body
    res = aios_home_orchestrator.get_orchestrator().matter_command(
        str(body.get("node_id") or ""),
        str(body.get("cluster") or "onoff"),
        str(body.get("command") or "toggle"),
        body.get("args") if isinstance(body.get("args"), dict) else None,
    )
    c.json(200 if res.get("ok") else 400, res)


@route("GET", "/api/home/scenes")
def r_home_scenes_get(c: Ctx) -> None:
    c.json(200, {"ok": True, "scenes": aios_home_orchestrator.get_orchestrator().list_scenes()})


@route("POST", "/api/home/scenes")
def r_home_scenes_post(c: Ctx) -> None:
    res = aios_home_orchestrator.get_orchestrator().upsert_scene(c.body)
    c.json(200 if res.get("ok") else 400, res)


@route("DELETE", "/api/home/scenes")
def r_home_scenes_del(c: Ctx) -> None:
    sid = c.q("id", "").strip()
    res = aios_home_orchestrator.get_orchestrator().delete_scene(sid)
    c.json(200 if res.get("ok") else 404, res)


@route("POST", "/api/home/scenes/run")
def r_home_scenes_run(c: Ctx) -> None:
    body = c.body
    sid = str(body.get("id") or body.get("scene_id") or "").strip()
    overrides = body.get("overrides") if isinstance(body.get("overrides"), dict) else None
    res = aios_home_orchestrator.get_orchestrator().run_scene(sid, overrides=overrides)
    c.json(200 if res.get("ok") else 400, res)


@route("GET", "/api/home/triggers")
def r_home_triggers_get(c: Ctx) -> None:
    c.json(200, {"ok": True, "triggers": aios_home_orchestrator.get_orchestrator().list_midi_triggers()})


@route("POST", "/api/home/triggers")
def r_home_triggers_post(c: Ctx) -> None:
    body = c.body
    tid = str(body.get("id") or "").strip()
    res = aios_home_orchestrator.get_orchestrator().update_midi_trigger(tid, body)
    c.json(200 if res.get("ok") else 400, res)


@route("POST", "/api/home/nl")
def r_home_nl(c: Ctx) -> None:
    body = c.body
    res = aios_home_orchestrator.get_orchestrator().orchestrate_nl(
        str(body.get("prompt") or ""),
        execute=bool(body.get("execute", False)),
    )
    c.json(200 if res.get("ok") else 400, res)
