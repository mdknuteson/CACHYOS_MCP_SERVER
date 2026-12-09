#!/usr/bin/env python3
"""
aios_router.py - Multi-AI Hybrid Orchestration, Monitoring & Fallback Gateway for AI_OS.

Features:
  - Routes across local (Ollama MoE qwen3:30b-a3b, llama-server) and configured cloud
    providers (Venice AI, xAI Grok, Gemini, OpenRouter, OpenAI, Anthropic — API keys
    loaded strictly from sealed ~/.config/aios/secrets.env or env vars).
  - Hybrid Local + Cloud Collaboration modes:
      triage       Local MoE classifies privacy/complexity ($0), answers private/simple
                   tasks locally, or escalates hard tasks to fast/deep cloud APIs.
      draft-review Local MoE writes the fast $0 draft; a cloud frontier reviewer critiques
                   and sharpens it for bugs, blind spots, and precision.
      council      Parallel fan-out across Cloud + Local members; Local MoE synthesizes
                   consensus and flags disagreements ($0 synthesis).
  - Monitors every call in /mnt/nvme-fast/scratch/router.db:
      latency_ms, prompt_tokens, completion_tokens, tokens_per_sec, http_status,
      outcome, fallback hops, and provider health.
  - CLI modes:
      aios-router health
      aios-router ask "<prompt>" [--route auto|local|venice|grok|grok-fast|deep|cloud-first]
      aios-router triage "<prompt>" [--max-tokens 1024]
      aios-router draft-review "<prompt>" [--reviewer grok-cloud]
      aios-router council "<prompt>" [--members venice-cloud,grok-cloud,local-moe] [--judge local-moe]
      aios-router compare "<prompt>" [--providers local-moe,venice-cloud,grok-fast]
      aios-router stats
      aios-router serve [--port 8099]
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import http.server
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

CONFIG_PATH = Path("/home/mknuteson/AI_OS/router_config.json")
ROUTER_DB = Path("/mnt/nvme-fast/scratch/router.db")
SECRETS_ENV_PATH = Path.home() / ".config" / "aios" / "secrets.env"


def _has_control_chars(val: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in val)


def load_secrets_env() -> None:
    """Load sealed local ~/.config/aios/secrets.env into os.environ (without overwriting explicit env)."""
    if not SECRETS_ENV_PATH.is_file():
        return
    try:
        for line in SECRETS_ENV_PATH.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and v and not _has_control_chars(v) and k not in os.environ:
                os.environ[k] = v
    except OSError:
        pass


load_secrets_env()

SCHEMA = """
PRAGMA journal_mode = DELETE;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS routing_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    request_id TEXT NOT NULL,
    route TEXT NOT NULL,
    hop INTEGER NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    outcome TEXT NOT NULL,
    http_status INTEGER,
    latency_ms REAL,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    tokens_per_sec REAL,
    error_detail TEXT
);

