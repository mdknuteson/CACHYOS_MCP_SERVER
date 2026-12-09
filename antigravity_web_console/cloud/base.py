"""Core types, provider catalog, and base interface for the Cloud domain."""

from __future__ import annotations

import mimetypes
from dataclasses import asdict, dataclass, field
from typing import Any

IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".heic", ".heif",
    ".avif", ".tif", ".tiff", ".svg", ".raw", ".dng", ".cr2", ".nef", ".arw",
}
VIDEO_EXTENSIONS = {
    ".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".3gp", ".mpg", ".mpeg",
}
MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS


def is_image_name(name: str, mime_type: str = "") -> bool:
    mt = (mime_type or "").lower()
    if mt.startswith("image/"):
        return True
    low = (name or "").lower()
    return any(low.endswith(ext) for ext in IMAGE_EXTENSIONS)


def is_video_name(name: str, mime_type: str = "") -> bool:
    mt = (mime_type or "").lower()
    if mt.startswith("video/"):
        return True
    low = (name or "").lower()
    return any(low.endswith(ext) for ext in VIDEO_EXTENSIONS)


def is_media_name(name: str, mime_type: str = "") -> bool:
    return is_image_name(name, mime_type) or is_video_name(name, mime_type)


def guess_mime(name: str, fallback: str = "application/octet-stream") -> str:
    mt, _ = mimetypes.guess_type(name or "")
    return mt or fallback


@dataclass
class ProviderSpec:
    id: str
    name: str
    icon: str
    tagline: str
    tier: str  # "primary" | "rclone" | "local"
    rclone_type: str = ""
    capabilities: list[str] = field(default_factory=list)
    auth_modes: list[str] = field(default_factory=list)
    setup_hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


PROVIDER_CATALOG: list[ProviderSpec] = [
    ProviderSpec(
        id="google",
        name="Google (Drive + Photos)",
        icon="🌐",
        tagline="First-class Google Drive file library & Google Photos / Drive media library via OAuth 2.0 or rclone.",
        tier="primary",
        rclone_type="drive",
        capabilities=["files", "photos", "albums", "search", "upload", "download", "mkdir", "delete", "quota", "pull", "push"],
        auth_modes=["oauth", "rclone"],
        setup_hint="Connect with Google OAuth 2.0 Client ID/Secret (Drive + Photos scopes) or link an existing rclone Google Drive remote (e.g. gdrive:).",
    ),
    ProviderSpec(
        id="dropbox",
        name="Dropbox",
        icon="📦",
        tagline="Dropbox files & Camera Uploads photo library via rclone.",
        tier="rclone",
        rclone_type="dropbox",
        capabilities=["files", "photos", "search", "upload", "download", "mkdir", "delete", "quota", "pull", "push"],
        auth_modes=["rclone"],
        setup_hint="Link a Dropbox rclone remote (run `rclone config` or import existing remote).",
    ),
    ProviderSpec(
        id="onedrive",
        name="Microsoft OneDrive",
        icon="☁️",
        tagline="OneDrive personal/business files & Pictures library via rclone.",
        tier="rclone",
        rclone_type="onedrive",
        capabilities=["files", "photos", "search", "upload", "download", "mkdir", "delete", "quota", "pull", "push"],
        auth_modes=["rclone"],
        setup_hint="Link a OneDrive rclone remote for unified file & photo library access.",
    ),
    ProviderSpec(
        id="s3",
        name="S3 / R2 / Backblaze B2",
        icon="🪣",
        tagline="Amazon S3, Cloudflare R2, MinIO, Wasabi, and S3-compatible object buckets.",
        tier="rclone",
        rclone_type="s3",
        capabilities=["files", "photos", "search", "upload", "download", "mkdir", "delete", "pull", "push"],
        auth_modes=["rclone", "s3_keys"],
        setup_hint="Configure endpoint, region, bucket, and access keys (stored with 0600 permissions).",
    ),
    ProviderSpec(
        id="webdav",
        name="Nextcloud / WebDAV",
        icon="🛰️",
        tagline="Self-hosted Nextcloud, ownCloud, or standard WebDAV file & photo libraries.",
        tier="rclone",
        rclone_type="webdav",
        capabilities=["files", "photos", "search", "upload", "download", "mkdir", "delete", "quota", "pull", "push"],
        auth_modes=["rclone", "webdav_creds"],
        setup_hint="Connect with WebDAV URL, username, and app password.",
    ),
    ProviderSpec(
        id="icloud",
        name="Apple iCloud (Drive + Photos)",
        icon="🍎",
        tagline="First-class Apple iCloud Drive & iCloud Photos (HEIC/Live Photos) via Apple ID + 2FA, macOS peer Rail B, or rclone.",
        tier="primary",
        rclone_type="iclouddrive",
        capabilities=["files", "photos", "albums", "search", "upload", "download", "mkdir", "delete", "pull", "push"],
        auth_modes=["icloud_srp", "rclone"],
        setup_hint="Sign in directly with Apple ID + 6-digit 2FA (shared session across :8110, MU-TH-UR :8100 & MCP :8109; password never stored) or link an rclone `iclouddrive` remote.",
    ),
    ProviderSpec(
        id="box",
        name="Box",
        icon="🗃️",
        tagline="Box cloud content & media library via rclone.",
        tier="rclone",
        rclone_type="box",
        capabilities=["files", "photos", "search", "upload", "download", "mkdir", "delete", "quota", "pull", "push"],
        auth_modes=["rclone"],
        setup_hint="Link a Box rclone remote.",
    ),
    ProviderSpec(
        id="local_vault",
        name="Local / Synced Cloud Vault",
        icon="💾",
        tagline="Browse local, NAS, or RAID10 photo & file libraries (e.g. /mnt/sas3008) in the same Cloud UI.",
        tier="local",
        rclone_type="",
        capabilities=["files", "photos", "albums", "search", "upload", "download", "mkdir", "delete", "quota", "pull", "push"],
        auth_modes=["local_path"],
        setup_hint="Point to any local directory or mounted cloud drive/NAS path for instant file & photo library access.",
    ),
]

