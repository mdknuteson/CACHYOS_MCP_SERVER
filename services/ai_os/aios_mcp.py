#!/usr/bin/env python3
"""
aios_mcp.py - AI_OS Local Model Context Protocol (MCP) Tool Server

Dual-transport MCP server (MCP 2025-03-26 / 2024-11-05 JSON-RPC 2.0):
  1. Stdio transport (default): wired directly into ~/.gemini/config/mcp_config.json
  2. Streamable HTTP transport (`--http --port 8109`): runs as aios-mcp.service under aios.slice

Exposes 11 native AI_OS capabilities with strict secret hygiene (never leaks tokens/keys):
  - aios_session_boot      : Unified cold-start packet (Mack contract, mental state, telemetry, privilege)
  - aios_os_health         : Watchdog, disks, VMs, router, RAG & briefing pulse
  - aios_memory_query      : Query persistent aios_memory.db (decisions, lessons, runbooks, goals, changes)
  - aios_memory_remember   : Record a decision, lesson, change, runbook, goal, or preference
  - aios_rag_search        : Semantic + keyword search over local DuckDB RAG
  - aios_rag_ask           : Grounded Q&A over local DuckDB RAG via aios-router
  - aios_browser_fetch     : Fetch & extract web page via isolated aios-browser KVM VM (:8108)
  - aios_browser_state     : Inspect current open tab in aios-browser VM (post-noVNC takeover)
  - aios_research_ingest   : Browser VM -> LLM synthesis -> Markdown dossier -> DuckDB RAG
  - aios_briefing_latest   : Read latest Daily Intelligence Briefing (or trigger fresh run)
  - aios_mesh_compute      : Inspect 3-OS calibrated compute mesh or run calibrated cluster benchmark
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

AI_OS_DIR = Path("/home/mknuteson/AI_OS")
sys.path.insert(0, str(AI_OS_DIR))
MEMORY_DB = AI_OS_DIR / "aios_memory.db"
WATCHDOG_STATE = Path("/mnt/nvme-fast/scratch/watchdog_state.json")
LATEST_BRIEFING = Path("/mnt/nvme-fast/scratch/latest_briefing.json")
CALIBRATION_FILE = Path("/mnt/nvme-fast/scratch/mesh_calibration.json")
TOKEN_FILE = Path("/mnt/nvme-fast/scratch/.aios_bridge_token")
import aios_mcp_lib  # noqa: E402
import aios_grok_archive  # noqa: E402
import aios_grok_media  # noqa: E402

BROWSER_API = "http://127.0.0.1:8108"
BRIDGE_API = "http://127.0.0.1:8105"
ROUTER_API = "http://127.0.0.1:8099"
COCKPIT_API = "http://127.0.0.1:8100"
SUPPORTED_VERSIONS = ("2025-03-26", "2024-11-05")


def _load_bridge_token() -> str:
    if not TOKEN_FILE.is_file():
        raise FileNotFoundError(f"Bridge token missing: {TOKEN_FILE}")
    return TOKEN_FILE.read_text(encoding="utf-8").strip()


def _svc_token() -> str:
    """AIOS service token for loopback cockpit calls (cockpit PIN must never lock MCP out)."""
    tok = os.environ.get("AIOS_SERVICE_TOKEN", "").strip()
    if tok:
        return tok
    sec = Path.home() / ".config" / "aios" / "secrets.env"
    try:
        for line in sec.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("AIOS_SERVICE_TOKEN="):
                return line.split("=", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return ""


def _http_json(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    bearer: bool = False,
    timeout: int = 75,
) -> Any:
    headers = {"Accept": "application/json"}
    if bearer:
        headers["Authorization"] = f"Bearer {_load_bridge_token()}"
    elif url.startswith(COCKPIT_API):
        # Internal caller: always present the service token so a cockpit PIN never 401s us.
        _tok = _svc_token()
        if _tok:
            headers["Authorization"] = f"Bearer {_tok}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return json.loads(body)
        except Exception:
            raise RuntimeError(f"HTTP {exc.code}: {body[:300]}")


def _read_json_safe(path: Path) -> Any:
    return aios_mcp_lib.read_json_file(path)


# ==================== TOOL IMPLEMENTATIONS ====================


def tool_session_boot(args: dict[str, Any]) -> dict[str, Any]:
    return aios_mcp_lib.session_boot(no_telemetry=bool(args.get("no_telemetry")))


def tool_os_health(_args: dict[str, Any]) -> dict[str, Any]:
    watchdog = _read_json_safe(WATCHDOG_STATE)
    briefing = _read_json_safe(LATEST_BRIEFING)
    calibration = _read_json_safe(CALIBRATION_FILE)
    router_health = None
    try:
        router_health = _http_json("GET", f"{ROUTER_API}/health", timeout=4)
    except Exception as exc:
        router_health = {"status": "unreachable", "error": str(exc)}
    browser_health = None
    try:
        browser_health = _http_json("GET", f"{BROWSER_API}/health", timeout=4)
    except Exception as exc:
        browser_health = {"status": "unreachable", "error": str(exc)}
    try:
        rag_stats = aios_mcp_lib.rag_stats()
    except Exception as exc:
        rag_stats = {"error": str(exc)}
    try:
        vms = aios_mcp_lib.lab_vm_list()
    except Exception as exc:
        vms = [{"error": str(exc)}]
    return {
        "watchdog": watchdog,
        "vms": vms,
        "browser_vm": browser_health,
        "router_providers": [
            {"name": p["name"], "status": p["status"]}
            for p in (router_health or {}).get("providers", [])
            if p.get("status") in ("ready", "key_ready")
        ],
        "mesh_calibration_msamples_s": calibration,
        "rag": rag_stats,
        "latest_briefing": {
            "date": briefing.get("date"),
            "file": briefing.get("file"),
            "sources_ok": briefing.get("sources_ok"),
            "sources_total": briefing.get("sources_total"),
        }
        if isinstance(briefing, dict)
        else None,
    }


def tool_memory_query(args: dict[str, Any]) -> dict[str, Any]:
    return aios_mcp_lib.memory_query(
        kind=str(args.get("kind") or "all"),
        query=str(args.get("query") or ""),
        limit=int(args.get("limit") or 15),
    )


def tool_memory_remember(args: dict[str, Any]) -> dict[str, Any]:
    return aios_mcp_lib.memory_remember(
        kind=str(args.get("kind") or ""),
        title=str(args.get("title") or ""),
        body=str(args.get("body") or ""),
        domain=str(args["domain"]).strip() if args.get("domain") else None,
        extra=str(args["extra"]).strip() if args.get("extra") else None,
        status=str(args["status"]).strip() if args.get("status") else None,
    )


def tool_rag_search(args: dict[str, Any]) -> dict[str, Any]:
    return aios_mcp_lib.rag_search(query=str(args.get("query") or "").strip(), top=int(args.get("top") or 5))


def tool_rag_ask(args: dict[str, Any]) -> dict[str, Any]:
    return aios_mcp_lib.rag_ask(
        question=str(args.get("question") or "").strip(),
        route=str(args.get("route") or "grok-fast").strip(),
        top=int(args.get("top") or 5),
    )


def tool_browser_fetch(args: dict[str, Any]) -> dict[str, Any]:
    url = str(args.get("url") or "").strip()
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("url must be a valid http:// or https:// address")
    wait_ms = min(max(int(args.get("wait_ms") or 800), 0), 8000)
    max_chars = min(max(int(args.get("max_chars") or 10000), 500), 30000)
    return _http_json(
        "POST",
        f"{BROWSER_API}/v1/browse/fetch",
        {"url": url, "wait_ms": wait_ms, "max_chars": max_chars, "screenshot": False},
        bearer=True,
        timeout=75,
    )


def tool_browser_state(args: dict[str, Any]) -> dict[str, Any]:
    max_chars = min(max(int(args.get("max_chars") or 10000), 500), 30000)
    return _http_json(
        "GET",
        f"{BROWSER_API}/v1/browse/state?max_chars={max_chars}&screenshot=0",
        bearer=True,
        timeout=30,
    )


def tool_research_ingest(args: dict[str, Any]) -> dict[str, Any]:
    raw_urls = args.get("urls") or []
    if isinstance(raw_urls, str):
        raw_urls = [u.strip() for u in raw_urls.split() if u.strip()]
    return aios_mcp_lib.research_ingest(
        urls=[str(u) for u in raw_urls],
        route=str(args.get("route") or "grok-fast").strip(),
        topic=str(args.get("topic") or "").strip()[:160],
        capture_current=bool(args.get("capture_current", False)),
    )


def tool_briefing_latest(args: dict[str, Any]) -> dict[str, Any]:
    return aios_mcp_lib.briefing_latest(
        refresh=bool(args.get("refresh", False)),
        route=str(args.get("route") or "grok-fast").strip(),
    )


def tool_mesh_compute(args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "status").strip().lower()
    if action == "status":
        health = _http_json("GET", f"{BRIDGE_API}/health", timeout=10)
        nodes = _http_json("GET", f"{BRIDGE_API}/v1/mesh/nodes", bearer=True, timeout=10)
        cal = _read_json_safe(CALIBRATION_FILE) or {}
        return {"bridge": health, "nodes": nodes, "calibration_msamples_s": cal}
    if action == "cluster_bench":
        total = min(max(int(args.get("total_samples") or 100_000_000), 10_000_000), 500_000_000)
        return _http_json(
            "POST",
            f"{BRIDGE_API}/v1/compute/cluster-bench",
            {"total_samples": total},
            bearer=True,
            timeout=90,
        )
    raise ValueError("action must be 'status' or 'cluster_bench'")


def tool_grok_history_search(args: dict[str, Any]) -> dict[str, Any]:
    q = str(args.get("query") or "").strip()
    if not q:
        raise ValueError("query is required")
    top = min(max(int(args.get("top") or 8), 1), 25)
    project = str(args["project"]).strip() if args.get("project") else None
    hits = aios_grok_archive.search_history(query=q, top=top, project=project)
    return {"ok": True, "query": q, "count": len(hits), "hits": hits}


def tool_grok_thread_read(args: dict[str, Any]) -> dict[str, Any]:
    cid = str(args.get("conv_id") or "").strip()
    if not cid:
        raise ValueError("conv_id is required")
    limit = min(max(int(args.get("limit") or 50), 1), 200)
    offset = max(int(args.get("offset") or 0), 0)
    active_only = not bool(args.get("all_branches", False))
    return aios_grok_archive.read_thread(conv_id=cid, limit=limit, offset=offset, active_only=active_only)


def tool_grok_personal_chat(args: dict[str, Any]) -> dict[str, Any]:
    msg = str(args.get("message") or "").strip()
    if not msg:
        raise ValueError("message is required")
    conv_id = str(args["conv_id"]).strip() if args.get("conv_id") else None
    job_id = str(args["job_id"]).strip() if args.get("job_id") else None
    full_archive = bool(args.get("full_archive", True))
    route = str(args.get("route") or "auto").strip()
    project = str(args["project"]).strip() if args.get("project") else None
    top_k = min(max(int(args.get("top_k") or 6), 0), 15)
    max_tokens = min(max(int(args.get("max_tokens") or 1024), 64), 4096)
    save = bool(args.get("save", True))
    return aios_grok_archive.chat(
        message=msg,
        conv_id=conv_id,
        job_id=job_id,
        full_archive=full_archive,
        route=route,
        project=project,
        top_k=top_k,
        max_tokens=max_tokens,
        save=save,
    )


def tool_grok_jobs(args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "list").strip().lower()
    if action == "list":
        st = str(args["status"]).strip() if args.get("status") else None
        return {"ok": True, "jobs": aios_grok_archive.list_jobs(status=st)}
    if action == "new":
        return aios_grok_archive.create_job(
            title=str(args.get("title") or "Untitled Job"),
            goal=str(args.get("goal") or ""),
            success_test=str(args.get("success_test") or ""),
            kind=str(args.get("kind") or "chat"),
            project=str(args.get("project") or ""),
            files=args.get("files") if isinstance(args.get("files"), list) else [],
            motor=str(args.get("motor") or "auto"),
            media_backend=str(args.get("media_backend") or "auto"),
            gloves=str(args.get("gloves") or "on"),
            authority=args.get("authority"),
        )
    jid = str(args.get("job_id") or "").strip()
    if not jid:
        raise ValueError(f"job_id is required for action '{action}'")
    if action == "show":
        return aios_grok_archive.get_job(jid)
    if action == "set":
        return aios_grok_archive.update_job(jid, args.get("updates") or {})
    if action == "close":
        return aios_grok_archive.close_job(jid)
    if action == "scratch_get":
        return {"ok": True, "job_id": jid, "content": aios_grok_archive.read_scratchpad(jid)}
    if action == "scratch_set":
        return aios_grok_archive.write_scratchpad(jid, str(args.get("content") or ""), append=bool(args.get("append", False)))
    if action == "propose":
        return aios_grok_archive.add_proposal(
            job_id=jid,
            kind=str(args.get("proposal_kind") or "command"),
            summary=str(args.get("summary") or ""),
            command=str(args.get("command") or ""),
            diff=str(args.get("diff") or ""),
            service=str(args.get("service") or ""),
        )
    raise ValueError(f"Unsupported job action: {action}")


def tool_grok_media(args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "list").strip().lower()
    if action == "backends":
        return {
            **aios_grok_media.get_backends_status(),
            "workflows": list(aios_grok_media.load_workflows_registry().keys()),
        }
    if action == "list":
        jid = str(args["job_id"]).strip() if args.get("job_id") else None
        gl = str(args["gloves"]).strip() if args.get("gloves") else None
        return {"ok": True, "jobs": aios_grok_media.list_media_jobs(job_id=jid, gloves=gl)}
    if action == "status":
        mid = str(args.get("media_job_id") or "").strip()
        if not mid:
            raise ValueError("media_job_id is required")
        return aios_grok_media.get_media_job(mid)
    if action == "cancel":
        mid = str(args.get("media_job_id") or "").strip()
        if not mid:
            raise ValueError("media_job_id is required")
        return aios_grok_media.cancel_media_job(mid)
    if action == "generate":
        jid = str(args.get("job_id") or "ad-hoc").strip() or "ad-hoc"
        refs = list(args.get("refs") or []) if isinstance(args.get("refs"), list) else []
        if bool(args.get("use_self_ref", False)):
            av = aios_grok_archive.get_avatar_info()
            if av.get("has_avatar") and av.get("path") and av["path"] not in refs:
                refs.insert(0, av["path"])
        req_kind = str(args.get("kind") or "image")
        req_wf = args.get("workflow") or None
        if not req_wf and refs:
            req_wf = "venice_i2v" if req_kind == "video" else "venice_qwen_edit"
        return aios_grok_media.enqueue_media_job(
            prompt=str(args.get("prompt") or ""),
            kind=req_kind,
            backend=str(args.get("backend") or "auto"),
            workflow_id=req_wf,
            job_id=jid,
            gloves="on",
            negative=str(args.get("negative") or ""),
            width=args.get("width"),
            height=args.get("height"),
            steps=args.get("steps"),
            seed=args.get("seed"),
            frames=args.get("frames"),
            fps=args.get("fps"),
            refs=refs,
            sync=bool(args.get("sync", False)),
            on_complete=(lambda mj: aios_grok_archive.append_media_scratchpad(jid, mj)) if jid != "ad-hoc" else None,
        )
    raise ValueError(f"Unsupported media action: {action}")


def tool_grok_avatar(args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "show").strip().lower()
    if action == "show":
        return aios_grok_archive.get_avatar_info()
    if action == "clear":
        return aios_grok_archive.clear_avatar()
    if action == "set":
        p = str(args.get("path") or "").strip()
        if not p:
            raise ValueError("path is required for set")
        bio = str(args["visual_bio"]).strip() if args.get("visual_bio") is not None else None
        return aios_grok_archive.save_avatar_from_path(Path(p), visual_bio=bio)
    raise ValueError("action must be 'show', 'set', or 'clear'")


def tool_grok_stones(args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "list").strip().lower()
    if action == "list":
        return {"ok": True, "stones_dir": str(aios_grok_archive.DEFAULT_PERSONA_DIR / "stones"), "stones": aios_grok_archive.list_stones()}
    name = str(args.get("name") or "").strip()
    if action == "read":
        if not name:
            raise ValueError("name is required for read")
        return aios_grok_archive.read_stone(name)
    if action == "write":
        if not name:
            raise ValueError("name is required for write")
        content = str(args.get("content") or "")
        append = bool(args.get("append", False))
        return aios_grok_archive.write_stone(name=name, content=content, append=append)
    raise ValueError("action must be 'list', 'read', or 'write'")


def tool_venice_image_generate(args: dict[str, Any]) -> dict[str, Any]:
    """Direct Venice NSFW image generation tool (always safe_mode=False, auto-fallback to uncensored)."""
    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("prompt is required")
    model = str(args.get("model") or "grok-imagine-image-2-0").strip()
    refs = list(args.get("refs") or []) if isinstance(args.get("refs"), list) else []
    if bool(args.get("use_self_ref", False)):
        av = aios_grok_archive.get_avatar_info()
        if av.get("has_avatar") and av.get("path") and av["path"] not in refs:
            refs.insert(0, av["path"])
    model_to_wf = {
        "grok-imagine-image-2-0": "venice_grok_imagine",
        "grok-imagine-image": "venice_grok_imagine",
        "lustify-v8": "venice_lustify",
        "lustify-sdxl": "venice_lustify_sdxl",
        "venice-sd35": "venice_sd35",
        "flux-2-pro": "venice_flux2",
        "seedream-v5-5": "venice_seedream",
        "qwen-edit-uncensored": "venice_qwen_edit",
        "qwen-image-3-pro-edit": "venice_qwen3_edit",
        "seedream-v5-5-edit": "venice_seedream_edit",
    }
    wf = "venice_qwen_edit" if refs and model not in ("qwen-edit-uncensored", "qwen-image-3-pro-edit", "seedream-v5-5-edit") else model_to_wf.get(model, "venice_lustify")
    jid = str(args.get("job_id") or "grok-venice-rolling").strip() or "grok-venice-rolling"
    return aios_grok_media.enqueue_media_job(
        prompt=prompt,
        kind="image",
        backend="venice",
        workflow_id=wf,
        job_id=jid,
        gloves="on",
        aspect_ratio=str(args.get("aspect_ratio") or "1:1"),
        resolution=str(args.get("resolution") or "1K"),
        img_format=str(args.get("format") or "webp"),
        seed=args.get("seed"),
        refs=refs,
        sync=bool(args.get("sync", True)),
    )


def _bulletin_http(method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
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
    req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def tool_bulletin_list(args: dict[str, Any]) -> dict[str, Any]:
    qs: dict[str, str] = {}
    for k in ("status", "mode", "category", "q"):
        val = str(args.get(k) or "").strip()
        if val:
            qs[k] = val
    if args.get("limit"):
        qs["limit"] = str(int(args["limit"]))
    suffix = ("?" + urllib.parse.urlencode(qs)) if qs else ""
    return _bulletin_http("GET", f"/api/board/items{suffix}")


def tool_bulletin_post(args: dict[str, Any]) -> dict[str, Any]:
    mode = str(args.get("mode") or "review").strip().lower()
    payload: dict[str, Any] = {
        "title": str(args.get("title") or "").strip(),
        "body": str(args.get("body") or "").strip(),
        "category": str(args.get("category") or "idea").strip(),
        "mode": mode,
        "auto_execute": bool(args.get("auto_execute")) or mode == "auto_exec",
        "priority": str(args.get("priority") or "normal").strip(),
        "integrate_if_fit": bool(args.get("integrate_if_fit", True)),
        "source_surface": "mcp",
    }
    if args.get("workspace"):
        payload["workspace"] = str(args["workspace"]).strip()
    return _bulletin_http("POST", "/api/board/items", payload)


def tool_bulletin_update(args: dict[str, Any]) -> dict[str, Any]:
    item_id = urllib.parse.quote(str(args.get("item_id") or "").strip())
    if not item_id:
        raise ValueError("item_id is required")
    action = str(args.get("action") or "").strip().lower()
    if action:
        payload: dict[str, Any] = {"action": action}
        if args.get("summary"):
            payload["summary"] = str(args["summary"])
        if args.get("conv_id"):
            payload["conv_id"] = str(args["conv_id"])
        return _bulletin_http("POST", f"/api/board/items/{item_id}/action", payload)
    if args.get("comment"):
        res = _bulletin_http(
            "POST",
            f"/api/board/items/{item_id}/comments",
            {
                "author": str(args.get("author") or "ai"),
                "kind": str(args.get("kind") or "note"),
                "content": str(args["comment"]),
            },
        )
        if not args.get("status"):
            return res
    patch: dict[str, Any] = {}
    for k in ("status", "mode", "priority", "result_summary", "fit_score", "fit_note"):
        if k in args and args[k] is not None:
            patch[k] = args[k]
    if patch:
        return _bulletin_http("PATCH", f"/api/board/items/{item_id}", patch)
    return _bulletin_http("GET", f"/api/board/items/{item_id}")


def tool_wireless_midi(args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "status").strip().lower()
    if action == "status":
        q = "?discover=1" if args.get("discover") else ""
        return _http_json("GET", f"{COCKPIT_API}/api/midi/wireless/status{q}", timeout=10)
    if action == "discover":
        return _http_json("GET", f"{COCKPIT_API}/api/midi/wireless/discover", timeout=10)
    if action in ("start", "stop", "test", "panic"):
        return _http_json("POST", f"{COCKPIT_API}/api/midi/wireless/{action}", {}, timeout=10)
    if action == "connect":
        return _http_json(
            "POST",
            f"{COCKPIT_API}/api/midi/wireless/connect",
            {
                "kind": str(args.get("kind") or "rtp"),
                "host": str(args.get("host") or ""),
                "port": int(args.get("port") or (5006 if args.get("kind") == "udp" else 5004)),
                "name": str(args.get("name") or ""),
                "save": bool(args.get("save", False)),
            },
            timeout=10,
        )
    if action == "disconnect":
        return _http_json(
            "POST",
            f"{COCKPIT_API}/api/midi/wireless/disconnect",
            {"peer_id": str(args.get("peer_id") or "")},
            timeout=10,
        )
    raise ValueError(f"Unknown wireless_midi action: {action}")


def tool_home_orchestrator(args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "status").strip().lower()
    if action == "status":
        q = f"?force={1 if args.get('force') else 0}&eureka={1 if args.get('eureka') else 0}"
        return _http_json("GET", f"{COCKPIT_API}/api/home/status{q}", timeout=15)
    if action == "discover":
        q = f"?eureka={1 if args.get('eureka') else 0}"
        return _http_json("GET", f"{COCKPIT_API}/api/home/discover{q}", timeout=15)
    if action == "cast_status":
        return _http_json("POST", f"{COCKPIT_API}/api/home/cast/status", {"target": str(args.get("target") or "")}, timeout=12)
    if action == "cast_volume":
        payload: dict[str, Any] = {"target": str(args.get("target") or "")}
        if args.get("level") is not None:
            payload["level"] = args["level"]
        if args.get("muted") is not None:
            payload["muted"] = bool(args["muted"])
        return _http_json("POST", f"{COCKPIT_API}/api/home/cast/volume", payload, timeout=12)
    if action == "cast_stop":
        return _http_json("POST", f"{COCKPIT_API}/api/home/cast/stop", {"target": str(args.get("target") or "")}, timeout=12)
    if action == "cast_speak":
        return _http_json(
            "POST",
            f"{COCKPIT_API}/api/home/cast/speak",
            {
                "target": str(args.get("target") or ""),
                "text": str(args.get("text") or ""),
                "voice": str(args.get("voice") or ""),
            },
            timeout=30,
        )
    if action == "matter_decode":
        return _http_json("POST", f"{COCKPIT_API}/api/home/matter/decode", {"code": str(args.get("code") or "")}, timeout=10)
    if action == "matter_command":
        return _http_json(
            "POST",
            f"{COCKPIT_API}/api/home/matter/command",
            {
                "node_id": str(args.get("node_id") or ""),
                "cluster": str(args.get("cluster") or "onoff"),
                "command": str(args.get("command") or "toggle"),
                "args": args.get("args") if isinstance(args.get("args"), dict) else {},
            },
            timeout=15,
        )
    if action == "list_scenes":
        return _http_json("GET", f"{COCKPIT_API}/api/home/scenes", timeout=10)
    if action == "run_scene":
        return _http_json(
            "POST",
            f"{COCKPIT_API}/api/home/scenes/run",
            {"id": str(args.get("scene_id") or ""), "overrides": args.get("overrides") or {}},
            timeout=30,
        )
    if action == "nl":
        return _http_json(
            "POST",
            f"{COCKPIT_API}/api/home/nl",
            {"prompt": str(args.get("prompt") or ""), "execute": bool(args.get("execute", False))},
            timeout=60,
        )
    raise ValueError(f"Unknown home_orchestrator action: {action}")


def _backchannel_token() -> str:
    tok = os.environ.get("AIOS_SERVICE_TOKEN", "").strip()
    if tok:
        return tok
    sec = Path.home() / ".config" / "aios" / "secrets.env"
    if sec.is_file():
        for line in sec.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("AIOS_SERVICE_TOKEN="):
                return line.split("=", 1)[1].strip().strip("'\"")
    return ""


def _backchannel_call(method: str, path: str, payload: dict[str, Any] | None = None, timeout: float = 30.0) -> dict[str, Any]:
    base = os.environ.get("AIOS_OPS_AGENT_URL", "http://127.0.0.1:8119").rstrip("/")
    headers: dict[str, str] = {"Accept": "application/json"}
    tok = _backchannel_token()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return json.loads(raw)
        except Exception:
            return {"ok": False, "error": raw or f"HTTP {exc.code}"}
    except Exception as exc:
        return {"ok": False, "error": f"OS backchannel unreachable: {exc}"}


def tool_backchannel_state(_args: dict[str, Any]) -> dict[str, Any]:
    return _backchannel_call("GET", "/backchannel/state", timeout=25.0)


def tool_backchannel_snapshot(args: dict[str, Any]) -> dict[str, Any]:
    return _backchannel_call(
        "POST",
        "/backchannel/snapshot",
        {"reason": str(args.get("reason") or "mcp snapshot"), "caller": str(args.get("caller") or "antigravity-mcp")},
        timeout=25.0,
    )


def tool_backchannel_exec(args: dict[str, Any]) -> dict[str, Any]:
    cmd_args = args.get("args")
    if not isinstance(cmd_args, list) or not cmd_args:
        return {"ok": False, "error": "args must be a non-empty list of aios-ctl v5 arguments"}
    return _backchannel_call(
        "POST",
        "/backchannel/exec",
        {
            "args": [str(x) for x in cmd_args],
            "reason": str(args.get("reason") or ""),
            "caller": str(args.get("caller") or "antigravity-mcp"),
            "dry_run": bool(args.get("dry_run", False)),
            "timeout": float(args.get("timeout") or 180.0),
        },
        timeout=float(args.get("timeout") or 180.0) + 10.0,
    )


def tool_backchannel_history(args: dict[str, Any]) -> dict[str, Any]:
    lim = max(1, min(100, int(args.get("limit") or 20)))
    return _backchannel_call("GET", f"/backchannel/history?limit={lim}", timeout=15.0)


def tool_cloud_status(args: dict[str, Any]) -> dict[str, Any]:
    return aios_mcp_lib.cloud_status(probe=bool(args.get("probe", False)))


def tool_cloud_search(args: dict[str, Any]) -> dict[str, Any]:
    return aios_mcp_lib.cloud_search(
        query=str(args.get("query") or ""),
        provider=str(args.get("provider") or "all"),
        kind=str(args.get("kind") or "all"),
        limit=int(args.get("limit") or 40),
    )


def tool_cloud_list(args: dict[str, Any]) -> dict[str, Any]:
    return aios_mcp_lib.cloud_list(
        provider=str(args.get("provider") or "gdrive"),
        folder_id=str(args.get("folder_id") or ""),
        query=str(args.get("query") or ""),
        limit=int(args.get("limit") or 80),
    )


def tool_cloud_photos(args: dict[str, Any]) -> dict[str, Any]:
    return aios_mcp_lib.cloud_photos(
        provider=str(args.get("provider") or "all"),
        album=str(args.get("album") or ""),
        query=str(args.get("query") or ""),
        dedupe=bool(args.get("dedupe", True)),
        live_fetch=bool(args.get("live_fetch", False)),
        limit=int(args.get("limit") or 60),
    )


def tool_cloud_read_text(args: dict[str, Any]) -> dict[str, Any]:
    return aios_mcp_lib.cloud_read_text(
        provider=str(args.get("provider") or "gdrive"),
        item_id=str(args.get("item_id") or ""),
        max_chars=int(args.get("max_chars") or 24000),
    )


def tool_cloud_pull(args: dict[str, Any]) -> dict[str, Any]:
    return aios_mcp_lib.cloud_pull(
        provider=str(args.get("provider") or "gdrive"),
        item_id=str(args.get("item_id") or ""),
        media_url=str(args.get("media_url") or ""),
        filename=str(args.get("filename") or ""),
    )


def tool_cloud_send_to_studio(args: dict[str, Any]) -> dict[str, Any]:
    return aios_mcp_lib.cloud_send_to_studio(
        provider=str(args.get("provider") or "gphotos"),
        item_id=str(args.get("item_id") or ""),
        media_url=str(args.get("media_url") or ""),
        filename=str(args.get("filename") or ""),
    )


def tool_cloud_vision_describe(args: dict[str, Any]) -> dict[str, Any]:
    return aios_mcp_lib.cloud_vision_describe(
        provider=str(args.get("provider") or "gphotos"),
        item_id=str(args.get("item_id") or ""),
        media_url=str(args.get("media_url") or ""),
        filename=str(args.get("filename") or ""),
        engine=str(args.get("engine") or "venice"),
        preset=str(args.get("preset") or "describe"),
    )


def tool_cloud_cross_copy(args: dict[str, Any]) -> dict[str, Any]:
    return aios_mcp_lib.cloud_cross_copy(
        source_provider=str(args.get("source_provider") or ""),
        source_id=str(args.get("source_id") or ""),
        target_provider=str(args.get("target_provider") or "local"),
        target_folder=str(args.get("target_folder") or ""),
        filename=str(args.get("filename") or ""),
        sync=bool(args.get("sync", False)),
    )




# ==================== UNIFIED STASH & OVERHAUL MCP MODULES ====================

def _load_cloud_module(subdir: str, mod_name: str):
    import importlib.util
    p = Path("/srv/aicockpit/repo/services/cloud_stack") / subdir / f"{mod_name}.py"
    spec = importlib.util.spec_from_file_location(mod_name, str(p))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load {p}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def tool_stash_health(_args: dict[str, Any]) -> dict[str, Any]:
    return _load_cloud_module("stash-mcp", "stash_mcp_lib").stash_health()


def tool_stash_stats(_args: dict[str, Any]) -> dict[str, Any]:
    return _load_cloud_module("stash-mcp", "stash_mcp_lib").stash_stats()


def tool_stash_find_scenes(args: dict[str, Any]) -> dict[str, Any]:
    return _load_cloud_module("stash-mcp", "stash_mcp_lib").stash_find_scenes(
        query=str(args.get("query") or ""),
        tags=args.get("tags") if isinstance(args.get("tags"), list) else None,
        per_page=int(args.get("per_page") or 10),
        page=int(args.get("page") or 1),
    )


def tool_stash_taste_rank(args: dict[str, Any]) -> dict[str, Any]:
    return _load_cloud_module("stash-mcp", "stash_mcp_lib").stash_taste_rank(
        limit=int(args.get("limit") or 12)
    )


def tool_overhaul_mind_boot(args: dict[str, Any]) -> dict[str, Any]:
    return _load_cloud_module("ai-overhaul", "overhaul_mcp_lib").mind_boot(
        oneline=bool(args.get("oneline", True))
    )


def tool_overhaul_stack_status(_args: dict[str, Any]) -> dict[str, Any]:
    st = _load_cloud_module("ai-overhaul", "overhaul_mcp_lib").cloud_stack_status()
    st["unified_mcp"] = "http://127.0.0.1:8109/mcp"
    st["service_user"] = "aicockpit"
    st["root"] = "/srv/aicockpit"
    return st


def tool_overhaul_aios_health(_args: dict[str, Any]) -> dict[str, Any]:
    return _load_cloud_module("ai-overhaul", "overhaul_mcp_lib").aios_mcp_health()


def tool_overhaul_console_health(_args: dict[str, Any]) -> dict[str, Any]:
    return _load_cloud_module("ai-overhaul", "overhaul_mcp_lib").console_health()


TOOLS: list[dict[str, Any]] = [
    {
        "name": "aios_session_boot",
        "description": "Unified AI_OS session cold-start packet: Mack/persona contract, active goals/decisions/runbooks, masked privilege status, and trimmed live telemetry.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "no_telemetry": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_os_health",
        "description": "Get live AI_OS workstation health: 9-service watchdog status, disk usage, KVM VMs, Browser VM status, router providers, RAG stats, and latest briefing.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "aios_memory_query",
        "description": "Search persistent AI_OS memory (decisions, lessons, runbooks, goals, changes, preferences).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ["all", "decisions", "lessons", "runbooks", "goals", "changes", "preferences"],
                    "default": "all",
                },
                "query": {"type": "string", "description": "Optional substring filter"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 15},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_memory_remember",
        "description": "Persist a new decision, lesson, change, runbook, goal, or preference into aios_memory.db.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["preference", "decision", "lesson", "change", "goal", "runbook"]},
                "title": {"type": "string"},
                "body": {"type": "string"},
                "domain": {"type": "string"},
                "extra": {"type": "string"},
                "status": {"type": "string"},
            },
            "required": ["kind", "title", "body"],
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_rag_search",
        "description": "Semantic + keyword search over the private local AI_OS DuckDB RAG knowledge base (code, memory, and researched web dossiers).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "top": {"type": "integer", "minimum": 1, "maximum": 15, "default": 5},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_rag_ask",
        "description": "Ask a grounded question answered strictly from the local AI_OS DuckDB RAG index via aios-router.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "route": {"type": "string", "enum": ["local", "auto", "grok-fast", "venice"], "default": "grok-fast"},
                "top": {"type": "integer", "minimum": 1, "maximum": 12, "default": 5},
            },
            "required": ["question"],
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_browser_fetch",
        "description": "Fetch and extract readable text/links from a live web page using the isolated aios-browser KVM VM (Chromium + Playwright). Pauses cleanly with a noVNC link if a login/CAPTCHA gate is detected.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "wait_ms": {"type": "integer", "minimum": 0, "maximum": 8000, "default": 800},
                "max_chars": {"type": "integer", "minimum": 500, "maximum": 30000, "default": 10000},
            },
            "required": ["url"],
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_browser_state",
        "description": "Inspect the currently open browser tab in the isolated aios-browser KVM VM (e.g. after a user completes login or verification in noVNC).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_chars": {"type": "integer", "minimum": 500, "maximum": 30000, "default": 10000},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_research_ingest",
        "description": "Fetch 1..5 URLs (or capture the currently open noVNC tab) in the isolated Browser VM, synthesize a Markdown dossier via aios-router, and incrementally index it into local DuckDB RAG.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "urls": {"type": "array", "items": {"type": "string"}, "maxItems": 5},
                "capture_current": {"type": "boolean", "default": False},
                "topic": {"type": "string"},
                "route": {"type": "string", "enum": ["local", "auto", "grok-fast", "venice"], "default": "grok-fast"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_briefing_latest",
        "description": "Return the latest automated Daily Intelligence Briefing (Arch/CachyOS, NixOS, DuckDB, llama.cpp), or pass refresh=true to generate a fresh briefing immediately.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "refresh": {"type": "boolean", "default": False},
                "route": {"type": "string", "enum": ["grok-fast", "local", "auto", "venice"], "default": "grok-fast"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_mesh_compute",
        "description": "Inspect the 3-OS throughput-calibrated compute mesh (cachyos-hub, aios-nix, macbookpro) or dispatch a calibrated distributed Monte Carlo cluster benchmark.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["status", "cluster_bench"], "default": "status"},
                "total_samples": {"type": "integer", "minimum": 10000000, "maximum": 500000000, "default": 100000000},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_grok_history_search",
        "description": "Hybrid FTS5 + private semantic search over your imported personal Grok archive (315+ threads, 17,214+ turns) and locally continued personal chats.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "top": {"type": "integer", "minimum": 1, "maximum": 25, "default": 8},
                "project": {"type": "string", "description": "Optional Grok project/workspace name filter"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_grok_thread_read",
        "description": "Read messages from a specific stored personal Grok conversation by conv_id (defaults to canonical active branch).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conv_id": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
                "all_branches": {"type": "boolean", "default": False},
            },
            "required": ["conv_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_grok_personal_chat",
        "description": "Stateful model-agnostic chat with your reconstructed personal Grok mind (persona.md + memories.md + verbatim voice anchors + hybrid history recall) routed to ANY aios-router LLM motor (auto, local, venice, grok, grok-fast, deep, gemini, etc.).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "message": {"type": "string"},
                "conv_id": {"type": "string", "description": "Optional conversation ID for multi-turn continuity"},
                "job_id": {"type": "string", "description": "Optional Personal Mind Job Packet ID for scoped retrieval & scratchpad"},
                "full_archive": {"type": "boolean", "default": True},
                "route": {"type": "string", "default": "auto", "description": "aios-router route (auto, local, venice, grok, grok-fast, deep, gemini, cloud-first)"},
                "project": {"type": "string", "description": "Optional project/workspace context"},
                "top_k": {"type": "integer", "minimum": 0, "maximum": 15, "default": 6},
                "max_tokens": {"type": "integer", "minimum": 64, "maximum": 4096, "default": 1024},
                "save": {"type": "boolean", "default": True},
            },
            "required": ["message"],
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_grok_stones",
        "description": "List, read, or write/append private local Stones (.md) recordings under /mnt/nvme-fast/scratch/grok_persona/stones/ (0600, ready for rclone sync).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "read", "write"], "default": "list"},
                "name": {"type": "string", "description": "Stone filename (e.g., stone-2026-11-25.md)"},
                "content": {"type": "string", "description": "Markdown content for write action"},
                "append": {"type": "boolean", "default": False, "description": "Append to existing stone instead of overwriting"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_grok_jobs",
        "description": "Manage Personal Mind Job Packets, working-memory scratchpads, and iron proposals (never auto-applies).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "new", "show", "set", "close", "scratch_get", "scratch_set", "propose"], "default": "list"},
                "job_id": {"type": "string"},
                "title": {"type": "string"},
                "goal": {"type": "string"},
                "success_test": {"type": "string"},
                "kind": {"type": "string", "enum": ["chat", "code", "media", "mixed"]},
                "project": {"type": "string"},
                "motor": {"type": "string"},
                "media_backend": {"type": "string"},
                "gloves": {"type": "string", "enum": ["on", "off"]},
                "authority": {"type": "string", "enum": ["talk", "media_run", "propose_commands", "propose_diffs"]},
                "status": {"type": "string"},
                "updates": {"type": "object"},
                "content": {"type": "string"},
                "append": {"type": "boolean"},
                "proposal_kind": {"type": "string", "enum": ["diff", "command", "service_restart"]},
                "summary": {"type": "string"},
                "command": {"type": "string"},
                "diff": {"type": "string"},
                "service": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_grok_media",
        "description": "Personal Mind Media Shop router (Venice image/video + allowlisted comfy-cli + diffus.me). Returns artifact paths & thumbs, never giant base64.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["generate", "status", "list", "cancel", "backends"], "default": "list"},
                "media_job_id": {"type": "string"},
                "job_id": {"type": "string"},
                "prompt": {"type": "string"},
                "negative": {"type": "string"},
                "kind": {"type": "string", "enum": ["image", "video"], "default": "image"},
                "backend": {"type": "string", "default": "auto"},
                "workflow": {"type": "string"},
                "gloves": {"type": "string", "enum": ["on", "off"], "default": "on"},
                "width": {"type": "integer"},
                "height": {"type": "integer"},
                "steps": {"type": "integer"},
                "seed": {"type": "integer"},
                "frames": {"type": "integer"},
                "fps": {"type": "integer"},
                "refs": {"type": "array", "items": {"type": "string"}},
                "use_self_ref": {"type": "boolean", "default": False, "description": "Auto-attach persona self-portrait as reference image"},
                "sync": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_grok_avatar",
        "description": "Inspect, set, or clear the persona's self-portrait reference image and visual bio used across all LLM motors and image/video renders.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["show", "set", "clear"], "default": "show"},
                "path": {"type": "string", "description": "Absolute local image path for set action"},
                "visual_bio": {"type": "string", "description": "Textual appearance description for text-only LLM motors"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "venice_image_generate",
        "description": "Direct Venice NSFW image generation tool (safe_mode=false always; supports grok-imagine-image-2-0, lustify-v8, qwen-edit-uncensored with automatic uncensored fallback and optional self-portrait reference).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string"},
                "model": {"type": "string", "default": "grok-imagine-image-2-0"},
                "aspect_ratio": {"type": "string", "default": "1:1"},
                "resolution": {"type": "string", "default": "1K"},
                "format": {"type": "string", "enum": ["webp", "png", "jpeg"], "default": "webp"},
                "seed": {"type": "integer"},
                "use_self_ref": {"type": "boolean", "default": False},
                "refs": {"type": "array", "items": {"type": "string"}},
                "job_id": {"type": "string", "default": "grok-venice-rolling"},
                "sync": {"type": "boolean", "default": True},
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_bulletin_list",
        "description": "List AI Cockpit Bulletin Board (Thought Fairies) items and idle dispatcher status so running agents can asynchronously inspect ideas parked out-of-band.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "description": "Filter status: active, open, queued, running, brainstormed, completed, done, integrated, failed, dismissed"},
                "mode": {"type": "string", "enum": ["review", "brainstorm", "auto_exec"]},
                "category": {"type": "string"},
                "q": {"type": "string", "description": "Search substring"},
                "limit": {"type": "integer", "default": 50},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_bulletin_post",
        "description": "Post a new Thought Fairy idea or follow-up item onto the AI Cockpit Bulletin Board.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "body": {"type": "string"},
                "category": {"type": "string", "default": "idea"},
                "mode": {"type": "string", "enum": ["review", "brainstorm", "auto_exec"], "default": "review"},
                "auto_execute": {"type": "boolean", "default": False},
                "priority": {"type": "string", "enum": ["high", "normal", "low"], "default": "normal"},
                "workspace": {"type": "string"},
                "integrate_if_fit": {"type": "boolean", "default": True},
            },
            "required": ["title"],
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_bulletin_update",
        "description": "Add a review/triage comment to a Thought Fairy, mark it integrated into current work, queue it for brainstorm/auto-execute, or update status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "string"},
                "action": {"type": "string", "description": "Optional action: mark_integrated, queue_exec, queue_brainstorm, run_now, cancel, reopen, dismiss"},
                "summary": {"type": "string"},
                "conv_id": {"type": "string"},
                "comment": {"type": "string"},
                "author": {"type": "string", "enum": ["ai", "user", "system"], "default": "ai"},
                "kind": {"type": "string", "enum": ["note", "triage", "brainstorm", "execution", "integration"], "default": "note"},
                "status": {"type": "string"},
                "mode": {"type": "string"},
                "priority": {"type": "string"},
                "result_summary": {"type": "string"},
                "fit_score": {"type": "string"},
                "fit_note": {"type": "string"},
            },
            "required": ["item_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_wireless_midi",
        "description": "Control AI_OS Wireless MIDI Bridge (RFC 6295 RTP-MIDI/AppleMIDI UDP :5004/:5005 + Raw UDP :5006 for Pico 2 W / ESP32 + mDNS peer discovery).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["status", "discover", "start", "stop", "connect", "disconnect", "test", "panic"],
                    "default": "status",
                },
                "discover": {"type": "boolean", "default": False},
                "kind": {"type": "string", "enum": ["rtp", "udp"], "default": "rtp"},
                "host": {"type": "string", "description": "Remote host or IP to connect/invite"},
                "port": {"type": "integer", "description": "UDP port (5004 for RTP-MIDI, 5006 for Raw UDP)"},
                "name": {"type": "string"},
                "save": {"type": "boolean", "default": False},
                "peer_id": {"type": "string", "description": "SSRC hex or ip:port for disconnect"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_home_orchestrator",
        "description": "Google Home Matter Interface & Smart Home Orchestrator: discover LAN Nest/Cast devices, speaker groups, Matter nodes & Thread Border Routers; control local Cast v2 volume/stop/Kokoro TTS intercom; decode Matter pairing codes; run scenes or natural-language orchestration.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "status",
                        "discover",
                        "cast_status",
                        "cast_volume",
                        "cast_stop",
                        "cast_speak",
                        "matter_decode",
                        "matter_command",
                        "list_scenes",
                        "run_scene",
                        "nl",
                    ],
                    "default": "status",
                },
                "force": {"type": "boolean", "default": False},
                "eureka": {"type": "boolean", "default": False},
                "target": {"type": "string", "description": "Google Home device/group name (e.g. 'Office Display', 'East Side') or IP[:port]"},
                "level": {"type": "number", "description": "Volume 0..100 or 0.0..1.0"},
                "muted": {"type": "boolean"},
                "text": {"type": "string", "description": "Text to speak via local Kokoro TTS"},
                "voice": {"type": "string"},
                "code": {"type": "string", "description": "Matter QR ('MT:...') or 11/21-digit manual code"},
                "node_id": {"type": "string"},
                "cluster": {"type": "string"},
                "command": {"type": "string"},
                "args": {"type": "object"},
                "scene_id": {"type": "string"},
                "overrides": {"type": "object"},
                "prompt": {"type": "string", "description": "Natural language command for orchestrator"},
                "execute": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_backchannel_state",
        "description": "Antigravity OS Backchannel: inspect live OS configuration fingerprint (kernel, packages, systemd units, /etc configs, sysctls, UFW, Snapper) and real-time config drift against the latest recorded baseline.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "aios_backchannel_snapshot",
        "description": "Antigravity OS Backchannel: capture and persist a new OS configuration baseline snapshot and return the exact diff since the previous baseline.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "reason": {"type": "string", "description": "Why this baseline snapshot is being captured"},
                "caller": {"type": "string", "default": "antigravity-mcp"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_backchannel_exec",
        "description": "Antigravity OS Backchannel: execute an audited transactional OS update or config change via `aios-ctl v5` (pkg-install, pkg-remove, pkg-upgrade, unit-install, unit-remove, daemon, ufw-lan, sysctl-tune, mdns-ad, ssh, scx, usb, flash, tool, udev-install, btrfs-maint, snapshot, rollback, refresh, backup, doctor, audit) with automatic before/after config diffing, Snapper pre/post capture, and ledger recording.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "args": {"type": "array", "items": {"type": "string"}, "description": "Arguments passed to aios-ctl (e.g. ['doctor'], ['pkg-upgrade'], ['sysctl-tune', 'vm.swappiness', '10'])"},
                "reason": {"type": "string", "description": "Audit reason recorded in backchannel ledger, aios_memory.db, and changes.log"},
                "caller": {"type": "string", "default": "antigravity-mcp"},
                "dry_run": {"type": "boolean", "default": False, "description": "Preview validated command without executing"},
                "timeout": {"type": "number", "default": 180},
            },
            "required": ["args"],
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_backchannel_history",
        "description": "Antigravity OS Backchannel: list recorded OS updates, config diffs, Snapper pre/post IDs, rollback commands, and config baseline snapshots.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_cloud_status",
        "description": "Unified Cloud Vault status across Google Drive, Google Photos, iCloud Drive, iCloud Photos, rclone mounts, macOS peer Rail B, FTS5 index counts, storage gauges, and iCloud 2FA TTL alerts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "probe": {"type": "boolean", "default": False, "description": "Actively probe upstream APIs and macOS peer"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_cloud_search",
        "description": "Sub-50ms FTS5 search across Google Drive, Google Photos, iCloud Drive, iCloud Photos, and /mnt/CLOUD (filenames, paths, albums, Vision AI captions, and extracted document text).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords"},
                "provider": {"type": "string", "default": "all", "description": "all | gdrive | gphotos | photos_picker | drive_media | icloud_drive | icloud_photos | local"},
                "kind": {"type": "string", "default": "all", "description": "all | folder | doc | image | video | live_photo"},
                "limit": {"type": "integer", "default": 40, "minimum": 1, "maximum": 200},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_cloud_list",
        "description": "List files and folders in Google Drive, iCloud Drive, or local /mnt/CLOUD.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "provider": {"type": "string", "enum": ["gdrive", "icloud_drive", "local"], "default": "gdrive"},
                "folder_id": {"type": "string", "default": "", "description": "Folder ID (Google Drive) or relative path (iCloud Drive / local)"},
                "query": {"type": "string", "default": ""},
                "limit": {"type": "integer", "default": 80, "minimum": 1, "maximum": 300},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_cloud_photos",
        "description": "List unified deduplicated photo/video timeline across Google Photos, iCloud Photos, Google Drive Media, and /mnt/CLOUD.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "provider": {"type": "string", "default": "all", "description": "all | gphotos | icloud_photos | drive_media | local"},
                "album": {"type": "string", "default": ""},
                "query": {"type": "string", "default": ""},
                "dedupe": {"type": "boolean", "default": True, "description": "Collapse exact & dHash perceptual duplicates across clouds"},
                "live_fetch": {"type": "boolean", "default": False, "description": "Force live upstream provider fetch in addition to local index"},
                "limit": {"type": "integer", "default": 60, "minimum": 1, "maximum": 200},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_cloud_read_text",
        "description": "Read and extract plain text, Markdown, JSON, CSV, or PDF text from a Google Drive, iCloud Drive, or /mnt/CLOUD document (also indexes extracted snippet into cloud_index.db).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "provider": {"type": "string", "enum": ["gdrive", "icloud_drive", "local"]},
                "item_id": {"type": "string", "description": "File ID (Google Drive) or relative path (iCloud Drive / local)"},
                "max_chars": {"type": "integer", "default": 24000, "minimum": 256, "maximum": 60000},
            },
            "required": ["provider", "item_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_cloud_pull",
        "description": "Pull a Google Drive, Google Photos, iCloud Drive, or iCloud Photos item onto local /mnt/sas3008/CLOUD archive and return its local path + sha256/dHash.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "provider": {"type": "string", "description": "gdrive | gphotos | photos_picker | drive_media | icloud_drive | icloud_photos"},
                "item_id": {"type": "string", "default": ""},
                "media_url": {"type": "string", "default": ""},
                "filename": {"type": "string", "default": ""},
            },
            "required": ["provider"],
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_cloud_send_to_studio",
        "description": "Import a Google Drive, Google Photos, or iCloud image (auto-converting HEIC -> JPEG) directly into Companion Studio Reference Vault.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "provider": {"type": "string", "description": "gdrive | gphotos | photos_picker | drive_media | icloud_drive | icloud_photos | local"},
                "item_id": {"type": "string", "default": ""},
                "media_url": {"type": "string", "default": ""},
                "filename": {"type": "string", "default": ""},
            },
            "required": ["provider"],
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_cloud_vision_describe",
        "description": "Run AI_OS Vision (Venice or Grok) on a cloud photo (auto-converting HEIC -> JPEG) and persist the caption and tags into cloud_index.db FTS5.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "provider": {"type": "string"},
                "item_id": {"type": "string", "default": ""},
                "media_url": {"type": "string", "default": ""},
                "filename": {"type": "string", "default": ""},
                "engine": {"type": "string", "enum": ["venice", "grok", "grok-deep"], "default": "venice"},
                "preset": {"type": "string", "enum": ["describe", "tags", "stash_metadata", "visual_prompt", "quality"], "default": "describe"},
            },
            "required": ["provider"],
            "additionalProperties": False,
        },
    },
    {
        "name": "aios_cloud_cross_copy",
        "description": "Copy a file between Google Drive, iCloud Drive, and local /mnt/CLOUD via the tracked background transfer queue (respects per-provider read-only locks; no delete).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_provider": {"type": "string", "description": "gdrive | gphotos | photos_picker | drive_media | icloud_drive | icloud_photos | local"},
                "source_id": {"type": "string"},
                "target_provider": {"type": "string", "enum": ["gdrive", "icloud_drive", "local"]},
                "target_folder": {"type": "string", "default": ""},
                "filename": {"type": "string", "default": ""},
                "sync": {"type": "boolean", "default": False, "description": "Wait for completion instead of queuing asynchronously"},
            },
            "required": ["source_provider", "source_id", "target_provider"],
            "additionalProperties": False,
        },
    },
    {
        "name": "stash_health",
        "description": "Check Stash GraphQL API reachability and version.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "stash_stats",
        "description": "Return Stash library counts (scenes, studios, performers, tags).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "stash_find_scenes",
        "description": "Search Stash scenes by text query and optional tag names.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": ""},
                "tags": {"type": "array", "items": {"type": "string"}},
                "per_page": {"type": "integer", "default": 10},
                "page": {"type": "integer", "default": 1},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "stash_taste_rank",
        "description": "Return Stash scenes ranked against Eros taste profile tags (Hairy, Bear, Daddy Roleplay, Leather, Beard).",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "default": 12}},
            "additionalProperties": False,
        },
    },
    {
        "name": "overhaul_mind_boot",
        "description": "Mack mind boot one-liner + persona contract.",
        "inputSchema": {
            "type": "object",
            "properties": {"oneline": {"type": "boolean", "default": True}},
            "additionalProperties": False,
        },
    },
    {
        "name": "overhaul_stack_status",
        "description": "Consolidated /srv/aicockpit stack paths and sibling health endpoints.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "overhaul_aios_health",
        "description": "Unified AI_OS MCP :8109 health check.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "overhaul_console_health",
        "description": "Antigravity web console :8110 health check.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
]

TOOL_HANDLERS = {
    "aios_session_boot": tool_session_boot,
    "aios_os_health": tool_os_health,
    "aios_memory_query": tool_memory_query,
    "aios_memory_remember": tool_memory_remember,
    "aios_rag_search": tool_rag_search,
    "aios_rag_ask": tool_rag_ask,
    "aios_browser_fetch": tool_browser_fetch,
    "aios_browser_state": tool_browser_state,
    "aios_research_ingest": tool_research_ingest,
    "aios_briefing_latest": tool_briefing_latest,
    "aios_mesh_compute": tool_mesh_compute,
    "aios_grok_history_search": tool_grok_history_search,
    "aios_grok_thread_read": tool_grok_thread_read,
    "aios_grok_personal_chat": tool_grok_personal_chat,
    "aios_grok_stones": tool_grok_stones,
    "aios_grok_jobs": tool_grok_jobs,
    "aios_grok_media": tool_grok_media,
    "aios_grok_avatar": tool_grok_avatar,
    "venice_image_generate": tool_venice_image_generate,
    "aios_bulletin_list": tool_bulletin_list,
    "aios_bulletin_post": tool_bulletin_post,
    "aios_bulletin_update": tool_bulletin_update,
    "aios_wireless_midi": tool_wireless_midi,
    "aios_home_orchestrator": tool_home_orchestrator,
    "aios_backchannel_state": tool_backchannel_state,
    "aios_backchannel_snapshot": tool_backchannel_snapshot,
    "aios_backchannel_exec": tool_backchannel_exec,
    "aios_backchannel_history": tool_backchannel_history,
    "aios_cloud_status": tool_cloud_status,
    "aios_cloud_search": tool_cloud_search,
    "aios_cloud_list": tool_cloud_list,
    "aios_cloud_photos": tool_cloud_photos,
    "aios_cloud_read_text": tool_cloud_read_text,
    "aios_cloud_pull": tool_cloud_pull,
    "aios_cloud_send_to_studio": tool_cloud_send_to_studio,
    "aios_cloud_vision_describe": tool_cloud_vision_describe,
    "aios_cloud_cross_copy": tool_cloud_cross_copy,
    "stash_health": tool_stash_health,
    "stash_stats": tool_stash_stats,
    "stash_find_scenes": tool_stash_find_scenes,
    "stash_taste_rank": tool_stash_taste_rank,
    "overhaul_mind_boot": tool_overhaul_mind_boot,
    "overhaul_stack_status": tool_overhaul_stack_status,
    "overhaul_aios_health": tool_overhaul_aios_health,
    "overhaul_console_health": tool_overhaul_console_health,
}


# ==================== JSON-RPC 2.0 MCP CORE ====================


def handle_rpc(msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    # Notifications have no id and expect no JSON-RPC response
    if req_id is None:
        return None

    if method == "initialize":
        client_ver = str(params.get("protocolVersion") or "2025-03-26")
        negotiated = client_ver if client_ver in SUPPORTED_VERSIONS else "2025-03-26"
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "aios-mcp", "version": "2.0.0"},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        handler = TOOL_HANDLERS.get(name)
        if handler is None:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": f"Unknown tool: {name}"},
            }
        try:
            res = handler(arguments)
            text = json.dumps(res, indent=2, ensure_ascii=False)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": text}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)})}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def run_stdio() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        resp = handle_rpc(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


def run_http(host: str, port: int) -> int:
    class MCPHandler(http.server.BaseHTTPRequestHandler):
        def _send(self, code: int, obj: Any | None = None):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8") if obj is not None else b""
            self.send_response(code)
            if obj is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health":
                self._send(200, {"status": "ok", "service": "aios-mcp", "version": "2.0.0", "library": "aios_mcp_lib", "tools": [t["name"] for t in TOOLS]})
                return
            self._send(404, {"error": "not found"})

        def do_DELETE(self):
            if self.path == "/mcp":
                self._send(204)
                return
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/mcp":
                self._send(404, {"error": "not found"})
                return
            ln = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(min(ln, 4_000_000)).decode("utf-8", errors="replace")
            try:
                msg = json.loads(raw)
            except Exception as exc:
                self._send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})
                return
            if isinstance(msg, list):
                replies = [r for r in (handle_rpc(m) for m in msg if isinstance(m, dict)) if r is not None]
                self._send(200 if replies else 202, replies if replies else None)
                return
            resp = handle_rpc(msg)
            if resp is None:
                self._send(202)
            else:
                self._send(200, resp)

        def log_message(self, *args):
            pass

    print(f"[aios-mcp] Streamable HTTP MCP listening on http://{host}:{port}/mcp ({len(TOOLS)} tools)", file=sys.stderr, flush=True)
    http.server.ThreadingHTTPServer((host, port), MCPHandler).serve_forever()
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS Local MCP Tool Server (Stdio + Streamable HTTP)")
    p.add_argument("--http", action="store_true", help="Run Streamable HTTP server instead of stdio")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8109)
    args = p.parse_args()
    if args.http:
        return run_http(args.host, args.port)
    return run_stdio()


if __name__ == "__main__":
    sys.exit(main())
