"""USCSS Nostromo // MU-TH-UR 6000 — Deck 02 — Comms Array: Antigravity Multi-LLM Hub, Bulletin Board & Shared Clipboard Bus."""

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


def _agy_console_base() -> str:
    return os.environ.get("AGY_CONSOLE_BASE", "http://127.0.0.1:8110").rstrip("/")


def _agy_console_token() -> str:
    for p in (
        Path.home() / ".config" / "antigravity-web-console" / "token",
        Path("/home/arkan/.config/antigravity-web-console/token"),
    ):
        try:
            if p.is_file():
                tok = p.read_text(encoding="utf-8").strip()
                if tok:
                    return tok
        except OSError:
            continue
    return ""


def _proxy_agy_json(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 12.0,
) -> tuple[int, dict[str, Any]]:
    tok = _agy_console_token()
    base = _agy_console_base()
    headers: dict[str, str] = {"Accept": "application/json"}
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {"ok": True})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, {"ok": False, "error": raw or f"HTTP {exc.code}"}
    except Exception as exc:
        return 502, {"ok": False, "error": f"Antigravity Console unreachable: {exc}"}


def _router_provider_health() -> dict[str, dict[str, Any]]:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8099/health", timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return {str(p.get("name")): p for p in (data.get("providers") or []) if p.get("name")}
    except Exception:
        return {}


def get_antigravity_status_payload() -> dict[str, Any]:
    """Unified multi-LLM catalog combining Antigravity Console engines + all keyed aios-router providers."""
    agy_code, agy_data = _proxy_agy_json("GET", "/api/engines", timeout=3.5)
    agy_ok = agy_code == 200 and isinstance(agy_data.get("engines"), dict)
    engines: dict[str, Any] = dict(agy_data.get("engines") or {}) if agy_ok else {}

    router_health = _router_provider_health()
    cfg = json.loads(ROUTER_CFG.read_text(encoding="utf-8")) if ROUTER_CFG.is_file() else {}
    providers_cfg = cfg.get("providers") or []

    # Live key-backed providers from aios-router (never leaks key values)
    api_providers: list[dict[str, Any]] = []
    seen_prov: set[str] = set()
    for p in providers_cfg:
        pname = str(p.get("name") or "")
        if not pname or pname in seen_prov:
            continue
        seen_prov.add(pname)
        h = router_health.get(pname) or {}
        st = str(h.get("status") or ("ready" if p.get("local") else "unknown"))
        ready = st in ("ready", "key_ready")
        api_providers.append(
            {
                "name": pname,
                "model": str(p.get("model") or ""),
                "kind": str(p.get("kind") or ""),
                "api_key_env": str(p.get("api_key_env") or ""),
                "local": bool(p.get("local")),
                "ready": ready,
                "status": st,
                "detail": str(h.get("detail") or ""),
                "tags": list(p.get("tags") or []),
            }
        )

    # Ensure engines catalog also surfaces OpenAI / Anthropic / OpenRouter even before console restart
    for ek, pname, env_name, label in (
        ("openai", "openai-cloud", "OPENAI_API_KEY", "OpenAI"),
        ("anthropic", "anthropic-cloud", "ANTHROPIC_API_KEY", "Anthropic"),
        ("openrouter", "openrouter-cloud", "OPENROUTER_API_KEY", "OpenRouter"),
    ):
        if ek not in engines:
            h = router_health.get(pname) or {}
            pc = next((x for x in providers_cfg if x.get("name") == pname), {})
            rdy = str(h.get("status") or "") in ("ready", "key_ready")
            engines[ek] = {
                "id": ek,
                "label": label,
                "kind": "router",
                "ready": rdy,
                "api_key_env": env_name,
                "detail": str(pc.get("model") or "") if rdy else f"Set {env_name} in ~/.config/aios/secrets.env",
                "route": ek,
                "routes": [{"id": ek, "label": label, "model": str(pc.get("model") or "")}],
            }

    # Flattened selectable targets for UI dropdowns
    targets: list[dict[str, Any]] = []
    if engines.get("gemini", {}).get("ready"):
        targets.append({
            "id": "agy",
            "engine": "agy",
            "route": "",
            "label": "Antigravity Agent (Gemini / agy)",
            "kind": "agent",
            "ready": True,
            "detail": engines["gemini"].get("detail") or "Antigravity agent",
        })
    if engines.get("cursor", {}).get("ready"):
        targets.append({
            "id": "cursor",
            "engine": "cursor",
            "route": "",
            "label": f"Cursor Agent ({engines['cursor'].get('default_model') or 'composer-2.5'})",
            "kind": "agent",
            "ready": True,
            "detail": engines["cursor"].get("detail") or "Cursor local agent",
        })

    seen_routes: set[str] = set()
    for ek in ("venice", "grok", "openai", "anthropic", "openrouter", "local", "auto"):
        eobj = engines.get(ek) or {}
        e_ready = bool(eobj.get("ready"))
        sub_routes = eobj.get("routes") or ([{"id": eobj.get("route") or ek, "label": eobj.get("label") or ek, "model": eobj.get("detail") or ""}] if eobj else [])
        for r in sub_routes:
            rid = str(r.get("id") or "")
            if not rid or rid in seen_routes:
                continue
            seen_routes.add(rid)
            rmodel = str(r.get("model") or "")
            rlabel = str(r.get("label") or rid)
            targets.append({
                "id": f"router:{rid}",
                "engine": "router",
                "route": rid,
                "label": f"{rlabel} ({rmodel})" if rmodel and rmodel not in rlabel else rlabel,
                "kind": "router",
                "ready": e_ready,
                "api_key_env": str(eobj.get("api_key_env") or ""),
                "detail": rmodel or str(eobj.get("detail") or ""),
            })
    if engines.get("gemini", {}).get("api_ready"):
        targets.append({
            "id": "router:gemini",
            "engine": "router",
            "route": "gemini",
            "label": f"Gemini API ({engines['gemini'].get('api_model') or 'gemini-2.5-flash'})",
            "kind": "router",
            "ready": True,
            "api_key_env": "GEMINI_API_KEY",
            "detail": str(engines["gemini"].get("api_model") or ""),
        })

    ident = aios_services.network_identity()
    ts_host = ident.get("tailnet_host") or ""
    console_url = f"https://{ts_host}/" if ts_host else _agy_console_base()
    return {
        "ok": agy_ok or bool(router_health),
        "console_online": agy_ok,
        "console_url": console_url,
        "engines": engines,
        "api_providers": api_providers,
        "targets": targets,
    }


