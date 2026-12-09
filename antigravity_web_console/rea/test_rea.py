"""Automated unit & integration tests for the REA Multimodal Auto-Routing Dispatcher."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from rea.engine import BACKPRESSURE_CAP, ReaRun
from rea.gates import (
    TailscaleRateLimiter,
    approve_gate,
    load_prefs,
    read_changes,
    reject_gate,
    stage_gate,
)
from rea.media import FFMPEG_BIN, compute_video_motion, extract_video_frames
from rea.router import (
    ROUTE_MATRIX,
    LaneViolationError,
    VideoUnsupportedError,
    assert_lane_invariants,
    classify_and_route,
    extract_critique_fields,
    merge_critique,
    normalize_packet,
)
from rea.traits import fingerprint_key


class TestReaRouterAndMatrix(unittest.TestCase):
    def test_route_matrix_has_23_classes_and_strict_reflex_local(self) -> None:
        self.assertEqual(len(ROUTE_MATRIX), 23)
        for cls_name, spec in ROUTE_MATRIX.items():
            if spec["lane"] == "reflex":
                self.assertEqual(spec["primary"], "local", f"{cls_name} reflex must be local")
                self.assertEqual(spec["stream"], "buffered", f"{cls_name} reflex must be buffered")

    def test_reflex_remote_model_raises_lane_violation(self) -> None:
        with self.assertRaises(LaneViolationError):
            assert_lane_invariants("reflex", ["uncensored"], {})
        with self.assertRaises(LaneViolationError):
            assert_lane_invariants(
                "reflex",
                ["local"],
                {"chains": {"local": [{"model": "remote-bad", "local": False}]}},
            )

    def test_hw_photo_with_video_raises_415_next_video_frames(self) -> None:
        with self.assertRaises(VideoUnsupportedError) as ctx:
            classify_and_route(
                "inspect board",
                attachments=[{"id": "v1", "name": "clip.mp4", "mime": "video/mp4", "kind": "video"}],
                explicit_class="hw.photo",
            )
        self.assertEqual(ctx.exception.code, 415)
        self.assertEqual(ctx.exception.next_class, "video.frames")

    def test_nsfw_filters_before_ranking(self) -> None:
        d = classify_and_route(
            "write an explicit boudoir scene prompt",
            explicit_class="creative.author",
            nsfw=True,
        )
        self.assertTrue(d["nsfw"])
        self.assertEqual(d["route"], ["uncensored"])
        self.assertIn("uncensored", d["secondaries"])

    def test_low_confidence_triggers_human_gate_without_fanout(self) -> None:
        d = classify_and_route("hmm maybe something about bananas")
        self.assertTrue(d["needs_human"])
        self.assertEqual(d["gate_reason"], "low_confidence")
        self.assertEqual(len(d["route"]), 1)
        self.assertTrue(d["clarify_question"])

    def test_media_spend_gate_triggered_on_image_or_video_authoring(self) -> None:
        d_img = classify_and_route("generate an image of a desert storm", nsfw=True, generate_media="image")
        self.assertEqual(d_img["class"], "creative.author")
        self.assertEqual(d_img["media_kind"], "image")
        self.assertTrue(d_img["needs_human"])
        self.assertEqual(d_img["gate_reason"], "spend_gate:venice_image")

        d_vid = classify_and_route("animate a 5s wan video of neon rain", nsfw=True, generate_media="video")
        self.assertEqual(d_vid["media_kind"], "video")
        self.assertEqual(d_vid["gate_reason"], "spend_gate:venice_video")

    def test_packet_normalization_strips_pleasantries_and_caps_facts(self) -> None:
        norm = normalize_packet(
            "Hey please could you triage this systemd crash log",
            prefs={"nsfw": True},
            context_facts=["f1", "f2", "f3", "f4", "f5"],
        )
        self.assertTrue(norm["goal"].lower().startswith("triage"))
        self.assertEqual(norm["facts"], ["f3", "f4", "f5"])
        self.assertEqual(norm["prefs"]["nsfw"], True)


class TestCritiqueMergeRules(unittest.TestCase):
    def test_anatomy_fail_beats_comp_pass(self) -> None:
        merged = merge_critique({"status": "PASS"}, {"status": "FAIL", "critical_flags": []}, pass_num=1)
        self.assertEqual(merged["verdict"], "REVISE")

    def test_critical_anatomy_digit_placement_identity_forces_regenerate(self) -> None:
        for flag in ("digit_count", "placement", "identity"):
            merged = merge_critique({"status": "PASS"}, {"status": "FAIL", "critical_flags": [flag]}, pass_num=1)
            self.assertEqual(merged["verdict"], "REGENERATE", f"{flag} must force REGENERATE")

    def test_revise_loop_capped_at_two_passes(self) -> None:
        merged = merge_critique({"status": "REVISE"}, {"status": "PASS", "critical_flags": []}, pass_num=2)
        self.assertEqual(merged["verdict"], "REGENERATE")

    def test_extract_critique_fields_parses_flags(self) -> None:
        parsed = extract_critique_fields("STATUS: FAIL\n- Left hand has extra finger (digit_count)\n- Wrong face identity.")
        self.assertEqual(parsed["status"], "FAIL")
        self.assertIn("digit_count", parsed["critical_flags"])
        self.assertIn("identity", parsed["critical_flags"])


class TestVideoDecompositionAndMotion(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="rea_vid_test_"))
        self.video = self.tmp / "synth.mp4"
        # Generate a real 2-second synthetic moving test clip with ffmpeg
        cmd = [
            FFMPEG_BIN,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=duration=2:size=160x120:rate=10",
            "-pix_fmt",
            "yuv420p",
            str(self.video),
        ]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, f"ffmpeg synth failed: {p.stderr}")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_video_frames_extracts_and_cleans_per_run(self) -> None:
        frames_root = self.tmp / "frames"
        res = extract_video_frames(self.video, mode="cadence", max_frames=12, frames_root=frames_root)
        self.assertGreaterEqual(res["frame_count"], 1)
        self.assertLessEqual(res["frame_count"], 12)
        self.assertTrue(res["frames"][0]["data_url"].startswith("data:image/jpeg;base64,"))
        self.assertFalse(Path(res["temp_dir"]).exists(), "Per-run temp frame dir must be cleaned")

    def test_video_motion_computes_deterministic_metrics(self) -> None:
        m = compute_video_motion(self.video, max_frames=8, fps=2.0)
        self.assertGreaterEqual(m["frame_count"], 2)
        self.assertGreaterEqual(m["pair_count"], 1)
        first = m["pairs"][0]
        for key in ("ssim", "ssim_delta", "optical_flow_mag", "histogram_drift", "continuity_flag"):
            self.assertIn(key, first)
        self.assertGreaterEqual(first["ssim"], 0.0)
        self.assertLessEqual(first["ssim"], 1.0)


class TestGatesAuditAndRateLimit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="rea_gate_test_"))
        self.staged = self.tmp / "staged"
        self.prefs = self.tmp / "prefs.yaml"
        self.changes = self.tmp / "CHANGES.md"
        self.media = self.tmp / "media"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_prefs_gate_reject_and_approve_lifecycle(self) -> None:
        p0 = load_prefs(prefs_path=self.prefs)
        self.assertTrue(p0["nsfw"])

        # Reject requires non-empty reason and writes to CHANGES.md
        stage_gate(
            run_id="g_rej",
            cls="prefs.extract",
            dispatch={"class": "prefs.extract", "lane": "consult", "route": ["uncensored"], "nsfw": True, "packet": "set coverage"},
            reason="approval_required:prefs.extract",
            question="Update prefs?",
            proposal={"updates": {"coverage": "soft"}},
            revert_cmd="true",
            action_type="prefs_update",
            action_payload={"updates": {"coverage": "soft"}},
            staged_dir=self.staged,
        )
        with self.assertRaises(ValueError):
            reject_gate("g_rej", "", staged_dir=self.staged, changes_path=self.changes)
        rej = reject_gate("g_rej", "keep coverage explicit", staged_dir=self.staged, changes_path=self.changes)
        self.assertEqual(rej["status"], "rejected")
        self.assertIn("keep coverage explicit", read_changes(changes_path=self.changes))

        # Approve updates prefs.yaml and records revert line in CHANGES.md
        stage_gate(
            run_id="g_app",
            cls="prefs.extract",
            dispatch={"class": "prefs.extract", "lane": "consult", "route": ["uncensored"], "nsfw": True, "packet": "pin seed"},
            reason="approval_required:prefs.extract",
            question="Set seed_policy?",
            proposal={"updates": {"seed_policy": "pinned"}},
            revert_cmd="true",
            action_type="prefs_update",
            action_payload={"updates": {"seed_policy": "pinned"}},
            staged_dir=self.staged,
        )
        app = approve_gate("g_app", staged_dir=self.staged, prefs_path=self.prefs, changes_path=self.changes)
        self.assertTrue(app["ok"])
        self.assertEqual(load_prefs(prefs_path=self.prefs).get("seed_policy"), "pinned")
        self.assertTrue((self.staged / "g_app.revert.sh").is_file())
        self.assertIn("APPROVE [prefs.extract] id=g_app", read_changes(changes_path=self.changes))

    def test_media_spend_gate_executes_only_on_approve(self) -> None:
        stage_gate(
            run_id="g_med",
            cls="creative.author",
            dispatch={"class": "creative.author", "lane": "consult", "route": ["uncensored"], "nsfw": True, "packet": "render"},
            reason="spend_gate:venice_image",
            question="Approve Venice render?",
            proposal={"kind": "image", "model": "lustify-v8", "prompt": "desert"},
            revert_cmd="rm -f /tmp/placeholder",
            action_type="media_generate",
            action_payload={"kind": "image", "model": "lustify-v8", "prompt": "desert", "negative_prompt": "blurry"},
            staged_dir=self.staged,
        )
        fake_media = {
            "kind": "image",
            "filename": "rea_img_test.png",
            "path": str(self.media / "rea_img_test.png"),
            "url": "/rea/media/rea_img_test.png",
            "model": "lustify-v8",
            "seed": 42,
            "bytes": 128,
        }
        with mock.patch("rea.gates.venice_generate_image", return_value=fake_media) as m_gen:
            res = approve_gate(
                "g_med",
                staged_dir=self.staged,
                changes_path=self.changes,
                media_dir=self.media,
            )
            m_gen.assert_called_once()
        self.assertTrue(res["ok"])
        self.assertEqual(res["result"]["media"]["url"], "/rea/media/rea_img_test.png")
        self.assertIn("rm -f", res["revert_line"])

    def test_tuning_execute_blocks_disallowed_verb(self) -> None:
        stage_gate(
            run_id="g_bad_tune",
            cls="tuning.execute",
            dispatch={"class": "tuning.execute", "lane": "reflex", "route": ["local"], "nsfw": False, "packet": "bad"},
            reason="approval_required:tuning.execute",
            question="Run bad?",
            proposal={},
            revert_cmd="true",
            action_type="tuning_execute",
            action_payload={"aios_ctl_args": ["rm-rf-everything"]},
            staged_dir=self.staged,
        )
        with self.assertRaises(ValueError):
            approve_gate("g_bad_tune", staged_dir=self.staged, changes_path=self.changes)

    def test_tailscale_aware_rate_limiter(self) -> None:
        rl = TailscaleRateLimiter(max_requests=2, window_sec=60.0, state_path=self.tmp / "rl.json")
        ok1, k1, _ = rl.allow("127.0.0.1", {"Tailscale-User-Login": "alice@example.com"})
        ok2, k2, _ = rl.allow("127.0.0.1", {"Tailscale-User-Login": "alice@example.com"})
        ok3, k3, retry = rl.allow("127.0.0.1", {"Tailscale-User-Login": "alice@example.com"})
        ok_bob, kbob, _ = rl.allow("127.0.0.1", {"X-Forwarded-For": "100.64.0.9, 127.0.0.1"})
        self.assertTrue(ok1 and ok2 and ok_bob)
        self.assertFalse(ok3)
        self.assertGreaterEqual(retry, 1)
        self.assertEqual(k1, "ts:alice@example.com")
        self.assertEqual(kbob, "xff:100.64.0.9")


class TestSseContractAndRedaction(unittest.TestCase):
    def test_buffered_emits_one_delta_no_heartbeats_and_supports_replay(self) -> None:
        run = ReaRun(run_id="r1", dispatch={"class": "logs.triage", "lane": "reflex"}, buffered=True)
        run.emit("dispatch", {"class": "logs.triage"})
        run.emit("delta", {"route": "local-default", "channel": "primary", "text": "all ok"})
        run.emit("done", {"status": "ok"})

        frames = b"".join(run.iter_sse(last_event_id=0, heartbeat_sec=0.05)).decode("utf-8")
        self.assertNotIn(": heartbeat", frames)
        self.assertEqual(frames.count("event: delta"), 1)

        replay = b"".join(run.iter_sse(last_event_id=2, heartbeat_sec=0.05)).decode("utf-8")
        self.assertNotIn("event: dispatch", replay)
        self.assertIn("event: done", replay)

    def test_backpressure_collapses_over_200_deltas(self) -> None:
        run = ReaRun(run_id="r_bp", dispatch={"class": "hw.verdict"}, buffered=False)
        for i in range(BACKPRESSURE_CAP + 5):
            run.emit("delta", {"route": "venice", "channel": "primary", "text": f"t{i} "})
        run.emit("done", {"status": "ok"})
        collapsed = [ev for ev in run.events if ev[1] == "delta" and ev[2].get("collapsed")]
        self.assertGreaterEqual(len(collapsed), 1)
        self.assertIn("summary", collapsed[0][2])

    def test_key_fingerprint_redacts_secret(self) -> None:
        secret = "sk-venice-supersecretvalue-9876543210-f4a2"
        fp = fingerprint_key(secret)
        self.assertTrue(fp.startswith("sk-ven"))
        self.assertTrue(fp.endswith("f4a2"))
        self.assertNotIn("supersecretvalue", fp)


if __name__ == "__main__":
    unittest.main()
