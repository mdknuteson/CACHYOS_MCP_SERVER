"""USCSS Nostromo // MU-TH-UR 6000 — Deck 12 — Unified Cloud Vault & iCloud HTTP Routes."""

from __future__ import annotations

import base64
import mimetypes
import urllib.parse
from pathlib import Path
from typing import Any

import aios_cloud_hub
import aios_google_cloud
import aios_icloud

from muthur import DECK_MANIFEST
from muthur.core.router import Ctx, HttpError, route

CLOUD_WEB_DIR = Path(__file__).resolve().parent / "web"

# Register Deck 12 in the live MU-TH-UR deck manifest once
if not any(d.get("id") == "cloud_vault" for d in DECK_MANIFEST):
    DECK_MANIFEST.append(
        {
            "id": "cloud_vault",
            "deck": "DECK 12 // CLOUD VAULT (DRIVE · PHOTOS · ICLOUD)",
            "path": "cloud_vault/",
            "summary": "Unified Google Drive, Google Photos & iCloud (Drive + Photos) browser, FTS5/pHash dedupe timeline, cross-cloud transfers & Vision/Studio/Stash dispatch",
        }
    )


def _ic() -> aios_icloud.ICloudManager:
    return aios_icloud.get_manager()


def _hub() -> aios_cloud_hub.CloudHub:
    return aios_cloud_hub.get_hub()


def _raise_ic(exc: aios_icloud.ICloudError) -> None:
    raise HttpError(
        exc.status,
        exc.message,
        {"code": exc.code, "needs_auth": exc.needs_auth, "needs_2fa": exc.needs_2fa},
    )


def _raise_any(exc: Exception) -> None:
    if isinstance(exc, aios_icloud.ICloudError):
        _raise_ic(exc)
    if isinstance(exc, aios_google_cloud.GoogleCloudError):
        raise HttpError(exc.status, exc.message, {"code": exc.code, "needs_auth": exc.needs_auth})
    if isinstance(exc, aios_cloud_hub.CloudHubError):
        raise HttpError(exc.status, exc.message, {"code": exc.code})
    raise HttpError(500, str(exc))


# ==================== PUBLIC SHELL ====================


@route("GET", "/cloud", public=True)
def r_cloud_page(c: Ctx) -> None:
    fp = CLOUD_WEB_DIR / "cloud.html"
    if not fp.is_file():
        raise HttpError(404, "cloud.html not found")
    c.h.send_file(fp, "text/html; charset=utf-8", {"Cache-Control": "no-cache"})


# ==================== ICLOUD AUTH & CONFIG ====================


@route("GET", "/api/icloud/status")
def r_icloud_status(c: Ctx) -> None:
    probe = c.q("probe", "0") in ("1", "true", "yes")
    try:
        c.json(200, _ic().status(probe=probe))
    except Exception as exc:
        _raise_any(exc)


@route("POST", "/api/icloud/config")
def r_icloud_config(c: Ctx) -> None:
    try:
        c.json(200, _ic().save_config(c.body))
    except Exception as exc:
        _raise_any(exc)


@route("POST", "/api/icloud/auth/start")
def r_icloud_auth_start(c: Ctx) -> None:
    b = c.body
    try:
        res = _ic().auth_start(
            apple_id=str(b.get("apple_id") or ""),
            password=str(b.get("password") or ""),
        )
        c.json(200, res)
    except Exception as exc:
        _raise_any(exc)


@route("POST", "/api/icloud/auth/2fa")
def r_icloud_auth_2fa(c: Ctx) -> None:
    b = c.body
    try:
        res = _ic().auth_verify_2fa(
            code=str(b.get("code") or ""),
            challenge_id=str(b.get("challenge_id") or ""),
        )
        c.json(200, res)
    except Exception as exc:
        _raise_any(exc)


@route("POST", "/api/icloud/auth/disconnect")
def r_icloud_disconnect(c: Ctx) -> None:
    c.json(200, _ic().disconnect())


# ==================== ICLOUD DRIVE ====================


@route("GET", "/api/icloud/drive/files")
def r_icloud_drive_files(c: Ctx) -> None:
    try:
        res = _ic().list_drive(
            path=c.q("path", ""),
            query=c.q("q", ""),
            limit=c.qi("limit", 120, 1, 300),
        )
        c.json(200, res)
    except Exception as exc:
        _raise_any(exc)


