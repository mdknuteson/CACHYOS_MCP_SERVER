#!/mnt/nvme-fast/venvs/compute/bin/python
"""Cockpit integration tests: watchdog policy, auth tiers, vision engine, registry, live HTTP routes.

Run: /mnt/nvme-fast/venvs/compute/bin/python -m unittest tests.test_cockpit_integration -v
(from /home/mknuteson/AI_OS). No network access to Venice/xAI is required: the router call is mocked.
"""

import base64
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, "/home/mknuteson/AI_OS")

import aios_cockpit_auth as auth  # noqa: E402
import aios_services  # noqa: E402
import aios_vision  # noqa: E402
import aios_watchdog as wd  # noqa: E402


def png_bytes(w=640, h=360, color=(10, 80, 160)) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "PNG")
    return buf.getvalue()


class TestWatchdogDecide(unittest.TestCase):
    base = dict(sys_uptime_sec=5000.0, grace_sec=90.0, boot_grace_sec=240.0, restart_times=[], now=10_000.0, cooldown_sec=600.0, max_per_hour=3)

    def d(self, **kw):
        args = {**self.base, **kw}
        return wd.decide(**args)[0]

    def test_healthy(self):
        self.assertEqual(self.d(state="active", http_ok=True, age_sec=999.0), "ok")

    def test_no_probe_active_is_healthy(self):
        self.assertEqual(self.d(state="active", http_ok=None, age_sec=999.0), "ok")

    def test_post_boot_grace_never_restarts(self):
        self.assertEqual(self.d(state="active", http_ok=False, age_sec=60.0, sys_uptime_sec=90.0), "starting")

    def test_unit_start_grace_llama_case(self):
        # the exact incident: unit active 60s, health failing while the 30B model loads
        self.assertEqual(self.d(state="active", http_ok=False, age_sec=60.0, grace_sec=480.0), "starting")

    def test_restart_after_grace(self):
        self.assertEqual(self.d(state="active", http_ok=False, age_sec=900.0, grace_sec=480.0), "restart")

    def test_failed_unit_restarts(self):
        self.assertEqual(self.d(state="failed", http_ok=None, age_sec=None), "restart")

    def test_cooldown(self):
        self.assertEqual(self.d(state="failed", http_ok=None, age_sec=None, restart_times=[9_800.0]), "cooldown")

    def test_cap_after_three_per_hour(self):
        self.assertEqual(self.d(state="failed", http_ok=None, age_sec=None, restart_times=[7_000.0, 8_000.0, 9_000.0]), "cap")

    def test_old_restarts_do_not_count(self):
        self.assertEqual(self.d(state="failed", http_ok=None, age_sec=None, restart_times=[1_000.0, 2_000.0, 3_000.0]), "restart")

    def test_activating_is_starting(self):
        self.assertEqual(self.d(state="activating", http_ok=None, age_sec=None), "starting")


