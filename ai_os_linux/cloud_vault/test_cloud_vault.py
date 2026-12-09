#!/usr/bin/env python3
"""Unit & integration tests for Deck 12 — Unified Cloud Vault (Google Drive, Google Photos & iCloud)."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any

AI_OS_DIR = Path("/home/mknuteson/AI_OS")
if str(AI_OS_DIR) not in sys.path:
    sys.path.insert(0, str(AI_OS_DIR))

from PIL import Image

import aios_cloud_hub
import aios_google_cloud
import aios_icloud


def _make_png(color: tuple[int, int, int] = (255, 176, 0), size: tuple[int, int] = (64, 64)) -> bytes:
    buf = io.BytesIO()
    im = Image.new("RGB", size, color)
    # Draw distinct stripe so dHash is non-trivial
    for x in range(size[0] // 2):
        for y in range(size[1]):
            im.putpixel((x, y), (20, 20, 20))
    im.save(buf, format="PNG")
    return buf.getvalue()


class _FakeDriveNode:
    def __init__(self, name: str, ntype: str = "folder", data: bytes = b"", children: dict[str, "_FakeDriveNode"] | None = None):
        self.name = name
        self.type = ntype
        self._data = data
        self.size = len(data)
        self.date_modified = None
        self._children = children if children is not None else {}
        self.trashed = False

    def get_children(self) -> list["_FakeDriveNode"]:
        return [c for c in self._children.values() if not c.trashed]

    def __getitem__(self, key: str) -> "_FakeDriveNode":
        if key not in self._children or self._children[key].trashed:
            raise KeyError(key)
        return self._children[key]

    def mkdir(self, name: str) -> None:
        self._children[name] = _FakeDriveNode(name, "folder")

    def upload(self, fh: Any) -> None:
        raw = fh.read()
        fname = Path(getattr(fh, "name", "uploaded.bin")).name
        self._children[fname] = _FakeDriveNode(fname, "file", data=raw)

    def open(self, stream: bool = False) -> Any:
        return types.SimpleNamespace(content=self._data)

    def move_to_trash(self) -> None:
        self.trashed = True


class _FakePhoto:
    def __init__(self, pid: str, filename: str, raw: bytes, created: str = "2026-11-15T12:00:00+00:00"):
        self.id = pid
        self.filename = filename
        self._raw = raw
        self.size = len(raw)
        self.item_type = "image"
        self.is_live_photo = filename.lower().endswith(".heic")
        self.favorite = False
        self.dimensions = (64, 64)
        self.created = created
        self.versions = {"original": {}, "thumb": {}}

    def download(self, version: str = "original") -> Any:
        return types.SimpleNamespace(content=self._raw)


class _FakeAlbum:
    def __init__(self, aid: str, title: str, items: list[_FakePhoto]):
        self.id = aid
        self.title = title
        self._items = items

    def __iter__(self):
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def photo(self, pid: str) -> _FakePhoto | None:
        for p in self._items:
            if p.id == pid:
                return p
        return None


class _FakePyiCloudService:
    def __init__(self, apple_id: str, password: str | None = None, cookie_directory: str | None = None):
        self.apple_id = apple_id
        self.cookie_directory = cookie_directory
        self.requires_2fa = True
        self.is_trusted_session = False
        self.two_factor_delivery_notice = "Code sent to MacBook Pro"
        if cookie_directory:
            Path(cookie_directory).mkdir(parents=True, exist_ok=True)
            (Path(cookie_directory) / "session.cookie").write_text("fake-cookie", encoding="utf-8")

        self.drive = _FakeDriveNode(
            "root",
            "folder",
            children={
                "Notes": _FakeDriveNode(
                    "Notes",
                    "folder",
                    children={"plan.md": _FakeDriveNode("plan.md", "file", data=b"# Cockpit Plan\nWorks with iCloud & Google.\n")},
                ),
                "readme.txt": _FakeDriveNode("readme.txt", "file", data=b"Hello from iCloud Drive"),
            },
        )
        sample_png = _make_png()
        self._photos_list = [
            _FakePhoto("ic-photo-1", "IMG_1001.HEIC", sample_png, "2026-12-01T10:00:00+00:00"),
            _FakePhoto("ic-photo-2", "IMG_1002.JPG", _make_png((40, 120, 220)), "2026-12-02T14:30:00+00:00"),
        ]
        all_alb = _FakeAlbum("all", "All Photos", self._photos_list)
        self.photos = types.SimpleNamespace(all=all_alb, albums={"All Photos": all_alb, "Favorites": _FakeAlbum("fav", "Favorites", [self._photos_list[0]])})

    def validate_2fa_code(self, code: str) -> bool:
        if code == "654321":
            self.requires_2fa = False
            return True
        return False

    def trust_session(self) -> bool:
        self.is_trusted_session = True
        return True

    def logout(self) -> None:
        pass


class _FakeGoogleManager:
    def __init__(self, sample_png: bytes):
        self._png = sample_png

    def status(self, *, probe_api: bool = True) -> dict[str, Any]:
        return {
            "ok": True,
            "connected": True,
            "state": "connected",
            "message": "Connected as operator@example.com",
            "client_configured": True,
            "client_source": "rclone_gdrive",
            "client_id_masked": "7794523626...rcontent.com",
            "email": "operator@example.com",
            "readonly": True,
            "picked_photos_count": 1,
            "rclone": {"is_mounted": True, "conf_exists": True},
        }

    def list_files(self, *, folder_id: str = "root", query: str = "", limit: int = 100) -> dict[str, Any]:
        return {
            "ok": True,
            "breadcrumbs": [{"id": "root", "name": "My Drive"}],
            "entries": [
                {
                    "id": "gd-doc-1",
                    "name": "architecture.md",
                    "is_dir": False,
                    "is_image": False,
                    "is_video": False,
                    "mime_type": "text/markdown",
                    "size": 42,
                    "modified_time": "2026-12-03T12:00:00Z",
                }
            ],
        }

    def list_photos(self, *, source: str = "auto", query: str = "", limit: int = 60) -> dict[str, Any]:
        return {
            "ok": True,
            "source": "photos_picker",
            "photos": [
                {
                    "id": "gp-photo-1",
                    "filename": "IMG_1001.JPG",
                    "mime_type": "image/png",
                    "size": len(self._png),
                    "is_video": False,
                    "width": 64,
                    "height": 64,
                    "creation_time": "2026-12-01T10:00:00+00:00",
                    "thumb_url": "https://lh3.googleusercontent.com/fake-thumb",
                    "media_url": "https://lh3.googleusercontent.com/fake-full",
                    "source": "photos_picker",
                }
            ],
            "note": "",
        }

    def get_media_proxy(self, *, file_id: str = "", url: str = "") -> tuple[bytes, str]:
        return self._png, "image/png"

    def download_file(self, *, file_id: str = "", media_url: str = "", filename: str = "") -> tuple[bytes, str, str]:
        if file_id == "gd-doc-1":
            return b"# Google Drive Doc\nCockpit notes\n", "text/markdown", "architecture.md"
        return self._png, "image/png", filename or "IMG_1001.JPG"

    def upload_file(self, *, parent_id: str = "root", filename: str, data: bytes, mime_type: str = "") -> dict[str, Any]:
        return {"ok": True, "id": "gd-new-1", "name": filename, "size": len(data)}


class TestCloudVault(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_cloud_vault_")
        self.root = Path(self._tmp.name)
        self.sample_png = _make_png()
        self.icloud = aios_icloud.ICloudManager(
            session_path=self.root / "icloud_session.json",
            cookie_dir=self.root / "icloud_cookies",
            drive_sync_dir=self.root / "CLOUD" / "ICLOUD_DRIVE",
            photos_sync_dir=self.root / "CLOUD" / "ICLOUD_PHOTOS",
            thumb_cache_dir=self.root / "thumbs",
            service_factory=_FakePyiCloudService,
        )
        self.google = _FakeGoogleManager(self.sample_png)
        self.hub = aios_cloud_hub.CloudHub(
            db_path=self.root / "cloud_index.db",
            thumb_dir=self.root / "thumbs",
            local_cloud_root=self.root / "CLOUD",
            google_mgr=self.google,  # type: ignore[arg-type]
            icloud_mgr=self.icloud,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_icloud_srp_2fa_and_secret_hygiene(self) -> None:
        res = self.icloud.auth_start(apple_id="operator@icloud.com", password="SUPER_SECRET_PASSWORD")
        self.assertTrue(res["ok"])
        self.assertTrue(res["needs_2fa"])
        # Ensure password is NEVER written to session json
        raw_session = (self.root / "icloud_session.json").read_text(encoding="utf-8")
        self.assertNotIn("SUPER_SECRET_PASSWORD", raw_session)

        # Wrong 2FA rejected
        with self.assertRaises(aios_icloud.ICloudError):
            self.icloud.auth_verify_2fa(code="000000", challenge_id=res["challenge_id"])

        # Right 2FA trusts session
        ok2fa = self.icloud.auth_verify_2fa(code="654321", challenge_id=res["challenge_id"])
        self.assertEqual(ok2fa["status"], "connected")
        self.assertTrue(ok2fa["trusted"])

        st = self.icloud.status(probe=False)
        self.assertTrue(st["connected"])
        self.assertEqual(st["active_rail"], "linux")
        self.assertGreater(st["ttl_days"], 40)

    def test_icloud_drive_crud_and_readonly_lock(self) -> None:
        r = self.icloud.auth_start(apple_id="operator@icloud.com", password="pw")
        self.icloud.auth_verify_2fa(code="654321", challenge_id=r["challenge_id"])

        listing = self.icloud.list_drive(path="")
        names = [e["name"] for e in listing["entries"]]
        self.assertIn("Notes", names)
        self.assertIn("readme.txt", names)

        # Upload + mkdir + download
        self.icloud.create_drive_folder(parent_path="", name="Projects")
        up = self.icloud.upload_drive_file(parent_path="Projects", filename="hello.txt", data=b"nostromo")
        self.assertEqual(up["path"], "Projects/hello.txt")
        data, _mt, fn = self.icloud.download_drive_file(path="Projects/hello.txt")
        self.assertEqual(data, b"nostromo")
        self.assertEqual(fn, "hello.txt")

        # Enable readonly lock -> writes blocked
        self.icloud.save_config({"readonly": True})
        with self.assertRaises(aios_icloud.ICloudError) as ctx:
            self.icloud.create_drive_folder(parent_path="", name="Blocked")
        self.assertEqual(ctx.exception.code, "readonly_locked")
        with self.assertRaises(aios_icloud.ICloudError):
            self.icloud.trash_drive_file(path="Projects/hello.txt")

        # Unlock -> trash succeeds
        self.icloud.save_config({"readonly": False})
        tr = self.icloud.trash_drive_file(path="Projects/hello.txt")
        self.assertTrue(tr["trashed"])

    def test_unified_index_fts5_dedupe_and_cross_cloud_transfer(self) -> None:
        r = self.icloud.auth_start(apple_id="operator@icloud.com", password="pw")
        self.icloud.auth_verify_2fa(code="654321", challenge_id=r["challenge_id"])

        idx = self.hub.index_refresh(provider="all", cache_thumbs=True)
        self.assertEqual(idx["indexed"]["gdrive"], 1)
        self.assertEqual(idx["indexed"]["gphotos"], 1)
        self.assertEqual(idx["indexed"]["icloud_drive"], 2)
        self.assertEqual(idx["indexed"]["icloud_photos"], 2)

        # FTS5 search across Google & iCloud
        hits = self.hub.search(query="architecture")
        self.assertEqual(hits["count"], 1)
        self.assertEqual(hits["results"][0]["provider"], "gdrive")

        # Cross-cloud photo deduplication (same visual image in Google Photos & iCloud Photos collapses via dHash!)
        tl = self.hub.list_photos(provider="all", dedupe=True)
        self.assertGreaterEqual(tl["collapsed_duplicates"], 1)
        merged_card = [p for p in tl["photos"] if p["duplicate_count"] >= 2]
        self.assertTrue(merged_card, "Expected visually identical Google+iCloud photo to collapse")

        dups = self.hub.list_duplicates()
        self.assertGreaterEqual(dups["duplicate_groups"], 1)

        # Cross-cloud transfer: iCloud Drive -> Local /mnt/CLOUD
        xfer = self.hub.start_transfer(
            source_provider="icloud_drive",
            source_id="Notes/plan.md",
            target_provider="local",
            target_folder="ICLOUD_DRIVE",
            sync=True,
        )
        self.assertEqual(xfer["job"]["state"], "done")
        pulled = Path(xfer["job"]["result"]["local_path"])
        self.assertTrue(pulled.is_file())
        self.assertIn(b"Cockpit Plan", pulled.read_bytes())

        # Read text into FTS5
        txt = self.hub.read_text(provider="icloud_drive", item_id="Notes/plan.md")
        self.assertIn("Cockpit Plan", txt["text"])
        txt_hits = self.hub.search(query="Cockpit")
        self.assertGreaterEqual(txt_hits["count"], 1)

    def test_cockpit_routes_and_deck12_manifest(self) -> None:
        import aios_cockpit
        from muthur import DECK_MANIFEST

        self.assertTrue(any(d["id"] == "cloud_vault" for d in DECK_MANIFEST))
        for method, path in (
            ("GET", "/cloud"),
            ("GET", "/api/cloud/status"),
            ("POST", "/api/cloud/google/oauth/start"),
            ("GET", "/api/cloud/search"),
            ("GET", "/api/cloud/files"),
            ("GET", "/api/cloud/photos"),
            ("POST", "/api/cloud/transfer"),
            ("POST", "/api/cloud/dispatch"),
            ("GET", "/api/icloud/status"),
            ("POST", "/api/icloud/auth/start"),
            ("POST", "/api/icloud/auth/2fa"),
            ("GET", "/api/icloud/drive/files"),
            ("GET", "/api/icloud/photos"),
        ):
            r = aios_cockpit.find_route(method, path)
            self.assertIsNotNone(r, f"Missing route {method} {path}")

    def test_google_status_schema_mapping_and_icloud_offline_peer(self) -> None:
        st = self.hub.status(probe=False)
        g = st["providers"]["google"]
        self.assertTrue(g["connected"])
        self.assertEqual(g["email"], "operator@example.com")
        self.assertTrue(g["readonly"])
        self.assertEqual(g["client_source"], "rclone_gdrive")

        # Point iCloud at an unreachable peer in auto mode -> should NOT hang/error on peer,
        # should cleanly return 401 needs_auth for Rail A sign-in.
        self.icloud.save_config({"rail": "auto", "macos_peer_url": "http://127.0.0.1:1"})
        with self.assertRaises(aios_icloud.ICloudError) as ctx:
            self.icloud.list_drive(path="")
        self.assertEqual(ctx.exception.status, 401)
        self.assertTrue(ctx.exception.needs_auth)

    def test_domain_google_oauth_redirect_and_scopes(self) -> None:
        import cloud_vault.routes as cvr
        from muthur.core.router import Ctx

        gmgr = aios_google_cloud.GoogleCloudManager(
            store_path=self.root / "g.json",
            picked_cache_path=self.root / "gp.json",
            rclone_conf_path=self.root / "rclone.conf",
        )
        (self.root / "rclone.conf").write_text(
            "[gdrive]\ntype = drive\nclient_id = 7794523626-test.apps.googleusercontent.com\nclient_secret = test-sec\n",
            encoding="utf-8",
        )

        captured: list[tuple[int, dict[str, Any]]] = []

        class _FakeHandler:
            headers = {
                "Host": "cachyos.tail2c7e84.ts.net:10000",
                "Tailscale-User-Login": "mdknuteson@example.com",
                "X-Forwarded-Proto": "https",
            }

            def send_json(self, code: int, obj: Any, extra: Any = None) -> None:
                captured.append((code, obj))

        orig_get = aios_google_cloud.get_manager
        aios_google_cloud.get_manager = lambda: gmgr  # type: ignore[assignment]
        try:
            # 1. Auto mode with rclone_gdrive client on Tailscale domain -> loopback + modern scopes
            c1 = Ctx(_FakeHandler(), "POST", "/api/cloud/google/oauth/start", {}, "")  # type: ignore[arg-type]
            c1._body = {"redirect_mode": "auto"}
            cvr.r_cloud_google_oauth_start(c1)
            code1, res1 = captured[-1]
            self.assertEqual(code1, 200)
            self.assertEqual(res1["redirect_uri"], "http://127.0.0.1:8100/api/google/oauth/callback")
            self.assertTrue(res1["needs_manual_paste"])
            self.assertNotIn("photoslibrary.readonly", res1["auth_url"])

            # 2. Explicit domain mode + legacy photos scope opt-in
            c2 = Ctx(_FakeHandler(), "POST", "/api/cloud/google/oauth/start", {}, "")  # type: ignore[arg-type]
            c2._body = {"redirect_mode": "domain", "legacy_photos_library": True}
            cvr.r_cloud_google_oauth_start(c2)
            code2, res2 = captured[-1]
            self.assertEqual(code2, 200)
            self.assertEqual(res2["redirect_uri"], "https://cachyos.tail2c7e84.ts.net:10000/api/google/oauth/callback")
            self.assertFalse(res2["needs_manual_paste"])
            self.assertIn("photoslibrary.readonly", res2["auth_url"])
        finally:
            aios_google_cloud.get_manager = orig_get

    def test_cloud_html_no_broken_inline_json_onclick(self) -> None:
        html_txt = (AI_OS_DIR / "cloud_vault" / "web" / "cloud.html").read_text(encoding="utf-8")
        self.assertNotIn('onclick="dispatchItem(', html_txt)
        self.assertNotIn('onclick="loadPane(\\\'\' + side + \'\\\',\' + JSON.stringify', html_txt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
