"""USCSS Nostromo // MU-TH-UR 6000 — Deck 08 — External Sensors: CrowPanel 7.0 HMI & Galaxy Note 4 Eye."""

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


HMI_CTRL_URL = "http://127.0.0.1:5002"
HMI_FRAME_FILE = Path("/mnt/nvme-fast/scratch/aios_hmi_frame.jpg")
EYE_BASE_URL = os.environ.get("AIOS_EYE_URL", "http://192.168.8.229:8120").rstrip("/")
EYE_APK_PATH = AI_OS_DIR / "android" / "aios-eye" / "build" / "aios-eye.apk"


_EYE_DOWN_UNTIL = 0.0  # circuit breaker: after a failure, fail fast for a few seconds instead of blocking threads


def _eye_down_response() -> tuple[int, str, bytes]:
    return 503, "application/json; charset=utf-8", json.dumps({"ok": False, "error": "Note 4 Eye unreachable (retrying shortly)"}).encode("utf-8")


def _proxy_eye_get(subpath: str, timeout: float = 3.0) -> tuple[int, str, bytes]:
    global _EYE_DOWN_UNTIL
    if time.time() < float(get_compat_attr("_EYE_DOWN_UNTIL", _EYE_DOWN_UNTIL)):
        return _eye_down_response()
    try:
        with urllib.request.urlopen(f"{EYE_BASE_URL}{subpath}", timeout=timeout) as resp:
            ctype = resp.headers.get("Content-Type") or "application/octet-stream"
            return resp.status, ctype, resp.read()
    except Exception as exc:
        _EYE_DOWN_UNTIL = time.time() + 8.0
        return 503, "application/json; charset=utf-8", json.dumps({"ok": False, "error": f"Note 4 Eye unreachable: {exc}"}).encode("utf-8")


