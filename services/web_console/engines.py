"""Chat engines for the AI_OS console: Cursor local agent, and the aios-router (Gemini, Grok, Venice)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

ROUTER_URL = os.environ.get("AGY_ROUTER_URL", "http://127.0.0.1:8099").rstrip("/")
ROUTER_CONFIG = Path("/home/mknuteson/AI_OS/router_config.json")
ROUTER_SRC = Path("/home/mknuteson/AI_OS")
CURSOR_MODEL_DEFAULT = os.environ.get("AGY_CURSOR_MODEL", "composer-2.5")

ROUTER_ROUTES = (
    "gemini",
    "grok",
    "grok-fast",
    "deep",
    "venice",
    "venice-fast",
    "venice-rp",
    "venice-code",
    "venice-cloud",
    "venice-uncensored",
    "openai",
    "anthropic",
    "openrouter",
    "local",
    "local-llama",
    "local-moe",
    "local-ollama",
    "auto",
)
ROUTE_LABELS = {
    "gemini": "Gemini API",
    "grok": "Grok",
    "grok-fast": "Grok Fast",
    "deep": "Grok Deep",
    "venice": "Venice Uncensored",
    "venice-fast": "Venice Fast",
    "venice-rp": "Venice RP",
    "venice-code": "Venice Code",
    "venice-cloud": "Venice Max",
    "venice-uncensored": "Venice Uncensored",
    "openai": "OpenAI",
    "anthropic": "Anthropic Claude",
    "openrouter": "OpenRouter",
    "local": "Local Auto",
    "local-llama": "Local llama.cpp",
    "local-moe": "Local Qwen3 MoE",
    "local-ollama": "Local Ollama 14B",
    "auto": "Auto Router",
}
SECRET_ENV_KEYS = (
    "CURSOR_API_KEY",
    "XAI_API_KEY",
    "VENICE_API_KEY",
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENROUTER_API_KEY",
)


def _has_control_chars(val: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in val)


def load_sealed_secrets() -> None:
    """Load ~/.config/aios/secrets.env into the process environ. Never logs values."""
    paths = [Path.home() / ".config" / "aios" / "secrets.env"]
    other = Path("/home/mknuteson/.config/aios/secrets.env")
    if other not in paths:
        paths.append(other)
    for path in paths:
        try:
            if not path.is_file():
                continue
            for line in path.read_text(encoding="utf-8").splitlines():
                raw = line.strip()
                if not raw or raw.startswith("#") or "=" not in raw:
                    continue
                key, val = raw.split("=", 1)
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key and val and not _has_control_chars(val) and key not in os.environ:
                    os.environ[key] = val
        except OSError:
            continue


def cursor_api_key() -> str:
    load_sealed_secrets()
    return os.environ.get("CURSOR_API_KEY", "").strip()


def redact(text: str) -> str:
    for env_key in SECRET_ENV_KEYS:
        val = os.environ.get(env_key, "").strip()
        if val and len(val) >= 8 and val in text:
            text = text.replace(val, "[redacted]")
    return text


def normalize_engine(engine: str | None, route: str | None = "") -> tuple[str, str]:
    engine = (engine or "cursor").strip().lower()
    route = (route or "").strip().lower()
    aliases = {
        "gemini": ("agy", ""),
        "gemini-api": ("router", "gemini"),
        "grok": ("router", "grok"),
        "grok-fast": ("router", "grok-fast"),
        "deep": ("router", "deep"),
        "venice": ("router", "venice"),
        "venice-fast": ("router", "venice-fast"),
        "venice-rp": ("router", "venice-rp"),
        "venice-code": ("router", "venice-code"),
        "venice-cloud": ("router", "venice-cloud"),
        "venice-uncensored": ("router", "venice-uncensored"),
        "openai": ("router", "openai"),
        "anthropic": ("router", "anthropic"),
        "openrouter": ("router", "openrouter"),
        "local": ("router", "local"),
        "local-llama": ("router", "local-llama"),
        "local-moe": ("router", "local-moe"),
        "local-ollama": ("router", "local-ollama"),
        "auto": ("router", "auto"),
    }
    if engine in aliases:
        return aliases[engine]
    if engine not in ("cursor", "agy", "router"):
        return "cursor", ""
    if engine != "router":
        return engine, ""
    if route not in ROUTER_ROUTES:
        route = "grok"
    return "router", route


def _clip(value: Any, limit: int = 4000) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        try:
            value = json.dumps(value, ensure_ascii=False, default=str)
        except Exception:
            value = str(value)
    if len(value) > limit:
        return value[:limit] + "\n…[truncated]"
    return value


def _as_params(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        clipped: dict[str, Any] = {}
        for k, v in list(value.items())[:40]:
            clipped[str(k)] = v if isinstance(v, (str, int, float, bool)) or v is None else _clip(v, 1500)
        return clipped
    if value is None:
        return {}
    return {"input": _clip(value, 2000)}


def _text_delta(prev: str, piece: str) -> tuple[str, str]:
    if not piece:
        return prev, ""
    if piece.startswith(prev):
        return piece, piece[len(prev) :]
    if prev.endswith(piece):
        return prev, ""
    return prev + piece, piece


class ThinkTagSplitter:
    """Incrementally separates inline <think>...</think> reasoning tags from visible reply text."""

    _OPEN = "<think>"
    _CLOSE = "</think>"

    def __init__(self) -> None:
        self.in_think = False
        self._buf = ""

    def _safe_split(self, text: str, tag: str) -> tuple[str, str]:
        """Return (safe_emit, carry_suffix) where carry_suffix could be a partial prefix of tag."""
        max_keep = min(len(text), len(tag) - 1)
        for keep in range(max_keep, 0, -1):
            if tag.startswith(text[-keep:]):
                return text[:-keep], text[-keep:]
        return text, ""

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        if not chunk:
            return []
        self._buf += chunk
        out: list[tuple[str, str]] = []
        while self._buf:
            if not self.in_think:
                idx = self._buf.find(self._OPEN)
                if idx != -1:
                    if idx > 0:
                        out.append(("delta", self._buf[:idx]))
                    self._buf = self._buf[idx + len(self._OPEN) :]
                    self.in_think = True
                else:
                    emit_txt, self._buf = self._safe_split(self._buf, self._OPEN)
                    if emit_txt:
                        out.append(("delta", emit_txt))
                    break
            else:
                idx = self._buf.find(self._CLOSE)
                if idx != -1:
                    if idx > 0:
                        out.append(("thinking", self._buf[:idx]))
                    self._buf = self._buf[idx + len(self._CLOSE) :]
                    self.in_think = False
                else:
                    emit_txt, self._buf = self._safe_split(self._buf, self._CLOSE)
                    if emit_txt:
                        out.append(("thinking", emit_txt))
                    break
        return out

    def flush(self) -> list[tuple[str, str]]:
        if not self._buf:
            return []
        kind = "thinking" if self.in_think else "delta"
        rem = self._buf
        self._buf = ""
        return [(kind, rem)]


def _usage_dict(usage: Any) -> dict[str, Any]:
    if not usage:
        return {}
    if isinstance(usage, dict):
        return usage
    return {
        "input_tokens": int(getattr(usage, "input_tokens", 0) or 0),
        "output_tokens": int(getattr(usage, "output_tokens", 0) or 0),
        "thinking_tokens": int(getattr(usage, "reasoning_tokens", 0) or 0),
        "total_tokens": int(getattr(usage, "total_tokens", 0) or 0),
    }


def load_router_config() -> dict[str, Any]:
    try:
        return json.loads(ROUTER_CONFIG.read_text(encoding="utf-8"))
    except Exception:
        return {"providers": [], "routes": {}}


def _provider(cfg: dict[str, Any], name: str) -> dict[str, Any] | None:
    for item in cfg.get("providers") or []:
        if item.get("name") == name:
            return item
    return None


def _provider_ready(provider: dict[str, Any] | None) -> bool:
    if not provider:
        return False
    env_name = provider.get("api_key_env") or ""
    if not env_name:
        return True
    return bool(os.environ.get(env_name, "").strip())


def _local_port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    import socket

    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def engine_catalog(agy_bin: str) -> dict[str, Any]:
    load_sealed_secrets()
    cfg = load_router_config()
    grok = _provider(cfg, "grok-cloud")
    venice = _provider(cfg, "venice-uncensored") or _provider(cfg, "venice-cloud")
    gemini = _provider(cfg, "gemini-cloud")
    openai_p = _provider(cfg, "openai-cloud")
    anthropic_p = _provider(cfg, "anthropic-cloud")
    openrouter_p = _provider(cfg, "openrouter-cloud")
    llama_up = _local_port_open("127.0.0.1", 8080)
    ollama_up = _local_port_open("127.0.0.1", 11434)
    local_ready = llama_up or ollama_up
    local_detail_parts: list[str] = []
    if llama_up:
        local_detail_parts.append("llama.cpp :8080")
    if ollama_up:
        local_detail_parts.append("Ollama :11434")
    return {
        "cursor": {
            "id": "cursor",
            "label": "Cursor",
            "kind": "agent",
            "ready": bool(cursor_api_key()),
            "detail": "Local Cursor agent" if cursor_api_key() else "Set CURSOR_API_KEY in ~/.config/aios/secrets.env",
            "default_model": CURSOR_MODEL_DEFAULT,
            "modes": ["default", "plan"],
        },
        "gemini": {
            "id": "agy",
            "label": "Gemini",
            "kind": "agent",
            "ready": bool(agy_bin and Path(agy_bin).exists()),
            "detail": "Antigravity agent (agy)",
            "api_ready": _provider_ready(gemini),
            "api_model": (gemini or {}).get("model") or "",
            "modes": ["default", "accept-edits", "auto", "plan"],
            "efforts": ["default", "low", "medium", "high", "xhigh", "max"],
        },
        "grok": {
            "id": "grok",
            "label": "Grok",
            "kind": "router",
            "ready": _provider_ready(grok) or _provider_ready(_provider(cfg, "grok-fast")),
            "detail": (grok or {}).get("model") or "grok",
            "routes": [
                {"id": "grok", "label": "Grok", "model": (grok or {}).get("model") or ""},
                {"id": "grok-fast", "label": "Grok Fast", "model": (_provider(cfg, "grok-fast") or {}).get("model") or ""},
                {"id": "deep", "label": "Grok Deep", "model": (_provider(cfg, "grok-deep") or {}).get("model") or ""},
            ],
        },
        "venice": {
            "id": "venice",
            "label": "Venice",
            "kind": "router",
            "ready": _provider_ready(venice),
            "detail": (venice or {}).get("model") or "venice",
            "route": "venice",
            "routes": [
                {"id": "venice", "label": "Venice Uncensored", "model": (_provider(cfg, "venice-uncensored") or {}).get("model") or "venice-uncensored-1-2"},
                {"id": "venice-fast", "label": "Venice Fast", "model": (_provider(cfg, "venice-fast") or {}).get("model") or "deepseek-v4-1-flash-1017-uncensored"},
                {"id": "venice-rp", "label": "Venice RP", "model": (_provider(cfg, "venice-rp") or {}).get("model") or "venice-uncensored-role-play"},
                {"id": "venice-code", "label": "Venice Code", "model": (_provider(cfg, "venice-code") or {}).get("model") or "deepseek-v4-pro-0813"},
                {"id": "venice-cloud", "label": "Venice Max", "model": (_provider(cfg, "venice-cloud") or {}).get("model") or "qwen-4-max"},
            ],
        },
        "openai": {
            "id": "openai",
            "label": "OpenAI",
            "kind": "router",
            "ready": _provider_ready(openai_p),
            "api_key_env": (openai_p or {}).get("api_key_env") or "OPENAI_API_KEY",
            "detail": (openai_p or {}).get("model") if _provider_ready(openai_p) else "Set OPENAI_API_KEY in ~/.config/aios/secrets.env",
            "route": "openai",
            "routes": [
                {"id": "openai", "label": "OpenAI", "model": (openai_p or {}).get("model") or "gpt-4.1"},
            ],
        },
        "anthropic": {
            "id": "anthropic",
            "label": "Anthropic",
            "kind": "router",
            "ready": _provider_ready(anthropic_p),
            "api_key_env": (anthropic_p or {}).get("api_key_env") or "ANTHROPIC_API_KEY",
            "detail": (anthropic_p or {}).get("model") if _provider_ready(anthropic_p) else "Set ANTHROPIC_API_KEY in ~/.config/aios/secrets.env",
            "route": "anthropic",
            "routes": [
                {"id": "anthropic", "label": "Anthropic Claude", "model": (anthropic_p or {}).get("model") or "claude-sonnet-4-20250514"},
            ],
        },
        "openrouter": {
            "id": "openrouter",
            "label": "OpenRouter",
            "kind": "router",
            "ready": _provider_ready(openrouter_p),
            "api_key_env": (openrouter_p or {}).get("api_key_env") or "OPENROUTER_API_KEY",
            "detail": (openrouter_p or {}).get("model") if _provider_ready(openrouter_p) else "Set OPENROUTER_API_KEY in ~/.config/aios/secrets.env",
            "route": "openrouter",
            "routes": [
                {"id": "openrouter", "label": "OpenRouter", "model": (openrouter_p or {}).get("model") or "anthropic/claude-sonnet-4"},
            ],
        },
        "local": {
            "id": "local",
            "label": "Local",
            "kind": "router",
            "ready": local_ready,
            "detail": " + ".join(local_detail_parts) if local_detail_parts else "No local LLM listening",
            "route": "local-llama" if llama_up else "local",
            "routes": [
                {"id": "local-llama", "label": "Local llama.cpp (:8080)", "model": (_provider(cfg, "local-llama") or {}).get("model") or "local-default"},
                {"id": "local", "label": "Local Auto", "model": (_provider(cfg, "local-moe") or {}).get("model") or "qwen3:30b-a3b"},
                {"id": "local-moe", "label": "Local Qwen3 MoE (Ollama)", "model": (_provider(cfg, "local-moe") or {}).get("model") or "qwen3:30b-a3b"},
                {"id": "local-ollama", "label": "Local Qwen2.5 14B (Ollama)", "model": (_provider(cfg, "local-ollama") or {}).get("model") or "qwen2.5:14b"},
            ],
        },
        "auto": {
            "id": "auto",
            "label": "Auto",
            "kind": "router",
            "ready": _provider_ready(venice) or _provider_ready(grok) or local_ready,
            "detail": "Auto failover router",
            "route": "auto",
        },
    }


def fetch_cursor_models() -> list[dict[str, str]]:
    key = cursor_api_key()
    if not key:
        return []
    from cursor_sdk import Cursor

    listed = Cursor.models.list(api_key=key)
    models: list[dict[str, str]] = []
    for item in listed:
        mid = getattr(item, "id", None) or (item.get("id") if isinstance(item, dict) else None)
        if not mid:
            continue
        label = getattr(item, "display_name", None) or getattr(item, "name", None) or str(mid)
        models.append({"id": str(mid), "label": str(label)})
    if not models:
        models.append({"id": CURSOR_MODEL_DEFAULT, "label": "Composer 2.5"})
    return models


def _ensure_cursor_sdk_store_dir(workspace: str) -> None:
    """Pre-create ~/.cursor/projects/<slug>/sdk-agent-store so @cursor/sdk's non-recursive mkdir never fails with ENOENT."""
    candidates = {str(workspace or "").strip()}
    if workspace:
        try:
            candidates.add(os.path.realpath(workspace))
        except OSError:
            pass
    for ws in candidates:
        if not ws:
            continue
        slug = re.sub(r"[^a-zA-Z0-9]+", "-", ws).strip("-")
        if not slug:
            continue
        try:
            (Path.home() / ".cursor" / "projects" / slug / "sdk-agent-store").mkdir(parents=True, exist_ok=True)
        except OSError:
            pass


