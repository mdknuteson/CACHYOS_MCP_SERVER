"""USCSS Nostromo // MU-TH-UR 6000 — Deck 09 — Crew Studio: Companion Chat, Personal Mind, Personas, Avatars, Stones & Voice."""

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
from muthur.comms.routes import _proxy_agy_json, _router_provider_health, run_antigravity_chat


def grok_cli_bin() -> Path | None:
    if GROK_BIN.is_file():
        return GROK_BIN
    found = shutil.which("grok")
    return Path(found) if found else None

def load_chat_models() -> list[dict[str, Any]]:
    models: list[dict[str, Any]] = [
        {"id": "auto", "label": "Auto (Venice DeepSeek v4.1 Uncensored Fast)", "backend": "router", "ready": True},
        {"id": "venice", "label": "Venice Uncensored 1.2", "backend": "router", "ready": True},
        {"id": "venice-rp", "label": "Venice Uncensored Roleplay", "backend": "router", "ready": True},
        {"id": "venice-code", "label": "Venice Code (DeepSeek v4 Pro)", "backend": "router", "ready": True},
        {"id": "venice-cloud", "label": "Venice Max (Qwen 4 Max)", "backend": "router", "ready": True},
        {"id": "grok-fast", "label": "xAI Grok 4.20 Fast (109 t/s)", "backend": "router", "ready": True},
        {"id": "grok", "label": "xAI Grok 4.6", "backend": "router", "ready": True},
        {"id": "deep", "label": "xAI Grok 4.7 Deep", "backend": "router", "ready": True},
        {"id": "local", "label": "Local MoE (qwen3:30b-a3b offline)", "backend": "router", "ready": True},
    ]
    seen = {m["id"] for m in models}
    router_health = _router_provider_health()
    if ROUTER_CFG.is_file():
        cfg = json.loads(ROUTER_CFG.read_text(encoding="utf-8"))
        routes = cfg.get("routes") or {}
        prov_map = {str(p.get("name")): p for p in (cfg.get("providers") or [])}
        for rid, plist in routes.items():
            if rid in seen or rid.startswith("vision-"):
                continue
            first = (plist or [None])[0]
            h = router_health.get(str(first)) or {}
            pmeta = prov_map.get(str(first)) or {}
            is_ready = str(h.get("status") or "") in ("ready", "key_ready") or bool(pmeta.get("local"))
            if is_ready:
                seen.add(rid)
                mname = str(pmeta.get("model") or rid)
                models.append({"id": rid, "label": f"{rid} ({mname})", "backend": "router", "ready": True})

    # Dynamically include Antigravity agent engines (Gemini agy + Cursor) whenever ready
    agy_code, agy_data = _proxy_agy_json("GET", "/api/engines", timeout=2.0)
    if agy_code == 200 and isinstance(agy_data.get("engines"), dict):
        engs = agy_data["engines"]
        if engs.get("gemini", {}).get("ready"):
            models.append({"id": "agy:gemini", "label": "Antigravity Agent (Gemini / agy)", "backend": "antigravity", "ready": True})
        if engs.get("cursor", {}).get("ready"):
            cmod = engs["cursor"].get("default_model") or "composer-2.5"
            models.append({"id": "agy:cursor", "label": f"Antigravity Cursor Agent ({cmod})", "backend": "antigravity", "ready": True})

    for pid, plabel in (
        ("personal:auto", "Personal Mind (Auto — Uncensored Fast)"),
        ("personal:venice", "Personal Mind (Venice Uncensored 1.2)"),
        ("personal:venice-rp", "Personal Mind (Venice Uncensored RP)"),
        ("personal:venice-fast", "Personal Mind (DeepSeek v4.1 Uncensored)"),
        ("personal:venice-code", "Personal Mind (DeepSeek v4 Pro)"),
        ("personal:venice-cloud", "Personal Mind (Qwen 4 Max)"),
        ("personal:grok-fast", "Personal Mind (Grok 4.20 Fast)"),
        ("personal:grok", "Personal Mind (Grok 4.6)"),
        ("personal:deep", "Personal Mind (Grok 4.7 Deep)"),
        ("personal:local", "Personal Mind (Local MoE Offline)"),
    ):
        models.append({"id": pid, "label": plabel, "backend": "personal-mind", "ready": True})

    # Dynamically expose Personal Mind on any newly keyed cloud provider
    for route_id, prov_name, label in (
        ("openai", "openai-cloud", "Personal Mind (OpenAI)"),
        ("anthropic", "anthropic-cloud", "Personal Mind (Anthropic Claude)"),
        ("openrouter", "openrouter-cloud", "Personal Mind (OpenRouter)"),
        ("gemini", "gemini-cloud", "Personal Mind (Gemini API)"),
    ):
        if str((router_health.get(prov_name) or {}).get("status") or "") in ("ready", "key_ready"):
            models.append({"id": f"personal:{route_id}", "label": label, "backend": "personal-mind", "ready": True})

    if grok_cli_bin():
        models.append({"id": "grok-build", "label": "Grok Build CLI (official xAI)", "backend": "grok-cli", "ready": True})
    return models


