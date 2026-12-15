#!/usr/bin/env python3
"""
aios_router.py - Multi-AI Hybrid Orchestration, Monitoring & Fallback Gateway for AI_OS.

Features:
  - Strict config schema validation at load (rejects unknown/misspelled keys loudly).
  - Local-first capability-aware routing with probe-before-dispatch (TTL-cached).
  - Outcome-driven dynamic hop ranker over routing_events (success rate, p50/p95, recency, cost).
  - Thread-safe per-provider circuit breaker (closed -> open -> half_open) bootstrapped from DB.
  - True wall-clock deadlines per hop and per-request total ms/hop/token budgets.
  - Exponential backoff + jitter retries on transient upstream failures.
  - Confidence-gated escalation (empty, declined, low-confidence soft failures + best partial).
  - Fail-open to healthy local providers before ever returning ok:false.
  - Cost-per-1k token accounting & daily spend rollups per route/provider.
  - System-prompt contract injection layer + fast read-only SQLite FTS5 Memory/RAG pre-fetch.
  - Structured-output enforcement (native JSON mode + schema validation + 1 repair retry).
  - True SSE streaming (stream: true) on OpenAI-compatible /v1/chat/completions.
  - In-memory TTL/LRU prompt cache & system-block deduplication.
  - Async A/B shadow eval harness with scoring & promotion reports.
  - Self-telemetry endpoint (/telemetry) for Ops surface + CLI tools.
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import datetime
import hashlib
import http.client
import http.server
import json
import math
import os
import random
import re
import socket
import sqlite3
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterator

CONFIG_PATH = Path("/home/mknuteson/AI_OS/router_config.json")
ROUTER_DB = Path("/mnt/nvme-fast/scratch/router.db")
MEMORY_DB = Path("/home/mknuteson/AI_OS/aios_memory.db")
SECRETS_ENV_PATH = Path.home() / ".config" / "aios" / "secrets.env"


class ConfigValidationError(ValueError):
    """Raised when router_config.json contains unknown keys, invalid types, or broken refs."""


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
    error_detail TEXT,
    cost_usd REAL
);

CREATE INDEX IF NOT EXISTS idx_re_ts ON routing_events(ts);
CREATE INDEX IF NOT EXISTS idx_re_provider ON routing_events(provider, outcome);
CREATE INDEX IF NOT EXISTS idx_re_outcome ON routing_events(outcome);
CREATE INDEX IF NOT EXISTS idx_re_route ON routing_events(route, ts);

CREATE TABLE IF NOT EXISTS ab_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    request_id TEXT NOT NULL,
    route TEXT NOT NULL,
    prompt_hash TEXT NOT NULL,
    champion_provider TEXT NOT NULL,
    champion_model TEXT NOT NULL,
    champion_outcome TEXT NOT NULL,
    champion_latency_ms REAL,
    champion_tokens INTEGER,
    champion_cost_usd REAL,
    champion_score REAL,
    challenger_provider TEXT NOT NULL,
    challenger_model TEXT NOT NULL,
    challenger_outcome TEXT NOT NULL,
    challenger_latency_ms REAL,
    challenger_tokens INTEGER,
    challenger_cost_usd REAL,
    challenger_score REAL,
    winner TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ab_ts ON ab_evals(ts);
CREATE INDEX IF NOT EXISTS idx_ab_pair ON ab_evals(champion_provider, challenger_provider);
"""

# Heuristic patterns for explicit refusals / declines
DECLINE_PATTERNS = [
    re.compile(r"(?i)^\s*(i(?:'m|\s+am)\s+sorry|i\s+apologize|sorry),?\s+(but\s+)?(i\s+can'?t|i\s+cannot|i\s+am\s+unable\s+to|i\s+won'?t)\b"),
    re.compile(r"(?i)^\s*(i\s+cannot|i\s+can'?t|i\s+am\s+not\s+able\s+to|i\s+am\s+unable\s+to)\s+(assist|help|fulfill|comply|provide|answer)\b"),
    re.compile(r"(?i)\bas\s+an\s+ai(\s+language\s+model)?,?\s+i\s+(cannot|can'?t|am\s+unable)\b"),
]

LOW_CONFIDENCE_PATTERNS = [
    re.compile(r"(?i)^\s*(i(?:'m|\s+am)\s+not\s+sure|i\s+don'?t\s+know|i\s+have\s+no\s+information|cannot\s+determine)\b"),
]

TERSE_PROMPT_PATTERNS = re.compile(
    r"(?i)\b(only\s+the\s+(word|number|letter|json)|one[\s-]word|yes\s+or\s+no|reply\s+(with\s+)?(only|just)|say\s+\w+|return\s+only|pong|ok\b|true\s+or\s+false)\b"
)

HARD_FAILURE_OUTCOMES = frozenset({"unreachable", "timeout", "http_error", "rate_limited"})
SOFT_FAILURE_OUTCOMES = frozenset({"empty", "declined", "low_confidence"})
RETRYABLE_OUTCOMES = frozenset({"unreachable", "rate_limited"})

# ---------------- CONFIG VALIDATION ----------------

ALLOWED_TOP_KEYS = frozenset({
    "default_route",
    "timeout_sec",
    "interactive_budget_sec",
    "batch_budget_sec",
    "local_hop_timeout_sec",
    "cloud_hop_timeout_sec",
    "max_hops",
    "probe_cache_ttl_sec",
    "ranker",
    "circuit_breaker",
    "retry",
    "confidence_gate",
    "prompt_cache",
    "rag_prefetch",
    "ab_eval",
    "contracts",
    "route_contracts",
    "route_aliases",
    "batch_routes",
    # Agentic loop knobs read by services/web_console/engines.py
    "max_rounds",
    "max_continuations",
    "round_warn",
    "turn_max_sec",
    "providers",
    "routes",
})

ALLOWED_PROVIDER_KEYS = frozenset({
    "name",
    "kind",
    "base_url",
    "model",
    "api_key_env",
    "local",
    "priority",
    "cost_per_1k_in",
    "cost_per_1k_out",
    "capabilities",
    "extra_payload",
    "tags",
})

ALLOWED_PROVIDER_KINDS = frozenset({"openai_compat", "ollama", "gemini", "anthropic"})

ALLOWED_CAPABILITY_KEYS = frozenset({
    "context_window",
    "tools",
    "vision",
    "json_mode",
    "uncensored",
    "streaming",
})

ALLOWED_SUBSECTIONS: dict[str, frozenset[str]] = {
    "ranker": frozenset({"enabled", "window_hours", "cache_ttl_sec", "min_samples", "dynamic_routes", "local_first_routes"}),
    "circuit_breaker": frozenset({"failure_threshold", "cooldown_sec", "half_open_max", "bootstrap_window_min"}),
    "retry": frozenset({"max_retries_per_hop", "base_backoff_sec", "max_backoff_sec", "jitter_sec"}),
    "confidence_gate": frozenset({"enabled", "min_tokens", "min_prompt_chars_for_len_gate", "escalate_short_on_local_small"}),
    "prompt_cache": frozenset({"enabled", "ttl_sec", "max_entries", "max_temperature"}),
    "rag_prefetch": frozenset({"enabled", "max_hits", "max_chars", "routes"}),
    "ab_eval": frozenset({"enabled", "sample_rate", "challenger_provider", "routes"}),
}

SPECIAL_ROUTES = frozenset({"triage", "draft-review", "council"})


def validate_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Validate router_config.json schema strictly; raise ConfigValidationError on any defect."""
    if not isinstance(cfg, dict):
        raise ConfigValidationError("router config must be a JSON object")

    unknown_top = set(cfg.keys()) - ALLOWED_TOP_KEYS
    if unknown_top:
        raise ConfigValidationError(f"Unknown top-level config key(s): {sorted(unknown_top)}")

    for req in ("default_route", "providers", "routes"):
        if req not in cfg:
            raise ConfigValidationError(f"Missing required config key: {req!r}")

    for sec, allowed in ALLOWED_SUBSECTIONS.items():
        if sec in cfg:
            if not isinstance(cfg[sec], dict):
                raise ConfigValidationError(f"Config section {sec!r} must be an object")
            bad = set(cfg[sec].keys()) - allowed
            if bad:
                raise ConfigValidationError(f"Unknown key(s) in {sec!r}: {sorted(bad)}")

    providers = cfg["providers"]
    if not isinstance(providers, list) or not providers:
        raise ConfigValidationError("'providers' must be a non-empty list")

    provider_names: set[str] = set()
    for i, p in enumerate(providers):
        if not isinstance(p, dict):
            raise ConfigValidationError(f"providers[{i}] must be an object")
        bad_p = set(p.keys()) - ALLOWED_PROVIDER_KEYS
        if bad_p:
            raise ConfigValidationError(f"Unknown key(s) in provider {p.get('name', i)!r}: {sorted(bad_p)}")
        for req_p in ("name", "kind", "base_url", "model"):
            if not p.get(req_p) or not isinstance(p[req_p], str):
                raise ConfigValidationError(f"providers[{i}] missing string field {req_p!r}")
        if p["name"] in provider_names:
            raise ConfigValidationError(f"Duplicate provider name: {p['name']!r}")
        if p["kind"] not in ALLOWED_PROVIDER_KINDS:
            raise ConfigValidationError(f"Provider {p['name']!r} has invalid kind {p['kind']!r}")
        if "capabilities" in p:
            caps = p["capabilities"]
            if not isinstance(caps, dict):
                raise ConfigValidationError(f"Provider {p['name']!r} capabilities must be an object")
            bad_c = set(caps.keys()) - ALLOWED_CAPABILITY_KEYS
            if bad_c:
                raise ConfigValidationError(f"Provider {p['name']!r} unknown capability key(s): {sorted(bad_c)}")
        for cost_k in ("cost_per_1k_in", "cost_per_1k_out"):
            if cost_k in p and (not isinstance(p[cost_k], (int, float)) or p[cost_k] < 0):
                raise ConfigValidationError(f"Provider {p['name']!r} {cost_k} must be >= 0")
        provider_names.add(p["name"])

    routes = cfg["routes"]
    if not isinstance(routes, dict) or not routes:
        raise ConfigValidationError("'routes' must be a non-empty object")
    for rname, chain in routes.items():
        if not isinstance(chain, list) or not chain:
            raise ConfigValidationError(f"Route {rname!r} must be a non-empty list of provider names")
        for pname in chain:
            if pname not in provider_names:
                raise ConfigValidationError(f"Route {rname!r} references unknown provider {pname!r}")

    if cfg["default_route"] not in routes:
        raise ConfigValidationError(f"default_route {cfg['default_route']!r} not in routes")

    aliases = cfg.get("route_aliases") or {}
    if not isinstance(aliases, dict):
        raise ConfigValidationError("'route_aliases' must be an object")
    for alias, target in aliases.items():
        if target not in routes and target not in SPECIAL_ROUTES and target not in provider_names:
            raise ConfigValidationError(f"route_aliases[{alias!r}] points to unknown target {target!r}")

    contracts = cfg.get("contracts") or {}
    if not isinstance(contracts, dict):
        raise ConfigValidationError("'contracts' must be an object")
    route_contracts = cfg.get("route_contracts") or {}
    if not isinstance(route_contracts, dict):
        raise ConfigValidationError("'route_contracts' must be an object")
    for rname, ckeys in route_contracts.items():
        if not isinstance(ckeys, list):
            raise ConfigValidationError(f"route_contracts[{rname!r}] must be a list of contract names")
        for ck in ckeys:
            if ck not in contracts:
                raise ConfigValidationError(f"route_contracts[{rname!r}] references unknown contract {ck!r}")

    ab = cfg.get("ab_eval") or {}
    if ab.get("challenger_provider") and ab["challenger_provider"] not in provider_names:
        raise ConfigValidationError(f"ab_eval.challenger_provider {ab['challenger_provider']!r} unknown")

    return cfg


_CFG_LOCK = threading.Lock()
_CFG_CACHE: dict[str, Any] = {"path": None, "mtime": None, "data": None}


def load_config(path: Path | None = None, validate: bool = True) -> dict[str, Any]:
    target = Path(path) if path else CONFIG_PATH
    try:
        st = target.stat()
        mtime = (st.st_mtime_ns, st.st_size)
    except OSError as exc:
        raise ConfigValidationError(f"Cannot read router config {target}: {exc}") from exc

    with _CFG_LOCK:
        if _CFG_CACHE["path"] == str(target) and _CFG_CACHE["mtime"] == mtime and _CFG_CACHE["data"] is not None:
            return _CFG_CACHE["data"]

    raw = json.loads(target.read_text(encoding="utf-8"))
    if validate:
        validate_config(raw)

    with _CFG_LOCK:
        _CFG_CACHE["path"] = str(target)
        _CFG_CACHE["mtime"] = mtime
        _CFG_CACHE["data"] = raw
    return raw


# ---------------- TIME & DATABASE ----------------

def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def open_db(ro: bool = False) -> sqlite3.Connection:
    if ro:
        conn = sqlite3.connect(f"file:{ROUTER_DB}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn
    ROUTER_DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(ROUTER_DB), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(routing_events)")}
    if "prompt_tokens" not in cols:
        conn.execute("ALTER TABLE routing_events ADD COLUMN prompt_tokens INTEGER")
    if "cost_usd" not in cols:
        conn.execute("ALTER TABLE routing_events ADD COLUMN cost_usd REAL")
    return conn


def compute_cost_usd(p: dict[str, Any] | None, prompt_tokens: int | None, completion_tokens: int | None) -> float:
    if not p or p.get("local"):
        return 0.0
    in_rate = float(p.get("cost_per_1k_in") or 0.0)
    out_rate = float(p.get("cost_per_1k_out") or 0.0)
    pt = max(0, int(prompt_tokens or 0))
    ct = max(0, int(completion_tokens or 0))
    return round((pt / 1000.0) * in_rate + (ct / 1000.0) * out_rate, 6)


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
    cost_usd: float | None = None,
) -> None:
    tps = round(completion_tokens / (latency_ms / 1000.0), 2) if (completion_tokens and latency_ms > 0) else None
    try:
        conn = open_db(ro=False)
        with conn:
            conn.execute(
                """INSERT INTO routing_events
                   (ts, request_id, route, hop, provider, model, outcome, http_status, latency_ms,
                    prompt_tokens, completion_tokens, tokens_per_sec, error_detail, cost_usd)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    utc_now(),
                    request_id,
                    route,
                    hop,
                    provider,
                    model,
                    outcome,
                    http_status,
                    round(latency_ms, 1),
                    prompt_tokens,
                    completion_tokens,
                    tps,
                    (error_detail or "")[:400],
                    round(cost_usd, 6) if cost_usd is not None else None,
                ),
            )
        conn.close()
        _RANKER.invalidate()
    except Exception:
        pass


