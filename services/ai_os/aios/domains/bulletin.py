"""AI Cockpit Bulletin Board (Thought Fairies) list, post, and triage updates."""
from __future__ import annotations

import urllib.parse
from typing import Any

from aios import config, http
from aios.errors import ValidationError
from aios.mcp.registry import tool


def _board(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    return http.request(method, f"{config.BULLETIN_API}{path}", auth=http.Auth.BULLETIN, body=body, timeout=15.0)


@tool(
    name="aios_bulletin_list",
    description=(
        "List AI Cockpit Bulletin Board (Thought Fairies) items and idle dispatcher status so running agents "
        "can asynchronously inspect ideas parked out-of-band."
    ),
    schema={
        "type": "object",
        "properties": {
            "status": {
                "type": "string",
                "description": (
                    "Filter status: active, open, queued, running, brainstormed, completed, done, "
                    "integrated, failed, dismissed"
                ),
            },
            "mode": {"type": "string", "enum": ["review", "brainstorm", "auto_exec"]},
            "category": {"type": "string"},
            "q": {"type": "string", "description": "Search substring"},
            "limit": {"type": "integer", "default": 50},
        },
        "additionalProperties": False,
    },
)
def aios_bulletin_list(
    status: str = "",
    mode: str = "",
    category: str = "",
    q: str = "",
    limit: int | None = None,
) -> dict[str, Any]:
    qs: dict[str, str] = {}
    for key, val in (("status", status), ("mode", mode), ("category", category), ("q", q)):
        s = (val or "").strip()
        if s:
            qs[key] = s
    if limit:
        qs["limit"] = str(int(limit))
    suffix = ("?" + urllib.parse.urlencode(qs)) if qs else ""
    return _board("GET", f"/api/board/items{suffix}")


@tool(
    name="aios_bulletin_post",
    description="Post a new Thought Fairy idea or follow-up item onto the AI Cockpit Bulletin Board.",
    schema={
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
)
def aios_bulletin_post(
    title: str,
    body: str = "",
    category: str = "idea",
    mode: str = "review",
    auto_execute: bool = False,
    priority: str = "normal",
    workspace: str = "",
    integrate_if_fit: bool = True,
) -> dict[str, Any]:
    clean_mode = (mode or "review").strip().lower()
    payload: dict[str, Any] = {
        "title": title.strip(),
        "body": (body or "").strip(),
        "category": (category or "idea").strip(),
        "mode": clean_mode,
        "auto_execute": bool(auto_execute) or clean_mode == "auto_exec",
        "priority": (priority or "normal").strip(),
        "integrate_if_fit": bool(integrate_if_fit),
        "source_surface": "mcp",
    }
    if workspace and workspace.strip():
        payload["workspace"] = workspace.strip()
    return _board("POST", "/api/board/items", payload)


@tool(
    name="aios_bulletin_update",
    description=(
        "Add a review/triage comment to a Thought Fairy, mark it integrated into current work, "
        "queue it for brainstorm/auto-execute, or update status."
    ),
    schema={
        "type": "object",
        "properties": {
            "item_id": {"type": "string"},
            "action": {
                "type": "string",
                "description": (
                    "Optional action: mark_integrated, queue_exec, queue_brainstorm, run_now, cancel, reopen, dismiss"
                ),
            },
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
)
def aios_bulletin_update(
    item_id: str,
    action: str = "",
    summary: str = "",
    conv_id: str = "",
    comment: str = "",
    author: str = "ai",
    kind: str = "note",
    status: str | None = None,
    mode: str | None = None,
    priority: str | None = None,
    result_summary: str | None = None,
    fit_score: str | None = None,
    fit_note: str | None = None,
) -> dict[str, Any]:
    encoded_id = urllib.parse.quote(item_id.strip())
    if not encoded_id:
        raise ValidationError("item_id is required")
    act = (action or "").strip().lower()
    if act:
        payload: dict[str, Any] = {"action": act}
        if summary:
            payload["summary"] = summary
        if conv_id:
            payload["conv_id"] = conv_id
        return _board("POST", f"/api/board/items/{encoded_id}/action", payload)
    if comment:
        res = _board(
            "POST",
            f"/api/board/items/{encoded_id}/comments",
            {"author": author or "ai", "kind": kind or "note", "content": comment},
        )
        if not status:
            return res
    patch: dict[str, Any] = {}
    for k, v in (
        ("status", status),
        ("mode", mode),
        ("priority", priority),
        ("result_summary", result_summary),
        ("fit_score", fit_score),
        ("fit_note", fit_note),
    ):
        if v is not None:
            patch[k] = v
    if patch:
        return _board("PATCH", f"/api/board/items/{encoded_id}", patch)
    return _board("GET", f"/api/board/items/{encoded_id}")
