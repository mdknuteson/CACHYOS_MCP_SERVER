"""USCSS Nostromo // MU-TH-UR 6000 — Deck 04 — Cargo Bay: Stash Media Archive, Stash MCP, AI Overhaul & Vision Analysis."""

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


STASH_GRAPHQL_URL = aios_vision.STASH_GRAPHQL_URL
STASH_AI_SERVER_URL = "http://127.0.0.1:4153"
STASH_MODEL_SERVER_URL = "http://127.0.0.1:8000"
STASH_CDP_URL = "http://127.0.0.1:9222/json/version"
STASH_MCP_HEALTH_URL = "http://127.0.0.1:8112/health"
OVERHAUL_MCP_HEALTH_URL = "http://127.0.0.1:8114/health"

_STASH_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_STASH_CACHE_LOCK = threading.Lock()


def _read_stash_keys() -> tuple[str, str]:
    return aios_vision.read_stash_keys()


def get_stash_status_payload() -> dict[str, Any]:
    """Five probes run in parallel (worst case ~1.5 s instead of 5 serial timeouts); cached for 3 s."""
    with _STASH_CACHE_LOCK:
        if _STASH_CACHE["data"] is not None and time.time() - _STASH_CACHE["ts"] < 3.0:
            return _STASH_CACHE["data"]
    stash_key, ai_key = _read_stash_keys()

    def probe_stash() -> dict[str, Any]:
        try:
            data = aios_vision.stash_gql(
                "{ stats { scene_count image_count performer_count studio_count tag_count } jobQueue { id status description progress } }",
                timeout=2.0,
            )
            jobs = data.get("jobQueue") or []
            return {"stash_ok": True, "stats": data.get("stats"), "active_job": jobs[0] if jobs else None}
        except Exception:
            return {}

    def probe_ai() -> dict[str, Any]:
        try:
            url = f"{STASH_AI_SERVER_URL}/api/v1/system/health" + (f"?api_key={urllib.parse.quote(ai_key)}" if ai_key else "")
            with urllib.request.urlopen(url, timeout=1.5) as resp:
                return {"ai_overhaul_ok": resp.status == 200}
        except Exception:
            return {}

    def probe_ollama() -> dict[str, Any]:
        try:
            with urllib.request.urlopen("http://127.0.0.1:11434/api/ps", timeout=1.5) as resp:
                models = json.loads(resp.read().decode("utf-8")).get("models") or []
            return {"ollama_ok": True, "ollama_loaded": str(models[0].get("name", "")).split("/")[-1] if models else ""}
        except Exception:
            return {}

    def probe_model() -> dict[str, Any]:
        try:
            with urllib.request.urlopen(f"{STASH_MODEL_SERVER_URL}/ready", timeout=1.5) as resp:
                return {"model_server_ok": bool(json.loads(resp.read().decode("utf-8")).get("ready"))}
        except Exception:
            return {}

    def probe_cdp() -> dict[str, Any]:
        try:
            with urllib.request.urlopen(STASH_CDP_URL, timeout=1.5) as resp:
                return {"chrome_cdp_ok": resp.status == 200}
        except Exception:
            return {}

    def probe_stash_mcp() -> dict[str, Any]:
        try:
            with urllib.request.urlopen(STASH_MCP_HEALTH_URL, timeout=1.5) as resp:
                d = json.loads(resp.read().decode("utf-8"))
                return {"stash_mcp_ok": resp.status == 200, "stash_mcp_tools": d.get("tools") or []}
        except Exception:
            return {}

    def probe_overhaul_mcp() -> dict[str, Any]:
        try:
            with urllib.request.urlopen(OVERHAUL_MCP_HEALTH_URL, timeout=1.5) as resp:
                return {"overhaul_mcp_ok": resp.status == 200}
        except Exception:
            return {}

    out: dict[str, Any] = {
        "stash_ok": False, "ai_overhaul_ok": False, "ollama_ok": False, "ollama_loaded": "",
        "model_server_ok": False, "chrome_cdp_ok": False, "stash_mcp_ok": False, "stash_mcp_tools": [],
        "overhaul_mcp_ok": False, "stats": None, "active_job": None,
    }
    with ThreadPoolExecutor(max_workers=7) as ex:
        for part in ex.map(lambda fn: fn(), [probe_stash, probe_ai, probe_ollama, probe_model, probe_cdp, probe_stash_mcp, probe_overhaul_mcp]):
            out.update(part)
    with _STASH_CACHE_LOCK:
        _STASH_CACHE.update(ts=time.time(), data=out)
    return out

@route("GET", "/api/stash/status")
def r_stash_status(c: Ctx) -> None:
    c.json(200, get_stash_status_payload())


