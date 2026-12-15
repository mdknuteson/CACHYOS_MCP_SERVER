"""Persistent AI_OS memory queries and secret-hygiene writes."""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

import aios_memory

from aios import config
from aios.errors import NotFound, ValidationError
from aios.mcp.registry import tool

_SECRET_HINT = re.compile(
    r"(?i)(\b(?:password|passwd|api[_-]?key|token|vault\.key|icloud_cookies|icloud_session)\b"
    r"|LINUX_\w+_PASSWORD\s*=|ICLOUD_PASSWORD\s*=)"
)

_TABLES = {
    "decisions": "SELECT id, topic, decision, rationale, status, updated_at FROM decisions ORDER BY id DESC",
    "lessons": "SELECT id, domain, title, detail, confidence, verified_at FROM lessons ORDER BY id DESC",
    "runbooks": "SELECT name, purpose, command, requires_root FROM runbooks ORDER BY name ASC",
    "goals": "SELECT title, status, priority, notes, updated_at FROM goals ORDER BY priority ASC",
    "changes": "SELECT id, timestamp, area, summary, verification FROM change_log ORDER BY id DESC",
    "preferences": "SELECT key, value, updated_at FROM preferences ORDER BY key ASC",
}


@tool(
    name="aios_memory_query",
    description="Search persistent AI_OS memory (decisions, lessons, runbooks, goals, changes, preferences).",
    schema={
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
)
def aios_memory_query(kind: str = "all", query: str = "", limit: int = 15) -> dict[str, Any]:
    if not config.MEMORY_DB.is_file():
        raise NotFound(f"Memory DB not found: {config.MEMORY_DB}")
    kind = kind.strip().lower()
    query = query.strip().lower()
    limit = min(max(int(limit), 1), 50)

    selected = list(_TABLES) if kind == "all" else ([kind] if kind in _TABLES else [])
    if not selected:
        raise ValidationError(f"Invalid kind '{kind}'. Use one of: all, {', '.join(_TABLES)}")

    conn = sqlite3.connect(f"file:{config.MEMORY_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    out: dict[str, Any] = {}
    try:
        for tbl in selected:
            rows = [dict(r) for r in conn.execute(_TABLES[tbl]).fetchall()]
            if query:
                rows = [r for r in rows if query in json.dumps(r).lower()]
            out[tbl] = rows[:limit]
    finally:
        conn.close()
    return {"kind": kind, "query": query, "results": out}


@tool(
    name="aios_memory_remember",
    description="Persist a new decision, lesson, change, runbook, goal, or preference into aios_memory.db.",
    schema={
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
)
def aios_memory_remember(
    kind: str,
    title: str,
    body: str,
    domain: str | None = None,
    extra: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    kind = kind.strip().lower()
    if kind not in ("preference", "decision", "lesson", "change", "goal", "runbook"):
        raise ValidationError("kind must be one of: preference, decision, lesson, change, goal, runbook")
    title = title.strip()
    body = body.strip()
    if not title or not body:
        raise ValidationError("title and body are required")
    blob = f"{title}\n{body}\n{extra or ''}"
    if _SECRET_HINT.search(blob):
        raise ValidationError("Refusing to persist secret-like content (secret_hygiene)")

    dom = domain.strip() if domain else None
    ext = extra.strip() if extra else None
    st = status.strip() if status else None

    conn = aios_memory.connect_rw()
    with conn:
        if kind == "preference":
            aios_memory.set_preference(conn, title, body, ext or "")
        elif kind == "decision":
            aios_memory.add_decision(conn, title, body, ext or "", st or "active")
        elif kind == "lesson":
            aios_memory.add_lesson(conn, dom or "general", title, body)
        elif kind == "change":
            aios_memory.add_change(conn, dom or "general", title, [], body, ext or "")
        elif kind == "goal":
            aios_memory.upsert_goal(conn, title, st or "active", 50, body)
        elif kind == "runbook":
            aios_memory.upsert_runbook(conn, title, ext or title, body, False)
        aios_memory.rebuild_fts(conn)
    conn.close()
    return {"ok": True, "kind": kind, "title": title}
