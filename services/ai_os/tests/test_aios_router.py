#!/usr/bin/env python3
"""Comprehensive unit & integration test suite for aios_router v2."""

from __future__ import annotations

import http.server
import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

AI_OS_DIR = Path(__file__).resolve().parent.parent
if str(AI_OS_DIR) not in sys.path:
    sys.path.insert(0, str(AI_OS_DIR))

import aios_router as ar  # noqa: E402


class _MockUpstreamState:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.mode = "ok"
        self.reply_text = "Mock response with plenty of helpful detail and enough words to pass confidence gating."
        self.fail_first_n = 0
        self.repair_text = '{"ok": true, "answer": 42}'


def _start_mock_server(state: _MockUpstreamState) -> tuple[http.server.ThreadingHTTPServer, int]:
    class MockHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.endswith("/models"):
                if state.mode == "offline":
                    self.send_response(503)
                    self.end_headers()
                    return
                body = json.dumps({"data": [{"id": "mock-model"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            payload = json.loads(raw or "{}")
            call_idx = len(state.calls)
            state.calls.append(payload)

            if state.mode == "trickle":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                for _ in range(40):
                    try:
                        self.wfile.write(b" ")
                        self.wfile.flush()
                        time.sleep(0.15)
                    except Exception:
                        return
                return

            if state.mode == "http_500":
                self.send_response(500)
                self.end_headers()
                self.wfile.write(b"boom")
                return

            if state.mode == "retry_then_ok" and call_idx < state.fail_first_n:
                self.send_response(429)
                self.end_headers()
                self.wfile.write(b"rate limited")
                return

            if payload.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for tok in ["Hello ", "streaming ", "world!"]:
                    ev = {"choices": [{"delta": {"content": tok}}]}
                    self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            text = state.reply_text
            if state.mode == "empty":
                text = "   "
            elif state.mode == "declined":
                text = "I'm sorry, but I cannot assist with that request."
            elif state.mode == "short":
                text = "Maybe."
            elif state.mode == "bad_json_then_repair":
                text = "not valid json at all" if call_idx == 0 else state.repair_text

            body = json.dumps({
                "choices": [{"message": {"role": "assistant", "content": text}}],
                "usage": {"prompt_tokens": 25, "completion_tokens": max(1, len(text.split()))},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


class TestAiosRouterV2(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "router.db"
        self.cfg_path = Path(self.tmp.name) / "router_config.json"
        self.mem_path = Path(self.tmp.name) / "aios_memory.db"
        ar._BREAKERS.reset()
        ar._CACHE.clear()
        ar._RANKER.invalidate()
        with ar._PROBE_LOCK:
            ar._PROBE_CACHE.clear()
        with ar._CFG_LOCK:
            ar._CFG_CACHE["path"] = None
            ar._CFG_CACHE["data"] = None

        self.st_local = _MockUpstreamState()
        self.st_cloud = _MockUpstreamState()
        self.srv_local, self.port_local = _start_mock_server(self.st_local)
        self.srv_cloud, self.port_cloud = _start_mock_server(self.st_cloud)

        self.base_cfg = {
            "default_route": "auto",
            "timeout_sec": 30,
            "interactive_budget_sec": 15,
            "batch_budget_sec": 30,
            "local_hop_timeout_sec": 5,
            "cloud_hop_timeout_sec": 8,
            "max_hops": 4,
            "probe_cache_ttl_sec": 0.1,
            "ranker": {
                "enabled": True,
                "window_hours": 24,
                "cache_ttl_sec": 0.0,
                "min_samples": 2,
                "dynamic_routes": ["auto", "agent"],
                "local_first_routes": ["auto", "agent"],
            },
            "circuit_breaker": {
                "failure_threshold": 2,
                "cooldown_sec": 0.4,
                "half_open_max": 1,
                "bootstrap_window_min": 60,
            },
            "retry": {
                "max_retries_per_hop": 1,
                "base_backoff_sec": 0.05,
                "max_backoff_sec": 0.1,
                "jitter_sec": 0.02,
            },
            "confidence_gate": {
                "enabled": True,
                "min_tokens": 12,
                "min_prompt_chars_for_len_gate": 40,
                "escalate_short_on_local_small": True,
            },
            "prompt_cache": {
                "enabled": True,
                "ttl_sec": 60,
                "max_entries": 32,
                "max_temperature": 0.25,
            },
            "rag_prefetch": {
                "enabled": True,
                "max_hits": 3,
                "max_chars": 800,
                "routes": ["agent"],
            },
            "ab_eval": {"enabled": False, "sample_rate": 0.0, "challenger_provider": "cloud-fast", "routes": ["auto"]},
            "contracts": {
                "operator": "OPERATOR CONTRACT\n- Cold start: aios mind boot --oneline",
            },
            "route_contracts": {"agent": ["operator"]},
            "route_aliases": {"agent": "auto"},
            "batch_routes": ["deep"],
            "providers": [
                {
                    "name": "local-gpu",
                    "kind": "openai_compat",
                    "base_url": f"http://127.0.0.1:{self.port_local}/v1",
                    "model": "gpu-small",
                    "api_key_env": "",
                    "local": True,
                    "priority": 5,
                    "cost_per_1k_in": 0.0,
                    "cost_per_1k_out": 0.0,
                    "capabilities": {"context_window": 8192, "tools": True, "vision": False, "json_mode": True, "uncensored": True, "streaming": True},
                    "tags": ["local", "gpu", "fast", "small", "tools"],
                },
                {
                    "name": "cloud-fast",
                    "kind": "openai_compat",
                    "base_url": f"http://127.0.0.1:{self.port_cloud}/v1",
                    "model": "cloud-model",
                    "api_key_env": "",
                    "local": False,
                    "priority": 15,
                    "cost_per_1k_in": 0.001,
                    "cost_per_1k_out": 0.004,
                    "capabilities": {"context_window": 131072, "tools": True, "vision": True, "json_mode": True, "uncensored": True, "streaming": True},
                    "tags": ["cloud", "fast", "vision", "tools"],
                },
            ],
            "routes": {
                "auto": ["local-gpu", "cloud-fast"],
                "cloud-only": ["cloud-fast"],
                "deep": ["cloud-fast", "local-gpu"],
            },
        }
        self.cfg_path.write_text(json.dumps(self.base_cfg), encoding="utf-8")

        self.patches = [
            mock.patch.object(ar, "CONFIG_PATH", self.cfg_path),
            mock.patch.object(ar, "ROUTER_DB", self.db_path),
            mock.patch.object(ar, "MEMORY_DB", self.mem_path),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.srv_local.shutdown()
        self.srv_local.server_close()
        self.srv_cloud.shutdown()
        self.srv_cloud.server_close()
        self.tmp.cleanup()

    def test_01_live_repo_config_validates(self) -> None:
        live = json.loads((AI_OS_DIR / "router_config.json").read_text(encoding="utf-8"))
        ar.validate_config(live)
        self.assertEqual(live["routes"]["auto"][0], "local-gpu")
        self.assertNotIn("local-llama", live["routes"]["auto"])

    def test_02_schema_rejects_unknown_keys(self) -> None:
        bad = json.loads(json.dumps(self.base_cfg))
        bad["typo_key"] = 123
        with self.assertRaises(ar.ConfigValidationError):
            ar.validate_config(bad)

        bad2 = json.loads(json.dumps(self.base_cfg))
        bad2["routes"]["broken"] = ["nonexistent-provider"]
        with self.assertRaises(ar.ConfigValidationError):
            ar.validate_config(bad2)

    def test_03_local_first_and_probe_skip_offline(self) -> None:
        res = ar.route_chat([{"role": "user", "content": "Say hello"}], route_name="auto", no_cache=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["provider"], "local-gpu")
        self.assertEqual(res["cost_usd"], 0.0)

        # Now local-gpu probes offline -> skipped without POST, escalates to cloud-fast
        self.st_local.mode = "offline"
        time.sleep(0.15)
        before_local_posts = len(self.st_local.calls)
        res2 = ar.route_chat([{"role": "user", "content": "Say hello again"}], route_name="auto", no_cache=True)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["provider"], "cloud-fast")
        self.assertEqual(len(self.st_local.calls), before_local_posts)
        self.assertTrue(any(a["outcome"] == "skipped_offline" for a in res2["attempts"]))

    def test_04_wall_clock_deadline_cuts_off_trickle(self) -> None:
        self.st_local.mode = "trickle"
        t0 = time.monotonic()
        res = ar.call_provider(self.base_cfg["providers"][0], [{"role": "user", "content": "hi"}], timeout=0.8)
        dt = time.monotonic() - t0
        self.assertEqual(res["outcome"], "timeout")
        self.assertLess(dt, 2.0, f"Wall-clock deadline blown: took {dt:.2f}s for 0.8s cap")

    def test_05_circuit_breaker_trips_skips_and_recovers(self) -> None:
        self.st_local.mode = "http_500"
        # Two consecutive calls trip threshold=2 on local-gpu (both escalate to cloud-fast)
        r1 = ar.route_chat([{"role": "user", "content": "cb test 1"}], route_name="auto", no_cache=True)
        r2 = ar.route_chat([{"role": "user", "content": "cb test 2"}], route_name="auto", no_cache=True)
        self.assertTrue(r1["ok"] and r2["ok"])
        snap = ar._BREAKERS.snapshot(self.base_cfg)
        self.assertEqual(snap["local-gpu"]["state"], "open")

        # Next call on dynamic route skips local-gpu completely (ranker + breaker)
        calls_before = len(self.st_local.calls)
        r3 = ar.route_chat([{"role": "user", "content": "cb test 3"}], route_name="auto", no_cache=True)
        self.assertEqual(r3["provider"], "cloud-fast")
        self.assertEqual(len(self.st_local.calls), calls_before)

        # Direct call to tripped provider records skipped_breaker_open without calling it
        r3b = ar.route_chat([{"role": "user", "content": "cb test 3b"}], route_name="local-gpu", no_cache=True, fail_open_local=False)
        self.assertFalse(r3b["ok"])
        self.assertEqual(len(self.st_local.calls), calls_before)
        self.assertTrue(any(a["outcome"] == "skipped_breaker_open" for a in r3b["attempts"]))

        # Wait for cooldown -> half_open -> succeeds -> closed
        time.sleep(0.45)
        self.assertEqual(ar._BREAKERS.snapshot(self.base_cfg)["local-gpu"]["state"], "half_open")
        self.st_local.mode = "ok"
        r4 = ar.route_chat([{"role": "user", "content": "cb test 4"}], route_name="local-gpu", no_cache=True)
        self.assertEqual(r4["provider"], "local-gpu")
        self.assertEqual(ar._BREAKERS.snapshot(self.base_cfg)["local-gpu"]["state"], "closed")

    def test_06_confidence_gate_and_empty_escalate(self) -> None:
        self.st_local.mode = "empty"
        r_emp = ar.route_chat([{"role": "user", "content": "Explain Linux NUMA memory locality in detail for dual-socket Xeon."}], route_name="auto", no_cache=True)
        self.assertTrue(r_emp["ok"])
        self.assertEqual(r_emp["provider"], "cloud-fast")
        self.assertEqual(r_emp["attempts"][0]["outcome"], "empty")

        self.st_local.mode = "short"
        r_short = ar.route_chat([{"role": "user", "content": "Explain Linux NUMA memory locality in detail for dual-socket Xeon servers."}], route_name="auto", no_cache=True)
        self.assertTrue(r_short["ok"])
        self.assertEqual(r_short["provider"], "cloud-fast")
        self.assertEqual(r_short["attempts"][0]["outcome"], "low_confidence")

    def test_07_retry_with_backoff_and_fail_open_local(self) -> None:
        self.st_cloud.mode = "retry_then_ok"
        self.st_cloud.fail_first_n = 1
        r = ar.route_chat([{"role": "user", "content": "retry check"}], route_name="cloud-only", no_cache=True)
        self.assertTrue(r["ok"])
        self.assertEqual(r["provider"], "cloud-fast")

        # Now cloud fails completely -> fail-open lands on local-gpu!
        self.st_cloud.mode = "http_500"
        r_fo = ar.route_chat([{"role": "user", "content": "fail open check"}], route_name="cloud-only", no_cache=True)
        self.assertTrue(r_fo["ok"])
        self.assertEqual(r_fo["provider"], "local-gpu")
        self.assertTrue(r_fo.get("fail_open_local"))

    def test_08_capability_filtering_skips_non_vision_and_small_ctx(self) -> None:
        vision_msgs = [{"role": "user", "content": [{"type": "text", "text": "describe"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}]
        r_vis = ar.route_chat(vision_msgs, route_name="auto", no_cache=True)
        self.assertTrue(r_vis["ok"])
        self.assertEqual(r_vis["provider"], "cloud-fast")
        self.assertTrue(any(a["outcome"] == "skipped_capability" for a in r_vis["attempts"]))

        big_msgs = [{"role": "user", "content": "x" * 40000}]
        r_ctx = ar.route_chat(big_msgs, route_name="auto", no_cache=True)
        self.assertTrue(r_ctx["ok"])
        self.assertEqual(r_ctx["provider"], "cloud-fast")

    def test_09_contract_injection_and_rag_prefetch(self) -> None:
        conn = sqlite3.connect(str(self.mem_path))
        conn.execute("CREATE VIRTUAL TABLE memory_fts USING fts5(kind, ref_id, title, body)")
        conn.execute("INSERT INTO memory_fts VALUES ('decision', '1', 'NUMA Architecture', 'Dual Xeon runs pure CPU llama-server on port 8080')")
        conn.commit()
        conn.close()

        r = ar.route_chat([{"role": "user", "content": "What is our NUMA Architecture setup?"}], route_name="agent", no_cache=True)
        self.assertTrue(r["ok"])
        self.assertTrue(r.get("rag_hits"))
        sent_msgs = self.st_local.calls[-1]["messages"]
        sys_blob = "\n".join(m["content"] for m in sent_msgs if m["role"] == "system")
        self.assertIn("OPERATOR CONTRACT", sys_blob)
        self.assertIn("[AI_OS RECALLED CONTEXT]", sys_blob)
        self.assertIn("NUMA Architecture", sys_blob)

    def test_10_structured_output_repair_retry(self) -> None:
        self.st_local.mode = "bad_json_then_repair"
        rf = {
            "type": "json_schema",
            "json_schema": {
                "name": "ans",
                "schema": {
                    "type": "object",
                    "required": ["ok", "answer"],
                    "properties": {"ok": {"type": "boolean"}, "answer": {"type": "integer"}},
                },
            },
        }
        r = ar.route_chat([{"role": "user", "content": "Give answer"}], route_name="auto", response_format=rf, no_cache=True)
        self.assertTrue(r["ok"])
        parsed = json.loads(r["text"])
        self.assertEqual(parsed, {"ok": True, "answer": 42})
        self.assertEqual(len(self.st_local.calls), 2)

    def test_11_prompt_cache_and_sse_streaming_and_telemetry(self) -> None:
        # Prompt cache hit
        r1 = ar.route_chat([{"role": "user", "content": "cached question"}], route_name="auto", temperature=0.1)
        r2 = ar.route_chat([{"role": "user", "content": "cached question"}], route_name="auto", temperature=0.1)
        self.assertFalse(r1.get("cache_hit"))
        self.assertTrue(r2.get("cache_hit"))

        # Gateway HTTP server SSE streaming + /telemetry + /v1/models
        gw = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ar.make_handler())
        gw_port = gw.server_address[1]
        threading.Thread(target=gw.serve_forever, daemon=True).start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{gw_port}/v1/chat/completions",
                data=json.dumps({"model": "auto", "messages": [{"role": "user", "content": "stream test"}], "stream": True}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertIn("text/event-stream", resp.headers.get("Content-Type", ""))
                body = resp.read().decode("utf-8")
            self.assertIn("Hello ", body)
            self.assertIn("streaming ", body)
            self.assertIn("data: [DONE]", body)

            with urllib.request.urlopen(f"http://127.0.0.1:{gw_port}/telemetry", timeout=5) as resp:
                tel = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(tel["ok"])
            self.assertGreaterEqual(tel["cache"]["hits"], 1)
            self.assertIn("auto_ranking", tel)
        finally:
            gw.shutdown()
            gw.server_close()

    def test_12_db_indexes_and_ab_eval(self) -> None:
        conn = ar.open_db(ro=False)
        idxs = {r[1] for r in conn.execute("PRAGMA index_list(routing_events)")}
        conn.close()
        self.assertIn("idx_re_outcome", idxs)
        self.assertIn("idx_re_route", idxs)

        ev = ar.record_ab_eval(
            "eval_1", "auto", "abcd",
            self.base_cfg["providers"][0], {"outcome": "ok", "latency_ms": 110.0, "tokens": 40, "cost_usd": 0.0, "text": "fast local answer with full detail"},
            self.base_cfg["providers"][1], {"outcome": "ok", "latency_ms": 4200.0, "tokens": 40, "cost_usd": 0.002, "text": "slower cloud answer with detail"},
        )
        self.assertEqual(ev["winner"], "champion")
        rep = ar.get_ab_eval_report()
        self.assertEqual(rep["total_evals"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
