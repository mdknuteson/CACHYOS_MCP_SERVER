#!/usr/bin/env python3
"""Unit and HTTP integration tests for the AI Cockpit Bulletin Board (Thought Fairies)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from bulletin import (
    NEEDS_RESTART_MARKER,
    BulletinDispatcher,
    BulletinStore,
    build_auto_exec_prompt,
    build_brainstorm_prompt,
)


class TestBulletinStoreAndDispatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test_console.db"
        self.store = BulletinStore(self.db_path, threading.Lock())
        self.store.init_schema()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_crud_mode_sync_and_filters(self) -> None:
        c1 = self.store.create_item({"title": "Park review idea", "body": "Think about layout", "mode": "review"})
        self.assertEqual(c1["status"], "open")
        self.assertFalse(c1["auto_execute"])
        self.assertTrue(c1["integrate_if_fit"])

        c2 = self.store.create_item({"title": "Recurring bug fix", "auto_execute": True, "priority": "high"})
        self.assertEqual(c2["mode"], "auto_exec")
        self.assertEqual(c2["status"], "queued")
        self.assertTrue(c2["auto_execute"])

        c3 = self.store.create_item({"title": "Brainstorm voice UI", "mode": "brainstorm", "priority": "low"})
        self.assertEqual(c3["mode"], "brainstorm")
        self.assertEqual(c3["status"], "queued")

        # Promote c1 -> auto_exec flips status to queued
        c1_up = self.store.update_item(c1["id"], {"auto_execute": True})
        assert c1_up is not None
        self.assertEqual(c1_up["mode"], "auto_exec")
        self.assertEqual(c1_up["status"], "queued")

        # Demote c1 -> review flips queued back to open
        c1_back = self.store.update_item(c1["id"], {"mode": "review"})
        assert c1_back is not None
        self.assertEqual(c1_back["status"], "open")
        self.assertFalse(c1_back["auto_execute"])

        # Comment and search
        cm = self.store.add_comment(c1["id"], "user", "Let us review this tonight", "note")
        assert cm is not None
        fetched = self.store.get_item(c1["id"])
        assert fetched is not None
        self.assertEqual(len(fetched["comments"]), 1)
        self.assertEqual(len(self.store.list_items(q="voice")), 1)
        self.assertEqual(self.store.counts()["queued_exec"], 1)
        self.assertEqual(self.store.counts()["queued_brainstorm"], 1)

    def test_scheduling_order_and_context_digest(self) -> None:
        b_high = self.store.create_item({"title": "Brainstorm High", "mode": "brainstorm", "priority": "high"})
        e_low = self.store.create_item({"title": "Exec Low", "mode": "auto_exec", "priority": "low"})
        e_high = self.store.create_item({"title": "Exec High", "mode": "auto_exec", "priority": "high"})

        # Digest includes open/queued items within cap
        digest = self.store.build_context_digest(max_chars=1200)
        self.assertIn(e_high["id"], digest)
        self.assertIn("bulletin_cli.py", digest)
        self.assertLessEqual(len(digest), 1200)

        # Claim order: auto_exec high -> auto_exec low -> brainstorm high
        first = self.store.claim_next_queued()
        assert first is not None
        self.assertEqual(first["id"], e_high["id"])
        # While one is running, cannot claim a second concurrently
        self.assertIsNone(self.store.claim_next_queued())

        self.store.update_item(e_high["id"], {"status": "done"})
        second = self.store.claim_next_queued()
        assert second is not None
        self.assertEqual(second["id"], e_low["id"])
        self.store.update_item(e_low["id"], {"status": "done"})

        third = self.store.claim_next_queued()
        assert third is not None
        self.assertEqual(third["id"], b_high["id"])

    def test_crash_recovery(self) -> None:
        item = self.store.create_item({"title": "In flight", "mode": "auto_exec"})
        claimed = self.store.claim_next_queued()
        assert claimed is not None and claimed["status"] == "running"
        recovered = self.store.recover_interrupted_items()
        self.assertEqual(recovered, [item["id"]])
        after = self.store.get_item(item["id"])
        assert after is not None
        self.assertEqual(after["status"], "interrupted")
        self.assertEqual(len(after["comments"]), 1)
        self.assertIn("server restart", after["comments"][0]["content"])

    def test_dispatcher_idle_gate_brainstorm_and_auto_exec(self) -> None:
        self.store.update_settings({"idle_grace_seconds": 0, "dispatcher_enabled": True, "concurrency_mode": "idle_only", "max_parallel_board_tasks": 1})
        active_convs: list[str] = ["interactive-1"]
        runs: list[tuple[str, bool]] = []

        def fake_run(item: dict, prompt: str, is_auto_exec: bool, timeout_sec: float) -> dict:
            runs.append((item["id"], is_auto_exec))
            if is_auto_exec:
                self.assertIn("UNATTENDED AUTO-EXECUTE MODE", prompt)
                return {
                    "ok": True,
                    "status": "done",
                    "conv_id": f"conv-{item['id']}",
                    "content": f"Fixed it cleanly.\n{NEEDS_RESTART_MARKER}",
                }
            self.assertIn("STRICTLY READ-ONLY", prompt)
            return {
                "ok": True,
                "status": "done",
                "conv_id": f"conv-{item['id']}",
                "content": "## Option A\nDo X.\n## Option B\nDo Y.",
            }

        disp = BulletinDispatcher(
            store=self.store,
            get_active_conv_ids=lambda: list(active_convs),
            get_active_turns_info=lambda: [{"conv_id": "interactive-1", "title": "UI Work", "workspace": "/tmp", "phase": "thinking", "detail": "editing"}],
            run_board_turn=fake_run,
            cancel_conv=lambda _cid: True,
            triage_fn=lambda _msgs, _route: '{"fit_score":"high","fit_note":"Touches same UI module."}',
            poll_interval=0.1,
        )
        disp.start()
        try:
            it_review = self.store.create_item({"title": "Triage me", "mode": "review"})
            self.assertTrue(disp.trigger_async_fit_triage(it_review["id"]))

            it_exec = self.store.create_item({"title": "Auto fix", "mode": "auto_exec", "priority": "high"})
            it_brain = self.store.create_item({"title": "Brainstorm me", "mode": "brainstorm"})
            disp.wake()
            time.sleep(0.35)

            # Still blocked while interactive turn is active
            self.assertEqual(runs, [])
            self.assertEqual(disp.status_snapshot()["state"], "busy_interactive")

            # Async triage populated fit badge without interrupting
            triaged = self.store.get_item(it_review["id"])
            assert triaged is not None
            self.assertEqual(triaged["fit_score"], "high")
            self.assertIn("same UI module", triaged["fit_note"])

            # Interactive turn ends -> dispatcher runs auto_exec then brainstorm
            active_convs.clear()
            disp.notify_interactive_finished()

            deadline = time.time() + 4.0
            while len(runs) < 2 and time.time() < deadline:
                time.sleep(0.05)
            time.sleep(0.2)

            self.assertEqual(runs, [(it_exec["id"], True), (it_brain["id"], False)])
            done_exec = self.store.get_item(it_exec["id"])
            done_brain = self.store.get_item(it_brain["id"])
            assert done_exec is not None and done_brain is not None
            self.assertEqual(done_exec["status"], "done")
            self.assertTrue(done_exec["needs_restart"])
            self.assertNotIn(NEEDS_RESTART_MARKER, done_exec["comments"][-1]["content"])
            self.assertEqual(done_brain["status"], "brainstormed")
            self.assertIn("Option A", done_brain["comments"][-1]["content"])
        finally:
            disp.stop()

    def test_prompts_contain_guardrails(self) -> None:
        item = self.store.create_item({"title": "Fix widget", "body": "Details", "mode": "auto_exec"})
        bp = build_brainstorm_prompt(item, [])
        ep = build_auto_exec_prompt(item, [], allow_service_restart=True)
        self.assertIn("STRICTLY READ-ONLY", bp)
        self.assertIn(NEEDS_RESTART_MARKER, ep)
        self.assertIn("aios-ctl", ep)

    def test_concurrent_different_workspaces_and_same_workspace_mutex(self) -> None:
        ws_a = Path(self.tmp.name) / "repo_a"
        ws_b = Path(self.tmp.name) / "repo_b"
        ws_a.mkdir()
        ws_b.mkdir()
        self.store.update_settings({"concurrency_mode": "concurrent_safe", "max_parallel_board_tasks": 2, "idle_grace_seconds": 0})

        lock = threading.Lock()
        active_now: set[str] = set()
        max_parallel_seen = 0
        same_ws_overlap = False
        active_ws: dict[str, int] = {}

        def slow_run(item: dict, _prompt: str, _is_ae: bool, _t: float) -> dict:
            nonlocal max_parallel_seen, same_ws_overlap
            ws = os.path.realpath(item["workspace"])
            with lock:
                active_now.add(item["id"])
                max_parallel_seen = max(max_parallel_seen, len(active_now))
                active_ws[ws] = active_ws.get(ws, 0) + 1
                if active_ws[ws] > 1:
                    same_ws_overlap = True
            time.sleep(0.25)
            with lock:
                active_now.discard(item["id"])
                active_ws[ws] -= 1
            return {"ok": True, "status": "done", "conv_id": f"c-{item['id']}", "content": "ok"}

        disp = BulletinDispatcher(
            store=self.store,
            get_active_conv_ids=lambda: [],
            get_active_turns_info=lambda: [],
            run_board_turn=slow_run,
            cancel_conv=lambda _c: True,
            poll_interval=0.05,
        )
        disp.start()
        try:
            a1 = self.store.create_item({"title": "A1", "mode": "auto_exec", "workspace": str(ws_a)})
            a2 = self.store.create_item({"title": "A2", "mode": "auto_exec", "workspace": str(ws_a)})
            b1 = self.store.create_item({"title": "B1", "mode": "auto_exec", "workspace": str(ws_b)})
            disp.wake()
            deadline = time.time() + 4.0
            while time.time() < deadline:
                sts = [self.store.get_item(x["id"], include_comments=False)["status"] for x in (a1, a2, b1)]
                if all(s == "done" for s in sts):
                    break
                time.sleep(0.05)
            self.assertEqual([self.store.get_item(x["id"], include_comments=False)["status"] for x in (a1, a2, b1)], ["done", "done", "done"])
            self.assertEqual(max_parallel_seen, 2, "Different workspaces should execute concurrently")
            self.assertFalse(same_ws_overlap, "Same workspace writes must never overlap")
        finally:
            disp.stop()

    def test_concurrent_with_interactive_and_rea_telemetry(self) -> None:
        ws_a = Path(self.tmp.name) / "ws_interactive"
        ws_b = Path(self.tmp.name) / "ws_free"
        ws_a.mkdir()
        ws_b.mkdir()
        self.store.update_settings({"concurrency_mode": "concurrent_safe", "max_parallel_board_tasks": 2, "idle_grace_seconds": 0})

        busy_interactive = {os.path.realpath(str(ws_a))}
        completed: list[str] = []

        def quick_run(item: dict, _p: str, _ae: bool, _t: float) -> dict:
            completed.append(item["id"])
            return {"ok": True, "status": "done", "conv_id": f"c-{item['id']}", "content": "done", "rea_run_id": "rea_test123"}

        disp = BulletinDispatcher(
            store=self.store,
            get_active_conv_ids=lambda: ["interactive-1"] if busy_interactive else [],
            get_active_turns_info=lambda: [],
            run_board_turn=quick_run,
            cancel_conv=lambda _c: True,
            get_busy_interactive_workspaces=lambda: set(busy_interactive),
            get_active_rea_runs=lambda: [{"run_id": "rea_live1", "class": "quick.chat", "trait": "local", "created_at": "now"}],
            poll_interval=0.05,
        )
        disp.start()
        try:
            blocked_a = self.store.create_item({"title": "Edit A", "mode": "auto_exec", "workspace": str(ws_a)})
            free_b = self.store.create_item({"title": "Edit B", "mode": "auto_exec", "workspace": str(ws_b)})
            brain_rea = self.store.create_item({"title": "Brainstorm via REA", "mode": "brainstorm", "engine": "rea", "workspace": str(ws_a)})
            disp.wake()

            deadline = time.time() + 3.0
            while len(completed) < 2 and time.time() < deadline:
                time.sleep(0.05)
            time.sleep(0.15)

            # Free workspace + read-only REA brainstorm ran concurrently while ws_a auto_exec stayed queued!
            self.assertIn(free_b["id"], completed)
            self.assertIn(brain_rea["id"], completed)
            self.assertNotIn(blocked_a["id"], completed)
            snap = disp.status_snapshot()
            self.assertEqual(snap["active_rea_count"], 1)
            self.assertEqual(self.store.get_item(brain_rea["id"], include_comments=False)["rea_run_id"], "rea_test123")

            # Release interactive workspace lock -> blocked_a executes immediately
            busy_interactive.clear()
            disp.notify_interactive_finished()
            deadline = time.time() + 3.0
            while blocked_a["id"] not in completed and time.time() < deadline:
                time.sleep(0.05)
            self.assertIn(blocked_a["id"], completed)
        finally:
            disp.stop()


class TestBulletinHttpAndCli(unittest.TestCase):
    def setUp(self) -> None:
        import server as srv

        self.srv = srv
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_db = srv.DB_PATH
        self.orig_store = srv.BULLETIN_STORE
        self.orig_disp = srv.BULLETIN_DISPATCHER

        srv.DB_PATH = Path(self.tmp.name) / "http_console.db"
        srv.BULLETIN_STORE = BulletinStore(srv.DB_PATH, srv.DB_LOCK)
        srv.BULLETIN_DISPATCHER = BulletinDispatcher(
            store=srv.BULLETIN_STORE,
            get_active_conv_ids=lambda: [],
            get_active_turns_info=lambda: [],
            run_board_turn=lambda item, _p, is_ae, _t: {
                "ok": True,
                "status": "done",
                "conv_id": "conv-mock",
                "content": "Mock ok",
            },
            cancel_conv=lambda _c: True,
            triage_fn=None,
            poll_interval=0.2,
        )
        srv.init_db()
        srv.BULLETIN_STORE.update_settings({"dispatcher_enabled": False})

        self.httpd = srv.ReusableThreadingHTTPServer(("127.0.0.1", 0), srv.ConsoleHandler)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.headers = {"Authorization": f"Bearer {srv.AUTH_TOKEN}"}
        self.th = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.th.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.srv.DB_PATH = self.orig_db
        self.srv.BULLETIN_STORE = self.orig_store
        self.srv.BULLETIN_DISPATCHER = self.orig_disp
        self.tmp.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None, auth: bool = True) -> tuple[int, dict]:
        headers = dict(self.headers) if auth else {}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(f"{self.base}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_http_endpoints_and_cli_e2e(self) -> None:
        # /board serves UI
        with urllib.request.urlopen(f"{self.base}/board", timeout=5) as r:
            html = r.read().decode("utf-8")
            self.assertEqual(r.status, 200)
            self.assertIn("view-board", html)
            self.assertIn("fairyDrawer", html)

        # Unauth rejected
        code, _ = self._req("GET", "/api/board/items", auth=False)
        self.assertEqual(code, 401)

        # CRUD + Comments + Actions
        code, created = self._req("POST", "/api/board/items", {"title": "HTTP Thought Fairy", "body": "Test body"})
        self.assertEqual(code, 201)
        item_id = created["item"]["id"]

        code, listed = self._req("GET", "/api/board/items?status=active")
        self.assertEqual(code, 200)
        self.assertEqual(len(listed["items"]), 1)

        code, cm = self._req("POST", f"/api/board/items/{item_id}/comments", {"content": "Looks good"})
        self.assertEqual(code, 201)

        code, act = self._req("POST", f"/api/board/items/{item_id}/action", {"action": "queue_exec"})
        self.assertEqual(code, 200)
        self.assertEqual(act["item"]["mode"], "auto_exec")
        self.assertEqual(act["item"]["status"], "queued")

        # CLI end-to-end against live ephemeral server
        env = os.environ.copy()
        env["AGY_CONSOLE_BASE"] = self.base
        env["AGY_CONSOLE_TOKEN"] = self.srv.AUTH_TOKEN
        p = subprocess.run(
            [sys.executable, str(APP_DIR / "bulletin_cli.py"), "integrate", item_id, "--summary", "Folded via CLI"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        res = json.loads(p.stdout)
        self.assertEqual(res["item"]["status"], "integrated")

        code, _ = self._req("DELETE", f"/api/board/items/{item_id}")
        self.assertEqual(code, 200)


if __name__ == "__main__":
    unittest.main()