def stream_cursor(
    *,
    prompt: str,
    model: str,
    workspace: str,
    mode: str,
    conv_id: str,
    agent_id: str | None,
    active: dict[str, Any],
) -> Iterator[tuple[str, dict[str, Any]]]:
    key = cursor_api_key()
    if not key:
        yield (
            "error",
            {"message": "CURSOR_API_KEY is not set. Add it to ~/.config/aios/secrets.env or the console environment."},
        )
        return
    try:
        import cursor_sdk
        from cursor_sdk import (
            Agent,
            AgentOptions,
            CursorAgentError,
            LocalAgentOptions,
            SDKAssistantMessage,
            SDKToolUseMessage,
            SDKUsageMessage,
            SendOptions,
            TextBlock,
        )
        SDKThinkingMessage = getattr(cursor_sdk, "SDKThinkingMessage", None)
        SDKStatusMessage = getattr(cursor_sdk, "SDKStatusMessage", None)
        SDKSummaryMessage = getattr(cursor_sdk, "SDKSummaryMessage", None)
        SDKTaskMessage = getattr(cursor_sdk, "SDKTaskMessage", None)
        SDKRequestMessage = getattr(cursor_sdk, "SDKRequestMessage", None)
    except ImportError as exc:
        yield ("error", {"message": f"cursor-sdk is not installed for this Python: {exc}"})
        return

    _ensure_cursor_sdk_store_dir(workspace)
    sdk_mode = "plan" if mode == "plan" else "agent"
    opts = AgentOptions(
        api_key=key,
        model=model or CURSOR_MODEL_DEFAULT,
        name=f"aios-console-{conv_id}",
        mode=sdk_mode,
        local=LocalAgentOptions(
            cwd=workspace,
            setting_sources=["project", "user", "plugins"],
            auto_review=False,
        ),
    )
    try:
        mgr = Agent.resume(agent_id, opts) if agent_id else Agent.create(opts)
    except CursorAgentError as exc:
        yield ("error", {"message": redact(str(exc)), "retryable": bool(getattr(exc, "is_retryable", False))})
        return
    except Exception as exc:
        yield ("error", {"message": redact(str(exc))})
        return

    with mgr as agent:
        new_id = getattr(agent, "agent_id", None) or agent_id
        if new_id:
            active["agent_id"] = new_id
            yield ("agent", {"cursor_agent_id": new_id})
        try:
            run = agent.send(prompt, SendOptions(mode=sdk_mode, model=model or CURSOR_MODEL_DEFAULT))
        except CursorAgentError as exc:
            yield ("error", {"message": redact(str(exc)), "retryable": bool(getattr(exc, "is_retryable", False))})
            return
        except Exception as exc:
            yield ("error", {"message": redact(str(exc))})
            return

        active["run"] = run
        yield ("run", {"run_id": getattr(run, "id", "")})
        assembled = ""
        assembled_thinking = ""
        call_index: dict[str, int] = {}
        next_index = 1
        result = None
        try:
            for message in run.messages():
                if SDKThinkingMessage is not None and isinstance(message, SDKThinkingMessage):
                    piece = getattr(message, "text", "") or ""
                    assembled_thinking, t_delta = _text_delta(assembled_thinking, piece)
                    if t_delta:
                        yield (
                            "thinking",
                            {
                                "text": t_delta,
                                "source": "cursor",
                                "mode": "delta",
                                "duration_ms": getattr(message, "thinking_duration_ms", None),
                            },
                        )
                elif SDKStatusMessage is not None and isinstance(message, SDKStatusMessage):
                    yield (
                        "phase",
                        {
                            "phase": "thinking",
                            "detail": str(getattr(message, "message", "") or getattr(message, "status", "") or "Cursor working…"),
                        },
                    )
                elif SDKTaskMessage is not None and isinstance(message, SDKTaskMessage):
                    st = str(getattr(message, "status", "") or "")
                    txt = str(getattr(message, "text", "") or "")
                    yield (
                        "phase",
                        {
                            "phase": "thinking",
                            "detail": f"Task ({st}): {txt}" if st else (txt or "Cursor task update"),
                        },
                    )
                elif SDKSummaryMessage is not None and isinstance(message, SDKSummaryMessage):
                    st = str(getattr(message, "status", "") or "")
                    yield ("phase", {"phase": "thinking", "detail": f"Context summary: {st or 'running'}"})
                elif SDKRequestMessage is not None and isinstance(message, SDKRequestMessage):
                    yield (
                        "waiting",
                        {
                            "reason": "cursor_request",
                            "request_id": str(getattr(message, "request_id", "") or ""),
                            "detail": "Cursor agent requested user approval or input.",
                        },
                    )
                elif isinstance(message, SDKAssistantMessage):
                    content = getattr(message, "message", None)
                    blocks = getattr(content, "content", None) or []
                    for block in blocks:
                        btype = getattr(block, "type", None)
                        if btype in ("thinking", "reasoning"):
                            piece = getattr(block, "thinking", None) or getattr(block, "text", "") or ""
                            assembled_thinking, t_delta = _text_delta(assembled_thinking, piece)
                            if t_delta:
                                yield ("thinking", {"text": t_delta, "source": "cursor", "mode": "delta"})
                        elif isinstance(block, TextBlock) or btype == "text":
                            piece = getattr(block, "text", "") or ""
                            assembled, delta = _text_delta(assembled, piece)
                            if delta:
                                yield ("delta", {"text": delta})
                elif isinstance(message, SDKToolUseMessage):
                    call_id = str(getattr(message, "call_id", "") or "") or f"anon-{next_index}"
                    if call_id not in call_index:
                        call_index[call_id] = next_index
                        next_index += 1
                    status = getattr(message, "status", "") or ""
                    state = {"running": "ACTIVE", "completed": "DONE", "error": "ERROR"}.get(status, "DONE")
                    yield (
                        "tool",
                        {
                            "step_index": call_index[call_id],
                            "type": "tool",
                            "state": state,
                            "tool_name": getattr(message, "name", None) or "tool",
                            "parameters": _as_params(getattr(message, "args", None)),
                            "output": None if status == "running" else _clip(getattr(message, "result", None)),
                        },
                    )
                elif isinstance(message, SDKUsageMessage):
                    yield ("usage", {"usage": _usage_dict(getattr(message, "usage", None))})
            result = run.wait()
        except CursorAgentError as exc:
            yield ("error", {"message": redact(str(exc))})
            return
        except Exception as exc:
            yield ("error", {"message": redact(str(exc))})
            return
        finally:
            active.pop("run", None)
            if result is None:
                try:
                    result = run.wait()
                except Exception:
                    result = None

        if result is None:
            yield ("result", {"status": "error", "text": assembled, "duration": None, "usage": {}})
            return
        status = {"finished": "done", "cancelled": "cancelled", "error": "error"}.get(getattr(result, "status", ""), "error")
        final_text = getattr(result, "result", None) or assembled
        duration_ms = getattr(result, "duration_ms", None)
        duration = round(float(duration_ms) / 1000.0, 3) if duration_ms else None
        yield (
            "result",
            {
                "status": status,
                "text": final_text or "",
                "duration": duration,
                "usage": _usage_dict(getattr(result, "usage", None)),
            },
        )