@route("POST", "/api/icloud/drive/folder")
def r_icloud_drive_mkdir(c: Ctx) -> None:
    b = c.body
    try:
        c.json(
            200,
            _ic().create_drive_folder(
                parent_path=str(b.get("parent_path") or b.get("parent_id") or ""),
                name=str(b.get("name") or ""),
            ),
        )
    except Exception as exc:
        _raise_any(exc)


@route("POST", "/api/icloud/drive/upload")
def r_icloud_drive_upload(c: Ctx) -> None:
    b = c.body
    raw_b64 = str(b.get("data_b64") or "").strip()
    if "," in raw_b64 and raw_b64[:48].lower().startswith("data:"):
        raw_b64 = raw_b64.split(",", 1)[1]
    if not raw_b64:
        raise HttpError(400, "data_b64 is required")
    try:
        raw = base64.b64decode(raw_b64)
    except Exception as exc:
        raise HttpError(400, f"Invalid base64 payload: {exc}")
    try:
        c.json(
            200,
            _ic().upload_drive_file(
                parent_path=str(b.get("parent_path") or b.get("parent_id") or ""),
                filename=str(b.get("filename") or "upload.bin"),
                data=raw,
            ),
        )
    except Exception as exc:
        _raise_any(exc)


@route("GET", "/api/icloud/drive/download")
def r_icloud_drive_download(c: Ctx) -> None:
    try:
        data, mt, name = _ic().download_drive_file(path=c.q("path", ""))
    except Exception as exc:
        _raise_any(exc)
    disp = "inline" if c.q("inline", "0") in ("1", "true", "yes") else "attachment"
    safe = name.replace('"', "").replace("\r", "").replace("\n", "")
    c.h.send_bytes(
        200,
        mt or "application/octet-stream",
        data,
        {"Content-Disposition": f'{disp}; filename="{safe}"', "Cache-Control": "no-store"},
    )


@route("DELETE", "/api/icloud/drive/file")
def r_icloud_drive_trash(c: Ctx) -> None:
    p = c.q("path", "").strip() or str(c.body.get("path") or "").strip()
    try:
        c.json(200, _ic().trash_drive_file(path=p))
    except Exception as exc:
        _raise_any(exc)


# ==================== ICLOUD PHOTOS ====================


@route("GET", "/api/icloud/photos/albums")
def r_icloud_photos_albums(c: Ctx) -> None:
    try:
        c.json(200, _ic().list_albums())
    except Exception as exc:
        _raise_any(exc)


@route("GET", "/api/icloud/photos")
def r_icloud_photos(c: Ctx) -> None:
    try:
        res = _ic().list_photos(
            album=c.q("album", "All Photos"),
            query=c.q("q", ""),
            offset=c.qi("offset", 0, 0, 100000),
            limit=c.qi("limit", 60, 1, 150),
        )
        c.json(200, res)
    except Exception as exc:
        _raise_any(exc)


@route("GET", "/api/icloud/photos/media")
def r_icloud_photos_media(c: Ctx) -> None:
    try:
        data, mt, name = _ic().download_photo(
            photo_id=c.q("id", ""),
            variant=c.q("variant", "thumb"),
            album=c.q("album", "All Photos"),
        )
    except Exception as exc:
        _raise_any(exc)
    cache_hdr = "private, max-age=600" if c.q("variant", "thumb") == "thumb" else "no-store"
    safe = name.replace('"', "").replace("\r", "").replace("\n", "")
    c.h.send_bytes(
        200,
        mt or "image/webp",
        data,
        {"Content-Disposition": f'inline; filename="{safe}"', "Cache-Control": cache_hdr},
    )


@route("POST", "/api/icloud/pull")
def r_icloud_pull(c: Ctx) -> None:
    b = c.body
    try:
        c.json(
            200,
            _ic().pull_to_local(
                kind=str(b.get("kind") or "drive"),
                item_id=str(b.get("id") or b.get("path") or ""),
                filename=str(b.get("filename") or ""),
                dest_dir=str(b.get("dest_dir") or ""),
            ),
        )
    except Exception as exc:
        _raise_any(exc)


# ==================== UNIFIED CLOUD VAULT (/api/cloud/*) ====================


