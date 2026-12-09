#!/mnt/nvme-fast/venvs/compute/bin/python
"""Unit & HTTP integration tests for Deck 11: Google Drive & Google Photos."""

from __future__ import annotations

import base64
import configparser
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, "/home/mknuteson/AI_OS")

import aios_cockpit  # noqa: E402
import aios_google_cloud as gc  # noqa: E402


class TestGoogleCloudManager(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.store_path = root / "google_cloud.json"
        self.picked_path = root / "google_photos_picked.json"
        self.rclone_conf = root / "rclone.conf"
        self.mount_dir = root / "GoogleDrive"
        self.sync_dir = root / "google-sync"

        # Seed a realistic rclone.conf [gdrive]
        self.rclone_conf.write_text(
            "[gdrive]\n"
            "type = drive\n"
            "client_id = 1234567890-rcloneclient.apps.googleusercontent.com\n"
            "client_secret = GOCSPX-super-secret-value\n"
            "scope = drive\n"
            'token = {"access_token":"old","token_type":"Bearer","refresh_token":"oldref","expiry":"0001-01-01T00:00:00Z"}\n',
            encoding="utf-8",
        )
        self.mgr = gc.GoogleCloudManager(
            store_path=self.store_path,
            picked_cache_path=self.picked_path,
            rclone_conf_path=self.rclone_conf,
            rclone_mount_dir=self.mount_dir,
            sync_dir=self.sync_dir,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_rclone_auto_seed_and_secret_redaction(self):
        st = self.mgr.status(probe_api=False)
        self.assertTrue(st["client_configured"])
        self.assertEqual(st["client_source"], "rclone_gdrive")
        self.assertTrue(st["has_client_secret"])
        self.assertEqual(st["state"], "needs_auth")
        raw = json.dumps(st)
        self.assertNotIn("GOCSPX-super-secret-value", raw)
        self.assertNotIn("oldref", raw)

    def test_parse_and_save_client_json(self):
        cfg_json = json.dumps({"installed": {"client_id": "99999-custom.apps.googleusercontent.com", "client_secret": "SEC-XYZ"}})
        st = self.mgr.save_config({"client_json": cfg_json, "readonly": True, "sync_rclone": False})
        self.assertEqual(st["client_source"], "client_json")
        self.assertTrue(st["readonly"])
        self.assertFalse(st["sync_rclone"])
        self.assertEqual(os.stat(self.store_path).st_mode & 0o777, 0o600)
        self.assertNotIn("SEC-XYZ", json.dumps(st))

    def test_ssrf_media_url_allowlist(self):
        self.assertTrue(gc.is_allowed_google_media_url("https://lh3.googleusercontent.com/abc=w480"))
        self.assertTrue(gc.is_allowed_google_media_url("https://www.googleapis.com/drive/v3/files/123"))
        self.assertFalse(gc.is_allowed_google_media_url("http://lh3.googleusercontent.com/abc"))
        self.assertFalse(gc.is_allowed_google_media_url("http://169.254.169.254/latest/meta-data"))
        self.assertFalse(gc.is_allowed_google_media_url("https://evil.example.com/lh3.googleusercontent.com"))

    def test_oauth_pkce_flow_and_rclone_sync(self):
        started = self.mgr.start_oauth(redirect_uri="http://127.0.0.1:8100/api/google/oauth/callback")
        self.assertIn("accounts.google.com/o/oauth2/v2/auth", started["auth_url"])
        self.assertIn("code_challenge_method=S256", started["auth_url"])
        state = started["state"]

        def fake_http(method, url, **kw):
            if url == gc.GOOGLE_TOKEN_URL:
                return 200, {}, json.dumps({
                    "access_token": "ya29.fresh-access",
                    "refresh_token": "1//fresh-refresh",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                    "scope": "https://www.googleapis.com/auth/drive https://www.googleapis.com/auth/photospicker.mediaitems.readonly",
                }).encode()
            if url == gc.GOOGLE_USERINFO_URL:
                return 200, {}, json.dumps({"email": "operator@nostromo.wy", "name": "Ripley"}).encode()
            if url.endswith("/about"):
                return 200, {}, json.dumps({
                    "user": {"displayName": "Ripley", "emailAddress": "operator@nostromo.wy"},
                    "storageQuota": {"limit": "1000000", "usage": "250000", "usageInDriveTrash": "1000"},
                }).encode()
            raise AssertionError(f"Unexpected HTTP call: {method} {url}")

        with mock.patch.object(self.mgr, "_http_raw", side_effect=fake_http), mock.patch("subprocess.run") as mrun:
            mrun.return_value = mock.Mock(returncode=0, stdout="active\n", stderr="")
            res = self.mgr.complete_oauth_callback(state=state, code="4/0AUTH_CODE")

        self.assertTrue(res["connected"])
        self.assertEqual(res["email"], "operator@nostromo.wy")
        self.assertTrue(res["drive_scope"])
        self.assertTrue(res["photos_picker_scope"])
        self.assertEqual(res["quota"]["used_bytes"], 250000)
        self.assertTrue(res["rclone_sync"]["synced"])

        # Confirm rclone.conf received the refreshed token and kept 0600 permissions
        cp = configparser.ConfigParser(interpolation=None)
        cp.read(self.rclone_conf, encoding="utf-8")
        rtok = json.loads(cp["gdrive"]["token"])
        self.assertEqual(rtok["access_token"], "ya29.fresh-access")
        self.assertEqual(rtok["refresh_token"], "1//fresh-refresh")
        self.assertEqual(os.stat(self.rclone_conf).st_mode & 0o777, 0o600)

    def test_drive_and_photos_picker_and_fallback(self):
        # Seed authorized tokens
        st = self.mgr._load_state()
        st["tokens"] = {"access_token": "tok-live", "refresh_token": "ref-live", "expires_at": 9_999_999_999, "scope": "drive photospicker"}
        self.mgr._save_state(st)

        def fake_http(method, url, **kw):
            params = kw.get("params") or {}
            if method == "GET" and url == f"{gc.GOOGLE_DRIVE_API}/files":
                if "image/" in str(params.get("q", "")):
                    return 200, {}, json.dumps({
                        "files": [{"id": "img1", "name": "bay.jpg", "mimeType": "image/jpeg", "size": "1234", "thumbnailLink": "https://lh3.googleusercontent.com/t1"}]
                    }).encode()
                return 200, {}, json.dumps({
                    "files": [
                        {"id": "dir1", "name": "Logs", "mimeType": "application/vnd.google-apps.folder"},
                        {"id": "doc1", "name": "Manifest", "mimeType": "application/vnd.google-apps.document", "size": "0"},
                    ]
                }).encode()
            if method == "GET" and url == f"{gc.GOOGLE_DRIVE_API}/files/doc1":
                return 200, {}, json.dumps({"id": "doc1", "name": "Manifest", "mimeType": "application/vnd.google-apps.document"}).encode()
            if method == "GET" and url == f"{gc.GOOGLE_DRIVE_API}/files/doc1/export":
                return 200, {}, b"%PDF-1.4 mock"
            if method == "POST" and url == f"{gc.GOOGLE_PICKER_API}/sessions":
                return 200, {}, json.dumps({"id": "sess-42", "pickerUri": "https://photos.google.com/picker/sess-42", "mediaItemsSet": False}).encode()
            if method == "GET" and url == f"{gc.GOOGLE_PICKER_API}/sessions/sess-42":
                return 200, {}, json.dumps({"id": "sess-42", "mediaItemsSet": True}).encode()
            if method == "GET" and url == f"{gc.GOOGLE_PICKER_API}/mediaItems":
                return 200, {}, json.dumps({
                    "mediaItems": [{
                        "id": "p1",
                        "type": "PHOTO",
                        "createTime": "2026-12-01T10:00:00Z",
                        "mediaFile": {"baseUrl": "https://lh3.googleusercontent.com/p1", "filename": "deck.jpg", "mimeType": "image/jpeg", "mediaFileMetadata": {"width": 1920, "height": 1080}},
                    }]
                }).encode()
            if method == "GET" and url.startswith(f"{gc.GOOGLE_PHOTOS_API}/mediaItems"):
                return 403, {}, json.dumps({"error": {"message": "Insufficient scopes"}}).encode()
            raise AssertionError(f"Unexpected HTTP: {method} {url}")

        with mock.patch.object(self.mgr, "_http_raw", side_effect=fake_http):
            # Drive list
            files = self.mgr.list_files(folder_id="root")
            self.assertEqual(len(files["entries"]), 2)
            self.assertTrue(files["entries"][0]["is_dir"])
            self.assertTrue(files["entries"][1]["is_workspace"])

            # Google Doc auto-export to PDF
            data, mt, name = self.mgr.download_file(file_id="doc1")
            self.assertEqual(mt, "application/pdf")
            self.assertEqual(name, "Manifest.pdf")
            self.assertTrue(data.startswith(b"%PDF"))

            # Before picking, auto falls back to Drive media
            auto_pre = self.mgr.list_photos(source="auto")
            self.assertEqual(auto_pre["source"], "drive_media")
            self.assertEqual(auto_pre["photos"][0]["filename"], "bay.jpg")

            # Photos Picker start & poll
            sess = self.mgr.start_photos_picker_session()
            self.assertEqual(sess["session_id"], "sess-42")
            polled = self.mgr.poll_photos_picker_session(session_id="sess-42")
            self.assertTrue(polled["ready"])
            self.assertEqual(polled["added"], 1)
            self.assertEqual(polled["photos"][0]["filename"], "deck.jpg")

            # Cached picker items persist and appear under picker source
            picked = self.mgr.list_photos(source="picker")
            self.assertEqual(len(picked["photos"]), 1)
            self.assertEqual(picked["photos"][0]["id"], "p1")


class TestGoogleCloudHTTPRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        aios_cockpit.load_all_decks()
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.mgr = gc.GoogleCloudManager(
            store_path=root / "google_cloud.json",
            picked_cache_path=root / "google_photos_picked.json",
            rclone_conf_path=root / "rclone.conf",
            rclone_mount_dir=root / "GoogleDrive",
            sync_dir=root / "google-sync",
        )
        cls.auth_patches = [
            mock.patch.object(aios_cockpit.auth, "PIN_FILE", root / "pin.json"),
            mock.patch.object(aios_cockpit.auth, "SESSIONS_FILE", root / "sessions.json"),
            mock.patch.object(aios_cockpit.auth, "_sessions", None),
        ]
        for p in cls.auth_patches:
            p.start()
        cls.srv = aios_cockpit.V4Server(("127.0.0.1", 0), aios_cockpit.CockpitHandler)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        for p in cls.auth_patches:
            p.stop()
        cls.tmp.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode() if body is not None else None
        hdrs = {"Content-Type": "application/json"} if body is not None else {}
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.headers.get("Content-Type", ""), r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Content-Type", ""), e.read()

    def test_deck_manifest_and_page_and_routes(self):
        with mock.patch("aios_google_cloud.get_manager", return_value=self.mgr):
            # 1. Deck 11 listed in /api/muthur/decks
            code, _, raw = self._req("GET", "/api/muthur/decks")
            self.assertEqual(code, 200)
            decks = json.loads(raw.decode())["decks"]
            ids = [d["id"] for d in decks]
            self.assertIn("cloud_google", ids)

            # 2. /google serves Amber Hull UI
            code, ct, raw = self._req("GET", "/google")
            self.assertEqual(code, 200)
            self.assertIn("text/html", ct)
            self.assertIn(b"GOOGLE DRIVE", raw)

            # 3. /api/google/status & /api/google/config
            code, _, raw = self._req("GET", "/api/google/status?probe=0")
            self.assertEqual(code, 200)
            st = json.loads(raw.decode())
            self.assertFalse(st["client_configured"])

            code, _, raw = self._req("POST", "/api/google/config", {"client_id": "111-test.apps.googleusercontent.com", "client_secret": "sec123"})
            self.assertEqual(code, 200)
            st2 = json.loads(raw.decode())
            self.assertTrue(st2["client_configured"])
            self.assertNotIn("sec123", raw.decode())

            # 4. /api/google/oauth/start
            code, _, raw = self._req("POST", "/api/google/oauth/start", {})
            self.assertEqual(code, 200)
            oa = json.loads(raw.decode())
            self.assertIn("accounts.google.com", oa["auth_url"])

            # 5. SSRF protection on /api/google/media/proxy
            code, _, raw = self._req("GET", "/api/google/media/proxy?url=" + urllib.parse.quote("http://127.0.0.1:8100/health"))
            self.assertEqual(code, 400)
            self.assertIn("Refused non-Google", raw.decode())

            # 6. Local sync listing
            code, _, raw = self._req("GET", "/api/google/local_sync")
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(raw.decode())["files"], [])


if __name__ == "__main__":
    unittest.main()
