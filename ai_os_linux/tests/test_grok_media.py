#!/mnt/nvme-fast/venvs/compute/bin/python
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, "/home/mknuteson/AI_OS")
import aios_grok_media as agm  # noqa: E402


class TestGrokMedia(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.media_root = self.root / "grok_media"
        self.wf_dir = self.root / "workflows"
        self.wf_dir.mkdir(parents=True, exist_ok=True)
        self.sdxl_wf = self.wf_dir / "sdxl_txt2img.json"
        self.sdxl_wf.write_text(
            json.dumps(
                {
                    "3": {"class_type": "KSampler", "inputs": {"seed": 1, "steps": 20}},
                    "5": {"class_type": "EmptyLatentImage", "inputs": {"width": 512, "height": 512}},
                    "6": {"class_type": "CLIPTextEncode", "inputs": {"text": ""}},
                    "7": {"class_type": "CLIPTextEncode", "inputs": {"text": ""}},
                }
            ),
            encoding="utf-8",
        )
        self.workflows_file = self.root / "media_workflows.json"
        self.workflows_file.write_text(
            json.dumps(
                {
                    "sdxl_txt2img": {
                        "backend": "comfy",
                        "kind": "image",
                        "file": str(self.sdxl_wf),
                        "defaults": {"width": 1024, "height": 1024, "steps": 28},
                        "node_map": {
                            "prompt": ["6", "text"],
                            "negative": ["7", "text"],
                            "seed": ["3", "seed"],
                            "steps": ["3", "steps"],
                            "width": ["5", "width"],
                            "height": ["5", "height"],
                        },
                    },
                    "venice_sd35": {"backend": "venice", "kind": "image", "model": "venice-sd35", "defaults": {"width": 512, "height": 512, "steps": 20}},
                    "diffus_txt2img": {"backend": "diffus", "kind": "image", "model": "default", "defaults": {"width": 512, "height": 512}},
                    "fixture_still": {"backend": "fixture", "kind": "image", "defaults": {"width": 256, "height": 256, "steps": 1}},
                }
            ),
            encoding="utf-8",
        )
        self.backends_file = self.root / "media_backends.json"
        self.backends_file.write_text(
            json.dumps(
                {
                    "output_root": str(self.media_root),
                    "backends": {
                        "comfy": {"enabled": False, "status": "disabled", "cli_bin": "/nonexistent/comfy", "url": "http://127.0.0.1:18188", "where": "local", "workflow_dir": str(self.wf_dir)},
                        "venice": {"enabled": False, "status": "disabled", "base_url": "https://api.venice.ai/api/v1", "api_key_env": "TEST_EMPTY_VENICE_KEY"},
                        "diffus": {"enabled": False, "status": "disabled", "api_key_env": "TEST_EMPTY_DIFFUS_KEY", "base_url_env": "TEST_EMPTY_DIFFUS_URL"},
                    },
                }
            ),
            encoding="utf-8",
        )
        self.empty_secrets = self.root / "empty_secrets.env"
        self.empty_secrets.write_text("", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_registry_rejects_unknown_workflow(self):
        with self.assertRaises(ValueError):
            agm.enqueue_media_job(
                prompt="test",
                workflow_id="arbitrary_evil_graph",
                media_root=self.media_root,
                backends_file=self.backends_file,
                workflows_file=self.workflows_file,
                secrets_path=self.empty_secrets,
            )

    def test_gloves_on_writes_under_jobs_never_quarantine(self):
        res = agm.enqueue_media_job(
            prompt="leather workshop",
            backend="fixture",
            job_id="job-clean",
            gloves="on",
            seed=12345,
            sync=True,
            media_root=self.media_root,
            backends_file=self.backends_file,
            workflows_file=self.workflows_file,
            secrets_path=self.empty_secrets,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "done")
        self.assertFalse(res["quarantined"])
        art = Path(res["artifact_dir"])
        self.assertTrue(art.is_relative_to((self.media_root / "jobs").resolve()))
        self.assertFalse(art.is_relative_to((self.media_root / "quarantine").resolve()))
        self.assertTrue((art / "request.json").is_file())
        self.assertTrue((art / "prompt.txt").is_file())
        self.assertTrue((art / "seed.txt").is_file())
        self.assertEqual(len(res["outputs"]), 1)
        out_p = Path(res["outputs"][0]["path"])
        self.assertTrue(out_p.is_file())
        self.assertEqual(stat.S_IMODE(os.stat(art).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(out_p).st_mode), 0o600)

    def test_gloves_off_writes_strictly_under_quarantine(self):
        res = agm.enqueue_media_job(
            prompt="gloves off explicit study",
            backend="fixture",
            job_id="job-explicit",
            gloves="off",
            seed=999,
            sync=True,
            media_root=self.media_root,
            backends_file=self.backends_file,
            workflows_file=self.workflows_file,
            secrets_path=self.empty_secrets,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "done")
        self.assertTrue(res["quarantined"])
        art = Path(res["artifact_dir"])
        self.assertTrue(art.is_relative_to((self.media_root / "quarantine").resolve()))
        self.assertFalse(art.is_relative_to((self.media_root / "jobs").resolve()))

    def test_disabled_backend_returns_failed_never_hallucinates_file(self):
        res = agm.enqueue_media_job(
            prompt="should fail honestly",
            backend="diffus",
            job_id="job-disabled",
            gloves="on",
            sync=True,
            media_root=self.media_root,
            backends_file=self.backends_file,
            workflows_file=self.workflows_file,
            secrets_path=self.empty_secrets,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["outputs"], [])
        self.assertIn("disabled", (res.get("error") or "").lower())
        out_files = list((Path(res["artifact_dir"]) / "out").iterdir())
        self.assertEqual(out_files, [])

    def test_preview_url_confines_strictly_to_artifact_root(self):
        res = agm.enqueue_media_job(
            prompt="preview test",
            backend="fixture",
            job_id="job-prev",
            gloves="on",
            sync=True,
            media_root=self.media_root,
            backends_file=self.backends_file,
            workflows_file=self.workflows_file,
            secrets_path=self.empty_secrets,
        )
        out_path = res["outputs"][0]["path"]
        resolved = agm.resolve_safe_media_file(out_path, media_root=self.media_root)
        self.assertEqual(resolved, Path(out_path).resolve())

        for evil in ("/etc/passwd", "../etc/passwd", str(self.root / "media_backends.json"), "../../etc/hosts"):
            with self.assertRaises(ValueError):
                agm.resolve_safe_media_file(evil, media_root=self.media_root)

    def test_comfy_argv_allowlisted_and_workflow_pinned(self):
        patched = agm._patch_comfy_workflow(
            workflow_path=self.sdxl_wf,
            workflow_dir=self.wf_dir,
            node_map={"prompt": ["6", "text"], "seed": ["3", "seed"]},
            params={"prompt": "test --evil-flag ; rm -rf /", "seed": 777, "extra_argv": "--shell"},
            dest_path=self.root / "patched.json",
        )
        g = json.loads(patched.read_text(encoding="utf-8"))
        self.assertEqual(g["3"]["inputs"]["seed"], 777)
        argv = agm._build_comfy_argv("/mnt/nvme-fast/venvs/comfy/bin/comfy", patched, {"where": "local", "url": "http://127.0.0.1:8188", "timeout_sec": 120})
        self.assertEqual(argv[0], "/mnt/nvme-fast/venvs/comfy/bin/comfy")
        self.assertEqual(argv[1], "run")
        self.assertNotIn("--evil-flag", argv)
        self.assertNotIn("--shell", argv)

        # Reject workflow outside pinned workflow_dir
        outside = self.root / "outside.json"
        outside.write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            agm._patch_comfy_workflow(outside, self.wf_dir, {}, {}, self.root / "p2.json")

    def test_video_does_not_silently_downgrade_to_still(self):
        with self.assertRaises(ValueError):
            agm.choose_backend(
                requested_backend="auto",
                kind="video",
                workflow_id="venice_sd35",
                backends_file=self.backends_file,
                workflows_file=self.workflows_file,
                secrets_path=self.empty_secrets,
            )

    def test_venice_seed_clamping_and_auto_range(self):
        for _ in range(50):
            s = agm.clamp_venice_seed(None)
            self.assertGreaterEqual(s, 1)
            self.assertLessEqual(s, agm.VENICE_MAX_SEED)
        self.assertLessEqual(agm.clamp_venice_seed(1_749_416_080), agm.VENICE_MAX_SEED)
        self.assertGreaterEqual(agm.clamp_venice_seed(1_749_416_080), 1)
        self.assertEqual(agm.clamp_venice_seed(0), 1)
        self.assertEqual(agm.clamp_venice_seed(7910), 7910)

    def test_venice_multi_edit_with_portrait_ref_mocked(self):
        import http.server
        import threading

        captured = []

        class MockVenice(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                ln = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(ln).decode("utf-8"))
                captured.append((self.path, body))
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(agm.FIXTURE_PNG_BYTES)))
                self.end_headers()
                self.wfile.write(agm.FIXTURE_PNG_BYTES)

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockVenice)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            ref_img = self.root / "self.png"
            ref_img.write_bytes(agm.FIXTURE_PNG_BYTES)
            sec = self.root / "sec.env"
            sec.write_text("TEST_VENICE_KEY=fake-key-123\n", encoding="utf-8")
            bf = self.root / "backends_venice.json"
            bf.write_text(
                json.dumps(
                    {
                        "output_root": str(self.media_root),
                        "backends": {
                            "comfy": {"enabled": False},
                            "diffus": {"enabled": False},
                            "venice": {"enabled": True, "base_url": f"http://127.0.0.1:{srv.server_address[1]}/api/v1", "api_key_env": "TEST_VENICE_KEY"},
                        },
                    }
                ),
                encoding="utf-8",
            )
            wf = self.root / "wf_edit.json"
            wf.write_text(json.dumps({"venice_qwen_edit": {"backend": "venice", "kind": "image", "mode": "multi-edit", "model": "qwen-edit-uncensored"}}), encoding="utf-8")
            res = agm.enqueue_media_job(
                prompt="Bearded ginger man pouring Jack Daniel's with a maduro cigar",
                kind="image",
                backend="venice",
                workflow_id="venice_qwen_edit",
                refs=[str(ref_img)],
                sync=True,
                media_root=self.media_root,
                backends_file=bf,
                workflows_file=wf,
                secrets_path=sec,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "done")
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0][0], "/api/v1/image/multi-edit")
            self.assertEqual(captured[0][1]["modelId"], "qwen-edit-uncensored")
            self.assertIs(captured[0][1]["safe_mode"], False)
            self.assertTrue(captured[0][1]["images"][0].startswith("data:image/png;base64,"))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_venice_blurred_header_auto_falls_back_to_lustify_v8(self):
        import base64
        import http.server
        import threading

        calls = []

        class MockBlurVenice(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                ln = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(ln).decode("utf-8"))
                calls.append(body)
                is_first = len(calls) == 1
                resp = json.dumps({"images": [base64.b64encode(agm.FIXTURE_PNG_BYTES).decode("ascii")]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("x-venice-is-blurred", "true" if is_first else "false")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockBlurVenice)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            sec = self.root / "sec2.env"
            sec.write_text("TEST_VENICE_KEY=fake-key-123\n", encoding="utf-8")
            bf = self.root / "backends_blur.json"
            bf.write_text(
                json.dumps(
                    {
                        "output_root": str(self.media_root),
                        "backends": {
                            "comfy": {"enabled": False},
                            "diffus": {"enabled": False},
                            "venice": {"enabled": True, "base_url": f"http://127.0.0.1:{srv.server_address[1]}/api/v1", "api_key_env": "TEST_VENICE_KEY"},
                        },
                    }
                ),
                encoding="utf-8",
            )
            wf = self.root / "wf_grok.json"
            wf.write_text(json.dumps({"venice_grok_imagine": {"backend": "venice", "kind": "image", "model": "grok-imagine-image-2-0"}}), encoding="utf-8")
            res = agm.enqueue_media_job(
                prompt="explicit study",
                kind="image",
                backend="venice",
                workflow_id="venice_grok_imagine",
                aspect_ratio="1:1",
                resolution="1K",
                img_format="webp",
                sync=True,
                media_root=self.media_root,
                backends_file=bf,
                workflows_file=wf,
                secrets_path=sec,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0]["model"], "grok-imagine-image-2-0")
            self.assertIs(calls[0]["safe_mode"], False)
            self.assertEqual(calls[1]["model"], "lustify-v8")
            self.assertIs(calls[1]["safe_mode"], False)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