def run_antigravity_chat(prompt: str, engine_spec: str, workspace: str = "") -> dict[str, Any]:
    """Run a one-shot turn through Antigravity Console using ANY engine/route (agy, cursor, venice, grok, openai, anthropic, openrouter, local)."""
    spec = engine_spec.removeprefix("agy:").strip()
    if spec in ("", "gemini", "agy"):
        engine, route = "agy", ""
    elif spec == "cursor":
        engine, route = "cursor", ""
    else:
        engine, route = "router", spec

    c_code, c_data = _proxy_agy_json(
        "POST",
        "/api/conversations",
        payload={
            "title": f"Cockpit: {prompt[:48]}",
            "workspace": workspace or str(AI_OS_DIR),
            "engine": engine,
            "route": route,
        },
        timeout=10.0,
    )
    if c_code not in (200, 201) or not (c_data.get("conversation") or {}).get("id"):
        return {"ok": False, "error": c_data.get("error") or f"Failed to create Antigravity conversation (HTTP {c_code})"}

    conv_id = c_data["conversation"]["id"]
    tok = _agy_console_token()
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    req = urllib.request.Request(
        f"{_agy_console_base()}/api/conversations/{conv_id}/chat",
        data=json.dumps({"prompt": prompt, "engine": engine, "route": route}).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    chunks: list[str] = []
    final_text = ""
    err_msg = ""
    try:
        with urllib.request.urlopen(req, timeout=240.0) as resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                try:
                    ev = json.loads(line[5:].strip())
                except Exception:
                    continue
                if isinstance(ev, dict):
                    if ev.get("delta"):
                        chunks.append(str(ev["delta"]))
                    elif ev.get("text") and ev.get("role") in (None, "assistant"):
                        final_text = str(ev["text"])
                    elif ev.get("content") and ev.get("type") in ("done", "final", "message"):
                        final_text = str(ev["content"])
                    elif ev.get("error"):
                        err_msg = str(ev["error"])
    except Exception as exc:
        return {"ok": False, "error": f"Antigravity stream failed: {exc}", "conv_id": conv_id}

    text = (final_text or "".join(chunks)).strip()
    if not text and not err_msg:
        # Fallback: fetch persisted assistant message from conversation record
        g_code, g_data = _proxy_agy_json("GET", f"/api/conversations/{conv_id}", timeout=8.0)
        if g_code == 200:
            for m in reversed(g_data.get("messages") or []):
                if m.get("role") == "assistant" and m.get("content"):
                    text = str(m["content"]).strip()
                    break
    if err_msg and not text:
        return {"ok": False, "error": err_msg, "conv_id": conv_id}
    return {
        "ok": True,
        "model": f"antigravity:{spec or 'agy'}",
        "text": text,
        "backend": "antigravity",
        "conv_id": conv_id,
    }

# ==================== SHARED CLIPBOARD BUS & TMUX CONSOLE BRIDGE ====================

SHARED_CLIP_FILE = Path(os.environ.get("AIOS_SHARED_CLIPBOARD", "/mnt/nvme-fast/scratch/shared_clipboard.txt"))
SHARED_CLIP_MAX = 65536


@route("GET", "/api/clipboard")
def r_clipboard_get(c: Ctx) -> None:
    import hashlib

    text = ""
    updated = 0.0
    if SHARED_CLIP_FILE.is_file():
        try:
            text = SHARED_CLIP_FILE.read_text(encoding="utf-8", errors="replace")[:SHARED_CLIP_MAX]
            updated = SHARED_CLIP_FILE.stat().st_mtime
        except OSError:
            pass
    c.json(200, {"ok": True, "text": text, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "updated_at": updated})


@route("POST", "/api/clipboard")
def r_clipboard_set(c: Ctx) -> None:
    import hashlib

    text = str(c.body.get("text") or "")[:SHARED_CLIP_MAX]
    try:
        SHARED_CLIP_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SHARED_CLIP_FILE.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(SHARED_CLIP_FILE)
        c.json(200, {"ok": True, "length": len(text), "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()})
    except OSError as exc:
        raise HttpError(500, f"clipboard write failed: {exc}")


def _proxy_console_board(method: str, suffix: str = "", payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    import urllib.error
    import urllib.request

    tok_path = Path.home() / ".config" / "antigravity-web-console" / "token"
    tok = tok_path.read_text(encoding="utf-8").strip() if tok_path.is_file() else ""
    base = os.environ.get("AGY_CONSOLE_BASE", "http://127.0.0.1:8110").rstrip("/")
    headers: dict[str, str] = {"Accept": "application/json"}
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(f"{base}/api/board/items{suffix}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, {"ok": False, "error": raw or f"HTTP {exc.code}"}
    except Exception as exc:
        return 502, {"ok": False, "error": f"Console Bulletin Board unreachable: {exc}"}


@route("GET", "/api/board/items")
def r_board_items_get(c: Ctx) -> None:
    import urllib.parse

    qs = {k: v[0] for k, v in c.qs.items() if v}
    suffix = ("?" + urllib.parse.urlencode(qs)) if qs else ""
    code, body = _proxy_console_board("GET", suffix=suffix)
    c.json(code, body)


@route("POST", "/api/board/items")
def r_board_items_post(c: Ctx) -> None:
    payload = dict(c.body or {})
    payload.setdefault("source_surface", "cockpit")
    code, body = _proxy_console_board("POST", payload=payload)
    c.json(code, body)


# ==================== ANTIGRAVITY MULTI-LLM INTEGRATION ====================


def _proxy_agy_sse(c: Ctx, target_path: str, payload: dict[str, Any]) -> None:
    """Stream SSE from Antigravity Console (127.0.0.1:8110) with server-side Bearer auth."""
    h = c.h
    tok = _agy_console_token()
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    req = urllib.request.Request(
        f"{_agy_console_base()}{target_path}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        resp = urllib.request.urlopen(req, timeout=300.0)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            c.json(exc.code, json.loads(raw))
        except Exception:
            c.json(exc.code, {"ok": False, "error": raw or f"HTTP {exc.code}"})
        return
    except Exception as exc:
        c.json(502, {"ok": False, "error": f"Antigravity Console stream unreachable: {exc}"})
        return

    h.send_response(200)
    h.send_header("Content-Type", "text/event-stream; charset=utf-8")
    h.send_header("Cache-Control", "no-cache")
    h.send_header("X-Accel-Buffering", "no")
    h.send_header("Connection", "close")
    h.end_headers()
    h.close_connection = True
    try:
        with resp:
            while True:
                line = resp.readline()
                if not line:
                    break
                h.wfile.write(line)
                h.wfile.flush()
    except (BrokenPipeError, ConnectionResetError):
        pass
    except Exception as exc:
        try:
            h.wfile.write(f"event: error\ndata: {json.dumps({'error': str(exc)})}\n\n".encode("utf-8"))
            h.wfile.flush()
        except Exception:
            pass


@route("GET", "/api/antigravity/status")
def r_antigravity_status(c: Ctx) -> None:
    c.json(200, get_antigravity_status_payload())


@route("GET", "/api/antigravity/conversations")
def r_antigravity_convs_get(c: Ctx) -> None:
    code, body = _proxy_agy_json("GET", "/api/conversations", timeout=8.0)
    c.json(code, body)


@route("POST", "/api/antigravity/conversations")
def r_antigravity_convs_post(c: Ctx) -> None:
    payload = dict(c.body or {})
    payload.setdefault("workspace", str(AI_OS_DIR))
    code, body = _proxy_agy_json("POST", "/api/conversations", payload=payload, timeout=10.0)
    c.json(code, body)


@route("GET", "/api/antigravity/conversations/", prefix=True)
def r_antigravity_conv_detail(c: Ctx) -> None:
    tail = c.tail.strip("/")
    if not re.fullmatch(r"[a-zA-Z0-9_-]+(/live)?", tail):
        raise HttpError(400, "invalid conversation path")
    code, body = _proxy_agy_json("GET", f"/api/conversations/{tail}", timeout=10.0)
    c.json(code, body)


@route("POST", "/api/antigravity/conversations/", prefix=True)
def r_antigravity_conv_action(c: Ctx) -> None:
    tail = c.tail.strip("/")
    if re.fullmatch(r"[a-zA-Z0-9_-]+/chat", tail):
        _proxy_agy_sse(c, f"/api/conversations/{tail}", dict(c.body or {}))
        return
    if re.fullmatch(r"[a-zA-Z0-9_-]+/(cancel|session/reset)", tail):
        code, body = _proxy_agy_json("POST", f"/api/conversations/{tail}", payload=dict(c.body or {}), timeout=10.0)
        c.json(code, body)
        return
    raise HttpError(404, f"unknown antigravity conversation action: {tail}")


@route("GET", "/api/antigravity/hw")
def r_antigravity_hw(c: Ctx) -> None:
    code, body = _proxy_agy_json("GET", "/api/hw/telemetry", timeout=10.0)
    c.json(code, body)


@route("POST", "/api/antigravity/aios-ctl")
def r_antigravity_aios_ctl(c: Ctx) -> None:
    code, body = _proxy_agy_json("POST", "/api/hw/aios-ctl", payload=dict(c.body or {}), timeout=65.0)
    c.json(code, body)