def run_grok_build_cli(prompt: str) -> dict[str, Any]:
    bin_path = grok_cli_bin()
    if not bin_path:
        return {"ok": False, "error": f"Grok CLI not found ({GROK_BIN})"}
    home = GROK_HOME if GROK_HOME.is_dir() else bin_path.resolve().parent.parent
    env = os.environ.copy()
    env["HOME"] = str(home.parent)
    env["GROK_HOME"] = str(home)
    env["PATH"] = f"{bin_path.parent}:{env.get('PATH', '')}"
    try:
        proc = subprocess.run(
            [str(bin_path), "-p", prompt, "--output-format", "plain", "--max-turns", "1"],
            capture_output=True, text=True, timeout=300, env=env, cwd=str(AI_OS_DIR),
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Grok CLI timed out (300s)"}
    if proc.returncode != 0:
        return {"ok": False, "error": ((proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}")[:2000]}
    return {"ok": True, "model": "grok-build", "text": (proc.stdout or "").strip(), "backend": "grok-cli"}


def router_chat(prompt: str, route: str, max_tokens: int = 1024) -> dict[str, Any]:
    req = urllib.request.Request(
        ROUTER_CHAT_URL,
        data=json.dumps({"model": route, "max_tokens": max_tokens, "messages": [{"role": "user", "content": prompt}]}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return {"ok": True, "model": data.get("model") or route, "text": data["choices"][0]["message"]["content"], "backend": "router", "route": route}

# ==================== CHAT ====================


@route("GET", "/api/chat/models")
def r_chat_models(c: Ctx) -> None:
    c.json(200, load_chat_models())


@route("POST", "/api/chat/stream")
def r_chat_stream(c: Ctx) -> None:
    body = c.body
    prompt = (body.get("prompt") or "").strip()
    if not prompt:
        raise HttpError(400, "prompt required")
    h = c.h
    h.send_response(200)
    h.send_header("Content-Type", "text/event-stream; charset=utf-8")
    h.send_header("Cache-Control", "no-cache")
    h.send_header("X-Accel-Buffering", "no")
    h.send_header("Connection", "close")
    h.end_headers()
    h.close_connection = True
    try:
        for ev in aios_grok_archive.stream_chat(
            message=prompt,
            conv_id=(body.get("conv_id") or "ginger-main").strip(),
            route=(body.get("model") or "personal:auto").strip(),
            job_id=(body.get("job_id") or "").strip() or None,
            max_tokens=int(body.get("max_tokens") or 1024),
            extra_refs=body.get("extra_refs") or [],
            use_user_ref=bool(body.get("use_user_ref", True)),
        ):
            h.wfile.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8"))
            h.wfile.flush()
    except (BrokenPipeError, ConnectionResetError):
        pass
    except Exception as exc:
        try:
            h.wfile.write(f"data: {json.dumps({'type': 'error', 'error': str(exc)})}\n\n".encode("utf-8"))
            h.wfile.flush()
        except Exception:
            pass


@route("POST", "/api/chat")
def r_chat(c: Ctx) -> None:
    body = c.body
    prompt = (body.get("prompt") or "").strip()
    model = (body.get("model") or "auto").strip()
    if not prompt:
        raise HttpError(400, "prompt required")
    try:
        if model == "grok-build":
            payload = run_grok_build_cli(prompt)
        elif model.startswith("agy:"):
            payload = run_antigravity_chat(prompt, model, workspace=str(body.get("workspace") or AI_OS_DIR))
        elif model.startswith("personal:"):
            r = aios_grok_archive.chat(
                message=prompt,
                conv_id=(body.get("conv_id") or "ginger-main").strip(),
                route=model,
                job_id=(body.get("job_id") or "").strip() or None,
                max_tokens=int(body.get("max_tokens") or 1024),
            )
            payload = {"ok": True, "text": r.get("reply") or "", **r}
        else:
            payload = router_chat(prompt, model, max_tokens=int(body.get("max_tokens") or 1024))
        c.json(200 if payload.get("ok") else 502, payload)
    except Exception as exc:
        c.json(502, {"ok": False, "error": str(exc)})


@route("POST", "/v1/chat/completions")
def r_v1_chat(c: Ctx) -> None:
    body = c.body
    msgs = body.get("messages") or []
    u_msg = next((m.get("content") for m in reversed(msgs) if m.get("role") == "user"), "")
    res = aios_grok_archive.chat(
        message=str(u_msg or ""),
        conv_id=str(body.get("conv_id") or "openai-api"),
        route=str(body.get("model") or "personal:auto"),
        max_tokens=int(body.get("max_tokens") or 1024),
    )
    c.json(200, {
        "id": f"chatcmpl-{res.get('msg_id') or 'aios'}",
        "object": "chat.completion",
        "model": res.get("model"),
        "choices": [{"index": 0, "message": {"role": "assistant", "content": res.get("reply") or ""}, "finish_reason": "stop"}],
        "aios_meta": res,
    })


# ==================== PERSONAL MIND ====================


@route("GET", "/api/personal/status")
def r_personal_status(c: Ctx) -> None:
    c.json(200, {"service": "aios-cockpit-v3", **aios_grok_archive.get_stats()})


@route("GET", "/api/personal/conversations")
def r_personal_convs(c: Ctx) -> None:
    c.json(200, {"ok": True, "conversations": aios_grok_archive.list_recent_conversations(limit=c.qi("limit", 30, 1, 500), source=c.q("source").strip() or None)})


@route("GET", "/api/personal/conversations/", prefix=True)
def r_personal_conv(c: Ctx) -> None:
    cid = urllib.parse.unquote(c.tail.strip("/"))
    c.json(200, aios_grok_archive.get_conversation_messages(cid, limit=c.qi("limit", 60, 1, 1000)))


@route("GET", "/api/personal/personas")
def r_personas(c: Ctx) -> None:
    c.json(200, aios_grok_archive.list_personas())


@route("GET", "/api/personal/personas/prompt")
def r_persona_prompt(c: Ctx) -> None:
    pid = c.q("id").strip().lower()
    avail = {p["id"]: p for p in aios_grok_archive.list_personas()["personas"]}
    target = avail.get(pid) if pid else None
    if target and Path(target["path"]).is_file():
        c.json(200, {"ok": True, "id": target["id"], "prompt": Path(target["path"]).read_text(encoding="utf-8")})
    else:
        p_txt, _, _ = aios_grok_archive.load_mind_layers()
        c.json(200, {"ok": True, "id": aios_grok_archive.list_personas().get("active"), "prompt": p_txt})


@route("POST", "/api/personal/personas")
def r_personas_set(c: Ctx) -> None:
    try:
        c.json(200, aios_grok_archive.set_active_persona(str(c.body.get("active") or c.body.get("name") or "")))
    except ValueError as exc:
        raise HttpError(400, str(exc))


@route("POST", "/api/personal/personas/edit")
def r_personas_edit(c: Ctx) -> None:
    body = c.body
    try:
        res = aios_grok_archive.save_persona_pack(
            persona_id=str(body.get("persona_id") or ""),
            prompt_text=body.get("prompt_text"),
            visual_bio=body.get("visual_bio"),
            default_motor=body.get("default_motor"),
        )
        if body.get("user_bio") is not None:
            aios_grok_archive.update_avatar_bio(str(body.get("user_bio") or ""), slot="user")
        c.json(200, res)
    except Exception as exc:
        raise HttpError(400, str(exc))


@route("GET", "/api/personal/bruder-up")
def r_bruder_up_status(c: Ctx) -> None:
    include_content = c.q("content", "0") in ("1", "true", "yes")
    boot = aios_grok_archive.load_bruder_boot_stones(sync_drive=False, include_content=include_content)
    c.json(
        200,
        {
            "ok": True,
            "active_persona": aios_grok_archive.list_personas().get("active"),
            "missing_slots": [s for s in boot["missing_slots"] if s != "running_memory"],
            "stones": boot["stones"],
        },
    )


@route("POST", "/api/personal/bruder-up")
def r_bruder_up(c: Ctx) -> None:
    body = c.body
    try:
        res = aios_grok_archive.bruder_up(
            strike_note=str(body.get("strike_note") or ""),
            activate_persona=bool(body.get("activate_persona", True)),
            sync_drive=bool(body.get("sync_drive", True)),
            include_content=bool(body.get("include_content", False)),
        )
        c.json(200, res)
    except Exception as exc:
        raise HttpError(400, str(exc))


@route("GET", "/api/personal/avatar")
def r_avatar_info(c: Ctx) -> None:
    c.json(200, aios_grok_archive.get_avatar_info(persona_id=c.q("persona_id").strip().lower() or None, slot=c.q("slot", "persona").strip().lower()))


@route("GET", "/api/personal/avatar/file")
def r_avatar_file(c: Ctx) -> None:
    want_thumb = c.q("thumb", "0") in ("1", "true", "yes")
    av = aios_grok_archive.get_avatar_info(persona_id=c.q("persona_id").strip().lower() or None, slot=c.q("slot", "persona").strip().lower())
    raw_p = (av.get("thumb") if (want_thumb and av.get("thumb")) else av.get("path")) or ""
    if not raw_p:
        raise HttpError(404, "No avatar set")
    try:
        fp = aios_grok_media.resolve_safe_media_file(raw_p, avatar_root=aios_grok_archive.DEFAULT_PERSONA_DIR / "avatar")
    except (ValueError, FileNotFoundError) as exc:
        raise HttpError(404, str(exc))
    mime, _ = mimetypes.guess_type(str(fp))
    c.h.send_file(fp, mime or "image/png", {"Cache-Control": "no-store"})


@route("POST", "/api/personal/avatar")
def r_avatar_set(c: Ctx) -> None:
    body = c.body
    try:
        bio = body.get("visual_bio")
        res = aios_grok_archive.save_avatar(
            _decode_b64_image(str(body.get("image_b64") or "")),
            filename=str(body.get("filename") or "self.png"),
            visual_bio=str(bio) if bio is not None else None,
            persona_id=str(body.get("persona_id") or "").strip().lower() or None,
            slot=str(body.get("slot") or "persona").strip().lower(),
        )
        c.json(200, res)
    except Exception as exc:
        raise HttpError(400, str(exc))


@route("DELETE", "/api/personal/avatar")
def r_avatar_clear(c: Ctx) -> None:
    c.json(200, aios_grok_archive.clear_avatar(persona_id=c.q("persona_id").strip().lower() or None, slot=c.q("slot", "persona").strip().lower()))


@route("GET", "/api/personal/stones")
def r_stones(c: Ctx) -> None:
    name = c.q("name").strip()
    if not name:
        c.json(200, {"ok": True, "stones": aios_grok_archive.list_stones()})
        return
    try:
        res = aios_grok_archive.read_stone(name)
    except ValueError as exc:
        raise HttpError(400, str(exc))
    c.json(200 if res.get("ok") else 404, res)


@route("POST", "/api/personal/stones")
def r_stones_write(c: Ctx) -> None:
    try:
        c.json(200, aios_grok_archive.write_stone(str(c.body.get("name") or ""), str(c.body.get("content") or ""), append=bool(c.body.get("append", False))))
    except Exception as exc:
        raise HttpError(400, str(exc))


@route("POST", "/api/personal/stones/sync")
def r_stones_sync(c: Ctx) -> None:
    c.json(200, aios_grok_archive.sync_stones(direction=str(c.body.get("direction") or "both")))


@route("POST", "/api/personal/search")
def r_personal_search(c: Ctx) -> None:
    body = c.body
    hits = aios_grok_archive.search_history(str(body.get("query") or ""), top=int(body.get("top") or 8), project=body.get("project") or None)
    c.json(200, {"ok": True, "hits": hits})


@route("GET", "/api/personal/jobs")
def r_jobs(c: Ctx) -> None:
    c.json(200, {"ok": True, "jobs": aios_grok_archive.list_jobs(status=c.q("status").strip() or None)})


@route("GET", "/api/personal/jobs/", prefix=True)
def r_job(c: Ctx) -> None:
    res = aios_grok_archive.get_job(c.tail.strip("/"))
    c.json(200 if res.get("ok") else 404, res)


@route("PATCH", "/api/personal/jobs/", prefix=True)
def r_job_update(c: Ctx) -> None:
    res = aios_grok_archive.update_job(c.tail.strip("/"), c.body)
    c.json(200 if res.get("ok") else 404, res)


# ==================== VOICE ====================


@route("GET", "/api/voice/status")
def r_voice_status(c: Ctx) -> None:
    c.json(200, aios_voice.voice_status())


@route("POST", "/api/voice/tts")
def r_tts(c: Ctx) -> None:
    body = c.body
    try:
        wav_bytes, meta = aios_voice.synthesize_wav(
            text=str(body.get("text") or ""),
            voice=str(body.get("voice") or aios_voice.DEFAULT_VOICE),
            speed=float(body.get("speed") or 0.96),
        )
    except Exception as exc:
        raise HttpError(400, str(exc))
    c.h.send_bytes(200, "audio/wav", wav_bytes, {"Cache-Control": "no-store", "X-Voice-Id": str(meta.get("voice") or ""), "X-Voice-Ms": str(meta.get("elapsed_ms") or "")})


@route("POST", "/api/voice/stt")
def r_stt(c: Ctx) -> None:
    try:
        c.json(200, aios_voice.transcribe_audio(_decode_b64_image(str(c.body.get("audio_b64") or "")), filename=str(c.body.get("filename") or "mic.webm")))
    except Exception as exc:
        raise HttpError(400, str(exc))