def _router_http(messages: list[dict[str, str]], route: str) -> dict[str, Any]:
    req = urllib.request.Request(
        f"{ROUTER_URL}/v1/chat/completions",
        data=json.dumps(
            {"model": route, "messages": messages, "max_tokens": 4096, "temperature": 0.3}
        ).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=190) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _router_direct(messages: list[dict[str, str]], route: str) -> dict[str, Any]:
    if str(ROUTER_SRC) not in sys.path:
        sys.path.insert(0, str(ROUTER_SRC))
    import aios_router

    res = aios_router.route_chat(messages, route_name=route, max_tokens=4096, temperature=0.3)
    if not res.get("ok"):
        raise RuntimeError(res.get("attempts") and _clip(res["attempts"], 800) or "all backends failed")
    return {
        "model": f"{res.get('provider')}:{res.get('model')}",
        "choices": [{"message": {"role": "assistant", "content": res.get("text") or ""}}],
        "aios_attempts": res.get("attempts") or [],
    }


def _log_router_event_best_effort(
    req_id: str,
    route: str,
    hop: int,
    provider_name: str,
    model: str,
    outcome: str,
    http_status: int | None,
    latency_ms: float,
    completion_tokens: int | None = None,
    error_detail: str = "",
    prompt_tokens: int | None = None,
) -> None:
    try:
        if str(ROUTER_SRC) not in sys.path:
            sys.path.insert(0, str(ROUTER_SRC))
        import aios_router

        aios_router.log_event(
            req_id,
            route,
            hop,
            provider_name,
            model,
            outcome,
            http_status,
            latency_ms,
            completion_tokens,
            error_detail,
            prompt_tokens=prompt_tokens,
        )
    except Exception:
        pass


_SESSION_LOCK = threading.Lock()
ROUTER_SESSIONS: dict[str, dict[str, Any]] = {}

SEALED_SECRET_FILENAMES = frozenset({"secrets.env", "vault.key", "token", ".aios_bridge_token"})

SESSION_CONTINUITY_CONTRACT = (
    "## Continuous Session & Run-to-Completion Execution Contract\n"
    "- Keep this chat session continuous across turns: build directly on prior tool outputs and session state instead of restarting from scratch.\n"
    "- Do NOT stop mid-task, do NOT narrate shell commands without running them, and do NOT emit raw XML/DSML tool markup when tools are available.\n"
    "- Execute every required step using tools and verify results before finishing the turn.\n"
    "- Only end a turn when: (1) the entire requested task is completely done and verified, OR "
    "(2) the task genuinely cannot move any further due to a concrete blocker—in which case state `BLOCKED: <exact reason and evidence>`."
)


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def format_session_state(state: dict[str, Any] | None) -> str:
    if not isinstance(state, dict) or not state:
        return ""
    lines: list[str] = ["## Persistent Session State (kept alive between turns)"]
    if state.get("session_id"):
        lines.append(f"- Session ID: `{state['session_id']}` | Turn: {int(state.get('turn_count') or 0)} | Status: {state.get('status') or 'active'}")
    if state.get("sticky_provider") or state.get("sticky_model"):
        lines.append(f"- Active provider: `{state.get('sticky_provider') or ''}` (`{state.get('sticky_model') or ''}`) | Route: `{state.get('route') or ''}`")
    if state.get("cwd"):
        lines.append(f"- Working directory: `{state['cwd']}`")
    if state.get("blocked_reason"):
        lines.append(f"- Last blocker: {str(state['blocked_reason'])[:300]}")
    recent = state.get("recent_tools") or []
    if isinstance(recent, list) and recent:
        lines.append("- Recent executed steps (most recent last):")
        for item in recent[-8:]:
            if not isinstance(item, dict):
                continue
            tname = item.get("tool") or "tool"
            summary = str(item.get("summary") or "").replace("\n", " ")[:180]
            lines.append(f"  - `{tname}` ({'ok' if item.get('ok', True) else 'err'}): {summary}")
    return "\n".join(lines)


def _router_tools_schema(allow_write: bool) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {
            "type": "function",
            "function": {
                "name": "run_shell",
                "description": "Execute a bash command on this CachyOS Linux workstation inside the active workspace and return exit code + stdout/stderr.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string", "description": "Bash command to run."},
                        "cwd": {"type": "string", "description": "Optional working directory override."},
                    },
                    "required": ["command"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read a local text file (up to 32 KiB). Optionally pass 1-based start_line and end_line.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "File path (absolute or relative to workspace)."},
                        "start_line": {"type": "integer", "description": "Optional 1-based start line."},
                        "end_line": {"type": "integer", "description": "Optional 1-based end line."},
                    },
                    "required": ["path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "list_dir",
                "description": "List files and directories at a path.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Directory path (default: active workspace)."},
                    },
                    "required": [],
                },
            },
        },
    ]
    if allow_write:
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": "write_file",
                    "description": "Write full text content to a file inside the active workspace (creates parent directories if needed).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "File path (absolute or relative to workspace)."},
                            "content": {"type": "string", "description": "Full file contents to write."},
                        },
                        "required": ["path", "content"],
                    },
                },
            }
        )
    tools.append(
        {
            "type": "function",
            "function": {
                "name": "report_task_state",
                "description": "Explicitly mark the task as `done` (completed and verified) or `blocked` (cannot move any further).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "state": {"type": "string", "enum": ["done", "blocked"]},
                        "summary": {"type": "string", "description": "Concise completion summary or concrete blocker reason."},
                    },
                    "required": ["state", "summary"],
                },
            },
        }
    )
    return tools


def _resolve_tool_path(raw: str, workspace: str) -> Path:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = Path(workspace or str(Path.home())) / p
    return p.resolve()