# ---------------- PROBE CACHE ----------------

_PROBE_LOCK = threading.Lock()
_PROBE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def provider_configured(p: dict[str, Any]) -> tuple[bool, str]:
    key_env = p.get("api_key_env") or ""
    if key_env:
        val = os.environ.get(key_env, "")
        if not val:
            return False, f"env {key_env} not set"
        if _has_control_chars(val):
            return False, f"env {key_env} has invalid control char"
    return True, "configured"


def _ollama_model_present(target: str, available: list[str]) -> bool:
    if not available:
        return True
    t = target.strip()
    candidates = {t, f"{t}:latest"} if ":" not in t else {t}
    for m in available:
        if m in candidates:
            return True
    return False


def probe_provider(
    p: dict[str, Any],
    timeout: float = 2.0,
    use_cache: bool = False,
    cache_ttl: float = 5.0,
) -> dict[str, Any]:
    ok_cfg, reason = provider_configured(p)
    if not ok_cfg:
        return {"name": p["name"], "status": "unconfigured", "detail": reason, "latency_ms": None}

    if not p.get("local"):
        return {
            "name": p["name"],
            "status": "key_ready",
            "detail": f"model={p['model']} ({p.get('api_key_env', '')} set)",
            "latency_ms": 0.0,
        }

    now = time.monotonic()
    if use_cache:
        with _PROBE_LOCK:
            cached = _PROBE_CACHE.get(p["name"])
            if cached and (now - cached[0]) <= cache_ttl:
                return dict(cached[1])

    t0 = time.perf_counter()
    url = (p["base_url"].rstrip("/") + "/api/tags") if p.get("kind") == "ollama" else (p["base_url"].rstrip("/") + "/models")
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
            if p.get("kind") == "ollama":
                models = [m.get("name", "") for m in body.get("models", [])]
                if not _ollama_model_present(p["model"], models):
                    out = {
                        "name": p["name"],
                        "status": "model_missing",
                        "detail": f"wanted={p['model']} available={models[:3]}",
                        "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                    }
                else:
                    out = {
                        "name": p["name"],
                        "status": "ready",
                        "detail": f"models={models[:3]}" if models else "online",
                        "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                    }
            else:
                models = [m.get("id", "") for m in body.get("data", [])]
                out = {
                    "name": p["name"],
                    "status": "ready",
                    "detail": f"models={models[:3]}" if models else "online",
                    "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                }
    except urllib.error.HTTPError as e:
        try:
            e.close()
        except Exception:
            pass
        out = {
            "name": p["name"],
            "status": "offline",
            "detail": f"HTTP {e.code}",
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
    except Exception as e:
        out = {
            "name": p["name"],
            "status": "offline",
            "detail": str(e)[:80],
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    with _PROBE_LOCK:
        _PROBE_CACHE[p["name"]] = (time.monotonic(), dict(out))
    return out


# ---------------- CIRCUIT BREAKER ----------------

class CircuitBreakerRegistry:
    """Thread-safe per-provider circuit breaker: closed -> open -> half_open."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, dict[str, Any]] = {}
        self._bootstrapped = False

    def _entry(self, provider: str) -> dict[str, Any]:
        return self._state.setdefault(
            provider,
            {
                "state": "closed",
                "consecutive_failures": 0,
                "opened_at": 0.0,
                "last_error": "",
                "total_trips": 0,
                "half_open_inflight": 0,
            },
        )

    def bootstrap_from_db(self, cfg: dict[str, Any]) -> None:
        with self._lock:
            if self._bootstrapped:
                return
            self._bootstrapped = True

        cb_cfg = cfg.get("circuit_breaker") or {}
        threshold = int(cb_cfg.get("failure_threshold", 3))
        window_min = int(cb_cfg.get("bootstrap_window_min", 60))
        if not ROUTER_DB.exists():
            return
        cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=window_min)).isoformat(timespec="seconds")
        try:
            conn = open_db(ro=True)
            rows = conn.execute(
                "SELECT provider, outcome, error_detail FROM routing_events WHERE ts >= ? ORDER BY id DESC LIMIT 400",
                (cutoff,),
            ).fetchall()
            conn.close()
        except Exception:
            return

        by_prov: dict[str, list[tuple[str, str]]] = collections.defaultdict(list)
        for r in rows:
            by_prov[r["provider"]].append((r["outcome"], r["error_detail"] or ""))

        now = time.monotonic()
        with self._lock:
            for pname, evs in by_prov.items():
                consec = 0
                last_err = ""
                for outcome, err in evs:
                    if outcome in HARD_FAILURE_OUTCOMES:
                        consec += 1
                        if not last_err:
                            last_err = err
                    else:
                        break
                if consec > 0:
                    e = self._entry(pname)
                    e["consecutive_failures"] = consec
                    e["last_error"] = last_err[:160]
                    if consec >= threshold:
                        e["state"] = "open"
                        e["opened_at"] = now
                        e["total_trips"] += 1

    def allow(self, provider: str, cfg: dict[str, Any]) -> tuple[bool, str]:
        self.bootstrap_from_db(cfg)
        cb_cfg = cfg.get("circuit_breaker") or {}
        cooldown = float(cb_cfg.get("cooldown_sec", 60))
        half_open_max = int(cb_cfg.get("half_open_max", 1))
        now = time.monotonic()

        with self._lock:
            e = self._entry(provider)
            st = e["state"]
            if st == "closed":
                return True, "closed"
            if st == "open":
                elapsed = now - e["opened_at"]
                if elapsed >= cooldown:
                    e["state"] = "half_open"
                    e["half_open_inflight"] = 1
                    return True, "half_open"
                rem = round(cooldown - elapsed, 1)
                return False, f"breaker_open({rem}s remaining, fails={e['consecutive_failures']})"
            # half_open
            if e["half_open_inflight"] < half_open_max:
                e["half_open_inflight"] += 1
                return True, "half_open"
            return False, "breaker_half_open_busy"

    def record_success(self, provider: str) -> None:
        with self._lock:
            e = self._entry(provider)
            e["state"] = "closed"
            e["consecutive_failures"] = 0
            e["opened_at"] = 0.0
            e["last_error"] = ""
            e["half_open_inflight"] = 0

    def record_failure(self, provider: str, outcome: str, error: str, cfg: dict[str, Any]) -> None:
        if outcome not in HARD_FAILURE_OUTCOMES:
            # Soft failure (empty/declined/low_confidence) still releases half-open slot without tripping infra breaker
            with self._lock:
                e = self._entry(provider)
                if e["state"] == "half_open":
                    e["half_open_inflight"] = max(0, e["half_open_inflight"] - 1)
            return

        cb_cfg = cfg.get("circuit_breaker") or {}
        threshold = int(cb_cfg.get("failure_threshold", 3))
        with self._lock:
            e = self._entry(provider)
            e["consecutive_failures"] += 1
            e["last_error"] = (error or outcome)[:160]
            if e["state"] == "half_open":
                e["state"] = "open"
                e["opened_at"] = time.monotonic()
                e["half_open_inflight"] = 0
                e["total_trips"] += 1
            elif e["consecutive_failures"] >= threshold:
                e["state"] = "open"
                e["opened_at"] = time.monotonic()
                e["total_trips"] += 1

    def snapshot(self, cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
        self.bootstrap_from_db(cfg)
        cb_cfg = cfg.get("circuit_breaker") or {}
        cooldown = float(cb_cfg.get("cooldown_sec", 60))
        now = time.monotonic()
        out: dict[str, dict[str, Any]] = {}
        with self._lock:
            for pname, e in self._state.items():
                eff_state = e["state"]
                rem = 0.0
                if eff_state == "open":
                    elapsed = now - e["opened_at"]
                    if elapsed >= cooldown:
                        eff_state = "half_open"
                        rem = 0.0
                    else:
                        rem = max(0.0, round(cooldown - elapsed, 1))
                out[pname] = {
                    "state": eff_state,
                    "consecutive_failures": e["consecutive_failures"],
                    "cooldown_remaining_sec": rem,
                    "total_trips": e["total_trips"],
                    "last_error": e["last_error"],
                }
        return out

    def reset(self, provider: str | None = None) -> None:
        with self._lock:
            if provider is None:
                self._state.clear()
                self._bootstrapped = False
            else:
                self._state.pop(provider, None)


_BREAKERS = CircuitBreakerRegistry()


# ---------------- OUTCOME-DRIVEN HOP RANKER ----------------

def _percentile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = (len(sorted_vals) - 1) * q
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return round(sorted_vals[lo], 1)
    return round(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (idx - lo), 1)


class HopRanker:
    """Scores candidate providers using historical routing_events (success rate, p50/p95, recency, cost)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cached_at = 0.0
        self._stats: dict[str, dict[str, Any]] = {}

    def invalidate(self) -> None:
        with self._lock:
            self._cached_at = 0.0

    def _load_stats(self, cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
        rcfg = cfg.get("ranker") or {}
        ttl = float(rcfg.get("cache_ttl_sec", 30.0))
        window_h = int(rcfg.get("window_hours", 168))
        now = time.monotonic()
        with self._lock:
            if self._stats and (now - self._cached_at) < ttl:
                return self._stats

        stats: dict[str, dict[str, Any]] = {}
        if ROUTER_DB.exists():
            cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=window_h)).isoformat(timespec="seconds")
            try:
                conn = open_db(ro=True)
                rows = conn.execute(
                    """SELECT provider, outcome, latency_ms
                       FROM routing_events
                       WHERE ts >= ?
                       ORDER BY id DESC LIMIT 4000""",
                    (cutoff,),
                ).fetchall()
                conn.close()
                grouped: dict[str, list[tuple[str, float]]] = collections.defaultdict(list)
                for r in rows:
                    grouped[r["provider"]].append((r["outcome"], float(r["latency_ms"] or 0.0)))
                for pname, items in grouped.items():
                    total = len(items)
                    ok_lats = sorted(lat for out, lat in items if out == "ok")
                    all_lats = sorted(lat for _, lat in items)
                    ok_n = len(ok_lats)
                    recent = items[:10]
                    recent_fails = sum(1 for out, _ in recent if out != "ok")
                    lats_for_pct = ok_lats if ok_lats else all_lats
                    stats[pname] = {
                        "total": total,
                        "ok": ok_n,
                        "success_rate": round(ok_n / total, 4) if total else 0.0,
                        "recent_fail_rate": round(recent_fails / len(recent), 4) if recent else 0.0,
                        "p50_ms": _percentile(lats_for_pct, 0.50),
                        "p95_ms": _percentile(lats_for_pct, 0.95),
                    }
            except Exception:
                pass

        with self._lock:
            self._stats = stats
            self._cached_at = time.monotonic()
        return stats

    def score_provider(self, p: dict[str, Any], cfg: dict[str, Any], local_first: bool = False) -> dict[str, Any]:
        rcfg = cfg.get("ranker") or {}
        min_samples = int(rcfg.get("min_samples", 3))
        stats_map = self._load_stats(cfg)
        st = stats_map.get(p["name"])
        breaker = _BREAKERS.snapshot(cfg).get(p["name"], {"state": "closed"})

        in_cost = float(p.get("cost_per_1k_in") or 0.0)
        out_cost = float(p.get("cost_per_1k_out") or 0.0)
        blended_cost = (in_cost + out_cost) / 2.0

        if st and st["total"] >= min_samples:
            sr = st["success_rate"]
            rfr = st["recent_fail_rate"]
            p50 = st["p50_ms"]
            p95 = st["p95_ms"]
            reliability = sr * 50.0 - rfr * 25.0
            latency = (25.0 / (1.0 + p50 / 1500.0)) + (10.0 / (1.0 + p95 / 4000.0))
        else:
            # Cold-start prior using configured priority (lower priority number -> higher prior)
            sr = 0.85
            rfr = 0.0
            p50 = 150.0 if p.get("local") else 2500.0
            p95 = 500.0 if p.get("local") else 6000.0
            prio = int(p.get("priority", 50))
            reliability = 40.0 + max(-10.0, (50 - prio) * 0.2)
            latency = (25.0 / (1.0 + p50 / 1500.0)) + (10.0 / (1.0 + p95 / 4000.0))

        cost_bonus = 10.0 if p.get("local") else max(0.0, 8.0 - blended_cost * 600.0)
        local_bonus = 25.0 if (local_first and p.get("local") and sr >= 0.70 and p95 < 8000.0) else 0.0
        breaker_penalty = -1000.0 if breaker.get("state") == "open" else 0.0

        score = round(reliability + latency + cost_bonus + local_bonus + breaker_penalty, 2)
        return {
            "provider": p["name"],
            "model": p["model"],
            "local": bool(p.get("local")),
            "score": score,
            "samples": st["total"] if st else 0,
            "success_rate": sr,
            "p50_ms": p50,
            "p95_ms": p95,
            "breaker": breaker.get("state", "closed"),
        }

    def rank_chain(self, chain: list[str], by_name: dict[str, dict[str, Any]], route_name: str, cfg: dict[str, Any]) -> list[str]:
        rcfg = cfg.get("ranker") or {}
        if not rcfg.get("enabled", True) or len(chain) <= 1:
            return list(chain)
        dynamic_routes = set(rcfg.get("dynamic_routes") or ["auto", "cloud-first"])
        local_first_routes = set(rcfg.get("local_first_routes") or ["auto", "local", "tiny"])
        local_first = route_name in local_first_routes

        valid = [n for n in chain if n in by_name]
        if not valid:
            return list(chain)

        if route_name in dynamic_routes:
            scored = [(self.score_provider(by_name[n], cfg, local_first=local_first)["score"], idx, n) for idx, n in enumerate(valid)]
            scored.sort(key=lambda x: (-x[0], x[1]))
            return [n for _, _, n in scored]

        # Pinned routes keep hop 1 fixed (unless its breaker is open), and rank fallbacks
        head, tail = valid[0], valid[1:]
        head_breaker = _BREAKERS.snapshot(cfg).get(head, {}).get("state", "closed")
        if head_breaker == "open":
            scored = [(self.score_provider(by_name[n], cfg, local_first=local_first)["score"], idx, n) for idx, n in enumerate(valid)]
            scored.sort(key=lambda x: (-x[0], x[1]))
            return [n for _, _, n in scored]
        scored_tail = [(self.score_provider(by_name[n], cfg, local_first=False)["score"], idx, n) for idx, n in enumerate(tail)]
        scored_tail.sort(key=lambda x: (-x[0], x[1]))
        return [head] + [n for _, _, n in scored_tail]


_RANKER = HopRanker()


# ---------------- PROMPT CACHE & DEDUPE ----------------

class PromptCache:
    """Thread-safe TTL + LRU response cache for deterministic low-temperature prompts."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: collections.OrderedDict[str, tuple[float, dict[str, Any]]] = collections.OrderedDict()
        self.hits = 0
        self.misses = 0

    def make_key(
        self,
        route: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        temperature: float,
        response_format: Any,
        need_caps: dict[str, Any] | None,
    ) -> str:
        blob = json.dumps(
            {
                "route": route,
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": round(temperature, 3),
                "response_format": response_format,
                "need_caps": need_caps or {},
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def get(self, key: str, ttl_sec: float) -> dict[str, Any] | None:
        now = time.monotonic()
        with self._lock:
            item = self._entries.get(key)
            if not item:
                self.misses += 1
                return None
            ts, val = item
            if (now - ts) > ttl_sec:
                self._entries.pop(key, None)
                self.misses += 1
                return None
            self._entries.move_to_end(key)
            self.hits += 1
            return json.loads(json.dumps(val))

    def put(self, key: str, val: dict[str, Any], max_entries: int) -> None:
        with self._lock:
            self._entries[key] = (time.monotonic(), json.loads(json.dumps(val)))
            self._entries.move_to_end(key)
            while len(self._entries) > max_entries:
                self._entries.popitem(last=False)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            total = self.hits + self.misses
            return {
                "hits": self.hits,
                "misses": self.misses,
                "size": len(self._entries),
                "hit_rate": round(self.hits / total, 4) if total else 0.0,
            }

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self.hits = 0
            self.misses = 0


_CACHE = PromptCache()


def dedupe_system_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse duplicate identical system messages while preserving order."""
    seen_sys: set[str] = set()
    out: list[dict[str, Any]] = []
    for m in messages:
        if m.get("role") == "system" and isinstance(m.get("content"), str):
            norm = m["content"].strip()
            if not norm or norm in seen_sys:
                continue
            seen_sys.add(norm)
        out.append(dict(m))
    return out


# ---------------- CAPABILITY DETECTION & FILTERING ----------------

def _message_text(m: dict[str, Any]) -> str:
    c = m.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        parts = []
        for item in c:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
        return "\n".join(parts)
    return str(c or "")


def _messages_have_vision(messages: list[dict[str, Any]]) -> bool:
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            for item in c:
                if isinstance(item, dict) and item.get("type") in ("image_url", "image", "input_image"):
                    return True
    return False


def estimate_prompt_tokens(messages: list[dict[str, Any]]) -> int:
    chars = sum(len(_message_text(m)) for m in messages)
    return max(1, chars // 4)


def infer_required_capabilities(
    messages: list[dict[str, Any]],
    max_tokens: int = 1024,
    tools: list[Any] | None = None,
    response_format: Any = None,
    need_capabilities: dict[str, Any] | None = None,
) -> dict[str, Any]:
    reqs: dict[str, Any] = dict(need_capabilities or {})
    if _messages_have_vision(messages):
        reqs["vision"] = True
    if tools:
        reqs["tools"] = True
    est_ctx = estimate_prompt_tokens(messages) + int(max_tokens or 0)
    reqs["min_context_window"] = max(int(reqs.get("min_context_window") or 0), est_ctx)
    if isinstance(response_format, dict) and response_format.get("type") in ("json_object", "json_schema"):
        reqs.setdefault("prefer_json_mode", True)
    return reqs


def provider_meets_capabilities(p: dict[str, Any], reqs: dict[str, Any]) -> tuple[bool, str]:
    caps = p.get("capabilities") or {}
    tags = set(p.get("tags") or [])
    if reqs.get("vision") and not (caps.get("vision") or "vision" in tags):
        return False, "lacks vision"
    if reqs.get("tools") and not (caps.get("tools") or "tools" in tags):
        return False, "lacks tools"
    if reqs.get("uncensored") and not (caps.get("uncensored") or "uncensored" in tags):
        return False, "not uncensored"
    if reqs.get("streaming") and caps.get("streaming") is False:
        return False, "lacks streaming"
    if reqs.get("json_mode") and not caps.get("json_mode"):
        return False, "lacks native json_mode"
    min_ctx = int(reqs.get("min_context_window") or 0)
    ctx_win = int(caps.get("context_window") or 32768)
    if min_ctx > ctx_win:
        return False, f"context {min_ctx} > {ctx_win}"
    return True, "ok"


# ---------------- CONTRACT INJECTION & RAG PRE-FETCH ----------------

def inject_route_contracts(
    messages: list[dict[str, Any]],
    route_name: str,
    cfg: dict[str, Any],
    skip_contract: bool = False,
) -> list[dict[str, Any]]:
    msgs = dedupe_system_messages(messages)
    if skip_contract:
        return msgs
    contract_names = (cfg.get("route_contracts") or {}).get(route_name) or []
    if not contract_names:
        return msgs
    contracts_map = cfg.get("contracts") or {}
    existing_sys = "\n".join(_message_text(m) for m in msgs if m.get("role") == "system")
    to_prepend: list[str] = []
    for cname in contract_names:
        block = (contracts_map.get(cname) or "").strip()
        if not block:
            continue
        first_line = block.splitlines()[0].strip()
        if first_line and first_line in existing_sys:
            continue
        to_prepend.append(block)
    if not to_prepend:
        return msgs
    combined = "\n\n".join(to_prepend)
    return [{"role": "system", "content": combined}] + msgs


def prefetch_rag_context(
    messages: list[dict[str, Any]],
    route_name: str,
    cfg: dict[str, Any],
    rag_override: bool | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    rcfg = cfg.get("rag_prefetch") or {}
    enabled = bool(rcfg.get("enabled", False))
    routes = set(rcfg.get("routes") or [])
    should_run = rag_override if rag_override is not None else (enabled and route_name in routes)
    if not should_run or not MEMORY_DB.is_file():
        return messages, []

    last_user = next((_message_text(m) for m in reversed(messages) if m.get("role") == "user"), "").strip()
    if len(last_user) < 8:
        return messages, []

    # Extract safe FTS5 query tokens (alphanumeric >= 3 chars, stop-words dropped)
    stop = {"the", "and", "for", "with", "that", "this", "from", "what", "how", "why", "are", "you", "can", "all", "not", "use"}
    words = [w.lower() for w in re.findall(r"[A-Za-z0-9_]{3,}", last_user) if w.lower() not in stop]
    if not words:
        return messages, []
    # Deduplicate preserving order, take top 5 terms joined by OR for high recall
    uniq = list(dict.fromkeys(words))[:5]
    fts_query = " OR ".join(f'"{w}"' for w in uniq)

    max_hits = int(rcfg.get("max_hits", 4))
    max_chars = int(rcfg.get("max_chars", 1200))
    hits: list[dict[str, str]] = []
    try:
        conn = sqlite3.connect(f"file:{MEMORY_DB}?mode=ro", uri=True, timeout=0.25)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT kind, ref_id, title, snippet(memory_fts, 3, '', '', '...', 18) AS snip
               FROM memory_fts WHERE memory_fts MATCH ? ORDER BY rank LIMIT ?""",
            (fts_query, max_hits),
        ).fetchall()
        conn.close()
        for r in rows:
            hits.append({
                "ref": f"{r['kind']}#{r['ref_id']}",
                "title": str(r["title"] or ""),
                "snippet": str(r["snip"] or "").replace("\n", " ").strip(),
            })
    except Exception:
        return messages, []

    if not hits:
        return messages, []

    lines = ["[AI_OS RECALLED CONTEXT]"]
    used = len(lines[0])
    for h in hits:
        ln = f"- [{h['ref']}] {h['title']}: {h['snippet']}"
        if used + len(ln) + 1 > max_chars:
            break
        lines.append(ln)
        used += len(ln) + 1
    if len(lines) == 1:
        return messages, []

    ctx_block = "\n".join(lines)
    return [{"role": "system", "content": ctx_block}] + list(messages), hits


# ---------------- TEXT & CONFIDENCE CLASSIFICATION ----------------

def classify_text(text: str) -> str:
    stripped = (text or "").strip()
    if not stripped:
        return "empty"
    head = stripped[:320]
    for pat in DECLINE_PATTERNS:
        if pat.search(head):
            return "declined"
    return "ok"


def assess_confidence(
    text: str,
    messages: list[dict[str, Any]],
    p: dict[str, Any],
    cfg: dict[str, Any],
    tokens: int | None = None,
    has_more_hops: bool = False,
) -> str:
    base = classify_text(text)
    if base != "ok":
        return base
    cg = cfg.get("confidence_gate") or {}
    if not cg.get("enabled", True) or not has_more_hops:
        return "ok"

    stripped = (text or "").strip()
    for pat in LOW_CONFIDENCE_PATTERNS:
        if pat.search(stripped[:200]):
            return "low_confidence"

    last_user = next((_message_text(m) for m in reversed(messages) if m.get("role") == "user"), "").strip()
    min_tokens = int(cg.get("min_tokens", 20))
    min_prompt_chars = int(cg.get("min_prompt_chars_for_len_gate", 60))
    escalate_small = bool(cg.get("escalate_short_on_local_small", True))

    est_toks = int(tokens) if (tokens is not None and tokens > 0) else max(1, len(stripped.split()))
    is_small_local = bool(p.get("local")) and ("small" in (p.get("tags") or []) or p.get("name") == "local-gpu")
    if escalate_small and is_small_local and len(last_user) >= min_prompt_chars and not TERSE_PROMPT_PATTERNS.search(last_user):
        if est_toks < min_tokens:
            return "low_confidence"
    return "ok"


# ---------------- STRUCTURED OUTPUT VALIDATION ----------------

def _extract_json_any(text: str) -> tuple[bool, Any, str]:
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s).strip()
    try:
        return True, json.loads(s), ""
    except Exception as exc:
        # Try extracting outermost JSON object or array
        for open_c, close_c in (("{", "}"), ("[", "]")):
            lo = s.find(open_c)
            hi = s.rfind(close_c)
            if lo != -1 and hi > lo:
                try:
                    return True, json.loads(s[lo : hi + 1]), ""
                except Exception:
                    pass
        return False, None, f"Invalid JSON: {exc}"


def _validate_json_schema(obj: Any, schema: dict[str, Any]) -> tuple[bool, str]:
    if not isinstance(schema, dict):
        return True, ""
    want_type = schema.get("type")
    type_map = {
        "object": dict,
        "array": list,
        "string": str,
        "integer": int,
        "number": (int, float),
        "boolean": bool,
        "null": type(None),
    }
    if want_type in type_map:
        expected = type_map[want_type]
        if want_type == "integer" and isinstance(obj, bool):
            return False, "expected integer, got boolean"
        if not isinstance(obj, expected):
            return False, f"expected {want_type}, got {type(obj).__name__}"
    if isinstance(obj, dict):
        for req_k in schema.get("required") or []:
            if req_k not in obj:
                return False, f"missing required key {req_k!r}"
        props = schema.get("properties") or {}
        for k, sub_schema in props.items():
            if k in obj and isinstance(sub_schema, dict):
                ok_sub, err_sub = _validate_json_schema(obj[k], sub_schema)
                if not ok_sub:
                    return False, f"field {k!r}: {err_sub}"
    return True, ""


def validate_structured_output(text: str, response_format: Any) -> tuple[bool, str, str]:
    """Return (ok, normalized_text, error_detail)."""
    if not isinstance(response_format, dict):
        return True, text, ""
    rf_type = response_format.get("type")
    if rf_type not in ("json_object", "json_schema"):
        return True, text, ""
    ok_j, obj, err_j = _extract_json_any(text)
    if not ok_j:
        return False, text, err_j
    if rf_type == "json_schema":
        js = response_format.get("json_schema") or {}
        schema = js.get("schema") if isinstance(js, dict) else None
        if isinstance(schema, dict):
            ok_s, err_s = _validate_json_schema(obj, schema)
            if not ok_s:
                return False, text, f"Schema validation failed: {err_s}"
    return True, json.dumps(obj, ensure_ascii=False), ""


# ---------------- WALL-CLOCK DEADLINE HTTP ENGINE ----------------

def _build_provider_request(
    p: dict[str, Any],
    messages: list[dict[str, Any]],
    max_tokens: int,
    temperature: float,
    extra_override: dict[str, Any] | None = None,
    tools: list[Any] | None = None,
    response_format: Any = None,
    stream: bool = False,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    kind = p["kind"]
    model = p["model"]
    api_key = os.environ.get(p.get("api_key_env") or "", "")
    headers = {"Content-Type": "application/json", "User-Agent": "AI_OS-Router/2.0"}
    caps = p.get("capabilities") or {}

    if kind == "openai_compat":
        url = p["base_url"].rstrip("/") + "/chat/completions"
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if stream:
            payload["stream"] = True
        if tools and (caps.get("tools") or "tools" in (p.get("tags") or [])):
            payload["tools"] = tools
        if isinstance(response_format, dict) and caps.get("json_mode"):
            if response_format.get("type") == "json_object":
                payload["response_format"] = {"type": "json_object"}
            elif response_format.get("type") == "json_schema":
                # Use json_object for broadest openai_compat compatibility + client-side schema check
                payload["response_format"] = {"type": "json_object"}
        if isinstance(p.get("extra_payload"), dict):
            payload.update(p["extra_payload"])
        if isinstance(extra_override, dict):
            payload.update(extra_override)
    elif kind == "ollama":
        url = p["base_url"].rstrip("/") + "/api/chat"
        payload = {
            "model": model,
            "messages": messages,
            "stream": bool(stream),
            "options": {"num_predict": max_tokens, "temperature": temperature},
        }
        if isinstance(response_format, dict) and response_format.get("type") in ("json_object", "json_schema"):
            payload["format"] = "json"
        if isinstance(p.get("extra_payload"), dict):
            payload.update(p["extra_payload"])
        if isinstance(extra_override, dict):
            payload.update(extra_override)
    elif kind == "gemini":
        url = f"{p['base_url'].rstrip('/')}/models/{model}:generateContent"
        headers["x-goog-api-key"] = api_key
        contents = []
        for m in messages:
            role = "model" if m.get("role") == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": _message_text(m)}]})
        gen_cfg: dict[str, Any] = {"maxOutputTokens": max_tokens, "temperature": temperature}
        if isinstance(response_format, dict) and response_format.get("type") in ("json_object", "json_schema"):
            gen_cfg["responseMimeType"] = "application/json"
        payload = {"contents": contents, "generationConfig": gen_cfg}
    elif kind == "anthropic":
        url = p["base_url"].rstrip("/") + "/messages"
        headers["x-api-key"] = api_key
        headers["anthropic-version"] = "2023-06-01"
        sys_parts = [_message_text(m) for m in messages if m.get("role") == "system"]
        chat_msgs = [{"role": m.get("role", "user"), "content": _message_text(m)} for m in messages if m.get("role") != "system"]
        payload = {"model": model, "max_tokens": max_tokens, "temperature": temperature, "messages": chat_msgs}
        if sys_parts:
            payload["system"] = "\n".join(sys_parts)
    else:
        raise ValueError(f"unknown kind {kind}")
    return url, headers, payload


def _http_post_wall_clock(url: str, body_bytes: bytes, headers: dict[str, str], deadline_sec: float) -> tuple[int, bytes]:
    """
    Execute an HTTP/HTTPS POST with a strict total wall-clock deadline.
    A slow-loris or trickling server CANNOT blow past deadline_sec.
    """
    parsed = urllib.parse.urlparse(url)
    scheme = parsed.scheme.lower()
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    deadline = time.monotonic() + max(0.25, float(deadline_sec))
    result: dict[str, Any] = {}
    conn_box: list[http.client.HTTPConnection] = []

    def _worker() -> None:
        conn: http.client.HTTPConnection | None = None
        try:
            rem = max(0.1, deadline - time.monotonic())
            if scheme == "https":
                conn = http.client.HTTPSConnection(host, port, timeout=rem, context=ssl.create_default_context())
            else:
                conn = http.client.HTTPConnection(host, port, timeout=rem)
            conn_box.append(conn)
            conn.request("POST", path, body=body_bytes, headers=headers)
            if conn.sock is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("wall-clock deadline exceeded before response")
                conn.sock.settimeout(rem)
            resp = conn.getresponse()
            status = resp.status
            chunks: list[bytes] = []
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("wall-clock deadline exceeded during read")
                if conn.sock is not None:
                    conn.sock.settimeout(rem)
                chunk = resp.read(8192)
                if not chunk:
                    break
                chunks.append(chunk)
            result["status"] = status
            result["body"] = b"".join(chunks)
        except Exception as exc:
            result["error"] = exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    wait_rem = max(0.05, deadline - time.monotonic())
    t.join(timeout=wait_rem)
    if t.is_alive():
        # Force-close underlying connection to abort any wedged DNS/TLS/read
        for c in conn_box:
            try:
                if c.sock is not None:
                    c.sock.close()
                c.close()
            except Exception:
                pass
        raise TimeoutError(f"wall-clock deadline {deadline_sec:.1f}s exceeded")

    if "error" in result:
        err = result["error"]
        if isinstance(err, (TimeoutError, socket.timeout)):
            raise TimeoutError(f"wall-clock deadline {deadline_sec:.1f}s exceeded") from err
        raise err
    return int(result["status"]), bytes(result["body"])


def _parse_provider_response(kind: str, data: dict[str, Any]) -> tuple[str, int | None, int | None]:
    text = ""
    prompt_tokens = None
    tokens = None
    if kind == "openai_compat":
        choices = data.get("choices") or []
        if choices:
            msg = choices[0].get("message") or {}
            text = msg.get("content") or ""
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
    return text, prompt_tokens, tokens


def call_provider(
    p: dict[str, Any],
    messages: list[dict[str, Any]],
    timeout: float = 90,
    max_tokens: int = 1024,
    temperature: float = 0.2,
    extra_override: dict[str, Any] | None = None,
    tools: list[Any] | None = None,
    response_format: Any = None,
) -> dict[str, Any]:
    ok_cfg, reason = provider_configured(p)
    if not ok_cfg:
        return {
            "outcome": "unconfigured",
            "http_status": None,
            "latency_ms": 0.0,
            "text": "",
            "prompt_tokens": None,
            "tokens": None,
            "cost_usd": 0.0,
            "error": reason,
        }

    try:
        url, headers, payload = _build_provider_request(
            p,
            messages,
            max_tokens=max_tokens,
            temperature=temperature,
            extra_override=extra_override,
            tools=tools,
            response_format=response_format,
            stream=False,
        )
    except ValueError as exc:
        return {
            "outcome": "http_error",
            "http_status": None,
            "latency_ms": 0.0,
            "text": "",
            "prompt_tokens": None,
            "tokens": None,
            "cost_usd": 0.0,
            "error": str(exc),
        }

    body_bytes = json.dumps(payload).encode("utf-8")
    t0 = time.perf_counter()
    try:
        status, raw_bytes = _http_post_wall_clock(url, body_bytes, headers, deadline_sec=float(timeout))
        dt = (time.perf_counter() - t0) * 1000.0
        raw = raw_bytes.decode("utf-8", errors="replace")
        if status >= 400:
            outcome = "rate_limited" if status == 429 else "http_error"
            return {
                "outcome": outcome,
                "http_status": status,
                "latency_ms": dt,
                "text": "",
                "prompt_tokens": None,
                "tokens": None,
                "cost_usd": 0.0,
                "error": f"HTTP {status}: {raw[:300]}",
            }
        data = json.loads(raw)
        text, prompt_tokens, tokens = _parse_provider_response(p["kind"], data)
        cost_usd = compute_cost_usd(p, prompt_tokens, tokens)
        outcome = classify_text(text)
        return {
            "outcome": outcome,
            "http_status": status,
            "latency_ms": dt,
            "text": text,
            "prompt_tokens": prompt_tokens,
            "tokens": tokens,
            "cost_usd": cost_usd,
            "error": "",
        }
    except TimeoutError as exc:
        dt = (time.perf_counter() - t0) * 1000.0
        return {
            "outcome": "timeout",
            "http_status": None,
            "latency_ms": dt,
            "text": "",
            "prompt_tokens": None,
            "tokens": None,
            "cost_usd": 0.0,
            "error": str(exc) or f"timeout after {timeout}s",
        }
    except Exception as exc:
        dt = (time.perf_counter() - t0) * 1000.0
        return {
            "outcome": "unreachable",
            "http_status": None,
            "latency_ms": dt,
            "text": "",
            "prompt_tokens": None,
            "tokens": None,
            "cost_usd": 0.0,
            "error": str(exc)[:250],
        }


# ---------------- STREAMING UPSTREAM ENGINE ----------------

def _stream_provider_events(
    p: dict[str, Any],
    messages: list[dict[str, Any]],
    deadline: float,
    max_tokens: int,
    temperature: float,
    extra_override: dict[str, Any] | None = None,
    tools: list[Any] | None = None,
) -> Iterator[tuple[str, Any]]:
    """
    Yield ('delta', text_chunk) events, ending with ('done', meta_dict) or ('error', meta_dict).
    Supports openai_compat SSE, ollama NDJSON, and buffered fallback for gemini/anthropic.
    """
    t0 = time.perf_counter()
    rem = deadline - time.monotonic()
    if rem <= 0.25:
        yield ("error", {"outcome": "timeout", "http_status": None, "latency_ms": 0.0, "error": "deadline exhausted before stream"})
        return

    kind = p["kind"]
    caps = p.get("capabilities") or {}
    if kind not in ("openai_compat", "ollama") or caps.get("streaming") is False:
        res = call_provider(p, messages, timeout=rem, max_tokens=max_tokens, temperature=temperature, extra_override=extra_override, tools=tools)
        if res["outcome"] == "ok":
            yield ("delta", res["text"])
            yield ("done", res)
        else:
            yield ("error", res)
        return

    url, headers, payload = _build_provider_request(
        p,
        messages,
        max_tokens=max_tokens,
        temperature=temperature,
        extra_override=extra_override,
        tools=tools,
        stream=True,
    )
    parsed = urllib.parse.urlparse(url)
    scheme = parsed.scheme.lower()
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    conn: http.client.HTTPConnection | None = None
    assembled: list[str] = []
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    status: int | None = None

    try:
        rem = max(0.2, deadline - time.monotonic())
        conn = (
            http.client.HTTPSConnection(host, port, timeout=rem, context=ssl.create_default_context())
            if scheme == "https"
            else http.client.HTTPConnection(host, port, timeout=rem)
        )
        conn.request("POST", path, body=json.dumps(payload).encode("utf-8"), headers=headers)
        resp = conn.getresponse()
        status = resp.status
        if status >= 400:
            err_body = resp.read(512).decode("utf-8", errors="replace")
            dt = (time.perf_counter() - t0) * 1000.0
            yield ("error", {
                "outcome": "rate_limited" if status == 429 else "http_error",
                "http_status": status,
                "latency_ms": dt,
                "error": f"HTTP {status}: {err_body[:250]}",
            })
            return

        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("stream wall-clock deadline exceeded")
            if conn.sock is not None:
                conn.sock.settimeout(rem)
            raw_line = resp.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            if kind == "openai_compat":
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    obj = json.loads(data_str)
                except Exception:
                    continue
                usage = obj.get("usage") or {}
                if usage.get("prompt_tokens") is not None:
                    prompt_tokens = usage.get("prompt_tokens")
                if usage.get("completion_tokens") is not None:
                    completion_tokens = usage.get("completion_tokens")
                choices = obj.get("choices") or []
                if choices:
                    delta = (choices[0].get("delta") or {}).get("content") or ""
                    if delta:
                        assembled.append(delta)
                        yield ("delta", delta)
            elif kind == "ollama":
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                delta = (obj.get("message") or {}).get("content") or ""
                if delta:
                    assembled.append(delta)
                    yield ("delta", delta)
                if obj.get("done"):
                    prompt_tokens = obj.get("prompt_eval_count")
                    completion_tokens = obj.get("eval_count")
                    break

        full_text = "".join(assembled)
        dt = (time.perf_counter() - t0) * 1000.0
        outcome = classify_text(full_text)
        cost_usd = compute_cost_usd(p, prompt_tokens, completion_tokens)
        meta = {
            "outcome": outcome,
            "http_status": status,
            "latency_ms": dt,
            "text": full_text,
            "prompt_tokens": prompt_tokens,
            "tokens": completion_tokens or (max(1, len(full_text.split())) if full_text else 0),
            "cost_usd": cost_usd,
            "error": "" if outcome == "ok" else outcome,
        }
        if outcome == "ok":
            yield ("done", meta)
        else:
            yield ("error", meta)
    except (TimeoutError, socket.timeout) as exc:
        dt = (time.perf_counter() - t0) * 1000.0
        yield ("error", {"outcome": "timeout", "http_status": status, "latency_ms": dt, "text": "".join(assembled), "error": str(exc)[:200]})
    except Exception as exc:
        dt = (time.perf_counter() - t0) * 1000.0
        yield ("error", {"outcome": "unreachable", "http_status": status, "latency_ms": dt, "text": "".join(assembled), "error": str(exc)[:200]})
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


# ---------------- A/B SHADOW EVAL HARNESS ----------------

def _score_eval_result(res: dict[str, Any], p: dict[str, Any]) -> float:
    if res.get("outcome") != "ok":
        return 0.0
    lat = float(res.get("latency_ms") or 10000.0)
    text = (res.get("text") or "").strip()
    cost = float(res.get("cost_usd") or 0.0)
    quality = min(40.0, len(text) / 10.0)
    speed = 40.0 / (1.0 + lat / 2000.0)
    cost_pts = 20.0 if p.get("local") else max(0.0, 20.0 - cost * 2000.0)
    return round(quality + speed + cost_pts, 2)


def record_ab_eval(
    request_id: str,
    route: str,
    prompt_hash: str,
    champ_p: dict[str, Any],
    champ_res: dict[str, Any],
    chall_p: dict[str, Any],
    chall_res: dict[str, Any],
) -> dict[str, Any]:
    cs = _score_eval_result(champ_res, champ_p)
    ls = _score_eval_result(chall_res, chall_p)
    if ls > cs + 2.0:
        winner = "challenger"
    elif cs > ls + 2.0:
        winner = "champion"
    else:
        winner = "tie"
    try:
        conn = open_db(ro=False)
        with conn:
            conn.execute(
                """INSERT INTO ab_evals
                   (ts, request_id, route, prompt_hash,
                    champion_provider, champion_model, champion_outcome, champion_latency_ms, champion_tokens, champion_cost_usd, champion_score,
                    challenger_provider, challenger_model, challenger_outcome, challenger_latency_ms, challenger_tokens, challenger_cost_usd, challenger_score,
                    winner)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    utc_now(),
                    request_id,
                    route,
                    prompt_hash,
                    champ_p["name"],
                    champ_p["model"],
                    champ_res.get("outcome", "unknown"),
                    round(float(champ_res.get("latency_ms") or 0.0), 1),
                    champ_res.get("tokens"),
                    round(float(champ_res.get("cost_usd") or 0.0), 6),
                    cs,
                    chall_p["name"],
                    chall_p["model"],
                    chall_res.get("outcome", "unknown"),
                    round(float(chall_res.get("latency_ms") or 0.0), 1),
                    chall_res.get("tokens"),
                    round(float(chall_res.get("cost_usd") or 0.0), 6),
                    ls,
                    winner,
                ),
            )
        conn.close()
    except Exception:
        pass
    return {"champion_score": cs, "challenger_score": ls, "winner": winner}


def _maybe_schedule_shadow_eval(
    cfg: dict[str, Any],
    by_name: dict[str, dict[str, Any]],
    request_id: str,
    route_name: str,
    messages: list[dict[str, Any]],
    champ_name: str,
    champ_res: dict[str, Any],
    max_tokens: int,
    temperature: float,
) -> None:
    ab = cfg.get("ab_eval") or {}
    if not ab.get("enabled", False):
        return
    if route_name not in (ab.get("routes") or ["auto"]):
        return
    chall_name = ab.get("challenger_provider")
    if not chall_name or chall_name == champ_name or chall_name not in by_name:
        return
    if random.random() >= float(ab.get("sample_rate", 0.05)):
        return

    champ_p = by_name.get(champ_name)
    chall_p = by_name.get(chall_name)
    if not champ_p or not chall_p:
        return

    prompt_hash = hashlib.sha256(json.dumps(messages, sort_keys=True).encode("utf-8")).hexdigest()[:16]

    def _run_shadow() -> None:
        chall_res = call_provider(chall_p, messages, timeout=20.0, max_tokens=max_tokens, temperature=temperature)
        record_ab_eval(request_id, route_name, prompt_hash, champ_p, champ_res, chall_p, chall_res)

    threading.Thread(target=_run_shadow, daemon=True).start()


def get_ab_eval_report() -> dict[str, Any]:
    if not ROUTER_DB.exists():
        return {"pairs": [], "total_evals": 0}
    try:
        conn = open_db(ro=True)
        rows = conn.execute(
            """SELECT champion_provider, challenger_provider,
                      COUNT(*) AS n,
                      SUM(CASE WHEN winner='challenger' THEN 1 ELSE 0 END) AS chall_wins,
                      SUM(CASE WHEN winner='champion' THEN 1 ELSE 0 END) AS champ_wins,
                      SUM(CASE WHEN winner='tie' THEN 1 ELSE 0 END) AS ties,
                      ROUND(AVG(champion_latency_ms), 1) AS champ_ms,
                      ROUND(AVG(challenger_latency_ms), 1) AS chall_ms,
                      ROUND(AVG(champion_score), 2) AS champ_score,
                      ROUND(AVG(challenger_score), 2) AS chall_score
               FROM ab_evals
               GROUP BY champion_provider, challenger_provider
               ORDER BY n DESC"""
        ).fetchall()
        conn.close()
    except Exception:
        return {"pairs": [], "total_evals": 0}

    pairs = []
    total = 0
    for r in rows:
        n = int(r["n"])
        total += n
        cw = int(r["chall_wins"])
        pw = int(r["champ_wins"])
        if n < 10:
            rec = "insufficient_data"
        elif cw / n >= 0.60 and float(r["chall_score"] or 0) > float(r["champ_score"] or 0):
            rec = "promote_challenger"
        else:
            rec = "keep_champion"
        pairs.append({
            "champion": r["champion_provider"],
            "challenger": r["challenger_provider"],
            "n": n,
            "challenger_wins": cw,
            "champion_wins": pw,
            "ties": int(r["ties"]),
            "champion_avg_ms": r["champ_ms"],
            "challenger_avg_ms": r["chall_ms"],
            "champion_avg_score": r["champ_score"],
            "challenger_avg_score": r["chall_score"],
            "recommendation": rec,
        })
    return {"pairs": pairs, "total_evals": total}


# ---------------- CORE ROUTING ENGINE ----------------

def resolve_route_chain(route_name: str, cfg: dict[str, Any]) -> tuple[str, list[str]]:
    by_name = {p["name"]: p for p in cfg["providers"]}
    aliases = cfg.get("route_aliases") or {}
    effective = aliases.get(route_name, route_name)
    chain = cfg["routes"].get(effective)
    if not chain:
        if effective in by_name:
            chain = [effective]
        else:
            effective = cfg["default_route"]
            chain = cfg["routes"][effective]
    return effective, list(chain)


def _compute_request_budget(route_name: str, cfg: dict[str, Any], budget_ms: float | None = None) -> float:
    if budget_ms is not None and budget_ms > 0:
        return float(budget_ms) / 1000.0
    batch_routes = set(cfg.get("batch_routes") or ["deep", "venice-code", "venice-cloud", "council", "draft-review"])
    if route_name in batch_routes:
        return float(cfg.get("batch_budget_sec", 90))
    return float(cfg.get("interactive_budget_sec", 20))


def _call_with_retry(
    p: dict[str, Any],
    messages: list[dict[str, Any]],
    hop_deadline: float,
    max_tokens: int,
    temperature: float,
    cfg: dict[str, Any],
    extra_override: dict[str, Any] | None = None,
    tools: list[Any] | None = None,
    response_format: Any = None,
) -> dict[str, Any]:
    rcfg = cfg.get("retry") or {}
    max_retries = int(rcfg.get("max_retries_per_hop", 1))
    base_backoff = float(rcfg.get("base_backoff_sec", 0.35))
    max_backoff = float(rcfg.get("max_backoff_sec", 2.5))
    jitter_max = float(rcfg.get("jitter_sec", 0.25))

    last_res: dict[str, Any] = {}
    for attempt_idx in range(max_retries + 1):
        rem = hop_deadline - time.monotonic()
        if rem <= 0.2:
            return {
                "outcome": "timeout",
                "http_status": None,
                "latency_ms": 0.0,
                "text": "",
                "prompt_tokens": None,
                "tokens": None,
                "cost_usd": 0.0,
                "error": "hop deadline exhausted",
            }
        res = call_provider(
            p,
            messages,
            timeout=rem,
            max_tokens=max_tokens,
            temperature=temperature,
            extra_override=extra_override,
            tools=tools,
            response_format=response_format,
        )
        last_res = res
        is_5xx = res["outcome"] == "http_error" and (res.get("http_status") or 0) >= 500
        retryable = (res["outcome"] in RETRYABLE_OUTCOMES) or is_5xx
        if not retryable or attempt_idx >= max_retries:
            return res
        delay = min(max_backoff, base_backoff * (2 ** attempt_idx)) + random.uniform(0.0, jitter_max)
        rem_after = hop_deadline - time.monotonic()
        if rem_after <= delay + 0.5:
            return res
        time.sleep(delay)
    return last_res


def _maybe_repair_structured(
    p: dict[str, Any],
    messages: list[dict[str, Any]],
    res: dict[str, Any],
    response_format: Any,
    req_deadline: float,
    max_tokens: int,
    temperature: float,
) -> dict[str, Any]:
    if not isinstance(response_format, dict) or response_format.get("type") not in ("json_object", "json_schema"):
        return res
    ok_s, norm_text, err_s = validate_structured_output(res["text"], response_format)
    if ok_s:
        out = dict(res)
        out["text"] = norm_text
        return out
    rem = req_deadline - time.monotonic()
    if rem <= 1.0:
        out = dict(res)
        out["outcome"] = "low_confidence"
        out["error"] = f"structured_output_invalid: {err_s}"
        return out
    repair_msgs = list(messages) + [
        {"role": "assistant", "content": res["text"]},
        {
            "role": "user",
            "content": (
                f"Your previous output failed JSON/schema validation: {err_s}. "
                "Return ONLY valid JSON matching the requested schema, with no markdown fences or extra prose."
            ),
        },
    ]
    repaired = call_provider(
        p,
        repair_msgs,
        timeout=min(rem, 12.0),
        max_tokens=max_tokens,
        temperature=0.0,
        response_format=response_format,
    )
    if repaired["outcome"] == "ok":
        ok2, norm2, err2 = validate_structured_output(repaired["text"], response_format)
        if ok2:
            repaired["text"] = norm2
            repaired["repaired"] = True
            return repaired
        repaired["outcome"] = "low_confidence"
        repaired["error"] = f"structured_output_repair_failed: {err2}"
        return repaired
    out = dict(res)
    out["outcome"] = "low_confidence"
    out["error"] = f"structured_output_invalid: {err_s}"
    return out


def route_chat(
    messages: list[dict[str, Any]],
    route_name: str = "auto",
    max_tokens: int = 1024,
    temperature: float = 0.2,
    extra_override: dict[str, Any] | None = None,
    *,
    budget_ms: float | None = None,
    max_total_tokens: int | None = None,
    max_hops: int | None = None,
    tools: list[Any] | None = None,
    response_format: Any = None,
    need_capabilities: dict[str, Any] | None = None,
    skip_contract: bool = False,
    rag_prefetch: bool | None = None,
    no_cache: bool = False,
    fail_open_local: bool = True,
) -> dict[str, Any]:
    cfg = load_config()
    by_name = {p["name"]: p for p in cfg["providers"]}
    effective_route, raw_chain = resolve_route_chain(route_name, cfg)

    # 1. Contract injection + RAG pre-fetch + dedupe
    is_json_mode = isinstance(response_format, dict) and response_format.get("type") in ("json_object", "json_schema")
    eff_messages = inject_route_contracts(messages, route_name, cfg, skip_contract=(skip_contract or is_json_mode))
    eff_messages, rag_hits = prefetch_rag_context(eff_messages, route_name, cfg, rag_override=rag_prefetch)

    # 2. Prompt cache lookup
    pcfg = cfg.get("prompt_cache") or {}
    cache_allowed = (
        bool(pcfg.get("enabled", True))
        and not no_cache
        and temperature <= float(pcfg.get("max_temperature", 0.25))
        and effective_route != "venice-rp"
        and not tools
    )
    cache_key = ""
    if cache_allowed:
        cache_key = _CACHE.make_key(effective_route, eff_messages, max_tokens, temperature, response_format, need_capabilities)
        cached = _CACHE.get(cache_key, float(pcfg.get("ttl_sec", 120)))
        if cached is not None:
            cached["cache_hit"] = True
            return cached

    # 3. Capability inference & dynamic hop ranking
    reqs = infer_required_capabilities(eff_messages, max_tokens=max_tokens, tools=tools, response_format=response_format, need_capabilities=need_capabilities)
    ranked_chain = _RANKER.rank_chain(raw_chain, by_name, effective_route, cfg)

    # Cap chain length + prepare fail-open local pool
    hop_limit = int(max_hops or cfg.get("max_hops", 5))
    local_hop_cap = float(cfg.get("local_hop_timeout_sec", 12))
    cloud_hop_cap = float(cfg.get("cloud_hop_timeout_sec", 18))
    probe_ttl = float(cfg.get("probe_cache_ttl_sec", 5.0))
    req_budget_sec = _compute_request_budget(route_name, cfg, budget_ms=budget_ms)
    req_deadline = time.monotonic() + req_budget_sec

    req_id = f"req_{int(time.time() * 1000)}_{random.randint(100, 999)}"
    attempts: list[dict[str, Any]] = []
    best_partial: dict[str, Any] | None = None
    total_tokens_used = 0
    tried: set[str] = set()
    hops_executed = 0

    def _try_candidates(candidates: list[str], is_failopen: bool = False) -> dict[str, Any] | None:
        nonlocal best_partial, total_tokens_used, hops_executed
        for idx, pname in enumerate(candidates):
            if pname in tried:
                continue
            if not is_failopen and hops_executed >= hop_limit:
                attempts.append({"provider": pname, "outcome": "skipped_max_hops", "detail": f"cap={hop_limit}"})
                break

            rem_req = req_deadline - time.monotonic()
            if rem_req <= 0.35:
                attempts.append({"provider": pname, "outcome": "skipped_budget_exceeded", "detail": f"budget={req_budget_sec:.1f}s"})
                break
            if max_total_tokens and total_tokens_used >= max_total_tokens:
                attempts.append({"provider": pname, "outcome": "skipped_token_budget", "detail": f"used={total_tokens_used}"})
                break

            p = by_name.get(pname)
            if not p:
                continue

            ok_cfg, reason_cfg = provider_configured(p)
            if not ok_cfg:
                attempts.append({"provider": pname, "outcome": "skipped_unconfigured", "detail": reason_cfg})
                continue

            ok_cap, reason_cap = provider_meets_capabilities(p, reqs)
            if not ok_cap:
                attempts.append({"provider": pname, "outcome": "skipped_capability", "detail": reason_cap})
                continue

            # Circuit breaker check
            if not is_failopen:
                ok_cb, reason_cb = _BREAKERS.allow(pname, cfg)
                if not ok_cb:
                    attempts.append({"provider": pname, "outcome": "skipped_breaker_open", "detail": reason_cb})
                    continue

            # Probe-before-dispatch for local providers
            if p.get("local"):
                pr = probe_provider(p, timeout=min(1.5, rem_req), use_cache=True, cache_ttl=probe_ttl)
                if pr["status"] != "ready":
                    attempts.append({"provider": pname, "outcome": f"skipped_{pr['status']}", "detail": pr["detail"]})
                    continue

            tried.add(pname)
            hops_executed += 1
            is_local = bool(p.get("local"))
            hop_cap = local_hop_cap if is_local else cloud_hop_cap
            if effective_route in set(cfg.get("batch_routes") or []):
                hop_cap = max(hop_cap, min(45.0, req_budget_sec))
            hop_deadline = min(req_deadline, time.monotonic() + hop_cap)

            res = _call_with_retry(
                p,
                eff_messages,
                hop_deadline=hop_deadline,
                max_tokens=max_tokens,
                temperature=temperature,
                cfg=cfg,
                extra_override=extra_override,
                tools=tools,
                response_format=response_format,
            )

            # Structured-output validation + 1 repair retry
            if res["outcome"] == "ok" and response_format:
                res = _maybe_repair_structured(p, eff_messages, res, response_format, req_deadline, max_tokens, temperature)

            # Confidence-gated escalation
            has_more = (idx < len(candidates) - 1) and (hops_executed < hop_limit) and ((req_deadline - time.monotonic()) > 1.0)
            if res["outcome"] == "ok":
                res["outcome"] = assess_confidence(res["text"], eff_messages, p, cfg, tokens=res.get("tokens"), has_more_hops=has_more)

            # Update circuit breaker
            if res["outcome"] == "ok":
                _BREAKERS.record_success(pname)
            else:
                _BREAKERS.record_failure(pname, res["outcome"], res.get("error", ""), cfg)

            total_tokens_used += int(res.get("prompt_tokens") or 0) + int(res.get("tokens") or 0)

            log_event(
                req_id,
                route_name,
                hops_executed,
                pname,
                p["model"],
                res["outcome"],
                res["http_status"],
                res["latency_ms"],
                res["tokens"],
                res["error"],
                prompt_tokens=res["prompt_tokens"],
                cost_usd=res.get("cost_usd", 0.0),
            )
            attempts.append({
                "provider": pname,
                "model": p["model"],
                "outcome": res["outcome"],
                "latency_ms": round(res["latency_ms"], 1),
                "prompt_tokens": res["prompt_tokens"],
                "tokens": res["tokens"],
                "cost_usd": res.get("cost_usd", 0.0),
                "error": res["error"],
            })

            if res.get("text") and (best_partial is None or len(res["text"]) > len(best_partial["text"])):
                best_partial = {
                    "provider": pname,
                    "model": p["model"],
                    "text": res["text"],
                    "outcome": res["outcome"],
                }

            if res["outcome"] == "ok":
                out_obj: dict[str, Any] = {
                    "ok": True,
                    "request_id": req_id,
                    "provider": pname,
                    "model": p["model"],
                    "text": res["text"],
                    "attempts": attempts,
                    "cost_usd": res.get("cost_usd", 0.0),
                    "cache_hit": False,
                }
                if rag_hits:
                    out_obj["rag_hits"] = rag_hits
                if cache_allowed and cache_key:
                    _CACHE.put(cache_key, out_obj, int(pcfg.get("max_entries", 256)))
                _maybe_schedule_shadow_eval(cfg, by_name, req_id, route_name, eff_messages, pname, res, max_tokens, temperature)
                return out_obj
        return None

    win = _try_candidates(ranked_chain, is_failopen=False)
    if win is not None:
        return win

    # Fail-open to any healthy local provider before returning ok:false
    if fail_open_local and not reqs.get("vision"):
        local_pool = [p["name"] for p in sorted(cfg["providers"], key=lambda x: int(x.get("priority", 99))) if p.get("local") and p["name"] not in tried]
        if local_pool:
            # Give fail-open a brief grace window if main budget expired
            if (req_deadline - time.monotonic()) < 3.0:
                req_deadline = time.monotonic() + min(8.0, local_hop_cap)
            win = _try_candidates(local_pool, is_failopen=True)
            if win is not None:
                win["fail_open_local"] = True
                return win

    # On exhaustion, return best partial (if any) plus attempt trail
    if best_partial is not None:
        return {
            "ok": True,
            "partial": True,
            "request_id": req_id,
            "provider": best_partial["provider"],
            "model": best_partial["model"],
            "text": best_partial["text"],
            "attempts": attempts,
            "cache_hit": False,
        }

    return {
        "ok": False,
        "request_id": req_id,
        "provider": None,
        "model": None,
        "text": "",
        "attempts": attempts,
        "cache_hit": False,
    }


def route_chat_stream(
    messages: list[dict[str, Any]],
    route_name: str = "auto",
    max_tokens: int = 1024,
    temperature: float = 0.2,
    extra_override: dict[str, Any] | None = None,
    *,
    budget_ms: float | None = None,
    tools: list[Any] | None = None,
    skip_contract: bool = False,
    rag_prefetch: bool | None = None,
) -> Iterator[tuple[str, Any]]:
    """
    Streaming route generator:
      yields ('meta', {request_id, provider, model}) once first chunk is confirmed,
      then ('delta', text_chunk)...,
      then ('done', {attempts, cost_usd, ...}) or ('error', {attempts}).
    Fails over cleanly across hops before emitting any delta.
    """
    cfg = load_config()
    by_name = {p["name"]: p for p in cfg["providers"]}
    effective_route, raw_chain = resolve_route_chain(route_name, cfg)

    eff_messages = inject_route_contracts(messages, route_name, cfg, skip_contract=skip_contract)
    eff_messages, _ = prefetch_rag_context(eff_messages, route_name, cfg, rag_override=rag_prefetch)
    reqs = infer_required_capabilities(eff_messages, max_tokens=max_tokens, tools=tools)
    ranked_chain = _RANKER.rank_chain(raw_chain, by_name, effective_route, cfg)

    # Append fail-open local candidates
    if not reqs.get("vision"):
        for p in sorted(cfg["providers"], key=lambda x: int(x.get("priority", 99))):
            if p.get("local") and p["name"] not in ranked_chain:
                ranked_chain.append(p["name"])

    req_budget_sec = _compute_request_budget(route_name, cfg, budget_ms=budget_ms)
    req_deadline = time.monotonic() + req_budget_sec
    probe_ttl = float(cfg.get("probe_cache_ttl_sec", 5.0))
    req_id = f"req_{int(time.time() * 1000)}_{random.randint(100, 999)}"
    attempts: list[dict[str, Any]] = []
    hops_executed = 0

    for pname in ranked_chain:
        rem = req_deadline - time.monotonic()
        if rem <= 0.35:
            attempts.append({"provider": pname, "outcome": "skipped_budget_exceeded"})
            break
        p = by_name.get(pname)
        if not p:
            continue
        ok_cfg, reason_cfg = provider_configured(p)
        if not ok_cfg:
            attempts.append({"provider": pname, "outcome": "skipped_unconfigured", "detail": reason_cfg})
            continue
        ok_cap, reason_cap = provider_meets_capabilities(p, reqs)
        if not ok_cap:
            attempts.append({"provider": pname, "outcome": "skipped_capability", "detail": reason_cap})
            continue
        ok_cb, reason_cb = _BREAKERS.allow(pname, cfg)
        if not ok_cb:
            attempts.append({"provider": pname, "outcome": "skipped_breaker_open", "detail": reason_cb})
            continue
        if p.get("local"):
            pr = probe_provider(p, timeout=min(1.5, rem), use_cache=True, cache_ttl=probe_ttl)
            if pr["status"] != "ready":
                attempts.append({"provider": pname, "outcome": f"skipped_{pr['status']}", "detail": pr["detail"]})
                continue

        hops_executed += 1
        started_emitting = False
        for ev_kind, payload in _stream_provider_events(p, eff_messages, req_deadline, max_tokens, temperature, extra_override=extra_override, tools=tools):
            if ev_kind == "delta":
                if not started_emitting:
                    started_emitting = True
                    yield ("meta", {"request_id": req_id, "provider": pname, "model": p["model"]})
                yield ("delta", payload)
            elif ev_kind == "done":
                _BREAKERS.record_success(pname)
                log_event(
                    req_id, route_name, hops_executed, pname, p["model"], "ok",
                    payload.get("http_status"), payload.get("latency_ms", 0.0),
                    payload.get("tokens"), "", prompt_tokens=payload.get("prompt_tokens"),
                    cost_usd=payload.get("cost_usd", 0.0),
                )
                attempts.append({
                    "provider": pname,
                    "model": p["model"],
                    "outcome": "ok",
                    "latency_ms": round(payload.get("latency_ms", 0.0), 1),
                    "tokens": payload.get("tokens"),
                    "cost_usd": payload.get("cost_usd", 0.0),
                })
                yield ("done", {"request_id": req_id, "provider": pname, "model": p["model"], "attempts": attempts})
                return
            elif ev_kind == "error":
                _BREAKERS.record_failure(pname, payload.get("outcome", "unreachable"), payload.get("error", ""), cfg)
                log_event(
                    req_id, route_name, hops_executed, pname, p["model"],
                    payload.get("outcome", "unreachable"), payload.get("http_status"),
                    payload.get("latency_ms", 0.0), None, payload.get("error", ""),
                    cost_usd=0.0,
                )
                attempts.append({
                    "provider": pname,
                    "model": p["model"],
                    "outcome": payload.get("outcome", "unreachable"),
                    "latency_ms": round(payload.get("latency_ms", 0.0), 1),
                    "error": payload.get("error", ""),
                })
                if started_emitting:
                    # Stream already sent bytes to client; end gracefully
                    yield ("done", {"request_id": req_id, "provider": pname, "model": p["model"], "attempts": attempts, "truncated": True})
                    return
                break

    yield ("error", {"request_id": req_id, "attempts": attempts})


# ---------------- HYBRID LOCAL + CLOUD COLLABORATION MODES ----------------

def _extract_json_obj(text: str) -> dict[str, Any]:
    ok, obj, _ = _extract_json_any(text)
    return obj if (ok and isinstance(obj, dict)) else {}


def hybrid_triage(prompt: str, max_tokens: int = 1024, system: str | None = None) -> dict[str, Any]:
    """
    Local fast model ($0, 100% private) triages the request first:
      - 'local': private/OS-local/simple -> answered locally with zero cloud calls.
      - 'fast_cloud': general coding/analysis -> escalated to venice-fast / grok-fast.
      - 'deep_cloud': hard reasoning/architecture/multi-step -> escalated to grok-deep / venice-code.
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
        response_format={"type": "json_object"},
        skip_contract=True,
    )
    decision = _extract_json_obj(triage_res.get("text", ""))
    tier = decision.get("tier", "local")
    reason = decision.get("reason", "defaulted to local")
    target_route = {"local": "local", "fast_cloud": "cloud-first", "deep_cloud": "deep"}.get(tier, "local")

    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    ans = route_chat(msgs, route_name=target_route, max_tokens=max_tokens)
    ans["triage"] = {
        "tier": tier,
        "target_route": target_route,
        "reason": reason,
        "triage_ms": (triage_res["attempts"][-1]["latency_ms"] if triage_res["attempts"] else None),
    }
    return ans


def hybrid_draft_review(prompt: str, reviewer: str = "grok-cloud", max_tokens: int = 1024) -> dict[str, Any]:
    """Local model writes a fast $0 draft; a frontier cloud model critiques & sharpens it."""
    draft = route_chat(
        [
            {"role": "system", "content": "Produce a clear, direct, concise draft answer. Do not pad."},
            {"role": "user", "content": prompt},
        ],
        route_name="local",
        max_tokens=max_tokens,
        temperature=0.2,
        skip_contract=True,
    )
    if not draft["ok"]:
        return route_chat([{"role": "user", "content": prompt}], route_name=reviewer, max_tokens=max_tokens)

    review_prompt = (
        f"Original request:\n{prompt}\n\n"
        f"Draft from local LLM ({draft['model']}):\n{draft['text']}\n\n"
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


def hybrid_council(prompt: str, members: list[str], judge: str = "local-gpu", max_tokens: int = 768) -> dict[str, Any]:
    """Fan out in parallel across Cloud + Local members, then have the judge synthesize consensus."""
    cfg = load_config()
    by_name = {p["name"]: p for p in cfg["providers"]}
    chosen = []
    for name in members:
        p = by_name.get(name)
        if not p or not provider_configured(p)[0]:
            continue
        if not _BREAKERS.allow(name, cfg)[0]:
            continue
        if p.get("local") and probe_provider(p, timeout=1.5, use_cache=True)["status"] != "ready":
            continue
        chosen.append(p)
    if not chosen:
        return {"ok": False, "request_id": f"council_{int(time.time()*1000)}", "provider": None, "model": None, "text": "", "members": [], "attempts": []}

    req_id = f"council_{int(time.time()*1000)}"
    msgs = [{"role": "user", "content": prompt}]
    member_timeout = float(cfg.get("cloud_hop_timeout_sec", 25))
    member_results: list[dict[str, Any]] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(chosen)) as ex:
        futs = {ex.submit(call_provider, p, msgs, member_timeout, max_tokens, 0.2): p for p in chosen}
        for fut in concurrent.futures.as_completed(futs):
            p = futs[fut]
            r = fut.result()
            if r["outcome"] == "ok":
                _BREAKERS.record_success(p["name"])
            else:
                _BREAKERS.record_failure(p["name"], r["outcome"], r["error"], cfg)
            log_event(
                req_id, "council:member", 1, p["name"], p["model"], r["outcome"],
                r["http_status"], r["latency_ms"], r["tokens"], r["error"],
                prompt_tokens=r["prompt_tokens"], cost_usd=r.get("cost_usd", 0.0),
            )
            member_results.append({
                "provider": p["name"],
                "model": p["model"],
                "outcome": r["outcome"],
                "latency_ms": round(r["latency_ms"], 1),
                "prompt_tokens": r["prompt_tokens"],
                "tokens": r["tokens"],
                "cost_usd": r.get("cost_usd", 0.0),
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
    synth_prompt = (
        f"User question:\n{prompt}\n\n"
        f"Independent answers from {len(good)} models:\n\n{dossier}\n\n"
        "Synthesize ONE authoritative, concise final answer:\n"
        "1. Combine the strongest points where models agree.\n"
        "2. Explicitly note any meaningful disagreement or blind spot you caught.\n"
        "3. Do not repeat boilerplate."
    )
    synth = route_chat([{"role": "user", "content": synth_prompt}], route_name=judge, max_tokens=max_tokens, temperature=0.1, skip_contract=True)
    return {
        "ok": synth["ok"],
        "request_id": req_id,
        "provider": f"council[{','.join(m['provider'] for m in good)}] -> {synth['provider']}",
        "model": f"judge={synth['model']}",
        "text": synth["text"],
        "members": member_results,
        "attempts": member_results + synth["attempts"],
    }


# ---------------- SELF-TELEMETRY ----------------

def get_telemetry() -> dict[str, Any]:
    cfg = load_config()
    by_name = {p["name"]: p for p in cfg["providers"]}
    breakers = _BREAKERS.snapshot(cfg)
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    cutoff_24h = (now_utc - datetime.timedelta(hours=24)).isoformat(timespec="seconds")

    summary: dict[str, Any] = {
        "ts": utc_now(),
        "total_events": 0,
        "events_24h": 0,
        "ok_rate_24h": 0.0,
        "local_share_24h": 0.0,
        "p50_ms_24h": 0.0,
        "p95_ms_24h": 0.0,
        "daily_spend_usd": 0.0,
        "total_spend_usd": 0.0,
    }
    prov_stats: dict[str, dict[str, Any]] = {}
    route_stats: dict[str, dict[str, Any]] = {}

    if ROUTER_DB.exists():
        try:
            conn = open_db(ro=True)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(routing_events)")}
            has_cost = "cost_usd" in cols
            has_pt = "prompt_tokens" in cols

            total_all = conn.execute("SELECT COUNT(*) FROM routing_events").fetchone()[0]
            summary["total_events"] = int(total_all)

            cost_sel = "COALESCE(cost_usd, 0.0)" if has_cost else "0.0"
            pt_sel = "COALESCE(prompt_tokens, 0)" if has_pt else "0"
            rows_24h = conn.execute(
                f"SELECT route, provider, outcome, latency_ms, {pt_sel} AS pt, COALESCE(completion_tokens, 0) AS ct, {cost_sel} AS cost_usd "
                "FROM routing_events WHERE ts >= ?",
                (cutoff_24h,),
            ).fetchall()

            all_cost_rows = conn.execute(
                f"SELECT provider, {pt_sel} AS pt, COALESCE(completion_tokens, 0) AS ct, {cost_sel} AS cost_usd FROM routing_events"
            ).fetchall()
            conn.close()

            total_spend = 0.0
            prov_total_spend: dict[str, float] = collections.defaultdict(float)
            for r in all_cost_rows:
                c = float(r["cost_usd"] or 0.0)
                if c == 0.0 and r["provider"] in by_name:
                    c = compute_cost_usd(by_name[r["provider"]], r["pt"], r["ct"])
                total_spend += c
                prov_total_spend[r["provider"]] += c
            summary["total_spend_usd"] = round(total_spend, 5)

            lats_24h: list[float] = []
            ok_24h = 0
            local_24h = 0
            spend_24h = 0.0
            by_p: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
            by_r: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)

            for r in rows_24h:
                pname = r["provider"]
                pinfo = by_name.get(pname)
                c = float(r["cost_usd"] or 0.0)
                if c == 0.0 and pinfo:
                    c = compute_cost_usd(pinfo, r["pt"], r["ct"])
                spend_24h += c
                lat = float(r["latency_ms"] or 0.0)
                lats_24h.append(lat)
                if r["outcome"] == "ok":
                    ok_24h += 1
                if (pinfo and pinfo.get("local")) or "local" in pname.lower():
                    local_24h += 1
                item = {"outcome": r["outcome"], "latency_ms": lat, "cost_usd": c}
                by_p[pname].append(item)
                by_r[r["route"]].append(item)

            n24 = len(rows_24h)
            lats_24h.sort()
            summary["events_24h"] = n24
            summary["ok_rate_24h"] = round(ok_24h / n24, 4) if n24 else 0.0
            summary["local_share_24h"] = round(local_24h / n24, 4) if n24 else 0.0
            summary["p50_ms_24h"] = _percentile(lats_24h, 0.50)
            summary["p95_ms_24h"] = _percentile(lats_24h, 0.95)
            summary["daily_spend_usd"] = round(spend_24h, 5)

            for pname, items in by_p.items():
                lats = sorted(x["latency_ms"] for x in items)
                ok_c = sum(1 for x in items if x["outcome"] == "ok")
                prov_stats[pname] = {
                    "events_24h": len(items),
                    "ok_rate_24h": round(ok_c / len(items), 4),
                    "p50_ms": _percentile(lats, 0.50),
                    "p95_ms": _percentile(lats, 0.95),
                    "spend_24h_usd": round(sum(x["cost_usd"] for x in items), 5),
                    "total_spend_usd": round(prov_total_spend.get(pname, 0.0), 5),
                    "breaker": breakers.get(pname, {"state": "closed", "consecutive_failures": 0}),
                }

            for rname, items in by_r.items():
                lats = sorted(x["latency_ms"] for x in items)
                ok_c = sum(1 for x in items if x["outcome"] == "ok")
                route_stats[rname] = {
                    "events_24h": len(items),
                    "ok_rate_24h": round(ok_c / len(items), 4),
                    "p50_ms": _percentile(lats, 0.50),
                    "p95_ms": _percentile(lats, 0.95),
                    "spend_24h_usd": round(sum(x["cost_usd"] for x in items), 5),
                }
        except Exception as exc:
            summary["db_error"] = str(exc)

    auto_chain = cfg["routes"].get("auto", [])
    auto_ranking = [_RANKER.score_provider(by_name[n], cfg, local_first=True) for n in auto_chain if n in by_name]
    auto_ranking.sort(key=lambda x: -x["score"])

    return {
        "ok": True,
        "summary": summary,
        "auto_ranking": auto_ranking,
        "providers": prov_stats,
        "routes": route_stats,
        "breakers": breakers,
        "cache": _CACHE.stats(),
        "ab_eval": get_ab_eval_report(),
    }


# ---------------- CLI COMMANDS ----------------

def cmd_validate() -> int:
    try:
        cfg = load_config(validate=True)
        print(
            f"OK: {CONFIG_PATH} valid — {len(cfg['providers'])} providers, "
            f"{len(cfg['routes'])} routes, {len(cfg.get('route_aliases') or {})} aliases, "
            f"{len(cfg.get('contracts') or {})} contracts"
        )
        return 0
    except ConfigValidationError as exc:
        print(f"INVALID CONFIG: {exc}", file=sys.stderr)
        return 1


def cmd_health() -> None:
    cfg = load_config()
    breakers = _BREAKERS.snapshot(cfg)
    print("=== AI_OS MULTI-AI ROUTER HEALTH ===")
    for p in cfg["providers"]:
        r = probe_provider(p, use_cache=False)
        cb = breakers.get(p["name"], {}).get("state", "closed")
        lat = f"{r['latency_ms']}ms" if r["latency_ms"] is not None else "-"
        print(f"  {r['name']:18s} [{r['status']:13s}] cb={cb:9s} {lat:8s} {r['detail']}")


def cmd_rank(route: str) -> None:
    cfg = load_config()
    by_name = {p["name"]: p for p in cfg["providers"]}
    eff, chain = resolve_route_chain(route, cfg)
    local_first = eff in set((cfg.get("ranker") or {}).get("local_first_routes") or ["auto"])
    ranked = _RANKER.rank_chain(chain, by_name, eff, cfg)
    print(f"=== HOP RANKING FOR ROUTE '{route}' (effective='{eff}', local_first={local_first}) ===")
    for i, pname in enumerate(ranked, 1):
        s = _RANKER.score_provider(by_name[pname], cfg, local_first=local_first)
        print(
            f"  #{i} {pname:18s} score={s['score']:7.2f} ok={s['success_rate']*100:5.1f}% "
            f"p50={s['p50_ms']:7.1f}ms p95={s['p95_ms']:7.1f}ms n={s['samples']:<4d} cb={s['breaker']}"
        )


def cmd_telemetry() -> None:
    print(json.dumps(get_telemetry(), indent=2))


def cmd_eval(prompt: str, champion: str, challenger: str, max_tokens: int) -> int:
    cfg = load_config()
    by_name = {p["name"]: p for p in cfg["providers"]}
    if champion not in by_name or challenger not in by_name:
        print(f"Unknown provider(s): {champion}, {challenger}", file=sys.stderr)
        return 1
    msgs = [{"role": "user", "content": prompt}]
    req_id = f"eval_{int(time.time()*1000)}"
    ph = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        fc = ex.submit(call_provider, by_name[champion], msgs, 25.0, max_tokens, 0.2)
        fl = ex.submit(call_provider, by_name[challenger], msgs, 25.0, max_tokens, 0.2)
        cr, lr = fc.result(), fl.result()
    ev = record_ab_eval(req_id, "eval", ph, by_name[champion], cr, by_name[challenger], lr)
    print(f"=== A/B EVAL: winner={ev['winner']} ===")
    print(f"  champion   {champion:16s} {cr['outcome']:10s} {cr['latency_ms']:7.1f}ms cost=${cr['cost_usd']:.5f} score={ev['champion_score']}")
    print(f"  challenger {challenger:16s} {lr['outcome']:10s} {lr['latency_ms']:7.1f}ms cost=${lr['cost_usd']:.5f} score={ev['challenger_score']}")
    return 0


def cmd_eval_report() -> None:
    print(json.dumps(get_ab_eval_report(), indent=2))


def cmd_ask(prompt: str, route: str, system: str | None, max_tokens: int, budget_ms: float | None = None, json_mode: bool = False) -> int:
    msgs = []
    if system:
        msgs.append({"role": "system", "content": system})
    msgs.append({"role": "user", "content": prompt})
    rf = {"type": "json_object"} if json_mode else None
    res = route_chat(msgs, route_name=route, max_tokens=max_tokens, budget_ms=budget_ms, response_format=rf)
    if res["ok"]:
        att = res["attempts"][-1] if res["attempts"] else {}
        tag = " [PARTIAL]" if res.get("partial") else (" [CACHE]" if res.get("cache_hit") else "")
        print(
            f"[{res['provider']} / {res['model']}]{tag} "
            f"({len(res['attempts'])} hop(s), {att.get('latency_ms')}ms, in={att.get('prompt_tokens')}, out={att.get('tokens')}, cost=${res.get('cost_usd', 0.0):.5f})"
        )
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
        futs = {ex.submit(call_provider, p, msgs, 25.0, max_tokens, 0.2): p for p in ready}
        for fut in concurrent.futures.as_completed(futs):
            p = futs[fut]
            r = fut.result()
            print(f"\n=== {p['name']} ({p['model']}) | {r['outcome']} | {r['latency_ms']:.0f}ms | in={r['prompt_tokens']} out={r['tokens']} | cost=${r['cost_usd']:.5f} ===")
            print(r["text"] or r["error"])


def cmd_stats() -> None:
    if not ROUTER_DB.exists():
        print("No routing events recorded yet.")
        return
    conn = open_db(ro=True)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(routing_events)")}
    has_pt = "prompt_tokens" in cols
    has_cost = "cost_usd" in cols
    cost_sel = "ROUND(SUM(COALESCE(cost_usd, 0.0)), 5)" if has_cost else "0.0"
    pt_sel = "SUM(COALESCE(prompt_tokens,0))" if has_pt else "0"
    print("=== ROUTER OUTCOME, TOKEN & SPEND SUMMARY ===")
    q = f"""SELECT provider, outcome, COUNT(*) AS n, ROUND(AVG(latency_ms),1) AS avg_ms,
                   ROUND(AVG(tokens_per_sec),2) AS avg_tps,
                   {pt_sel} AS sum_in,
                   SUM(COALESCE(completion_tokens,0)) AS sum_out,
                   {cost_sel} AS spend_usd
            FROM routing_events GROUP BY provider, outcome ORDER BY provider, n DESC"""
    for r in conn.execute(q):
        print(
            f"  {r['provider']:18s} {r['outcome']:14s} n={r['n']:<4d} avg={r['avg_ms']:7.1f}ms  "
            f"tps={str(r['avg_tps'] or '-'):7s} in={r['sum_in']:<7d} out={r['sum_out']:<7d} ${r['spend_usd']:.5f}"
        )
    tel = get_telemetry()
    s = tel["summary"]
    print(
        f"\n=== 24H SUMMARY === events={s['events_24h']} ok={s['ok_rate_24h']*100:.1f}% "
        f"local_share={s['local_share_24h']*100:.1f}% p50={s['p50_ms_24h']}ms p95={s['p95_ms_24h']}ms "
        f"daily_spend=${s['daily_spend_usd']:.5f} total_spend=${s['total_spend_usd']:.5f}"
    )
    print("\n=== LATEST 10 EVENTS ===")
    for r in conn.execute("SELECT ts, route, hop, provider, outcome, latency_ms, tokens_per_sec FROM routing_events ORDER BY id DESC LIMIT 10"):
        print(f"  {r['ts']} [{r['route']}#{r['hop']}] {r['provider']:16s} -> {r['outcome']:14s} {r['latency_ms']}ms tps={r['tokens_per_sec'] or '-'}")
    conn.close()


# ---------------- HTTP GATEWAY SERVER ----------------

def make_handler() -> type[http.server.BaseHTTPRequestHandler]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def _json(self, code: int, obj: Any, extra_headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            if path == "/health":
                cfg = load_config()
                breakers = _BREAKERS.snapshot(cfg)
                provs = []
                for p in cfg["providers"]:
                    pr = probe_provider(p, use_cache=True, cache_ttl=float(cfg.get("probe_cache_ttl_sec", 5.0)))
                    pr["breaker"] = breakers.get(p["name"], {"state": "closed", "consecutive_failures": 0})
                    provs.append(pr)
                self._json(200, {"status": "ok", "providers": provs, "breakers": breakers})
            elif path == "/telemetry":
                self._json(200, get_telemetry())
            elif path == "/eval":
                self._json(200, get_ab_eval_report())
            elif path == "/v1/models":
                cfg = load_config()
                models = (
                    list(cfg["routes"].keys())
                    + list((cfg.get("route_aliases") or {}).keys())
                    + ["triage", "draft-review", "council"]
                )
                seen: set[str] = set()
                deduped = []
                for m in models:
                    if m not in seen:
                        seen.add(m)
                        deduped.append({"id": m, "object": "model"})
                self._json(200, {"object": "list", "data": deduped})
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            if path == "/v1/chat/completions":
                self._handle_chat_completions()
            elif path == "/eval":
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8", errors="replace") or "{}")
                cfg = load_config()
                by_name = {p["name"]: p for p in cfg["providers"]}
                prompt = str(body.get("prompt") or "")
                champ = str(body.get("champion") or "local-gpu")
                chall = str(body.get("challenger") or "venice-fast")
                if not prompt or champ not in by_name or chall not in by_name:
                    self._json(400, {"error": "prompt, champion, challenger required"})
                    return
                msgs = [{"role": "user", "content": prompt}]
                req_id = f"eval_{int(time.time()*1000)}"
                ph = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]
                cr = call_provider(by_name[champ], msgs, timeout=20.0, max_tokens=int(body.get("max_tokens") or 512))
                lr = call_provider(by_name[chall], msgs, timeout=20.0, max_tokens=int(body.get("max_tokens") or 512))
                ev = record_ab_eval(req_id, "eval", ph, by_name[champ], cr, by_name[chall], lr)
                self._json(200, {"ok": True, "eval": ev, "champion": cr, "challenger": lr})
            else:
                self._json(404, {"error": "not found"})

        def _handle_chat_completions(self) -> None:
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8", errors="replace") or "{}")
            except Exception as exc:
                self._json(400, {"error": f"invalid json: {exc}"})
                return

            msgs = body.get("messages") or []
            route = body.get("model") or body.get("provider") or "auto"
            max_toks = int(body.get("max_tokens") or 1024)
            temp = float(body.get("temperature") if body.get("temperature") is not None else 0.2)
            stream = bool(body.get("stream", False))
            tools = body.get("tools")
            response_format = body.get("response_format")
            budget_ms = body.get("budget_ms")
            max_total_tokens = body.get("max_total_tokens")
            need_caps = body.get("need_capabilities")
            skip_contract = bool(body.get("skip_contract", False)) or (self.headers.get("X-AIOS-No-Contract") == "1")
            rag_opt = body.get("rag_prefetch")
            if rag_opt is None and self.headers.get("X-AIOS-RAG") in ("1", "true"):
                rag_opt = True
            no_cache = bool(body.get("no_cache", False)) or ("no-cache" in (self.headers.get("Cache-Control") or "").lower())

            cfg = load_config()
            aliases = cfg.get("route_aliases") or {}
            resolved_special = aliases.get(route, route)

            if stream and resolved_special not in SPECIAL_ROUTES:
                self._stream_response(
                    msgs, route, max_toks, temp, budget_ms=budget_ms, tools=tools,
                    skip_contract=skip_contract, rag_prefetch=rag_opt,
                )
                return

            last_user = next((_message_text(m) for m in reversed(msgs) if m.get("role") == "user"), "")
            sys_msg = next((_message_text(m) for m in msgs if m.get("role") == "system"), None)

            if resolved_special == "triage":
                res = hybrid_triage(last_user, max_tokens=max_toks, system=sys_msg)
            elif resolved_special == "draft-review":
                res = hybrid_draft_review(last_user, max_tokens=max_toks)
            elif resolved_special == "council":
                res = hybrid_council(last_user, members=["venice-cloud", "grok-fast", "local-gpu"], judge="local-gpu", max_tokens=max_toks)
            else:
                res = route_chat(
                    msgs,
                    route_name=route,
                    max_tokens=max_toks,
                    temperature=temp,
                    budget_ms=budget_ms,
                    max_total_tokens=max_total_tokens,
                    tools=tools,
                    response_format=response_format,
                    need_capabilities=need_caps,
                    skip_contract=skip_contract,
                    rag_prefetch=rag_opt,
                    no_cache=no_cache,
                )

            if not res["ok"]:
                self._json(503, {"error": "all_backends_failed", "attempts": res["attempts"]})
                return

            if stream:
                # Special routes requested with stream=true -> emit single SSE chunk + DONE
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                chunk = {
                    "id": res["request_id"],
                    "object": "chat.completion.chunk",
                    "model": f"{res['provider']}:{res['model']}",
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": res["text"]}, "finish_reason": None}],
                }
                end_chunk = {
                    "id": res["request_id"],
                    "object": "chat.completion.chunk",
                    "model": f"{res['provider']}:{res['model']}",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
                self.wfile.write(f"data: {json.dumps(end_chunk)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            last_att = res["attempts"][-1] if res.get("attempts") else {}
            payload = {
                "id": res["request_id"],
                "object": "chat.completion",
                "model": f"{res['provider']}:{res['model']}",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": res["text"]}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": last_att.get("prompt_tokens") or 0,
                    "completion_tokens": last_att.get("tokens") or 0,
                    "total_tokens": (last_att.get("prompt_tokens") or 0) + (last_att.get("tokens") or 0),
                },
                "aios_attempts": res["attempts"],
                "aios_cost_usd": res.get("cost_usd", 0.0),
                "aios_partial": bool(res.get("partial", False)),
            }
            hdrs = {"X-AIOS-Cache": "HIT" if res.get("cache_hit") else "MISS"}
            self._json(200, payload, extra_headers=hdrs)

        def _stream_response(
            self,
            msgs: list[dict[str, Any]],
            route: str,
            max_toks: int,
            temp: float,
            *,
            budget_ms: float | None,
            tools: list[Any] | None,
            skip_contract: bool,
            rag_prefetch: bool | None,
        ) -> None:
            headers_sent = False
            meta: dict[str, Any] = {"request_id": f"req_{int(time.time()*1000)}", "provider": "", "model": ""}
            for ev_kind, payload in route_chat_stream(
                msgs,
                route_name=route,
                max_tokens=max_toks,
                temperature=temp,
                budget_ms=budget_ms,
                tools=tools,
                skip_contract=skip_contract,
                rag_prefetch=rag_prefetch,
            ):
                if ev_kind == "meta":
                    meta = payload
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("X-AIOS-Provider", f"{meta['provider']}:{meta['model']}")
                    self.end_headers()
                    headers_sent = True
                elif ev_kind == "delta":
                    chunk = {
                        "id": meta["request_id"],
                        "object": "chat.completion.chunk",
                        "model": f"{meta['provider']}:{meta['model']}",
                        "choices": [{"index": 0, "delta": {"content": payload}, "finish_reason": None}],
                    }
                    try:
                        self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        return
                elif ev_kind == "done":
                    if headers_sent:
                        end_chunk = {
                            "id": meta["request_id"],
                            "object": "chat.completion.chunk",
                            "model": f"{meta['provider']}:{meta['model']}",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        }
                        try:
                            self.wfile.write(f"data: {json.dumps(end_chunk)}\n\n".encode("utf-8"))
                            self.wfile.write(b"data: [DONE]\n\n")
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError):
                            pass
                    return
                elif ev_kind == "error":
                    if not headers_sent:
                        self._json(503, {"error": "all_backends_failed", "attempts": payload.get("attempts", [])})
                    return

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

    return Handler


def cmd_serve(host: str, port: int) -> None:
    cfg = load_config(validate=True)
    _BREAKERS.bootstrap_from_db(cfg)
    open_db(ro=False).close()
    srv = http.server.ThreadingHTTPServer((host, port), make_handler())
    print(
        f"aios-router v2 gateway listening on http://{host}:{port} "
        f"(SSE + /v1/chat/completions + /telemetry + /health + /eval)",
        flush=True,
    )
    srv.serve_forever()


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS Multi-AI Hybrid Router & Gateway v2")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("validate", help="Validate router_config.json schema")
    sub.add_parser("health", help="Probe all providers and show circuit breaker states")
    sub.add_parser("telemetry", help="Print live JSON self-telemetry (p50/p95, spend, breakers, ranking)")

    rp = sub.add_parser("rank", help="Show dynamic hop ranking for a route")
    rp.add_argument("route", nargs="?", default="auto")

    ap = sub.add_parser("ask")
    ap.add_argument("prompt")
    ap.add_argument("--route", default="auto")
    ap.add_argument("--system", default=None)
    ap.add_argument("--max-tokens", type=int, default=1024)
    ap.add_argument("--budget-ms", type=float, default=None)
    ap.add_argument("--json", action="store_true", dest="json_mode")

    tp = sub.add_parser("triage", help="Local LLM triages privacy/complexity ($0) and escalates only when needed")
    tp.add_argument("prompt")
    tp.add_argument("--system", default=None)
    tp.add_argument("--max-tokens", type=int, default=1024)

    dp = sub.add_parser("draft-review", help="Local LLM drafts ($0) -> Cloud frontier model reviews & sharpens")
    dp.add_argument("prompt")
    dp.add_argument("--reviewer", default="grok-cloud")
    dp.add_argument("--max-tokens", type=int, default=1024)

    cnp = sub.add_parser("council", help="Parallel Cloud+Local fan-out -> Judge synthesizes consensus")
    cnp.add_argument("prompt")
    cnp.add_argument("--members", default="venice-cloud,grok-fast,local-gpu")
    cnp.add_argument("--judge", default="local-gpu")
    cnp.add_argument("--max-tokens", type=int, default=768)
    cnp.add_argument("--show-members", action="store_true")

    cp = sub.add_parser("compare")
    cp.add_argument("prompt")
    cp.add_argument("--providers", default=None, help="Comma-separated provider subset")
    cp.add_argument("--max-tokens", type=int, default=512)

    ep = sub.add_parser("eval", help="Run an A/B eval between champion and challenger")
    ep.add_argument("prompt")
    ep.add_argument("--champion", default="local-gpu")
    ep.add_argument("--challenger", default="venice-fast")
    ep.add_argument("--max-tokens", type=int, default=512)

    sub.add_parser("eval-report", help="Show aggregated A/B eval results and promotion recommendations")
    sub.add_parser("stats")

    sp = sub.add_parser("serve")
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8099)

    args = p.parse_args()
    if args.cmd == "validate":
        return cmd_validate()
    if args.cmd == "health":
        cmd_health()
    elif args.cmd == "rank":
        cmd_rank(args.route)
    elif args.cmd == "telemetry":
        cmd_telemetry()
    elif args.cmd == "ask":
        return cmd_ask(args.prompt, args.route, args.system, args.max_tokens, args.budget_ms, args.json_mode)
    elif args.cmd == "triage":
        return cmd_triage(args.prompt, args.system, args.max_tokens)
    elif args.cmd == "draft-review":
        return cmd_draft_review(args.prompt, args.reviewer, args.max_tokens)
    elif args.cmd == "council":
        return cmd_council(args.prompt, args.members, args.judge, args.max_tokens, args.show_members)
    elif args.cmd == "compare":
        cmd_compare(args.prompt, args.providers, args.max_tokens)
    elif args.cmd == "eval":
        return cmd_eval(args.prompt, args.champion, args.challenger, args.max_tokens)
    elif args.cmd == "eval-report":
        cmd_eval_report()
    elif args.cmd == "stats":
        cmd_stats()
    elif args.cmd == "serve":
        cmd_serve(args.host, args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
