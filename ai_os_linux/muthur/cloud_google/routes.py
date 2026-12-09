"""USCSS Nostromo // MU-TH-UR 6000 — Deck 11 — Google Drive & Google Photos HTTP Routes."""

from __future__ import annotations

import base64
import html
import mimetypes
import urllib.parse
from typing import Any

import aios_google_cloud
import aios_grok_archive

from muthur.core.router import Ctx, HttpError, route


def _mgr() -> aios_google_cloud.GoogleCloudManager:
    return aios_google_cloud.get_manager()


def _raise_google(exc: aios_google_cloud.GoogleCloudError) -> None:
    raise HttpError(exc.status, exc.message, {"code": exc.code, "needs_auth": exc.needs_auth})


def _origin_for_request(c: Ctx) -> str:
    proto = (c.h.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    if not proto:
        proto = "https" if c.h.headers.get("Tailscale-User-Login") else "http"
    host = (c.h.headers.get("X-Forwarded-Host") or c.h.headers.get("Host") or "127.0.0.1:8100").split(",")[0].strip()
    return f"{proto}://{host}"


def _oauth_result_html(*, ok: bool, title: str, detail: str, email: str = "") -> bytes:
    esc_title = html.escape(title)
    esc_detail = html.escape(detail)
    esc_email = html.escape(email)
    status_cls = "#ffb000" if ok else "#ff5533"
    payload = {
        "type": "aios-google-oauth",
        "ok": ok,
        "email": email,
        "detail": detail,
    }
    import json

    js_payload = json.dumps(payload).replace("</", "<\\/")
    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>MU-TH-UR // GOOGLE OAUTH</title>
<style>
  body {{ background:#080705; color:#ffb000; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; display:flex; align-items:center; justify-content:center; min-height:100vh; margin:0; padding:20px; box-sizing:border-box; }}
  .box {{ max-width:560px; width:100%; border:1px solid {status_cls}; background:#110e09; padding:20px 22px; box-shadow:0 0 28px rgba(255,176,0,0.14); }}
  h1 {{ margin:0 0 10px 0; font-size:1rem; letter-spacing:0.08em; color:{status_cls}; }}
  p {{ margin:0 0 12px 0; font-size:0.86rem; line-height:1.5; color:#f3d28a; word-break:break-word; }}
  .meta {{ font-size:0.76rem; color:#b68c3e; margin-bottom:14px; }}
  a, button {{ background:rgba(255,176,0,0.14); color:#ffb000; border:1px solid #ffb000; padding:8px 14px; font:inherit; font-size:0.8rem; text-decoration:none; cursor:pointer; display:inline-block; margin-right:8px; }}
  a:hover, button:hover {{ background:#ffb000; color:#080705; }}
</style>
</head>
<body>
  <div class="box">
    <h1>{esc_title}</h1>
    <p>{esc_detail}</p>
    {f'<div class="meta">ACCOUNT: {esc_email}</div>' if esc_email else ''}
    <div>
      <a href="/google">RETURN TO DRIVE &amp; PHOTOS DECK</a>
      <button type="button" onclick="window.close()">CLOSE WINDOW</button>
    </div>
  </div>
  <script>
    try {{
      if (window.opener && !window.opener.closed) {{
        window.opener.postMessage({js_payload}, '*');
      }}
    }} catch (_) {{}}
    if ({'true' if ok else 'false'} && window.opener) {{
      setTimeout(function() {{ try {{ window.close(); }} catch (_) {{}} }}, 1400);
    }}
  </script>
</body>
</html>"""
    return page.encode("utf-8")


# ==================== STATUS & CONFIG ====================


@route("GET", "/api/google/status")
def r_google_status(c: Ctx) -> None:
    probe = c.q("probe", "1") not in ("0", "false", "no")
    try:
        res = _mgr().status(probe_api=probe)
        res["suggested_redirect_uri"] = f"{_origin_for_request(c)}/api/google/oauth/callback"
        res["loopback_redirect_uri"] = "http://127.0.0.1:8100/api/google/oauth/callback"
        c.json(200, res)
    except aios_google_cloud.GoogleCloudError as exc:
        _raise_google(exc)


@route("POST", "/api/google/config")
def r_google_config(c: Ctx) -> None:
    try:
        res = _mgr().save_config(c.body)
        res["suggested_redirect_uri"] = f"{_origin_for_request(c)}/api/google/oauth/callback"
        res["loopback_redirect_uri"] = "http://127.0.0.1:8100/api/google/oauth/callback"
        c.json(200, res)
    except aios_google_cloud.GoogleCloudError as exc:
        _raise_google(exc)


# ==================== OAUTH 2.0 + PKCE ====================


@route("POST", "/api/google/oauth/start")
def r_google_oauth_start(c: Ctx) -> None:
    body = c.body
    redirect_uri = str(body.get("redirect_uri") or "").strip()
    if not redirect_uri:
        origin = _origin_for_request(c)
        # Google blocks raw private LAN IP redirect URIs; default to loopback for raw IPv4 LAN hosts.
        host_only = urllib.parse.urlsplit(origin).hostname or ""
        if host_only.startswith(("192.168.", "10.", "172.")):
            redirect_uri = "http://127.0.0.1:8100/api/google/oauth/callback"
        else:
            redirect_uri = f"{origin}/api/google/oauth/callback"
    ro = body.get("readonly")
    readonly = bool(ro) if ro is not None else None
    try:
        c.json(200, _mgr().start_oauth(redirect_uri=redirect_uri, readonly=readonly))
    except aios_google_cloud.GoogleCloudError as exc:
        _raise_google(exc)


@route("GET", "/api/google/oauth/callback", public=True)
def r_google_oauth_callback(c: Ctx) -> None:
    err = c.q("error").strip()
    if err:
        desc = c.q("error_description").strip() or err
        c.h.send_bytes(
            400,
            "text/html; charset=utf-8",
            _oauth_result_html(ok=False, title="GOOGLE OAUTH DENIED", detail=f"Google returned error: {desc}"),
            {"Cache-Control": "no-store"},
        )
        return
    state = c.q("state").strip()
    code = c.q("code").strip()
    if not state or not code:
        c.h.send_bytes(
            400,
            "text/html; charset=utf-8",
            _oauth_result_html(ok=False, title="INVALID OAUTH CALLBACK", detail="Missing state or authorization code."),
            {"Cache-Control": "no-store"},
        )
        return
    try:
        res = _mgr().complete_oauth_callback(state=state, code=code)
        email = str(res.get("email") or "")
        rc_sync = res.get("rclone_sync") or {}
        extra = " Host rclone-gdrive token synced." if rc_sync.get("synced") else ""
        c.h.send_bytes(
            200,
            "text/html; charset=utf-8",
            _oauth_result_html(
                ok=True,
                title="GOOGLE DRIVE & PHOTOS AUTHORIZED",
                detail=f"OAuth 2.0 link established with MU-TH-UR 6000.{extra}",
                email=email,
            ),
            {"Cache-Control": "no-store"},
        )
    except aios_google_cloud.GoogleCloudError as exc:
        c.h.send_bytes(
            exc.status,
            "text/html; charset=utf-8",
            _oauth_result_html(ok=False, title="GOOGLE OAUTH FAILED", detail=exc.message),
            {"Cache-Control": "no-store"},
        )


@route("POST", "/api/google/oauth/exchange")
def r_google_oauth_exchange(c: Ctx) -> None:
    body = c.body
    try:
        res = _mgr().exchange_oauth_code(
            code=str(body.get("code") or body.get("redirect_url") or ""),
            redirect_uri=str(body.get("redirect_uri") or ""),
        )
        c.json(200, res)
    except aios_google_cloud.GoogleCloudError as exc:
        _raise_google(exc)


@route("POST", "/api/google/oauth/disconnect")
def r_google_oauth_disconnect(c: Ctx) -> None:
    c.json(200, _mgr().disconnect())


@route("POST", "/api/google/rclone/sync")
def r_google_rclone_sync(c: Ctx) -> None:
    restart = bool(c.body.get("restart", True))
    try:
        c.json(200, _mgr().sync_token_to_rclone(restart_service=restart))
    except aios_google_cloud.GoogleCloudError as exc:
        _raise_google(exc)


# ==================== GOOGLE DRIVE ====================


@route("GET", "/api/google/drive/files")
def r_google_drive_files(c: Ctx) -> None:
    try:
        res = _mgr().list_files(
            folder_id=c.q("folder_id", "root"),
            query=c.q("q", ""),
            kind=c.q("kind", "all"),
            page_token=c.q("page_token", ""),
            limit=c.qi("limit", 100, 1, 200),
        )
        c.json(200, res)
    except aios_google_cloud.GoogleCloudError as exc:
        _raise_google(exc)


@route("POST", "/api/google/drive/folder")
def r_google_drive_folder(c: Ctx) -> None:
    body = c.body
    try:
        res = _mgr().create_folder(
            parent_id=str(body.get("parent_id") or "root"),
            name=str(body.get("name") or ""),
        )
        c.json(200, res)
    except aios_google_cloud.GoogleCloudError as exc:
        _raise_google(exc)


@route("POST", "/api/google/drive/upload")
def r_google_drive_upload(c: Ctx) -> None:
    body = c.body
    parent_id = str(body.get("parent_id") or "root")
    local_path = str(body.get("local_path") or "").strip()
    try:
        if local_path:
            c.json(200, _mgr().push_local_file(local_path=local_path, parent_id=parent_id))
            return
        raw_b64 = str(body.get("data_b64") or "").strip()
        if "," in raw_b64 and raw_b64[:48].lower().startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[1]
        if not raw_b64:
            raise HttpError(400, "data_b64 or local_path is required")
        try:
            raw = base64.b64decode(raw_b64)
        except Exception as exc:
            raise HttpError(400, f"Invalid base64 payload: {exc}")
        res = _mgr().upload_file(
            parent_id=parent_id,
            filename=str(body.get("filename") or "upload.bin"),
            data=raw,
            mime_type=str(body.get("mime_type") or ""),
        )
        c.json(200, res)
    except aios_google_cloud.GoogleCloudError as exc:
        _raise_google(exc)


@route("GET", "/api/google/drive/download")
def r_google_drive_download(c: Ctx) -> None:
    try:
        data, mt, name = _mgr().download_file(
            file_id=c.q("file_id", ""),
            media_url=c.q("media_url", ""),
            filename=c.q("filename", ""),
        )
    except aios_google_cloud.GoogleCloudError as exc:
        _raise_google(exc)
    disp = "inline" if c.q("inline", "0") in ("1", "true", "yes") else "attachment"
    safe_name = name.replace('"', "").replace("\r", "").replace("\n", "")
    c.h.send_bytes(
        200,
        mt or "application/octet-stream",
        data,
        {
            "Content-Disposition": f'{disp}; filename="{safe_name}"',
            "Cache-Control": "no-store",
        },
    )


@route("DELETE", "/api/google/drive/file")
def r_google_drive_trash(c: Ctx) -> None:
    fid = c.q("file_id", "").strip()
    if not fid:
        fid = str(c.body.get("file_id") or "").strip()
    try:
        c.json(200, _mgr().trash_file(file_id=fid))
    except aios_google_cloud.GoogleCloudError as exc:
        _raise_google(exc)


# ==================== GOOGLE PHOTOS ====================


@route("GET", "/api/google/photos")
def r_google_photos(c: Ctx) -> None:
    try:
        res = _mgr().list_photos(
            source=c.q("source", "auto"),
            album_id=c.q("album_id", ""),
            query=c.q("q", ""),
            page_token=c.q("page_token", ""),
            limit=c.qi("limit", 60, 1, 100),
        )
        c.json(200, res)
    except aios_google_cloud.GoogleCloudError as exc:
        _raise_google(exc)


@route("GET", "/api/google/photos/albums")
def r_google_photos_albums(c: Ctx) -> None:
    try:
        c.json(200, _mgr().list_albums())
    except aios_google_cloud.GoogleCloudError as exc:
        _raise_google(exc)


@route("POST", "/api/google/photos/picker/start")
def r_google_picker_start(c: Ctx) -> None:
    try:
        c.json(200, _mgr().start_photos_picker_session())
    except aios_google_cloud.GoogleCloudError as exc:
        _raise_google(exc)


@route("GET", "/api/google/photos/picker/poll")
def r_google_picker_poll(c: Ctx) -> None:
    try:
        c.json(200, _mgr().poll_photos_picker_session(session_id=c.q("session_id", "")))
    except aios_google_cloud.GoogleCloudError as exc:
        _raise_google(exc)


@route("DELETE", "/api/google/photos/picker/clear")
def r_google_picker_clear(c: Ctx) -> None:
    c.json(200, _mgr().clear_picked_photos())


# ==================== MEDIA PROXY, PULL & STUDIO BRIDGE ====================


@route("GET", "/api/google/media/proxy")
def r_google_media_proxy(c: Ctx) -> None:
    try:
        data, mt = _mgr().get_media_proxy(
            file_id=c.q("file_id", ""),
            url=c.q("url", ""),
        )
    except aios_google_cloud.GoogleCloudError as exc:
        _raise_google(exc)
    c.h.send_bytes(200, mt or "image/jpeg", data, {"Cache-Control": "private, max-age=300"})


@route("POST", "/api/google/pull")
def r_google_pull(c: Ctx) -> None:
    body = c.body
    try:
        res = _mgr().pull_to_local(
            file_id=str(body.get("file_id") or ""),
            media_url=str(body.get("media_url") or ""),
            filename=str(body.get("filename") or ""),
            dest_dir=str(body.get("dest_dir") or ""),
        )
        c.json(200, res)
    except aios_google_cloud.GoogleCloudError as exc:
        _raise_google(exc)


@route("POST", "/api/google/to_studio")
def r_google_to_studio(c: Ctx) -> None:
    """Import a Google Drive or Google Photos image directly into Companion Studio Reference Vault."""
    body = c.body
    try:
        data, mt, name = _mgr().download_file(
            file_id=str(body.get("file_id") or ""),
            media_url=str(body.get("media_url") or ""),
            filename=str(body.get("filename") or ""),
        )
    except aios_google_cloud.GoogleCloudError as exc:
        _raise_google(exc)
    try:
        saved = aios_grok_archive.save_uploaded_ref(data, filename=name or "google_ref.jpg")
        c.json(200, {"ok": True, "mime_type": mt, "filename": name, **saved})
    except Exception as exc:
        raise HttpError(400, f"Studio ref import failed: {exc}")


@route("GET", "/api/google/local_sync")
def r_google_local_sync(c: Ctx) -> None:
    c.json(200, _mgr().list_local_sync(limit=c.qi("limit", 120, 1, 300)))


@route("GET", "/api/google/local_sync/file")
def r_google_local_sync_file(c: Ctx) -> None:
    try:
        fp = _mgr().resolve_local_sync_file(c.q("name", ""))
    except aios_google_cloud.GoogleCloudError as exc:
        _raise_google(exc)
    mt, _ = mimetypes.guess_type(str(fp))
    c.h.send_file(fp, mt or "application/octet-stream", {"Cache-Control": "no-store"})