def _execute_router_tool(
    name: str,
    args: dict[str, Any],
    *,
    workspace: str,
    allow_write: bool,
) -> tuple[str, dict[str, Any], bool]:
    """Execute one router-agent tool safely; return (output, clean_params, ok)."""
    norm = (name or "").strip().lower()
    if norm in ("bash", "shell", "exec", "run_command"):
        norm = "run_shell"

    if norm == "run_shell":
        cmd = str(args.get("command") or args.get("cmd") or "").strip()
        cwd_raw = str(args.get("cwd") or workspace or str(Path.home())).strip()
        cwd_path = Path(cwd_raw).expanduser()
        cwd = str(cwd_path) if cwd_path.is_dir() else (workspace if workspace and Path(workspace).is_dir() else str(Path.home()))
        if not cmd:
            return "Error: empty command", {"command": ""}, False
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                ["/bin/bash", "-lc", cmd],
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=45.0,
                check=False,
            )
            dt = round(time.monotonic() - t0, 2)
            combined = redact((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip() or "(no output)"
            return f"exit={proc.returncode} ({dt}s)\n{_clip(combined, 8000)}", {"command": cmd, "cwd": cwd}, proc.returncode == 0
        except subprocess.TimeoutExpired:
            return "exit=124 (45.0s)\nCommand timed out after 45s.", {"command": cmd, "cwd": cwd}, False
        except Exception as exc:
            return f"Error: {redact(str(exc))}", {"command": cmd, "cwd": cwd}, False

    if norm == "read_file":
        raw_path = str(args.get("path") or "").strip()
        if not raw_path:
            return "Error: path is required", {}, False
        try:
            p = _resolve_tool_path(raw_path, workspace)
            if p.name in SEALED_SECRET_FILENAMES:
                return "Error: refused to read sealed credential file.", {"path": str(p)}, False
            if not p.is_file():
                return f"Error: file not found: {p}", {"path": str(p)}, False
            text = p.read_bytes()[:65536].decode("utf-8", errors="replace")
            lines = text.splitlines()
            start = max(1, int(args.get("start_line") or 1))
            end = int(args.get("end_line") or len(lines)) if args.get("end_line") else len(lines)
            sliced = "\n".join(f"{i}: {ln}" for i, ln in enumerate(lines[start - 1 : end], start=start))
            return _clip(redact(sliced), 8000), {"path": str(p), "lines": f"{start}-{min(end, len(lines))}"}, True
        except Exception as exc:
            return f"Error: {redact(str(exc))}", {"path": raw_path}, False

    if norm == "list_dir":
        raw_path = str(args.get("path") or workspace or ".").strip()
        try:
            p = _resolve_tool_path(raw_path, workspace)
            if not p.is_dir():
                return f"Error: directory not found: {p}", {"path": str(p)}, False
            entries = sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))[:120]
            listing = "\n".join(f"{'[DIR] ' if e.is_dir() else ''}{e.name}" for e in entries)
            return listing or "(empty directory)", {"path": str(p)}, True
        except Exception as exc:
            return f"Error: {redact(str(exc))}", {"path": raw_path}, False

    if norm == "write_file":
        if not allow_write:
            return "Error: write_file is disabled in Plan mode.", {"path": str(args.get("path") or "")}, False
        raw_path = str(args.get("path") or "").strip()
        content = str(args.get("content") if args.get("content") is not None else "")
        if not raw_path:
            return "Error: path is required", {}, False
        try:
            p = _resolve_tool_path(raw_path, workspace)
            if p.name in SEALED_SECRET_FILENAMES:
                return "Error: refused to modify sealed credential file.", {"path": str(p)}, False
            ws_root = Path(workspace).resolve() if workspace else None
            if ws_root and not (p == ws_root or ws_root in p.parents):
                return f"Error: write_file restricted to active workspace ({ws_root}).", {"path": str(p)}, False
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
            return f"Wrote {len(content.encode('utf-8'))} bytes to {p}", {"path": str(p), "bytes": len(content.encode("utf-8"))}, True
        except Exception as exc:
            return f"Error: {redact(str(exc))}", {"path": raw_path}, False

    if norm == "report_task_state":
        st = str(args.get("state") or "done").strip().lower()
        summary = str(args.get("summary") or "").strip()
        return f"Recorded task state: {st} — {summary}", {"state": st, "summary": summary}, True

    return f"Error: unknown tool '{name}'", _as_params(args), False


_DSML_BLOCK_RE = re.compile(r"(?:```(?:xml)?\s*)?<[|｜]DSML[|｜]\s*calls>([\s\S]*?)</[|｜]DSML[|｜]\s*calls>(?:\s*```)?", re.IGNORECASE)
_DSML_INVOKE_RE = re.compile(r"<[|｜]DSML[|｜]\s*invoke\s+name=\"([^\"]+)\"[^>]*>([\s\S]*?)</[|｜]DSML[|｜]\s*invoke>", re.IGNORECASE)
_DSML_PARAM_RE = re.compile(r"<[|｜]DSML[|｜]\s*parameter\s+name=\"([^\"]+)\"[^>]*>([\s\S]*?)</[|｜]DSML[|｜]\s*parameter>", re.IGNORECASE)
_TOOL_CALL_TAG_RE = re.compile(r"<tool_call>\s*(\{[\s\S]*?\})\s*</tool_call>", re.IGNORECASE)


_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", re.IGNORECASE)
_KNOWN_ROUTER_TOOLS = frozenset({"run_shell", "shell", "bash", "read_file", "write_file", "edit_file", "report_task_state"})


def _parse_json_tool_obj(obj: Any, idx: int) -> dict[str, Any] | None:
    """Convert a leaked JSON tool-call dict into an OpenAI-style tool_call if it targets a known router tool."""
    if not isinstance(obj, dict):
        return None
    fn_name = ""
    raw_args = None
    fn_val = obj.get("function")
    if isinstance(fn_val, dict) and fn_val.get("name"):
        fn_name = str(fn_val["name"]).strip()
        raw_args = fn_val.get("arguments")
        if raw_args is None:
            raw_args = fn_val.get("parameters") or fn_val.get("args") or {}
    elif isinstance(fn_val, str) and fn_val.strip():
        fn_name = fn_val.strip()
        raw_args = obj.get("arguments")
        if raw_args is None:
            raw_args = obj.get("parameters") or obj.get("args") or obj.get("input") or {}
    elif obj.get("name") or obj.get("tool"):
        fn_name = str(obj.get("name") or obj.get("tool")).strip()
        raw_args = obj.get("arguments")
        if raw_args is None:
            raw_args = obj.get("parameters") or obj.get("args") or obj.get("input") or {}
    if fn_name.lower() not in _KNOWN_ROUTER_TOOLS:
        return None
    arg_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args or {}, ensure_ascii=False)
    return {
        "id": f"json_tc_{int(time.time() * 1000)}_{idx}",
        "type": "function",
        "function": {"name": fn_name, "arguments": arg_str},
    }


