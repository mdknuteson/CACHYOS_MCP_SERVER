#!/usr/bin/env python3
"""
aios_google_cloud.py — Native Google Drive v3 + Google Photos (Picker & Library v1)
integration for USCSS NOSTROMO // MU-TH-UR 6000 (AI_OS Cockpit).

Pure Python stdlib (zero external pip deps) so it runs natively under the cockpit venv.
Features:
  - OAuth 2.0 + PKCE (S256), auto-seeded from host rclone.conf [gdrive] client creds
  - Secure token store at ~/.config/aios/google_cloud.json (chmod 600), secrets never leaked
  - Automatic token sync back to ~/.config/rclone/rclone.conf [gdrive] + rclone-gdrive heal
  - Google Drive v3: browse, breadcrumbs, search, mkdir, upload, download, Workspace export, soft-trash
  - Google Photos: Picker API v1 (2025+ compliant) + Library API v1 + Drive Media Library fallback
  - Safe allowlisted media/thumbnail proxy, pull-to-local sync, and 1-click Companion Studio Ref import
"""

from __future__ import annotations

import base64
import configparser
import datetime as dt
import hashlib
import json
import mimetypes
import os
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
GOOGLE_DRIVE_API = "https://www.googleapis.com/drive/v3"
GOOGLE_DRIVE_UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"
GOOGLE_PHOTOS_API = "https://photoslibrary.googleapis.com/v1"
GOOGLE_PICKER_API = "https://photospicker.googleapis.com/v1"

DEFAULT_SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/photospicker.mediaitems.readonly",
    "https://www.googleapis.com/auth/photoslibrary.readonly",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
]

READONLY_SCOPES = [
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/photospicker.mediaitems.readonly",
    "https://www.googleapis.com/auth/photoslibrary.readonly",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
]

ALLOWED_MEDIA_HOSTS = (
    "lh3.googleusercontent.com",
    "lh4.googleusercontent.com",
    "lh5.googleusercontent.com",
    "lh6.googleusercontent.com",
    "googleusercontent.com",
    "drive.google.com",
    "www.googleapis.com",
    "photoslibrary.googleapis.com",
    "photospicker.googleapis.com",
)

GOOGLE_WORKSPACE_EXPORTS: dict[str, tuple[str, str]] = {
    "application/vnd.google-apps.document": ("application/pdf", ".pdf"),
    "application/vnd.google-apps.spreadsheet": ("text/csv", ".csv"),
    "application/vnd.google-apps.presentation": ("application/pdf", ".pdf"),
    "application/vnd.google-apps.drawing": ("image/png", ".png"),
}

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".heif", ".avif", ".tiff", ".svg"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".3gp"}

CONFIG_DIR = Path(os.environ.get("AIOS_CONFIG_DIR", str(Path.home() / ".config" / "aios")))
STORE_PATH = CONFIG_DIR / "google_cloud.json"
PICKED_CACHE_PATH = CONFIG_DIR / "google_photos_picked.json"
RCLONE_CONF_PATH = Path(os.environ.get("AIOS_RCLONE_CONF", str(Path.home() / ".config" / "rclone" / "rclone.conf")))
RCLONE_MOUNT_DIR = Path(os.environ.get("AIOS_GDRIVE_MOUNT", "/mnt/gdrive"))
DEFAULT_LOGIN_HINT = os.environ.get("AIOS_GOOGLE_LOGIN_HINT", "matthew.knuteson@gmail.com")
DEFAULT_SYNC_DIR = Path(os.environ.get("AIOS_GOOGLE_SYNC_DIR", "/mnt/nvme-fast/cloud-stack/google-sync"))
MAX_UPLOAD_BYTES = 28 * 1024 * 1024  # 28 MiB


class GoogleCloudError(Exception):
    def __init__(self, message: str, *, code: str = "google_error", status: int = 400, needs_auth: bool = False):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.needs_auth = needs_auth


def is_allowed_google_media_url(url: str) -> bool:
    if not url:
        return False
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    return any(host == h or host.endswith("." + h) for h in ALLOWED_MEDIA_HOSTS)


def guess_mime(filename: str, fallback: str = "application/octet-stream") -> str:
    mt, _ = mimetypes.guess_type(filename)
    return mt or fallback


def is_image(filename: str, mime_type: str = "") -> bool:
    if (mime_type or "").lower().startswith("image/"):
        return True
    return Path(filename).suffix.lower() in IMAGE_EXTS


def is_video(filename: str, mime_type: str = "") -> bool:
    if (mime_type or "").lower().startswith("video/"):
        return True
    return Path(filename).suffix.lower() in VIDEO_EXTS


def mask_client_id(cid: str) -> str:
    s = (cid or "").strip()
    if len(s) <= 14:
        return ("***" + s[-4:]) if s else ""
    return f"{s[:10]}...{s[-12:]}"


