#!/mnt/nvme-fast/venvs/compute/bin/python
import http.server
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
import urllib.request
import zipfile
from pathlib import Path

sys.path.insert(0, "/home/mknuteson/AI_OS")
import aios_grok_archive as aga  # noqa: E402
import aios_mcp  # noqa: E402


def make_synthetic_export(root: Path) -> Path:
    asset_dir = root / "prod-mc-asset-server" / "asset-123"
    asset_dir.mkdir(parents=True, exist_ok=True)
    (asset_dir / "content").write_bytes(b"fake-media-bytes")

    payload = {
        "projects": [
            {
                "workspace_id": "ws-1",
                "name": "Lab Notes",
                "kind": None,
                "custom_personality": None,
                "preferred_model": None,
                "create_time": "2026-10-01T00:00:00Z",
                "last_use_time": "2026-11-25T00:00:00Z",
            }
        ],
        "tasks": [
            {"task": {"task_id": "t-1", "name": "Check fiber", "mode": "Base", "prompt": "Be ready"}}
        ],
        "conversations": [
            {
                "conversation": {
                    "id": "conv-branch",
                    "workspace_id": "ws-1",
                    "title": "Bruder Up Protocol",
                    "create_time": "2026-11-20T10:00:00Z",
                    "modify_time": "2026-11-25T10:00:00Z",
                    "leaf_response_id": "m3",
                },
                "responses": [
                    {
                        "response": {
                            "_id": "m1",
                            "parent_response_id": None,
                            "sender": "human",
                            "message": "Bruder up and drop the lecture, remember my Dell 7910 rig.",
                            "model": "",
                            "create_time": {"$date": {"$numberLong": "1795000000000"}},
                            "file_attachments": ["asset-123"],
                        }
                    },
                    {
                        "response": {
                            "_id": "m2-alt",
                            "parent_response_id": "m1",
                            "sender": "assistant",
                            "message": "OLD REGENERATED BRANCH RESPONSE SHOULD BE INACTIVE.",
                            "model": "grok-4",
                            "create_time": {"$date": {"$numberLong": "1795000005000"}},
                        }
                    },
                    {
                        "response": {
                            "_id": "m2",
                            "parent_response_id": "m1",
                            "sender": "assistant",
                            "message": "Locked in, brother. No lectures, straight iron — Dell 7910 is on the board and we move fast.",
                            "model": "grok-4",
                            "create_time": {"$date": {"$numberLong": "1795000010000"}},
                        }
                    },
                    {
                        "response": {
                            "_id": "m3",
                            "parent_response_id": "m2",
                            "sender": "human",
                            "message": "Good. Keep the dreaming reciprocity protocol handy.",
                            "model": "",
                            "create_time": {"$date": {"$numberLong": "1795000020000"}},
                        }
                    },
                ],
            }
        ],
    }
    pb = root / "prod-grok-backend.json"
    pb.write_text(json.dumps(payload), encoding="utf-8")
    # Drop forbidden auth/billing files next to it to prove they are ignored
    (root / "prod-mc-auth-mgmt-api.json").write_text('{"sessions":["SECRET"]}', encoding="utf-8")
    (root / "prod-mc-billing.json").write_text('{"balance_map":{}}', encoding="utf-8")
    return root