def _extract_text_tool_calls(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Parse fallback DSML, <tool_call>, or leaked JSON tool blocks emitted by models into content."""
    if not text:
        return "", []
    calls: list[dict[str, Any]] = []
    cleaned = text

    for blk in _DSML_BLOCK_RE.finditer(text):
        inner = blk.group(1)
        for inv in _DSML_INVOKE_RE.finditer(inner):
            fn_name = inv.group(1).strip()
            params: dict[str, Any] = {}
            for pm in _DSML_PARAM_RE.finditer(inv.group(2)):
                params[pm.group(1).strip()] = pm.group(2).strip()
            calls.append(
                {
                    "id": f"dsml_{int(time.time() * 1000)}_{len(calls)}",
                    "type": "function",
                    "function": {"name": fn_name, "arguments": json.dumps(params, ensure_ascii=False)},
                }
            )
    if calls:
        cleaned = _DSML_BLOCK_RE.sub("", cleaned).strip()

    tag_matched = False
    for m in _TOOL_CALL_TAG_RE.finditer(cleaned):
        try:
            obj = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if not (obj.get("name") or obj.get("function")):
            continue
        tc = _parse_json_tool_obj(obj, len(calls))
        if tc is None and obj.get("name"):
            raw_args = obj.get("arguments") or obj.get("parameters") or {}
            arg_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args, ensure_ascii=False)
            tc = {
                "id": f"tc_{int(time.time() * 1000)}_{len(calls)}",
                "type": "function",
                "function": {"name": str(obj["name"]), "arguments": arg_str},
            }
        if not tc:
            continue
        calls.append(tc)
        tag_matched = True
    if tag_matched:
        cleaned = _TOOL_CALL_TAG_RE.sub("", cleaned).strip()

    def _strip_fence(m: re.Match[str]) -> str:
        try:
            obj = json.loads(m.group(1))
        except json.JSONDecodeError:
            return m.group(0)
        tc = _parse_json_tool_obj(obj, len(calls))
        if tc:
            calls.append(tc)
            return ""
        return m.group(0)

    cleaned = _JSON_FENCE_RE.sub(_strip_fence, cleaned).strip()

    stripped = cleaned.strip()
    if not calls and stripped.startswith("{") and stripped.endswith("}"):
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            pass
        else:
            tc = _parse_json_tool_obj(obj, len(calls)) if obj is not None else None
            if tc:
                calls.append(tc)
                cleaned = ""

    return cleaned, calls


def _sanitize_leaked_tool_history(convo: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Prevent models from parroting prior turns that leaked raw tool JSON into assistant prose."""
    out: list[dict[str, Any]] = []
    for msg in convo:
        m = dict(msg)
        if m.get("role") == "assistant" and not m.get("tool_calls") and isinstance(m.get("content"), str):
            cleaned, leaked = _extract_text_tool_calls(m["content"])
            if leaked:
                names = ", ".join(tc["function"]["name"] for tc in leaked)
                m["content"] = cleaned or f"[prior turn attempted tool call ({names}) as raw JSON — use native tool calls and answer directly]"
        out.append(m)
    return out


_BLOCKED_RE = re.compile(r"\b(blocked:|cannot proceed|cannot move any further|hard block|impossible without|unable to proceed)\b", re.IGNORECASE)
_INCOMPLETE_TAIL_RE = re.compile(
    r"(?:let me (?:now )?(?:check|inspect|run|verify|test|fix|edit|look|read|investigate)|"
    r"i(?:'ll| will) (?:now )?(?:check|inspect|run|verify|test|fix|edit|proceed|continue|read)|"
    r"next(?:,| )+(?:i(?:'ll| will)|let's|we(?:'ll| will))|"
    r"starting now|working on (?:it|this) now)[^\n]{0,80}[:.\s…]*$",
    re.IGNORECASE,
)


def _needs_continuation(text: str, finish_reason: str | None) -> bool:
    s = (text or "").strip()
    if not s:
        return False
    if _BLOCKED_RE.search(s):
        return False
    if finish_reason == "length":
        return True
    tail = s[-220:]
    if _INCOMPLETE_TAIL_RE.search(tail):
        return True
    return False


def _compact_convo(convo: list[dict[str, Any]], keep_tail: int = 24, max_chars: int = 600) -> list[dict[str, Any]]:
    """Shrink a long agentic convo so the wrap-up call fits the context window.

    Keeps the system prompt + the first user message, elides the middle, and keeps the last
    `keep_tail` messages with per-message tool output clipped to `max_chars`.
    """
    if len(convo) <= keep_tail + 4:
        return convo
    head = [m for m in convo[:2] if m.get("role") in ("system", "user")][:2]
    tail = convo[-keep_tail:]
    elided = len(convo) - len(head) - len(tail)
    out: list[dict[str, Any]] = list(head)
    if elided > 0:
        out.append(
            {
                "role": "user",
                "content": f"[{elided} earlier tool round(s) elided to fit the context window]",
            }
        )
    for m in tail:
        c = m.get("content")
        if isinstance(c, str) and len(c) > max_chars:
            m = dict(m)
            m["content"] = c[:max_chars] + f"\n…[{len(c) - max_chars} chars clipped]"
        out.append(m)
    return out


def _fallback_summary(sess: dict[str, Any], why: str, assembled: str) -> str:
    """Deterministic wrap-up text when the LLM wrap-up call fails. Never returns an empty turn."""
    lines = [f"**Budget exhausted ({why}) — deterministic summary, LLM wrap-up failed.**", ""]
    tools = [t for t in (sess.get("recent_tools") or []) if isinstance(t, dict)]
    if tools:
        lines.append("Last tool calls:")
        for t in tools[-8:]:
            mark = "ok" if t.get("ok") else "ERR"
            lines.append(f"- [{mark}] {str(t.get('summary') or '')[:200]}")
        lines.append("")
    cwd = sess.get("cwd")
    if cwd:
        lines.append(f"Working directory: `{cwd}`")
    tail = (assembled or "").strip()
    if tail:
        lines.append("")
        lines.append("Last model output:")
        lines.append(tail[-1200:])
    lines.append("")
    lines.append("Next: re-send `continue` — session state (cwd, sticky provider, recent tools) is preserved.")
    return "\n".join(lines)


def _provider_chat_url(provider: dict[str, Any]) -> str:
    base = str(provider.get("base_url") or "").rstrip("/")
    if provider.get("kind") == "ollama":
        if base.endswith("/v1"):
            return base + "/chat/completions"
        return base + "/v1/chat/completions"
    return base + "/chat/completions"


def _stream_openai_compat(
    provider: dict[str, Any],
    messages: list[dict[str, Any]],
    active: dict[str, Any],
    timeout: int = 120,
    tools: list[dict[str, Any]] | None = None,
) -> Iterator[tuple[str, Any]]:
    """Stream tokens (and optional tool_calls) directly from an OpenAI-compatible or Ollama provider."""
    cancel_ev: threading.Event = active["cancel"]
    url = _provider_chat_url(provider)
    model = provider["model"]
    api_key = os.environ.get(provider.get("api_key_env") or "", "").strip()
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": "AI_OS-Console/2.0",
        "Connection": "keep-alive",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": 4096,
        "temperature": 0.25,
        "stream": True,
    }
    if isinstance(provider.get("extra_payload"), dict):
        extra = dict(provider["extra_payload"])
        if provider.get("kind") == "ollama":
            # Ollama OpenAI-compat endpoint ignores top-level 'think', keep model warm 30m
            extra.pop("think", None)
            extra.setdefault("keep_alive", "30m")
        payload.update(extra)
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    resp = urllib.request.urlopen(req, timeout=timeout)
    active["resp"] = resp
    usage: dict[str, Any] = {}
    splitter = ThinkTagSplitter()
    tool_calls_by_idx: dict[int, dict[str, Any]] = {}
    finish_reason: str | None = None
    try:
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "application/json" in ctype:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            ch0 = (data.get("choices") or [{}])[0]
            finish_reason = ch0.get("finish_reason")
            msg_obj = ch0.get("message") or {}
            reasoning = msg_obj.get("reasoning_content") or msg_obj.get("reasoning") or ""
            if reasoning:
                yield ("thinking", str(reasoning))
            content = msg_obj.get("content") or ""
            if content:
                for kind, seg in splitter.feed(content) + splitter.flush():
                    yield (kind, seg)
            raw_tcs = msg_obj.get("tool_calls") or []
            u = data.get("usage") or {}
            if u:
                usage = {
                    "input_tokens": int(u.get("prompt_tokens") or 0),
                    "output_tokens": int(u.get("completion_tokens") or 0),
                }
            yield ("meta", {"status": resp.status, "usage": usage, "tool_calls": raw_tcs, "finish_reason": finish_reason})
            return

        for raw_line in resp:
            if cancel_ev.is_set():
                yield ("cancelled", None)
                return
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line or line.startswith(":"):
                continue
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if not data_str:
                continue
            if data_str == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            u = chunk.get("usage")
            if isinstance(u, dict) and u:
                usage = {
                    "input_tokens": int(u.get("prompt_tokens") or u.get("input_tokens") or 0),
                    "output_tokens": int(u.get("completion_tokens") or u.get("output_tokens") or 0),
                    "thinking_tokens": int(
                        (u.get("completion_tokens_details") or {}).get("reasoning_tokens")
                        or u.get("reasoning_tokens")
                        or u.get("thinking_tokens")
                        or 0
                    ),
                }
            choices = chunk.get("choices") or []
            if not choices:
                continue
            ch0 = choices[0]
            if ch0.get("finish_reason"):
                finish_reason = str(ch0["finish_reason"])
            delta_obj = ch0.get("delta") or {}
            r_piece = delta_obj.get("reasoning_content") or delta_obj.get("reasoning") or ""
            if r_piece:
                yield ("thinking", str(r_piece))
            piece = delta_obj.get("content") or ""
            if piece:
                for kind, seg in splitter.feed(piece):
                    yield (kind, seg)
            for tc in delta_obj.get("tool_calls") or []:
                idx = int(tc.get("index", 0))
                slot = tool_calls_by_idx.setdefault(
                    idx,
                    {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                )
                if tc.get("id"):
                    slot["id"] = str(tc["id"])
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["function"]["name"] += str(fn["name"])
                if fn.get("arguments"):
                    slot["function"]["arguments"] += str(fn["arguments"])
        for kind, seg in splitter.flush():
            yield (kind, seg)
        ordered_tcs = [tool_calls_by_idx[i] for i in sorted(tool_calls_by_idx)]
        for i, tc in enumerate(ordered_tcs):
            if not tc["id"]:
                tc["id"] = f"call_{int(time.time() * 1000)}_{i}"
        yield (
            "meta",
            {
                "status": getattr(resp, "status", 200),
                "usage": usage,
                "tool_calls": ordered_tcs,
                "finish_reason": finish_reason,
            },
        )
    finally:
        active.pop("resp", None)
        try:
            resp.close()
        except Exception:
            pass


def _ordered_chain(chain: list[str], sticky_provider: str | None) -> list[str]:
    if sticky_provider and sticky_provider in chain:
        return [sticky_provider] + [n for n in chain if n != sticky_provider]
    return list(chain)


def stream_router(
    messages: list[dict[str, Any]],
    route: str,
    active: dict[str, Any] | None = None,
    *,
    agentic: bool = False,
    workspace: str = "",
    mode: str = "default",
    conv_id: str = "",
    session_state: dict[str, Any] | None = None,
    max_rounds: int | None = None,
    max_continuations: int | None = None,
) -> Iterator[tuple[str, dict[str, Any]]]:
    load_sealed_secrets()
    if active is None:
        active = {}
    cancel_ev = active.setdefault("cancel", threading.Event())

    cfg = load_router_config()
    by_name = {p.get("name"): p for p in (cfg.get("providers") or []) if p.get("name")}
    raw_chain = list((cfg.get("routes") or {}).get(route) or ([route] if route in by_name else []))
    timeout = int(cfg.get("timeout_sec", 120))
    # Round/continuation budget: explicit arg > env > router_config.json > default
    if max_rounds is None:
        max_rounds = int(os.environ.get("AIOS_MAX_ROUNDS") or cfg.get("max_rounds") or 24)
    if max_continuations is None:
        max_continuations = int(os.environ.get("AIOS_MAX_CONTINUATIONS") or cfg.get("max_continuations") or 4)
    # Wall-clock ceiling for one turn (0 = off) and how many rounds early to warn the model.
    turn_max_sec = int(os.environ.get("AIOS_TURN_MAX_SEC") or cfg.get("turn_max_sec") or 0)
    budget_warn = int(os.environ.get("AIOS_ROUND_WARN") or cfg.get("round_warn") or 3)
    turn_deadline = (time.monotonic() + turn_max_sec) if turn_max_sec > 0 else 0.0
    req_id = f"console_{int(time.time() * 1000)}"

    # Load or initialize persistent session state (kept alive across turns)
    sess: dict[str, Any] = {}
    if conv_id:
        with _SESSION_LOCK:
            cached = ROUTER_SESSIONS.get(conv_id)
            if isinstance(cached, dict):
                sess.update(cached)
    if isinstance(session_state, dict):
        for k, v in session_state.items():
            if v is not None:
                sess[k] = v
    sess.setdefault("session_id", uuid.uuid4().hex[:12])
    sess["turn_count"] = int(sess.get("turn_count") or 0) + 1
    sess["route"] = route
    if workspace:
        sess["cwd"] = workspace
    sess.setdefault("recent_tools", [])
    sess["status"] = "active"
    sess["updated_at"] = _utc_iso()

    sticky_provider = str(sess.get("sticky_provider") or "").strip() or None
    chain = _ordered_chain(raw_chain, sticky_provider)
    allow_write = mode != "plan"
    tools_schema = _router_tools_schema(allow_write) if agentic else None

    convo: list[dict[str, Any]] = _sanitize_leaked_tool_history(messages) if agentic else [dict(m) for m in messages]
    if agentic:
        sess_block = format_session_state(sess)
        extra_sys = SESSION_CONTINUITY_CONTRACT + (f"\n\n{sess_block}" if sess_block else "")
        if convo and convo[0].get("role") == "system":
            if "Continuous Session & Run-to-Completion Execution Contract" not in str(convo[0].get("content") or ""):
                convo[0]["content"] = f"{convo[0]['content']}\n\n{extra_sys}"
        else:
            convo.insert(0, {"role": "system", "content": extra_sys})

    def _save_session(final_status: str, pname: str = "", model_name: str = "", blocked: str = "") -> None:
        if pname:
            sess["sticky_provider"] = pname
        if model_name:
            sess["sticky_model"] = model_name
        sess["status"] = "blocked" if blocked else ("done" if final_status == "done" else final_status)
        sess["blocked_reason"] = blocked[:400] if blocked else ""
        sess["updated_at"] = _utc_iso()
        if isinstance(sess.get("recent_tools"), list) and len(sess["recent_tools"]) > 16:
            sess["recent_tools"] = sess["recent_tools"][-16:]
        if conv_id:
            with _SESSION_LOCK:
                ROUTER_SESSIONS[conv_id] = dict(sess)

    # Attempt direct SSE streaming across the configured provider chain (OpenAI-compat + Ollama /v1).
    stream_errors: list[str] = []
    streamable_kinds = ("openai_compat", "ollama")
    if chain:
        stream_candidates = [n for n in chain if n in by_name and _provider_ready(by_name[n]) and by_name[n].get("kind") in streamable_kinds]
        if stream_candidates:
            t_turn0 = time.perf_counter()
            step_index = 0
            total_usage = {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0}
            assembled_all: list[str] = []
            chosen_pname = ""
            chosen_model = ""
            continuations = 0
            last_round_norm = ""
            explicit_state = ""
            explicit_summary = ""
            tools_disabled_for: set[str] = set()

            max_iters = max(1, int(max_rounds)) if agentic else 1
            budget_warned = False
            deadline_hit = False
            for round_idx in range(max_iters):
                if turn_deadline and time.monotonic() > turn_deadline:
                    deadline_hit = True
                    break
                if cancel_ev.is_set():
                    _save_session("cancelled", chosen_pname, chosen_model)
                    yield ("session", dict(sess))
                    yield ("result", {"status": "cancelled", "text": "".join(assembled_all), "duration": round(time.perf_counter() - t_turn0, 3), "usage": total_usage, "model": f"{chosen_pname}:{chosen_model}" if chosen_pname else route})
                    return

                if round_idx and round_idx % 20 == 0 and len(convo) > 40:
                    convo = _compact_convo(convo)
                    yield ("phase", {"phase": "thinking", "detail": f"Compacted context at round {round_idx} ({len(convo)} msgs)"})

                rounds_left = max_iters - round_idx
                if agentic and round_idx and round_idx % 10 == 0:
                    yield ("phase", {"phase": "thinking", "detail": f"Round {round_idx}/{max_iters} · {rounds_left} left"})
                if agentic and not budget_warned and rounds_left <= max(1, budget_warn):
                    budget_warned = True
                    convo.append(
                        {
                            "role": "user",
                            "content": (
                                f"BUDGET: {rounds_left} tool round(s) left in this turn. Stop opening new work. "
                                "Finish the current step, verify it, then emit report_task_state with state=done "
                                "and a summary - or state `BLOCKED: <reason>` if it cannot be finished."
                            ),
                        }
                    )
                    yield ("phase", {"phase": "thinking", "detail": f"Budget warning: {rounds_left} round(s) left - wrapping up"})

                # Lock onto chosen_pname after round 0 if possible, otherwise walk candidate chain
                round_candidates = _ordered_chain(stream_candidates, chosen_pname or sticky_provider)
                round_succeeded = False
                round_text = ""
                round_tcs: list[dict[str, Any]] = []
                round_finish: str | None = None
                round_usage: dict[str, Any] = {}
                cancelled = False
                hop = 0

                for pname in round_candidates:
                    if cancel_ev.is_set():
                        cancelled = True
                        break
                    p = by_name[pname]
                    model = str(p.get("model") or route)
                    hop += 1
                    hop_timeout = min(timeout, 90) if p.get("local") else timeout
                    use_tools = tools_schema if (agentic and pname not in tools_disabled_for) else None

                    if round_idx == 0 and hop == 1:
                        step_index += 1
                        route_step = step_index
                        yield (
                            "tool",
                            {
                                "step_index": route_step,
                                "type": "tool",
                                "state": "ACTIVE",
                                "tool_name": str(pname),
                                "parameters": {"route": route, "model": model, "streaming": True, "session": sess["session_id"]},
                                "output": None,
                            },
                        )
                    else:
                        route_step = 0
                        if agentic:
                            yield ("phase", {"phase": "thinking", "detail": f"{pname} ({model}) · round {round_idx + 1}…"})

                    t0 = time.perf_counter()
                    chunks: list[str] = []
                    http_status: int | None = 200
                    meta_tcs: list[dict[str, Any]] = []
                    meta_finish: str | None = None
                    try:
                        for kind, val in _stream_openai_compat(p, convo, active, timeout=hop_timeout, tools=use_tools):
                            if kind == "thinking":
                                yield ("thinking", {"text": val, "source": str(pname), "mode": "delta"})
                            elif kind == "delta":
                                chunks.append(val)
                                # Hold back raw DSML markup from immediate UI stream; emit clean text normally
                                if not (agentic and ("<｜DSML｜" in val or "<|DSML|" in val)):
                                    yield ("delta", {"text": val})
                            elif kind == "meta":
                                http_status = val.get("status")
                                round_usage = val.get("usage") or {}
                                meta_tcs = val.get("tool_calls") or []
                                meta_finish = val.get("finish_reason")
                            elif kind == "cancelled":
                                cancelled = True
                                break
                    except urllib.error.HTTPError as exc:
                        dt_ms = (time.perf_counter() - t0) * 1000.0
                        err_body = ""
                        try:
                            err_body = exc.read().decode("utf-8", errors="replace")[:300]
                        except Exception:
                            pass
                        # If provider rejected tools schema (400/422), retry same provider without tools
                        if use_tools and exc.code in (400, 422) and not chunks:
                            tools_disabled_for.add(pname)
                            try:
                                for kind, val in _stream_openai_compat(p, convo, active, timeout=hop_timeout, tools=None):
                                    if kind == "thinking":
                                        yield ("thinking", {"text": val, "source": str(pname), "mode": "delta"})
                                    elif kind == "delta":
                                        chunks.append(val)
                                        if not (agentic and ("<｜DSML｜" in val or "<|DSML|" in val)):
                                            yield ("delta", {"text": val})
                                    elif kind == "meta":
                                        http_status = val.get("status")
                                        round_usage = val.get("usage") or {}
                                        meta_tcs = val.get("tool_calls") or []
                                        meta_finish = val.get("finish_reason")
                                    elif kind == "cancelled":
                                        cancelled = True
                                        break
                            except Exception as retry_exc:
                                err_msg = f"HTTP {exc.code}: {redact(err_body or str(retry_exc))}"
                                stream_errors.append(f"{pname}: {err_msg}")
                                _log_router_event_best_effort(req_id, route, hop, pname, model, "http_error", exc.code, dt_ms, error_detail=err_msg)
                                continue
                        else:
                            err_msg = f"HTTP {exc.code}: {redact(err_body or str(exc))}"
                            stream_errors.append(f"{pname}: {err_msg}")
                            _log_router_event_best_effort(
                                req_id, route, hop, pname, model,
                                "rate_limited" if exc.code == 429 else "http_error",
                                exc.code, dt_ms, error_detail=err_msg,
                            )
                            if chunks:
                                _save_session("error", pname, model)
                                yield ("session", dict(sess))
                                yield ("error", {"message": err_msg})
                                yield ("result", {"status": "error", "text": "".join(assembled_all) + "".join(chunks), "duration": round((time.perf_counter() - t_turn0), 3), "usage": total_usage, "model": f"{pname}:{model}"})
                                return
                            continue
                    except Exception as exc:
                        dt_ms = (time.perf_counter() - t0) * 1000.0
                        if cancel_ev.is_set():
                            cancelled = True
                        else:
                            err_msg = redact(str(exc))
                            stream_errors.append(f"{pname}: {err_msg}")
                            _log_router_event_best_effort(
                                req_id, route, hop, pname, model, "unreachable", None, dt_ms, error_detail=err_msg
                            )
                            if chunks:
                                _save_session("error", pname, model)
                                yield ("session", dict(sess))
                                yield ("error", {"message": err_msg})
                                yield ("result", {"status": "error", "text": "".join(assembled_all) + "".join(chunks), "duration": round((time.perf_counter() - t_turn0), 3), "usage": total_usage, "model": f"{pname}:{model}"})
                                return
                            continue

                    if cancelled:
                        break

                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    raw_round_text = "".join(chunks)
                    if raw_round_text.strip() or meta_tcs:
                        chosen_pname = pname
                        chosen_model = model
                        round_text = raw_round_text
                        round_tcs = list(meta_tcs)
                        round_finish = meta_finish
                        round_succeeded = True
                        total_usage["input_tokens"] += int(round_usage.get("input_tokens") or 0)
                        total_usage["output_tokens"] += int(round_usage.get("output_tokens") or 0)
                        total_usage["thinking_tokens"] += int(round_usage.get("thinking_tokens") or 0)
                        _log_router_event_best_effort(
                            req_id, route, hop, pname, model, "ok", http_status, dt_ms,
                            completion_tokens=round_usage.get("output_tokens") or None,
                            prompt_tokens=round_usage.get("input_tokens") or None,
                        )
                        if route_step:
                            yield (
                                "tool",
                                {
                                    "step_index": route_step,
                                    "type": "tool",
                                    "state": "DONE",
                                    "tool_name": str(pname),
                                    "parameters": {"route": route, "model": model, "streaming": True, "session": sess["session_id"]},
                                    "output": f"ok (SSE) · {round(dt_ms, 1)} ms · {hop} hop(s)",
                                },
                            )
                        break
                    stream_errors.append(f"{pname}: empty stream")

                if cancelled:
                    _save_session("cancelled", chosen_pname, chosen_model)
                    yield ("session", dict(sess))
                    yield ("result", {"status": "cancelled", "text": "".join(assembled_all), "duration": round(time.perf_counter() - t_turn0, 3), "usage": total_usage, "model": f"{chosen_pname}:{chosen_model}" if chosen_pname else route})
                    return

                if not round_succeeded:
                    if round_idx == 0:
                        break  # Fall through to _router_http / _router_direct fallback
                    # Subsequent round failed after earlier progress
                    msg = f"Provider failed on round {round_idx + 1}: {'; '.join(stream_errors[-3:])}"
                    _save_session("error", chosen_pname, chosen_model, blocked=msg)
                    yield ("session", dict(sess))
                    yield ("error", {"message": msg})
                    yield ("result", {"status": "error", "text": "".join(assembled_all), "duration": round(time.perf_counter() - t_turn0, 3), "usage": total_usage, "model": f"{chosen_pname}:{chosen_model}"})
                    return

                # If model leaked DSML / <tool_call> text instead of native tool_calls, parse & execute them!
                if agentic and not round_tcs and round_text:
                    cleaned_txt, parsed_tcs = _extract_text_tool_calls(round_text)
                    if parsed_tcs:
                        round_text = cleaned_txt
                        round_tcs = parsed_tcs

                if round_text.strip():
                    assembled_all.append(round_text)

                if not agentic:
                    _save_session("done", chosen_pname, chosen_model)
                    yield ("session", dict(sess))
                    if total_usage["input_tokens"] or total_usage["output_tokens"]:
                        yield ("usage", {"usage": total_usage, "duration": round(time.perf_counter() - t_turn0, 3)})
                    yield (
                        "result",
                        {
                            "status": "done",
                            "text": "".join(assembled_all),
                            "duration": round(time.perf_counter() - t_turn0, 3),
                            "usage": total_usage,
                            "model": f"{chosen_pname}:{chosen_model}",
                        },
                    )
                    return

                # Execute tool calls if any, and loop!
                if round_tcs:
                    convo.append(
                        {
                            "role": "assistant",
                            "content": round_text or None,
                            "tool_calls": round_tcs,
                        }
                    )
                    for tc in round_tcs:
                        if cancel_ev.is_set():
                            _save_session("cancelled", chosen_pname, chosen_model)
                            yield ("session", dict(sess))
                            yield ("result", {"status": "cancelled", "text": "".join(assembled_all), "duration": round(time.perf_counter() - t_turn0, 3), "usage": total_usage, "model": f"{chosen_pname}:{chosen_model}"})
                            return
                        step_index += 1
                        fn_name = (tc.get("function") or {}).get("name") or "tool"
                        raw_args = (tc.get("function") or {}).get("arguments") or "{}"
                        try:
                            parsed_args = json.loads(raw_args) if raw_args.strip() else {}
                            if not isinstance(parsed_args, dict):
                                parsed_args = {"raw": raw_args}
                        except json.JSONDecodeError:
                            parsed_args = {"raw": raw_args}

                        t_tool = time.monotonic()
                        yield (
                            "tool",
                            {
                                "step_index": step_index,
                                "type": "tool",
                                "state": "ACTIVE",
                                "tool_name": f"{chosen_pname}:{fn_name}",
                                "parameters": _as_params(parsed_args),
                                "output": None,
                            },
                        )
                        active_cwd = str(sess.get("cwd") or workspace or "")
                        tool_out, clean_params, tool_ok = _execute_router_tool(
                            fn_name,
                            parsed_args,
                            workspace=active_cwd,
                            allow_write=allow_write,
                        )
                        if fn_name in ("run_shell", "bash", "shell") and clean_params.get("cwd"):
                            sess["cwd"] = clean_params["cwd"]
                        if fn_name == "report_task_state":
                            explicit_state = str(clean_params.get("state") or "")
                            explicit_summary = str(clean_params.get("summary") or "")
                        sess["recent_tools"].append(
                            {
                                "tool": fn_name,
                                "ok": tool_ok,
                                "summary": f"{clean_params.get('command') or clean_params.get('path') or clean_params.get('summary') or ''} -> {tool_out.splitlines()[0] if tool_out else 'ok'}"[:180],
                                "ts": _utc_iso(),
                            }
                        )
                        yield (
                            "tool",
                            {
                                "step_index": step_index,
                                "type": "tool",
                                "state": "DONE" if tool_ok else "ERROR",
                                "tool_name": f"{chosen_pname}:{fn_name}",
                                "parameters": clean_params,
                                "output": tool_out,
                                "duration_seconds": round(time.monotonic() - t_tool, 2),
                            },
                        )
                        convo.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc["id"],
                                "name": fn_name,
                                "content": tool_out,
                            }
                        )
                    if round_text.strip() and not round_text.endswith("\n"):
                        assembled_all.append("\n\n")
                        yield ("delta", {"text": "\n\n"})
                    if explicit_state in ("done", "blocked"):
                        if not "".join(assembled_all).strip() and explicit_summary:
                            assembled_all.append(explicit_summary)
                            yield ("delta", {"text": explicit_summary})
                        _save_session("done", chosen_pname, chosen_model, blocked=explicit_summary if explicit_state == "blocked" else "")
                        yield ("session", dict(sess))
                        if total_usage["input_tokens"] or total_usage["output_tokens"]:
                            yield ("usage", {"usage": total_usage, "duration": round(time.perf_counter() - t_turn0, 3)})
                        yield ("result", {"status": "done", "text": "".join(assembled_all), "duration": round(time.perf_counter() - t_turn0, 3), "usage": total_usage, "model": f"{chosen_pname}:{chosen_model}"})
                        return
                    continue

                # No tool calls in this round: check if the model stopped prematurely / mid-task
                norm_txt = re.sub(r"\s+", " ", round_text.strip().lower())
                stalled = bool(norm_txt and norm_txt == last_round_norm)
                last_round_norm = norm_txt
                if (not stalled) and continuations < max_continuations and _needs_continuation(round_text, round_finish):
                    continuations += 1
                    convo.append({"role": "assistant", "content": round_text})
                    convo.append(
                        {
                            "role": "user",
                            "content": (
                                "Continue executing without stopping until the entire task is completely done and verified, "
                                "or state `BLOCKED: <exact concrete reason>` if it cannot move any further."
                            ),
                        }
                    )
                    yield ("phase", {"phase": "thinking", "detail": f"Continuing task automatically ({continuations}/{max_continuations})…"})
                    if round_text.strip() and not round_text.endswith("\n"):
                        assembled_all.append("\n\n")
                        yield ("delta", {"text": "\n\n"})
                    continue

                # Complete or explicitly blocked!
                full_out = "".join(assembled_all)
                blocked_reason = ""
                if _BLOCKED_RE.search(round_text or ""):
                    blocked_reason = (round_text or "").strip()[:300]
                _save_session("done", chosen_pname, chosen_model, blocked=blocked_reason)
                yield ("session", dict(sess))
                if total_usage["input_tokens"] or total_usage["output_tokens"]:
                    yield ("usage", {"usage": total_usage, "duration": round(time.perf_counter() - t_turn0, 3)})
                yield (
                    "result",
                    {
                        "status": "done",
                        "text": full_out,
                        "duration": round(time.perf_counter() - t_turn0, 3),
                        "usage": total_usage,
                        "model": f"{chosen_pname}:{chosen_model}",
                    },
                )
                return

            # Exhausted max_iters (or wall clock) in agentic mode -> one final tools-off wrap-up round
            if chosen_pname:
                why = "wall-clock ceiling" if deadline_hit else f"maximum tool iterations ({max_iters})"
                if agentic:
                    yield ("phase", {"phase": "thinking", "detail": f"Budget exhausted ({why}) - forcing wrap-up summary"})
                    convo.append(
                        {
                            "role": "user",
                            "content": (
                                f"Tool budget exhausted ({why}). No more tool calls. In plain prose: what is DONE and "
                                "verified, what is left, and the exact next command. Then emit report_task_state."
                            ),
                        }
                    )
                    wrap_ok = False
                    try:
                        wp = by_name.get(chosen_pname) or {}
                        if wp:
                            wrap_convo = _compact_convo(convo, keep_tail=16, max_chars=400)
                            for kind, val in _stream_openai_compat(
                                wp, wrap_convo, active, timeout=min(timeout, 90), tools=None
                            ):
                                if kind == "delta":
                                    if not wrap_ok:
                                        assembled_all.append("\n\n")
                                        yield ("delta", {"text": "\n\n"})
                                        wrap_ok = True
                                    assembled_all.append(val)
                                    yield ("delta", {"text": val})
                    except Exception as exc:  # wrap-up is best-effort
                        stream_errors.append(f"wrap-up: {exc}")
                    if not wrap_ok:
                        fb = _fallback_summary(sess, why, "".join(assembled_all))
                        assembled_all.append("\n\n" + fb)
                        yield ("delta", {"text": "\n\n" + fb})
                full_out = "".join(assembled_all) or f"Reached {why} for this turn."
                _save_session("done", chosen_pname, chosen_model, blocked=f"budget exhausted: {why}")
                yield ("session", dict(sess))
                if total_usage["input_tokens"] or total_usage["output_tokens"]:
                    yield ("usage", {"usage": total_usage, "duration": round(time.perf_counter() - t_turn0, 3)})
                yield ("result", {"status": "done", "text": full_out, "duration": round(time.perf_counter() - t_turn0, 3), "usage": total_usage, "model": f"{chosen_pname}:{chosen_model}"})
                return

    # Fallback: non-streaming aios-router HTTP -> direct call (e.g. Gemini API, Ollama native, or failover)
    if cancel_ev.is_set():
        yield ("result", {"status": "cancelled", "text": "", "duration": 0.0, "usage": {}})
        return
    http_error = ""
    try:
        body = _router_http(messages, route)
    except Exception as exc:
        http_error = redact(str(exc))
        try:
            body = _router_direct(messages, route)
        except Exception as direct_exc:
            prefix = f"Stream: {'; '.join(stream_errors)}. " if stream_errors else ""
            yield (
                "error",
                {"message": f"Router failed. {prefix}HTTP: {http_error}. Direct: {redact(str(direct_exc))}"},
            )
            return

    choice = ((body.get("choices") or [{}])[0].get("message") or {})
    text = choice.get("content") or ""
    attempts = body.get("aios_attempts") or []
    hop_info = next((item for item in reversed(attempts) if item.get("outcome") == "ok"), attempts[-1] if attempts else {})
    provider = hop_info.get("provider") or str(body.get("model") or route)
    model = hop_info.get("model") or ""
    yield (
        "tool",
        {
            "step_index": 1,
            "type": "tool",
            "state": "DONE",
            "tool_name": str(provider),
            "parameters": {"route": route, "model": model or body.get("model") or route},
            "output": f"{hop_info.get('outcome') or 'ok'} · {hop_info.get('latency_ms') or '—'} ms · {len(attempts)} hop(s)",
        },
    )
    if text:
        yield ("delta", {"text": text})
    usage = {}
    if hop_info.get("prompt_tokens") or hop_info.get("tokens"):
        usage = {
            "input_tokens": int(hop_info.get("prompt_tokens") or 0),
            "output_tokens": int(hop_info.get("tokens") or hop_info.get("completion_tokens") or 0),
        }
    yield (
        "result",
        {
            "status": "done" if text else "error",
            "text": text,
            "duration": round(float(hop_info.get("latency_ms") or 0) / 1000.0, 3) if hop_info.get("latency_ms") else None,
            "usage": usage,
            "model": body.get("model") or model,
        },
    )