PROVIDER_BY_ID: dict[str, ProviderSpec] = {p.id: p for p in PROVIDER_CATALOG}
RCLONE_TYPE_TO_PROVIDER: dict[str, str] = {
    "drive": "google",
    "google photos": "google",
    "googlephotos": "google",
    "dropbox": "dropbox",
    "onedrive": "onedrive",
    "s3": "s3",
    "b2": "s3",
    "webdav": "webdav",
    "iclouddrive": "icloud",
    "box": "box",
}


class CloudError(RuntimeError):
    """Structured error raised by cloud provider adapters."""

    def __init__(self, message: str, *, code: str = "cloud_error", status: int = 502, needs_auth: bool = False):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.needs_auth = needs_auth

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": self.message,
            "code": self.code,
            "needs_auth": self.needs_auth,
        }


class CloudProvider:
    """Abstract base interface implemented by each provider adapter."""

    def status(self, account: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def list_files(
        self,
        account: dict[str, Any],
        *,
        path: str = "",
        query: str = "",
        page_token: str = "",
        limit: int = 100,
    ) -> dict[str, Any]:
        raise NotImplementedError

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
        raise NotImplementedError

    def list_albums(self, account: dict[str, Any]) -> list[dict[str, Any]]:
        return []

    def create_folder(self, account: dict[str, Any], *, parent_path: str, name: str) -> dict[str, Any]:
        raise CloudError("Folder creation not supported for this account", code="unsupported", status=400)

    def upload_file(
        self,
        account: dict[str, Any],
        *,
        parent_path: str,
        filename: str,
        data: bytes,
        mime_type: str = "",
    ) -> dict[str, Any]:
        raise CloudError("Upload not supported for this account", code="unsupported", status=400)

    def download_file(
        self,
        account: dict[str, Any],
        *,
        file_id: str = "",
        path: str = "",
        media_url: str = "",
    ) -> tuple[bytes, str, str]:
        raise NotImplementedError

    def get_thumbnail(
        self,
        account: dict[str, Any],
        *,
        file_id: str = "",
        path: str = "",
        thumb_url: str = "",
        size: int = 360,
    ) -> tuple[bytes, str]:
        data, mime, _name = self.download_file(account, file_id=file_id, path=path, media_url=thumb_url)
        return data, mime

    def delete_file(self, account: dict[str, Any], *, file_id: str = "", path: str = "") -> dict[str, Any]:
        raise CloudError("Delete not supported for this account", code="unsupported", status=400)
