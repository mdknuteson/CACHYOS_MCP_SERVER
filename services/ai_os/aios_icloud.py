#!/usr/bin/env python3
"""
aios_icloud.py — Native iCloud Drive & iCloud Photos adapter for USCSS NOSTROMO // MU-TH-UR 6000.

Dual-Rail Architecture:
  - Rail A (Direct Linux on CachyOS):
      * Uses pyicloud (Apple SRP auth + in-Cockpit 6-digit 2FA + trusted cookie jar at ~/.config/aios/icloud_cookies/)
      * Supports rclone v1.76.0 native `iclouddrive` backend (service=drive & service=photos)
      * HEIC/HEIF -> WebP/JPEG thumbnail & preview conversion via pillow-heif + Pillow (with ImageMagick/ffmpeg fallback)
  - Rail B (macOS Peer Bridge — optional, zero 2FA churn, Apple Advanced Data Protection / E2EE safe):
      * Queries federated macbookpro.local (:8106) running macos_bridge_node.py for native CloudDocs + osxphotos
      * Streams files directly to CachyOS NVMe/SAS3008 without duplicating onto the MacBook's 57 GB SSD

Security & Secret Hygiene:
  - Plaintext Apple passwords are NEVER stored in icloud_session.json, SQLite, or logs.
  - Optional env/secrets.env fallback: ICLOUD_APPLE_ID / ICLOUD_PASSWORD.
  - Session metadata (0600) + cookie jar (0700) live strictly under ~/.config/aios/.
  - Per-provider `readonly` lock enforced before any remote write/mkdir/trash.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import io
import json
import mimetypes
import os
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".heif", ".avif", ".tiff", ".dng"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".3gp"}
HEIF_EXTS = {".heic", ".heif", ".avif"}

CONFIG_DIR = Path(os.environ.get("AIOS_CONFIG_DIR", str(Path.home() / ".config" / "aios")))
SESSION_PATH = CONFIG_DIR / "icloud_session.json"
COOKIE_DIR = CONFIG_DIR / "icloud_cookies"
RCLONE_CONF_PATH = Path(os.environ.get("AIOS_RCLONE_CONF", str(Path.home() / ".config" / "rclone" / "rclone.conf")))
MEMORY_DB_PATH = Path(os.environ.get("AIOS_MEMORY_DB", "/home/mknuteson/AI_OS/aios_memory.db"))
BRIDGE_TOKEN_PATH = Path(os.environ.get("AIOS_BRIDGE_TOKEN_FILE", str(Path.home() / ".aios_bridge_token")))

DEFAULT_DRIVE_SYNC_DIR = Path(os.environ.get("AIOS_ICLOUD_DRIVE_DIR", "/mnt/sas3008/CLOUD/ICLOUD_DRIVE"))
DEFAULT_PHOTOS_SYNC_DIR = Path(os.environ.get("AIOS_ICLOUD_PHOTOS_DIR", "/mnt/sas3008/CLOUD/ICLOUD_PHOTOS"))
THUMB_CACHE_DIR = Path(os.environ.get("AIOS_CLOUD_THUMB_DIR", "/mnt/nvme-fast/cloud-stack/cloud-cache/thumbs"))
MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MiB
APPLE_TRUST_TTL_SEC = 55 * 86400  # Conservative 55-day warning horizon for Apple 2FA trust cookies

# Register HEIF/HEIC support in Pillow if available
_HEIF_ENABLED = False
try:
    import pillow_heif  # type: ignore

    pillow_heif.register_heif_opener()
    _HEIF_ENABLED = True
except Exception:
    _HEIF_ENABLED = False

try:
    from PIL import Image, ImageOps  # type: ignore

    _PIL_ENABLED = True
except Exception:
    Image = None  # type: ignore
    ImageOps = None  # type: ignore
    _PIL_ENABLED = False

try:
    from pyicloud import PyiCloudService  # type: ignore

    _PYICLOUD_AVAILABLE = True
except Exception:
    PyiCloudService = None  # type: ignore
    _PYICLOUD_AVAILABLE = False


class ICloudError(Exception):
    def __init__(
        self,
        message: str,
        *,
        code: str = "icloud_error",
        status: int = 400,
        needs_auth: bool = False,
        needs_2fa: bool = False,
    ):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.needs_auth = needs_auth
        self.needs_2fa = needs_2fa


def guess_mime(filename: str, fallback: str = "application/octet-stream") -> str:
    ext = Path(filename).suffix.lower()
    if ext == ".heic":
        return "image/heic"
    if ext == ".heif":
        return "image/heif"
    if ext == ".webp":
        return "image/webp"
    if ext == ".mov":
        return "video/quicktime"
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


def mask_apple_id(apple_id: str) -> str:
    s = (apple_id or "").strip()
    if "@" not in s:
        return ("***" + s[-4:]) if len(s) > 4 else ("***" if s else "")
    local, dom = s.split("@", 1)
    if len(local) <= 2:
        return f"{local[:1]}***@{dom}"
    return f"{local[:2]}***{local[-1]}@{dom}"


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


def transcode_to_webp_thumb(
    raw: bytes,
    *,
    filename: str = "image.jpg",
    mime_type: str = "",
    max_edge: int = 480,
    quality: int = 82,
) -> tuple[bytes, str]:
    """Convert any image (including HEIC/HEIF) or video frame into a crisp WebP thumbnail."""
    ext = Path(filename).suffix.lower()
    is_vid = is_video(filename, mime_type)

    # 1. Video frame extraction via ffmpeg
    if is_vid and shutil.which("ffmpeg"):
        with tempfile.TemporaryDirectory(prefix="aios_vid_") as td:
            in_fp = Path(td) / (f"in{ext or '.mov'}")
            out_fp = Path(td) / "thumb.webp"
            in_fp.write_bytes(raw)
            cmd = [
                "ffmpeg",
                "-y",
                "-ss",
                "00:00:00.5",
                "-i",
                str(in_fp),
                "-frames:v",
                "1",
                "-vf",
                f"scale='min({max_edge},iw)':'min({max_edge},ih)':force_original_aspect_ratio=decrease",
                str(out_fp),
            ]
            p = subprocess.run(cmd, capture_output=True, timeout=20)
            if p.returncode == 0 and out_fp.is_file():
                return out_fp.read_bytes(), "image/webp"

    # 2. Pillow (with pillow-heif registered for HEIC/HEIF)
    if _PIL_ENABLED and Image is not None:
        try:
            with Image.open(io.BytesIO(raw)) as im:
                im = ImageOps.exif_transpose(im) if ImageOps is not None else im
                if im.mode not in ("RGB", "RGBA"):
                    im = im.convert("RGB")
                im.thumbnail((max_edge, max_edge))
                buf = io.BytesIO()
                im.save(buf, format="WEBP", quality=quality)
                return buf.getvalue(), "image/webp"
        except Exception:
            pass

    # 3. ImageMagick fallback (natively handles HEIC/HEIF/AVIF on CachyOS)
    if shutil.which("magick"):
        with tempfile.TemporaryDirectory(prefix="aios_img_") as td:
            in_fp = Path(td) / (f"in{ext or '.heic'}")
            out_fp = Path(td) / "thumb.webp"
            in_fp.write_bytes(raw)
            p = subprocess.run(
                ["magick", str(in_fp), "-auto-orient", "-thumbnail", f"{max_edge}x{max_edge}>", "-quality", str(quality), str(out_fp)],
                capture_output=True,
                timeout=20,
            )
            if p.returncode == 0 and out_fp.is_file():
                return out_fp.read_bytes(), "image/webp"

    return raw, mime_type or guess_mime(filename, "image/jpeg")


def compute_dhash(raw: bytes, *, hash_size: int = 8) -> str:
    """Compute a 64-bit difference hash (dHash) hex string for cross-cloud photo deduplication."""
    if not _PIL_ENABLED or Image is None:
        return ""
    try:
        with Image.open(io.BytesIO(raw)) as im:
            im = ImageOps.exif_transpose(im) if ImageOps is not None else im
            gray = im.convert("L").resize((hash_size + 1, hash_size))
            px = list(gray.get_flattened_data() if hasattr(gray, "get_flattened_data") else gray.getdata())
            bits = 0
            for row in range(hash_size):
                row_start = row * (hash_size + 1)
                for col in range(hash_size):
                    bits = (bits << 1) | (1 if px[row_start + col] > px[row_start + col + 1] else 0)
            return f"{bits:016x}"
    except Exception:
        return ""


def _iso_dt(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, dt.datetime):
        if val.tzinfo is None:
            val = val.replace(tzinfo=dt.timezone.utc)
        return val.astimezone(dt.timezone.utc).isoformat()
    return str(val)


def _discover_macos_peer() -> str:
    env_url = (os.environ.get("AIOS_MACOS_PEER_URL") or "").strip().rstrip("/")
    if env_url:
        return env_url
    if MEMORY_DB_PATH.is_file():
        try:
            conn = sqlite3.connect(f"file:{MEMORY_DB_PATH}?mode=ro", uri=True, timeout=1.5)
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT worker_url FROM mesh_nodes WHERE lower(os_name) LIKE '%darwin%' OR lower(os_name) LIKE '%mac%' ORDER BY last_seen DESC LIMIT 1"
            ).fetchone()
            conn.close()
            if row and row["worker_url"]:
                return str(row["worker_url"]).strip().rstrip("/")
        except Exception:
            pass
    return ""


class ICloudManager:
    """Thread-safe iCloud Drive + iCloud Photos manager supporting Rail A (Linux) & Rail B (macOS peer)."""

    def __init__(
        self,
        *,
        session_path: Path | None = None,
        cookie_dir: Path | None = None,
        rclone_conf_path: Path | None = None,
        drive_sync_dir: Path | None = None,
        photos_sync_dir: Path | None = None,
        thumb_cache_dir: Path | None = None,
        service_factory: Any = None,
    ) -> None:
        self.session_path = session_path or SESSION_PATH
        self.cookie_dir = cookie_dir or COOKIE_DIR
        self.rclone_conf_path = rclone_conf_path or RCLONE_CONF_PATH
        self.drive_sync_dir = drive_sync_dir or DEFAULT_DRIVE_SYNC_DIR
        self.photos_sync_dir = photos_sync_dir or DEFAULT_PHOTOS_SYNC_DIR
        self.thumb_cache_dir = thumb_cache_dir or THUMB_CACHE_DIR
        self._service_factory = service_factory or PyiCloudService
        self._lock = threading.RLock()
        self._api: Any = None
        self._pending_2fa: dict[str, dict[str, Any]] = {}
        self._peer_probe_cache: tuple[float, bool] = (0.0, False)

    # -------------------- State Persistence --------------------

    def _load_state(self) -> dict[str, Any]:
        with self._lock:
            st: dict[str, Any] = {}
            if self.session_path.is_file():
                try:
                    raw = json.loads(self.session_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        st = raw
                except Exception:
                    st = {}
            st.setdefault("apple_id", "")
            st.setdefault("rail", "auto")  # auto | linux | macos_peer | rclone
            st.setdefault("macos_peer_url", "")
            st.setdefault("readonly", False)
            st.setdefault("adp_enabled", False)
            st.setdefault("trusted_at", 0)
            st.setdefault("trusted_until", 0)
            st.setdefault("last_verified_at", 0)
            st.setdefault("rclone_drive_remote", "icloud-drive")
            st.setdefault("rclone_photos_remote", "icloud-photos")
            return st

    def _save_state(self, state: dict[str, Any]) -> None:
        with self._lock:
            _atomic_write_json(self.session_path, state, mode=0o600)

    def _effective_apple_id(self, st: dict[str, Any] | None = None) -> str:
        s = st if st is not None else self._load_state()
        return str(s.get("apple_id") or os.environ.get("ICLOUD_APPLE_ID") or "").strip()

    def _effective_peer_url(self, st: dict[str, Any] | None = None) -> str:
        s = st if st is not None else self._load_state()
        return (str(s.get("macos_peer_url") or "").strip().rstrip("/")) or _discover_macos_peer()

    def _ensure_cookie_dir(self) -> Path:
        self.cookie_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.cookie_dir, 0o700)
        except OSError:
            pass
        return self.cookie_dir

    def _assert_writable(self) -> None:
        st = self._load_state()
        if bool(st.get("readonly", False)):
            raise ICloudError(
                "iCloud is in Read-Only Lock mode. Disable Read-Only Lock in Links & Auth to write or trash files.",
                code="readonly_locked",
                status=403,
            )

    def _has_cookies(self) -> bool:
        if not self.cookie_dir.is_dir():
            return False
        return any(p.is_file() and not p.name.startswith(".") for p in self.cookie_dir.iterdir())

    # -------------------- Config & Rclone Detection --------------------

    def save_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        st = self._load_state()
        if "apple_id" in payload:
            st["apple_id"] = str(payload.get("apple_id") or "").strip()
        if "rail" in payload:
            rail = str(payload.get("rail") or "auto").strip().lower()
            if rail not in ("auto", "linux", "macos_peer", "rclone"):
                raise ICloudError("rail must be one of: auto, linux, macos_peer, rclone", code="invalid_rail", status=400)
            st["rail"] = rail
        if "macos_peer_url" in payload:
            st["macos_peer_url"] = str(payload.get("macos_peer_url") or "").strip().rstrip("/")
        if "readonly" in payload:
            st["readonly"] = bool(payload["readonly"])
        if "adp_enabled" in payload:
            st["adp_enabled"] = bool(payload["adp_enabled"])
        if "rclone_drive_remote" in payload:
            st["rclone_drive_remote"] = str(payload.get("rclone_drive_remote") or "icloud-drive").strip().rstrip(":")
        if "rclone_photos_remote" in payload:
            st["rclone_photos_remote"] = str(payload.get("rclone_photos_remote") or "icloud-photos").strip().rstrip(":")
        self._save_state(st)
        return self.status(probe=False)

    def rclone_remotes(self) -> dict[str, Any]:
        rclone_bin = shutil.which("rclone")
        out: dict[str, Any] = {
            "rclone_available": bool(rclone_bin),
            "iclouddrive_backend": False,
            "remotes": [],
        }
        if not rclone_bin:
            return out
        try:
            p = subprocess.run([rclone_bin, "listremotes"], capture_output=True, text=True, timeout=4)
            if p.returncode == 0:
                rems = [r.strip().rstrip(":") for r in p.stdout.splitlines() if r.strip()]
                out["remotes"] = [r for r in rems if "icloud" in r.lower()]
        except Exception:
            pass
        try:
            p2 = subprocess.run([rclone_bin, "help", "backends"], capture_output=True, text=True, timeout=4)
            out["iclouddrive_backend"] = "iclouddrive" in (p2.stdout or "")
        except Exception:
            pass
        return out

    # -------------------- Rail B: macOS Peer Helpers --------------------

    def _peer_token(self) -> str:
        tok = (os.environ.get("AIOS_BRIDGE_TOKEN") or "").strip()
        if tok:
            return tok
        if BRIDGE_TOKEN_PATH.is_file():
            try:
                return BRIDGE_TOKEN_PATH.read_text(encoding="utf-8").strip()
            except OSError:
                return ""
        return ""

    def _peer_call(self, kernel: str, payload: dict[str, Any] | None = None, *, timeout: int = 25) -> dict[str, Any]:
        peer = self._effective_peer_url()
        if not peer:
            raise ICloudError(
                "macOS peer URL is not configured or discovered. Set macos_peer_url (e.g. http://192.168.8.168:8106).",
                code="peer_unconfigured",
                status=400,
            )
        req_body = json.dumps({"kernel": kernel, "params": payload or {}}).encode("utf-8")
        hdrs = {"Content-Type": "application/json"}
        tok = self._peer_token()
        if tok:
            hdrs["Authorization"] = f"Bearer {tok}"
        req = urllib.request.Request(f"{peer}/v1/compute/run", data=req_body, headers=hdrs, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if not data.get("ok", True):
                    raise ICloudError(str(data.get("error") or "macOS peer error"), code="peer_error", status=502)
                return data.get("result") if isinstance(data.get("result"), dict) else data
        except urllib.error.HTTPError as exc:
            err_txt = exc.read().decode("utf-8", errors="replace")[:240]
            raise ICloudError(f"macOS peer HTTP {exc.code}: {err_txt}", code="peer_http_error", status=502)
        except ICloudError:
            raise
        except Exception as exc:
            raise ICloudError(f"macOS peer unreachable ({peer}): {exc}", code="peer_unreachable", status=503)

    def probe_macos_peer(self, *, timeout: float = 1.5) -> dict[str, Any]:
        peer = self._effective_peer_url()
        if not peer:
            self._peer_probe_cache = (time.time(), False)
            return {"configured": False, "reachable": False, "url": ""}
        try:
            req = urllib.request.Request(f"{peer}/health", method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                ok = resp.status == 200
                self._peer_probe_cache = (time.time(), ok)
                return {
                    "configured": True,
                    "reachable": ok,
                    "url": peer,
                    "info": data,
                }
        except Exception as exc:
            self._peer_probe_cache = (time.time(), False)
            return {"configured": True, "reachable": False, "url": peer, "error": str(exc)[:140]}

    def _peer_is_reachable_fast(self) -> bool:
        now = time.time()
        ts, ok = self._peer_probe_cache
        if now - ts < 30.0:
            return ok
        return bool(self.probe_macos_peer(timeout=1.2).get("reachable"))

    # -------------------- Rail A: pyicloud Auth & 2FA --------------------

    def _get_api(self, *, require_ready: bool = True) -> Any:
        with self._lock:
            if self._api is not None:
                if require_ready and getattr(self._api, "requires_2fa", False):
                    raise ICloudError(
                        "iCloud 2FA code required. Complete 2FA verification in Links & Auth.",
                        code="needs_2fa",
                        status=401,
                        needs_auth=True,
                        needs_2fa=True,
                    )
                return self._api

            if not _PYICLOUD_AVAILABLE or self._service_factory is None:
                raise ICloudError(
                    "pyicloud library is not installed in the Cockpit Python venv.",
                    code="missing_pyicloud",
                    status=503,
                )

            st = self._load_state()
            apple_id = self._effective_apple_id(st)
            if not apple_id:
                raise ICloudError(
                    "Apple ID not configured. Sign in via Links & Auth.",
                    code="not_authenticated",
                    status=401,
                    needs_auth=True,
                )

            env_pw = (os.environ.get("ICLOUD_PASSWORD") or "").strip() or None
            if not self._has_cookies() and not env_pw:
                raise ICloudError(
                    "No active iCloud session cookies. Sign in with Apple ID + 2FA in Links & Auth.",
                    code="not_authenticated",
                    status=401,
                    needs_auth=True,
                )

            cdir = str(self._ensure_cookie_dir())
            try:
                # Pass non-None password (or "" when restoring cookies) so pyicloud never touches
                # headless D-Bus keyring under systemd (User=arkan without $DBUS_SESSION_BUS_ADDRESS).
                api = self._service_factory(apple_id, password=(env_pw or ""), cookie_directory=cdir)
            except Exception as exc:
                raise ICloudError(
                    f"iCloud session restore failed: {exc}. Re-authenticate with Apple ID + 2FA.",
                    code="session_restore_failed",
                    status=401,
                    needs_auth=True,
                )
            self._api = api
            if require_ready and getattr(api, "requires_2fa", False):
                raise ICloudError(
                    "iCloud session requires fresh 2FA verification.",
                    code="needs_2fa",
                    status=401,
                    needs_auth=True,
                    needs_2fa=True,
                )
            return api

    def auth_start(self, *, apple_id: str = "", password: str = "") -> dict[str, Any]:
        """Start Apple SRP authentication. Password is used in-memory only and never saved."""
        if not _PYICLOUD_AVAILABLE or self._service_factory is None:
            raise ICloudError("pyicloud is not available in this Python environment.", code="missing_pyicloud", status=503)

        st = self._load_state()
        aid = (apple_id or self._effective_apple_id(st)).strip()
        pw = (password or os.environ.get("ICLOUD_PASSWORD") or "").strip()
        if not aid:
            raise ICloudError("Apple ID email is required.", code="missing_apple_id", status=400)
        if not pw and not self._has_cookies():
            raise ICloudError("Apple ID password is required to establish an initial trusted session.", code="missing_password", status=400)

        cdir = str(self._ensure_cookie_dir())
        try:
            api = self._service_factory(aid, password=(pw or ""), cookie_directory=cdir)
        except Exception as exc:
            msg = str(exc)
            if "Invalid email/password" in msg or "401" in msg or "FailedLogin" in type(exc).__name__:
                raise ICloudError(f"Apple ID login rejected: {msg}", code="invalid_credentials", status=401, needs_auth=True)
            raise ICloudError(f"iCloud login failed: {msg}", code="auth_failed", status=400, needs_auth=True)

        now = int(time.time())
        st["apple_id"] = aid
        with self._lock:
            self._api = api
            if getattr(api, "requires_2fa", False):
                cid = secrets.token_urlsafe(18)
                self._pending_2fa[cid] = {"api": api, "apple_id": aid, "created_at": now, "expires_at": now + 300}
                self._save_state(st)
                notice = ""
                try:
                    notice = str(getattr(api, "two_factor_delivery_notice", "") or "")
                except Exception:
                    notice = ""
                return {
                    "ok": True,
                    "status": "needs_2fa",
                    "needs_2fa": True,
                    "challenge_id": cid,
                    "apple_id_masked": mask_apple_id(aid),
                    "ttl": 300,
                    "notice": notice or "Enter the 6-digit Apple verification code sent to your trusted device.",
                }

            # Already trusted session!
            try:
                if not getattr(api, "is_trusted_session", True):
                    api.trust_session()
            except Exception:
                pass
            st["trusted_at"] = now
            st["trusted_until"] = now + APPLE_TRUST_TTL_SEC
            st["last_verified_at"] = now
            self._save_state(st)
            return {
                "ok": True,
                "status": "connected",
                "needs_2fa": False,
                "apple_id_masked": mask_apple_id(aid),
                "trusted_until": st["trusted_until"],
            }

    def auth_verify_2fa(self, *, code: str, challenge_id: str = "") -> dict[str, Any]:
        """Submit the 6-digit Apple 2FA verification code and trust the session."""
        clean_code = "".join(ch for ch in (code or "") if ch.isdigit())
        if len(clean_code) != 6:
            raise ICloudError("Apple 2FA code must be exactly 6 digits.", code="invalid_2fa_format", status=400, needs_2fa=True)

        now = int(time.time())
        with self._lock:
            entry = self._pending_2fa.get(challenge_id) if challenge_id else None
            if entry is None and self._pending_2fa:
                # Use the newest active challenge if caller omitted challenge_id
                newest_key = max(self._pending_2fa, key=lambda k: self._pending_2fa[k]["created_at"])
                entry = self._pending_2fa.get(newest_key)
                challenge_id = newest_key
            api = entry["api"] if entry else self._api
            if api is None:
                raise ICloudError(
                    "No pending iCloud 2FA challenge. Start Apple sign-in first.",
                    code="no_pending_2fa",
                    status=400,
                    needs_auth=True,
                )

            try:
                valid = bool(api.validate_2fa_code(clean_code))
            except Exception as exc:
                raise ICloudError(f"2FA validation error: {exc}", code="2fa_error", status=401, needs_2fa=True)

            if not valid:
                raise ICloudError("Invalid 6-digit Apple 2FA code. Try again.", code="invalid_2fa_code", status=401, needs_2fa=True)

            trusted = True
            try:
                if not getattr(api, "is_trusted_session", False):
                    trusted = bool(api.trust_session())
            except Exception:
                trusted = False

            self._pending_2fa.pop(challenge_id, None)
            self._api = api
            st = self._load_state()
            st["trusted_at"] = now
            st["trusted_until"] = now + APPLE_TRUST_TTL_SEC
            st["last_verified_at"] = now
            self._save_state(st)

            return {
                "ok": True,
                "status": "connected",
                "trusted": trusted,
                "apple_id_masked": mask_apple_id(str(st.get("apple_id") or "")),
                "trusted_until": st["trusted_until"],
                "ttl_days": round(APPLE_TRUST_TTL_SEC / 86400, 1),
            }

    def disconnect(self) -> dict[str, Any]:
        with self._lock:
            if self._api is not None:
                try:
                    self._api.logout()
                except Exception:
                    pass
            self._api = None
            self._pending_2fa.clear()
            if self.cookie_dir.is_dir():
                for p in list(self.cookie_dir.iterdir()):
                    try:
                        if p.is_file():
                            p.unlink()
                        elif p.is_dir():
                            shutil.rmtree(p, ignore_errors=True)
                    except OSError:
                        pass
            st = self._load_state()
            st["trusted_at"] = 0
            st["trusted_until"] = 0
            st["last_verified_at"] = 0
            self._save_state(st)
        return {"ok": True, "disconnected": True}

    # -------------------- Status --------------------

    def status(self, *, probe: bool = True) -> dict[str, Any]:
        st = self._load_state()
        aid = self._effective_apple_id(st)
        now = int(time.time())
        trusted_until = int(st.get("trusted_until") or 0)
        ttl_sec = max(0, trusted_until - now) if trusted_until else 0
        ttl_days = round(ttl_sec / 86400, 1) if ttl_sec else 0.0
        expiring_soon = bool(trusted_until and ttl_sec < 5 * 86400)
        has_cookies = self._has_cookies()

        rail_pref = str(st.get("rail") or "auto")
        peer_info = self.probe_macos_peer() if (probe and rail_pref in ("auto", "macos_peer")) else {
            "configured": bool(self._effective_peer_url(st)),
            "reachable": False,
            "url": self._effective_peer_url(st),
        }

        linux_connected = False
        needs_2fa = bool(self._pending_2fa)
        api_error = ""
        if self._api is not None:
            needs_2fa = bool(getattr(self._api, "requires_2fa", False))
            linux_connected = not needs_2fa
        elif has_cookies and aid:
            linux_connected = (trusted_until == 0) or (ttl_sec > 0)
            if probe and _PYICLOUD_AVAILABLE and rail_pref in ("auto", "linux"):
                try:
                    api = self._get_api(require_ready=False)
                    needs_2fa = bool(getattr(api, "requires_2fa", False))
                    linux_connected = not needs_2fa
                except ICloudError as exc:
                    linux_connected = False
                    needs_2fa = exc.needs_2fa
                    api_error = exc.message

        active_rail = "none"
        if rail_pref == "macos_peer" and peer_info.get("reachable"):
            active_rail = "macos_peer"
        elif rail_pref == "linux" and linux_connected:
            active_rail = "linux"
        elif rail_pref == "auto":
            if linux_connected:
                active_rail = "linux"
            elif peer_info.get("reachable"):
                active_rail = "macos_peer"

        connected = active_rail != "none"
        return {
            "ok": True,
            "provider": "icloud",
            "connected": connected,
            "needs_2fa": needs_2fa,
            "active_rail": active_rail,
            "rail_preference": rail_pref,
            "apple_id_configured": bool(aid),
            "apple_id_masked": mask_apple_id(aid),
            "has_cookies": has_cookies,
            "readonly": bool(st.get("readonly", False)),
            "adp_enabled": bool(st.get("adp_enabled", False)),
            "trusted_until": trusted_until,
            "ttl_days": ttl_days,
            "expiring_soon": expiring_soon,
            "pyicloud_available": _PYICLOUD_AVAILABLE,
            "heif_available": _HEIF_ENABLED or bool(shutil.which("magick")),
            "rclone": self.rclone_remotes(),
            "macos_peer": peer_info,
            "drive_sync_dir": str(self.drive_sync_dir),
            "photos_sync_dir": str(self.photos_sync_dir),
            "error": api_error,
        }

    # -------------------- iCloud Drive Operations --------------------

    def _use_peer(self) -> bool:
        st = self._load_state()
        rail = str(st.get("rail") or "auto")
        if rail == "macos_peer":
            return True
        if rail == "auto" and not self._has_cookies() and self._api is None and self._effective_peer_url(st):
            # Only route to macOS peer in auto mode when it is actually reachable;
            # never hang 25s on an offline MacBook when the operator wants Rail A login.
            return self._peer_is_reachable_fast()
        return False

    def _resolve_drive_node(self, api: Any, path_str: str) -> tuple[Any, list[str]]:
        clean = (path_str or "").strip().strip("/")
        if not clean or clean == "root":
            return api.drive, []
        parts = [p for p in clean.split("/") if p and p not in (".", "..")]
        node = api.drive
        for part in parts:
            try:
                node = node[part]
            except Exception as exc:
                raise ICloudError(f"iCloud Drive path not found: /{clean} ({exc})", code="not_found", status=404)
        return node, parts

    def list_drive(self, *, path: str = "", query: str = "", limit: int = 120) -> dict[str, Any]:
        if self._use_peer():
            return self._peer_call("icloud_drive_list", {"path": path, "query": query, "limit": limit})

        api = self._get_api(require_ready=True)
        node, parts = self._resolve_drive_node(api, path)
        qlow = (query or "").strip().lower()
        try:
            children = node.get_children()
        except Exception as exc:
            raise ICloudError(f"iCloud Drive list failed: {exc}", code="drive_list_failed", status=502)

        entries: list[dict[str, Any]] = []
        prefix = "/".join(parts)
        for ch in children:
            name = str(getattr(ch, "name", "") or "")
            if not name:
                continue
            if qlow and qlow not in name.lower():
                continue
            ntype = str(getattr(ch, "type", "") or "").lower()
            is_dir = ntype in ("folder", "app_library")
            rel_path = f"{prefix}/{name}" if prefix else name
            mt = "inode/directory" if is_dir else guess_mime(name)
            entries.append(
                {
                    "id": rel_path,
                    "path": rel_path,
                    "name": name,
                    "is_dir": is_dir,
                    "type": ntype or ("folder" if is_dir else "file"),
                    "mime_type": mt,
                    "size": 0 if is_dir else int(getattr(ch, "size", 0) or 0),
                    "modified_time": _iso_dt(getattr(ch, "date_modified", None)),
                    "is_image": (not is_dir) and is_image(name, mt),
                    "is_video": (not is_dir) and is_video(name, mt),
                    "provider": "icloud_drive",
                }
            )
            if len(entries) >= limit:
                break

        entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
        crumbs = [{"id": "", "name": "iCloud Drive"}]
        acc = ""
        for p in parts:
            acc = f"{acc}/{p}" if acc else p
            crumbs.append({"id": acc, "name": p})

        return {
            "ok": True,
            "provider": "icloud_drive",
            "path": prefix,
            "breadcrumbs": crumbs,
            "entries": entries,
        }

    def create_drive_folder(self, *, parent_path: str = "", name: str) -> dict[str, Any]:
        self._assert_writable()
        clean = os.path.basename((name or "").strip())
        if not clean or clean in (".", ".."):
            raise ICloudError("Valid folder name is required.", code="invalid_name", status=400)
        api = self._get_api(require_ready=True)
        node, parts = self._resolve_drive_node(api, parent_path)
        try:
            node.mkdir(clean)
        except Exception as exc:
            raise ICloudError(f"iCloud Drive mkdir failed: {exc}", code="mkdir_failed", status=502)
        new_path = f"{'/'.join(parts)}/{clean}" if parts else clean
        return {"ok": True, "id": new_path, "path": new_path, "name": clean, "is_dir": True}

    def download_drive_file(self, *, path: str) -> tuple[bytes, str, str]:
        if self._use_peer():
            res = self._peer_call("icloud_drive_read", {"path": path}, timeout=45)
            raw = base64.b64decode(str(res.get("data_b64") or ""))
            name = str(res.get("filename") or os.path.basename(path) or "file.bin")
            return raw, str(res.get("mime_type") or guess_mime(name)), name

        api = self._get_api(require_ready=True)
        node, parts = self._resolve_drive_node(api, path)
        if not parts:
            raise ICloudError("Cannot download root folder.", code="invalid_path", status=400)
        name = str(getattr(node, "name", "") or parts[-1])
        try:
            resp = node.open(stream=False)
            data = resp.content if hasattr(resp, "content") else resp.read()
        except Exception as exc:
            raise ICloudError(f"iCloud Drive download failed: {exc}", code="download_failed", status=502)
        return bytes(data), guess_mime(name), name

    def upload_drive_file(self, *, parent_path: str = "", filename: str, data: bytes) -> dict[str, Any]:
        self._assert_writable()
        clean = os.path.basename((filename or "").strip())
        if not clean:
            raise ICloudError("Filename is required.", code="invalid_name", status=400)
        if len(data) > MAX_UPLOAD_BYTES:
            raise ICloudError(f"File exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB upload limit.", code="too_large", status=413)
        api = self._get_api(require_ready=True)
        node, parts = self._resolve_drive_node(api, parent_path)
        with tempfile.TemporaryDirectory(prefix="aios_ic_up_") as td:
            fp = Path(td) / clean
            fp.write_bytes(data)
            try:
                with fp.open("rb") as fh:
                    node.upload(fh)
            except Exception as exc:
                raise ICloudError(f"iCloud Drive upload failed: {exc}", code="upload_failed", status=502)
        rel_path = f"{'/'.join(parts)}/{clean}" if parts else clean
        return {
            "ok": True,
            "id": rel_path,
            "path": rel_path,
            "name": clean,
            "size": len(data),
            "mime_type": guess_mime(clean),
            "provider": "icloud_drive",
        }

    def trash_drive_file(self, *, path: str) -> dict[str, Any]:
        self._assert_writable()
        api = self._get_api(require_ready=True)
        node, parts = self._resolve_drive_node(api, path)
        if not parts:
            raise ICloudError("Cannot trash iCloud Drive root.", code="invalid_path", status=400)
        try:
            if hasattr(node, "move_to_trash"):
                node.move_to_trash()
            else:
                node.delete()
        except Exception as exc:
            raise ICloudError(f"iCloud Drive trash failed: {exc}", code="trash_failed", status=502)
        return {"ok": True, "trashed": True, "path": "/".join(parts)}

    # -------------------- iCloud Photos Operations --------------------

    def list_albums(self) -> dict[str, Any]:
        if self._use_peer():
            return self._peer_call("icloud_photos_albums", {})

        api = self._get_api(require_ready=True)
        albums: list[dict[str, Any]] = []
        try:
            for title, alb in api.photos.albums.items():
                count = 0
                try:
                    count = len(alb)
                except Exception:
                    count = 0
                albums.append(
                    {
                        "id": str(getattr(alb, "id", "") or title),
                        "title": str(title),
                        "item_count": count,
                        "provider": "icloud_photos",
                    }
                )
        except Exception as exc:
            raise ICloudError(f"iCloud Photos albums failed: {exc}", code="photos_albums_failed", status=502)
        return {"ok": True, "provider": "icloud_photos", "albums": albums}

    def _serialize_photo(self, photo: Any, album_name: str = "All Photos") -> dict[str, Any]:
        pid = str(getattr(photo, "id", "") or "")
        fname = str(getattr(photo, "filename", "") or f"{pid}.jpg")
        mt = guess_mime(fname, "image/jpeg")
        itype = str(getattr(photo, "item_type", "") or "").lower()
        is_vid = (itype == "movie") or is_video(fname, mt)
        dims = getattr(photo, "dimensions", None) or (0, 0)
        w = int(dims[0]) if isinstance(dims, (tuple, list)) and len(dims) >= 2 and dims[0] else 0
        h = int(dims[1]) if isinstance(dims, (tuple, list)) and len(dims) >= 2 and dims[1] else 0
        created = _iso_dt(getattr(photo, "created", None) or getattr(photo, "asset_date", None))
        return {
            "id": pid,
            "filename": fname,
            "mime_type": mt,
            "size": int(getattr(photo, "size", 0) or 0),
            "is_video": is_vid,
            "is_live_photo": bool(getattr(photo, "is_live_photo", False)),
            "favorite": bool(getattr(photo, "favorite", False)),
            "width": w,
            "height": h,
            "creation_time": created,
            "album": album_name,
            "thumb_url": f"/api/icloud/photos/media?id={urllib.parse.quote(pid, safe='')}&variant=thumb",
            "media_url": f"/api/icloud/photos/media?id={urllib.parse.quote(pid, safe='')}&variant=original",
            "provider": "icloud_photos",
            "source": "icloud_photos",
        }

    def list_photos(
        self,
        *,
        album: str = "All Photos",
        query: str = "",
        offset: int = 0,
        limit: int = 60,
    ) -> dict[str, Any]:
        if self._use_peer():
            return self._peer_call("icloud_photos_list", {"album": album, "query": query, "offset": offset, "limit": limit})

        api = self._get_api(require_ready=True)
        alb_name = (album or "All Photos").strip() or "All Photos"
        qlow = (query or "").strip().lower()
        off = max(0, int(offset))
        lim = min(max(int(limit), 1), 150)

        try:
            target = api.photos.all if alb_name == "All Photos" else api.photos.albums[alb_name]
        except Exception as exc:
            raise ICloudError(f"iCloud album '{alb_name}' not found: {exc}", code="album_not_found", status=404)

        items: list[dict[str, Any]] = []
        matched = 0
        scanned = 0
        max_scan = off + lim + (400 if qlow else 20)
        try:
            for photo in target:
                scanned += 1
                fname = str(getattr(photo, "filename", "") or "")
                if qlow and qlow not in fname.lower():
                    if scanned >= max_scan:
                        break
                    continue
                if matched < off:
                    matched += 1
                    continue
                items.append(self._serialize_photo(photo, album_name=alb_name))
                matched += 1
                if len(items) >= lim:
                    break
        except Exception as exc:
            raise ICloudError(f"iCloud Photos listing failed: {exc}", code="photos_list_failed", status=502)

        return {
            "ok": True,
            "provider": "icloud_photos",
            "source": "icloud_photos",
            "album": alb_name,
            "offset": off,
            "next_offset": off + len(items) if len(items) == lim else None,
            "photos": items,
        }

    def _find_photo_by_id(self, api: Any, photo_id: str, album: str = "All Photos") -> Any:
        pid = (photo_id or "").strip()
        if not pid:
            raise ICloudError("Missing photo id.", code="missing_id", status=400)
        target = api.photos.all if (not album or album == "All Photos") else api.photos.albums[album]
        if hasattr(target, "photo"):
            try:
                found = target.photo(pid)
                if found is not None:
                    return found
            except Exception:
                pass
        # Bounded scan fallback
        for idx, photo in enumerate(target):
            if str(getattr(photo, "id", "") or "") == pid:
                return photo
            if idx >= 1500:
                break
        raise ICloudError(f"iCloud photo not found: {pid}", code="not_found", status=404)

    def download_photo(
        self,
        *,
        photo_id: str,
        variant: str = "original",
        album: str = "All Photos",
    ) -> tuple[bytes, str, str]:
        """Download original or NVMe-cached WebP thumbnail for an iCloud Photo."""
        pid = (photo_id or "").strip()
        var = (variant or "original").strip().lower()

        # Check NVMe WebP thumbnail cache first for instant loads
        cache_key = hashlib.sha256(f"icloud:{pid}".encode("utf-8")).hexdigest()[:32]
        self.thumb_cache_dir.mkdir(parents=True, exist_ok=True)
        thumb_fp = self.thumb_cache_dir / f"{cache_key}.webp"
        if var == "thumb" and thumb_fp.is_file():
            return thumb_fp.read_bytes(), "image/webp", f"{cache_key}.webp"

        if self._use_peer():
            res = self._peer_call("icloud_photo_read", {"id": pid, "variant": var}, timeout=45)
            raw = base64.b64decode(str(res.get("data_b64") or ""))
            fname = str(res.get("filename") or f"{pid}.jpg")
            mt = str(res.get("mime_type") or guess_mime(fname))
            if var == "thumb":
                tb, tmt = transcode_to_webp_thumb(raw, filename=fname, mime_type=mt)
                if tmt == "image/webp":
                    thumb_fp.write_bytes(tb)
                return tb, tmt, f"{Path(fname).stem}.webp"
            return raw, mt, fname

        api = self._get_api(require_ready=True)
        photo = self._find_photo_by_id(api, pid, album=album)
        fname = str(getattr(photo, "filename", "") or f"{pid}.jpg")
        mt = guess_mime(fname, "image/jpeg")

        req_version = "original"
        if var == "thumb":
            versions = getattr(photo, "versions", {}) or {}
            if "thumb" in versions:
                req_version = "thumb"
            elif "medium" in versions:
                req_version = "medium"

        try:
            dl = photo.download(req_version)
            raw = dl.raw.read() if hasattr(dl, "raw") else (dl.content if hasattr(dl, "content") else bytes(dl))
        except Exception as exc:
            raise ICloudError(f"iCloud photo download failed: {exc}", code="photo_download_failed", status=502)

        if var == "thumb":
            tb, tmt = transcode_to_webp_thumb(raw, filename=fname, mime_type=mt)
            if tmt == "image/webp":
                try:
                    thumb_fp.write_bytes(tb)
                except OSError:
                    pass
            return tb, tmt, f"{Path(fname).stem}.webp"
        return raw, mt, fname

    def pull_to_local(
        self,
        *,
        kind: str,
        item_id: str,
        filename: str = "",
        dest_dir: str = "",
    ) -> dict[str, Any]:
        """Pull an iCloud Drive file or iCloud Photo original onto /mnt/sas3008/CLOUD/ICLOUD_*."""
        k = (kind or "drive").strip().lower()
        if k in ("photo", "photos", "icloud_photos"):
            raw, mt, dl_name = self.download_photo(photo_id=item_id, variant="original")
            base_dir = Path(dest_dir).expanduser().resolve() if dest_dir.strip() else self.photos_sync_dir
        else:
            raw, mt, dl_name = self.download_drive_file(path=item_id)
            base_dir = Path(dest_dir).expanduser().resolve() if dest_dir.strip() else self.drive_sync_dir

        out_name = os.path.basename((filename or dl_name or "icloud-item.bin").strip()) or "icloud-item.bin"
        base_dir.mkdir(parents=True, exist_ok=True)
        out_path = base_dir / out_name
        out_path.write_bytes(raw)
        return {
            "ok": True,
            "provider": "icloud_photos" if k in ("photo", "photos", "icloud_photos") else "icloud_drive",
            "local_path": str(out_path),
            "filename": out_name,
            "size": len(raw),
            "mime_type": mt,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "phash": compute_dhash(raw) if is_image(out_name, mt) else "",
        }


_MANAGER: ICloudManager | None = None
_MANAGER_LOCK = threading.Lock()


def get_manager() -> ICloudManager:
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = ICloudManager()
        return _MANAGER
