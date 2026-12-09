#!/usr/bin/env python3
"""Unit and HTTP integration tests for the Cloud domain (Google + multi-cloud + local vault)."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from cloud.base import PROVIDER_CATALOG, CloudError
from cloud.google_provider import (
    GOOGLE_DRIVE_API,
    GOOGLE_PHOTOS_API,
    GOOGLE_TOKEN_URL,
    GOOGLE_USERINFO_URL,
    GoogleCloudProvider,
    is_allowed_google_media_url,
    parse_google_client_json,
)
from cloud.manager import CloudManager
from cloud.store import CloudStore, redact_account

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00"
    b"\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _FakeResp:
    def __init__(self, status_code: int = 200, json_data=None, content: bytes = b"", headers=None):
        self.status_code = status_code
        self._json = json_data
        self.content = content
        self.text = json.dumps(json_data) if json_data is not None else content.decode("utf-8", errors="replace")
        self.reason = "OK" if status_code < 400 else "ERR"
        self.headers = headers or {"Content-Type": "application/json"}

    def json(self):
        return self._json


class CloudDomainTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.store = CloudStore(self.tmp_dir / "cloud_cfg")
        self.mgr = CloudManager(store=self.store, rclone_bin="/nonexistent-rclone-for-unit-tests")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_provider_catalog_google_first(self) -> None:
        providers = self.mgr.list_providers()
        self.assertGreaterEqual(len(providers), 6)
        self.assertEqual(providers[0]["id"], "google")
        self.assertEqual(providers[0]["tier"], "primary")
        self.assertIn("files", providers[0]["capabilities"])
        self.assertIn("photos", providers[0]["capabilities"])
        ids = {p["id"] for p in providers}
        self.assertTrue({"google", "dropbox", "onedrive", "s3", "webdav", "local_vault"}.issubset(ids))

    def test_store_permissions_and_secret_redaction(self) -> None:
        acc = self.mgr.create_account(
            {
                "provider": "google",
                "auth_mode": "oauth",
                "label": "Google Primary",
                "client_id": "12345.apps.googleusercontent.com",
                "client_secret": "GOCSPX-super-secret-value-9999",
            }
        )
        # Never expose raw client_secret in redacted account
        dumped = json.dumps(acc)
        self.assertNotIn("GOCSPX-super-secret-value-9999", dumped)
        self.assertTrue(acc["config"]["has_client_secret"])
        # File mode must be 0600
        mode = stat.S_IMODE(os.stat(self.store.accounts_file).st_mode)
        self.assertEqual(mode, 0o600)

    def test_parse_google_client_json(self) -> None:
        cid, csec = parse_google_client_json('{"web":{"client_id":"cid-abc","client_secret":"sec-xyz"}}')
        self.assertEqual(cid, "cid-abc")
        self.assertEqual(csec, "sec-xyz")
        self.assertTrue(is_allowed_google_media_url("https://lh3.googleusercontent.com/abc=w400"))
        self.assertFalse(is_allowed_google_media_url("http://127.0.0.1:8110/secret"))
        self.assertFalse(is_allowed_google_media_url("https://evil.example.com/x"))

    def test_google_oauth_drive_and_photos_flow(self) -> None:
        acc = self.mgr.create_account(
            {
                "provider": "google",
                "auth_mode": "oauth",
                "label": "My Google",
                "client_id": "cid-123",
                "client_secret": "sec-456",
            }
        )
        acc_id = acc["id"]
        start = self.mgr.start_google_oauth(acc_id, redirect_uri="https://cachyos.tail68d22d.ts.net/api/cloud/oauth/google/callback")
        self.assertIn("accounts.google.com/o/oauth2/v2/auth", start["auth_url"])
        self.assertIn("code_challenge_method=S256", start["auth_url"])
        self.assertIn("photoslibrary.readonly", start["auth_url"])

        fake_sess = mock.MagicMock()

        def fake_post(url, data=None, timeout=20, **kwargs):
            if url == GOOGLE_TOKEN_URL:
                return _FakeResp(
                    200,
                    {
                        "access_token": "ya29.fake-access",
                        "refresh_token": "1//fake-refresh",
                        "expires_in": 3600,
                        "scope": "https://www.googleapis.com/auth/drive https://www.googleapis.com/auth/photoslibrary.readonly",
                    },
                )
            return _FakeResp(404, {"error": "unknown"})

        def fake_get(url, headers=None, timeout=10, **kwargs):
            if url == GOOGLE_USERINFO_URL:
                return _FakeResp(200, {"email": "commander@example.com", "name": "Commander"})
            return _FakeResp(404, {"error": "unknown"})

        def fake_request(method, url, params=None, json=None, data=None, headers=None, timeout=25):
            if url == f"{GOOGLE_DRIVE_API}/about":
                return _FakeResp(
                    200,
                    {
                        "user": {"emailAddress": "commander@example.com", "displayName": "Commander"},
                        "storageQuota": {"limit": "16106127360", "usage": "2147483648", "usageInDriveTrash": "0"},
                    },
                )
            if url == f"{GOOGLE_DRIVE_API}/files" and method == "GET":
                q = (params or {}).get("q", "")
                if "image/" in q:
                    return _FakeResp(
                        200,
                        {
                            "files": [
                                {
                                    "id": "drv-img-1",
                                    "name": "sunset.png",
                                    "mimeType": "image/png",
                                    "size": str(len(TINY_PNG)),
                                    "modifiedTime": "2026-12-01T12:00:00Z",
                                    "thumbnailLink": "https://lh3.googleusercontent.com/drv-thumb",
                                }
                            ]
                        },
                    )
                return _FakeResp(
                    200,
                    {
                        "files": [
                            {"id": "fld-1", "name": "Projects", "mimeType": "application/vnd.google-apps.folder"},
                            {"id": "doc-1", "name": "Ops Plan", "mimeType": "application/vnd.google-apps.document", "size": "0"},
                        ]
                    },
                )
            if url == f"{GOOGLE_PHOTOS_API}/albums":
                return _FakeResp(200, {"albums": [{"id": "alb-1", "title": "Field Shots", "mediaItemsCount": "12"}]})
            if url == f"{GOOGLE_PHOTOS_API}/mediaItems":
                return _FakeResp(
                    200,
                    {
                        "mediaItems": [
                            {
                                "id": "pho-1",
                                "filename": "IMG_001.jpg",
                                "mimeType": "image/jpeg",
                                "baseUrl": "https://lh3.googleusercontent.com/photo1",
                                "mediaMetadata": {"width": "1920", "height": "1080", "creationTime": "2026-12-02T10:00:00Z"},
                            }
                        ]
                    },
                )
            if url.startswith("https://lh3.googleusercontent.com/"):
                return _FakeResp(200, content=TINY_PNG, headers={"Content-Type": "image/png"})
            return _FakeResp(404, {"error": f"unhandled {method} {url}"})

        fake_sess.post.side_effect = fake_post
        fake_sess.get.side_effect = fake_get
        fake_sess.request.side_effect = fake_request
        self.mgr.google.http = fake_sess

        completed = self.mgr.complete_google_oauth_callback(state=start["state"], code="auth-code-xyz")
        self.assertEqual(completed["config"]["email"], "commander@example.com")
        self.assertNotIn("ya29.fake-access", json.dumps(completed))

        st = self.mgr.account_status(acc_id)
        self.assertTrue(st["connected"])
        self.assertEqual(st["quota"]["total_bytes"], 16106127360)

        files = self.mgr.list_files(acc_id)
        self.assertEqual(len(files["entries"]), 2)
        self.assertTrue(files["entries"][0]["is_dir"])

        albums = self.mgr.list_albums(acc_id)
        self.assertEqual(albums["albums"][0]["title"], "Field Shots")

        photos = self.mgr.list_photos(acc_id, source="google_photos")
        self.assertEqual(photos["source"], "google_photos")
        self.assertEqual(photos["photos"][0]["filename"], "IMG_001.jpg")

        drive_media = self.mgr.list_photos(acc_id, source="drive_media")
        self.assertEqual(drive_media["source"], "drive_media")
        self.assertEqual(drive_media["photos"][0]["filename"], "sunset.png")

        thumb_bytes, thumb_ct = self.mgr.get_thumbnail(acc_id, thumb_url="https://lh3.googleusercontent.com/photo1=w420")
        self.assertEqual(thumb_bytes, TINY_PNG)
        self.assertEqual(thumb_ct, "image/png")

    def test_local_vault_full_file_and_photo_lifecycle(self) -> None:
        vault = self.tmp_dir / "vault"
        (vault / "Vacation").mkdir(parents=True)
        (vault / "Vacation" / "beach.png").write_bytes(TINY_PNG)
        (vault / "notes.txt").write_text("hello cloud", encoding="utf-8")

        acc = self.mgr.create_account(
            {
                "provider": "local_vault",
                "auth_mode": "local_path",
                "label": "Test Vault",
                "local_path": str(vault),
            }
        )
        acc_id = acc["id"]
        st = self.mgr.account_status(acc_id)
        self.assertTrue(st["connected"])
        self.assertGreater(st["quota"]["total_bytes"], 0)

        listing = self.mgr.list_files(acc_id)
        names = [e["name"] for e in listing["entries"]]
        self.assertEqual(names, ["Vacation", "notes.txt"])

        # Search
        found = self.mgr.list_files(acc_id, query="beach")
        self.assertEqual(len(found["entries"]), 1)
        self.assertEqual(found["entries"][0]["path"], "Vacation/beach.png")

        # Albums & photos
        albums = self.mgr.list_albums(acc_id)
        self.assertEqual(albums["albums"][0]["title"], "Vacation")
        self.assertEqual(albums["albums"][0]["item_count"], 1)

        photos = self.mgr.list_photos(acc_id, album_id="Vacation")
        self.assertEqual(len(photos["photos"]), 1)
        self.assertEqual(photos["photos"][0]["filename"], "beach.png")

        # Mkdir + Upload + Download + Pull + Push + Delete
        self.mgr.create_folder(acc_id, parent_path="", name="Docs")
        up = self.mgr.upload_file(acc_id, parent_path="Docs", filename="hello.png", data=TINY_PNG, mime_type="image/png")
        self.assertEqual(up["path"], "Docs/hello.png")

        dl_bytes, dl_mime, dl_name = self.mgr.download_file(acc_id, path="Docs/hello.png")
        self.assertEqual(dl_bytes, TINY_PNG)
        self.assertEqual(dl_mime, "image/png")
        self.assertEqual(dl_name, "hello.png")

        pull_dir = self.tmp_dir / "pulled"
        pulled = self.mgr.pull_to_local(acc_id, path="Docs/hello.png", dest_dir=str(pull_dir))
        self.assertTrue(Path(pulled["local_path"]).is_file())

        # Path traversal must be rejected
        with self.assertRaises(CloudError) as ctx:
            self.mgr.download_file(acc_id, path="../../etc/passwd")
        self.assertEqual(ctx.exception.status, 403)

        self.mgr.delete_file(acc_id, path="Docs/hello.png")
        self.assertFalse((vault / "Docs" / "hello.png").exists())

    def test_http_endpoints_integration(self) -> None:
        import server as console_server

        vault = self.tmp_dir / "http_vault"
        vault.mkdir(parents=True)
        (vault / "snap.png").write_bytes(TINY_PNG)

        orig_mgr = console_server.CLOUD_MANAGER
        console_server.CLOUD_MANAGER = self.mgr
        httpd = console_server.ReusableThreadingHTTPServer(("127.0.0.1", 0), console_server.ConsoleHandler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"
        headers = {"Authorization": f"Bearer {console_server.AUTH_TOKEN}"}

        try:
            # 1. /cloud serves HTML
            with urllib.request.urlopen(f"{base}/cloud", timeout=5) as r:
                self.assertEqual(r.status, 200)
                self.assertIn("view-cloud", r.read().decode("utf-8"))

            # 2. Unauthenticated /api/cloud/overview rejected with 401
            with self.assertRaises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(f"{base}/api/cloud/overview", timeout=5)
            self.assertEqual(exc.exception.code, 401)

            # 3. Authenticated overview & create vault account
            req = urllib.request.Request(f"{base}/api/cloud/overview", headers=headers)
            with urllib.request.urlopen(req, timeout=5) as r:
                ov = json.loads(r.read().decode("utf-8"))
                self.assertEqual(ov["providers"][0]["id"], "google")

            create_req = urllib.request.Request(
                f"{base}/api/cloud/accounts",
                data=json.dumps(
                    {"provider": "local_vault", "auth_mode": "local_path", "label": "HTTP Vault", "local_path": str(vault)}
                ).encode("utf-8"),
                headers={**headers, "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(create_req, timeout=5) as r:
                self.assertEqual(r.status, 201)
                acc_id = json.loads(r.read().decode("utf-8"))["account"]["id"]

            # 4. List photos & fetch thumbnail via HTTP
            ph_req = urllib.request.Request(f"{base}/api/cloud/accounts/{acc_id}/photos", headers=headers)
            with urllib.request.urlopen(ph_req, timeout=5) as r:
                pdata = json.loads(r.read().decode("utf-8"))
                self.assertEqual(len(pdata["photos"]), 1)
                self.assertEqual(pdata["photos"][0]["filename"], "snap.png")

            th_req = urllib.request.Request(f"{base}/api/cloud/accounts/{acc_id}/thumb?path=snap.png", headers=headers)
            with urllib.request.urlopen(th_req, timeout=5) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(r.read(), TINY_PNG)

            # 5. Upstream Google needs_auth maps to HTTP 424 (NOT 401 console lock!)
            g_req = urllib.request.Request(
                f"{base}/api/cloud/accounts",
                data=json.dumps({"provider": "google", "auth_mode": "oauth", "label": "Unauth Google", "client_id": "cid-x"}).encode("utf-8"),
                headers={**headers, "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(g_req, timeout=5) as r:
                g_id = json.loads(r.read().decode("utf-8"))["account"]["id"]

            with self.assertRaises(urllib.error.HTTPError) as exc2:
                urllib.request.urlopen(urllib.request.Request(f"{base}/api/cloud/accounts/{g_id}/files", headers=headers), timeout=5)
            self.assertEqual(exc2.exception.code, 424)
            err_body = json.loads(exc2.exception.read().decode("utf-8"))
            self.assertTrue(err_body.get("needs_auth"))
        finally:
            httpd.shutdown()
            httpd.server_close()
            console_server.CLOUD_MANAGER = orig_mgr


if __name__ == "__main__":
    unittest.main(verbosity=2)