def _proxy_eye_post(subpath: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    global _EYE_DOWN_UNTIL
    if time.time() < float(get_compat_attr("_EYE_DOWN_UNTIL", _EYE_DOWN_UNTIL)):
        return 503, {"ok": False, "error": "Note 4 Eye unreachable (retrying shortly)"}
    try:
        qs = ""
        if subpath == "/cam" and "id" in payload:
            qs = f"?id={int(payload['id'])}"
        elif subpath == "/torch" and "on" in payload:
            qs = f"?on={'1' if payload['on'] else '0'}"
        elif subpath == "/vibrate" and "ms" in payload:
            qs = f"?ms={int(payload['ms'])}"
        req = urllib.request.Request(
            f"{EYE_BASE_URL}{subpath}{qs}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=6.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        _EYE_DOWN_UNTIL = time.time() + 8.0
        return 503, {"ok": False, "error": f"Note 4 Eye unreachable: {exc}"}


def run_eye_vision(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Capture a live frame + sensor snapshot from Note 4 Eye, run multimodal AI vision via aios-router, and optionally speak it aloud."""
    cam_id = payload.get("cam")
    if cam_id is not None:
        _proxy_eye_post("/cam", {"id": int(cam_id)})
        time.sleep(0.45)

    st_code, _, st_raw = _proxy_eye_get("/status", timeout=4.0)
    status_obj: dict[str, Any] = {}
    if st_code == 200:
        try:
            status_obj = json.loads(st_raw.decode("utf-8", errors="replace"))
        except Exception:
            status_obj = {}

    img_code, _, jpg = _proxy_eye_get("/snap.jpg", timeout=5.0)
    if img_code != 200 or not jpg:
        return 503, {"ok": False, "error": "Note 4 Eye camera frame unavailable"}

    sensors = status_obj.get("sensors") or {}
    cam_info = status_obj.get("camera") or {}
    sensor_ctx = (
        f"Camera: CAM {cam_info.get('active_id', '?')} ({cam_info.get('facing', '?')}), "
        f"Light: {sensors.get('light_lux', '?')} lux, "
        f"Proximity: {sensors.get('proximity_cm', '?')} cm, "
        f"Barometer: {sensors.get('pressure_hpa', '?')} hPa, "
        f"Compass: {sensors.get('compass_deg', '?')} deg."
    )
    user_prompt = str(payload.get("prompt") or "Describe what you see right now clearly and concretely in 1-2 crisp sentences.").strip()
    model = str(payload.get("model") or "grok-fast").strip() or "grok-fast"
    b64 = base64.b64encode(jpg).decode("ascii")

    req_body = {
        "model": model,
        "max_tokens": int(payload.get("max_tokens") or 180),
        "temperature": 0.2,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are the visual cortex of AI_OS seeing through a dedicated Samsung Galaxy Note 4 mobile sensor node. "
                    "Be direct, concrete, and concise. Mention notable objects, people, lighting, or screen text when visible; "
                    "if the lens is covered or dark, state that plainly."
                ),
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"{user_prompt}\nLive sensor telemetry: {sensor_ctx}"},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            },
        ],
    }

    t0 = time.perf_counter()
    try:
        req = urllib.request.Request(
            ROUTER_CHAT_URL,
            data=json.dumps(req_body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30.0) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        vision_text = ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "").strip()
        used_model = str(data.get("model") or model)
        latency_ms = round((time.perf_counter() - t0) * 1000, 1)
    except Exception as exc:
        return 502, {"ok": False, "error": f"Vision router failed: {exc}", "sensors": sensors}

    spoken = False
    if bool(payload.get("speak", False)) and vision_text:
        sp_code, _ = _proxy_eye_post("/speak", {"text": vision_text[:320]})
        spoken = sp_code == 200

    return 200, {
        "ok": True,
        "vision": vision_text,
        "model": used_model,
        "latency_ms": latency_ms,
        "spoken": spoken,
        "frame_bytes": len(jpg),
        "camera": cam_info,
        "sensors": sensors,
    }


def _proxy_hmi_post(subpath: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    try:
        req = urllib.request.Request(
            f"{HMI_CTRL_URL}{subpath}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8", errors="replace"))
        except Exception:
            return exc.code, {"ok": False, "error": str(exc)}
    except Exception as exc:
        return 503, {"ok": False, "error": f"HMI bridge unreachable: {exc}"}


def get_hmi_status() -> dict[str, Any]:
    if not HMI_STATE_FILE.is_file():
        return {"ok": True, "connected": False, "detail": "aios-hmi.service state not yet written"}
    try:
        data = json.loads(HMI_STATE_FILE.read_text(encoding="utf-8"))
        return {"ok": True, **data}
    except Exception as exc:
        return {"ok": False, "connected": False, "error": str(exc)}

# ==================== HMI + EYE PROXIES ====================


@route("GET", "/api/hmi/status")
def r_hmi_status(c: Ctx) -> None:
    c.json(200, get_hmi_status())


@route("GET", "/api/hmi/frame.jpg")
def r_hmi_frame(c: Ctx) -> None:
    jpg_bytes: bytes | None = None
    try:
        with urllib.request.urlopen(f"{HMI_CTRL_URL}/frame.jpg", timeout=2.0) as resp:
            if resp.status == 200:
                jpg_bytes = resp.read()
    except Exception:
        if HMI_FRAME_FILE.is_file():
            jpg_bytes = HMI_FRAME_FILE.read_bytes()
    if not jpg_bytes:
        raise HttpError(404, "No HMI frame available")
    c.h.send_bytes(200, "image/jpeg", jpg_bytes, {"Cache-Control": "no-store"})


@route("GET", "/api/eye/status")
def r_eye_status(c: Ctx) -> None:
    code, ctype, raw = _proxy_eye_get("/status", timeout=2.5)
    c.h.send_bytes(code, ctype, raw, {"Cache-Control": "no-store"})


@route("GET", "/api/eye/snap.jpg")
def r_eye_snap(c: Ctx) -> None:
    code, ctype, raw = _proxy_eye_get("/snap.jpg", timeout=3.0)
    c.h.send_bytes(code, ctype, raw, {"Cache-Control": "no-store"})


@route("GET", "/api/eye/ota.apk")
def r_eye_ota(c: Ctx) -> None:
    apk_path = Path(get_compat_attr("EYE_APK_PATH", EYE_APK_PATH))
    if not apk_path.is_file():
        raise HttpError(404, "aios-eye.apk not built")
    c.h.send_file(apk_path, "application/vnd.android.package-archive", {"Cache-Control": "no-store"})


@route("POST", "/api/eye/see")
def r_eye_see(c: Ctx) -> None:
    code, res = run_eye_vision(c.body)
    c.json(code, res)


def _eye_post(c: Ctx) -> None:
    code, res = _proxy_eye_post(c.path[len("/api/eye"):], c.body)
    c.json(code, res)


for _p in ("/api/eye/cam", "/api/eye/torch", "/api/eye/speak", "/api/eye/vibrate", "/api/eye/ir"):
    route("POST", _p)(_eye_post)


def _hmi_post(c: Ctx) -> None:
    code, res = _proxy_hmi_post(c.path[len("/api/hmi"):], c.body)
    c.json(code, res)


for _p in ("/api/hmi/touch", "/api/hmi/brightness", "/api/hmi/page", "/api/hmi/chat"):
    route("POST", _p)(_hmi_post)
