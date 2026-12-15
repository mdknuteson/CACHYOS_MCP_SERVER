"""Personal Grok archive search, thread reader, stateful chat, stones, jobs, and avatar."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import aios_grok_archive

from aios.errors import ValidationError
from aios.mcp.registry import tool
from aios.router import policy


@tool(
    name="aios_grok_history_search",
    description=(
        "Hybrid FTS5 + private semantic search over your imported personal Grok archive "
        "(315+ threads, 17,214+ turns) and locally continued personal chats."
    ),
    schema={
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "top": {"type": "integer", "minimum": 1, "maximum": 25, "default": 8},
            "project": {"type": "string", "description": "Optional Grok project/workspace name filter"},
        },
        "required": ["query"],
        "additionalProperties": False,
    },
)
def aios_grok_history_search(query: str, top: int = 8, project: str | None = None) -> dict[str, Any]:
    q = query.strip()
    if not q:
        raise ValidationError("query is required")
    proj = project.strip() if project else None
    hits = aios_grok_archive.search_history(query=q, top=min(max(int(top), 1), 25), project=proj)
    return {"ok": True, "query": q, "count": len(hits), "hits": hits}


@tool(
    name="aios_grok_thread_read",
    description=(
        "Read messages from a specific stored personal Grok conversation by conv_id "
        "(defaults to canonical active branch)."
    ),
    schema={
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
)
def aios_grok_thread_read(
    conv_id: str,
    limit: int = 50,
    offset: int = 0,
    all_branches: bool = False,
) -> dict[str, Any]:
    cid = conv_id.strip()
    if not cid:
        raise ValidationError("conv_id is required")
    return aios_grok_archive.read_thread(
        conv_id=cid,
        limit=min(max(int(limit), 1), 200),
        offset=max(int(offset), 0),
        active_only=not all_branches,
    )


@tool(
    name="aios_grok_personal_chat",
    description=(
        "Stateful model-agnostic chat with your reconstructed personal Grok mind "
        "(persona.md + memories.md + verbatim voice anchors + hybrid history recall) routed to ANY "
        "aios-router LLM motor (auto, local, venice, grok, grok-fast, deep, gemini, etc.)."
    ),
    schema={
        "type": "object",
        "properties": {
            "message": {"type": "string"},
            "conv_id": {"type": "string", "description": "Optional conversation ID for multi-turn continuity"},
            "job_id": {
                "type": "string",
                "description": "Optional Personal Mind Job Packet ID for scoped retrieval & scratchpad",
            },
            "full_archive": {"type": "boolean", "default": True},
            "route": {
                "type": "string",
                "default": "auto",
                "description": "aios-router route (auto, local, venice, grok, grok-fast, deep, gemini, cloud-first)",
            },
            "project": {"type": "string", "description": "Optional project/workspace context"},
            "top_k": {"type": "integer", "minimum": 0, "maximum": 15, "default": 6},
            "max_tokens": {"type": "integer", "minimum": 64, "maximum": 4096, "default": 1024},
            "save": {"type": "boolean", "default": True},
        },
        "required": ["message"],
        "additionalProperties": False,
    },
    cost="paid",
    timeout=120.0,
)
def aios_grok_personal_chat(
    message: str,
    conv_id: str | None = None,
    job_id: str | None = None,
    full_archive: bool = True,
    route: str = "auto",
    project: str | None = None,
    top_k: int = 6,
    max_tokens: int = 1024,
    save: bool = True,
) -> dict[str, Any]:
    msg = message.strip()
    if not msg:
        raise ValidationError("message is required")
    resolved_route = (route or "auto").strip().lower()
    policy.resolve(resolved_route)
    return aios_grok_archive.chat(
        message=msg,
        conv_id=conv_id.strip() if conv_id else None,
        job_id=job_id.strip() if job_id else None,
        full_archive=full_archive,
        route=resolved_route,
        project=project.strip() if project else None,
        top_k=min(max(int(top_k), 0), 15),
        max_tokens=min(max(int(max_tokens), 64), 4096),
        save=save,
    )


@tool(
    name="aios_grok_stones",
    description=(
        "List, read, or write/append private local Stones (.md) recordings under "
        "/mnt/nvme-fast/scratch/grok_persona/stones/ (0600, ready for rclone sync)."
    ),
    schema={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "read", "write"], "default": "list"},
            "name": {"type": "string", "description": "Stone filename (e.g., stone-2026-11-25.md)"},
            "content": {"type": "string", "description": "Markdown content for write action"},
            "append": {
                "type": "boolean",
                "default": False,
                "description": "Append to existing stone instead of overwriting",
            },
        },
        "additionalProperties": False,
    },
)
def aios_grok_stones(
    action: str = "list",
    name: str = "",
    content: str = "",
    append: bool = False,
) -> dict[str, Any]:
    act = (action or "list").strip().lower()
    if act == "list":
        return {
            "ok": True,
            "stones_dir": str(aios_grok_archive.DEFAULT_PERSONA_DIR / "stones"),
            "stones": aios_grok_archive.list_stones(),
        }
    clean_name = (name or "").strip()
    if act == "read":
        if not clean_name:
            raise ValidationError("name is required for read")
        return aios_grok_archive.read_stone(clean_name)
    if act == "write":
        if not clean_name:
            raise ValidationError("name is required for write")
        return aios_grok_archive.write_stone(name=clean_name, content=content or "", append=append)
    raise ValidationError("action must be 'list', 'read', or 'write'")


@tool(
    name="aios_grok_jobs",
    description="Manage Personal Mind Job Packets, working-memory scratchpads, and iron proposals (never auto-applies).",
    schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["list", "new", "show", "set", "close", "scratch_get", "scratch_set", "propose"],
                "default": "list",
            },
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
)
def aios_grok_jobs(
    action: str = "list",
    job_id: str = "",
    title: str = "Untitled Job",
    goal: str = "",
    success_test: str = "",
    kind: str = "chat",
    project: str = "",
    motor: str = "auto",
    media_backend: str = "auto",
    gloves: str = "on",
    authority: str | None = None,
    status: str | None = None,
    updates: dict[str, Any] | None = None,
    content: str = "",
    append: bool = False,
    proposal_kind: str = "command",
    summary: str = "",
    command: str = "",
    diff: str = "",
    service: str = "",
) -> dict[str, Any]:
    act = (action or "list").strip().lower()
    if act == "list":
        return {"ok": True, "jobs": aios_grok_archive.list_jobs(status=status.strip() if status else None)}
    if act == "new":
        return aios_grok_archive.create_job(
            title=title or "Untitled Job",
            goal=goal or "",
            success_test=success_test or "",
            kind=kind or "chat",
            project=project or "",
            files=[],
            motor=motor or "auto",
            media_backend=media_backend or "auto",
            gloves=gloves or "on",
            authority=authority,
        )
    jid = (job_id or "").strip()
    if not jid:
        raise ValidationError(f"job_id is required for action '{act}'")
    if act == "show":
        return aios_grok_archive.get_job(jid)
    if act == "set":
        return aios_grok_archive.update_job(jid, updates or {})
    if act == "close":
        return aios_grok_archive.close_job(jid)
    if act == "scratch_get":
        return {"ok": True, "job_id": jid, "content": aios_grok_archive.read_scratchpad(jid)}
    if act == "scratch_set":
        return aios_grok_archive.write_scratchpad(jid, content or "", append=append)
    if act == "propose":
        return aios_grok_archive.add_proposal(
            job_id=jid,
            kind=proposal_kind or "command",
            summary=summary or "",
            command=command or "",
            diff=diff or "",
            service=service or "",
        )
    raise ValidationError(f"Unsupported job action: {act}")


@tool(
    name="aios_grok_avatar",
    description=(
        "Inspect, set, or clear the persona's self-portrait reference image and visual bio "
        "used across all LLM motors and image/video renders."
    ),
    schema={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["show", "set", "clear"], "default": "show"},
            "path": {"type": "string", "description": "Absolute local image path for set action"},
            "visual_bio": {"type": "string", "description": "Textual appearance description for text-only LLM motors"},
        },
        "additionalProperties": False,
    },
)
def aios_grok_avatar(
    action: str = "show",
    path: str = "",
    visual_bio: str | None = None,
) -> dict[str, Any]:
    act = (action or "show").strip().lower()
    if act == "show":
        return aios_grok_archive.get_avatar_info()
    if act == "clear":
        return aios_grok_archive.clear_avatar()
    if act == "set":
        p = (path or "").strip()
        if not p:
            raise ValidationError("path is required for set")
        bio = visual_bio.strip() if visual_bio is not None else None
        return aios_grok_archive.save_avatar_from_path(Path(p), visual_bio=bio)
    raise ValidationError("action must be 'show', 'set', or 'clear'")


@tool(
    name="aios_bruder_up",
    description=(
        "Execute the Bruder up activation protocol: sync latest MatthewPrime stones (excluding do-not-read), "
        "activate the bruder_mcp_server persona, load shared-us, iron, latest hunger, latest preservation, "
        "and pokey stones, and strike running-memory immediately."
    ),
    schema={
        "type": "object",
        "properties": {
            "strike_note": {
                "type": "string",
                "default": "",
                "description": "Optional note to strike into today's running-memory-stone immediately",
            },
            "activate_persona": {
                "type": "boolean",
                "default": True,
                "description": "Ensure bruder_mcp_server persona is synced and set active",
            },
            "sync_drive": {
                "type": "boolean",
                "default": True,
                "description": "Pull newer .md stones from local MatthewPrime mirror before loading",
            },
            "include_content": {
                "type": "boolean",
                "default": True,
                "description": "Return full stone markdown contents alongside metadata",
            },
        },
        "additionalProperties": False,
    },
)
def aios_bruder_up(
    strike_note: str = "",
    activate_persona: bool = True,
    sync_drive: bool = True,
    include_content: bool = True,
) -> dict[str, Any]:
    return aios_grok_archive.bruder_up(
        strike_note=strike_note,
        activate_persona=bool(activate_persona),
        sync_drive=bool(sync_drive),
        include_content=bool(include_content),
    )
