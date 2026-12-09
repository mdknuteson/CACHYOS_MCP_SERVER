"""First-class Apple iCloud provider (Drive + Photos + SRP/2FA + Rail B macOS peer) for Antigravity Web Console (:8110).

Bridges cleanly over loopback to MU-TH-UR 6000's native aios_icloud engine (:8100/api/icloud/*) using
pure Python stdlib + AIOS_SERVICE_TOKEN so both Cockpits (:8100 and :8110) and MCP (:8109) share one
trusted Apple 2FA session, cookie jar, and NVMe WebP thumbnail cache with zero duplicate 2FA prompts.
"""

from __future__ import annotations

import base64
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .base import CloudError, CloudProvider, guess_mime, is_image_name, is_media_name, is_video_name

COCKPIT_BASE = os.environ.get("AIOS_COCKPIT_URL", "http://127.0.0.1:8100").rstrip("/")
SECRETS_CANDIDATES = (
    Path.home() / ".config" / "aios" / "secrets.env",
    Path("/home/arkan/.config/aios/secrets.env"),
)


def _load_service_token() -> str:
    tok = (os.environ.get("AIOS_SERVICE_TOKEN") or "").strip()
    if tok:
        return tok
    for p in SECRETS_CANDIDATES:
        try:
            if p.is_file() and os.access(p, os.R_OK):
                for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = ln.strip()
                    if line.startswith("AIOS_SERVICE_TOKEN="):
                        val = line.split("=", 1)[1].strip().strip("\"'")
                        if val:
                            return val
        except OSError:
            continue
    return ""