def parse_google_client_json(raw_json: str) -> tuple[str, str]:
    try:
        data = json.loads(raw_json)
    except Exception as exc:
        raise GoogleCloudError(f"Invalid Google OAuth JSON: {exc}", code="invalid_config", status=400)
    if not isinstance(data, dict):
        raise GoogleCloudError("Google OAuth JSON must be an object", code="invalid_config", status=400)
    block = data.get("web") or data.get("installed") or data
    if not isinstance(block, dict):
        raise GoogleCloudError("Malformed Google OAuth JSON structure", code="invalid_config", status=400)
    cid = str(block.get("client_id") or "").strip()
    csec = str(block.get("client_secret") or "").strip()
    if not cid:
        raise GoogleCloudError("Missing client_id in OAuth JSON", code="invalid_config", status=400)
    return cid, csec


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def _atomic_write_json(path: Path, data: Any, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    raw = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.write(fd, raw.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _extract_http_error(body_bytes: bytes, fallback: str = "HTTP error") -> str:
    txt = body_bytes.decode("utf-8", errors="replace").strip()
    if txt:
        try:
            obj = json.loads(txt)
            if isinstance(obj, dict):
                if obj.get("error_description"):
                    return str(obj["error_description"])
                err = obj.get("error")
                if isinstance(err, dict):
                    return str(err.get("message") or err)
                if err:
                    return str(err)
        except Exception:
            pass
        return txt[:280]
    return fallback


class GoogleCloudManager:
    """Thread-safe Google Drive + Google Photos manager backed by pure stdlib HTTP."""

    def __init__(
        self,
        *,
        store_path: Path | None = None,
        picked_cache_path: Path | None = None,
        rclone_conf_path: Path | None = None,
        rclone_mount_dir: Path | None = None,
        sync_dir: Path | None = None,
    ) -> None:
        self.store_path = store_path or STORE_PATH
        self.picked_cache_path = picked_cache_path or PICKED_CACHE_PATH
        self.rclone_conf_path = rclone_conf_path or RCLONE_CONF_PATH
        self.rclone_mount_dir = rclone_mount_dir or RCLONE_MOUNT_DIR
        self.sync_dir = sync_dir or DEFAULT_SYNC_DIR
        self._lock = threading.RLock()
        self._oauth_states: dict[str, dict[str, Any]] = {}

    # -------------------- Store & Credential Seed --------------------

    def _read_rclone_gdrive(self) -> dict[str, str]:
        if not self.rclone_conf_path.is_file():
            return {}
        try:
            cp = configparser.ConfigParser(interpolation=None)
            cp.read(self.rclone_conf_path, encoding="utf-8")
            if "gdrive" in cp:
                return dict(cp["gdrive"])
            for sec in cp.sections():
                if (cp[sec].get("type") or "").strip().lower() == "drive":
                    return dict(cp[sec])
        except Exception:
            return {}
        return {}

    def _load_state(self) -> dict[str, Any]:
        with self._lock:
            state: dict[str, Any] = {}
            if self.store_path.is_file():
                try:
                    raw = json.loads(self.store_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        state = raw
                except Exception:
                    state = {}
            state.setdefault("oauth", {})
            state.setdefault("tokens", {})
            state.setdefault("user", {})
            state.setdefault("settings", {"readonly": False, "sync_rclone": True})
            state.setdefault("pending_states", {})
            return state

    def _save_state(self, state: dict[str, Any]) -> None:
        with self._lock:
            _atomic_write_json(self.store_path, state, mode=0o600)

    def _effective_client(self, state: dict[str, Any] | None = None) -> tuple[str, str, str]:
        """Return (client_id, client_secret, source_label)."""
        st = state if state is not None else self._load_state()
        oa = st.get("oauth") or {}
        cid = str(oa.get("client_id") or "").strip()
        csec = str(oa.get("client_secret") or "").strip()
        if cid:
            return cid, csec, str(oa.get("source") or "custom")
        env_cid = str(os.environ.get("GOOGLE_CLIENT_ID") or "").strip()
        env_csec = str(os.environ.get("GOOGLE_CLIENT_SECRET") or "").strip()
        if env_cid:
            return env_cid, env_csec, "env"
        rc = self._read_rclone_gdrive()
        rc_cid = str(rc.get("client_id") or "").strip()
        rc_csec = str(rc.get("client_secret") or "").strip()
        if rc_cid:
            return rc_cid, rc_csec, "rclone_gdrive"
        return "", "", "unconfigured"

    def save_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        st = self._load_state()
        oa = dict(st.get("oauth") or {})
        settings = dict(st.get("settings") or {})

        raw_json = str(payload.get("client_json") or "").strip()
        if raw_json:
            cid, csec = parse_google_client_json(raw_json)
            oa["client_id"] = cid
            if csec:
                oa["client_secret"] = csec
            oa["source"] = "client_json"
        else:
            if "client_id" in payload and str(payload.get("client_id") or "").strip():
                oa["client_id"] = str(payload["client_id"]).strip()
                oa["source"] = "manual"
            if "client_secret" in payload and str(payload.get("client_secret") or "").strip():
                oa["client_secret"] = str(payload["client_secret"]).strip()

        if payload.get("use_rclone_client"):
            oa.pop("client_id", None)
            oa.pop("client_secret", None)
            oa["source"] = "rclone_gdrive"

        if "readonly" in payload:
            settings["readonly"] = bool(payload["readonly"])
        if "sync_rclone" in payload:
            settings["sync_rclone"] = bool(payload["sync_rclone"])

        st["oauth"] = oa
        st["settings"] = settings
        self._save_state(st)
        return self.status(probe_api=False)

    # -------------------- HTTP Helpers --------------------

    def _http_raw(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: int = 25,
    ) -> tuple[int, dict[str, str], bytes]:
        full_url = url
        if params:
            q = urllib.parse.urlencode([(k, str(v)) for k, v in params.items() if v is not None and v != ""])
            if q:
                full_url = f"{url}{'&' if '?' in url else '?'}{q}"
        req_headers = {"User-Agent": "AI_OS-MUTHUR-6000/5.1"}
        if headers:
            req_headers.update(headers)
        body = data
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
        req = urllib.request.Request(full_url, data=body, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp_hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return int(resp.status), resp_hdrs, resp.read()
        except urllib.error.HTTPError as exc:
            resp_hdrs = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
            try:
                err_body = exc.read()
            except Exception:
                err_body = b""
            return int(exc.code), resp_hdrs, err_body
        except urllib.error.URLError as exc:
            raise GoogleCloudError(f"Network error contacting Google: {exc.reason}", code="network_error", status=502)
        except TimeoutError:
            raise GoogleCloudError("Timed out waiting for Google API", code="timeout", status=504)

    def _get_access_token(self, *, force_refresh: bool = False) -> str:
        st = self._load_state()
        tokens = dict(st.get("tokens") or {})
        access = str(tokens.get("access_token") or "")
        refresh = str(tokens.get("refresh_token") or "")
        expires_at = int(tokens.get("expires_at") or 0)
        now = int(time.time())

        if access and not force_refresh and (expires_at == 0 or expires_at > now + 60):
            return access

        if not refresh:
            raise GoogleCloudError(
                "Google account is not authorized yet. Click 'CONNECT GOOGLE OAUTH' to authorize Drive & Photos.",
                code="not_authorized",
                status=401,
                needs_auth=True,
            )

        cid, csec, _src = self._effective_client(st)
        if not cid:
            raise GoogleCloudError(
                "Google OAuth Client ID is missing. Configure OAuth client credentials first.",
                code="missing_oauth_client",
                status=401,
                needs_auth=True,
            )

        form: dict[str, str] = {
            "client_id": cid,
            "grant_type": "refresh_token",
            "refresh_token": refresh,
        }
        if csec:
            form["client_secret"] = csec

        code, _hdrs, body = self._http_raw(
            "POST",
            GOOGLE_TOKEN_URL,
            data=urllib.parse.urlencode(form).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=20,
        )
        if code >= 400:
            raise GoogleCloudError(
                f"Google token refresh failed ({code}): {_extract_http_error(body)}. Click 'CONNECT GOOGLE OAUTH' to re-authorize.",
                code="token_refresh_failed",
                status=401,
                needs_auth=True,
            )

        tok = json.loads(body.decode("utf-8"))
        tokens["access_token"] = str(tok.get("access_token") or "")
        tokens["expires_at"] = now + int(tok.get("expires_in", 3500))
        if tok.get("scope"):
            tokens["scope"] = str(tok["scope"])
        st["tokens"] = tokens
        self._save_state(st)
        return tokens["access_token"]

    def _authed(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: int = 25,
    ) -> tuple[int, dict[str, str], bytes]:
        token = self._get_access_token(force_refresh=False)
        hdrs = dict(headers or {})
        hdrs["Authorization"] = f"Bearer {token}"
        code, rhdrs, body = self._http_raw(
            method, url, params=params, headers=hdrs, data=data, json_body=json_body, timeout=timeout
        )
        if code == 401:
            token = self._get_access_token(force_refresh=True)
            hdrs["Authorization"] = f"Bearer {token}"
            code, rhdrs, body = self._http_raw(
                method, url, params=params, headers=hdrs, data=data, json_body=json_body, timeout=timeout
            )
        return code, rhdrs, body

    # -------------------- OAuth 2.0 + PKCE Flow --------------------

    def start_oauth(self, *, redirect_uri: str, readonly: bool | None = None) -> dict[str, Any]:
        st = self._load_state()
        cid, _csec, src = self._effective_client(st)
        if not cid:
            raise GoogleCloudError(
                "Google OAuth Client ID is not configured. Paste client_secret.json or enter Client ID & Secret first.",
                code="missing_oauth_client",
                status=400,
                needs_auth=True,
            )

        ro = bool((st.get("settings") or {}).get("readonly", False)) if readonly is None else bool(readonly)
        scopes = READONLY_SCOPES if ro else DEFAULT_SCOPES

        verifier, challenge = _pkce_pair()
        state_tok = secrets.token_urlsafe(24)
        now = int(time.time())
        rec = {
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
            "created_at": now,
            "expires_at": now + 900,
            "readonly": ro,
        }
        with self._lock:
            self._oauth_states[state_tok] = rec
            pending = {k: v for k, v in (st.get("pending_states") or {}).items() if int(v.get("expires_at") or 0) > now}
            pending[state_tok] = rec
            st["pending_states"] = pending
            self._save_state(st)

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
            "state": state_tok,
        }
        if DEFAULT_LOGIN_HINT:
            params["login_hint"] = DEFAULT_LOGIN_HINT
        return {
            "ok": True,
            "auth_url": f"{GOOGLE_AUTH_URL}?{urllib.parse.urlencode(params)}",
            "redirect_uri": redirect_uri,
            "state": state_tok,
            "scopes": scopes,
            "client_source": src,
        }

    def _consume_oauth_state(self, state_tok: str) -> dict[str, Any] | None:
        now = int(time.time())
        with self._lock:
            rec = self._oauth_states.pop(state_tok, None)
            st = self._load_state()
            pending = dict(st.get("pending_states") or {})
            if rec is None:
                rec = pending.pop(state_tok, None)
            else:
                pending.pop(state_tok, None)
            st["pending_states"] = {k: v for k, v in pending.items() if int(v.get("expires_at") or 0) > now}
            self._save_state(st)
        if not rec or int(rec.get("expires_at") or 0) < now:
            return None
        return rec

    def complete_oauth_callback(self, *, state: str, code: str) -> dict[str, Any]:
        rec = self._consume_oauth_state(state)
        if not rec:
            raise GoogleCloudError("Invalid or expired OAuth state token. Start authorization again.", code="invalid_state", status=400)
        return self.exchange_oauth_code(
            code=code,
            redirect_uri=str(rec["redirect_uri"]),
            code_verifier=str(rec.get("code_verifier") or ""),
        )

    def exchange_oauth_code(
        self,
        *,
        code: str,
        redirect_uri: str = "",
        code_verifier: str = "",
    ) -> dict[str, Any]:
        raw_input = (code or "").strip()
        state_from_url = ""
        if raw_input.startswith(("http://", "https://")) or ("code=" in raw_input and "&" in raw_input):
            parsed = urllib.parse.urlsplit(raw_input)
            qs = urllib.parse.parse_qs(parsed.query)
            raw_input = (qs.get("code") or [""])[0].strip()
            state_from_url = (qs.get("state") or [""])[0].strip()
            if not redirect_uri and parsed.scheme and parsed.netloc:
                redirect_uri = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

        if state_from_url and not code_verifier:
            rec = self._consume_oauth_state(state_from_url)
            if rec:
                code_verifier = str(rec.get("code_verifier") or "")
                if not redirect_uri:
                    redirect_uri = str(rec.get("redirect_uri") or "")

        if not raw_input:
            raise GoogleCloudError("Missing Google OAuth authorization code", code="missing_code", status=400)

        st = self._load_state()
        cid, csec, _src = self._effective_client(st)
        if not cid:
            raise GoogleCloudError("Missing Google OAuth Client ID", code="missing_oauth_client", status=400)

        form: dict[str, str] = {
            "client_id": cid,
            "code": raw_input,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri or "http://127.0.0.1:8100/api/google/oauth/callback",
        }
        if csec:
            form["client_secret"] = csec
        if code_verifier:
            form["code_verifier"] = code_verifier

        http_code, _hdrs, body = self._http_raw(
            "POST",
            GOOGLE_TOKEN_URL,
            data=urllib.parse.urlencode(form).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=20,
        )
        if http_code >= 400:
            raise GoogleCloudError(
                f"Google token exchange failed ({http_code}): {_extract_http_error(body)}",
                code="oauth_exchange_failed",
                status=400,
                needs_auth=True,
            )

        tok = json.loads(body.decode("utf-8"))
        existing = dict(st.get("tokens") or {})
        now = int(time.time())
        tokens = {
            "access_token": str(tok.get("access_token") or ""),
            "refresh_token": str(tok.get("refresh_token") or existing.get("refresh_token") or ""),
            "token_type": str(tok.get("token_type") or "Bearer"),
            "scope": str(tok.get("scope") or existing.get("scope") or ""),
            "expires_at": now + int(tok.get("expires_in", 3500)),
            "updated_at": now,
        }

        user_info = dict(st.get("user") or {})
        try:
            ucode, _uh, ubody = self._http_raw(
                "GET",
                GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {tokens['access_token']}"},
                timeout=10,
            )
            if ucode == 200:
                uj = json.loads(ubody.decode("utf-8"))
                user_info = {
                    "email": str(uj.get("email") or ""),
                    "name": str(uj.get("name") or ""),
                    "picture": str(uj.get("picture") or ""),
                }
        except Exception:
            pass

        st["tokens"] = tokens
        st["user"] = user_info
        self._save_state(st)

        rclone_res: dict[str, Any] = {"synced": False}
        if bool((st.get("settings") or {}).get("sync_rclone", True)):
            try:
                rclone_res = self.sync_token_to_rclone(restart_service=True)
            except Exception as exc:
                rclone_res = {"synced": False, "error": str(exc)}

        out = self.status(probe_api=True)
        out["rclone_sync"] = rclone_res
        return out

    def disconnect(self) -> dict[str, Any]:
        st = self._load_state()
        st["tokens"] = {}
        st["user"] = {}
        self._save_state(st)
        return self.status(probe_api=False)

    # -------------------- rclone FUSE Mount Sync --------------------

    def rclone_status(self) -> dict[str, Any]:
        real_mount = os.path.realpath(str(self.rclone_mount_dir))
        mount_exists = Path(real_mount).exists()
        is_mounted = False
        try:
            is_mounted = os.path.ismount(real_mount)
        except Exception:
            is_mounted = False
        svc_state = "unknown"
        try:
            r = subprocess.run(
                ["systemctl", "is-active", "aios-gdrive.service"],
                capture_output=True,
                text=True,
                timeout=4,
            )
            svc_state = (r.stdout or r.stderr or "unknown").strip()
        except Exception:
            svc_state = "unavailable"
        return {
            "conf_exists": self.rclone_conf_path.is_file(),
            "mount_dir": real_mount,
            "mount_exists": mount_exists,
            "is_mounted": is_mounted,
            "service": "aios-gdrive.service",
            "service_state": svc_state,
            "expected_account": DEFAULT_LOGIN_HINT,
        }

    def sync_token_to_rclone(self, *, restart_service: bool = True) -> dict[str, Any]:
        """Mirror valid Drive OAuth token into ~/.config/rclone/rclone.conf [gdrive] so FUSE mount heals."""
        st = self._load_state()
        tokens = st.get("tokens") or {}
        if not tokens.get("access_token") or not tokens.get("refresh_token"):
            raise GoogleCloudError("No authorized Google token available to sync to rclone", code="not_authorized", status=401)
        cid, csec, _src = self._effective_client(st)

        cp = configparser.ConfigParser(interpolation=None)
        if self.rclone_conf_path.is_file():
            cp.read(self.rclone_conf_path, encoding="utf-8")
        if "gdrive" not in cp:
            cp["gdrive"] = {"type": "drive", "scope": "drive", "team_drive": ""}

        if cid:
            cp["gdrive"]["client_id"] = cid
        if csec:
            cp["gdrive"]["client_secret"] = csec

        exp_ts = int(tokens.get("expires_at") or (time.time() + 3500))
        exp_iso = dt.datetime.fromtimestamp(exp_ts, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
        rclone_tok = {
            "access_token": str(tokens["access_token"]),
            "token_type": str(tokens.get("token_type") or "Bearer"),
            "refresh_token": str(tokens["refresh_token"]),
            "expiry": exp_iso,
        }
        cp["gdrive"]["token"] = json.dumps(rclone_tok, separators=(",", ":"))

        self.rclone_conf_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.rclone_conf_path.with_suffix(".conf.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            cp.write(fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.rclone_conf_path)
        try:
            os.chmod(self.rclone_conf_path, 0o600)
        except OSError:
            pass

        restarted = False
        restart_msg = ""
        if restart_service:
            # Prefer aios-ops-agent loopback control plane (works under NoNewPrivileges=yes)
            try:
                tok = ""
                sec_file = CONFIG_DIR / "secrets.env"
                if sec_file.is_file():
                    for line in sec_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                        if line.startswith("AIOS_SERVICE_TOKEN="):
                            tok = line.split("=", 1)[1].strip().strip("'\"")
                            break
                if tok:
                    req = urllib.request.Request(
                        "http://127.0.0.1:8119/ctl",
                        data=json.dumps({"args": ["service", "restart", "aios-gdrive.service"]}).encode("utf-8"),
                        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=15) as resp:
                        body = json.loads(resp.read().decode("utf-8", errors="replace"))
                        restarted = bool(body.get("ok"))
                        restart_msg = str(body.get("output") or body.get("error") or "").strip()
            except Exception as exc:
                restart_msg = str(exc)
            if not restarted:
                try:
                    r = subprocess.run(
                        ["sudo", "-n", "systemctl", "restart", "aios-gdrive.service"],
                        capture_output=True,
                        text=True,
                        timeout=12,
                    )
                    restarted = r.returncode == 0
                    restart_msg = (r.stdout or r.stderr or restart_msg).strip()
                except Exception as exc:
                    restart_msg = str(exc)

        return {
            "ok": True,
            "synced": True,
            "restarted": restarted,
            "restart_msg": restart_msg,
            "rclone": self.rclone_status(),
        }

    # -------------------- Status --------------------

    def status(self, *, probe_api: bool = True) -> dict[str, Any]:
        st = self._load_state()
        cid, csec, src = self._effective_client(st)
        tokens = st.get("tokens") or {}
        user = st.get("user") or {}
        settings = st.get("settings") or {}
        has_tokens = bool(tokens.get("access_token") or tokens.get("refresh_token"))
        scopes_str = str(tokens.get("scope") or "")
        picked_items = self._load_picked_photos()

        base: dict[str, Any] = {
            "ok": True,
            "connected": False,
            "state": "needs_config" if not cid else ("needs_auth" if not has_tokens else "connected"),
            "message": "",
            "client_configured": bool(cid),
            "client_id_masked": mask_client_id(cid),
            "has_client_secret": bool(csec),
            "client_source": src,
            "readonly": bool(settings.get("readonly", False)),
            "sync_rclone": bool(settings.get("sync_rclone", True)),
            "email": str(user.get("email") or ""),
            "display_name": str(user.get("name") or ""),
            "scopes": [s for s in scopes_str.split() if s],
            "drive_scope": "drive" in scopes_str,
            "photos_picker_scope": "photospicker" in scopes_str,
            "photos_library_scope": "photoslibrary" in scopes_str,
            "picked_photos_count": len(picked_items),
            "quota": None,
            "rclone": self.rclone_status(),
            "sync_dir": str(self.sync_dir),
        }

        if not cid:
            base["message"] = "Configure Google OAuth Client ID & Secret (or paste client_secret.json) to connect."
            return base
        if not has_tokens:
            base["message"] = (
                f"OAuth client detected ({src}). Click 'CONNECT GOOGLE OAUTH' to authorize Drive & Photos"
                + (" (this also heals rclone-gdrive)." if base["rclone"]["conf_exists"] else ".")
            )
            return base
        if not probe_api:
            base["connected"] = True
            base["message"] = f"Authorized as {base['email'] or 'Google Account'}"
            return base

        try:
            code, _hdrs, body = self._authed(
                "GET",
                f"{GOOGLE_DRIVE_API}/about",
                params={"fields": "user(displayName,emailAddress,photoLink),storageQuota(limit,usage,usageInDrive,usageInDriveTrash)"},
                timeout=15,
            )
            if code == 401:
                base["connected"] = False
                base["state"] = "needs_auth"
                base["message"] = "Google OAuth token expired or revoked. Click 'CONNECT GOOGLE OAUTH' to re-authorize."
                return base
            if code >= 400:
                base["connected"] = False
                base["state"] = "error"
                base["message"] = f"Google Drive API error ({code}): {_extract_http_error(body)}"
                return base
            data = json.loads(body.decode("utf-8"))
            u = data.get("user") or {}
            sq = data.get("storageQuota") or {}
            total = int(sq.get("limit") or 0)
            used = int(sq.get("usage") or 0)
            trash = int(sq.get("usageInDriveTrash") or 0)
            email = str(u.get("emailAddress") or base["email"] or "")
            dname = str(u.get("displayName") or base["display_name"] or "")
            if email and email != user.get("email"):
                st["user"] = {"email": email, "name": dname, "picture": str(u.get("photoLink") or "")}
                self._save_state(st)
            base["connected"] = True
            base["state"] = "connected"
            base["email"] = email
            base["display_name"] = dname
            base["message"] = f"Connected as {email or 'Google Account'}"
            base["quota"] = {
                "used_bytes": used,
                "total_bytes": total,
                "free_bytes": max(0, total - used) if total > 0 else None,
                "trash_bytes": trash,
            }
            return base
        except GoogleCloudError as exc:
            base["connected"] = False
            base["state"] = "needs_auth" if exc.needs_auth else "error"
            base["message"] = exc.message
            return base
        except Exception as exc:
            base["connected"] = False
            base["state"] = "error"
            base["message"] = str(exc)
            return base

    # -------------------- Google Drive v3 --------------------

    def _breadcrumbs(self, folder_id: str) -> list[dict[str, str]]:
        if not folder_id or folder_id == "root":
            return [{"id": "root", "name": "My Drive"}]
        trail: list[dict[str, str]] = []
        cur = folder_id
        seen: set[str] = set()
        for _ in range(8):
            if not cur or cur == "root" or cur in seen:
                break
            seen.add(cur)
            code, _h, body = self._authed(
                "GET",
                f"{GOOGLE_DRIVE_API}/files/{urllib.parse.quote(cur, safe='')}",
                params={"fields": "id,name,parents", "supportsAllDrives": "true"},
                timeout=10,
            )
            if code != 200:
                break
            obj = json.loads(body.decode("utf-8"))
            trail.append({"id": str(obj.get("id") or cur), "name": str(obj.get("name") or cur)})
            parents = obj.get("parents") or []
            cur = str(parents[0]) if parents else "root"
        trail.reverse()
        return [{"id": "root", "name": "My Drive"}] + trail

    def list_files(
        self,
        *,
        folder_id: str = "root",
        query: str = "",
        kind: str = "all",
        page_token: str = "",
        limit: int = 100,
    ) -> dict[str, Any]:
        fid = (folder_id or "root").strip() or "root"
        clauses = ["trashed = false"]
        q = query.strip()
        if q:
            safe_q = q.replace("\\", "\\\\").replace("'", "\\'")
            clauses.append(f"name contains '{safe_q}'")
        else:
            safe_f = fid.replace("'", "\\'")
            clauses.append(f"'{safe_f}' in parents")

        k = (kind or "all").strip().lower()
        if k == "folders":
            clauses.append("mimeType = 'application/vnd.google-apps.folder'")
        elif k == "images":
            clauses.append("mimeType contains 'image/'")
        elif k == "videos":
            clauses.append("mimeType contains 'video/'")
        elif k == "docs":
            clauses.append("(mimeType contains 'application/vnd.google-apps.' or mimeType = 'application/pdf' or mimeType contains 'text/')")

        params: dict[str, Any] = {
            "q": " and ".join(clauses),
            "pageSize": min(max(int(limit), 1), 200),
            "orderBy": "folder,modifiedTime desc",
            "fields": "nextPageToken,files(id,name,mimeType,size,modifiedTime,createdTime,parents,webViewLink,thumbnailLink,iconLink,imageMediaMetadata,videoMediaMetadata)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if page_token:
            params["pageToken"] = page_token

        code, _h, body = self._authed("GET", f"{GOOGLE_DRIVE_API}/files", params=params)
        if code >= 400:
            raise GoogleCloudError(
                f"Google Drive list failed ({code}): {_extract_http_error(body)}",
                code="drive_list_failed",
                status=code,
                needs_auth=(code == 401),
            )
        payload = json.loads(body.decode("utf-8"))
        entries: list[dict[str, Any]] = []
        for f in payload.get("files") or []:
            mt = str(f.get("mimeType") or "")
            name = str(f.get("name") or "")
            is_dir = mt == "application/vnd.google-apps.folder"
            img_b = (not is_dir) and is_image(name, mt)
            vid_b = (not is_dir) and is_video(name, mt)
            entries.append(
                {
                    "id": str(f.get("id") or ""),
                    "name": name,
                    "is_dir": is_dir,
                    "mime_type": mt,
                    "size": int(f.get("size") or 0),
                    "modified_time": str(f.get("modifiedTime") or ""),
                    "created_time": str(f.get("createdTime") or ""),
                    "web_url": str(f.get("webViewLink") or ""),
                    "thumb_url": str(f.get("thumbnailLink") or ""),
                    "is_image": img_b,
                    "is_video": vid_b,
                    "is_media": img_b or vid_b,
                    "is_workspace": mt.startswith("application/vnd.google-apps.") and not is_dir,
                }
            )
        crumbs = [{"id": "root", "name": f"Search: {q}"}] if q else self._breadcrumbs(fid)
        parent = crumbs[-2]["id"] if len(crumbs) >= 2 else None
        return {
            "ok": True,
            "folder_id": fid,
            "parent": parent,
            "breadcrumbs": crumbs,
            "entries": entries,
            "next_page_token": str(payload.get("nextPageToken") or ""),
        }

    def create_folder(self, *, parent_id: str = "root", name: str) -> dict[str, Any]:
        clean = (name or "").strip()
        if not clean:
            raise GoogleCloudError("Folder name is required", code="invalid_name", status=400)
        parent = (parent_id or "root").strip() or "root"
        code, _h, body = self._authed(
            "POST",
            f"{GOOGLE_DRIVE_API}/files",
            params={"fields": "id,name,mimeType,modifiedTime,webViewLink"},
            json_body={
                "name": clean,
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [parent],
            },
        )
        if code >= 400:
            raise GoogleCloudError(f"Create folder failed ({code}): {_extract_http_error(body)}", code="mkdir_failed", status=code)
        f = json.loads(body.decode("utf-8"))
        return {
            "ok": True,
            "id": str(f.get("id") or ""),
            "name": str(f.get("name") or clean),
            "is_dir": True,
            "web_url": str(f.get("webViewLink") or ""),
        }

    def upload_file(
        self,
        *,
        parent_id: str = "root",
        filename: str,
        data: bytes,
        mime_type: str = "",
    ) -> dict[str, Any]:
        clean = os.path.basename((filename or "").strip())
        if not clean:
            raise GoogleCloudError("Filename is required", code="invalid_name", status=400)
        if len(data) > MAX_UPLOAD_BYTES:
            raise GoogleCloudError(f"File exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB upload limit", code="too_large", status=413)
        parent = (parent_id or "root").strip() or "root"
        mt = mime_type or guess_mime(clean)
        boundary = f"muthur_gdrive_{secrets.token_hex(12)}"
        meta = json.dumps({"name": clean, "parents": [parent]}).encode("utf-8")
        payload = b"".join(
            [
                f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode("utf-8"),
                meta,
                f"\r\n--{boundary}\r\nContent-Type: {mt}\r\n\r\n".encode("utf-8"),
                data,
                f"\r\n--{boundary}--\r\n".encode("utf-8"),
            ]
        )
        code, _h, body = self._authed(
            "POST",
            f"{GOOGLE_DRIVE_UPLOAD_API}/files",
            params={"uploadType": "multipart", "fields": "id,name,mimeType,size,modifiedTime,webViewLink"},
            data=payload,
            headers={"Content-Type": f"multipart/related; boundary={boundary}"},
            timeout=120,
        )
        if code >= 400:
            raise GoogleCloudError(f"Drive upload failed ({code}): {_extract_http_error(body)}", code="upload_failed", status=code)
        f = json.loads(body.decode("utf-8"))
        return {
            "ok": True,
            "id": str(f.get("id") or ""),
            "name": str(f.get("name") or clean),
            "mime_type": str(f.get("mimeType") or mt),
            "size": int(f.get("size") or len(data)),
            "web_url": str(f.get("webViewLink") or ""),
        }

    def push_local_file(self, *, local_path: str, parent_id: str = "root") -> dict[str, Any]:
        src = Path(local_path.strip()).expanduser().resolve()
        if not src.exists() or not src.is_file():
            raise GoogleCloudError(f"Local file not found: {src}", code="not_found", status=404)
        if src.stat().st_size > MAX_UPLOAD_BYTES:
            raise GoogleCloudError(f"Local file exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB upload limit", code="too_large", status=413)
        return self.upload_file(parent_id=parent_id, filename=src.name, data=src.read_bytes(), mime_type=guess_mime(src.name))

    def download_file(self, *, file_id: str = "", media_url: str = "", filename: str = "") -> tuple[bytes, str, str]:
        if media_url:
            if not is_allowed_google_media_url(media_url):
                raise GoogleCloudError("Refused non-Google media URL", code="invalid_url", status=400)
            code, hdrs, body = self._authed("GET", media_url, timeout=90)
            if code >= 400:
                raise GoogleCloudError(f"Google media download failed ({code}): {_extract_http_error(body)}", code="download_failed", status=code)
            ct = hdrs.get("content-type", "application/octet-stream").split(";")[0].strip()
            out_name = os.path.basename(filename.strip()) if filename.strip() else f"{file_id or 'google-photo'}{mimetypes.guess_extension(ct) or '.jpg'}"
            return body, ct, out_name

        fid = (file_id or "").strip()
        if not fid:
            raise GoogleCloudError("Missing file_id or media_url", code="missing_id", status=400)

        mcode, _mh, mbody = self._authed(
            "GET",
            f"{GOOGLE_DRIVE_API}/files/{urllib.parse.quote(fid, safe='')}",
            params={"fields": "id,name,mimeType,size", "supportsAllDrives": "true"},
        )
        if mcode >= 400:
            raise GoogleCloudError(f"Drive metadata lookup failed ({mcode}): {_extract_http_error(mbody)}", code="not_found", status=mcode)
        meta = json.loads(mbody.decode("utf-8"))
        name = str(meta.get("name") or filename or fid)
        mt = str(meta.get("mimeType") or "application/octet-stream")

        if mt in GOOGLE_WORKSPACE_EXPORTS:
            exp_mime, ext = GOOGLE_WORKSPACE_EXPORTS[mt]
            code, _h, body = self._authed(
                "GET",
                f"{GOOGLE_DRIVE_API}/files/{urllib.parse.quote(fid, safe='')}/export",
                params={"mimeType": exp_mime},
                timeout=90,
            )
            if not name.lower().endswith(ext):
                name += ext
            mt = exp_mime
        else:
            code, _h, body = self._authed(
                "GET",
                f"{GOOGLE_DRIVE_API}/files/{urllib.parse.quote(fid, safe='')}",
                params={"alt": "media", "supportsAllDrives": "true"},
                timeout=120,
            )
        if code >= 400:
            raise GoogleCloudError(f"Drive download failed ({code}): {_extract_http_error(body)}", code="download_failed", status=code)
        return body, mt, name

    def get_media_proxy(self, *, file_id: str = "", url: str = "") -> tuple[bytes, str]:
        if url:
            if not is_allowed_google_media_url(url):
                raise GoogleCloudError("Refused non-Google media URL", code="invalid_url", status=400)
            code, hdrs, body = self._authed("GET", url, timeout=30)
            if code == 200 and body:
                ct = hdrs.get("content-type", "image/jpeg").split(";")[0].strip()
                return body, ct
            if not file_id:
                raise GoogleCloudError(f"Media fetch failed ({code})", code="media_failed", status=code)

        fid = (file_id or "").strip()
        if not fid:
            raise GoogleCloudError("Missing file_id or url", code="missing_id", status=400)
        mcode, _mh, mbody = self._authed(
            "GET",
            f"{GOOGLE_DRIVE_API}/files/{urllib.parse.quote(fid, safe='')}",
            params={"fields": "thumbnailLink,mimeType", "supportsAllDrives": "true"},
            timeout=15,
        )
        if mcode == 200:
            tlink = str(json.loads(mbody.decode("utf-8")).get("thumbnailLink") or "")
            if tlink and is_allowed_google_media_url(tlink):
                tc, th, tb = self._authed("GET", tlink, timeout=25)
                if tc == 200 and tb:
                    return tb, th.get("content-type", "image/jpeg").split(";")[0].strip()
        data, mt, _name = self.download_file(file_id=fid)
        return data, mt

    def trash_file(self, *, file_id: str) -> dict[str, Any]:
        fid = (file_id or "").strip()
        if not fid:
            raise GoogleCloudError("Missing file_id", code="missing_id", status=400)
        code, _h, body = self._authed(
            "PATCH",
            f"{GOOGLE_DRIVE_API}/files/{urllib.parse.quote(fid, safe='')}",
            params={"supportsAllDrives": "true"},
            json_body={"trashed": True},
        )
        if code >= 400:
            raise GoogleCloudError(f"Trash file failed ({code}): {_extract_http_error(body)}", code="delete_failed", status=code)
        return {"ok": True, "trashed": True, "id": fid}

    # -------------------- Google Photos (Picker API v1 + Library v1 + Drive Media) --------------------

    def _load_picked_photos(self) -> list[dict[str, Any]]:
        if not self.picked_cache_path.is_file():
            return []
        try:
            data = json.loads(self.picked_cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("items"), list):
                return data["items"]
            if isinstance(data, list):
                return data
        except Exception:
            pass
        return []

    def _save_picked_photos(self, items: list[dict[str, Any]], session_id: str = "") -> None:
        _atomic_write_json(
            self.picked_cache_path,
            {"updated_at": int(time.time()), "session_id": session_id, "items": items[:500]},
            mode=0o600,
        )

    def clear_picked_photos(self) -> dict[str, Any]:
        self._save_picked_photos([], session_id="")
        return {"ok": True, "cleared": True}

    def start_photos_picker_session(self) -> dict[str, Any]:
        code, _h, body = self._authed("POST", f"{GOOGLE_PICKER_API}/sessions", json_body={}, timeout=20)
        if code >= 400:
            raise GoogleCloudError(
                f"Google Photos Picker API error ({code}): {_extract_http_error(body)}. "
                "Ensure 'Google Photos Picker API' is enabled in your Google Cloud project and re-authorize.",
                code="picker_start_failed",
                status=code,
                needs_auth=(code == 401),
            )
        sess = json.loads(body.decode("utf-8"))
        return {
            "ok": True,
            "session_id": str(sess.get("id") or ""),
            "picker_uri": str(sess.get("pickerUri") or ""),
            "polling_config": sess.get("pollingConfig") or {},
            "expire_time": str(sess.get("expireTime") or ""),
            "media_items_set": bool(sess.get("mediaItemsSet", False)),
        }

    def poll_photos_picker_session(self, *, session_id: str) -> dict[str, Any]:
        sid = (session_id or "").strip()
        if not sid:
            raise GoogleCloudError("session_id is required", code="missing_session", status=400)
        code, _h, body = self._authed("GET", f"{GOOGLE_PICKER_API}/sessions/{urllib.parse.quote(sid, safe='')}", timeout=20)
        if code >= 400:
            raise GoogleCloudError(f"Picker poll failed ({code}): {_extract_http_error(body)}", code="picker_poll_failed", status=code)
        sess = json.loads(body.decode("utf-8"))
        ready = bool(sess.get("mediaItemsSet", False))
        if not ready:
            return {"ok": True, "session_id": sid, "ready": False, "photos": []}

        # Fetch all picked items from this session
        items: list[dict[str, Any]] = []
        page_token = ""
        for _ in range(10):
            params: dict[str, Any] = {"sessionId": sid, "pageSize": 100}
            if page_token:
                params["pageToken"] = page_token
            ic, _ih, ib = self._authed("GET", f"{GOOGLE_PICKER_API}/mediaItems", params=params, timeout=25)
            if ic >= 400:
                raise GoogleCloudError(f"Picker mediaItems fetch failed ({ic}): {_extract_http_error(ib)}", code="picker_items_failed", status=ic)
            data = json.loads(ib.decode("utf-8"))
            for m in data.get("mediaItems") or []:
                mf = m.get("mediaFile") or {}
                meta = mf.get("mediaFileMetadata") or {}
                base_url = str(mf.get("baseUrl") or "")
                fname = str(mf.get("filename") or m.get("id") or "photo.jpg")
                mt = str(mf.get("mimeType") or guess_mime(fname, "image/jpeg"))
                mtype = str(m.get("type") or "").upper()
                is_vid = mtype == "VIDEO" or is_video(fname, mt)
                items.append(
                    {
                        "id": str(m.get("id") or ""),
                        "filename": fname,
                        "mime_type": mt,
                        "is_video": is_vid,
                        "width": int(meta.get("width") or 0),
                        "height": int(meta.get("height") or 0),
                        "creation_time": str(m.get("createTime") or ""),
                        "camera": str(meta.get("cameraModel") or ""),
                        "thumb_url": f"{base_url}=w480-h480-c" if base_url else "",
                        "media_url": f"{base_url}={'dv' if is_vid else 'd'}" if base_url else "",
                        "web_url": "",
                        "source": "photos_picker",
                        "fetched_at": int(time.time()),
                    }
                )
            page_token = str(data.get("nextPageToken") or "")
            if not page_token:
                break

        # Merge new picked items at top (dedup by id)
        existing = self._load_picked_photos()
        seen = {x["id"] for x in items if x.get("id")}
        merged = items + [x for x in existing if x.get("id") not in seen]
        self._save_picked_photos(merged, session_id=sid)

        return {"ok": True, "session_id": sid, "ready": True, "added": len(items), "photos": merged}

    def list_albums(self) -> dict[str, Any]:
        albums: list[dict[str, Any]] = []
        note = ""
        try:
            code, _h, body = self._authed("GET", f"{GOOGLE_PHOTOS_API}/albums", params={"pageSize": 50}, timeout=15)
            if code == 200:
                for a in json.loads(body.decode("utf-8")).get("albums") or []:
                    albums.append(
                        {
                            "id": str(a.get("id") or ""),
                            "title": str(a.get("title") or "Untitled Album"),
                            "item_count": int(a.get("mediaItemsCount") or 0),
                            "cover_url": str(a.get("coverPhotoBaseUrl") or ""),
                        }
                    )
            else:
                note = f"Google Photos Library Albums ({code}): {_extract_http_error(body)}"
        except GoogleCloudError as exc:
            note = exc.message
        except Exception as exc:
            note = str(exc)
        return {"ok": True, "albums": albums, "note": note}

    def list_photos(
        self,
        *,
        source: str = "auto",
        album_id: str = "",
        query: str = "",
        page_token: str = "",
        limit: int = 60,
    ) -> dict[str, Any]:
        src = (source or "auto").strip().lower()
        qlow = query.strip().lower()

        # 1. Explicit Photos Picker cache
        if src == "picker":
            picked = self._load_picked_photos()
            if qlow:
                picked = [p for p in picked if qlow in str(p.get("filename") or "").lower()]
            return {
                "ok": True,
                "source": "photos_picker",
                "photos": picked,
                "next_page_token": "",
                "note": (
                    "Click '+ PICK FROM GOOGLE PHOTOS' to import photos/videos via Google's official Photos Picker."
                    if not picked
                    else f"Showing {len(picked)} item(s) picked from Google Photos."
                ),
            }

        # 2. Google Photos Library API (tried for 'library' or 'auto' if album_id or no picked items)
        lib_err = ""
        if src == "library" or (src == "auto" and album_id):
            try:
                if album_id:
                    req_body: dict[str, Any] = {"albumId": album_id, "pageSize": min(max(int(limit), 1), 100)}
                    if page_token:
                        req_body["pageToken"] = page_token
                    code, _h, body = self._authed("POST", f"{GOOGLE_PHOTOS_API}/mediaItems:search", json_body=req_body)
                else:
                    params: dict[str, Any] = {"pageSize": min(max(int(limit), 1), 100)}
                    if page_token:
                        params["pageToken"] = page_token
                    code, _h, body = self._authed("GET", f"{GOOGLE_PHOTOS_API}/mediaItems", params=params)
                if code == 200:
                    data = json.loads(body.decode("utf-8"))
                    photos: list[dict[str, Any]] = []
                    for m in data.get("mediaItems") or []:
                        fname = str(m.get("filename") or m.get("id") or "photo")
                        desc = str(m.get("description") or "")
                        if qlow and qlow not in fname.lower() and qlow not in desc.lower():
                            continue
                        meta = m.get("mediaMetadata") or {}
                        base_url = str(m.get("baseUrl") or "")
                        mt = str(m.get("mimeType") or guess_mime(fname, "image/jpeg"))
                        is_vid = is_video(fname, mt) or bool(meta.get("video"))
                        photos.append(
                            {
                                "id": str(m.get("id") or ""),
                                "filename": fname,
                                "mime_type": mt,
                                "is_video": is_vid,
                                "width": int(meta.get("width") or 0),
                                "height": int(meta.get("height") or 0),
                                "creation_time": str(meta.get("creationTime") or ""),
                                "description": desc,
                                "camera": str((meta.get("photo") or {}).get("cameraModel") or ""),
                                "thumb_url": f"{base_url}=w480-h480-c" if base_url else "",
                                "media_url": f"{base_url}={'dv' if is_vid else 'd'}" if base_url else "",
                                "web_url": str(m.get("productUrl") or ""),
                                "source": "google_photos",
                            }
                        )
                    return {
                        "ok": True,
                        "source": "google_photos",
                        "photos": photos,
                        "next_page_token": str(data.get("nextPageToken") or ""),
                        "note": "",
                    }
                lib_err = f"Google Photos Library API ({code}): {_extract_http_error(body)}"
            except GoogleCloudError as exc:
                if exc.needs_auth and src == "library":
                    raise
                lib_err = exc.message
            except Exception as exc:
                lib_err = str(exc)

            if src == "library":
                raise GoogleCloudError(
                    lib_err or "Google Photos Library API unavailable. Use Google Photos Picker or Drive Media.",
                    code="photos_library_error",
                    status=502,
                )

        # 3. Auto mode: if picked photos exist and no explicit drive_media requested, also try Drive Media or return combined
        if src == "auto":
            # Try Library API once cleanly if not already tried
            if not album_id and not lib_err:
                try:
                    code, _h, body = self._authed(
                        "GET",
                        f"{GOOGLE_PHOTOS_API}/mediaItems",
                        params={"pageSize": min(max(int(limit), 1), 100), **({"pageToken": page_token} if page_token else {})},
                        timeout=15,
                    )
                    if code == 200:
                        data = json.loads(body.decode("utf-8"))
                        photos = []
                        for m in data.get("mediaItems") or []:
                            fname = str(m.get("filename") or m.get("id") or "photo")
                            desc = str(m.get("description") or "")
                            if qlow and qlow not in fname.lower() and qlow not in desc.lower():
                                continue
                            meta = m.get("mediaMetadata") or {}
                            base_url = str(m.get("baseUrl") or "")
                            mt = str(m.get("mimeType") or guess_mime(fname, "image/jpeg"))
                            is_vid = is_video(fname, mt) or bool(meta.get("video"))
                            photos.append(
                                {
                                    "id": str(m.get("id") or ""),
                                    "filename": fname,
                                    "mime_type": mt,
                                    "is_video": is_vid,
                                    "width": int(meta.get("width") or 0),
                                    "height": int(meta.get("height") or 0),
                                    "creation_time": str(meta.get("creationTime") or ""),
                                    "description": desc,
                                    "camera": str((meta.get("photo") or {}).get("cameraModel") or ""),
                                    "thumb_url": f"{base_url}=w480-h480-c" if base_url else "",
                                    "media_url": f"{base_url}={'dv' if is_vid else 'd'}" if base_url else "",
                                    "web_url": str(m.get("productUrl") or ""),
                                    "source": "google_photos",
                                }
                            )
                        if photos:
                            return {
                                "ok": True,
                                "source": "google_photos",
                                "photos": photos,
                                "next_page_token": str(data.get("nextPageToken") or ""),
                                "note": "",
                            }
                    else:
                        lib_err = f"Google Photos Library API ({code}): {_extract_http_error(body)}"
                except GoogleCloudError as exc:
                    if exc.needs_auth:
                        raise
                    lib_err = exc.message
                except Exception as exc:
                    lib_err = str(exc)

            picked = self._load_picked_photos()
            if picked and not page_token:
                filtered = [p for p in picked if (not qlow or qlow in str(p.get("filename") or "").lower())]
                return {
                    "ok": True,
                    "source": "photos_picker",
                    "photos": filtered,
                    "next_page_token": "",
                    "note": "Showing Google Photos Picker library. Switch to 'DRIVE MEDIA' for all Drive images/videos.",
                }

        # 4. Google Drive Media Library (all images & videos in Google Drive)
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
        code, _h, body = self._authed("GET", f"{GOOGLE_DRIVE_API}/files", params=params)
        if code >= 400:
            raise GoogleCloudError(
                f"Google Drive media query failed ({code}): {_extract_http_error(body)}",
                code="drive_media_failed",
                status=code,
                needs_auth=(code == 401),
            )
        data = json.loads(body.decode("utf-8"))
        photos = []
        for f in data.get("files") or []:
            mt = str(f.get("mimeType") or "")
            fname = str(f.get("name") or "")
            meta = f.get("imageMediaMetadata") or f.get("videoMediaMetadata") or {}
            photos.append(
                {
                    "id": str(f.get("id") or ""),
                    "filename": fname,
                    "mime_type": mt,
                    "size": int(f.get("size") or 0),
                    "is_video": is_video(fname, mt),
                    "width": int(meta.get("width") or 0),
                    "height": int(meta.get("height") or 0),
                    "creation_time": str(meta.get("time") or f.get("createdTime") or f.get("modifiedTime") or ""),
                    "description": "",
                    "camera": str(meta.get("cameraModel") or ""),
                    "thumb_url": str(f.get("thumbnailLink") or ""),
                    "media_url": "",
                    "web_url": str(f.get("webViewLink") or ""),
                    "source": "drive_media",
                }
            )
        note = (
            "Showing Google Drive Media Library. Click '+ PICK FROM GOOGLE PHOTOS' to import directly from Google Photos."
            + (f" ({lib_err})" if lib_err else "")
        )
        return {
            "ok": True,
            "source": "drive_media",
            "photos": photos,
            "next_page_token": str(data.get("nextPageToken") or ""),
            "note": note,
        }

    # -------------------- Pull to Local & Companion Studio Import --------------------

    def pull_to_local(
        self,
        *,
        file_id: str = "",
        media_url: str = "",
        filename: str = "",
        dest_dir: str = "",
    ) -> dict[str, Any]:
        data, mt, dl_name = self.download_file(file_id=file_id, media_url=media_url, filename=filename)
        out_name = os.path.basename((filename or dl_name or "google-file.bin").strip()) or "google-file.bin"
        target_dir = Path(dest_dir.strip()).expanduser().resolve() if dest_dir.strip() else self.sync_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        out_path = target_dir / out_name
        out_path.write_bytes(data)
        return {
            "ok": True,
            "local_path": str(out_path),
            "filename": out_name,
            "size": len(data),
            "mime_type": mt,
        }

    def list_local_sync(self, *, limit: int = 120) -> dict[str, Any]:
        self.sync_dir.mkdir(parents=True, exist_ok=True)
        items: list[dict[str, Any]] = []
        for p in sorted(self.sync_dir.iterdir(), key=lambda x: x.stat().st_mtime if x.exists() else 0, reverse=True):
            if not p.is_file() or p.name.startswith("."):
                continue
            st = p.stat()
            mt = guess_mime(p.name)
            items.append(
                {
                    "name": p.name,
                    "path": str(p),
                    "size": st.st_size,
                    "modified_time": dt.datetime.fromtimestamp(st.st_mtime, tz=dt.timezone.utc).isoformat(),
                    "mime_type": mt,
                    "is_image": is_image(p.name, mt),
                    "is_video": is_video(p.name, mt),
                }
            )
            if len(items) >= limit:
                break
        return {
            "ok": True,
            "sync_dir": str(self.sync_dir),
            "rclone": self.rclone_status(),
            "files": items,
        }

    def resolve_local_sync_file(self, rel_name: str) -> Path:
        clean = os.path.basename((rel_name or "").strip())
        if not clean:
            raise GoogleCloudError("Missing filename", code="not_found", status=404)
        fp = (self.sync_dir / clean).resolve()
        if not fp.is_relative_to(self.sync_dir.resolve()) or not fp.is_file():
            raise GoogleCloudError("Synced file not found", code="not_found", status=404)
        return fp


_MANAGER: GoogleCloudManager | None = None
_MANAGER_LOCK = threading.Lock()


def get_manager() -> GoogleCloudManager:
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = GoogleCloudManager()
        return _MANAGER
