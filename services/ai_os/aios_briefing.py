#!/usr/bin/env python3
"""
aios_briefing.py - Scheduled Daily AI_OS Intelligence Briefing Engine

Uses the isolated AI_OS Browser VM (:8108) to read curated high-signal technical
sources from briefing_watchlist.json, synthesizes an actionable daily intelligence
digest via aios-router (:8099), writes Markdown to /home/mknuteson/AI_OS/research/briefings/,
updates /mnt/nvme-fast/scratch/latest_briefing.json for Mission Control, indexes the
new briefing into DuckDB RAG, and logs the run in aios_memory.db.

Usage:
  aios_briefing.py run [--route grok-fast|local|auto] [--max-sources 5] [--no-index]
  aios_briefing.py latest
  aios_briefing.py watchlist
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

AI_OS_DIR = Path("/home/mknuteson/AI_OS")
WATCHLIST_FILE = AI_OS_DIR / "briefing_watchlist.json"
BRIEFINGS_DIR = AI_OS_DIR / "research" / "briefings"
LATEST_JSON = Path("/mnt/nvme-fast/scratch/latest_briefing.json")
TOKEN_FILE = Path("/mnt/nvme-fast/scratch/.aios_bridge_token")
RAG_BIN = AI_OS_DIR / "aios_rag.py"
BROWSER_API = "http://127.0.0.1:8108"
ROUTER_CHAT_URL = "http://127.0.0.1:8099/v1/chat/completions"
THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)

sys.path.insert(0, str(AI_OS_DIR))
try:
    import aios_memory  # type: ignore
except Exception:
    aios_memory = None


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def load_token() -> str:
    if not TOKEN_FILE.is_file():
        raise FileNotFoundError(f"Missing bridge token: {TOKEN_FILE}")
    return TOKEN_FILE.read_text(encoding="utf-8").strip()


def fetch_page(url: str) -> dict[str, Any]:
    req = urllib.request.Request(
        f"{BROWSER_API}/v1/browse/fetch",
        data=json.dumps({"url": url, "wait_ms": 900, "max_chars": 6000, "screenshot": False}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {load_token()}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=75) as resp:
        return json.loads(resp.read().decode("utf-8"))


def synthesize_briefing(date_str: str, items: list[dict[str, Any]], route: str) -> tuple[str, str]:
    blocks = []
    for i, it in enumerate(items, 1):
        blocks.append(
            f"[{i}] {it['name']} ({it['category']}) — Focus: {it['focus']}\n"
            f"URL: {it['url']}\n"
            f"Page Title: {it.get('title', '')}\n"
            f"Excerpt:\n{(it.get('text') or '')[:2600]}"
        )
    context = "\n\n---\n\n".join(blocks)
    payload = {
        "model": route,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are the AI_OS Daily Intelligence Officer for a CachyOS/Arch Linux workstation "
                    "running a custom NixOS 26.05 VM flake, DuckDB local RAG, and local llama.cpp/Ollama MoE stack. "
                    "Produce a crisp, high-signal Markdown daily briefing from ONLY the supplied sources:\n"
                    "1. **Action & Intervention Alerts** (any Arch/CachyOS manual intervention or breaking upgrade notice — or explicitly state 'None detected')\n"
                    "2. **Stack Updates by Area** (Host OS, Custom NixOS, Local RAG/DuckDB, Local AI/llama.cpp — concise bullets with dates/versions & URLs)\n"
                    "3. **Recommended Workstation Action** (1-2 concrete next steps or 'No action needed today')\n"
                    "Be factual, concise, and never invent items absent from the sources."
                ),
            },
            {
                "role": "user",
                "content": f"Date: {date_str}\n\nWatchlist Sources:\n{context}" + ("\n\n/no_think" if route in ("local", "auto") else ""),
            },
        ],
        "max_tokens": 750,
    }
    req = urllib.request.Request(
        ROUTER_CHAT_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    raw = data["choices"][0]["message"]["content"]
    cleaned = THINK_RE.sub("", raw).strip()
    return cleaned, str(data.get("model") or route)


def run_rag_index() -> dict[str, Any]:
    if not RAG_BIN.is_file():
        return {"ok": False, "error": "aios_rag.py not found"}
    p = subprocess.run([str(RAG_BIN), "index"], text=True, capture_output=True, timeout=180)
    if p.returncode != 0:
        return {"ok": False, "error": (p.stderr or p.stdout).strip()[:400]}
    try:
        return json.loads(p.stdout)
    except Exception:
        return {"ok": True, "raw": p.stdout.strip()[:400]}


def log_experiment(run_id: str, status: str, dur: float, metrics: dict[str, Any], notes: str) -> None:
    if aios_memory is None:
        return
    try:
        conn = aios_memory.connect_rw()
        try:
            conn.execute(
                "INSERT INTO experiments (run_id, name, mode, status, duration_sec, metrics_json, notes, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, "aios_daily_briefing", "research_briefing", status, round(dur, 2), json.dumps(metrics), notes, utc_now()),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def run_daily_briefing(*, route: str | None = None, max_sources: int = 5, no_index: bool = False) -> dict[str, Any]:
    t0 = time.monotonic()
    cfg = json.loads(WATCHLIST_FILE.read_text(encoding="utf-8"))
    route = route or cfg.get("default_route", "grok-fast")
    fallback_route = cfg.get("fallback_route", "local")
    sources = sorted(cfg.get("sources", []), key=lambda x: x.get("priority", 99))[:max_sources]

    captured: list[dict[str, Any]] = []
    gates: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for src in sources:
        url = src["url"]
        try:
            resp = fetch_page(url)
            if not resp.get("ok"):
                errors.append({"name": src["name"], "url": url, "error": resp.get("error", "fetch failed")})
                continue
            r = resp["result"]
            if r.get("status") == "human_action_required":
                gates.append({"name": src["name"], "url": r.get("url") or url, "reason": r.get("reason")})
                continue
            captured.append(
                {
                    "name": src["name"],
                    "category": src.get("category", "general"),
                    "focus": src.get("focus", ""),
                    "url": r.get("url") or url,
                    "title": r.get("title", ""),
                    "http_status": r.get("http_status"),
                    "text": r.get("text", ""),
                }
            )
        except Exception as exc:
            errors.append({"name": src["name"], "url": url, "error": str(exc)})

    if not captured:
        return {"ok": False, "error": "No watchlist sources captured", "gates": gates, "errors": errors}

    date_str = datetime.datetime.now().strftime("%Y-%m-%d")
    model_used = route
    try:
        digest, model_used = synthesize_briefing(date_str, captured, route)
    except Exception as exc:
        if fallback_route and fallback_route != route:
            try:
                digest, model_used = synthesize_briefing(date_str, captured, fallback_route)
            except Exception as exc2:
                digest = f"*(Synthesis failed: {exc}; fallback failed: {exc2})*"
                model_used = "fallback"
        else:
            digest = f"*(Synthesis failed: {exc})*"
            model_used = "fallback"

    BRIEFINGS_DIR.mkdir(parents=True, exist_ok=True)
    md_path = BRIEFINGS_DIR / f"{date_str}_daily_briefing.md"
    lines = [
        f"# AI_OS Daily Intelligence Briefing — {date_str}",
        "",
        f"- **Generated:** {utc_now()}",
        f"- **Model:** `{model_used}`",
        f"- **Sources Captured:** {len(captured)}/{len(sources)}",
        "",
        digest.strip(),
        "",
        "## Watched Sources",
        "",
    ]
    for it in captured:
        lines.append(f"- **{it['name']}** ({it['category']}): {it['url']} — _{it['title']}_")
    if gates:
        lines.append("")
        lines.append("### Skipped (Human Verification Gate)")
        for g in gates:
            lines.append(f"- {g['name']}: {g['url']} ({g['reason']})")
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    rag_res = {"skipped": True} if no_index else run_rag_index()
    dur = round(time.monotonic() - t0, 2)

    summary_obj = {
        "ok": True,
        "date": date_str,
        "generated_at": utc_now(),
        "duration_sec": dur,
        "file": str(md_path),
        "model_used": model_used,
        "sources_ok": len(captured),
        "sources_total": len(sources),
        "sources": [{"name": c["name"], "category": c["category"], "url": c["url"]} for c in captured],
        "human_gates": gates,
        "errors": errors,
        "rag": rag_res,
        "digest": digest,
    }
    LATEST_JSON.parent.mkdir(parents=True, exist_ok=True)
    LATEST_JSON.write_text(json.dumps(summary_obj, indent=2), encoding="utf-8")
    log_experiment(
        f"briefing-{date_str}-{int(time.time())}",
        "ok",
        dur,
        {"sources_ok": len(captured), "sources_total": len(sources), "model_used": model_used, "file": str(md_path)},
        f"Daily briefing ({len(captured)}/{len(sources)} sources) indexed in RAG",
    )

    return summary_obj


def latest_briefing_dict() -> dict[str, Any]:
    if not LATEST_JSON.is_file():
        return {"ok": False, "message": "No daily briefing generated yet. Call with refresh=true to generate one."}
    return json.loads(LATEST_JSON.read_text(encoding="utf-8"))


def cmd_run(args: argparse.Namespace) -> int:
    out = run_daily_briefing(route=args.route, max_sources=args.max_sources, no_index=args.no_index)
    print(json.dumps(out, indent=2))
    return 0 if out.get("ok") else 1


def cmd_latest() -> int:
    out = latest_briefing_dict()
    print(json.dumps(out, indent=2))
    return 0 if out.get("ok", True) and "error" not in out else 1


def cmd_watchlist() -> int:
    print(WATCHLIST_FILE.read_text(encoding="utf-8"))
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS Daily Intelligence Briefing Engine")
    sub = p.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("run", help="Fetch watchlist via Browser VM, synthesize briefing, index in RAG")
    pr.add_argument("--route", default="", help="Override aios-router route (grok-fast, local, auto, venice)")
    pr.add_argument("--max-sources", type=int, default=5)
    pr.add_argument("--no-index", action="store_true")
    sub.add_parser("latest", help="Print latest briefing JSON")
    sub.add_parser("watchlist", help="Print watchlist JSON")

    args = p.parse_args()
    if args.cmd == "run":
        return cmd_run(args)
    if args.cmd == "latest":
        return cmd_latest()
    if args.cmd == "watchlist":
        return cmd_watchlist()
    return 2


if __name__ == "__main__":
    sys.exit(main())
