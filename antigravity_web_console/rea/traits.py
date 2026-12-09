"""Live trait resolution, key preflight, and safe key fingerprinting for REA."""

from __future__ import annotations

import json
import os
import shutil
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from engines import ROUTER_CONFIG, load_sealed_secrets

MEDIA_BACKENDS_PATH = Path("/mnt/nvme-fast/cloud-stack/AI_OS_LINUX/media_backends.json")
LOCAL_LLAMA_URL = os.environ.get("REA_LOCAL_LLAMA_URL", "http://127.0.0.1:8080/v1").rstrip("/")
LOCAL_OLLAMA_URL = os.environ.get("REA_LOCAL_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
AGY_BIN = shutil.which("agy") or "/usr/bin/agy"
CONSOLE_PORT = int(os.environ.get("AGY_WEB_PORT", "8110"))

_CACHE_LOCK_TS = 0.0
_CACHE_TTL = 15.0
_CACHE_VALUE: dict[str, Any] | None = None


def fingerprint_key(value: str | None) -> str:
    """Return a safe non-reversible fingerprint like sk-abc1…f4a2. Never returns raw secrets."""
    raw = (value or "").strip()
    if not raw:
        return "missing"
    if len(raw) <= 10:
        return f"{raw[:2]}…{raw[-2:]}"
    return f"{raw[:6]}…{raw[-4:]}"


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _probe_http_json(url: str, timeout: float = 1.5) -> tuple[bool, dict[str, Any], float]:
    t0 = time.perf_counter()
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return True, data if isinstance(data, dict) else {}, ms
    except Exception:
        return False, {}, round((time.perf_counter() - t0) * 1000.0, 1)


def _provider_map(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for p in cfg.get("providers") or []:
        if isinstance(p, dict) and p.get("name"):
            out[str(p["name"])] = p
    return out


def _provider_ready(p: dict[str, Any] | None) -> bool:
    if not p:
        return False
    env_name = str(p.get("api_key_env") or "").strip()
    if not env_name:
        return True
    return bool(os.environ.get(env_name, "").strip())


def resolve_traits(force: bool = False) -> dict[str, Any]:
    """Resolve REA logical traits against live host config & endpoints without hardcoding stale IDs."""
    global _CACHE_LOCK_TS, _CACHE_VALUE
    now = time.monotonic()
    if not force and _CACHE_VALUE is not None and (now - _CACHE_LOCK_TS) < _CACHE_TTL:
        return _CACHE_VALUE

    load_sealed_secrets()
    cfg = _read_json(ROUTER_CONFIG)
    pmap = _provider_map(cfg)
    media_cfg = _read_json(MEDIA_BACKENDS_PATH)
    venice_media = (media_cfg.get("backends") or {}).get("venice") or {}

    venice_key = os.environ.get("VENICE_API_KEY", "").strip()
    xai_key = os.environ.get("XAI_API_KEY", "").strip()
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()

    # Probe local reflex lane (fast non-thinking local Ollama 4b instruct first if present, with llama.cpp :8080 fallback)
    llama_ok, llama_data, llama_ms = _probe_http_json(f"{LOCAL_LLAMA_URL}/models", timeout=1.5)
    ollama_ok, ollama_data, ollama_ms = _probe_http_json(f"{LOCAL_OLLAMA_URL}/api/tags", timeout=1.5)
    ollama_models = [
        str(m.get("name")) for m in (ollama_data.get("models") or []) if isinstance(m, dict) and m.get("name")
    ]

    local_chain: list[dict[str, Any]] = []
    # Prefer fast local instruct model for reflex (<1s, no hidden <think> stall)
    fast_ollama = next(
        (m for m in ollama_models if "4b-instruct" in m or ("instruct" in m and "embed" not in m)),
        None,
    )
    if ollama_ok and fast_ollama:
        local_chain.append(
            {
                "name": "local-ollama-reflex",
                "kind": "openai_compat",
                "base_url": f"{LOCAL_OLLAMA_URL}/v1",
                "model": fast_ollama,
                "api_key_env": "",
                "local": True,
                "nsfw": True,
                "extra_payload": {"think": False, "keep_alive": "20m"},
                "latency_ms": ollama_ms,
            }
        )
    if llama_ok:
        items = llama_data.get("data") or llama_data.get("models") or []
        first_id = None
        if items and isinstance(items[0], dict):
            first_id = items[0].get("id") or items[0].get("name")
        llama_model = str(first_id or "local-default")
        local_chain.append(
            {
                "name": "local-llama",
                "kind": "openai_compat",
                "base_url": LOCAL_LLAMA_URL,
                "model": llama_model,
                "api_key_env": "",
                "local": True,
                "nsfw": True,
                "extra_payload": {"chat_template_kwargs": {"enable_thinking": False}},
                "latency_ms": llama_ms,
            }
        )
    local_endpoint = local_chain[0] if local_chain else None
    local_model = str(local_endpoint["model"]) if local_endpoint else None

    def _chain(names: list[str], nsfw: bool = False) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for name in names:
            p = pmap.get(name)
            if p and _provider_ready(p):
                out.append(
                    {
                        "name": name,
                        "kind": p.get("kind", "openai_compat"),
                        "base_url": str(p.get("base_url") or "").rstrip("/"),
                        "model": str(p.get("model") or ""),
                        "api_key_env": str(p.get("api_key_env") or ""),
                        "local": bool(p.get("local", False)),
                        "nsfw": nsfw or ("uncensored" in (p.get("tags") or [])),
                        "extra_payload": dict(p.get("extra_payload") or {}),
                    }
                )
        return out

    uncensored_chain = _chain(["venice-uncensored", "venice-fast", "venice-rp"], nsfw=True)
    uncensored_vision_chain = _chain(["venice-vision", "venice-vision-alt"], nsfw=True)
    deepthink_chain = _chain(["venice-code", "venice-cloud", "grok-deep", "grok-cloud"], nsfw=False)
    grok_chain = _chain(["grok-fast", "grok-cloud", "grok-deep"], nsfw=False)
    grok_vision_chain = _chain(["grok-vision-deep", "grok-vision"], nsfw=False)

    # Gemini trait: direct Gemini API if GEMINI_API_KEY is set; otherwise honest declared fallback
    fallbacks: dict[str, Any] = {}
    gemini_chain: list[dict[str, Any]] = []
    gemini_vision_chain: list[dict[str, Any]] = []
    if gemini_key and "gemini-cloud" in pmap:
        gemini_chain = _chain(["gemini-cloud"], nsfw=False)
        gemini_vision_chain = list(gemini_chain)
    else:
        if os.path.isfile(AGY_BIN) and os.access(AGY_BIN, os.X_OK):
            gemini_chain.append(
                {
                    "name": "agy-cli",
                    "kind": "agy_cli",
                    "base_url": "",
                    "model": os.environ.get("AGY_WEB_MODEL", "gemini-4-neon-high"),
                    "api_key_env": "",
                    "local": False,
                    "nsfw": False,
                }
            )
        gemini_chain.extend(deepthink_chain[:2])
        gemini_vision_chain = list(grok_vision_chain) + list(uncensored_vision_chain)
        fallbacks["gemini"] = {
            "reason": "GEMINI_API_KEY unset; using declared fallback",
            "text": gemini_chain[0]["model"] if gemini_chain else None,
            "vision": gemini_vision_chain[0]["model"] if gemini_vision_chain else None,
        }

    # Media generation traits (Venice NSFW image & Wan video)
    image_gen_model = str(venice_media.get("default_image_model") or "lustify-v8") if venice_key else None
    video_gen_model = str(venice_media.get("default_video_model") or "wan-3-0-text-to-video") if venice_key else None

    # Video-input VLM trait: resolves to null today unless explicitly configured in router_config
    video_vlm_chain = [
        {
            "name": name,
            "kind": p.get("kind", "openai_compat"),
            "base_url": str(p.get("base_url") or "").rstrip("/"),
            "model": str(p.get("model") or ""),
            "api_key_env": str(p.get("api_key_env") or ""),
            "local": bool(p.get("local", False)),
            "nsfw": "uncensored" in (p.get("tags") or []),
            "extra_payload": dict(p.get("extra_payload") or {}),
        }
        for name, p in pmap.items()
        if "video-input" in (p.get("tags") or []) and _provider_ready(p)
    ]
    if not video_vlm_chain:
        fallbacks["video"] = {
            "reason": "No native video-input VLM configured; decomposing via video.frames -> video.motion -> video.interpret",
            "chain": ["video.frames", "video.motion", "video.interpret"],
        }

    models_summary: dict[str, str | None] = {
        "local": local_model,
        "uncensored": uncensored_chain[0]["model"] if uncensored_chain else None,
        "uncensored_vision": uncensored_vision_chain[0]["model"] if uncensored_vision_chain else None,
        "deepthink": deepthink_chain[0]["model"] if deepthink_chain else None,
        "grok": grok_chain[0]["model"] if grok_chain else None,
        "gemini": gemini_chain[0]["model"] if gemini_chain else None,
        "gemini_vision": gemini_vision_chain[0]["model"] if gemini_vision_chain else None,
        "image_gen": image_gen_model,
        "video_gen": video_gen_model,
        "video": video_vlm_chain[0]["model"] if video_vlm_chain else None,
    }

    chains: dict[str, list[dict[str, Any]]] = {
        "local": local_chain,
        "uncensored": uncensored_chain,
        "uncensored_vision": uncensored_vision_chain,
        "deepthink": deepthink_chain,
        "grok": grok_chain,
        "gemini": gemini_chain,
        "gemini_vision": gemini_vision_chain,
        "video": video_vlm_chain,
    }

    result = {
        "key": "ok" if venice_key else "missing",
        "keys": {
            "VENICE_API_KEY": fingerprint_key(venice_key),
            "XAI_API_KEY": fingerprint_key(xai_key),
            "GEMINI_API_KEY": fingerprint_key(gemini_key),
        },
        "models": models_summary,
        "chains": chains,
        "fallbacks": fallbacks,
        "lanes": {
            "reflex": {
                "ready": bool(local_endpoint),
                "target_ms": 150,
                "latency_ms": llama_ms if llama_ok else (ollama_ms if ollama_ok else None),
                "local_only": True,
            },
            "consult": {
                "ready": bool(uncensored_chain or grok_chain),
                "target_ms": 3000,
                "local_only": False,
            },
            "deliberate": {
                "ready": bool(deepthink_chain or gemini_chain),
                "target_ms": 60000,
                "local_only": False,
            },
        },
        "media_backends": {
            "venice_base_url": str(venice_media.get("base_url") or "https://api.venice.ai/api/v1").rstrip("/"),
            "image_model": image_gen_model,
            "video_model": video_gen_model,
            "timeout_sec": int(venice_media.get("timeout_sec") or 300),
        },
        "port": CONSOLE_PORT,
        "nsfw_capable_traits": ["local", "uncensored", "uncensored_vision", "image_gen", "video_gen"],
    }
    _CACHE_VALUE = result
    _CACHE_LOCK_TS = now
    return result


def health_payload(force: bool = False) -> dict[str, Any]:
    t = resolve_traits(force=force)
    return {
        "ok": t["key"] == "ok" and bool(t["models"].get("local")),
        "key": t["key"],
        "key_fingerprint": t["keys"]["VENICE_API_KEY"],
        "models": t["models"],
        "fallbacks": t["fallbacks"],
        "lane": t["lanes"],
        "port": t["port"],
    }


def models_payload(force: bool = False) -> dict[str, Any]:
    t = resolve_traits(force=force)
    return {
        "key": t["key"],
        "keys": t["keys"],
        "models": t["models"],
        "fallbacks": t["fallbacks"],
        "nsfw_capable_traits": t["nsfw_capable_traits"],
        "lanes": t["lanes"],
        "port": t["port"],
    }