CREATE INDEX IF NOT EXISTS idx_re_ts ON routing_events(ts);
CREATE INDEX IF NOT EXISTS idx_re_provider ON routing_events(provider, outcome);
"""

# Conservative heuristic to classify explicit inability / decline responses for telemetry & failover
DECLINE_PATTERNS = [
    re.compile(r"(?i)^\s*(i(?:'m|\s+am)\s+sorry|i\s+apologize|sorry),?\s+(but\s+)?(i\s+can'?t|i\s+cannot|i\s+am\s+unable\s+to|i\s+won'?t)\b"),
    re.compile(r"(?i)^\s*(i\s+cannot|i\s+can'?t|i\s+am\s+not\s+able\s+to|i\s+am\s+unable\s+to)\s+(assist|help|fulfill|comply|provide|answer)\b"),
    re.compile(r"(?i)\bas\s+an\s+ai(\s+language\s+model)?,?\s+i\s+(cannot|can'?t|am\s+unable)\b"),
]


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def load_config() -> dict[str, Any]:
    return json.loads(CONFIG_PATH.read_text())


def open_db(ro: bool = False) -> sqlite3.Connection:
    if ro:
        conn = sqlite3.connect(f"file:{ROUTER_DB}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn
    ROUTER_DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(ROUTER_DB))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    # Safe live migration for older router.db instances without prompt_tokens
    cols = {r[1] for r in conn.execute("PRAGMA table_info(routing_events)")}
    if "prompt_tokens" not in cols:
        conn.execute("ALTER TABLE routing_events ADD COLUMN prompt_tokens INTEGER")
    return conn


def log_event(
    request_id: str,
    route: str,
    hop: int,
    provider: str,
    model: str,
    outcome: str,
    http_status: int | None,
    latency_ms: float,
    completion_tokens: int | None = None,
    error_detail: str = "",
    prompt_tokens: int | None = None,
) -> None:
    tps = round(completion_tokens / (latency_ms / 1000.0), 2) if (completion_tokens and latency_ms > 0) else None
    try:
        conn = open_db(ro=False)
        with conn:
            conn.execute(
                """INSERT INTO routing_events
                   (ts, request_id, route, hop, provider, model, outcome, http_status, latency_ms, prompt_tokens, completion_tokens, tokens_per_sec, error_detail)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (utc_now(), request_id, route, hop, provider, model, outcome, http_status, round(latency_ms, 1), prompt_tokens, completion_tokens, tps, error_detail[:400]),
            )
        conn.close()
    except Exception:
        pass


def classify_text(text: str) -> str:
    stripped = (text or "").strip()
    if not stripped:
        return "empty"
    head = stripped[:320]
    for pat in DECLINE_PATTERNS:
        if pat.search(head):
            return "declined"
    return "ok"


def provider_configured(p: dict[str, Any]) -> tuple[bool, str]:
    key_env = p.get("api_key_env") or ""
    if key_env:
        val = os.environ.get(key_env, "")
        if not val:
            return False, f"env {key_env} not set"
        if _has_control_chars(val):
            return False, f"env {key_env} has invalid control char"
    return True, "configured"


