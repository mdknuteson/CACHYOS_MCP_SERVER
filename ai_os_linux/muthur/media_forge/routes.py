"""USCSS Nostromo // MU-TH-UR 6000 — Deck 10 — Visual Forge: Favorites, Workflows, Upload Ref & Venice/Grok Media Generation."""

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


# ==================== FAVORITES ====================


def _read_favorites() -> list[str]:
    if not FAVORITES_FILE.is_file():
        return []
    try:
        data = json.loads(FAVORITES_FILE.read_text(encoding="utf-8"))
        return [str(x) for x in data if isinstance(x, str)] if isinstance(data, list) else []
    except Exception:
        return []


def _toggle_favorite(path_str: str) -> dict[str, Any]:
    aios_grok_archive.ensure_persona_dir()
    p = (path_str or "").strip()
    if not p:
        return {"ok": False, "error": "path required"}
    favs = _read_favorites()
    if p in favs:
        favs = [x for x in favs if x != p]
        liked = False
    else:
        favs.insert(0, p)
        liked = True
    FAVORITES_FILE.write_text(json.dumps(favs[:500], indent=2) + "\n", encoding="utf-8")
    aios_grok_archive.chmod_private(FAVORITES_FILE)
    return {"ok": True, "liked": liked, "favorites": favs}

# ==================== MEDIA SHOP ====================


@route("GET", "/api/media/favorites")
def r_favs(c: Ctx) -> None:
    c.json(200, {"ok": True, "favorites": _read_favorites()})


@route("POST", "/api/media/favorites")
def r_favs_toggle(c: Ctx) -> None:
    c.json(200, _toggle_favorite(str(c.body.get("path") or "")))


@route("GET", "/api/media/backends")
def r_media_backends(c: Ctx) -> None:
    c.json(200, aios_grok_media.get_backends_status())


@route("GET", "/api/media/workflows")
def r_media_workflows(c: Ctx) -> None:
    c.json(200, {"ok": True, "workflows": aios_grok_media.load_workflows_registry()})


@route("GET", "/api/media/jobs")
def r_media_jobs(c: Ctx) -> None:
    c.json(200, {"ok": True, "jobs": aios_grok_media.list_media_jobs(job_id=c.q("job_id").strip() or None, limit=c.qi("limit", 32, 1, 100))})


@route("GET", "/api/media/jobs/", prefix=True)
def r_media_job(c: Ctx) -> None:
    res = aios_grok_media.get_media_job(c.tail.strip("/"))
    c.json(200 if res.get("media_job_id") else 404, res)


@route("POST", "/api/media/jobs/", prefix=True)
def r_media_job_post(c: Ctx) -> None:
    if not c.tail.endswith("/cancel"):
        raise HttpError(404, "not found")
    c.json(200, aios_grok_media.cancel_media_job(c.tail[: -len("/cancel")].strip("/")))


@route("GET", "/api/media/file")
def r_media_file(c: Ctx) -> None:
    try:
        fp = aios_grok_media.resolve_safe_media_file(c.q("path"), avatar_root=aios_grok_archive.DEFAULT_PERSONA_DIR / "avatar")
    except ValueError as exc:
        raise HttpError(403, str(exc))
    except FileNotFoundError as exc:
        raise HttpError(404, str(exc))
    mime, _ = mimetypes.guess_type(str(fp))
    c.h.send_file(fp, mime or "application/octet-stream", {"Cache-Control": "no-store"})


@route("POST", "/api/media/upload_ref")
def r_media_upload_ref(c: Ctx) -> None:
    try:
        c.json(200, aios_grok_archive.save_uploaded_ref(_decode_b64_image(str(c.body.get("image_b64") or "")), filename=str(c.body.get("filename") or "upload.png")))
    except Exception as exc:
        raise HttpError(400, str(exc))


@route("POST", "/api/media/generate")
def r_media_generate(c: Ctx) -> None:
    body = c.body
    try:
        prompt = str(body.get("prompt") or "").strip()
        kind = str(body.get("kind") or "image").strip().lower()
        refs = list(body.get("refs") or []) if isinstance(body.get("refs"), list) else []
        av_char = aios_grok_archive.get_avatar_info(slot="persona")
        av_user = aios_grok_archive.get_avatar_info(slot="user")
        if bool(body.get("use_self_ref", False)) and av_char.get("has_avatar") and av_char.get("path") not in refs:
            refs.insert(0, av_char["path"])
        if bool(body.get("use_user_ref", False)) and av_user.get("has_avatar") and av_user.get("path") not in refs:
            refs.append(av_user["path"])
        if bool(body.get("direct_prompt", False)):
            prompt = aios_grok_archive.direct_visual_prompt(
                user_message="Draw this scene faithfully",
                assistant_reply=prompt,
                char_bio=str(av_char.get("visual_bio") or ""),
                user_bio=str(av_user.get("visual_bio") or ""),
                has_self_ref=bool(av_char.get("has_avatar") and av_char.get("path") in refs),
                has_user_ref=bool(av_user.get("has_avatar") and av_user.get("path") in refs),
            )
        wf = body.get("workflow") or None
        if not wf:
            wf = ("venice_i2v" if refs else "venice_txt2vid") if kind == "video" else ("venice_qwen_edit" if refs else "venice_lustify")
        res = aios_grok_media.enqueue_media_job(
            prompt=prompt,
            kind=kind,
            backend=str(body.get("backend") or "venice"),
            workflow_id=wf,
            job_id=str(body.get("job_id") or "studio-gallery"),
            gloves="on",
            negative=str(body.get("negative") or ""),
            seed=body.get("seed"),
            aspect_ratio=body.get("aspect_ratio") or None,
            refs=refs,
            sync=False,
        )
        attach_mid = str(body.get("attach_msg_id") or "").strip()
        if attach_mid and res.get("media_job_id"):
            aios_grok_archive.attach_media_to_message(attach_mid, res)
        c.json(200, res)
    except Exception as exc:
        raise HttpError(400, str(exc))