@route("GET", "/api/cloud/status")
def r_cloud_status(c: Ctx) -> None:
    probe = c.q("probe", "0") in ("1", "true", "yes")
    try:
        res = _hub().status(probe=probe)
        proto = (c.h.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if not proto:
            proto = "https" if c.h.headers.get("Tailscale-User-Login") else "http"
        host = (c.h.headers.get("X-Forwarded-Host") or c.h.headers.get("Host") or "127.0.0.1:8100").split(",")[0].strip()
        origin = f"{proto}://{host}"
        res["origin"] = origin
        res["domain_redirect_uri"] = f"{origin}/api/google/oauth/callback"
        res["loopback_redirect_uri"] = "http://127.0.0.1:8100/api/google/oauth/callback"
        c.json(200, res)
    except Exception as exc:
        _raise_any(exc)


@route("POST", "/api/cloud/google/oauth/start")
def r_cloud_google_oauth_start(c: Ctx) -> None:
    """Domain-aware Google OAuth starter (handles rclone Desktop loopback vs custom Web domain & 2025+ scopes)."""
    b = c.body
    proto = (c.h.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    if not proto:
        proto = "https" if c.h.headers.get("Tailscale-User-Login") else "http"
    host = (c.h.headers.get("X-Forwarded-Host") or c.h.headers.get("Host") or "127.0.0.1:8100").split(",")[0].strip()
    origin = f"{proto}://{host}"
    host_only = (urllib.parse.urlsplit(origin).hostname or "").lower()

    gmgr = aios_google_cloud.get_manager()
    _cid, _csec, client_source = gmgr._effective_client()
    mode = str(b.get("redirect_mode") or "auto").strip().lower()
    explicit_uri = str(b.get("redirect_uri") or "").strip()

    loopback_uri = "http://127.0.0.1:8100/api/google/oauth/callback"
    domain_uri = f"{origin}/api/google/oauth/callback"
    is_private_or_local = (
        host_only in ("", "localhost", "127.0.0.1", "::1")
        or host_only.startswith(("192.168.", "10.", "172."))
        or host_only.endswith(".local")
    )

    if explicit_uri:
        redirect_uri = explicit_uri
    elif mode == "loopback":
        redirect_uri = loopback_uri
    elif mode == "domain":
        redirect_uri = domain_uri
    else:
        # Auto: rclone Desktop OAuth clients ONLY allow loopback redirect URIs on Google's side.
        if client_source == "rclone_gdrive" or is_private_or_local:
            redirect_uri = loopback_uri
        else:
            redirect_uri = domain_uri

    ro = b.get("readonly")
    readonly = bool(ro) if ro is not None else None
    include_legacy = bool(b.get("legacy_photos_library", False))

    try:
        res = gmgr.start_oauth(redirect_uri=redirect_uri, readonly=readonly)
    except Exception as exc:
        _raise_any(exc)

    # Strip deprecated March-2025 photoslibrary.readonly scope unless explicitly opted in
    if not include_legacy:
        legacy = "https://www.googleapis.com/auth/photoslibrary.readonly"
        parsed = urllib.parse.urlsplit(res["auth_url"])
        qpairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        new_q = []
        filtered_scopes = [s for s in (res.get("scopes") or []) if s != legacy]
        for k, v in qpairs:
            if k == "scope":
                new_q.append((k, " ".join(filtered_scopes)))
            else:
                new_q.append((k, v))
        res["auth_url"] = urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(new_q), parsed.fragment)
        )
        res["scopes"] = filtered_scopes

    res["redirect_mode"] = mode
    res["domain_redirect_uri"] = domain_uri
    res["loopback_redirect_uri"] = loopback_uri
    res["needs_manual_paste"] = (redirect_uri == loopback_uri) and (host_only not in ("localhost", "127.0.0.1", "::1"))
    c.json(200, res)


@route("GET", "/api/cloud/search")
def r_cloud_search(c: Ctx) -> None:
    try:
        c.json(
            200,
            _hub().search(
                query=c.q("q", ""),
                provider=c.q("provider", "all"),
                kind=c.q("kind", "all"),
                limit=c.qi("limit", 60, 1, 200),
            ),
        )
    except Exception as exc:
        _raise_any(exc)


@route("GET", "/api/cloud/files")
def r_cloud_files(c: Ctx) -> None:
    try:
        c.json(
            200,
            _hub().list_files(
                provider=c.q("provider", "gdrive"),
                folder_id=c.q("folder_id", ""),
                query=c.q("q", ""),
                limit=c.qi("limit", 120, 1, 300),
            ),
        )
    except Exception as exc:
        _raise_any(exc)