@route("GET", "/api/stash/mcp/tools")
def r_stash_mcp_tools(c: Ctx) -> None:
    try:
        tools = aios_vision.stash_mcp_list_tools()
        c.json(200, {"ok": True, "url": aios_vision.STASH_MCP_URL, "tools": tools})
    except Exception as exc:
        c.json(502, {"ok": False, "error": str(exc), "tools": []})


@route("POST", "/api/stash/mcp/call")
def r_stash_mcp_call(c: Ctx) -> None:
    body = c.body
    name = str(body.get("tool") or body.get("name") or "").strip()
    if not name:
        raise HttpError(400, "tool name required")
    args = body.get("arguments") or body.get("args") or {}
    if not isinstance(args, dict):
        raise HttpError(400, "arguments must be an object")
    try:
        res = aios_vision.stash_mcp_call_tool(name, args)
        c.json(200 if res.get("ok") else 502, res)
    except Exception as exc:
        raise HttpError(502, str(exc))


@route("GET", "/api/stash/search")
def r_stash_search(c: Ctx) -> None:
    kind = c.q("kind", "scenes")
    q = c.q("q", "")
    raw_tags = c.q("tags", "").strip()
    tags = [t.strip() for t in raw_tags.split(",") if t.strip()] if raw_tags else None
    per_page = c.qi("per_page", 16, 1, 40)
    page = c.qi("page", 1, 1, 200)
    try:
        c.json(200, aios_vision.stash_search_items(kind=kind, query=q, tags=tags, per_page=per_page, page=page))
    except Exception as exc:
        raise HttpError(502, str(exc))


@route("GET", "/api/stash/item")
def r_stash_item(c: Ctx) -> None:
    kind = c.q("kind", "scene")
    raw_id = c.q("id", "").strip()
    if not raw_id.isdigit():
        raise HttpError(400, "numeric id required")
    try:
        c.json(200, {"ok": True, "item": aios_vision.stash_get_item(kind, int(raw_id))})
    except FileNotFoundError as exc:
        raise HttpError(404, str(exc))
    except ValueError as exc:
        raise HttpError(400, str(exc))
    except Exception as exc:
        raise HttpError(502, str(exc))


@route("POST", "/api/stash/metadata/update")
def r_stash_metadata_update(c: Ctx) -> None:
    body = c.body
    kind = str(body.get("kind") or "").strip().lower()
    raw_id = body.get("id")
    if raw_id is None or not str(raw_id).strip().isdigit():
        raise HttpError(400, "numeric id required")
    tags = body.get("tags")
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",") if t.strip()]
    elif tags is not None and not isinstance(tags, list):
        raise HttpError(400, "tags must be a list or comma-separated string")
    try:
        res = aios_vision.stash_apply_metadata(
            kind,
            int(raw_id),
            title=body.get("title"),
            details=body.get("details"),
            tags=tags,
            rating100=body.get("rating100"),
            details_mode=str(body.get("details_mode") or "append").strip().lower(),
            merge_tags=bool(body.get("merge_tags", True)),
            create_missing_tags=bool(body.get("create_missing_tags", True)),
        )
        c.json(200, res)
    except FileNotFoundError as exc:
        raise HttpError(404, str(exc))
    except ValueError as exc:
        raise HttpError(400, str(exc))
    except Exception as exc:
        raise HttpError(502, str(exc))

# ==================== VISION (Stash / any media -> Venice + Grok) ====================


@route("GET", "/api/vision/catalog")
def r_vision_catalog(c: Ctx) -> None:
    c.json(200, {"ok": True, **aios_vision.catalog()})


@route("GET", "/api/vision/history")
def r_vision_history(c: Ctx) -> None:
    c.json(200, {"ok": True, "history": aios_vision.read_history(c.qi("limit", 20, 1, 100))})


@route("POST", "/api/vision/analyze")
def r_vision_analyze(c: Ctx) -> None:
    body = c.body
    source = body.get("source")
    if not isinstance(source, dict):
        raise HttpError(400, "source object required")
    try:
        res = aios_vision.analyze(
            source,
            engines=body.get("engines") or body.get("engine") or "venice",
            preset=str(body.get("preset") or "describe"),
            prompt=str(body.get("prompt") or ""),
            max_tokens=int(body.get("max_tokens") or 700),
        )
        for item in res.get("results") or []:
            if item.get("ok") and item.get("text"):
                item["parsed_metadata"] = aios_vision.parse_metadata_json(item["text"])
    except (ValueError, TypeError, KeyError) as exc:
        raise HttpError(400, str(exc))
    except FileNotFoundError as exc:
        raise HttpError(404, str(exc))
    except RuntimeError as exc:
        raise HttpError(429 if "busy" in str(exc) else 502, str(exc))
    c.json(200 if res["ok"] else 502, res)