def probe_provider(p: dict[str, Any], timeout: float = 2.0) -> dict[str, Any]:
    ok_cfg, reason = provider_configured(p)
    if not ok_cfg:
        return {"name": p["name"], "status": "unconfigured", "detail": reason, "latency_ms": None}

    t0 = time.perf_counter()
    if p.get("local"):
        url = (p["base_url"].rstrip("/") + "/api/tags") if p.get("kind") == "ollama" else (p["base_url"].rstrip("/") + "/models")
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8", errors="replace"))
                if p.get("kind") == "ollama":
                    models = [m.get("name", "") for m in body.get("models", [])]
                else:
                    models = [m.get("id", "") for m in body.get("data", [])]
                return {
                    "name": p["name"],
                    "status": "ready",
                    "detail": f"models={models[:3]}" if models else "online",
                    "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                }
        except Exception as e:
            return {"name": p["name"], "status": "offline", "detail": str(e)[:80], "latency_ms": round((time.perf_counter() - t0) * 1000, 1)}

    return {"name": p["name"], "status": "key_ready", "detail": f"model={p['model']} ({p['api_key_env']} set)", "latency_ms": 0.0}


def call_provider(
    p: dict[str, Any],
    messages: list[dict[str, str]],
    timeout: int = 90,
    max_tokens: int = 1024,
    temperature: float = 0.2,
    extra_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ok_cfg, reason = provider_configured(p)
    if not ok_cfg:
        return {"outcome": "unconfigured", "http_status": None, "latency_ms": 0.0, "text": "", "prompt_tokens": None, "tokens": None, "error": reason}

    kind = p["kind"]
    model = p["model"]
    api_key = os.environ.get(p.get("api_key_env") or "", "")
    headers = {"Content-Type": "application/json", "User-Agent": "AI_OS-Router/1.1"}

    if kind == "openai_compat":
        url = p["base_url"].rstrip("/") + "/chat/completions"
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload = {"model": model, "messages": messages, "max_tokens": max_tokens, "temperature": temperature}
        if isinstance(p.get("extra_payload"), dict):
            payload.update(p["extra_payload"])
        if isinstance(extra_override, dict):
            payload.update(extra_override)
    elif kind == "ollama":
        url = p["base_url"].rstrip("/") + "/api/chat"
        payload = {
            "model": model,
            "messages": messages,
            "stream": False,
            "options": {"num_predict": max_tokens, "temperature": temperature},
        }
        if isinstance(p.get("extra_payload"), dict):
            payload.update(p["extra_payload"])
        if isinstance(extra_override, dict):
            payload.update(extra_override)
    elif kind == "gemini":
        url = f"{p['base_url'].rstrip('/')}/models/{model}:generateContent"
        headers["x-goog-api-key"] = api_key
        contents = []
        for m in messages:
            role = "model" if m["role"] == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": m["content"]}]})
        payload = {"contents": contents, "generationConfig": {"maxOutputTokens": max_tokens, "temperature": temperature}}
    elif kind == "anthropic":
        url = p["base_url"].rstrip("/") + "/messages"
        headers["x-api-key"] = api_key
        headers["anthropic-version"] = "2023-06-01"
        sys_parts = [m["content"] for m in messages if m["role"] == "system"]
        chat_msgs = [m for m in messages if m["role"] != "system"]
        payload = {"model": model, "max_tokens": max_tokens, "temperature": temperature, "messages": chat_msgs}
        if sys_parts:
            payload["system"] = "\n".join(sys_parts)
    else:
        return {"outcome": "http_error", "http_status": None, "latency_ms": 0.0, "text": "", "prompt_tokens": None, "tokens": None, "error": f"unknown kind {kind}"}

    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8", errors="replace")
            dt = (time.perf_counter() - t0) * 1000
            data = json.loads(raw)
            text = ""
            prompt_tokens = None
            tokens = None
            if kind == "openai_compat":
                choices = data.get("choices") or []
                if choices:
                    text = (choices[0].get("message") or {}).get("content") or ""
                usage = data.get("usage") or {}
                prompt_tokens = usage.get("prompt_tokens")
                tokens = usage.get("completion_tokens")
            elif kind == "ollama":
                text = (data.get("message") or {}).get("content") or ""
                prompt_tokens = data.get("prompt_eval_count")
                tokens = data.get("eval_count")
            elif kind == "gemini":
                cands = data.get("candidates") or []
                if cands:
                    parts = (cands[0].get("content") or {}).get("parts") or []
                    text = "".join(pt.get("text", "") for pt in parts)
                meta = data.get("usageMetadata") or {}
                prompt_tokens = meta.get("promptTokenCount")
                tokens = meta.get("candidatesTokenCount")
            elif kind == "anthropic":
                blocks = data.get("content") or []
                text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
                usage = data.get("usage") or {}
                prompt_tokens = usage.get("input_tokens")
                tokens = usage.get("output_tokens")

            outcome = classify_text(text)
            return {
                "outcome": outcome,
                "http_status": status,
                "latency_ms": dt,
                "text": text,
                "prompt_tokens": prompt_tokens,
                "tokens": tokens,
                "error": "",
            }
    except urllib.error.HTTPError as e:
        dt = (time.perf_counter() - t0) * 1000
        outcome = "rate_limited" if e.code == 429 else "http_error"
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        return {"outcome": outcome, "http_status": e.code, "latency_ms": dt, "text": "", "prompt_tokens": None, "tokens": None, "error": f"HTTP {e.code}: {body}"}
    except TimeoutError:
        dt = (time.perf_counter() - t0) * 1000
        return {"outcome": "timeout", "http_status": None, "latency_ms": dt, "text": "", "prompt_tokens": None, "tokens": None, "error": f"timeout after {timeout}s"}
    except Exception as e:
        dt = (time.perf_counter() - t0) * 1000
        return {"outcome": "unreachable", "http_status": None, "latency_ms": dt, "text": "", "prompt_tokens": None, "tokens": None, "error": str(e)[:250]}


def route_chat(
    messages: list[dict[str, str]],
    route_name: str = "auto",
    max_tokens: int = 1024,
    temperature: float = 0.2,
    extra_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cfg = load_config()
    by_name = {p["name"]: p for p in cfg["providers"]}
    chain = cfg["routes"].get(route_name)
    if not chain:
        chain = [route_name] if route_name in by_name else cfg["routes"][cfg["default_route"]]
    timeout = int(cfg.get("timeout_sec", 90))
    req_id = f"req_{int(time.time()*1000)}"
    attempts = []

    for hop, pname in enumerate(chain, start=1):
        p = by_name.get(pname)
        if not p:
            continue
        ok_cfg, reason = provider_configured(p)
        if not ok_cfg:
            attempts.append({"provider": pname, "outcome": "skipped_unconfigured", "detail": reason})
            continue

        pname_l = pname.lower()
        is_local = bool(p.get("local")) or "local" in pname_l
        hop_timeout = min(timeout, 18) if is_local else timeout
        res = call_provider(p, messages, timeout=hop_timeout, max_tokens=max_tokens, temperature=temperature, extra_override=extra_override)
        log_event(
            req_id,
            route_name,
            hop,
            pname,
            p["model"],
            res["outcome"],
            res["http_status"],
            res["latency_ms"],
            res["tokens"],
            res["error"],
            prompt_tokens=res["prompt_tokens"],
        )
        attempts.append({
            "provider": pname,
            "model": p["model"],
            "outcome": res["outcome"],
            "latency_ms": round(res["latency_ms"], 1),
            "prompt_tokens": res["prompt_tokens"],
            "tokens": res["tokens"],
            "error": res["error"],
        })
        if res["outcome"] == "ok":
            return {"ok": True, "request_id": req_id, "provider": pname, "model": p["model"], "text": res["text"], "attempts": attempts}

    return {"ok": False, "request_id": req_id, "provider": None, "model": None, "text": "", "attempts": attempts}


# ---------------- HYBRID LOCAL + CLOUD COLLABORATION MODES ----------------

def _extract_json_obj(text: str) -> dict[str, Any]:
    s = (text or "").strip()
    m = re.search(r"\{.*\}", s, re.DOTALL)
    if not m:
        return {}
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def hybrid_triage(prompt: str, max_tokens: int = 1024, system: str | None = None) -> dict[str, Any]:
    """
    Local MoE ($0, 100% private) triages the request first:
      - 'local': private/OS-local/simple -> answered locally with zero cloud calls.
      - 'fast_cloud': general coding/analysis -> escalated to venice-cloud / grok-fast.
      - 'deep_cloud': hard reasoning/architecture/multi-step -> escalated to grok-cloud / grok-deep.
    """
    triage_sys = (
        'Return ONLY JSON with keys "tier" ("local"|"fast_cloud"|"deep_cloud") and "reason" (under 12 words). '
        'Use "local" for private logs/credentials/personal paths/simple tasks; '
        '"fast_cloud" for general coding/writing without secrets; '
        '"deep_cloud" for hard architecture, math, or subtle debugging without secrets.'
    )
    triage_res = route_chat(
        [{"role": "system", "content": triage_sys}, {"role": "user", "content": prompt}],
        route_name="local",
        max_tokens=80,
        temperature=0.0,
        extra_override={"format": "json"},
    )
    decision = _extract_json_obj(triage_res.get("text", ""))
    tier = decision.get("tier", "local")
    reason = decision.get("reason", "defaulted to local")
    target_route = {"local": "local", "fast_cloud": "cloud-first", "deep_cloud": "deep"}.get(tier, "local")

    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    ans = route_chat(msgs, route_name=target_route, max_tokens=max_tokens)
    ans["triage"] = {"tier": tier, "target_route": target_route, "reason": reason, "triage_ms": (triage_res["attempts"][-1]["latency_ms"] if triage_res["attempts"] else None)}
    return ans


def hybrid_draft_review(prompt: str, reviewer: str = "grok-cloud", max_tokens: int = 1024) -> dict[str, Any]:
    """
    Local MoE writes a fast $0 draft; a frontier cloud model critiques & sharpens it.
    """
    draft = route_chat(
        [
            {"role": "system", "content": "Produce a clear, direct, concise draft answer. Do not pad."},
            {"role": "user", "content": prompt},
        ],
        route_name="local",
        max_tokens=max_tokens,
        temperature=0.2,
    )
    if not draft["ok"]:
        return route_chat([{"role": "user", "content": prompt}], route_name=reviewer, max_tokens=max_tokens)

    review_prompt = (
        f"Original request:\n{prompt}\n\n"
        f"Draft from local small LLM ({draft['model']}):\n{draft['text']}\n\n"
        "Review the draft rigorously: fix any factual, logical, code, or security flaws, "
        "tighten weak spots, and output the improved final answer followed by a 2-bullet 'Changes Made' summary."
    )
    reviewed = route_chat(
        [{"role": "user", "content": review_prompt}],
        route_name=reviewer,
        max_tokens=max_tokens,
        temperature=0.2,
    )
    return {
        "ok": reviewed["ok"],
        "request_id": reviewed["request_id"],
        "provider": f"{draft['provider']} -> {reviewed['provider']}",
        "model": f"{draft['model']} -> {reviewed['model']}",
        "text": reviewed["text"] if reviewed["ok"] else draft["text"],
        "draft": draft,
        "review": reviewed,
        "attempts": draft["attempts"] + reviewed["attempts"],
    }


def hybrid_council(prompt: str, members: list[str], judge: str = "local-moe", max_tokens: int = 768) -> dict[str, Any]:
    """
    Fan out in parallel across Cloud + Local members, then have the judge (default: local-moe at $0)
    synthesize consensus, surface disagreements, and deliver one verified answer.
    """
    cfg = load_config()
    by_name = {p["name"]: p for p in cfg["providers"]}
    chosen = []
    for name in members:
        p = by_name.get(name)
        if p and provider_configured(p)[0]:
            chosen.append(p)
    if not chosen:
        return {"ok": False, "request_id": f"council_{int(time.time()*1000)}", "provider": None, "model": None, "text": "", "members": [], "attempts": []}

    req_id = f"council_{int(time.time()*1000)}"
    msgs = [{"role": "user", "content": prompt}]
    timeout = int(cfg.get("timeout_sec", 90))
    member_results: list[dict[str, Any]] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(chosen)) as ex:
        futs = {ex.submit(call_provider, p, msgs, timeout, max_tokens, 0.2): p for p in chosen}
        for fut in concurrent.futures.as_completed(futs):
            p = futs[fut]
            r = fut.result()
            log_event(req_id, "council:member", 1, p["name"], p["model"], r["outcome"], r["http_status"], r["latency_ms"], r["tokens"], r["error"], prompt_tokens=r["prompt_tokens"])
            member_results.append({
                "provider": p["name"],
                "model": p["model"],
                "outcome": r["outcome"],
                "latency_ms": round(r["latency_ms"], 1),
                "prompt_tokens": r["prompt_tokens"],
                "tokens": r["tokens"],
                "text": r["text"],
                "error": r["error"],
            })

    good = [m for m in member_results if m["outcome"] == "ok"]
    if not good:
        return {"ok": False, "request_id": req_id, "provider": None, "model": None, "text": "", "members": member_results, "attempts": member_results}

    if len(good) == 1:
        only = good[0]
        return {"ok": True, "request_id": req_id, "provider": only["provider"], "model": only["model"], "text": only["text"], "members": member_results, "attempts": member_results}

    dossier = "\n\n".join(f"--- MEMBER: {m['provider']} ({m['model']}) ---\n{m['text']}" for m in good)
    use_json_judge = judge in ("local-moe", "local")
    if use_json_judge:
        synth_prompt = (
            f"User question:\n{prompt}\n\n"
            f"Independent answers from {len(good)} models:\n\n{dossier}\n\n"
            'Return ONLY JSON with keys "synthesis" (concise unified answer combining strongest consensus) '
            'and "disagreements" (short note on any meaningful differences or blind spots, or "none").'
        )
        synth = route_chat(
            [{"role": "user", "content": synth_prompt}],
            route_name=judge,
            max_tokens=max_tokens,
            temperature=0.1,
            extra_override={"format": "json"},
        )
        obj = _extract_json_obj(synth.get("text", ""))
        if obj.get("synthesis"):
            dis = obj.get("disagreements", "")
            synth_text = str(obj["synthesis"]).strip()
            if dis and str(dis).strip().lower() != "none":
                synth_text += f"\n\nDisagreements / Blind Spots: {dis}"
        else:
            synth_text = synth["text"]
    else:
        synth_prompt = (
            f"User question:\n{prompt}\n\n"
            f"Independent answers from {len(good)} models:\n\n{dossier}\n\n"
            "Synthesize ONE authoritative, concise final answer:\n"
            "1. Combine the strongest points where models agree.\n"
            "2. Explicitly note any meaningful disagreement or blind spot you caught.\n"
            "3. Do not repeat boilerplate."
        )
        synth = route_chat([{"role": "user", "content": synth_prompt}], route_name=judge, max_tokens=max_tokens, temperature=0.1)
        synth_text = synth["text"]
    return {
        "ok": synth["ok"],
        "request_id": req_id,
        "provider": f"council[{','.join(m['provider'] for m in good)}] -> {synth['provider']}",
        "model": f"judge={synth['model']}",
        "text": synth_text,
        "members": member_results,
        "attempts": member_results + synth["attempts"],
    }


# ---------------- CLI COMMANDS ----------------

def cmd_health() -> None:
    cfg = load_config()
    print("=== AI_OS MULTI-AI ROUTER HEALTH ===")
    for p in cfg["providers"]:
        r = probe_provider(p)
        lat = f"{r['latency_ms']}ms" if r["latency_ms"] is not None else "-"
        print(f"  {r['name']:18s} [{r['status']:12s}] {lat:8s} {r['detail']}")


def cmd_ask(prompt: str, route: str, system: str | None, max_tokens: int) -> int:
    msgs = []
    if system:
        msgs.append({"role": "system", "content": system})
    msgs.append({"role": "user", "content": prompt})
    res = route_chat(msgs, route_name=route, max_tokens=max_tokens)
    if res["ok"]:
        att = res["attempts"][-1]
        print(f"[{res['provider']} / {res['model']}] ({len(res['attempts'])} hop(s), {att['latency_ms']}ms, in={att.get('prompt_tokens')}, out={att.get('tokens')})")
        print(res["text"])
        return 0
    print("All configured backends failed or declined:", json.dumps(res["attempts"], indent=2), file=sys.stderr)
    return 1


def cmd_triage(prompt: str, system: str | None, max_tokens: int) -> int:
    res = hybrid_triage(prompt, max_tokens=max_tokens, system=system)
    t = res.get("triage", {})
    print(f"[TRIAGE -> tier={t.get('tier')} route={t.get('target_route')} triage_ms={t.get('triage_ms')} | reason: {t.get('reason')}]")
    if res["ok"]:
        att = res["attempts"][-1]
        print(f"[{res['provider']} / {res['model']}] ({att['latency_ms']}ms, in={att.get('prompt_tokens')}, out={att.get('tokens')})")
        print(res["text"])
        return 0
    print("Triage execution failed:", json.dumps(res["attempts"], indent=2), file=sys.stderr)
    return 1


def cmd_draft_review(prompt: str, reviewer: str, max_tokens: int) -> int:
    res = hybrid_draft_review(prompt, reviewer=reviewer, max_tokens=max_tokens)
    d_att = (res.get("draft", {}).get("attempts") or [{}])[-1]
    r_att = (res.get("review", {}).get("attempts") or [{}])[-1]
    print(f"[DRAFT-REVIEW: {res['provider']} | draft={d_att.get('latency_ms')}ms -> review={r_att.get('latency_ms')}ms (in={r_att.get('prompt_tokens')}, out={r_att.get('tokens')})]")
    print(res["text"])
    return 0 if res["ok"] else 1


def cmd_council(prompt: str, members_csv: str, judge: str, max_tokens: int, show_members: bool) -> int:
    members = [m.strip() for m in members_csv.split(",") if m.strip()]
    res = hybrid_council(prompt, members=members, judge=judge, max_tokens=max_tokens)
    print(f"[COUNCIL: {res['provider']} | {res['model']}]")
    for m in res.get("members", []):
        print(f"  member {m['provider']:16s} ({m['model']:30s}) {m['outcome']:10s} {m['latency_ms']:7.1f}ms in={m['prompt_tokens']} out={m['tokens']}")
    if show_members:
        for m in res.get("members", []):
            print(f"\n--- {m['provider']} ({m['model']}) ---\n{m['text'] or m['error']}")
    print("\n=== SYNTHESIZED ANSWER ===")
    print(res["text"])
    return 0 if res["ok"] else 1


def cmd_compare(prompt: str, providers_csv: str | None, max_tokens: int) -> None:
    cfg = load_config()
    want = {x.strip() for x in providers_csv.split(",") if x.strip()} if providers_csv else None
    ready = []
    for p in cfg["providers"]:
        if want and p["name"] not in want:
            continue
        st = probe_provider(p)
        if st["status"] in ("ready", "key_ready"):
            ready.append(p)
    if not ready:
        print("No ready providers found. Run 'aios-router health'.", file=sys.stderr)
        sys.exit(1)
    msgs = [{"role": "user", "content": prompt}]
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(ready)) as ex:
        futs = {ex.submit(call_provider, p, msgs, 90, max_tokens, 0.2): p for p in ready}
        for fut in concurrent.futures.as_completed(futs):
            p = futs[fut]
            r = fut.result()
            print(f"\n=== {p['name']} ({p['model']}) | {r['outcome']} | {r['latency_ms']:.0f}ms | in={r['prompt_tokens']} out={r['tokens']} ===")
            print(r["text"] or r["error"])


def cmd_stats() -> None:
    if not ROUTER_DB.exists():
        print("No routing events recorded yet.")
        return
    conn = open_db(ro=True)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(routing_events)")}
    has_pt = "prompt_tokens" in cols
    print("=== ROUTER OUTCOME & TOKEN SUMMARY ===")
    q = (
        """SELECT provider, outcome, COUNT(*) AS n, ROUND(AVG(latency_ms),1) AS avg_ms,
                  ROUND(AVG(tokens_per_sec),2) AS avg_tps,
                  SUM(COALESCE(prompt_tokens,0)) AS sum_in,
                  SUM(COALESCE(completion_tokens,0)) AS sum_out
           FROM routing_events GROUP BY provider, outcome ORDER BY provider, n DESC"""
        if has_pt
        else """SELECT provider, outcome, COUNT(*) AS n, ROUND(AVG(latency_ms),1) AS avg_ms,
                  ROUND(AVG(tokens_per_sec),2) AS avg_tps, 0 AS sum_in,
                  SUM(COALESCE(completion_tokens,0)) AS sum_out
           FROM routing_events GROUP BY provider, outcome ORDER BY provider, n DESC"""
    )
    for r in conn.execute(q):
        print(f"  {r['provider']:18s} {r['outcome']:12s} n={r['n']:<4d} avg={r['avg_ms']:7.1f}ms  tps={str(r['avg_tps'] or '-'):7s} in={r['sum_in']:<7d} out={r['sum_out']}")
    print("\n=== LATEST 10 EVENTS ===")
    for r in conn.execute("SELECT ts, route, hop, provider, outcome, latency_ms, tokens_per_sec FROM routing_events ORDER BY id DESC LIMIT 10"):
        print(f"  {r['ts']} [{r['route']}#{r['hop']}] {r['provider']:16s} -> {r['outcome']:12s} {r['latency_ms']}ms tps={r['tokens_per_sec'] or '-'}")
    conn.close()


def cmd_serve(host: str, port: int) -> None:
    class Handler(http.server.BaseHTTPRequestHandler):
        def _json(self, code: int, obj: Any) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/health":
                cfg = load_config()
                self._json(200, {"status": "ok", "providers": [probe_provider(p) for p in cfg["providers"]]})
            elif self.path == "/v1/models":
                cfg = load_config()
                models = list(cfg["routes"].keys()) + ["triage", "draft-review", "council"]
                self._json(200, {"object": "list", "data": [{"id": r, "object": "model"} for r in models]})
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self) -> None:
            if self.path != "/v1/chat/completions":
                self._json(404, {"error": "not found"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8", errors="replace"))
            msgs = body.get("messages") or []
            route = body.get("model") or "auto"
            max_toks = int(body.get("max_tokens") or 1024)
            temp = float(body.get("temperature") if body.get("temperature") is not None else 0.2)
            last_user = next((m.get("content", "") for m in reversed(msgs) if m.get("role") == "user"), "")
            sys_msg = next((m.get("content") for m in msgs if m.get("role") == "system"), None)

            if route == "triage":
                res = hybrid_triage(last_user, max_tokens=max_toks, system=sys_msg)
            elif route == "draft-review":
                res = hybrid_draft_review(last_user, max_tokens=max_toks)
            elif route == "council":
                res = hybrid_council(last_user, members=["venice-cloud", "grok-fast", "local-moe"], judge="local-moe", max_tokens=max_toks)
            else:
                res = route_chat(msgs, route_name=route, max_tokens=max_toks, temperature=temp)

            if not res["ok"]:
                self._json(503, {"error": "all_backends_failed", "attempts": res["attempts"]})
                return
            self._json(200, {
                "id": res["request_id"],
                "object": "chat.completion",
                "model": f"{res['provider']}:{res['model']}",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": res["text"]}, "finish_reason": "stop"}],
                "aios_attempts": res["attempts"],
            })

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

    srv = http.server.ThreadingHTTPServer((host, port), Handler)
    print(f"aios-router gateway listening on http://{host}:{port} (OpenAI-compatible /v1/chat/completions + triage/draft-review/council)", flush=True)
    srv.serve_forever()


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS Multi-AI Hybrid Router & Gateway")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("health")

    ap = sub.add_parser("ask")
    ap.add_argument("prompt")
    ap.add_argument("--route", default="auto")
    ap.add_argument("--system", default=None)
    ap.add_argument("--max-tokens", type=int, default=1024)

    tp = sub.add_parser("triage", help="Local MoE triages privacy/complexity ($0) and escalates only when needed")
    tp.add_argument("prompt")
    tp.add_argument("--system", default=None)
    tp.add_argument("--max-tokens", type=int, default=1024)

    dp = sub.add_parser("draft-review", help="Local MoE drafts ($0) -> Cloud frontier model reviews & sharpens")
    dp.add_argument("prompt")
    dp.add_argument("--reviewer", default="grok-cloud")
    dp.add_argument("--max-tokens", type=int, default=1024)

    cnp = sub.add_parser("council", help="Parallel Cloud+Local fan-out -> Local MoE ($0) synthesizes consensus")
    cnp.add_argument("prompt")
    cnp.add_argument("--members", default="venice-cloud,grok-fast,local-moe")
    cnp.add_argument("--judge", default="local-moe")
    cnp.add_argument("--max-tokens", type=int, default=768)
    cnp.add_argument("--show-members", action="store_true")

    cp = sub.add_parser("compare")
    cp.add_argument("prompt")
    cp.add_argument("--providers", default=None, help="Comma-separated provider subset")
    cp.add_argument("--max-tokens", type=int, default=512)

    sub.add_parser("stats")
    sp = sub.add_parser("serve")
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8099)

    args = p.parse_args()
    if args.cmd == "health":
        cmd_health()
    elif args.cmd == "ask":
        return cmd_ask(args.prompt, args.route, args.system, args.max_tokens)
    elif args.cmd == "triage":
        return cmd_triage(args.prompt, args.system, args.max_tokens)
    elif args.cmd == "draft-review":
        return cmd_draft_review(args.prompt, args.reviewer, args.max_tokens)
    elif args.cmd == "council":
        return cmd_council(args.prompt, args.members, args.judge, args.max_tokens, args.show_members)
    elif args.cmd == "compare":
        cmd_compare(args.prompt, args.providers, args.max_tokens)
    elif args.cmd == "stats":
        cmd_stats()
    elif args.cmd == "serve":
        cmd_serve(args.host, args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