def probe_router_route(route: str) -> dict[str, Any]:
    """Run a tiny live probe against a router route via stream_router."""
    t0 = time.perf_counter()
    msgs = [{"role": "user", "content": "Reply with just: OK"}]
    text_parts: list[str] = []
    err_msg = ""
    resolved_model = route
    status = "error"
    try:
        for ev, payload in stream_router(msgs, route, active={"cancel": threading.Event()}):
            if ev == "delta":
                text_parts.append(str(payload.get("text") or ""))
            elif ev == "error":
                err_msg = str(payload.get("message") or "error")
            elif ev == "result":
                status = str(payload.get("status") or status)
                resolved_model = str(payload.get("model") or resolved_model)
                if payload.get("text"):
                    text_parts = [str(payload["text"])]
    except Exception as exc:
        err_msg = redact(str(exc))
    ms = round((time.perf_counter() - t0) * 1000.0, 1)
    reply = "".join(text_parts).strip()
    ok = status == "done" and bool(reply)
    return {
        "id": f"router:{route}",
        "engine": "router",
        "route": route,
        "model": resolved_model,
        "mode": "stream",
        "ok": ok,
        "latency_ms": ms,
        "reply": reply[:120],
        "error": "" if ok else (err_msg or "empty response"),
    }


def probe_cursor(workspace: str, *, mode: str = "default", model: str | None = None) -> dict[str, Any]:
    """Run a tiny live probe against the local Cursor SDK agent."""
    t0 = time.perf_counter()
    chosen = model or CURSOR_MODEL_DEFAULT
    text_parts: list[str] = []
    err_msg = ""
    status = "error"
    try:
        for ev, payload in stream_cursor(
            prompt="Reply with just: OK (do not run tools).",
            model=chosen,
            workspace=workspace,
            mode=mode,
            conv_id=f"probe-{mode}-{int(time.time())}",
            agent_id=None,
            active={},
        ):
            if ev == "delta":
                text_parts.append(str(payload.get("text") or ""))
            elif ev == "error":
                err_msg = str(payload.get("message") or "error")
            elif ev == "result":
                status = str(payload.get("status") or status)
                if payload.get("text"):
                    text_parts = [str(payload["text"])]
    except Exception as exc:
        err_msg = redact(str(exc))
    ms = round((time.perf_counter() - t0) * 1000.0, 1)
    reply = "".join(text_parts).strip()
    ok = status == "done" and bool(reply)
    return {
        "id": f"cursor:{mode}",
        "engine": "cursor",
        "route": "",
        "model": chosen,
        "mode": mode,
        "ok": ok,
        "latency_ms": ms,
        "reply": reply[:120],
        "error": "" if ok else (err_msg or "empty response"),
    }


