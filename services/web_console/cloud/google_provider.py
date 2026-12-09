"""First-class Google Cloud provider: Google Drive v3 + Google Photos Library v1 via OAuth 2.0 PKCE."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
import urllib.parse
from typing import Any

import requests

from .base import CloudError, CloudProvider, guess_mime, is_image_name, is_media_name, is_video_name
from .store import CloudStore

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
GOOGLE_DRIVE_API = "https://www.googleapis.com/drive/v3"
GOOGLE_DRIVE_UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"
GOOGLE_PHOTOS_API = "https://photoslibrary.googleapis.com/v1"

DEFAULT_GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/photoslibrary.readonly",
    "https://www.googleapis.com/auth/userinfo.email",
]

READONLY_GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/photoslibrary.readonly",
    "https://www.googleapis.com/auth/userinfo.email",
]

ALLOWED_GOOGLE_MEDIA_HOSTS = (
    "lh3.googleusercontent.com",
    "lh4.googleusercontent.com",
    "lh5.googleusercontent.com",
    "lh6.googleusercontent.com",
    "googleusercontent.com",
    "drive.google.com",
    "www.googleapis.com",
    "photoslibrary.googleapis.com",
)

GOOGLE_WORKSPACE_EXPORTS = {
    "application/vnd.google-apps.document": ("application/pdf", ".pdf"),
    "application/vnd.google-apps.spreadsheet": ("text/csv", ".csv"),
    "application/vnd.google-apps.presentation": ("application/pdf", ".pdf"),
    "application/vnd.google-apps.drawing": ("image/png", ".png"),
}


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def parse_google_client_json(raw_json: str) -> tuple[str, str]:
    """Parse Google Cloud Console OAuth client_secret_*.json (installed or web)."""
    data = json.loads(raw_json)
    if not isinstance(data, dict):
        raise CloudError("Invalid Google OAuth JSON object", code="invalid_config", status=400)
    block = data.get("web") or data.get("installed") or data
    cid = str(block.get("client_id") or "").strip()
    csec = str(block.get("client_secret") or "").strip()
    if not cid:
        raise CloudError("Missing client_id in Google OAuth JSON", code="invalid_config", status=400)
    return cid, csec


def is_allowed_google_media_url(url: str) -> bool:
    if not url:
        return False
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    return any(host == h or host.endswith("." + h) for h in ALLOWED_GOOGLE_MEDIA_HOSTS)


class GoogleCloudProvider(CloudProvider):
    """Native Google OAuth 2.0 provider covering Google Drive files & Google Photos / Drive media."""

    def __init__(self, store: CloudStore, session: requests.Session | None = None):
        self.store = store
        self.http = session or requests.Session()

    def _client_creds(self, account: dict[str, Any]) -> tuple[str, str]:
        cfg = account.get("config") or {}
        cid = str(cfg.get("client_id") or os.environ.get("GOOGLE_CLIENT_ID") or "").strip()
        csec = str(cfg.get("client_secret") or os.environ.get("GOOGLE_CLIENT_SECRET") or "").strip()
        return cid, csec

    def build_oauth_start(
        self,
        account: dict[str, Any],
        *,
        redirect_uri: str,
        readonly: bool = False,
    ) -> dict[str, Any]:
        cid, _csec = self._client_creds(account)
        if not cid:
            raise CloudError(
                "Google OAuth Client ID is not configured yet. Enter your Google Cloud OAuth Client ID & Secret (or paste client_secret.json) first.",
                code="missing_oauth_client",
                status=400,
                needs_auth=True,
            )
        cfg = account.get("config") or {}
        scopes = cfg.get("scopes") or (READONLY_GOOGLE_SCOPES if readonly else DEFAULT_GOOGLE_SCOPES)
        if isinstance(scopes, str):
            scopes = [s for s in scopes.split() if s]

        verifier, challenge = _pkce_pair()
        state = self.store.create_oauth_state(
            account_id=str(account["id"]),
            provider="google",
            redirect_uri=redirect_uri,
            code_verifier=verifier,
        )
        params = {
            "client_id": cid,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(scopes),
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
        auth_url = f"{GOOGLE_AUTH_URL}?{urllib.parse.urlencode(params)}"
        return {
            "auth_url": auth_url,
            "redirect_uri": redirect_uri,
            "state": state,
            "scopes": scopes,
        }

    def exchange_oauth_code(
        self,
        account: dict[str, Any],
        *,
        code: str,
        redirect_uri: str,
        code_verifier: str = "",
    ) -> dict[str, Any]:
        cid, csec = self._client_creds(account)
        if not cid:
            raise CloudError("Missing Google OAuth Client ID", code="missing_oauth_client", status=400, needs_auth=True)
        code = code.strip()
        if "code=" in code and code.startswith("http"):
            parsed_q = urllib.parse.parse_qs(urllib.parse.urlsplit(code).query)
            code = (parsed_q.get("code") or [""])[0].strip()
        if not code:
            raise CloudError("Missing authorization code", code="missing_code", status=400)

        payload: dict[str, str] = {
            "client_id": cid,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        }
        if csec:
            payload["client_secret"] = csec
        if code_verifier:
            payload["code_verifier"] = code_verifier

        resp = self.http.post(GOOGLE_TOKEN_URL, data=payload, timeout=20)
        if resp.status_code >= 400:
            raise CloudError(
                f"Google token exchange failed ({resp.status_code}): {self._extract_error(resp)}",
                code="oauth_exchange_failed",
                status=400,
                needs_auth=True,
            )
        tok = resp.json()
        existing_tokens = dict((account.get("config") or {}).get("tokens") or {})
        now = int(time.time())
        tokens = {
            "access_token": tok.get("access_token", ""),
            "refresh_token": tok.get("refresh_token") or existing_tokens.get("refresh_token", ""),
            "token_type": tok.get("token_type", "Bearer"),
            "scope": tok.get("scope") or existing_tokens.get("scope", ""),
            "expires_at": now + int(tok.get("expires_in", 3500)),
        }
        email = ""
        display_name = ""
        try:
            u = self.http.get(
                GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {tokens['access_token']}"},
                timeout=10,
            )
            if u.status_code == 200:
                uj = u.json()
                email = str(uj.get("email") or "")
                display_name = str(uj.get("name") or "")
        except Exception:
            pass

        patch: dict[str, Any] = {"tokens": tokens}
        if email:
            patch["email"] = email
        if display_name:
            patch["display_name"] = display_name
        updated = self.store.update_account_config(str(account["id"]), patch)
        return updated or account

    def _get_access_token(self, account: dict[str, Any], *, force_refresh: bool = False) -> str:
        cfg = account.get("config") or {}
        tokens = dict(cfg.get("tokens") or {})
        access = str(tokens.get("access_token") or "")
        refresh = str(tokens.get("refresh_token") or "")
        expires_at = int(tokens.get("expires_at") or 0)
        now = int(time.time())

        if access and not force_refresh and (expires_at == 0 or expires_at > now + 60):
            return access
        if not refresh:
            raise CloudError(
                "Google account is not authorized yet. Click 'Connect Google OAuth' to authorize Drive & Photos access.",
                code="not_authorized",
                status=401,
                needs_auth=True,
            )
        cid, csec = self._client_creds(account)
        if not cid:
            raise CloudError("Missing Google OAuth client_id for token refresh", code="missing_oauth_client", status=401, needs_auth=True)
        payload = {
            "client_id": cid,
            "grant_type": "refresh_token",
            "refresh_token": refresh,
        }
        if csec:
            payload["client_secret"] = csec
        resp = self.http.post(GOOGLE_TOKEN_URL, data=payload, timeout=20)
        if resp.status_code >= 400:
            raise CloudError(
                f"Google token refresh failed ({resp.status_code}): {self._extract_error(resp)}",
                code="token_refresh_failed",
                status=401,
                needs_auth=True,
            )
        data = resp.json()
        tokens["access_token"] = str(data.get("access_token") or "")
        tokens["expires_at"] = now + int(data.get("expires_in", 3500))
        if data.get("scope"):
            tokens["scope"] = data["scope"]
        self.store.update_account_config(str(account["id"]), {"tokens": tokens})
        return tokens["access_token"]

    @staticmethod
    def _extract_error(resp: requests.Response) -> str:
        try:
            body = resp.json()
            if isinstance(body, dict):
                if "error_description" in body:
                    return str(body["error_description"])
                err = body.get("error")
                if isinstance(err, dict):
                    return str(err.get("message") or err)
                if err:
                    return str(err)
        except Exception:
            pass
        return (resp.text or resp.reason or "HTTP error")[:240]

    def _authed_request(
        self,
        account: dict[str, Any],
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        data: Any = None,
        headers: dict[str, str] | None = None,
        timeout: int = 25,
    ) -> requests.Response:
        token = self._get_access_token(account)
        req_headers = {"Authorization": f"Bearer {token}"}
        if headers:
            req_headers.update(headers)
        resp = self.http.request(
            method,
            url,
            params=params,
            json=json_body,
            data=data,
            headers=req_headers,
            timeout=timeout,
        )
        if resp.status_code == 401:
            # Retry once after token refresh
            token = self._get_access_token(account, force_refresh=True)
            req_headers["Authorization"] = f"Bearer {token}"
            resp = self.http.request(
                method,
                url,
                params=params,
                json=json_body,
                data=data,
                headers=req_headers,
                timeout=timeout,
            )
        return resp

    def status(self, account: dict[str, Any]) -> dict[str, Any]:
        cfg = account.get("config") or {}
        cid, _ = self._client_creds(account)
        tokens = cfg.get("tokens") or {}
        has_tokens = bool(tokens.get("access_token") or tokens.get("refresh_token"))
        if not cid:
            return {
                "connected": False,
                "state": "needs_config",
                "message": "Configure Google OAuth Client ID & Secret to enable Drive + Photos.",
                "quota": None,
            }
        if not has_tokens:
            return {
                "connected": False,
                "state": "needs_auth",
                "message": "OAuth client configured. Click 'Authorize Google' to sign in.",
                "quota": None,
            }
        try:
            resp = self._authed_request(
                account,
                "GET",
                f"{GOOGLE_DRIVE_API}/about",
                params={"fields": "user(displayName,emailAddress,photoLink),storageQuota(limit,usage,usageInDrive,usageInDriveTrash)"},
                timeout=15,
            )
            if resp.status_code == 401:
                return {
                    "connected": False,
                    "state": "needs_auth",
                    "message": "Google OAuth token expired or revoked. Re-authorize to reconnect.",
                    "quota": None,
                }
            if resp.status_code >= 400:
                return {
                    "connected": False,
                    "state": "error",
                    "message": f"Google Drive API error ({resp.status_code}): {self._extract_error(resp)}",
                    "quota": None,
                }
            body = resp.json()
            user = body.get("user") or {}
            sq = body.get("storageQuota") or {}
            total = int(sq.get("limit") or 0)
            used = int(sq.get("usage") or 0)
            trash = int(sq.get("usageInDriveTrash") or 0)
            quota = {
                "used_bytes": used,
                "total_bytes": total,
                "free_bytes": max(0, total - used) if total > 0 else None,
                "trash_bytes": trash,
            }
            if user.get("emailAddress") and user.get("emailAddress") != cfg.get("email"):
                self.store.update_account_config(
                    str(account["id"]),
                    {"email": user.get("emailAddress"), "display_name": user.get("displayName", "")},
                )
            scopes = str(tokens.get("scope") or "")
            return {
                "connected": True,
                "state": "connected",
                "message": f"Connected as {user.get('emailAddress') or cfg.get('email') or 'Google Account'}",
                "email": user.get("emailAddress") or cfg.get("email") or "",
                "display_name": user.get("displayName") or cfg.get("display_name") or "",
                "photos_scope": "photoslibrary" in scopes or "photospicker" in scopes,
                "drive_scope": "drive" in scopes,
                "quota": quota,
            }
        except CloudError as exc:
            return {
                "connected": False,
                "state": "needs_auth" if exc.needs_auth else "error",
                "message": exc.message,
                "quota": None,
            }
        except Exception as exc:
            return {
                "connected": False,
                "state": "error",
                "message": str(exc),
                "quota": None,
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
        folder_id = (path or "root").strip() or "root"
        clauses = ["trashed = false"]
        if query.strip():
            safe_q = query.strip().replace("\\", "\\\\").replace("'", "\\'")
            clauses.append(f"name contains '{safe_q}'")
        else:
            safe_f = folder_id.replace("'", "\\'")
            clauses.append(f"'{safe_f}' in parents")

        params: dict[str, Any] = {
            "q": " and ".join(clauses),
            "pageSize": min(max(int(limit), 1), 200),
            "orderBy": "folder,name_natural",
            "fields": "nextPageToken,files(id,name,mimeType,size,modifiedTime,parents,webViewLink,thumbnailLink,iconLink,imageMediaMetadata)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if page_token:
            params["pageToken"] = page_token

        resp = self._authed_request(account, "GET", f"{GOOGLE_DRIVE_API}/files", params=params)
        if resp.status_code >= 400:
            raise CloudError(
                f"Google Drive list failed ({resp.status_code}): {self._extract_error(resp)}",
                code="drive_list_failed",
                status=resp.status_code,
                needs_auth=(resp.status_code == 401),
            )
        payload = resp.json()
        entries: list[dict[str, Any]] = []
        for f in payload.get("files") or []:
            mt = str(f.get("mimeType") or "")
            is_dir = mt == "application/vnd.google-apps.folder"
            name = str(f.get("name") or "")
            entries.append(
                {
                    "id": str(f.get("id") or ""),
                    "name": name,
                    "path": str(f.get("id") or ""),
                    "is_dir": is_dir,
                    "mime_type": mt,
                    "size": int(f.get("size") or 0),
                    "modified_time": str(f.get("modifiedTime") or ""),
                    "web_url": str(f.get("webViewLink") or ""),
                    "has_thumb": bool(f.get("thumbnailLink")) or is_image_name(name, mt),
                    "thumb_url": str(f.get("thumbnailLink") or ""),
                    "is_media": (not is_dir) and is_media_name(name, mt),
                    "provider": "google",
                    "account_id": str(account["id"]),
                }
            )
        return {
            "path": folder_id,
            "parent": None if folder_id == "root" else "root",
            "entries": entries,
            "next_page_token": payload.get("nextPageToken") or "",
        }

    def list_albums(self, account: dict[str, Any]) -> list[dict[str, Any]]:
        albums: list[dict[str, Any]] = []
        try:
            resp = self._authed_request(
                account,
                "GET",
                f"{GOOGLE_PHOTOS_API}/albums",
                params={"pageSize": 50},
                timeout=15,
            )
            if resp.status_code == 200:
                for a in resp.json().get("albums") or []:
                    albums.append(
                        {
                            "id": str(a.get("id") or ""),
                            "title": str(a.get("title") or "Untitled Album"),
                            "item_count": int(a.get("mediaItemsCount") or 0),
                            "cover_url": str(a.get("coverPhotoBaseUrl") or ""),
                            "source": "google_photos",
                            "provider": "google",
                        }
                    )
        except Exception:
            pass
        return albums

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
        # Try Google Photos Library API first unless drive_media explicitly requested
        photos_err = ""
        if source in ("auto", "google_photos"):
            try:
                if album_id:
                    body: dict[str, Any] = {"albumId": album_id, "pageSize": min(max(limit, 1), 100)}
                    if page_token:
                        body["pageToken"] = page_token
                    resp = self._authed_request(
                        account,
                        "POST",
                        f"{GOOGLE_PHOTOS_API}/mediaItems:search",
                        json_body=body,
                    )
                else:
                    params: dict[str, Any] = {"pageSize": min(max(limit, 1), 100)}
                    if page_token:
                        params["pageToken"] = page_token
                    resp = self._authed_request(account, "GET", f"{GOOGLE_PHOTOS_API}/mediaItems", params=params)
                if resp.status_code == 200:
                    data = resp.json()
                    items: list[dict[str, Any]] = []
                    qlow = query.strip().lower()
                    for m in data.get("mediaItems") or []:
                        fname = str(m.get("filename") or m.get("id") or "photo")
                        desc = str(m.get("description") or "")
                        if qlow and qlow not in fname.lower() and qlow not in desc.lower():
                            continue
                        meta = m.get("mediaMetadata") or {}
                        base_url = str(m.get("baseUrl") or "")
                        mt = str(m.get("mimeType") or guess_mime(fname, "image/jpeg"))
                        items.append(
                            {
                                "id": str(m.get("id") or ""),
                                "filename": fname,
                                "mime_type": mt,
                                "is_video": is_video_name(fname, mt) or bool(meta.get("video")),
                                "width": int(meta.get("width") or 0),
                                "height": int(meta.get("height") or 0),
                                "creation_time": str(meta.get("creationTime") or ""),
                                "description": desc,
                                "thumb_url": f"{base_url}=w420-h420-c" if base_url else "",
                                "media_url": f"{base_url}=d" if base_url else "",
                                "web_url": str(m.get("productUrl") or ""),
                                "source": "google_photos",
                                "camera": (meta.get("photo") or {}).get("cameraModel") or "",
                                "provider": "google",
                                "account_id": str(account["id"]),
                            }
                        )
                    return {
                        "source": "google_photos",
                        "photos": items,
                        "next_page_token": data.get("nextPageToken") or "",
                        "note": "",
                    }
                photos_err = f"Google Photos API ({resp.status_code}): {self._extract_error(resp)}"
            except CloudError as exc:
                if exc.needs_auth and source == "google_photos":
                    raise
                photos_err = exc.message
            except Exception as exc:
                photos_err = str(exc)

            if source == "google_photos":
                raise CloudError(photos_err or "Google Photos API unavailable", code="photos_error", status=502)

        # Automatic Drive Media Library fallback (or explicit drive_media source)
        clauses = ["trashed = false", "(mimeType contains 'image/' or mimeType contains 'video/')"]
        if query.strip():
            safe_q = query.strip().replace("\\", "\\\\").replace("'", "\\'")
            clauses.append(f"name contains '{safe_q}'")
        params = {
            "q": " and ".join(clauses),
            "pageSize": min(max(int(limit), 1), 100),
            "orderBy": "modifiedTime desc",
            "fields": "nextPageToken,files(id,name,mimeType,size,modifiedTime,createdTime,webViewLink,thumbnailLink,imageMediaMetadata,videoMediaMetadata)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if page_token:
            params["pageToken"] = page_token
        resp = self._authed_request(account, "GET", f"{GOOGLE_DRIVE_API}/files", params=params)
        if resp.status_code >= 400:
            raise CloudError(
                f"Google Drive media query failed ({resp.status_code}): {self._extract_error(resp)}",
                code="drive_media_failed",
                status=resp.status_code,
                needs_auth=(resp.status_code == 401),
            )
        data = resp.json()
        photos: list[dict[str, Any]] = []
        for f in data.get("files") or []:
            mt = str(f.get("mimeType") or "")
            fname = str(f.get("name") or "")
            img_meta = f.get("imageMediaMetadata") or f.get("videoMediaMetadata") or {}
            photos.append(
                {
                    "id": str(f.get("id") or ""),
                    "path": str(f.get("id") or ""),
                    "filename": fname,
                    "mime_type": mt,
                    "size": int(f.get("size") or 0),
                    "is_video": is_video_name(fname, mt),
                    "width": int(img_meta.get("width") or 0),
                    "height": int(img_meta.get("height") or 0),
                    "creation_time": str(img_meta.get("time") or f.get("createdTime") or f.get("modifiedTime") or ""),
                    "description": "",
                    "thumb_url": str(f.get("thumbnailLink") or ""),
                    "media_url": "",
                    "web_url": str(f.get("webViewLink") or ""),
                    "source": "drive_media",
                    "camera": str(img_meta.get("cameraModel") or ""),
                    "provider": "google",
                    "account_id": str(account["id"]),
                }
            )
        note = ""
        if photos_err:
            note = f"Showing Google Drive Media Library (Google Photos API note: {photos_err})"
        return {
            "source": "drive_media",
            "photos": photos,
            "next_page_token": data.get("nextPageToken") or "",
            "note": note,
        }

    def create_folder(self, account: dict[str, Any], *, parent_path: str, name: str) -> dict[str, Any]:
        clean = name.strip()
        if not clean:
            raise CloudError("Folder name required", code="invalid_name", status=400)
        parent = (parent_path or "root").strip() or "root"
        body = {
            "name": clean,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent],
        }
        resp = self._authed_request(
            account,
            "POST",
            f"{GOOGLE_DRIVE_API}/files",
            params={"fields": "id,name,mimeType,modifiedTime,webViewLink"},
            json_body=body,
        )
        if resp.status_code >= 400:
            raise CloudError(
                f"Create folder failed ({resp.status_code}): {self._extract_error(resp)}",
                code="mkdir_failed",
                status=resp.status_code,
            )
        f = resp.json()
        return {
            "id": str(f.get("id") or ""),
            "name": str(f.get("name") or clean),
            "path": str(f.get("id") or ""),
            "is_dir": True,
            "mime_type": "application/vnd.google-apps.folder",
            "web_url": str(f.get("webViewLink") or ""),
        }

    def upload_file(
        self,
        account: dict[str, Any],
        *,
        parent_path: str,
        filename: str,
        data: bytes,
        mime_type: str = "",
    ) -> dict[str, Any]:
        clean = os.path.basename(filename.strip())
        if not clean:
            raise CloudError("Filename required", code="invalid_name", status=400)
        parent = (parent_path or "root").strip() or "root"
        mt = mime_type or guess_mime(clean)
        boundary = f"agy_cloud_{secrets.token_hex(12)}"
        meta = json.dumps({"name": clean, "parents": [parent]}).encode("utf-8")
        parts = [
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode("utf-8"),
            meta,
            f"\r\n--{boundary}\r\nContent-Type: {mt}\r\n\r\n".encode("utf-8"),
            data,
            f"\r\n--{boundary}--\r\n".encode("utf-8"),
        ]
        body = b"".join(parts)
        resp = self._authed_request(
            account,
            "POST",
            f"{GOOGLE_DRIVE_UPLOAD_API}/files",
            params={"uploadType": "multipart", "fields": "id,name,mimeType,size,modifiedTime,webViewLink"},
            data=body,
            headers={"Content-Type": f"multipart/related; boundary={boundary}"},
            timeout=120,
        )
        if resp.status_code >= 400:
            raise CloudError(
                f"Google Drive upload failed ({resp.status_code}): {self._extract_error(resp)}",
                code="upload_failed",
                status=resp.status_code,
            )
        f = resp.json()
        return {
            "id": str(f.get("id") or ""),
            "name": str(f.get("name") or clean),
            "path": str(f.get("id") or ""),
            "is_dir": False,
            "mime_type": str(f.get("mimeType") or mt),
            "size": int(f.get("size") or len(data)),
            "web_url": str(f.get("webViewLink") or ""),
        }

    def download_file(
        self,
        account: dict[str, Any],
        *,
        file_id: str = "",
        path: str = "",
        media_url: str = "",
    ) -> tuple[bytes, str, str]:
        if media_url:
            if not is_allowed_google_media_url(media_url):
                raise CloudError("Refused non-Google media URL", code="invalid_url", status=400)
            resp = self._authed_request(account, "GET", media_url, timeout=60)
            if resp.status_code >= 400:
                raise CloudError(f"Media download failed ({resp.status_code})", code="download_failed", status=resp.status_code)
            ct = resp.headers.get("Content-Type", "application/octet-stream").split(";")[0].strip()
            return resp.content, ct, (file_id or "photo")

        fid = (file_id or path).strip()
        if not fid:
            raise CloudError("Missing Google Drive file_id", code="missing_id", status=400)

        meta_resp = self._authed_request(
            account,
            "GET",
            f"{GOOGLE_DRIVE_API}/files/{urllib.parse.quote(fid, safe='')}",
            params={"fields": "id,name,mimeType,size", "supportsAllDrives": "true"},
        )
        if meta_resp.status_code >= 400:
            raise CloudError(
                f"Drive metadata lookup failed ({meta_resp.status_code}): {self._extract_error(meta_resp)}",
                code="not_found",
                status=meta_resp.status_code,
            )
        meta = meta_resp.json()
        name = str(meta.get("name") or fid)
        mt = str(meta.get("mimeType") or "application/octet-stream")

        if mt in GOOGLE_WORKSPACE_EXPORTS:
            exp_mime, ext = GOOGLE_WORKSPACE_EXPORTS[mt]
            resp = self._authed_request(
                account,
                "GET",
                f"{GOOGLE_DRIVE_API}/files/{urllib.parse.quote(fid, safe='')}/export",
                params={"mimeType": exp_mime},
                timeout=60,
            )
            if not name.lower().endswith(ext):
                name = name + ext
            mt = exp_mime
        else:
            resp = self._authed_request(
                account,
                "GET",
                f"{GOOGLE_DRIVE_API}/files/{urllib.parse.quote(fid, safe='')}",
                params={"alt": "media", "supportsAllDrives": "true"},
                timeout=90,
            )
        if resp.status_code >= 400:
            raise CloudError(
                f"Google Drive download failed ({resp.status_code}): {self._extract_error(resp)}",
                code="download_failed",
                status=resp.status_code,
            )
        return resp.content, mt, name

    def get_thumbnail(
        self,
        account: dict[str, Any],
        *,
        file_id: str = "",
        path: str = "",
        thumb_url: str = "",
        size: int = 360,
    ) -> tuple[bytes, str]:
        if thumb_url and is_allowed_google_media_url(thumb_url):
            resp = self._authed_request(account, "GET", thumb_url, timeout=20)
            if resp.status_code == 200 and resp.content:
                ct = resp.headers.get("Content-Type", "image/jpeg").split(";")[0].strip()
                return resp.content, ct
        # Fallback: fetch Drive thumbnailLink or direct bytes
        fid = (file_id or path).strip()
        if fid:
            meta_resp = self._authed_request(
                account,
                "GET",
                f"{GOOGLE_DRIVE_API}/files/{urllib.parse.quote(fid, safe='')}",
                params={"fields": "thumbnailLink,mimeType", "supportsAllDrives": "true"},
                timeout=15,
            )
            if meta_resp.status_code == 200:
                tlink = str(meta_resp.json().get("thumbnailLink") or "")
                if tlink and is_allowed_google_media_url(tlink):
                    tr = self._authed_request(account, "GET", tlink, timeout=20)
                    if tr.status_code == 200 and tr.content:
                        ct = tr.headers.get("Content-Type", "image/jpeg").split(";")[0].strip()
                        return tr.content, ct
        data, mt, _name = self.download_file(account, file_id=file_id, path=path)
        return data, mt

    def delete_file(self, account: dict[str, Any], *, file_id: str = "", path: str = "") -> dict[str, Any]:
        fid = (file_id or path).strip()
        if not fid:
            raise CloudError("Missing Google Drive file_id", code="missing_id", status=400)
        # Soft-trash by default for safety
        resp = self._authed_request(
            account,
            "PATCH",
            f"{GOOGLE_DRIVE_API}/files/{urllib.parse.quote(fid, safe='')}",
            params={"supportsAllDrives": "true"},
            json_body={"trashed": True},
        )
        if resp.status_code >= 400:
            raise CloudError(
                f"Trash file failed ({resp.status_code}): {self._extract_error(resp)}",
                code="delete_failed",
                status=resp.status_code,
            )
        return {"ok": True, "trashed": True, "id": fid}