@route("GET", "/api/cloud/photos")
def r_cloud_photos(c: Ctx) -> None:
    try:
        c.json(
            200,
            _hub().list_photos(
                provider=c.q("provider", "all"),
                album=c.q("album", ""),
                query=c.q("q", ""),
                dedupe=c.q("dedupe", "1") not in ("0", "false", "no"),
                live_fetch=c.q("live", "0") in ("1", "true", "yes"),
                limit=c.qi("limit", 80, 1, 200),
            ),
        )
    except Exception as exc:
        _raise_any(exc)


@route("POST", "/api/cloud/index/refresh")
def r_cloud_index_refresh(c: Ctx) -> None:
    b = c.body
    try:
        c.json(
            200,
            _hub().index_refresh(
                provider=str(b.get("provider") or "all"),
                limit_per_provider=int(b.get("limit") or 120),
                cache_thumbs=bool(b.get("cache_thumbs", True)),
            ),
        )
    except Exception as exc:
        _raise_any(exc)


@route("GET", "/api/cloud/duplicates")
def r_cloud_duplicates(c: Ctx) -> None:
    try:
        c.json(200, _hub().list_duplicates(limit=c.qi("limit", 50, 1, 200)))
    except Exception as exc:
        _raise_any(exc)


@route("GET", "/api/cloud/jobs")
def r_cloud_jobs(c: Ctx) -> None:
    c.json(200, {"ok": True, "jobs": _hub().list_jobs(limit=c.qi("limit", 30, 1, 100))})


@route("POST", "/api/cloud/transfer")
def r_cloud_transfer(c: Ctx) -> None:
    b = c.body
    try:
        c.json(
            200,
            _hub().start_transfer(
                source_provider=str(b.get("source_provider") or ""),
                source_id=str(b.get("source_id") or ""),
                target_provider=str(b.get("target_provider") or ""),
                target_folder=str(b.get("target_folder") or ""),
                filename=str(b.get("filename") or ""),
                media_url=str(b.get("media_url") or ""),
                sync=bool(b.get("sync", False)),
            ),
        )
    except Exception as exc:
        _raise_any(exc)


@route("POST", "/api/cloud/dispatch")
def r_cloud_dispatch(c: Ctx) -> None:
    b = c.body
    try:
        c.json(
            200,
            _hub().dispatch(
                action=str(b.get("action") or ""),
                provider=str(b.get("provider") or ""),
                item_id=str(b.get("item_id") or b.get("id") or ""),
                media_url=str(b.get("media_url") or ""),
                filename=str(b.get("filename") or ""),
                engine=str(b.get("engine") or "venice"),
                preset=str(b.get("preset") or "describe"),
                custom_prompt=str(b.get("custom_prompt") or ""),
            ),
        )
    except Exception as exc:
        _raise_any(exc)


@route("GET", "/api/cloud/read_text")
def r_cloud_read_text(c: Ctx) -> None:
    try:
        c.json(
            200,
            _hub().read_text(
                provider=c.q("provider", "gdrive"),
                item_id=c.q("id", ""),
                max_chars=c.qi("max_chars", 24000, 256, 60000),
            ),
        )
    except Exception as exc:
        _raise_any(exc)


@route("GET", "/api/cloud/thumb")
def r_cloud_thumb(c: Ctx) -> None:
    try:
        fp = _hub().resolve_thumb_file(c.q("uid", ""))
    except Exception as exc:
        _raise_any(exc)
    mt, _ = mimetypes.guess_type(str(fp))
    c.h.send_file(fp, mt or "image/webp", {"Cache-Control": "private, max-age=600"})


@route("GET", "/api/cloud/download")
def r_cloud_download(c: Ctx) -> None:
    try:
        data, mt, name = _hub().download_item(
            provider=c.q("provider", "local"),
            item_id=c.q("id", ""),
            media_url=c.q("media_url", ""),
            filename=c.q("filename", ""),
        )
    except Exception as exc:
        _raise_any(exc)
    disp = "inline" if c.q("inline", "0") in ("1", "true", "yes") else "attachment"
    safe = name.replace('"', "").replace("\r", "").replace("\n", "")
    c.h.send_bytes(
        200,
        mt or "application/octet-stream",
        data,
        {"Content-Disposition": f'{disp}; filename="{safe}"', "Cache-Control": "no-store"},
    )