class ICloudBridgeProvider(CloudProvider):
    """Native Apple iCloud Drive + Photos adapter backed by MU-TH-UR :8100 /api/icloud/*."""

    def __init__(self, *, cockpit_base: str | None = None, http_opener: Any = None):
        self.base = (cockpit_base or COCKPIT_BASE).rstrip("/")
        self._opener = http_opener or urllib.request.urlopen

    def _headers(self, *, json_body: bool = False) -> dict[str, str]:
        hdrs: dict[str, str] = {}
        tok = _load_service_token()
        if tok:
            hdrs["Authorization"] = f"Bearer {tok}"
        if json_body:
            hdrs["Content-Type"] = "application/json"
        return hdrs

    def _req_raw(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: int = 30,
    ) -> tuple[bytes, dict[str, str]]:
        url = f"{self.base}{path}"
        if params:
            q = urllib.parse.urlencode([(k, str(v)) for k, v in params.items() if v is not None and v != ""])
            if q:
                url = f"{url}?{q}"
        data = json.dumps(json_body).encode("utf-8") if json_body is not None else None
        req = urllib.request.Request(url, data=data, headers=self._headers(json_body=(data is not None)), method=method)
        try:
            with self._opener(req, timeout=timeout) as resp:
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return resp.read(), hdrs
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            msg = f"iCloud bridge HTTP {exc.code}"
            code = "icloud_error"
            needs_auth = exc.code == 401
            try:
                obj = json.loads(raw.decode("utf-8", errors="replace"))
                if isinstance(obj, dict):
                    msg = str(obj.get("error") or obj.get("message") or msg)
                    code = str(obj.get("code") or code)
                    needs_auth = bool(obj.get("needs_auth") or obj.get("needs_2fa") or needs_auth)
            except Exception:
                pass
            raise CloudError(msg, code=code, status=exc.code, needs_auth=needs_auth)
        except CloudError:
            raise
        except Exception as exc:
            raise CloudError(
                f"iCloud engine unreachable at {self.base} (ensure aios-cockpit.service is running): {exc}",
                code="icloud_bridge_unreachable",
                status=503,
            )

    def _req_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: int = 30,
    ) -> dict[str, Any]:
        raw, _hdrs = self._req_raw(method, path, params=params, json_body=json_body, timeout=timeout)
        return json.loads(raw.decode("utf-8"))

    # -------------------- Auth & Config --------------------

    def sync_config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for k in ("apple_id", "rail", "macos_peer_url", "readonly", "adp_enabled"):
            if k in cfg and cfg[k] is not None:
                payload[k] = cfg[k]
        if not payload:
            return self._req_json("GET", "/api/icloud/status", params={"probe": "0"})
        return self._req_json("POST", "/api/icloud/config", json_body=payload)

    def start_auth(self, *, apple_id: str, password: str) -> dict[str, Any]:
        return self._req_json("POST", "/api/icloud/auth/start", json_body={"apple_id": apple_id, "password": password}, timeout=45)

    def verify_2fa(self, *, code: str, challenge_id: str = "") -> dict[str, Any]:
        return self._req_json("POST", "/api/icloud/auth/2fa", json_body={"code": code, "challenge_id": challenge_id}, timeout=30)

    def disconnect(self) -> dict[str, Any]:
        return self._req_json("POST", "/api/icloud/auth/disconnect", json_body={})

    # -------------------- CloudProvider Implementation --------------------

    def status(self, account: dict[str, Any]) -> dict[str, Any]:
        st = self._req_json("GET", "/api/icloud/status", params={"probe": "0"})
        connected = bool(st.get("connected"))
        needs_2fa = bool(st.get("needs_2fa"))
        aid_masked = str(st.get("apple_id_masked") or "")
        rail = str(st.get("active_rail") or st.get("rail_preference") or "auto")
        ttl = st.get("ttl_days") or 0
        if connected:
            state = "connected"
            msg = f"Connected to Apple iCloud ({aid_masked or rail})" + (f" · trust TTL ~{ttl}d" if ttl else "")
        elif needs_2fa:
            state = "needs_auth"
            msg = "Apple 6-digit 2FA verification required — click Sign In / 2FA to complete."
        else:
            state = "needs_auth"
            msg = str(st.get("error") or "Sign in with your Apple ID + 6-digit 2FA to browse iCloud Drive & Photos.")
        return {
            "connected": connected,
            "state": state,
            "message": msg,
            "needs_2fa": needs_2fa,
            "apple_id_masked": aid_masked,
            "active_rail": rail,
            "ttl_days": ttl,
            "heif_available": bool(st.get("heif_available")),
            "readonly": bool(st.get("readonly")),
        }

    def list_files(
        self,
        account: dict[str, Any],
        *,
        path: str = "",
        query: str = "",
        page_token: str = "",
        limit: int = 100,
    ) -> dict[str, Any]:
        res = self._req_json(
            "GET",
            "/api/icloud/drive/files",
            params={"path": path, "q": query, "limit": limit},
            timeout=35,
        )
        entries: list[dict[str, Any]] = []
        for e in res.get("entries") or []:
            name = str(e.get("name") or "")
            mt = str(e.get("mime_type") or guess_mime(name))
            is_dir = bool(e.get("is_dir"))
            entries.append(
                {
                    "id": str(e.get("id") or e.get("path") or name),
                    "path": str(e.get("path") or e.get("id") or name),
                    "name": name,
                    "is_dir": is_dir,
                    "size": int(e.get("size") or 0),
                    "mime_type": mt,
                    "modified_time": str(e.get("modified_time") or ""),
                    "is_image": (not is_dir) and is_image_name(name, mt),
                    "is_video": (not is_dir) and is_video_name(name, mt),
                    "is_media": (not is_dir) and is_media_name(name, mt),
                }
            )
        return {
            "path": str(res.get("path") or path or ""),
            "breadcrumbs": res.get("breadcrumbs") or [{"id": "", "name": "iCloud Drive"}],
            "entries": entries,
            "next_page_token": "",
        }

    def list_albums(self, account: dict[str, Any]) -> list[dict[str, Any]]:
        res = self._req_json("GET", "/api/icloud/photos/albums", timeout=35)
        out: list[dict[str, Any]] = []
        for a in res.get("albums") or []:
            out.append(
                {
                    "id": str(a.get("title") or a.get("id") or "All Photos"),
                    "title": str(a.get("title") or "Album"),
                    "item_count": int(a.get("item_count") or 0),
                }
            )
        return out

    def list_photos(
        self,
        account: dict[str, Any],
        *,
        album_id: str = "",
        query: str = "",
        source: str = "auto",
        page_token: str = "",
        limit: int = 60,
    ) -> dict[str, Any]:
        offset = int(page_token) if str(page_token or "").isdigit() else 0
        res = self._req_json(
            "GET",
            "/api/icloud/photos",
            params={"album": album_id or "All Photos", "q": query, "offset": offset, "limit": limit},
            timeout=40,
        )
        photos: list[dict[str, Any]] = []
        for p in res.get("photos") or []:
            pid = str(p.get("id") or "")
            fname = str(p.get("filename") or f"{pid}.jpg")
            mt = str(p.get("mime_type") or guess_mime(fname, "image/jpeg"))
            photos.append(
                {
                    "id": pid,
                    "filename": fname,
                    "mime_type": mt,
                    "size": int(p.get("size") or 0),
                    "width": int(p.get("width") or 0),
                    "height": int(p.get("height") or 0),
                    "creation_time": str(p.get("creation_time") or ""),
                    "is_video": bool(p.get("is_video")),
                    "is_live_photo": bool(p.get("is_live_photo")),
                    "favorite": bool(p.get("favorite")),
                    "album": str(p.get("album") or album_id or "All Photos"),
                    "thumb_url": f"icloud-photo:{pid}",
                    "media_url": f"icloud-photo:{pid}",
                    "source": "icloud_photos",
                }
            )
        nxt = res.get("next_offset")
        return {
            "source": "icloud_photos",
            "photos": photos,
            "next_page_token": str(nxt) if nxt is not None else "",
            "note": f"Showing {len(photos)} iCloud Photo(s) (HEIC/Live Photos rendered as WebP).",
        }

    def create_folder(self, account: dict[str, Any], *, parent_path: str, name: str) -> dict[str, Any]:
        return self._req_json("POST", "/api/icloud/drive/folder", json_body={"parent_path": parent_path, "name": name})

    def upload_file(
        self,
        account: dict[str, Any],
        *,
        parent_path: str,
        filename: str,
        data: bytes,
        mime_type: str = "",
    ) -> dict[str, Any]:
        return self._req_json(
            "POST",
            "/api/icloud/drive/upload",
            json_body={
                "parent_path": parent_path,
                "filename": filename,
                "data_b64": base64.b64encode(data).decode("ascii"),
            },
            timeout=60,
        )

    def download_file(
        self,
        account: dict[str, Any],
        *,
        file_id: str = "",
        path: str = "",
        media_url: str = "",
    ) -> tuple[bytes, str, str]:
        # Photo download when media_url starts with icloud-photo: or file_id is a photo id without path
        if media_url.startswith("icloud-photo:"):
            pid = media_url.split(":", 1)[1]
            raw, hdrs = self._req_raw("GET", "/api/icloud/photos/media", params={"id": pid, "variant": "original"}, timeout=60)
            mt = hdrs.get("content-type", "image/jpeg").split(";")[0].strip()
            return raw, mt, f"{pid}.jpg"
        drive_path = (path or file_id or "").strip().lstrip("/")
        if not drive_path:
            raise CloudError("Missing iCloud file path or photo id", code="invalid_path", status=400)
        raw, hdrs = self._req_raw("GET", "/api/icloud/drive/download", params={"path": drive_path}, timeout=60)
        mt = hdrs.get("content-type", guess_mime(drive_path)).split(";")[0].strip()
        return raw, mt, os.path.basename(drive_path)

    def get_thumbnail(
        self,
        account: dict[str, Any],
        *,
        file_id: str = "",
        path: str = "",
        thumb_url: str = "",
        size: int = 360,
    ) -> tuple[bytes, str]:
        if thumb_url.startswith("icloud-photo:"):
            pid = thumb_url.split(":", 1)[1]
            raw, hdrs = self._req_raw("GET", "/api/icloud/photos/media", params={"id": pid, "variant": "thumb"}, timeout=45)
            mt = hdrs.get("content-type", "image/webp").split(";")[0].strip()
            return raw, mt
        if file_id and not path:
            raw, hdrs = self._req_raw("GET", "/api/icloud/photos/media", params={"id": file_id, "variant": "thumb"}, timeout=45)
            mt = hdrs.get("content-type", "image/webp").split(";")[0].strip()
            return raw, mt
        raw, mt, _name = self.download_file(account, file_id=file_id, path=path)
        return raw, mt

    def delete_file(self, account: dict[str, Any], *, file_id: str = "", path: str = "") -> dict[str, Any]:
        drive_path = (path or file_id or "").strip().lstrip("/")
        if not drive_path:
            raise CloudError("Missing iCloud Drive file path", code="invalid_path", status=400)
        return self._req_json("DELETE", "/api/icloud/drive/file", params={"path": drive_path})
