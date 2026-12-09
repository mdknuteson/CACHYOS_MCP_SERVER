#!/usr/bin/env python3
"""
aios_research.py - Browser VM -> aios-router LLM -> DuckDB RAG Research Pipeline

Fetches live web pages through the isolated AI_OS Browser VM (127.0.0.1:8108),
respects human verification/login gates (pauses with live noVNC link, never bypasses),
synthesizes a citation-grounded Markdown dossier via aios-router (127.0.0.1:8099,
default $0 local model), saves to /home/mknuteson/AI_OS/research/, and runs
incremental DuckDB RAG indexing so findings are immediately searchable locally.

Usage:
  aios_research.py ingest <url> [url2 ...] [--topic "<topic>"] [--route local|auto|grok-fast|venice] [--no-index]
  aios_research.py capture-current [--topic "<topic>"] [--route local|auto|grok-fast|venice] [--no-index]
  aios_research.py list
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

BROWSER_API = "http://127.0.0.1:8108"
NOVNC_URL = "http://127.0.0.1:6080/vnc.html?autoconnect=1&resize=scale"
ROUTER_CHAT_URL = "http://127.0.0.1:8099/v1/chat/completions"
TOKEN_FILE = Path("/mnt/nvme-fast/scratch/.aios_bridge_token")
RESEARCH_DIR = Path("/home/mknuteson/AI_OS/research")
RAG_BIN = Path("/home/mknuteson/AI_OS/aios_rag.py")

THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def slugify(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")
    return (s[:48] or "research-note").strip("-")


def load_token() -> str:
    if not TOKEN_FILE.is_file():
        raise FileNotFoundError(f"Bridge token missing: {TOKEN_FILE}")
    return TOKEN_FILE.read_text(encoding="utf-8").strip()


def browser_call(method: str, path: str, payload: dict[str, Any] | None = None, timeout: int = 75) -> dict[str, Any]:
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {load_token()}",
    }
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(f"{BROWSER_API}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def synthesize_notes(topic: str, pages: list[dict[str, Any]], route: str) -> tuple[str, str]:
    blocks = []
    for i, pg in enumerate(pages, 1):
        blocks.append(
            f"[Source {i}] {pg.get('title') or pg.get('url')}\n"
            f"URL: {pg.get('url')}\n"
            f"Content:\n{(pg.get('text') or '')[:3000]}"
        )
    context = "\n\n---\n\n".join(blocks)
    payload = {
        "model": route,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are an AI_OS research synthesizer. Write a crisp, factual Markdown research brief "
                    "using ONLY the supplied web page sources. Include:\n"
                    "1. Executive Summary (3-5 bullets)\n"
                    "2. Key Technical Details & Facts (with source URLs)\n"
                    "3. Actionable Takeaways\n"
                    "Be concise and do not invent facts not present in the sources."
                ),
            },
            {
                "role": "user",
                "content": f"Research Topic: {topic}\n\nSources:\n{context}" + ("\n\n/no_think" if route in ("local", "auto") else ""),
            },
        ],
        "max_tokens": 300,
    }
    req = urllib.request.Request(
        ROUTER_CHAT_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        raw = data["choices"][0]["message"]["content"]
        cleaned = THINK_RE.sub("", raw).strip()
        model_used = data.get("model") or route
        return cleaned, str(model_used)
    except Exception as exc:
        # Fallback: preserve extracted source highlights even if LLM times out
        fallback = f"*(LLM synthesis skipped: {exc})*\n\n" + "\n\n".join(
            f"### {pg.get('title') or pg.get('url')}\n- URL: {pg.get('url')}\n\n{(pg.get('text') or '')[:1200]}"
            for pg in pages
        )
        return fallback, f"{route} (fallback)"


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


def write_dossier(topic: str, pages: list[dict[str, Any]], synthesis: str, route: str, model_used: str) -> Path:
    RESEARCH_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d_%H%M%S")
    out_path = RESEARCH_DIR / f"{ts}_{slugify(topic)}.md"
    lines = [
        f"# Research Brief: {topic}",
        "",
        f"- **Captured:** {utc_now()}",
        f"- **Route / Model:** `{route}` (`{model_used}`)",
        f"- **Sources:** {len(pages)}",
        "",
        "## Synthesis",
        "",
        synthesis.strip(),
        "",
        "## Captured Sources & Excerpts",
        "",
    ]
    for i, pg in enumerate(pages, 1):
        title = pg.get("title") or pg.get("url") or f"Source {i}"
        lines.append(f"### {i}. {title}")
        lines.append(f"- **URL:** {pg.get('url')}")
        if pg.get("http_status") is not None:
            lines.append(f"- **HTTP:** {pg.get('http_status')}")
        lines.append("")
        excerpt = (pg.get("text") or "").strip()[:3500]
        lines.append(excerpt)
        lines.append("")
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path


def ingest_urls(urls: list[str], *, route: str, topic: str = "", wait_ms: int = 800, no_index: bool = False) -> dict[str, Any]:
    pages: list[dict[str, Any]] = []
    human_gates: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for url in urls:
        try:
            resp = browser_call(
                "POST",
                "/v1/browse/fetch",
                {"url": url, "wait_ms": wait_ms, "max_chars": 12000, "screenshot": False},
            )
            if not resp.get("ok"):
                errors.append({"url": url, "error": resp.get("error", "fetch failed")})
                continue
            r = resp["result"]
            if r.get("status") == "human_action_required":
                human_gates.append(
                    {
                        "url": r.get("url") or url,
                        "reason": r.get("reason"),
                        "novnc_url": r.get("novnc_url", NOVNC_URL),
                    }
                )
                continue
            pages.append(r)
        except Exception as exc:
            errors.append({"url": url, "error": str(exc)})

    if not pages:
        return {
            "ok": False,
            "status": "human_action_required" if human_gates else "error",
            "human_gates": human_gates,
            "errors": errors,
            "novnc_url": NOVNC_URL,
        }

    resolved_topic = topic.strip() or (pages[0].get("title") or pages[0].get("url") or "Web Research")
    synthesis, model_used = synthesize_notes(resolved_topic, pages, route)
    dossier = write_dossier(resolved_topic, pages, synthesis, route, model_used)
    rag_res = {"skipped": True} if no_index else run_rag_index()
    return {
        "ok": True,
        "status": "partial_human_gate" if human_gates else "ok",
        "topic": resolved_topic,
        "file": str(dossier),
        "route": route,
        "model_used": model_used,
        "sources": [{"url": p.get("url"), "title": p.get("title")} for p in pages],
        "human_gates": human_gates,
        "errors": errors,
        "rag": rag_res,
        "summary_preview": synthesis[:700],
    }


def cmd_ingest(args: argparse.Namespace) -> int:
    out = ingest_urls(list(args.urls), route=args.route, topic=args.topic or "", wait_ms=args.wait, no_index=args.no_index)
    print(json.dumps(out, indent=2))
    if not out.get("ok"):
        return 2 if out.get("status") == "human_action_required" else 1
    return 0


def capture_current_tab(*, route: str, topic: str = "", no_index: bool = False) -> dict[str, Any]:
    resp = browser_call("GET", "/v1/browse/state?max_chars=12000")
    if not resp.get("ok"):
        return {"ok": False, "error": resp.get("error", "state failed")}
    r = resp["result"]
    if r.get("status") == "human_action_required":
        return {
            "ok": False,
            "status": "human_action_required",
            "url": r.get("url"),
            "reason": r.get("reason"),
            "novnc_url": r.get("novnc_url", NOVNC_URL),
        }
    if not r.get("url") or r.get("url") == "about:blank":
        return {"ok": False, "error": "Browser tab is blank (about:blank). Open a page first."}

    resolved_topic = topic.strip() or (r.get("title") or r.get("url"))
    synthesis, model_used = synthesize_notes(resolved_topic, [r], route)
    dossier = write_dossier(resolved_topic, [r], synthesis, route, model_used)
    rag_res = {"skipped": True} if no_index else run_rag_index()
    return {
        "ok": True,
        "status": "ok",
        "topic": resolved_topic,
        "file": str(dossier),
        "route": route,
        "model_used": model_used,
        "sources": [{"url": r.get("url"), "title": r.get("title")}],
        "rag": rag_res,
        "summary_preview": synthesis[:700],
    }


def cmd_capture_current(args: argparse.Namespace) -> int:
    out = capture_current_tab(route=args.route, topic=args.topic or "", no_index=args.no_index)
    print(json.dumps(out, indent=2))
    if not out.get("ok"):
        return 2 if out.get("status") == "human_action_required" else 1
    return 0


def cmd_list() -> int:
    RESEARCH_DIR.mkdir(parents=True, exist_ok=True)
    items = []
    for f in sorted(RESEARCH_DIR.glob("*.md"), reverse=True)[:30]:
        first = ""
        try:
            first = f.read_text(encoding="utf-8", errors="ignore").splitlines()[0].lstrip("# ").strip()
        except Exception:
            pass
        items.append({"file": str(f), "name": f.name, "title": first, "size_kb": round(f.stat().st_size / 1024, 1)})
    print(json.dumps({"ok": True, "count": len(items), "notes": items}, indent=2))
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS Browser VM -> Local LLM -> DuckDB RAG Research Pipeline")
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("ingest", help="Fetch URLs in Browser VM, synthesize via aios-router, index in DuckDB RAG")
    pi.add_argument("urls", nargs="+")
    pi.add_argument("--topic", default="", help="Research topic label")
    pi.add_argument("--route", default="local", help="aios-router route (local, auto, grok-fast, venice)")
    pi.add_argument("--wait", type=int, default=800, help="Post-load wait ms")
    pi.add_argument("--no-index", action="store_true", help="Skip incremental DuckDB RAG re-index")

    pc = sub.add_parser("capture-current", help="Capture currently open noVNC browser tab, synthesize, and index in RAG")
    pc.add_argument("--topic", default="")
    pc.add_argument("--route", default="local")
    pc.add_argument("--no-index", action="store_true")

    sub.add_parser("list", help="List saved research dossiers")

    args = p.parse_args()
    if args.cmd == "ingest":
        return cmd_ingest(args)
    if args.cmd == "capture-current":
        return cmd_capture_current(args)
    if args.cmd == "list":
        return cmd_list()
    return 2


if __name__ == "__main__":
    sys.exit(main())