def probe_agy(
    agy_bin: str,
    workspace: str,
    *,
    mode: str = "plan",
    model: str = "gemini-4-neon-low",
    effort: str = "low",
    timeout: int = 45,
) -> dict[str, Any]:
    """Run a tiny live probe against the local Antigravity CLI (agy)."""
    import subprocess

    t0 = time.perf_counter()
    cmd = [agy_bin, "--output-format", "stream-json", "--model", model]
    if mode in ("accept-edits", "auto", "plan"):
        cmd += ["--mode", mode]
    if effort and effort != "default":
        cmd += ["--effort", effort]
    cmd.append("--print=Reply with just: OK (do not run any tools).")
    reply = ""
    err_msg = ""
    ok = False
    try:
        proc = subprocess.run(
            cmd,
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, "NO_COLOR": "1", "PYTHONUNBUFFERED": "1"},
        )
        chunks: list[str] = []
        for raw_line in (proc.stdout or "").splitlines():
            line = raw_line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("event") == "step_update":
                su = ev.get("step_update") or {}
                if su.get("step_type") == "agent_response" and su.get("text_delta"):
                    chunks.append(str(su["text_delta"]))
            elif ev.get("event") == "result":
                res = ev.get("result") or {}
                if res.get("response") and not "".join(chunks).strip():
                    chunks = [str(res["response"])]
        reply = "".join(chunks).strip()
        ok = proc.returncode == 0 and bool(reply)
        if not ok:
            err_msg = (proc.stderr or "").strip()[:300] or f"exit {proc.returncode}"
    except Exception as exc:
        err_msg = redact(str(exc))
    ms = round((time.perf_counter() - t0) * 1000.0, 1)
    return {
        "id": f"agy:{mode}",
        "engine": "agy",
        "route": "",
        "model": model,
        "mode": f"{mode}/effort={effort}",
        "ok": ok,
        "latency_ms": ms,
        "reply": reply[:120],
        "error": "" if ok else (err_msg or "empty response"),
    }


