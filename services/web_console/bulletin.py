#!/usr/bin/env python3
"""AI Cockpit Bulletin Board ("Thought Fairies") — storage, async fit triage, and idle dispatcher."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

VALID_CATEGORIES = ("idea", "ui_change", "bug_recurring", "feature", "ops", "question")
VALID_MODES = ("review", "brainstorm", "auto_exec")
VALID_STATUSES = (
    "open",
    "queued",
    "running",
    "brainstormed",
    "integrated",
    "done",
    "failed",
    "interrupted",
    "dismissed",
)
VALID_PRIORITIES = ("high", "normal", "low")
VALID_ENGINES = ("agy", "cursor", "grok", "venice", "rea")
VALID_CONCURRENCY_MODES = ("concurrent_safe", "idle_only")
VALID_COMMENT_KINDS = ("note", "triage", "brainstorm", "execution", "integration")

DEFAULT_WORKSPACE = "/mnt/nvme-fast/cloud-stack/AI_OS_LINUX"
CLI_HELPER_PATH = "/mnt/nvme-fast/cloud-stack/antigravity-web-console/bulletin_cli.py"

DEFAULT_SETTINGS: dict[str, str] = {
    "dispatcher_enabled": "1",
    "concurrency_mode": "concurrent_safe",
    "max_parallel_board_tasks": "2",
    "idle_grace_seconds": "15",
    "auto_triage_enabled": "1",
    "auto_triage_route": "grok-fast",
    "default_exec_engine": "agy",
    "default_exec_model": "gemini-4-neon-high",
    "default_brainstorm_engine": "agy",
    "default_brainstorm_model": "gemini-4-neon-high",
    "max_task_minutes": "20",
    "allow_service_restart": "1",
}


def canonical_workspace(ws: str | None) -> str:
    raw = str(ws or DEFAULT_WORKSPACE).strip() or DEFAULT_WORKSPACE
    try:
        return os.path.realpath(raw)
    except OSError:
        return raw

NEEDS_RESTART_MARKER = "[NEEDS_CONSOLE_RESTART]"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_enum(val: Any, allowed: tuple[str, ...], default: str) -> str:
    s = str(val or "").strip().lower()
    return s if s in allowed else default


def _summarize_markdown(text: str, max_chars: int = 420) -> str:
    clean = re.sub(r"\s+", " ", (text or "").replace(NEEDS_RESTART_MARKER, "")).strip()
    if len(clean) <= max_chars:
        return clean
    return clean[: max_chars - 1].rstrip() + "…"


class BulletinStore:
    """Thread-safe SQLite backing store for Thought Fairies inside console.db."""

    def __init__(self, db_path: Path, db_lock: threading.Lock | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_lock = db_lock or threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def init_schema(self) -> None:
        with self.db_lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS bulletin_items (
                        id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        body TEXT NOT NULL DEFAULT '',
                        category TEXT NOT NULL DEFAULT 'idea',
                        mode TEXT NOT NULL DEFAULT 'review',
                        status TEXT NOT NULL DEFAULT 'open',
                        priority TEXT NOT NULL DEFAULT 'normal',
                        integrate_if_fit INTEGER NOT NULL DEFAULT 1,
                        auto_execute INTEGER NOT NULL DEFAULT 0,
                        workspace TEXT NOT NULL DEFAULT '/mnt/nvme-fast/cloud-stack/AI_OS_LINUX',
                        engine TEXT NOT NULL DEFAULT 'agy',
                        model TEXT NOT NULL DEFAULT '',
                        fit_score TEXT NOT NULL DEFAULT '',
                        fit_note TEXT NOT NULL DEFAULT '',
                        fit_conv_id TEXT,
                        linked_conv_id TEXT,
                        result_summary TEXT NOT NULL DEFAULT '',
                        needs_restart INTEGER NOT NULL DEFAULT 0,
                        run_concurrently INTEGER NOT NULL DEFAULT 0,
                        rea_run_id TEXT,
                        rea_gate_id TEXT,
                        source_surface TEXT NOT NULL DEFAULT 'console',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        started_at TEXT,
                        finished_at TEXT
                    );

                    CREATE TABLE IF NOT EXISTS bulletin_comments (
                        id TEXT PRIMARY KEY,
                        item_id TEXT NOT NULL REFERENCES bulletin_items(id) ON DELETE CASCADE,
                        author TEXT NOT NULL,
                        kind TEXT NOT NULL DEFAULT 'note',
                        content TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS bulletin_settings (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_bulletin_status
                        ON bulletin_items(status, mode, updated_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_bulletin_comments_item
                        ON bulletin_comments(item_id, created_at ASC);
                    """
                )
                cols = {row[1] for row in conn.execute("PRAGMA table_info(bulletin_items)")}
                if "run_concurrently" not in cols:
                    conn.execute("ALTER TABLE bulletin_items ADD COLUMN run_concurrently INTEGER NOT NULL DEFAULT 0")
                if "rea_run_id" not in cols:
                    conn.execute("ALTER TABLE bulletin_items ADD COLUMN rea_run_id TEXT")
                if "rea_gate_id" not in cols:
                    conn.execute("ALTER TABLE bulletin_items ADD COLUMN rea_gate_id TEXT")
                for k, v in DEFAULT_SETTINGS.items():
                    conn.execute(
                        "INSERT OR IGNORE INTO bulletin_settings (key, value) VALUES (?, ?)",
                        (k, v),
                    )
                conn.commit()
            finally:
                conn.close()

    def recover_interrupted_items(self) -> list[str]:
        now = utc_now()
        recovered: list[str] = []
        with self.db_lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT id FROM bulletin_items WHERE status = 'running'"
                ).fetchall()
                for row in rows:
                    item_id = str(row["id"])
                    recovered.append(item_id)
                    conn.execute(
                        """
                        UPDATE bulletin_items
                        SET status = 'interrupted', finished_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (now, now, item_id),
                    )
                    conn.execute(
                        """
                        INSERT INTO bulletin_comments (id, item_id, author, kind, content, created_at)
                        VALUES (?, ?, 'system', 'execution', ?, ?)
                        """,
                        (
                            f"cm-{uuid.uuid4().hex[:8]}",
                            item_id,
                            "Interrupted by server restart — not auto-restarted to prevent duplicate side effects. Click **Re-queue** to run again.",
                            now,
                        ),
                    )
                conn.commit()
            finally:
                conn.close()
        return recovered

    def get_settings(self) -> dict[str, str]:
        with self.db_lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT key, value FROM bulletin_settings").fetchall()
                out = dict(DEFAULT_SETTINGS)
                for r in rows:
                    out[str(r["key"])] = str(r["value"])
                return out
            finally:
                conn.close()

    def update_settings(self, patch: dict[str, Any]) -> dict[str, str]:
        updates: dict[str, str] = {}
        for bool_key in ("dispatcher_enabled", "auto_triage_enabled", "allow_service_restart"):
            if bool_key in patch:
                val = patch[bool_key]
                updates[bool_key] = "1" if (val is True or str(val).strip().lower() in ("1", "true", "yes", "on")) else "0"
        if "concurrency_mode" in patch:
            updates["concurrency_mode"] = _clean_enum(patch["concurrency_mode"], VALID_CONCURRENCY_MODES, "concurrent_safe")
        if "max_parallel_board_tasks" in patch:
            try:
                mp = max(1, min(4, int(patch["max_parallel_board_tasks"])))
                updates["max_parallel_board_tasks"] = str(mp)
            except (TypeError, ValueError):
                pass
        if "idle_grace_seconds" in patch:
            try:
                secs = max(0, min(600, int(patch["idle_grace_seconds"])))
                updates["idle_grace_seconds"] = str(secs)
            except (TypeError, ValueError):
                pass
        if "max_task_minutes" in patch:
            try:
                mins = max(1, min(120, int(patch["max_task_minutes"])))
                updates["max_task_minutes"] = str(mins)
            except (TypeError, ValueError):
                pass
        if "auto_triage_route" in patch:
            route = str(patch["auto_triage_route"] or "").strip()
            if route in ("grok-fast", "grok", "venice", "local", "auto"):
                updates["auto_triage_route"] = route
        for eng_key in ("default_exec_engine", "default_brainstorm_engine"):
            if eng_key in patch:
                updates[eng_key] = _clean_enum(patch[eng_key], VALID_ENGINES, "agy")
        for mod_key in ("default_exec_model", "default_brainstorm_model"):
            if mod_key in patch:
                updates[mod_key] = str(patch[mod_key] or "").strip()[:120]

        if updates:
            with self.db_lock:
                conn = self._connect()
                try:
                    for k, v in updates.items():
                        conn.execute(
                            "INSERT INTO bulletin_settings (key, value) VALUES (?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                            (k, v),
                        )
                    conn.commit()
                finally:
                    conn.close()
        return self.get_settings()

    def _hydrate(self, row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        d["integrate_if_fit"] = bool(d.get("integrate_if_fit"))
        d["auto_execute"] = bool(d.get("auto_execute"))
        d["needs_restart"] = bool(d.get("needs_restart"))
        d["run_concurrently"] = bool(d.get("run_concurrently"))
        if "comment_count" in d:
            d["comment_count"] = int(d["comment_count"] or 0)
        return d

    def create_item(self, payload: dict[str, Any]) -> dict[str, Any]:
        title = str(payload.get("title") or "").strip()[:200]
        body = str(payload.get("body") or "").strip()[:16000]
        if not title:
            if body:
                first_line = body.splitlines()[0].strip()
                title = (first_line[:110] + ("…" if len(first_line) > 110 else "")) or "Thought Fairy"
            else:
                raise ValueError("title or body is required")

        settings = self.get_settings()
        category = _clean_enum(payload.get("category"), VALID_CATEGORIES, "idea")
        priority = _clean_enum(payload.get("priority"), VALID_PRIORITIES, "normal")
        auto_exec_flag = bool(payload.get("auto_execute"))
        raw_mode = str(payload.get("mode") or "").strip().lower()
        if auto_exec_flag or raw_mode == "auto_exec":
            mode = "auto_exec"
            auto_exec_flag = True
            status = "queued"
        elif raw_mode == "brainstorm":
            mode = "brainstorm"
            auto_exec_flag = False
            status = "queued"
        else:
            mode = "review"
            auto_exec_flag = False
            status = "open"

        if "status" in payload and str(payload["status"]).strip().lower() in VALID_STATUSES:
            explicit_status = str(payload["status"]).strip().lower()
            if explicit_status != "running":
                status = explicit_status

        integrate_if_fit = 1 if payload.get("integrate_if_fit", True) else 0
        run_concurrently = 1 if payload.get("run_concurrently") else 0
        workspace = str(payload.get("workspace") or DEFAULT_WORKSPACE).strip() or DEFAULT_WORKSPACE
        if not Path(workspace).is_dir():
            workspace = DEFAULT_WORKSPACE

        default_eng = settings.get("default_exec_engine" if mode == "auto_exec" else "default_brainstorm_engine", "agy")
        engine = _clean_enum(payload.get("engine") or default_eng, VALID_ENGINES, default_eng)
        default_mod = settings.get("default_exec_model" if mode == "auto_exec" else "default_brainstorm_model", "")
        model = str(payload.get("model") if payload.get("model") is not None else default_mod).strip()[:120]
        source_surface = str(payload.get("source_surface") or "console").strip()[:32] or "console"

        item_id = f"tf-{uuid.uuid4().hex[:6]}"
        now = utc_now()

        with self.db_lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO bulletin_items (
                        id, title, body, category, mode, status, priority,
                        integrate_if_fit, auto_execute, workspace, engine, model,
                        fit_score, fit_note, fit_conv_id, linked_conv_id,
                        result_summary, needs_restart, run_concurrently, rea_run_id, rea_gate_id, source_surface,
                        created_at, updated_at, started_at, finished_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', NULL, NULL, '', 0, ?, NULL, NULL, ?, ?, ?, NULL, NULL)
                    """,
                    (
                        item_id,
                        title,
                        body,
                        category,
                        mode,
                        status,
                        priority,
                        integrate_if_fit,
                        1 if auto_exec_flag else 0,
                        workspace,
                        engine,
                        model,
                        run_concurrently,
                        source_surface,
                        now,
                        now,
                    ),
                )
                conn.commit()
                row = conn.execute(
                    """
                    SELECT b.*, 0 AS comment_count
                    FROM bulletin_items b WHERE b.id = ?
                    """,
                    (item_id,),
                ).fetchone()
                assert row is not None
                return self._hydrate(row)
            finally:
                conn.close()

    def list_items(
        self,
        *,
        status: str | None = None,
        mode: str | None = None,
        category: str | None = None,
        q: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []

        if status:
            st = status.strip().lower()
            if st == "active":
                where.append("b.status IN ('open', 'queued', 'running', 'brainstormed', 'interrupted')")
            elif st == "completed":
                where.append("b.status IN ('done', 'integrated')")
            elif st in VALID_STATUSES:
                where.append("b.status = ?")
                params.append(st)

        if mode and mode.strip().lower() in VALID_MODES:
            where.append("b.mode = ?")
            params.append(mode.strip().lower())

        if category and category.strip().lower() in VALID_CATEGORIES:
            where.append("b.category = ?")
            params.append(category.strip().lower())

        if q and q.strip():
            like = f"%{q.strip()}%"
            where.append("(b.title LIKE ? OR b.body LIKE ? OR b.result_summary LIKE ? OR b.fit_note LIKE ? OR b.id LIKE ?)")
            params.extend([like, like, like, like, like])

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        lim = max(1, min(500, int(limit)))
        params.append(lim)

        query = f"""
            SELECT b.*,
                   (SELECT COUNT(*) FROM bulletin_comments c WHERE c.item_id = b.id) AS comment_count
            FROM bulletin_items b
            {where_sql}
            ORDER BY
                CASE b.status
                    WHEN 'running' THEN 1
                    WHEN 'queued' THEN 2
                    WHEN 'interrupted' THEN 3
                    WHEN 'open' THEN 4
                    WHEN 'brainstormed' THEN 5
                    WHEN 'failed' THEN 6
                    WHEN 'integrated' THEN 7
                    WHEN 'done' THEN 8
                    ELSE 9
                END ASC,
                CASE b.mode WHEN 'auto_exec' THEN 1 WHEN 'brainstorm' THEN 2 ELSE 3 END ASC,
                CASE b.priority WHEN 'high' THEN 1 WHEN 'normal' THEN 2 ELSE 3 END ASC,
                b.updated_at DESC
            LIMIT ?
        """
        with self.db_lock:
            conn = self._connect()
            try:
                rows = conn.execute(query, tuple(params)).fetchall()
                return [self._hydrate(r) for r in rows]
            finally:
                conn.close()

    def get_item(self, item_id: str, include_comments: bool = True) -> dict[str, Any] | None:
        with self.db_lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT b.*,
                           (SELECT COUNT(*) FROM bulletin_comments c WHERE c.item_id = b.id) AS comment_count
                    FROM bulletin_items b
                    WHERE b.id = ?
                    """,
                    (item_id,),
                ).fetchone()
                if not row:
                    return None
                item = self._hydrate(row)
                if include_comments:
                    crows = conn.execute(
                        "SELECT * FROM bulletin_comments WHERE item_id = ? ORDER BY created_at ASC",
                        (item_id,),
                    ).fetchall()
                    item["comments"] = [dict(c) for c in crows]
                return item
            finally:
                conn.close()

    def update_item(self, item_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        existing = self.get_item(item_id, include_comments=False)
        if not existing:
            return None

        updates: list[str] = []
        values: list[Any] = []

        if "title" in patch:
            t = str(patch["title"] or "").strip()[:200]
            if t:
                updates.append("title = ?")
                values.append(t)
        if "body" in patch:
            updates.append("body = ?")
            values.append(str(patch["body"] or "").strip()[:16000])
        if "category" in patch:
            updates.append("category = ?")
            values.append(_clean_enum(patch["category"], VALID_CATEGORIES, existing["category"]))
        if "priority" in patch:
            updates.append("priority = ?")
            values.append(_clean_enum(patch["priority"], VALID_PRIORITIES, existing["priority"]))
        if "integrate_if_fit" in patch:
            updates.append("integrate_if_fit = ?")
            values.append(1 if patch["integrate_if_fit"] else 0)
        if "workspace" in patch:
            ws = str(patch["workspace"] or "").strip()
            if ws and Path(ws).is_dir():
                updates.append("workspace = ?")
                values.append(ws)
        if "engine" in patch:
            updates.append("engine = ?")
            values.append(_clean_enum(patch["engine"], VALID_ENGINES, existing["engine"]))
        if "model" in patch:
            updates.append("model = ?")
            values.append(str(patch["model"] or "").strip()[:120])
        if "fit_score" in patch:
            fs = str(patch["fit_score"] or "").strip().lower()
            if fs in ("", "high", "medium", "low"):
                updates.append("fit_score = ?")
                values.append(fs)
        if "fit_note" in patch:
            updates.append("fit_note = ?")
            values.append(str(patch["fit_note"] or "").strip()[:1000])
        if "fit_conv_id" in patch:
            updates.append("fit_conv_id = ?")
            values.append(str(patch["fit_conv_id"]) if patch["fit_conv_id"] else None)
        if "linked_conv_id" in patch:
            updates.append("linked_conv_id = ?")
            values.append(str(patch["linked_conv_id"]) if patch["linked_conv_id"] else None)
        if "result_summary" in patch:
            updates.append("result_summary = ?")
            values.append(str(patch["result_summary"] or "").strip()[:2000])
        if "needs_restart" in patch:
            updates.append("needs_restart = ?")
            values.append(1 if patch["needs_restart"] else 0)
        if "run_concurrently" in patch:
            updates.append("run_concurrently = ?")
            values.append(1 if patch["run_concurrently"] else 0)
        if "rea_run_id" in patch:
            updates.append("rea_run_id = ?")
            values.append(str(patch["rea_run_id"]) if patch["rea_run_id"] else None)
        if "rea_gate_id" in patch:
            updates.append("rea_gate_id = ?")
            values.append(str(patch["rea_gate_id"]) if patch["rea_gate_id"] else None)
        if "started_at" in patch:
            updates.append("started_at = ?")
            values.append(patch["started_at"])
        if "finished_at" in patch:
            updates.append("finished_at = ?")
            values.append(patch["finished_at"])

        # Keep mode, auto_execute, and status synchronized cleanly
        new_mode = existing["mode"]
        new_auto = bool(existing["auto_execute"])
        mode_changed = False
        if "auto_execute" in patch:
            new_auto = bool(patch["auto_execute"])
            if new_auto:
                new_mode = "auto_exec"
            elif new_mode == "auto_exec" and "mode" not in patch:
                new_mode = "review"
            mode_changed = True
        if "mode" in patch:
            new_mode = _clean_enum(patch["mode"], VALID_MODES, new_mode)
            new_auto = new_mode == "auto_exec"
            mode_changed = True

        if mode_changed:
            updates.append("mode = ?")
            values.append(new_mode)
            updates.append("auto_execute = ?")
            values.append(1 if new_auto else 0)

        new_status = existing["status"]
        if "status" in patch:
            cand = str(patch["status"] or "").strip().lower()
            if cand in VALID_STATUSES:
                new_status = cand
                updates.append("status = ?")
                values.append(new_status)
        elif mode_changed and existing["status"] != "running":
            if new_mode in ("auto_exec", "brainstorm") and existing["status"] in ("open", "brainstormed", "interrupted", "failed"):
                new_status = "queued"
                updates.append("status = ?")
                values.append(new_status)
            elif new_mode == "review" and existing["status"] == "queued":
                new_status = "open"
                updates.append("status = ?")
                values.append(new_status)

        if updates:
            updates.append("updated_at = ?")
            values.append(utc_now())
            values.append(item_id)
            with self.db_lock:
                conn = self._connect()
                try:
                    conn.execute(f"UPDATE bulletin_items SET {', '.join(updates)} WHERE id = ?", tuple(values))
                    conn.commit()
                finally:
                    conn.close()

        return self.get_item(item_id, include_comments=True)

    def delete_item(self, item_id: str) -> bool:
        with self.db_lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM bulletin_items WHERE id = ?", (item_id,))
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def add_comment(
        self,
        item_id: str,
        author: str,
        content: str,
        kind: str = "note",
    ) -> dict[str, Any] | None:
        text = str(content or "").strip()[:24000]
        if not text:
            raise ValueError("Comment content cannot be empty")
        auth = str(author or "user").strip().lower()
        if auth not in ("user", "ai", "system"):
            auth = "user"
        k = _clean_enum(kind, VALID_COMMENT_KINDS, "note")
        cid = f"cm-{uuid.uuid4().hex[:8]}"
        now = utc_now()
        with self.db_lock:
            conn = self._connect()
            try:
                exists = conn.execute("SELECT 1 FROM bulletin_items WHERE id = ?", (item_id,)).fetchone()
                if not exists:
                    return None
                conn.execute(
                    """
                    INSERT INTO bulletin_comments (id, item_id, author, kind, content, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (cid, item_id, auth, k, text, now),
                )
                conn.execute("UPDATE bulletin_items SET updated_at = ? WHERE id = ?", (now, item_id))
                conn.commit()
                row = conn.execute("SELECT * FROM bulletin_comments WHERE id = ?", (cid,)).fetchone()
                return dict(row) if row else None
            finally:
                conn.close()

    def counts(self) -> dict[str, int]:
        out = {s: 0 for s in VALID_STATUSES}
        out["total"] = 0
        out["actionable"] = 0
        out["queued_exec"] = 0
        out["queued_brainstorm"] = 0
        with self.db_lock:
            conn = self._connect()
            try:
                for r in conn.execute("SELECT status, mode, COUNT(*) AS n FROM bulletin_items GROUP BY status, mode"):
                    st = str(r["status"])
                    md = str(r["mode"])
                    n = int(r["n"])
                    if st in out:
                        out[st] += n
                    out["total"] += n
                    if st in ("open", "queued", "running", "brainstormed", "interrupted"):
                        out["actionable"] += n
                    if st == "queued" and md == "auto_exec":
                        out["queued_exec"] += n
                    if st == "queued" and md == "brainstorm":
                        out["queued_brainstorm"] += n
            finally:
                conn.close()
        return out

    def claim_next_queued(self, preferred_item_id: str | None = None) -> dict[str, Any] | None:
        return self.claim_next_eligible(
            busy_workspaces=set(),
            max_parallel=1,
            allow_concurrent_interactive=True,
            has_interactive_active=False,
            preferred_item_id=preferred_item_id,
        )

    def claim_next_eligible(
        self,
        *,
        busy_workspaces: set[str],
        max_parallel: int = 2,
        allow_concurrent_interactive: bool = True,
        has_interactive_active: bool = False,
        preferred_item_id: str | None = None,
    ) -> dict[str, Any] | None:
        now = utc_now()
        limit_par = max(1, min(4, int(max_parallel)))
        with self.db_lock:
            conn = self._connect()
            try:
                running_rows = conn.execute(
                    "SELECT id, mode, engine, workspace FROM bulletin_items WHERE status = 'running'"
                ).fetchall()
                if len(running_rows) >= limit_par:
                    return None

                locked_ws = {canonical_workspace(w) for w in busy_workspaces if w}
                for rr in running_rows:
                    if str(rr["mode"]) == "auto_exec" and str(rr["engine"]) != "rea":
                        locked_ws.add(canonical_workspace(rr["workspace"]))

                candidates = conn.execute(
                    """
                    SELECT * FROM bulletin_items
                    WHERE status = 'queued' AND mode IN ('auto_exec', 'brainstorm')
                    ORDER BY
                        CASE WHEN id = ? THEN 1 ELSE 0 END DESC,
                        CASE mode WHEN 'auto_exec' THEN 2 WHEN 'brainstorm' THEN 1 ELSE 0 END DESC,
                        CASE priority WHEN 'high' THEN 3 WHEN 'normal' THEN 2 ELSE 1 END DESC,
                        created_at ASC
                    """,
                    (preferred_item_id or "",),
                ).fetchall()

                chosen = None
                for cand in candidates:
                    cid = str(cand["id"])
                    mode = str(cand["mode"])
                    eng = str(cand["engine"])
                    is_mutating = mode == "auto_exec" and eng != "rea"
                    if has_interactive_active and not allow_concurrent_interactive:
                        if not bool(cand["run_concurrently"]) and cid != preferred_item_id:
                            continue
                    if is_mutating and canonical_workspace(cand["workspace"]) in locked_ws:
                        continue
                    chosen = cand
                    break

                if chosen is None:
                    return None

                item_id = str(chosen["id"])
                conn.execute(
                    """
                    UPDATE bulletin_items
                    SET status = 'running', started_at = ?, finished_at = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (now, now, item_id),
                )
                conn.commit()
                updated = conn.execute(
                    """
                    SELECT b.*,
                           (SELECT COUNT(*) FROM bulletin_comments c WHERE c.item_id = b.id) AS comment_count
                    FROM bulletin_items b WHERE b.id = ?
                    """,
                    (item_id,),
                ).fetchone()
                assert updated is not None
                item = self._hydrate(updated)
                crows = conn.execute(
                    "SELECT * FROM bulletin_comments WHERE item_id = ? ORDER BY created_at ASC",
                    (item_id,),
                ).fetchall()
                item["comments"] = [dict(c) for c in crows]
                return item
            finally:
                conn.close()

    def build_context_digest(
        self,
        workspace: str | None = None,
        limit: int = 8,
        max_chars: int = 1600,
    ) -> str:
        with self.db_lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT id, title, body, category, mode, status, priority,
                           integrate_if_fit, workspace, fit_score, fit_note
                    FROM bulletin_items
                    WHERE status IN ('open', 'queued', 'brainstormed')
                    ORDER BY
                        integrate_if_fit DESC,
                        CASE WHEN workspace = ? THEN 1 ELSE 0 END DESC,
                        CASE priority WHEN 'high' THEN 3 WHEN 'normal' THEN 2 ELSE 1 END DESC,
                        updated_at DESC
                    LIMIT ?
                    """,
                    (workspace or "", max(1, int(limit))),
                ).fetchall()
            finally:
                conn.close()

        if not rows:
            return ""

        lines: list[str] = [
            "Open Thought Fairies parked out-of-band (fold in ONLY if `fold-in=yes` and it cleanly fits the files/task you are already working on; otherwise leave parked). "
            f"To check newer items mid-task or mark one folded in: `python3 {CLI_HELPER_PATH} list --open` or `integrate <id> --summary \"...\"`.",
        ]
        total = len(lines[0])
        for r in rows:
            fold = "fold-in=yes" if r["integrate_if_fit"] else "fold-in=no"
            ws_name = Path(str(r["workspace"] or DEFAULT_WORKSPACE)).name or str(r["workspace"])
            body_snip = _summarize_markdown(str(r["body"] or ""), 130)
            fit_part = f" [fit:{r['fit_score']}]" if r["fit_score"] else ""
            entry = (
                f"- `{r['id']}` [{r['mode']}/{r['status']}|{r['priority']}|{r['category']}|{ws_name}|{fold}]{fit_part} "
                f"**{r['title']}**"
            )
            if body_snip:
                entry += f": {body_snip}"
            if total + len(entry) + 1 > max_chars:
                break
            lines.append(entry)
            total += len(entry) + 1
        return "\n".join(lines)


def build_brainstorm_prompt(item: dict[str, Any], comments: list[dict[str, Any]]) -> str:
    thread_lines: list[str] = []
    for c in comments[-10:]:
        thread_lines.append(f"- [{c.get('author')}/{c.get('kind')}] {str(c.get('content') or '')[:800]}")
    thread_block = ("\n\n### Existing Notes / Thread\n" + "\n".join(thread_lines)) if thread_lines else ""
    return (
        f"[Bulletin Board — IDLE BRAINSTORM MODE (READ-ONLY)]\n"
        f"Item ID: `{item['id']}` | Category: `{item['category']}` | Priority: `{item['priority']}`\n"
        f"Target Workspace: `{item['workspace']}`\n\n"
        f"### Thought Fairy\n"
        f"**{item['title']}**\n\n"
        f"{item.get('body') or '(No additional details provided.)'}"
        f"{thread_block}\n\n"
        f"### Instructions\n"
        f"- **STRICTLY READ-ONLY:** Do NOT modify files, create commits, or restart services. You may inspect the codebase to ground your design in live reality.\n"
        f"- Produce a concise, concrete brainstorm ready for out-of-band review covering:\n"
        f"  1. **Problem Framing & Ground Truth** (what exists today in the workspace)\n"
        f"  2. **2–3 Concrete Options** (pros, cons, rough effort, and your recommended pick)\n"
        f"  3. **Risks & Service Interactions** on `cachyos`\n"
        f"  4. **Open Questions / Decisions** needed before promoting this card to Auto-Execute\n"
    )


def build_auto_exec_prompt(
    item: dict[str, Any],
    comments: list[dict[str, Any]],
    *,
    allow_service_restart: bool = True,
) -> str:
    thread_lines: list[str] = []
    for c in comments[-12:]:
        thread_lines.append(f"- [{c.get('author')}/{c.get('kind')}] {str(c.get('content') or '')[:1200]}")
    thread_block = ("\n\n### Existing Notes / Prior Brainstorm\n" + "\n".join(thread_lines)) if thread_lines else ""
    restart_rule = (
        "- If you modify another managed service (e.g. `aios-cockpit.service`, `aios-mcp.service`), restart it cleanly via `sudo -n /usr/local/bin/aios-ctl daemon restart <unit>` ONLY AFTER syntax and smoke checks pass.\n"
        f"- **CRITICAL SELF-RESTART GUARD:** Do NOT run `aios-ctl daemon restart antigravity-web-console.service` directly (it would terminate this runner mid-turn). If you modify `antigravity-web-console`, verify with `smoke_check.py --static-only`, commit cleanly, and include the exact marker `{NEEDS_RESTART_MARKER}` on its own line in your final summary so the UI shows a 1-click Restart button."
        if allow_service_restart
        else f"- Do NOT restart systemd services automatically. After running static checks and committing cleanly, include `{NEEDS_RESTART_MARKER}` if a service restart is needed."
    )
    return (
        f"[Bulletin Board — UNATTENDED AUTO-EXECUTE MODE (PRE-APPROVED)]\n"
        f"The user explicitly flagged this Thought Fairy for automatic execution when idle with no further approval required.\n\n"
        f"Item ID: `{item['id']}` | Category: `{item['category']}` | Priority: `{item['priority']}`\n"
        f"Target Workspace: `{item['workspace']}`\n\n"
        f"### Request\n"
        f"**{item['title']}**\n\n"
        f"{item.get('body') or '(Execute based on title and codebase context.)'}"
        f"{thread_block}\n\n"
        f"### Execution & Hygiene Guardrails\n"
        f"- Inspect relevant files first, make clean minimal changes, and avoid destructive edits outside the target workspace.\n"
        f"- Never print or echo API keys, tokens, or passwords from `~/.config/aios/secrets.env` or `~/.config/antigravity-web-console/token`.\n"
        f"- Run syntax checks, relevant unit tests, and smoke checks before finishing.\n"
        f"- Commit clean changes in git if working inside a git repository.\n"
        f"{restart_rule}\n"
        f"- End with a concise **Result Summary** listing exact files changed, verification results, and any follow-up note.\n"
    )


class BulletinDispatcher:
    """Concurrent workspace-safe background queue runner & async fit triager for Thought Fairies."""

    def __init__(
        self,
        *,
        store: BulletinStore,
        get_active_conv_ids: Callable[[], list[str]],
        get_active_turns_info: Callable[[], list[dict[str, Any]]],
        run_board_turn: Callable[[dict[str, Any], str, bool, float], dict[str, Any]],
        cancel_conv: Callable[[str], bool],
        triage_fn: Callable[[list[dict[str, str]], str], str] | None = None,
        get_busy_interactive_workspaces: Callable[[], set[str]] | None = None,
        get_active_rea_runs: Callable[[], list[dict[str, Any]]] | None = None,
        poll_interval: float = 2.0,
    ) -> None:
        self.store = store
        self._get_active_conv_ids = get_active_conv_ids
        self._get_active_turns_info = get_active_turns_info
        self._run_board_turn = run_board_turn
        self._cancel_conv = cancel_conv
        self._triage_fn = triage_fn
        self._get_busy_interactive_workspaces = get_busy_interactive_workspaces
        self._get_active_rea_runs = get_active_rea_runs
        self._poll_interval = max(0.2, float(poll_interval))

        self._stop = threading.Event()
        self._wake = threading.Event()
        self._state_lock = threading.Lock()
        self._thread: threading.Thread | None = None

        self._last_interactive_finish_mono: float = 0.0
        self._running_items: dict[str, dict[str, Any]] = {}
        self._immediate_item_id: str | None = None
        self._cancelled_items: set[str] = set()

    def start(self) -> None:
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="bulletin-dispatcher", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        th = self._thread
        if th is not None and th.is_alive():
            th.join(timeout=3.0)

    def wake(self) -> None:
        self._wake.set()

    def notify_interactive_finished(self) -> None:
        with self._state_lock:
            self._last_interactive_finish_mono = time.monotonic()
        self._wake.set()

    def request_immediate_run(self, item_id: str) -> None:
        with self._state_lock:
            self._immediate_item_id = item_id
            self._last_interactive_finish_mono = 0.0
        self._wake.set()

    def is_board_conv(self, conv_id: str) -> bool:
        if not conv_id:
            return False
        with self._state_lock:
            return any(info.get("conv_id") == conv_id for info in self._running_items.values())

    def set_running_conv(self, item_id: str, conv_id: str) -> None:
        with self._state_lock:
            if item_id in self._running_items:
                self._running_items[item_id]["conv_id"] = conv_id

    def cancel_item(self, item_id: str) -> bool:
        conv_id = None
        with self._state_lock:
            info = self._running_items.get(item_id)
            if info is not None:
                self._cancelled_items.add(item_id)
                conv_id = info.get("conv_id")
        if conv_id:
            self._cancel_conv(str(conv_id))
            return True
        item = self.store.get_item(item_id, include_comments=False)
        if item and item.get("status") == "running" and item.get("linked_conv_id"):
            self._cancel_conv(str(item["linked_conv_id"]))
            self.store.update_item(item_id, {"status": "interrupted", "finished_at": utc_now()})
            return True
        return False

    def _grace_remaining(self, settings: dict[str, str]) -> float:
        with self._state_lock:
            if self._immediate_item_id:
                return 0.0
            last_fin = self._last_interactive_finish_mono
        if last_fin <= 0.0:
            return 0.0
        try:
            grace = max(0.0, float(settings.get("idle_grace_seconds", "15")))
        except ValueError:
            grace = 15.0
        rem = grace - (time.monotonic() - last_fin)
        return max(0.0, round(rem, 1))

    def _busy_workspaces(self) -> set[str]:
        busy: set[str] = set()
        if self._get_busy_interactive_workspaces is not None:
            try:
                busy.update(canonical_workspace(w) for w in self._get_busy_interactive_workspaces() if w)
            except Exception:
                pass
        with self._state_lock:
            for info in self._running_items.values():
                if info.get("mode") == "auto_exec" and info.get("engine") != "rea" and info.get("workspace"):
                    busy.add(canonical_workspace(str(info["workspace"])))
        return busy

    def status_snapshot(self) -> dict[str, Any]:
        settings = self.store.get_settings()
        counts = self.store.counts()
        active_convs = self._get_active_conv_ids()
        with self._state_lock:
            running_list = [
                {
                    "item_id": iid,
                    "conv_id": info.get("conv_id"),
                    "mode": info.get("mode"),
                    "engine": info.get("engine"),
                    "workspace": info.get("workspace"),
                    "elapsed_seconds": round(max(time.monotonic() - float(info.get("started_mono") or time.monotonic()), 0.0), 1),
                }
                for iid, info in self._running_items.items()
            ]
            board_conv_ids = {str(info.get("conv_id")) for info in self._running_items.values() if info.get("conv_id")}

        interactive_convs = [c for c in active_convs if c not in board_conv_ids]
        active_rea_runs: list[dict[str, Any]] = []
        if self._get_active_rea_runs is not None:
            try:
                active_rea_runs = list(self._get_active_rea_runs())
            except Exception:
                active_rea_runs = []

        enabled = settings.get("dispatcher_enabled", "1") == "1"
        concurrency_mode = _clean_enum(settings.get("concurrency_mode"), VALID_CONCURRENCY_MODES, "concurrent_safe")
        try:
            max_parallel = max(1, min(4, int(settings.get("max_parallel_board_tasks", "2"))))
        except ValueError:
            max_parallel = 2
        queued_total = counts.get("queued", 0)
        grace_rem = self._grace_remaining(settings) if concurrency_mode == "idle_only" else 0.0

        first_running = running_list[0] if running_list else None
        if running_list:
            state = "running"
        elif not enabled:
            state = "paused"
        elif interactive_convs and concurrency_mode == "idle_only":
            state = "busy_interactive"
        elif queued_total > 0 and grace_rem > 0:
            state = "grace_cooldown"
        else:
            state = "idle"

        return {
            "state": state,
            "dispatcher_enabled": enabled,
            "concurrency_mode": concurrency_mode,
            "max_parallel": max_parallel,
            "running_item_id": first_running["item_id"] if first_running else None,
            "running_conv_id": first_running["conv_id"] if first_running else None,
            "running_items": running_list,
            "busy_workspaces": sorted(self._busy_workspaces()),
            "active_interactive_count": len(interactive_convs),
            "active_rea_count": len(active_rea_runs),
            "active_rea_runs": active_rea_runs,
            "grace_remaining_seconds": grace_rem if state == "grace_cooldown" else 0.0,
            "queued_count": queued_total,
            "counts": counts,
            "settings": settings,
        }

    def trigger_async_fit_triage(self, item_id: str) -> bool:
        if self._triage_fn is None:
            return False
        settings = self.store.get_settings()
        if settings.get("auto_triage_enabled", "1") != "1":
            return False
        active_turns = self._get_active_turns_info()
        if not active_turns:
            return False
        item = self.store.get_item(item_id, include_comments=False)
        if not item or not item.get("integrate_if_fit"):
            return False

        route = settings.get("auto_triage_route", "grok-fast")

        def _worker() -> None:
            try:
                active_desc = "\n".join(
                    f"- conv={t.get('conv_id')} | title={t.get('title')} | workspace={t.get('workspace')} | phase={t.get('phase')} | detail={t.get('detail')}"
                    for t in active_turns[:4]
                )
                messages = [
                    {
                        "role": "system",
                        "content": (
                            "You are a fast asynchronous triage assistant for the AI_OS Bulletin Board. "
                            "Given currently running agent task(s) and a newly posted Thought Fairy idea, "
                            "reply ONLY with strict JSON: {\"fit_score\": \"high\"|\"medium\"|\"low\", \"fit_note\": \"<=160 char concrete reason\"}. "
                            "Use 'high' ONLY if the idea directly touches the same files/component/goal as an active task."
                        ),
                    },
                    {
                        "role": "user",
                        "content": (
                            f"Active running task(s):\n{active_desc}\n\n"
                            f"New Thought Fairy ({item['id']}):\n"
                            f"Title: {item['title']}\n"
                            f"Category: {item['category']} | Workspace: {item['workspace']}\n"
                            f"Details: {str(item.get('body') or '')[:1200]}"
                        ),
                    },
                ]
                raw = self._triage_fn(messages, route)
                m = re.search(r"\{.*\}", raw or "", re.S)
                if not m:
                    return
                parsed = json.loads(m.group(0))
                score = str(parsed.get("fit_score") or "").strip().lower()
                note = str(parsed.get("fit_note") or "").strip()[:300]
                if score not in ("high", "medium", "low") or not note:
                    return
                fit_conv = str(active_turns[0].get("conv_id") or "")
                self.store.update_item(
                    item_id,
                    {"fit_score": score, "fit_note": note, "fit_conv_id": fit_conv or None},
                )
                self.store.add_comment(
                    item_id,
                    author="ai",
                    kind="triage",
                    content=f"**Async Fit Triage ({score.upper()}):** {note}",
                )
            except Exception:
                pass

        threading.Thread(target=_worker, name=f"triage-{item_id}", daemon=True).start()
        return True

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=self._poll_interval)
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                self._tick()
            except Exception:
                pass

    def _tick(self) -> None:
        settings = self.store.get_settings()
        if settings.get("dispatcher_enabled", "1") != "1":
            return

        concurrency_mode = _clean_enum(settings.get("concurrency_mode"), VALID_CONCURRENCY_MODES, "concurrent_safe")
        try:
            max_parallel = max(1, min(4, int(settings.get("max_parallel_board_tasks", "2"))))
        except ValueError:
            max_parallel = 2

        with self._state_lock:
            board_conv_ids = {str(info.get("conv_id")) for info in self._running_items.values() if info.get("conv_id")}
        interactive_convs = [c for c in self._get_active_conv_ids() if c not in board_conv_ids]
        has_interactive = bool(interactive_convs)

        if concurrency_mode == "idle_only" and not has_interactive and self._grace_remaining(settings) > 0.0:
            return

        allow_concurrent = concurrency_mode == "concurrent_safe"

        while not self._stop.is_set():
            with self._state_lock:
                if len(self._running_items) >= max_parallel:
                    break
                preferred = self._immediate_item_id
                self._immediate_item_id = None

            busy_ws = self._busy_workspaces()
            item = self.store.claim_next_eligible(
                busy_workspaces=busy_ws,
                max_parallel=max_parallel,
                allow_concurrent_interactive=allow_concurrent,
                has_interactive_active=has_interactive,
                preferred_item_id=preferred,
            )
            if item is None:
                break

            item_id = str(item["id"])
            with self._state_lock:
                self._running_items[item_id] = {
                    "conv_id": None,
                    "mode": str(item.get("mode") or "review"),
                    "engine": str(item.get("engine") or "agy"),
                    "workspace": canonical_workspace(item.get("workspace")),
                    "started_mono": time.monotonic(),
                }
                self._cancelled_items.discard(item_id)

            th = threading.Thread(
                target=self._worker_entry,
                args=(item, settings),
                name=f"board-worker-{item_id}",
                daemon=True,
            )
            th.start()

    def _worker_entry(self, item: dict[str, Any], settings: dict[str, str]) -> None:
        item_id = str(item["id"])
        try:
            self._execute_claimed_item(item, settings)
        finally:
            with self._state_lock:
                self._running_items.pop(item_id, None)
                self._cancelled_items.discard(item_id)
            self._wake.set()

    def _execute_claimed_item(self, item: dict[str, Any], settings: dict[str, str]) -> None:
        item_id = str(item["id"])
        mode = str(item.get("mode") or "review")
        comments = list(item.get("comments") or [])
        allow_restart = settings.get("allow_service_restart", "1") == "1"
        try:
            timeout_sec = max(60.0, float(settings.get("max_task_minutes", "20")) * 60.0)
        except ValueError:
            timeout_sec = 1200.0

        if mode == "brainstorm":
            prompt = build_brainstorm_prompt(item, comments)
            is_auto_exec = False
        else:
            prompt = build_auto_exec_prompt(item, comments, allow_service_restart=allow_restart)
            is_auto_exec = True

        try:
            res = self._run_board_turn(item, prompt, is_auto_exec, timeout_sec)
        except Exception as exc:
            res = {"ok": False, "status": "error", "content": "", "error": str(exc), "conv_id": None}

        with self._state_lock:
            was_cancelled = item_id in self._cancelled_items

        conv_id = res.get("conv_id")
        content = str(res.get("content") or "").strip()
        err_msg = str(res.get("error") or "").strip()
        turn_status = str(res.get("status") or ("done" if res.get("ok") else "error")).lower()
        needs_restart = NEEDS_RESTART_MARKER in content
        now = utc_now()

        if was_cancelled or turn_status == "cancelled":
            final_status = "interrupted"
            summary = "Execution cancelled by user."
            comment_kind = "execution" if is_auto_exec else "brainstorm"
            comment_body = content or summary
        elif res.get("ok") and turn_status in ("done", "success", "gated"):
            final_status = "done" if is_auto_exec else "brainstormed"
            summary = _summarize_markdown(content, 480) or (
                "Completed unattended execution." if is_auto_exec else "Brainstorm ready for review."
            )
            comment_kind = "execution" if is_auto_exec else "brainstorm"
            comment_body = content.replace(NEEDS_RESTART_MARKER, "").strip() or summary
        else:
            final_status = "failed"
            summary = _summarize_markdown(err_msg or content or f"Turn finished with status: {turn_status}", 480)
            comment_kind = "execution" if is_auto_exec else "brainstorm"
            comment_body = f"**Failed ({turn_status}):**\n\n{content or err_msg or 'No output captured.'}"

        patch: dict[str, Any] = {
            "status": final_status,
            "result_summary": summary,
            "finished_at": now,
            "needs_restart": needs_restart,
        }
        if conv_id:
            patch["linked_conv_id"] = str(conv_id)
        if res.get("rea_run_id"):
            patch["rea_run_id"] = str(res["rea_run_id"])
        if res.get("rea_gate_id"):
            patch["rea_gate_id"] = str(res["rea_gate_id"])

        self.store.update_item(item_id, patch)
        self.store.add_comment(item_id, author="ai", kind=comment_kind, content=comment_body)