class TestAuth(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [
            mock.patch.object(auth, "PERSONA_DIR", Path(self.tmp.name)),
            mock.patch.object(auth, "PIN_FILE", Path(self.tmp.name) / "pin.json"),
            mock.patch.object(auth, "SESSIONS_FILE", Path(self.tmp.name) / "sessions.json"),
            mock.patch.object(auth, "SERVICE_TOKEN", "tok-test-123"),
            mock.patch.object(auth, "LAN_POLICY", "pin"),
            mock.patch.object(auth, "_sessions", None),
        ]
        for p in self.patches:
            p.start()
        auth._fail.clear()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_tiers(self):
        self.assertEqual(auth.trust_tier("127.0.0.1"), "loopback")
        self.assertEqual(auth.trust_tier("::1"), "loopback")
        self.assertEqual(auth.trust_tier("::ffff:127.0.0.1"), "loopback")
        self.assertEqual(auth.trust_tier("100.113.23.70"), "tailnet")
        self.assertEqual(auth.trust_tier("fd7a:115c:a1e0::ab39:1748"), "tailnet")
        self.assertEqual(auth.trust_tier("192.168.8.50"), "lan")
        self.assertEqual(auth.trust_tier("::ffff:192.168.8.50"), "lan")
        self.assertEqual(auth.trust_tier("8.8.8.8"), "lan")
        self.assertEqual(auth.trust_tier("garbage"), "lan")

    def test_no_pin_loopback_and_tailnet_trusted_lan_locked(self):
        self.assertTrue(auth.evaluate("127.0.0.1", {})["authorized"])
        self.assertTrue(auth.evaluate("100.113.23.70", {})["authorized"])
        lan = auth.evaluate("192.168.8.50", {})
        self.assertFalse(lan["authorized"])
        self.assertIn("locked", lan["locked_reason"].lower())

    def test_lan_open_policy(self):
        with mock.patch.object(auth, "LAN_POLICY", "open"):
            self.assertTrue(auth.evaluate("192.168.8.50", {})["authorized"])

    def test_service_token_passes_everywhere(self):
        self.assertEqual(auth.evaluate("192.168.8.50", {"Authorization": "Bearer tok-test-123"})["via"], "service-token")
        self.assertFalse(auth.evaluate("192.168.8.50", {"Authorization": "Bearer wrong"})["authorized"])
        auth.set_pin("4321")
        self.assertTrue(auth.evaluate("127.0.0.1", {"Authorization": "Bearer tok-test-123"})["authorized"])

    def test_pin_requires_session_for_everyone(self):
        auth.set_pin("4321")
        self.assertFalse(auth.evaluate("127.0.0.1", {})["authorized"])
        self.assertTrue(auth.verify_pin("4321"))
        self.assertFalse(auth.verify_pin("0000"))
        tok = auth.new_session()
        cookie = {"Cookie": f"{auth.COOKIE_NAME}={tok}"}
        self.assertTrue(auth.evaluate("192.168.8.50", cookie)["authorized"])
        self.assertFalse(auth.evaluate("192.168.8.50", {"Cookie": f"{auth.COOKIE_NAME}=nope"})["authorized"])

    def test_sessions_persist_hashed_and_clear_on_pin_change(self):
        auth.set_pin("4321")
        tok = auth.new_session()
        raw = (Path(self.tmp.name) / "sessions.json").read_text()
        self.assertNotIn(tok, raw)  # only hashes on disk
        self.assertEqual(oct((Path(self.tmp.name) / "sessions.json").stat().st_mode & 0o777), "0o600")
        auth._sessions = None  # simulate restart
        self.assertTrue(auth.session_valid(tok))
        auth.set_pin("9999")
        self.assertFalse(auth.session_valid(tok))

    def test_login_rate_limit(self):
        for _ in range(auth.LOGIN_MAX_FAILS):
            self.assertTrue(auth.login_allowed("1.2.3.4")[0])
            auth.login_failed("1.2.3.4")
        allowed, retry = auth.login_allowed("1.2.3.4")
        self.assertFalse(allowed)
        self.assertGreater(retry, 0)
        auth.login_ok("1.2.3.4")
        self.assertTrue(auth.login_allowed("1.2.3.4")[0])

    def test_pin_length_validation(self):
        self.assertFalse(auth.set_pin("12")["ok"])
        self.assertTrue(auth.set_pin("1234")["ok"])
        self.assertEqual(oct(auth.PIN_FILE.stat().st_mode & 0o777), "0o600")


class TestRegistry(unittest.TestCase):
    def test_registry_loads_with_defaults(self):
        reg = aios_services.load_registry()
        self.assertGreater(len(reg["services"]), 5)
        self.assertEqual(reg["defaults"]["boot_grace_sec"], 240)

    def test_llama_gets_long_grace(self):
        llama = next(s for s in aios_services.service_list() if s["unit"] == "aios-llama.service")
        self.assertGreaterEqual(llama["grace_sec"], 300)

    def test_watched_set_matches_original_watchdog(self):
        watched = {s["unit"] for s in aios_services.service_list() if s["watch"]}
        for u in ("ollama.service", "aios-llama.service", "aios-router.service", "aios-bridge.service", "aios-cockpit.service", "aios-mcp.service", "scx_loader.service"):
            self.assertIn(u, watched)

    def test_hmi_flag_fits_ten_tiles(self):
        self.assertLessEqual(len([s for s in aios_services.service_list() if s.get("hmi")]), 10)

    def test_endpoints_have_urls(self):
        eps = aios_services.build_endpoints()
        self.assertGreater(len(eps), 8)
        self.assertTrue(all(e["url"] and e["name"] for e in eps))


class TestVision(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.hist = mock.patch.object(aios_vision, "HISTORY_FILE", Path(self.tmp.name) / "vh.jsonl")
        self.hist.start()

    def tearDown(self):
        self.hist.stop()
        self.tmp.cleanup()

    def test_normalize_engines(self):
        self.assertEqual(aios_vision.normalize_engines("both"), ["venice", "grok"])
        self.assertEqual(aios_vision.normalize_engines(["grok", "grok", "bogus"]), ["grok"])
        self.assertEqual(aios_vision.normalize_engines([]), ["venice"])
        self.assertEqual(aios_vision.normalize_engines(["venice", "grok-deep"]), ["venice", "grok-deep"])

    def test_prepare_image_downscales_and_jpegs(self):
        raw = png_bytes(3000, 2000)
        out, meta = aios_vision.prepare_image(raw)
        self.assertEqual(max(meta["width"], meta["height"]), aios_vision.MAX_EDGE)
        self.assertEqual(out[:2], b"\xff\xd8")

    def test_prepare_image_handles_rgba(self):
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGBA", (50, 50), (255, 0, 0, 128)).save(buf, "PNG")
        out, meta = aios_vision.prepare_image(buf.getvalue())
        self.assertEqual(out[:2], b"\xff\xd8")

    def test_prepare_image_rejects_empty_and_garbage(self):
        with self.assertRaises(ValueError):
            aios_vision.prepare_image(b"")
        with self.assertRaises(Exception):
            aios_vision.prepare_image(b"not an image")

    def test_unknown_source_kind(self):
        with self.assertRaises(ValueError):
            aios_vision.resolve_source({"kind": "etc_passwd", "path": "/etc/passwd"})

    def test_frame_source_decodes_data_url(self):
        raw, meta = aios_vision.resolve_source({"kind": "frame", "image_b64": "data:image/png;base64," + base64.b64encode(png_bytes()).decode(), "scene_id": 7, "t": 12.5})
        self.assertEqual(meta["scene_id"], 7)
        self.assertEqual(raw[:4], b"\x89PNG")

    def test_analyze_both_engines_and_history(self):
        calls = []

        def fake(route, jpeg, prompt, max_tokens):
            calls.append((route, len(jpeg), prompt))
            return {"ok": True, "text": f"answer from {route}", "model": "m", "latency_ms": 5, "error": ""}

        with mock.patch.object(aios_vision, "_router_vision", side_effect=fake):
            res = aios_vision.analyze({"kind": "frame", "image_b64": base64.b64encode(png_bytes()).decode()}, engines="both", preset="tags")
        self.assertTrue(res["ok"])
        self.assertEqual({c[0] for c in calls}, {"vision-venice", "vision-grok"})
        self.assertIn("JSON", calls[0][2])
        hist = aios_vision.read_history(5)
        self.assertEqual(len(hist), 1)
        self.assertNotIn("image_b64", json.dumps(hist))  # history never stores pixels
        self.assertEqual(oct(aios_vision.HISTORY_FILE.stat().st_mode & 0o777), "0o600")

    def test_partial_failure_still_ok(self):
        def fake(route, jpeg, prompt, max_tokens):
            if route == "vision-grok":
                return {"ok": False, "text": "", "model": None, "latency_ms": 1, "error": "declined"}
            return {"ok": True, "text": "fine", "model": "m", "latency_ms": 1, "error": ""}

        with mock.patch.object(aios_vision, "_router_vision", side_effect=fake):
            res = aios_vision.analyze({"kind": "frame", "image_b64": base64.b64encode(png_bytes()).decode()}, engines=["venice", "grok"])
        self.assertTrue(res["ok"])
        self.assertEqual([r["ok"] for r in res["results"]], [True, False])

    def test_custom_preset_requires_prompt(self):
        with self.assertRaises(ValueError):
            aios_vision.analyze({"kind": "frame", "image_b64": base64.b64encode(png_bytes()).decode()}, preset="custom", prompt="")

    def test_router_routes_exist_and_are_vision_only(self):
        cfg = json.loads(Path("/home/mknuteson/AI_OS/router_config.json").read_text())
        providers = {p["name"]: p for p in cfg["providers"]}
        for eng in aios_vision.ENGINES.values():
            chain = cfg["routes"][eng["route"]]
            self.assertTrue(chain)
            for name in chain:
                self.assertIn("vision", providers[name]["tags"], f"{name} in {eng['route']} must be vision-capable")


class TestLiveCockpit(unittest.TestCase):
    """Boots the real handler on an ephemeral loopback port."""

    @classmethod
    def setUpClass(cls):
        import aios_cockpit as ck

        cls.ck = ck
        cls.tmp = tempfile.TemporaryDirectory()
        cls.patches = [
            mock.patch.object(auth, "PERSONA_DIR", Path(cls.tmp.name)),
            mock.patch.object(auth, "PIN_FILE", Path(cls.tmp.name) / "pin.json"),
            mock.patch.object(auth, "SESSIONS_FILE", Path(cls.tmp.name) / "sessions.json"),
            mock.patch.object(auth, "SERVICE_TOKEN", "tok-live"),
            mock.patch.object(auth, "_sessions", None),
            mock.patch.object(ck, "MAX_BODY_BYTES", 4096),
        ]
        for p in cls.patches:
            p.start()
        cls.srv = ck.V4Server(("127.0.0.1", 0), ck.CockpitHandler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        for p in cls.patches:
            p.stop()
        cls.tmp.cleanup()

    def req(self, method, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def test_public_health_and_pages(self):
        code, _, body = self.req("GET", "/health")
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)["ok"])
        self.assertEqual(self.req("GET", "/stash")[0], 200)
        self.assertEqual(self.req("GET", "/ops")[0], 200)

    def test_unknown_route_is_json_404(self):
        code, _, body = self.req("GET", "/api/nope")
        self.assertEqual(code, 404)
        self.assertFalse(json.loads(body)["ok"])

    def test_auth_status_shape(self):
        code, _, body = self.req("GET", "/api/auth/status")
        d = json.loads(body)
        self.assertEqual(code, 200)
        self.assertEqual(d["tier"], "loopback")
        self.assertTrue(d["authenticated"])

    def test_services_endpoint(self):
        code, _, body = self.req("GET", "/api/services")
        d = json.loads(body)
        self.assertEqual(code, 200)
        self.assertTrue(any(s["unit"] == "aios-cockpit.service" for s in d["services"]))

    def test_network_endpoint_uses_registry(self):
        d = json.loads(self.req("GET", "/api/network")[2])
        self.assertGreater(len(d["services"]), 8)

    def test_pin_flow_blocks_then_service_token_and_cookie_pass(self):
        self.assertEqual(self.req("POST", "/api/auth/pin", {"pin": "2468"})[0], 200)
        try:
            self.assertEqual(self.req("GET", "/api/pulse")[0], 401)  # loopback no longer trusted once PIN is on
            self.assertEqual(self.req("GET", "/api/pulse", headers={"Authorization": "Bearer tok-live"})[0], 200)
            self.assertEqual(self.req("POST", "/api/auth/login", {"pin": "0000"})[0], 403)
            code, hdrs, _ = self.req("POST", "/api/auth/login", {"pin": "2468"})
            self.assertEqual(code, 200)
            cookie = hdrs["Set-Cookie"].split(";")[0]
            self.assertEqual(self.req("GET", "/api/pulse", headers={"Cookie": cookie})[0], 200)
            self.assertIn("HttpOnly", hdrs["Set-Cookie"])
        finally:
            self.req("POST", "/api/auth/pin", {"pin": ""}, headers={"Authorization": "Bearer tok-live"})
        self.assertEqual(self.req("GET", "/api/pulse")[0], 200)

    def test_login_rate_limited(self):
        auth._fail.clear()
        self.req("POST", "/api/auth/pin", {"pin": "1357"})
        try:
            codes = [self.req("POST", "/api/auth/login", {"pin": "bad"})[0] for _ in range(auth.LOGIN_MAX_FAILS + 1)]
            self.assertEqual(codes[-1], 429)
        finally:
            auth._fail.clear()
            self.req("POST", "/api/auth/pin", {"pin": ""}, headers={"Authorization": "Bearer tok-live"})

    def test_body_too_large_413(self):
        code, _, body = self.req("POST", "/api/vision/analyze", {"x": "a" * 8000})
        self.assertEqual(code, 413)

    def test_invalid_json_400(self):
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/vision/analyze", data=b"{nope", method="POST", headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(r, timeout=5)
            self.fail("expected 400")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 400)

    def test_vision_requires_source_and_rejects_bad_kind(self):
        self.assertEqual(self.req("POST", "/api/vision/analyze", {})[0], 400)
        self.assertEqual(self.req("POST", "/api/vision/analyze", {"source": {"kind": "file", "path": "/etc/passwd"}})[0], 400)

    def test_vision_analyze_end_to_end_mocked(self):
        fake = {"ok": True, "text": "mock answer", "model": "mm", "latency_ms": 3, "error": ""}
        with mock.patch.object(aios_vision, "_router_vision", return_value=fake), mock.patch.object(aios_vision, "HISTORY_FILE", Path(self.tmp.name) / "h.jsonl"):
            # body limit is patched to 4 KB, so use a tiny frame
            from PIL import Image

            buf = io.BytesIO()
            Image.new("RGB", (8, 8), (1, 2, 3)).save(buf, "PNG")
            code, _, body = self.req("POST", "/api/vision/analyze", {"source": {"kind": "frame", "image_b64": base64.b64encode(buf.getvalue()).decode()}, "engines": ["venice", "grok"]})
        d = json.loads(body)
        self.assertEqual(code, 200, d)
        self.assertEqual(len(d["results"]), 2)

    def test_media_file_path_traversal_blocked(self):
        for p in ("/etc/passwd", "../../../etc/passwd", "/home/arkan/.config/aios/secrets.env"):
            code, _, _ = self.req("GET", "/api/media/file?path=" + urllib.parse.quote(p))
            self.assertIn(code, (403, 404), p)

    def test_http_range_support(self):
        with tempfile.NamedTemporaryFile(delete=False, suffix=".apk") as fh:
            fh.write(bytes(range(256)) * 40)
            name = fh.name
        try:
            with mock.patch.object(self.ck, "EYE_APK_PATH", Path(name)):
                code, h, body = self.req("GET", "/api/eye/ota.apk", headers={"Range": "bytes=10-19"})
                self.assertEqual(code, 206)
                self.assertEqual(body, bytes(range(10, 20)))
                self.assertEqual(h["Content-Range"], "bytes 10-19/10240")
                code, h, body = self.req("GET", "/api/eye/ota.apk", headers={"Range": "bytes=-5"})
                self.assertEqual((code, len(body)), (206, 5))
                self.assertEqual(self.req("GET", "/api/eye/ota.apk", headers={"Range": "bytes=999999-"})[0], 416)
                code, h, body = self.req("GET", "/api/eye/ota.apk")
                self.assertEqual((code, len(body)), (200, 10240))
                self.assertEqual(h["Accept-Ranges"], "bytes")
        finally:
            os.unlink(name)

    def test_eye_circuit_breaker_fails_fast(self):
        self.ck._EYE_DOWN_UNTIL = __import__("time").time() + 30
        try:
            import time

            t0 = time.time()
            code, _, _ = self.req("GET", "/api/eye/status")
            self.assertEqual(code, 503)
            self.assertLess(time.time() - t0, 1.0)
        finally:
            self.ck._EYE_DOWN_UNTIL = 0.0


import urllib.parse  # noqa: E402

if __name__ == "__main__":
    unittest.main()