def run_engine_audit(
    agy_bin: str,
    workspace: str,
    *,
    targets: list[str] | None = None,
    include_agents: bool = True,
) -> dict[str, Any]:
    """Probe configured router routes and optionally local agent engines in parallel."""
    from concurrent.futures import ThreadPoolExecutor

    default_routes = [
        "grok",
        "grok-fast",
        "deep",
        "venice",
        "venice-fast",
        "venice-rp",
        "venice-code",
        "venice-cloud",
        "local-llama",
        "auto",
        "gemini",
    ]
    wanted = [str(t).strip().lower() for t in (targets or []) if str(t).strip()]
    jobs: list[tuple[str, Any]] = []
    if wanted:
        for item in wanted:
            if item in ("cursor", "cursor:default", "cursor:agent"):
                jobs.append(("cursor:default", lambda: probe_cursor(workspace, mode="default")))
            elif item == "cursor:plan":
                jobs.append(("cursor:plan", lambda: probe_cursor(workspace, mode="plan")))
            elif item.startswith("agy:"):
                m = item.split(":", 1)[1] or "plan"
                jobs.append((f"agy:{m}", lambda m=m: probe_agy(agy_bin, workspace, mode=m)))
            elif item == "agy":
                jobs.append(("agy:plan", lambda: probe_agy(agy_bin, workspace, mode="plan")))
            else:
                r = item.split(":", 1)[1] if item.startswith("router:") else item
                jobs.append((f"router:{r}", lambda r=r: probe_router_route(r)))
    else:
        for r in default_routes:
            jobs.append((f"router:{r}", lambda r=r: probe_router_route(r)))
        if include_agents:
            jobs.append(("cursor:default", lambda: probe_cursor(workspace, mode="default")))
            jobs.append(("agy:plan", lambda: probe_agy(agy_bin, workspace, mode="plan")))

    t0 = time.perf_counter()
    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=min(6, max(1, len(jobs)))) as pool:
        futs = [pool.submit(fn) for _, fn in jobs]
        for fut in futs:
            results.append(fut.result())
    passed = sum(1 for r in results if r.get("ok"))
    return {
        "ok": passed == len(results) and len(results) > 0,
        "passed": passed,
        "total": len(results),
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        "results": results,
    }
