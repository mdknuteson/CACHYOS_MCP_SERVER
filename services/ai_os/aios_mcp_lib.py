"""
aios_mcp_lib.py - In-process MCP tool implementations (Phase B).

No CLI subprocess glue for memory, RAG, lab, research, or briefing.
HTTP to local services (browser, bridge, router) remains intentional.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

AI_OS_DIR = Path("/home/mknuteson/AI_OS")
MEMORY_DB = AI_OS_DIR / "aios_memory.db"
WATCHDOG_STATE = Path("/mnt/nvme-fast/scratch/watchdog_state.json")
LATEST_BRIEFING = Path("/mnt/nvme-fast/scratch/latest_briefing.json")
CALIBRATION_FILE = Path("/mnt/nvme-fast/scratch/mesh_calibration.json")

_SECRET_HINT = re.compile(
    r"(?i)(\b(?:password|passwd|api[_-]?key|token|vault\.key|icloud_cookies|icloud_session)\b|LINUX_\w+_PASSWORD\s*=|ICLOUD_PASSWORD\s*=)"
)

import aios_lab  # noqa: E402
import aios_memory  # noqa: E402
import aios_rag  # noqa: E402
import aios_research  # noqa: E402
import aios_mind  # noqa: E402
import aios_briefing  # noqa: E402


def session_boot(*, no_telemetry: bool = False) -> dict[str, Any]:
    return aios_mind.build_enriched_packet(include_telemetry=not no_telemetry)


def memory_query(*, kind: str = "all", query: str = "", limit: int = 15) -> dict[str, Any]:
    if not MEMORY_DB.is_file():
        raise FileNotFoundError(f"Memory DB not found: {MEMORY_DB}")
    kind = kind.strip().lower()
    query = query.strip().lower()
    limit = min(max(limit, 1), 50)

    conn = sqlite3.connect(f"file:{MEMORY_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    out: dict[str, Any] = {}
    try:
        tables = {
            "decisions": "SELECT id, topic, decision, rationale, status, updated_at FROM decisions ORDER BY id DESC",
            "lessons": "SELECT id, domain, title, detail, confidence, verified_at FROM lessons ORDER BY id DESC",
            "runbooks": "SELECT name, purpose, command, requires_root FROM runbooks ORDER BY name ASC",
            "goals": "SELECT title, status, priority, notes, updated_at FROM goals ORDER BY priority ASC",
            "changes": "SELECT id, timestamp, area, summary, verification FROM change_log ORDER BY id DESC",
            "preferences": "SELECT key, value, updated_at FROM preferences ORDER BY key ASC",
        }
        selected = list(tables.keys()) if kind == "all" else ([kind] if kind in tables else [])
        if not selected:
            raise ValueError(f"Invalid kind '{kind}'. Use one of: all, {', '.join(tables)}")
        for tbl in selected:
            rows = [dict(r) for r in conn.execute(tables[tbl]).fetchall()]
            if query:
                rows = [r for r in rows if query in json.dumps(r).lower()]
            out[tbl] = rows[:limit]
    finally:
        conn.close()
    return {"kind": kind, "query": query, "results": out}


def memory_remember(
    *,
    kind: str,
    title: str,
    body: str,
    domain: str | None = None,
    extra: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    kind = kind.strip().lower()
    if kind not in ("preference", "decision", "lesson", "change", "goal", "runbook"):
        raise ValueError("kind must be one of: preference, decision, lesson, change, goal, runbook")
    title = title.strip()
    body = body.strip()
    if not title or not body:
        raise ValueError("title and body are required")
    blob = f"{title}\n{body}\n{extra or ''}"
    if _SECRET_HINT.search(blob):
        raise ValueError("Refusing to persist secret-like content (secret_hygiene)")

    conn = aios_memory.connect_rw()
    with conn:
        if kind == "preference":
            aios_memory.set_preference(conn, title, body, extra or "")
        elif kind == "decision":
            aios_memory.add_decision(conn, title, body, extra or "", status or "active")
        elif kind == "lesson":
            aios_memory.add_lesson(conn, domain or "general", title, body)
        elif kind == "change":
            aios_memory.add_change(conn, domain or "general", title, [], body, extra or "")
        elif kind == "goal":
            aios_memory.upsert_goal(conn, title, status or "active", 50, body)
        elif kind == "runbook":
            aios_memory.upsert_runbook(conn, title, extra or title, body, False)
        aios_memory.rebuild_fts(conn)
    conn.close()
    return {"ok": True, "kind": kind, "title": title}


def rag_search(*, query: str, top: int = 5) -> dict[str, Any]:
    if not query or len(query) > 400:
        raise ValueError("query must be 1..400 chars")
    top = min(max(top, 1), 15)
    return {"query": query, "hits": aios_rag.retrieve(query, top)}


def rag_ask(*, question: str, route: str = "grok-fast", top: int = 5) -> dict[str, Any]:
    if not question or len(question) > 600:
        raise ValueError("question must be 1..600 chars")
    if route not in ("local", "auto", "grok-fast", "venice"):
        route = "grok-fast"
    top = min(max(top, 1), 12)
    return aios_rag.ask_dict(question, route, top)


def rag_stats() -> dict[str, Any]:
    return aios_rag.stats_dict()


def lab_vm_list() -> list[dict[str, Any]]:
    return aios_lab.list_vms()


def research_ingest(
    *,
    urls: list[str],
    route: str = "grok-fast",
    topic: str = "",
    capture_current: bool = False,
) -> dict[str, Any]:
    if route not in ("local", "auto", "grok-fast", "venice"):
        route = "grok-fast"
    if capture_current:
        out = aios_research.capture_current_tab(route=route, topic=topic)
        if not out.get("ok"):
            raise RuntimeError(out.get("error") or out.get("status") or "capture failed")
        return out
    clean_urls = [u.strip() for u in urls if u.strip().startswith(("http://", "https://"))][:5]
    if not clean_urls:
        raise ValueError("Provide 1..5 http(s) URLs or set capture_current=true")
    out = aios_research.ingest_urls(clean_urls, route=route, topic=topic)
    if not out.get("ok"):
        raise RuntimeError(out.get("error") or out.get("status") or "ingest failed")
    return out


def briefing_latest(*, refresh: bool = False, route: str = "grok-fast") -> dict[str, Any]:
    if route not in ("grok-fast", "local", "auto", "venice"):
        route = "grok-fast"
    if refresh:
        out = aios_briefing.run_daily_briefing(route=route)
        if not out.get("ok"):
            raise RuntimeError(out.get("error") or "briefing run failed")
        return out
    return aios_briefing.latest_briefing_dict()


def read_json_file(path: Path) -> Any:
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return None


# ==================== CLOUD VAULT (GOOGLE DRIVE, PHOTOS & ICLOUD) ====================


def cloud_status(*, probe: bool = False) -> dict[str, Any]:
    import aios_cloud_hub

    return aios_cloud_hub.get_hub().status(probe=probe)


def cloud_search(*, query: str = "", provider: str = "all", kind: str = "all", limit: int = 40) -> dict[str, Any]:
    import aios_cloud_hub

    return aios_cloud_hub.get_hub().search(query=query, provider=provider, kind=kind, limit=limit)


def cloud_list(*, provider: str = "gdrive", folder_id: str = "", query: str = "", limit: int = 80) -> dict[str, Any]:
    import aios_cloud_hub

    return aios_cloud_hub.get_hub().list_files(provider=provider, folder_id=folder_id, query=query, limit=limit)


def cloud_photos(
    *,
    provider: str = "all",
    album: str = "",
    query: str = "",
    dedupe: bool = True,
    live_fetch: bool = False,
    limit: int = 60,
) -> dict[str, Any]:
    import aios_cloud_hub

    return aios_cloud_hub.get_hub().list_photos(
        provider=provider,
        album=album,
        query=query,
        dedupe=dedupe,
        live_fetch=live_fetch,
        limit=limit,
    )


def cloud_read_text(*, provider: str, item_id: str, max_chars: int = 24000) -> dict[str, Any]:
    import aios_cloud_hub

    return aios_cloud_hub.get_hub().read_text(provider=provider, item_id=item_id, max_chars=max_chars)


def cloud_pull(*, provider: str, item_id: str, media_url: str = "", filename: str = "") -> dict[str, Any]:
    import aios_cloud_hub

    return aios_cloud_hub.get_hub().dispatch(
        action="local",
        provider=provider,
        item_id=item_id,
        media_url=media_url,
        filename=filename,
    )


def cloud_send_to_studio(*, provider: str, item_id: str, media_url: str = "", filename: str = "") -> dict[str, Any]:
    import aios_cloud_hub

    return aios_cloud_hub.get_hub().dispatch(
        action="studio",
        provider=provider,
        item_id=item_id,
        media_url=media_url,
        filename=filename,
    )


def cloud_vision_describe(
    *,
    provider: str,
    item_id: str,
    media_url: str = "",
    filename: str = "",
    engine: str = "venice",
    preset: str = "describe",
) -> dict[str, Any]:
    import aios_cloud_hub

    return aios_cloud_hub.get_hub().dispatch(
        action="vision",
        provider=provider,
        item_id=item_id,
        media_url=media_url,
        filename=filename,
        engine=engine,
        preset=preset,
    )


def cloud_cross_copy(
    *,
    source_provider: str,
    source_id: str,
    target_provider: str,
    target_folder: str = "",
    filename: str = "",
    sync: bool = False,
) -> dict[str, Any]:
    import aios_cloud_hub

    return aios_cloud_hub.get_hub().start_transfer(
        source_provider=source_provider,
        source_id=source_id,
        target_provider=target_provider,
        target_folder=target_folder,
        filename=filename,
        sync=sync,
    )