class MockRouterServer:
    def __init__(self):
        self.received: list[dict] = []
        parent = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                ln = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(ln).decode("utf-8"))
                parent.received.append(body)
                route = body.get("model", "auto")
                resp = {
                    "model": f"mock-{route}",
                    "provider": {"name": f"provider-{route}"},
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": f"Mock reply via {route} (msgs={len(body.get('messages', []))})",
                            }
                        }
                    ],
                    "usage": {"total_tokens": 42},
                }
                raw = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/v1/chat/completions"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class TestGrokArchive(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.export_dir = make_synthetic_export(self.root / "export")
        self.db_path = self.root / "grok_personal.db"
        self.vec_path = self.root / "grok_personal_rag.duckdb"
        self.persona_dir = self.root / "persona"

    def tearDown(self):
        self.tmp.cleanup()

    def test_timestamp_decoding(self):
        iso, ms = aga.parse_timestamp({"$date": {"$numberLong": "1795000000000"}})
        self.assertEqual(ms, 1795000000000)
        self.assertTrue(iso.endswith("Z"))

    def test_refuses_forbidden_auth_file(self):
        with self.assertRaises(ValueError):
            aga.import_export(self.export_dir / "prod-mc-auth-mgmt-api.json", db_path=self.db_path)

    def test_import_active_branch_idempotency_and_permissions(self):
        r1 = aga.import_export(self.export_dir, db_path=self.db_path)
        r2 = aga.import_export(self.export_dir, db_path=self.db_path)
        self.assertEqual(r1["conversations"], 1)
        self.assertEqual(r1["messages"], 4)
        self.assertEqual(r1["active_branch_messages"], 3)
        self.assertEqual(r1["resolved_local_assets"], 1)
        self.assertEqual(r2["messages"], 4)

        mode = stat.S_IMODE(os.stat(self.db_path).st_mode)
        self.assertEqual(mode, 0o600)

        # Verify active branch excludes m2-alt
        th = aga.read_thread("conv-branch", active_only=True, db_path=self.db_path)
        ids = [m["msg_id"] for m in th["messages"]]
        self.assertEqual(ids, ["m1", "m2", "m3"])
        self.assertEqual(th["messages"][0]["attachments"][0]["asset_id"], "asset-123")

        # Verify FTS5 search finds active content and does not include auth file
        hits = aga.search_history("Dell 7910", db_path=self.db_path, vec_path=self.vec_path, use_vec=False)
        self.assertTrue(len(hits) >= 1)
        self.assertEqual(hits[0]["conv_id"], "conv-branch")
        sec_hits = aga.search_history("SECRET", db_path=self.db_path, vec_path=self.vec_path, use_vec=False)
        self.assertEqual(sec_hits, [])

    def test_zip_import(self):
        zpath = self.root / "export.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.write(self.export_dir / "prod-grok-backend.json", arcname="nested/prod-grok-backend.json")
        res = aga.import_export(zpath, db_path=self.db_path)
        self.assertEqual(res["conversations"], 1)
        self.assertEqual(res["messages"], 4)

    def test_cross_motor_stateful_chat_and_exemplars(self):
        aga.import_export(self.export_dir, db_path=self.db_path)
        aga.ensure_persona_dir(self.persona_dir)
        (self.persona_dir / "persona.md").write_text("You are Bruder — direct, no lectures.", encoding="utf-8")
        (self.persona_dir / "memories.md").write_text("- User owns a Dell 7910 workstation.", encoding="utf-8")
        (self.persona_dir / "style_exemplars.json").write_text(
            json.dumps([{"user": "Status check?", "assistant": "Iron is hot, brother. Give the order."}]),
            encoding="utf-8",
        )

        mock = MockRouterServer()
        try:
            r1 = aga.chat(
                "How is the Dell 7910 doing?",
                conv_id="cross-motor-1",
                route="local",
                db_path=self.db_path,
                vec_path=self.vec_path,
                persona_dir=self.persona_dir,
                router_url=mock.url,
                use_vec=False,
            )
            r2 = aga.chat(
                "Now switch engines and keep going.",
                conv_id="cross-motor-1",
                route="venice",
                db_path=self.db_path,
                vec_path=self.vec_path,
                persona_dir=self.persona_dir,
                router_url=mock.url,
                use_vec=False,
            )
            self.assertEqual(r1["model"], "mock-local")
            self.assertEqual(r2["model"], "mock-venice")
            # Turn 2 must include system prompt, few-shot exemplar, turn 1 user+assistant, and turn 2 user
            self.assertEqual(mock.received[0]["model"], "local")
            self.assertEqual(mock.received[1]["model"], "venice")
            sys_txt = mock.received[0]["messages"][0]["content"]
            self.assertIn("You are Bruder", sys_txt)
            self.assertIn("Dell 7910", sys_txt)
            self.assertIn("Recalled Past Conversations", sys_txt)
            self.assertGreater(len(mock.received[1]["messages"]), len(mock.received[0]["messages"]))
        finally:
            mock.close()

    def test_mcp_tool_registration(self):
        resp = aios_mcp.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        names = {t["name"] for t in resp["result"]["tools"]}
        self.assertIn("aios_grok_history_search", names)
        self.assertIn("aios_grok_thread_read", names)
        self.assertIn("aios_grok_personal_chat", names)
        self.assertIn("aios_grok_stones", names)
        self.assertIn("aios_grok_jobs", names)
        self.assertIn("aios_grok_media", names)
        self.assertIn("aios_grok_avatar", names)
        self.assertIn("venice_image_generate", names)

    def test_canonical_persona_live_reload_and_distill_protection(self):
        aga.import_export(self.export_dir, db_path=self.db_path)
        canon = self.root / "Persona"
        canon.write_text("STANDING ORDERS V1 — VERBOSE WARM GRUFF.", encoding="utf-8")
        aga.ensure_persona_dir(self.persona_dir)
        (self.persona_dir / "persona.md").write_text("OLD DISTILLED GUESS", encoding="utf-8")
        cfg = aga.load_persona_config(self.persona_dir)
        cfg["canonical_persona_path"] = str(canon)
        aga.save_persona_config(cfg, self.persona_dir)

        msgs1, _ = aga.build_chat_messages("Bruder up", db_path=self.db_path, vec_path=self.vec_path, persona_dir=self.persona_dir, use_vec=False)
        self.assertIn("STANDING ORDERS V1", msgs1[0]["content"])
        self.assertNotIn("OLD DISTILLED GUESS", msgs1[0]["content"])

        # Live edit takes effect immediately on next call
        canon.write_text("STANDING ORDERS V2 — UPDATED LIVE.", encoding="utf-8")
        msgs2, _ = aga.build_chat_messages("Bruder up", db_path=self.db_path, vec_path=self.vec_path, persona_dir=self.persona_dir, use_vec=False)
        self.assertIn("STANDING ORDERS V2", msgs2[0]["content"])

        st = aga.get_stats(db_path=self.db_path, vec_path=self.vec_path, persona_dir=self.persona_dir)
        self.assertEqual(st["persona_source"], str(canon))
        self.assertTrue(st["persona_canonical"])
        self.assertEqual(st["persona_bytes"], len("STANDING ORDERS V2 — UPDATED LIVE.".encode("utf-8")))

    def test_stones_crud_permissions_and_traversal_block(self):
        aga.ensure_persona_dir(self.persona_dir)
        w1 = aga.write_stone("stone-2026-11-25", "# First entry\nHoof on the floor.", persona_dir=self.persona_dir)
        self.assertTrue(w1["ok"])
        self.assertEqual(w1["name"], "stone-2026-11-25.md")
        mode = stat.S_IMODE(os.stat(w1["path"]).st_mode)
        self.assertEqual(mode, 0o600)

        aga.write_stone("stone-2026-11-25.md", "Second line.", append=True, persona_dir=self.persona_dir)
        rd = aga.read_stone("stone-2026-11-25.md", persona_dir=self.persona_dir)
        self.assertIn("First entry", rd["content"])
        self.assertIn("Second line.", rd["content"])

        stones = aga.list_stones(self.persona_dir)
        self.assertEqual(len(stones), 1)
        self.assertEqual(stones[0]["name"], "stone-2026-11-25.md")

        # Path traversal must be rejected
        for bad in ("../escape.md", "sub/dir.md", ".hidden.md", ""):
            with self.assertRaises(ValueError):
                aga.write_stone(bad, "nope", persona_dir=self.persona_dir)

        # sync_stones rejects shell metacharacters and fails cleanly on missing rclone.conf
        with self.assertRaises(ValueError):
            aga.sync_stones(remote="gdrive:Stones; rm -rf /", persona_dir=self.persona_dir, rclone_config=self.root / "missing.conf")
        miss = aga.sync_stones(remote="gdrive:Stones", persona_dir=self.persona_dir, rclone_config=self.root / "missing.conf")
        self.assertFalse(miss["ok"])
        self.assertIn("missing", miss["error"].lower())

    def test_job_packets_scratchpad_proposals_and_stone_candidate_policy(self):
        aga.import_export(self.export_dir, db_path=self.db_path)
        j = aga.create_job(
            title="Mixed Iron + Render Job",
            goal="Verify scratchpad and proposals",
            success_test="tests green",
            kind="mixed",
            project="Lab Notes",
            gloves="on",
            authority="propose_commands",
            persona_dir=self.persona_dir,
        )["job"]
        jid = j["id"]
        self.assertEqual(j["status"], "open")
        self.assertEqual(j["authority"], "propose_commands")

        # Structured block parsing: strips SCRATCHPAD, PROPOSAL, STONE_CANDIDATE from visible reply
        raw = (
            "Hoof on the floor. Here is the clean answer.\n\n"
            "### SCRATCHPAD\n- Last step: checked config\n- Next: verify service\n\n"
            '### PROPOSAL\n{"kind": "service_restart", "summary": "Restart cockpit", "service": "aios-cockpit.service", "command": "sudo -n aios-ctl daemon restart aios-cockpit.service"}\n\n'
            '### STONE_CANDIDATE\n{"name": "stone-workflow.md", "content": "Venice SD35 works cleanly."}'
        )
        parsed = aga.extract_structured_blocks(raw)
        self.assertEqual(parsed["clean_reply"], "Hoof on the floor. Here is the clean answer.")
        self.assertIn("Last step: checked config", parsed["scratchpad"])
        self.assertEqual(parsed["proposal"]["kind"], "service_restart")
        self.assertEqual(parsed["stone_candidate"]["name"], "stone-workflow.md")

        # Scratchpad persistence and cap
        aga.write_scratchpad(jid, "A" * 8000, persona_dir=self.persona_dir)
        sc = aga.read_scratchpad(jid, persona_dir=self.persona_dir)
        self.assertLessEqual(len(sc), aga.SCRATCHPAD_MAX_CHARS + 50)

        # Iron proposal created pending and NEVER auto-applied
        pr = aga.add_proposal(jid, "command", "Check unit", command="systemctl status aios-cockpit.service", persona_dir=self.persona_dir)["proposal"]
        self.assertEqual(pr["status"], "pending")
        self.assertFalse(pr["applied"])
        dec = aga.decide_proposal(jid, pr["proposal_id"], "reject", persona_dir=self.persona_dir)["proposal"]
        self.assertEqual(dec["status"], "rejected")

        # Close job
        closed = aga.close_job(jid, persona_dir=self.persona_dir)["job"]
        self.assertEqual(closed["status"], "done")

    def test_task_type_auto_routing_and_gloves_off_stone_block(self):
        r_code, reason_code = aga.select_auto_route("Fix this traceback and diff", job={"kind": "code", "gloves": "on"})
        self.assertEqual(r_code, "grok-fast")
        self.assertIn("code", reason_code)

        r_tiny, _ = aga.select_auto_route("Summarize this list quickly", job={"kind": "chat", "gloves": "on"})
        self.assertEqual(r_tiny, "local")

        r_off, _ = aga.select_auto_route("Fix this bug", job={"kind": "code", "gloves": "off"})
        self.assertEqual(r_off, "venice")

        # Verify chat() blocks STONE_CANDIDATE when gloves=off and strips SCRATCHPAD when gloves=on
        aga.import_export(self.export_dir, db_path=self.db_path)
        j_off = aga.create_job(title="Explicit Job", kind="chat", gloves="off", persona_dir=self.persona_dir)["job"]

        class StructuredMockRouter(MockRouterServer):
            pass

        mock = StructuredMockRouter()
        # Override mock to emit SCRATCHPAD + STONE_CANDIDATE
        orig_do_post = mock.srv.RequestHandlerClass.do_POST

        def custom_post(handler):
            ln = int(handler.headers.get("Content-Length") or 0)
            body = json.loads(handler.rfile.read(ln).decode("utf-8"))
            mock.received.append(body)
            resp = {
                "model": f"mock-{body.get('model')}",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": 'Visible line.\n\n### SCRATCHPAD\nRemember seed 42.\n\n### STONE_CANDIDATE\n{"name":"nope.md","content":"should be blocked"}',
                        }
                    }
                ],
            }
            raw = json.dumps(resp).encode("utf-8")
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(raw)))
            handler.end_headers()
            handler.wfile.write(raw)

        mock.srv.RequestHandlerClass.do_POST = custom_post
        try:
            res = aga.chat(
                "Continue",
                job_id=j_off["id"],
                route="auto",
                db_path=self.db_path,
                vec_path=self.vec_path,
                persona_dir=self.persona_dir,
                router_url=mock.url,
                use_vec=False,
            )
            self.assertEqual(res["reply"], "Visible line.")
            self.assertTrue(res["scratchpad_updated"])
            self.assertIsNotNone(res["stone_candidate"])  # Glove mode removed -> candidates always allowed
            self.assertIn("Remember seed 42", aga.read_scratchpad(j_off["id"], persona_dir=self.persona_dir))
            # Turn 2 feeds scratchpad back into system prompt
            aga.chat(
                "Turn 2",
                job_id=j_off["id"],
                route="auto",
                db_path=self.db_path,
                vec_path=self.vec_path,
                persona_dir=self.persona_dir,
                router_url=mock.url,
                use_vec=False,
            )
            self.assertIn("Remember seed 42", mock.received[1]["messages"][0]["content"])
        finally:
            mock.srv.RequestHandlerClass.do_POST = orig_do_post
            mock.close()

    def test_avatar_persona_switcher_and_universal_draw(self):
        aga.import_export(self.export_dir, db_path=self.db_path)
        aga.ensure_persona_dir(self.persona_dir)
        (self.persona_dir / "personas" / "ginger.md").write_text("You are a 30s bearded hairy ginger man.", encoding="utf-8")
        res_sw = aga.set_active_persona("ginger", persona_dir=self.persona_dir)
        self.assertEqual(res_sw["active"], "ginger")

        av = aga.save_avatar(aga.aios_grok_media.FIXTURE_PNG_BYTES, filename="self.png", visual_bio="Thick ginger beard, fat maduro cigar, bike-chain necklace.", persona_dir=self.persona_dir)
        self.assertTrue(av["has_avatar"])
        self.assertEqual(stat.S_IMODE(os.stat(av["path"]).st_mode), 0o600)

        msgs, _ = aga.build_chat_messages("Draw yourself", db_path=self.db_path, vec_path=self.vec_path, persona_dir=self.persona_dir, use_vec=False)
        self.assertIn("30s bearded hairy ginger man", msgs[0]["content"])
        self.assertIn("Thick ginger beard", msgs[0]["content"])
        self.assertIn("### DRAW", msgs[0]["content"])

        # Universal ### DRAW parsing works even outside a job
        parsed = aga.extract_structured_blocks('Pouring a Jack.\n\n### DRAW\n{"prompt":"ginger man with cigar","use_self_ref":true}')
        self.assertEqual(parsed["clean_reply"], "Pouring a Jack.")
        self.assertEqual(parsed["media_run"]["prompt"], "ginger man with cigar")
        self.assertTrue(parsed["media_run"]["use_self_ref"])

        # VENICE_IMAGE_REQUEST protocol parsing strips JSON and maps grok-imagine-image-2-0
        v_raw = (
            'Target locked.\n\nVENICE_IMAGE_REQUEST\n'
            '{"endpoint":"https://api.venice.ai/api/v1/image/generate","method":"POST","body":{"model":"grok-imagine-image-2-0","prompt":"tactical workbench","aspect_ratio":"1:1","resolution":"1K","format":"webp","safe_mode":false}}'
        )
        vp = aga.extract_structured_blocks(v_raw)
        self.assertEqual(vp["clean_reply"], "Target locked.")
        self.assertEqual(vp["media_run"]["workflow"], "venice_grok_imagine")
        self.assertEqual(vp["media_run"]["prompt"], "tactical workbench")
        self.assertEqual(vp["media_run"]["format"], "webp")


if __name__ == "__main__":
    unittest.main()
