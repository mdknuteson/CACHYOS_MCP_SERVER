#!/usr/bin/env python3
"""Zero-secret CLI helper for agents & scripts to interact with the AI Cockpit Bulletin Board (:8110)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

BASE_URL = os.environ.get("AGY_CONSOLE_BASE", "http://127.0.0.1:8110").rstrip("/")
TOKEN_PATH = Path.home() / ".config" / "antigravity-web-console" / "token"


def _load_token() -> str:
    env_tok = os.environ.get("AGY_CONSOLE_TOKEN", "").strip()
    if env_tok:
        return env_tok
    if TOKEN_PATH.is_file():
        return TOKEN_PATH.read_text(encoding="utf-8").strip()
    return ""


def _req(method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    tok = _load_token()
    headers: dict[str, str] = {"Accept": "application/json"}
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(f"{BASE_URL}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {body}") from exc
    except Exception as exc:
        raise RuntimeError(f"Bulletin API unreachable at {BASE_URL}: {exc}") from exc


def cmd_list(args: argparse.Namespace) -> int:
    qs: dict[str, str] = {}
    if args.open:
        qs["status"] = "open"
    elif args.queued:
        qs["status"] = "queued"
    elif args.active:
        qs["status"] = "active"
    elif args.status:
        qs["status"] = args.status
    if args.mode:
        qs["mode"] = args.mode
    if args.q:
        qs["q"] = args.q
    suffix = ("?" + urllib.parse.urlencode(qs)) if qs else ""
    res = _req("GET", f"/api/board/items{suffix}")
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    items = res.get("items") or []
    disp = res.get("dispatcher") or {}
    print(f"Dispatcher: {disp.get('state', 'unknown')} | Queued: {disp.get('queued_count', 0)} | Items shown: {len(items)}")
    for it in items:
        fit = f" fit={it['fit_score']}" if it.get("fit_score") else ""
        fold = " fold-in" if it.get("integrate_if_fit") else ""
        print(f"- {it['id']} [{it['mode']}/{it['status']}|{it['priority']}|{it['category']}{fit}{fold}] {it['title']}")
        if it.get("fit_note"):
            print(f"    triage: {it['fit_note']}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    res = _req("GET", f"/api/board/items/{urllib.parse.quote(args.id)}")
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


def cmd_post(args: argparse.Namespace) -> int:
    payload: dict[str, Any] = {
        "title": args.title,
        "body": args.body or "",
        "category": args.category,
        "mode": args.mode,
        "priority": args.priority,
        "integrate_if_fit": not args.no_fold_in,
        "source_surface": "cli",
    }
    if args.workspace:
        payload["workspace"] = args.workspace
    if args.mode == "auto_exec":
        payload["auto_execute"] = True
    res = _req("POST", "/api/board/items", payload)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


def cmd_note(args: argparse.Namespace) -> int:
    res = _req(
        "POST",
        f"/api/board/items/{urllib.parse.quote(args.id)}/comments",
        {"author": args.author, "kind": args.kind, "content": args.content},
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


def cmd_integrate(args: argparse.Namespace) -> int:
    payload: dict[str, Any] = {"action": "mark_integrated", "summary": args.summary}
    if args.conv:
        payload["conv_id"] = args.conv
    res = _req("POST", f"/api/board/items/{urllib.parse.quote(args.id)}/action", payload)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


def cmd_done(args: argparse.Namespace) -> int:
    res = _req(
        "PATCH",
        f"/api/board/items/{urllib.parse.quote(args.id)}",
        {"status": "done", "result_summary": args.summary},
    )
    if args.summary:
        _req(
            "POST",
            f"/api/board/items/{urllib.parse.quote(args.id)}/comments",
            {"author": "ai", "kind": "execution", "content": args.summary},
        )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


def cmd_delete(args: argparse.Namespace) -> int:
    res = _req("DELETE", f"/api/board/items/{urllib.parse.quote(args.id)}")
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="AI Cockpit Bulletin Board (Thought Fairies) CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List Thought Fairies")
    p_list.add_argument("--open", action="store_true", help="Only status=open")
    p_list.add_argument("--queued", action="store_true", help="Only status=queued")
    p_list.add_argument("--active", action="store_true", help="All non-completed items")
    p_list.add_argument("--status", default="")
    p_list.add_argument("--mode", default="")
    p_list.add_argument("--q", default="")
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=cmd_list)

    p_show = sub.add_parser("show", help="Show one Thought Fairy + comments")
    p_show.add_argument("id")
    p_show.set_defaults(func=cmd_show)

    p_post = sub.add_parser("post", help="Post a new Thought Fairy")
    p_post.add_argument("--title", required=True)
    p_post.add_argument("--body", default="")
    p_post.add_argument("--category", default="idea")
    p_post.add_argument("--mode", default="review", choices=("review", "brainstorm", "auto_exec"))
    p_post.add_argument("--priority", default="normal", choices=("high", "normal", "low"))
    p_post.add_argument("--workspace", default="")
    p_post.add_argument("--no-fold-in", action="store_true")
    p_post.set_defaults(func=cmd_post)

    p_note = sub.add_parser("note", help="Add a comment/note to a Thought Fairy")
    p_note.add_argument("id")
    p_note.add_argument("content")
    p_note.add_argument("--author", default="ai", choices=("user", "ai", "system"))
    p_note.add_argument("--kind", default="note", choices=("note", "triage", "brainstorm", "execution", "integration"))
    p_note.set_defaults(func=cmd_note)

    p_int = sub.add_parser("integrate", help="Mark a Thought Fairy as folded into current work")
    p_int.add_argument("id")
    p_int.add_argument("--summary", required=True)
    p_int.add_argument("--conv", default="")
    p_int.set_defaults(func=cmd_integrate)

    p_done = sub.add_parser("done", help="Mark a Thought Fairy done")
    p_done.add_argument("id")
    p_done.add_argument("--summary", default="Completed.")
    p_done.set_defaults(func=cmd_done)

    p_del = sub.add_parser("delete", help="Delete a Thought Fairy")
    p_del.add_argument("id")
    p_del.set_defaults(func=cmd_delete)

    args = ap.parse_args()
    try:
        return int(args.func(args))
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
