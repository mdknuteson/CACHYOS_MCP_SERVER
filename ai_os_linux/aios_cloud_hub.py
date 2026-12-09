#!/usr/bin/env python3
"""
aios_cloud_hub.py — Unified Cloud Vault Fabric across Google Drive, Google Photos, iCloud Drive & iCloud Photos.

Unifies:
  - aios_google_cloud.GoogleCloudManager  (Google Drive v3, Photos Picker v1, Drive Media, rclone gdrive)
  - aios_icloud.ICloudManager             (iCloud Drive + iCloud Photos via Rail A Linux & Rail B macOS peer)
  - Local /mnt/CLOUD (/mnt/sas3008/CLOUD) bulk archive

Provides:
  - SQLite WAL + FTS5 metadata/caption/OCR index (/mnt/nvme-fast/cloud-stack/cloud-cache/cloud_index.db)
  - Cross-cloud photo deduplication (sha256 + 64-bit dHash perceptual distance + filename/size matching)
  - Hot NVMe WebP thumbnail cache (solves Google Photos Picker 60-min baseUrl expiry & iCloud HEIC rendering)
  - Background cross-cloud streaming transfer job queue (Drive <-> iCloud <-> /mnt/CLOUD)
  - 1-click AI Cockpit dispatches: Companion Studio Ref, Vision AI (Venice/Grok) captioning, Stash ingest, LLM text read
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

import aios_google_cloud
import aios_icloud

CACHE_ROOT = Path(os.environ.get("AIOS_CLOUD_CACHE_DIR", "/mnt/nvme-fast/cloud-stack/cloud-cache"))
INDEX_DB_PATH = Path(os.environ.get("AIOS_CLOUD_INDEX_DB", str(CACHE_ROOT / "cloud_index.db")))
THUMB_DIR = Path(os.environ.get("AIOS_CLOUD_THUMB_DIR", str(CACHE_ROOT / "thumbs")))
STAGING_DIR = Path(os.environ.get("AIOS_CLOUD_STAGING_DIR", str(CACHE_ROOT / "staging")))
LOCAL_CLOUD_ROOT = Path(os.environ.get("AIOS_LOCAL_CLOUD_ROOT", "/mnt/sas3008/CLOUD"))

TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".json", ".yaml", ".yml", ".toml", ".csv", ".tsv",
    ".py", ".js", ".ts", ".html", ".css", ".sh", ".sql", ".ini", ".cfg", ".log", ".xml",
}


class CloudHubError(Exception):
    def __init__(self, message: str, *, code: str = "cloud_error", status: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


def hamming_hex(a: str, b: str) -> int:
    if not a or not b or len(a) != len(b):
        return 999
    try:
        return (int(a, 16) ^ int(b, 16)).bit_count()
    except ValueError:
        return 999


def _disk_stats(path: Path) -> dict[str, Any]:
    target = path
    while not target.exists() and target.parent != target:
        target = target.parent
    try:
        du = shutil.disk_usage(str(target))
        return {
            "path": str(path),
            "total_gb": round(du.total / (1024**3), 1),
            "used_gb": round(du.used / (1024**3), 1),
            "free_gb": round(du.free / (1024**3), 1),
            "used_pct": round((du.used / du.total) * 100.0, 1) if du.total else 0.0,
        }
    except OSError:
        return {"path": str(path), "total_gb": 0.0, "used_gb": 0.0, "free_gb": 0.0, "used_pct": 0.0}


def _to_jpeg_if_heif(raw: bytes, filename: str, mime_type: str) -> tuple[bytes, str, str]:
    """Ensure Venice/Grok Vision & Studio receive JPEG/PNG even when source is iCloud HEIC/HEIF."""
    ext = Path(filename).suffix.lower()
    if ext not in aios_icloud.HEIF_EXTS and "heic" not in mime_type.lower() and "heif" not in mime_type.lower():
        return raw, mime_type or aios_icloud.guess_mime(filename, "image/jpeg"), filename
    out_name = f"{Path(filename).stem}.jpg"
    if aios_icloud._PIL_ENABLED and aios_icloud.Image is not None:
        try:
            with aios_icloud.Image.open(io.BytesIO(raw)) as im:
                im = aios_icloud.ImageOps.exif_transpose(im) if aios_icloud.ImageOps is not None else im
                if im.mode != "RGB":
                    im = im.convert("RGB")
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=92)
                return buf.getvalue(), "image/jpeg", out_name
        except Exception:
            pass
    if shutil.which("magick"):
        with tempfile.TemporaryDirectory(prefix="aios_heic_") as td:
            in_fp = Path(td) / (f"in{ext or '.heic'}")
            out_fp = Path(td) / "out.jpg"
            in_fp.write_bytes(raw)
            p = subprocess.run(["magick", str(in_fp), "-auto-orient", "-quality", "92", str(out_fp)], capture_output=True, timeout=20)
            if p.returncode == 0 and out_fp.is_file():
                return out_fp.read_bytes(), "image/jpeg", out_name
    return raw, mime_type, filename


def _safe_fts_query(q: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_.-]+", q or "")
    if not tokens:
        return ""
    return " ".join(f'"{t}"*' for t in tokens[:10])


class CloudHub:
    """Unified multi-cloud index, deduplication, transfer queue, and AI Cockpit dispatcher."""

    def __init__(
        self,
        *,
        db_path: Path | None = None,
        thumb_dir: Path | None = None,
        local_cloud_root: Path | None = None,
        google_mgr: aios_google_cloud.GoogleCloudManager | None = None,
        icloud_mgr: aios_icloud.ICloudManager | None = None,
    ) -> None:
        self.db_path = db_path or INDEX_DB_PATH
        self.thumb_dir = thumb_dir or THUMB_DIR
        self.local_cloud_root = local_cloud_root or LOCAL_CLOUD_ROOT
        self._google_override = google_mgr
        self._icloud_override = icloud_mgr
        self._lock = threading.RLock()
        self._init_db()

    @property
    def google(self) -> aios_google_cloud.GoogleCloudManager:
        return self._google_override or aios_google_cloud.get_manager()

    @property
    def icloud(self) -> aios_icloud.ICloudManager:
        return self._icloud_override or aios_icloud.get_manager()

    # -------------------- SQLite WAL + FTS5 Schema --------------------

    def _conn(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_db(self) -> None:
        self.thumb_dir.mkdir(parents=True, exist_ok=True)
        conn = self._conn()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS cloud_items (
                    uid TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    remote_id TEXT NOT NULL,
                    parent_id TEXT DEFAULT '',
                    path_display TEXT DEFAULT '',
                    filename TEXT NOT NULL,
                    mime_type TEXT DEFAULT '',
                    kind TEXT DEFAULT 'other',
                    size_bytes INTEGER DEFAULT 0,
                    sha256 TEXT DEFAULT '',
                    phash TEXT DEFAULT '',
                    width INTEGER DEFAULT 0,
                    height INTEGER DEFAULT 0,
                    taken_at TEXT DEFAULT '',
                    modified_at TEXT DEFAULT '',
                    camera_model TEXT DEFAULT '',
                    album TEXT DEFAULT '',
                    thumb_url TEXT DEFAULT '',
                    media_url TEXT DEFAULT '',
                    web_url TEXT DEFAULT '',
                    local_path TEXT DEFAULT '',
                    thumb_path TEXT DEFAULT '',
                    ai_caption TEXT DEFAULT '',
                    extracted_text TEXT DEFAULT '',
                    is_live_photo INTEGER DEFAULT 0,
                    favorite INTEGER DEFAULT 0,
                    updated_at INTEGER DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_cloud_items_provider ON cloud_items(provider);
                CREATE INDEX IF NOT EXISTS idx_cloud_items_kind ON cloud_items(kind);
                CREATE INDEX IF NOT EXISTS idx_cloud_items_taken ON cloud_items(taken_at DESC);
                CREATE INDEX IF NOT EXISTS idx_cloud_items_sha ON cloud_items(sha256);
                CREATE INDEX IF NOT EXISTS idx_cloud_items_phash ON cloud_items(phash);

                CREATE TABLE IF NOT EXISTS cloud_tags (
                    uid TEXT NOT NULL,
                    tag TEXT NOT NULL,
                    source TEXT DEFAULT 'user',
                    confidence REAL DEFAULT 1.0,
                    PRIMARY KEY (uid, tag, source)
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS cloud_items_fts USING fts5(
                    uid UNINDEXED,
                    provider,
                    filename,
                    path_display,
                    album,
                    camera_model,
                    ai_caption,
                    extracted_text,
                    tags
                );

                CREATE TABLE IF NOT EXISTS sync_jobs (
                    job_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    source_provider TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    target_provider TEXT NOT NULL,
                    target_spec TEXT DEFAULT '',
                    filename TEXT DEFAULT '',
                    state TEXT NOT NULL DEFAULT 'queued',
                    bytes_done INTEGER DEFAULT 0,
                    bytes_total INTEGER DEFAULT 0,
                    result_json TEXT DEFAULT '{}',
                    error_msg TEXT DEFAULT '',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                """
            )
            conn.commit()
        finally:
            conn.close()

    def _upsert_item(self, conn: sqlite3.Connection, item: dict[str, Any], tags: list[str] | None = None) -> None:
        uid = str(item["uid"])
        now = int(time.time())
        existing = conn.execute(
            "SELECT sha256, phash, local_path, thumb_path, ai_caption, extracted_text FROM cloud_items WHERE uid = ?",
            (uid,),
        ).fetchone()

        def _keep(key: str) -> str:
            val = str(item.get(key) or "")
            if val:
                return val
            return str(existing[key] or "") if existing else ""

        row_vals = (
            uid,
            str(item.get("provider") or ""),
            str(item.get("remote_id") or ""),
            str(item.get("parent_id") or ""),
            str(item.get("path_display") or item.get("filename") or ""),
            str(item.get("filename") or ""),
            str(item.get("mime_type") or ""),
            str(item.get("kind") or "other"),
            int(item.get("size_bytes") or 0),
            _keep("sha256"),
            _keep("phash"),
            int(item.get("width") or 0),
            int(item.get("height") or 0),
            str(item.get("taken_at") or ""),
            str(item.get("modified_at") or ""),
            str(item.get("camera_model") or ""),
            str(item.get("album") or ""),
            str(item.get("thumb_url") or ""),
            str(item.get("media_url") or ""),
            str(item.get("web_url") or ""),
            _keep("local_path"),
            _keep("thumb_path"),
            _keep("ai_caption"),
            _keep("extracted_text"),
            1 if item.get("is_live_photo") else 0,
            1 if item.get("favorite") else 0,
            now,
        )
        conn.execute(
            """
            INSERT INTO cloud_items (
                uid, provider, remote_id, parent_id, path_display, filename, mime_type, kind,
                size_bytes, sha256, phash, width, height, taken_at, modified_at, camera_model,
                album, thumb_url, media_url, web_url, local_path, thumb_path, ai_caption,
                extracted_text, is_live_photo, favorite, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(uid) DO UPDATE SET
                parent_id=excluded.parent_id,
                path_display=excluded.path_display,
                filename=excluded.filename,
                mime_type=excluded.mime_type,
                kind=excluded.kind,
                size_bytes=CASE WHEN excluded.size_bytes > 0 THEN excluded.size_bytes ELSE cloud_items.size_bytes END,
                sha256=excluded.sha256,
                phash=excluded.phash,
                width=CASE WHEN excluded.width > 0 THEN excluded.width ELSE cloud_items.width END,
                height=CASE WHEN excluded.height > 0 THEN excluded.height ELSE cloud_items.height END,
                taken_at=CASE WHEN excluded.taken_at != '' THEN excluded.taken_at ELSE cloud_items.taken_at END,
                modified_at=CASE WHEN excluded.modified_at != '' THEN excluded.modified_at ELSE cloud_items.modified_at END,
                camera_model=CASE WHEN excluded.camera_model != '' THEN excluded.camera_model ELSE cloud_items.camera_model END,
                album=CASE WHEN excluded.album != '' THEN excluded.album ELSE cloud_items.album END,
                thumb_url=CASE WHEN excluded.thumb_url != '' THEN excluded.thumb_url ELSE cloud_items.thumb_url END,
                media_url=CASE WHEN excluded.media_url != '' THEN excluded.media_url ELSE cloud_items.media_url END,
                web_url=CASE WHEN excluded.web_url != '' THEN excluded.web_url ELSE cloud_items.web_url END,
                local_path=excluded.local_path,
                thumb_path=excluded.thumb_path,
                ai_caption=excluded.ai_caption,
                extracted_text=excluded.extracted_text,
                is_live_photo=excluded.is_live_photo,
                favorite=excluded.favorite,
                updated_at=excluded.updated_at
            """,
            row_vals,
        )
        if tags:
            for t in tags:
                clean_t = str(t).strip().lower()
                if clean_t:
                    conn.execute(
                        "INSERT OR REPLACE INTO cloud_tags (uid, tag, source, confidence) VALUES (?,?,?,?)",
                        (uid, clean_t, "vision_ai", 0.9),
                    )
        tag_rows = conn.execute("SELECT tag FROM cloud_tags WHERE uid = ?", (uid,)).fetchall()
        tag_str = " ".join(r["tag"] for r in tag_rows)
        conn.execute("DELETE FROM cloud_items_fts WHERE uid = ?", (uid,))
        conn.execute(
            "INSERT INTO cloud_items_fts (uid, provider, filename, path_display, album, camera_model, ai_caption, extracted_text, tags) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                uid,
                row_vals[1],
                row_vals[5],
                row_vals[4],
                row_vals[16],
                row_vals[15],
                row_vals[22],
                row_vals[23],
                tag_str,
            ),
        )

    # -------------------- Combined Status --------------------

    def status(self, *, probe: bool = False) -> dict[str, Any]:
        try:
            g_stat = self.google.status(probe_api=probe)
        except Exception as exc:
            g_stat = {"ok": False, "authenticated": False, "error": str(exc)}
        try:
            ic_stat = self.icloud.status(probe=probe)
        except Exception as exc:
            ic_stat = {"ok": False, "connected": False, "error": str(exc)}

        conn = self._conn()
        try:
            counts_rows = conn.execute("SELECT provider, COUNT(*) AS cnt FROM cloud_items GROUP BY provider").fetchall()
            counts = {r["provider"]: int(r["cnt"]) for r in counts_rows}
            total_items = sum(counts.values())
            captioned = int(conn.execute("SELECT COUNT(*) FROM cloud_items WHERE ai_caption != ''").fetchone()[0])
            active_jobs = int(conn.execute("SELECT COUNT(*) FROM sync_jobs WHERE state IN ('queued','running')").fetchone()[0])
            recent_jobs = [
                dict(r)
                for r in conn.execute("SELECT * FROM sync_jobs ORDER BY job_id DESC LIMIT 12").fetchall()
            ]
        finally:
            conn.close()

        alerts: list[dict[str, str]] = []
        if ic_stat.get("needs_2fa"):
            alerts.append({"level": "warn", "provider": "icloud", "message": "iCloud requires 6-digit Apple 2FA verification"})
        elif ic_stat.get("expiring_soon"):
            alerts.append({
                "level": "warn",
                "provider": "icloud",
                "message": f"iCloud trust session expires in {ic_stat.get('ttl_days')} days — re-verify soon",
            })

        g_connected = bool(g_stat.get("connected") or g_stat.get("authenticated"))
        g_email = str(g_stat.get("email") or (g_stat.get("user") or {}).get("email") or "")
        g_readonly = bool(g_stat.get("readonly") if "readonly" in g_stat else (g_stat.get("settings") or {}).get("readonly", False))
        return {
            "ok": True,
            "providers": {
                "google": {
                    "connected": g_connected,
                    "state": str(g_stat.get("state") or ("connected" if g_connected else "needs_auth")),
                    "message": str(g_stat.get("message") or ""),
                    "email": g_email,
                    "readonly": g_readonly,
                    "client_configured": bool(g_stat.get("client_configured", False)),
                    "client_source": str(g_stat.get("client_source") or ""),
                    "client_id_masked": str(g_stat.get("client_id_masked") or ""),
                    "picked_photos_count": int(g_stat.get("picked_photos_count") or 0),
                    "rclone": g_stat.get("rclone") or {},
                    "raw": g_stat,
                },
                "icloud": ic_stat,
            },
            "index": {
                "db_path": str(self.db_path),
                "total_items": total_items,
                "by_provider": counts,
                "vision_captioned": captioned,
            },
            "storage": {
                "nvme_cache": _disk_stats(CACHE_ROOT),
                "sas_cloud": _disk_stats(self.local_cloud_root),
            },
            "jobs": {
                "active_count": active_jobs,
                "recent": recent_jobs,
            },
            "alerts": alerts,
        }

    # -------------------- Unified File Browser --------------------

    def _list_local_cloud(self, *, rel_path: str = "", query: str = "", limit: int = 120) -> dict[str, Any]:
        root = self.local_cloud_root.resolve()
        root.mkdir(parents=True, exist_ok=True)
        clean = (rel_path or "").strip().strip("/")
        target = (root / clean).resolve() if clean else root
        if not target.is_relative_to(root) or not target.is_dir():
            raise CloudHubError(f"Local /mnt/CLOUD folder not found: /{clean}", code="not_found", status=404)
        qlow = (query or "").strip().lower()
        entries: list[dict[str, Any]] = []
        for p in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            if p.name.startswith("."):
                continue
            if qlow and qlow not in p.name.lower():
                continue
            st = p.stat()
            is_dir = p.is_dir()
            rel = str(p.relative_to(root))
            mt = "inode/directory" if is_dir else aios_icloud.guess_mime(p.name)
            entries.append({
                "id": rel,
                "path": rel,
                "name": p.name,
                "is_dir": is_dir,
                "mime_type": mt,
                "size": 0 if is_dir else st.st_size,
                "modified_time": dt.datetime.fromtimestamp(st.st_mtime, tz=dt.timezone.utc).isoformat(),
                "is_image": (not is_dir) and aios_icloud.is_image(p.name, mt),
                "is_video": (not is_dir) and aios_icloud.is_video(p.name, mt),
                "provider": "local",
            })
            if len(entries) >= limit:
                break
        crumbs = [{"id": "", "name": "/mnt/CLOUD"}]
        acc = ""
        for part in [x for x in clean.split("/") if x]:
            acc = f"{acc}/{part}" if acc else part
            crumbs.append({"id": acc, "name": part})
        return {"ok": True, "provider": "local", "path": clean, "breadcrumbs": crumbs, "entries": entries}

    def list_files(
        self,
        *,
        provider: str = "gdrive",
        folder_id: str = "",
        query: str = "",
        limit: int = 120,
    ) -> dict[str, Any]:
        prov = (provider or "gdrive").strip().lower()
        if prov in ("local", "local_cloud", "sas"):
            return self._list_local_cloud(rel_path=folder_id, query=query, limit=limit)
        if prov in ("icloud", "icloud_drive"):
            return self.icloud.list_drive(path=folder_id, query=query, limit=limit)
        if prov in ("google", "gdrive", "google_drive"):
            res = self.google.list_files(folder_id=folder_id or "root", query=query, limit=limit)
            for e in res.get("entries") or []:
                e["provider"] = "gdrive"
            res["provider"] = "gdrive"
            return res
        raise CloudHubError(f"Unsupported file provider: {provider}", code="invalid_provider", status=400)

    # -------------------- Unified Photos Timeline & Dedupe --------------------

    def _dedupe_photo_list(self, photos: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Collapse cross-cloud duplicates (exact sha256, dHash <= 6, or filename+size match)."""
        merged: list[dict[str, Any]] = []
        for item in photos:
            matched_idx = -1
            sha = str(item.get("sha256") or "")
            ph = str(item.get("phash") or "")
            fn = str(item.get("filename") or "").lower()
            sz = int(item.get("size") or item.get("size_bytes") or 0)

            for i, existing in enumerate(merged):
                if sha and existing.get("sha256") and sha == existing["sha256"]:
                    matched_idx = i
                    break
                if ph and existing.get("phash") and hamming_hex(ph, existing["phash"]) <= 6:
                    matched_idx = i
                    break
                if fn and sz > 0 and fn == str(existing.get("filename") or "").lower() and sz == int(existing.get("size") or 0):
                    matched_idx = i
                    break

            prov = str(item.get("provider") or item.get("source") or "unknown")
            if matched_idx >= 0:
                ex = merged[matched_idx]
                provs = list(ex.get("providers") or [ex.get("provider")])
                if prov not in provs:
                    provs.append(prov)
                ex["providers"] = provs
                ex["duplicate_count"] = len(provs)
                # Prefer higher resolution metadata if duplicate is sharper
                if int(item.get("width") or 0) * int(item.get("height") or 0) > int(ex.get("width") or 0) * int(ex.get("height") or 0):
                    ex["width"] = item.get("width", ex.get("width", 0))
                    ex["height"] = item.get("height", ex.get("height", 0))
                if not ex.get("ai_caption") and item.get("ai_caption"):
                    ex["ai_caption"] = item["ai_caption"]
            else:
                copy = dict(item)
                copy["providers"] = [prov]
                copy["duplicate_count"] = 1
                merged.append(copy)
        return merged

    def list_photos(
        self,
        *,
        provider: str = "all",
        album: str = "",
        query: str = "",
        dedupe: bool = True,
        live_fetch: bool = False,
        limit: int = 80,
    ) -> dict[str, Any]:
        prov = (provider or "all").strip().lower()
        photos: list[dict[str, Any]] = []
        notes: list[str] = []

        # 1. Read from local unified index first (instant, includes AI captions & pHash)
        conn = self._conn()
        try:
            clauses = ["kind IN ('image', 'video', 'live_photo')"]
            params: list[Any] = []
            if prov != "all":
                if prov in ("google", "gphotos"):
                    clauses.append("provider IN ('gphotos', 'photos_picker', 'google_photos', 'drive_media')")
                elif prov in ("icloud", "icloud_photos"):
                    clauses.append("provider = 'icloud_photos'")
                else:
                    clauses.append("provider = ?")
                    params.append(prov)
            if album:
                clauses.append("lower(album) = lower(?)")
                params.append(album)
            if query.strip():
                qpat = f"%{query.strip().lower()}%"
                clauses.append("(lower(filename) LIKE ? OR lower(ai_caption) LIKE ? OR lower(album) LIKE ? OR lower(camera_model) LIKE ?)")
                params.extend([qpat, qpat, qpat, qpat])
            sql = f"SELECT * FROM cloud_items WHERE {' AND '.join(clauses)} ORDER BY COALESCE(NULLIF(taken_at,''), modified_at) DESC LIMIT ?"
            params.append(min(max(limit * 2, 1), 400))
            rows = conn.execute(sql, params).fetchall()
            for r in rows:
                d = dict(r)
                t_url = d["thumb_url"]
                if d["thumb_path"] and Path(d["thumb_path"]).is_file():
                    t_url = f"/api/cloud/thumb?uid={urllib.parse.quote(d['uid'], safe='')}"
                photos.append({
                    "uid": d["uid"],
                    "id": d["remote_id"],
                    "provider": d["provider"],
                    "filename": d["filename"],
                    "mime_type": d["mime_type"],
                    "size": d["size_bytes"],
                    "width": d["width"],
                    "height": d["height"],
                    "creation_time": d["taken_at"] or d["modified_at"],
                    "camera": d["camera_model"],
                    "album": d["album"],
                    "is_video": d["kind"] == "video",
                    "is_live_photo": bool(d["is_live_photo"]),
                    "favorite": bool(d["favorite"]),
                    "thumb_url": t_url,
                    "media_url": d["media_url"],
                    "web_url": d["web_url"],
                    "local_path": d["local_path"],
                    "sha256": d["sha256"],
                    "phash": d["phash"],
                    "ai_caption": d["ai_caption"],
                })
        finally:
            conn.close()

        # 2. If index is empty or live_fetch=True, pull live from connected providers
        if live_fetch or not photos:
            if prov in ("all", "google", "gphotos", "photos_picker", "drive_media"):
                try:
                    gres = self.google.list_photos(source="auto" if prov in ("all", "google", "gphotos") else prov, query=query, limit=min(limit, 80))
                    for p in gres.get("photos") or []:
                        p_copy = dict(p)
                        p_copy.setdefault("provider", p.get("source") or "gphotos")
                        p_copy.setdefault("uid", f"{p_copy['provider']}:{p.get('id')}")
                        photos.append(p_copy)
                    if gres.get("note"):
                        notes.append(str(gres["note"]))
                except Exception as exc:
                    notes.append(f"Google Photos: {exc}")

            if prov in ("all", "icloud", "icloud_photos"):
                try:
                    ires = self.icloud.list_photos(album=album or "All Photos", query=query, limit=min(limit, 80))
                    for p in ires.get("photos") or []:
                        p_copy = dict(p)
                        p_copy["provider"] = "icloud_photos"
                        p_copy["uid"] = f"icloud_photos:{p.get('id')}"
                        photos.append(p_copy)
                except Exception as exc:
                    notes.append(f"iCloud Photos: {exc}")

        photos.sort(key=lambda x: str(x.get("creation_time") or ""), reverse=True)
        raw_count = len(photos)
        if dedupe:
            photos = self._dedupe_photo_list(photos)
        photos = photos[:limit]

        return {
            "ok": True,
            "provider": prov,
            "deduped": dedupe,
            "collapsed_duplicates": max(0, raw_count - len(photos)) if dedupe else 0,
            "photos": photos,
            "notes": notes,
        }

    # -------------------- Indexing & NVMe Thumbnail Cache --------------------

    def _cache_thumb_bytes(self, uid: str, raw: bytes, filename: str, mime_type: str = "") -> tuple[str, str]:
        """Save WebP thumbnail on NVMe and return (thumb_path, dhash)."""
        key = hashlib.sha256(uid.encode("utf-8")).hexdigest()[:32]
        tb, tmt = aios_icloud.transcode_to_webp_thumb(raw, filename=filename, mime_type=mime_type)
        fp = self.thumb_dir / f"{key}.webp"
        if tmt == "image/webp":
            fp.write_bytes(tb)
            ph = aios_icloud.compute_dhash(tb)
            return str(fp), ph
        return "", aios_icloud.compute_dhash(raw) if aios_icloud.is_image(filename, mime_type) else ""

    def index_refresh(self, *, provider: str = "all", limit_per_provider: int = 120, cache_thumbs: bool = True) -> dict[str, Any]:
        prov = (provider or "all").strip().lower()
        indexed: dict[str, int] = {}
        errors: dict[str, str] = {}
        conn = self._conn()
        try:
            # 1. Google Drive + Google Photos (Picker & Drive Media)
            if prov in ("all", "google", "gdrive"):
                try:
                    res = self.google.list_files(folder_id="root", limit=limit_per_provider)
                    cnt = 0
                    for e in res.get("entries") or []:
                        fid = str(e.get("id") or "")
                        if not fid:
                            continue
                        fname = str(e.get("name") or "")
                        mt = str(e.get("mime_type") or "")
                        kind = "folder" if e.get("is_dir") else ("image" if e.get("is_image") else ("video" if e.get("is_video") else "doc"))
                        self._upsert_item(conn, {
                            "uid": f"gdrive:{fid}",
                            "provider": "gdrive",
                            "remote_id": fid,
                            "parent_id": "root",
                            "path_display": f"/{fname}",
                            "filename": fname,
                            "mime_type": mt,
                            "kind": kind,
                            "size_bytes": int(e.get("size") or 0),
                            "modified_at": str(e.get("modified_time") or ""),
                            "thumb_url": str(e.get("thumb_url") or ""),
                            "web_url": str(e.get("web_url") or ""),
                        })
                        cnt += 1
                    indexed["gdrive"] = cnt
                except Exception as exc:
                    errors["gdrive"] = str(exc)

            if prov in ("all", "google", "gphotos"):
                try:
                    pres = self.google.list_photos(source="auto", limit=min(limit_per_provider, 100))
                    cnt = 0
                    for p in pres.get("photos") or []:
                        pid = str(p.get("id") or "")
                        if not pid:
                            continue
                        src = str(p.get("source") or "gphotos")
                        uid = f"{src}:{pid}"
                        fname = str(p.get("filename") or pid)
                        mt = str(p.get("mime_type") or aios_icloud.guess_mime(fname, "image/jpeg"))
                        tpath, ph = "", ""
                        # Proactively cache Picker/Google thumbnails onto NVMe before 60-min baseUrl expiry
                        if cache_thumbs and p.get("thumb_url") and cnt < 30:
                            try:
                                tb_raw, tb_mt = self.google.get_media_proxy(
                                    file_id=(pid if src == "drive_media" else ""),
                                    url=str(p.get("thumb_url") or ""),
                                )
                                tpath, ph = self._cache_thumb_bytes(uid, tb_raw, fname, tb_mt)
                            except Exception:
                                pass
                        self._upsert_item(conn, {
                            "uid": uid,
                            "provider": src,
                            "remote_id": pid,
                            "path_display": fname,
                            "filename": fname,
                            "mime_type": mt,
                            "kind": "video" if p.get("is_video") else "image",
                            "size_bytes": int(p.get("size") or 0),
                            "phash": ph,
                            "width": int(p.get("width") or 0),
                            "height": int(p.get("height") or 0),
                            "taken_at": str(p.get("creation_time") or ""),
                            "camera_model": str(p.get("camera") or ""),
                            "thumb_url": str(p.get("thumb_url") or ""),
                            "media_url": str(p.get("media_url") or ""),
                            "web_url": str(p.get("web_url") or ""),
                            "thumb_path": tpath,
                        })
                        cnt += 1
                    indexed["gphotos"] = cnt
                except Exception as exc:
                    errors["gphotos"] = str(exc)

            # 2. iCloud Drive
            if prov in ("all", "icloud", "icloud_drive"):
                try:
                    dres = self.icloud.list_drive(path="", limit=limit_per_provider)
                    cnt = 0
                    for e in dres.get("entries") or []:
                        epath = str(e.get("path") or e.get("name") or "")
                        if not epath:
                            continue
                        fname = str(e.get("name") or "")
                        mt = str(e.get("mime_type") or "")
                        kind = "folder" if e.get("is_dir") else ("image" if e.get("is_image") else ("video" if e.get("is_video") else "doc"))
                        self._upsert_item(conn, {
                            "uid": f"icloud_drive:{epath}",
                            "provider": "icloud_drive",
                            "remote_id": epath,
                            "path_display": f"/{epath}",
                            "filename": fname,
                            "mime_type": mt,
                            "kind": kind,
                            "size_bytes": int(e.get("size") or 0),
                            "modified_at": str(e.get("modified_time") or ""),
                        })
                        cnt += 1
                    indexed["icloud_drive"] = cnt
                except Exception as exc:
                    errors["icloud_drive"] = str(exc)

            # 3. iCloud Photos
            if prov in ("all", "icloud", "icloud_photos"):
                try:
                    ipres = self.icloud.list_photos(album="All Photos", limit=min(limit_per_provider, 100))
                    cnt = 0
                    for p in ipres.get("photos") or []:
                        pid = str(p.get("id") or "")
                        if not pid:
                            continue
                        uid = f"icloud_photos:{pid}"
                        fname = str(p.get("filename") or pid)
                        mt = str(p.get("mime_type") or aios_icloud.guess_mime(fname, "image/jpeg"))
                        tpath, ph = "", ""
                        if cache_thumbs and cnt < 30:
                            try:
                                tb_raw, tb_mt, _ = self.icloud.download_photo(photo_id=pid, variant="thumb")
                                tpath, ph = self._cache_thumb_bytes(uid, tb_raw, fname, tb_mt)
                            except Exception:
                                pass
                        self._upsert_item(conn, {
                            "uid": uid,
                            "provider": "icloud_photos",
                            "remote_id": pid,
                            "path_display": fname,
                            "filename": fname,
                            "mime_type": mt,
                            "kind": "video" if p.get("is_video") else ("live_photo" if p.get("is_live_photo") else "image"),
                            "size_bytes": int(p.get("size") or 0),
                            "phash": ph,
                            "width": int(p.get("width") or 0),
                            "height": int(p.get("height") or 0),
                            "taken_at": str(p.get("creation_time") or ""),
                            "album": str(p.get("album") or "All Photos"),
                            "thumb_url": str(p.get("thumb_url") or ""),
                            "media_url": str(p.get("media_url") or ""),
                            "thumb_path": tpath,
                            "is_live_photo": bool(p.get("is_live_photo")),
                            "favorite": bool(p.get("favorite")),
                        })
                        cnt += 1
                    indexed["icloud_photos"] = cnt
                except Exception as exc:
                    errors["icloud_photos"] = str(exc)

            # 4. Local /mnt/CLOUD scan (bounded depth 3)
            if prov in ("all", "local"):
                cnt = 0
                root = self.local_cloud_root.resolve()
                if root.is_dir():
                    for p in root.rglob("*"):
                        if cnt >= limit_per_provider:
                            break
                        if not p.is_file() or p.name.startswith("."):
                            continue
                        try:
                            rel = str(p.relative_to(root))
                            if rel.count("/") > 3:
                                continue
                            st = p.stat()
                            mt = aios_icloud.guess_mime(p.name)
                            is_img = aios_icloud.is_image(p.name, mt)
                            is_vid = aios_icloud.is_video(p.name, mt)
                            kind = "image" if is_img else ("video" if is_vid else "doc")
                            uid = f"local:{rel}"
                            tpath, ph = "", ""
                            if cache_thumbs and is_img and st.st_size <= 25 * 1024 * 1024 and cnt < 40:
                                try:
                                    tpath, ph = self._cache_thumb_bytes(uid, p.read_bytes(), p.name, mt)
                                except Exception:
                                    pass
                            self._upsert_item(conn, {
                                "uid": uid,
                                "provider": "local",
                                "remote_id": rel,
                                "path_display": f"/mnt/CLOUD/{rel}",
                                "filename": p.name,
                                "mime_type": mt,
                                "kind": kind,
                                "size_bytes": st.st_size,
                                "phash": ph,
                                "modified_at": dt.datetime.fromtimestamp(st.st_mtime, tz=dt.timezone.utc).isoformat(),
                                "local_path": str(p),
                                "thumb_path": tpath,
                            })
                            cnt += 1
                        except Exception:
                            continue
                indexed["local"] = cnt

            conn.commit()
        finally:
            conn.close()

        return {"ok": True, "indexed": indexed, "errors": errors}

    # -------------------- Instant FTS5 Search & Duplicates --------------------

    def search(
        self,
        *,
        query: str = "",
        provider: str = "all",
        kind: str = "all",
        limit: int = 60,
    ) -> dict[str, Any]:
        lim = min(max(int(limit), 1), 200)
        q = (query or "").strip()
        prov = (provider or "all").strip().lower()
        knd = (kind or "all").strip().lower()

        conn = self._conn()
        try:
            clauses: list[str] = []
            params: list[Any] = []
            if prov != "all":
                clauses.append("ci.provider = ?")
                params.append(prov)
            if knd != "all":
                clauses.append("ci.kind = ?")
                params.append(knd)

            if q:
                fts_q = _safe_fts_query(q)
                if fts_q:
                    where = (" AND " + " AND ".join(clauses)) if clauses else ""
                    rows = conn.execute(
                        f"""
                        SELECT ci.* FROM cloud_items_fts f
                        JOIN cloud_items ci ON ci.uid = f.uid
                        WHERE cloud_items_fts MATCH ?{where}
                        ORDER BY rank, ci.updated_at DESC
                        LIMIT ?
                        """,
                        [fts_q, *params, lim],
                    ).fetchall()
                else:
                    rows = []
            else:
                where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
                rows = conn.execute(
                    f"SELECT ci.* FROM cloud_items ci {where} ORDER BY ci.updated_at DESC LIMIT ?",
                    [*params, lim],
                ).fetchall()

            results = []
            for r in rows:
                d = dict(r)
                if d["thumb_path"] and Path(d["thumb_path"]).is_file():
                    d["thumb_url"] = f"/api/cloud/thumb?uid={urllib.parse.quote(d['uid'], safe='')}"
                results.append(d)
        finally:
            conn.close()

        return {"ok": True, "query": q, "count": len(results), "results": results}

    def list_duplicates(self, *, limit: int = 50) -> dict[str, Any]:
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT uid, provider, remote_id, filename, size_bytes, sha256, phash, taken_at, width, height, thumb_path FROM cloud_items WHERE kind IN ('image','video','live_photo') ORDER BY updated_at DESC LIMIT 800"
            ).fetchall()
        finally:
            conn.close()

        items = [dict(r) for r in rows]
        groups: list[list[dict[str, Any]]] = []
        used: set[str] = set()
        for i, a in enumerate(items):
            if a["uid"] in used:
                continue
            grp = [a]
            for b in items[i + 1 :]:
                if b["uid"] in used:
                    continue
                same_sha = bool(a["sha256"] and a["sha256"] == b["sha256"])
                same_phash = bool(a["phash"] and b["phash"] and hamming_hex(a["phash"], b["phash"]) <= 6)
                same_meta = bool(a["size_bytes"] > 0 and a["size_bytes"] == b["size_bytes"] and a["filename"].lower() == b["filename"].lower())
                if same_sha or same_phash or same_meta:
                    grp.append(b)
                    used.add(b["uid"])
            if len(grp) > 1:
                used.add(a["uid"])
                groups.append(grp)
                if len(groups) >= limit:
                    break
        return {"ok": True, "duplicate_groups": len(groups), "groups": groups}

    def resolve_thumb_file(self, uid: str) -> Path:
        conn = self._conn()
        try:
            row = conn.execute("SELECT thumb_path FROM cloud_items WHERE uid = ?", (uid,)).fetchone()
        finally:
            conn.close()
        if not row or not row["thumb_path"]:
            raise CloudHubError("Cached thumbnail not found", code="not_found", status=404)
        fp = Path(row["thumb_path"]).resolve()
        if not fp.is_relative_to(self.thumb_dir.resolve()) or not fp.is_file():
            raise CloudHubError("Cached thumbnail missing on disk", code="not_found", status=404)
        return fp

    # -------------------- Unified Download & LLM Text Reader --------------------

    def download_item(
        self,
        *,
        provider: str,
        item_id: str = "",
        media_url: str = "",
        filename: str = "",
    ) -> tuple[bytes, str, str]:
        prov = (provider or "").strip().lower()
        if prov in ("local", "local_cloud", "sas"):
            root = self.local_cloud_root.resolve()
            fp = (root / item_id.strip().lstrip("/")).resolve()
            if not fp.is_relative_to(root) or not fp.is_file():
                raise CloudHubError(f"Local file not found: {item_id}", code="not_found", status=404)
            return fp.read_bytes(), aios_icloud.guess_mime(fp.name), fp.name
        if prov in ("icloud_drive",):
            return self.icloud.download_drive_file(path=item_id)
        if prov in ("icloud_photos",):
            return self.icloud.download_photo(photo_id=item_id, variant="original")
        if prov in ("gdrive", "google_drive", "gphotos", "photos_picker", "google_photos", "drive_media"):
            return self.google.download_file(file_id=item_id if not media_url else "", media_url=media_url, filename=filename)
        raise CloudHubError(f"Unsupported provider: {provider}", code="invalid_provider", status=400)

    def read_text(
        self,
        *,
        provider: str,
        item_id: str,
        max_chars: int = 24000,
    ) -> dict[str, Any]:
        raw, mt, name = self.download_item(provider=provider, item_id=item_id)
        ext = Path(name).suffix.lower()
        text = ""
        if ext == ".pdf" or mt == "application/pdf":
            if shutil.which("pdftotext"):
                with tempfile.TemporaryDirectory(prefix="aios_pdf_") as td:
                    pf = Path(td) / "doc.pdf"
                    pf.write_bytes(raw)
                    p = subprocess.run(["pdftotext", str(pf), "-"], capture_output=True, text=True, timeout=20)
                    text = p.stdout if p.returncode == 0 else ""
            if not text:
                raise CloudHubError("PDF text extraction unavailable (install poppler/pdftotext).", code="pdf_extract_failed", status=422)
        elif ext in TEXT_EXTS or mt.startswith("text/") or mt in ("application/json", "application/xml"):
            text = raw.decode("utf-8", errors="replace")
        else:
            raise CloudHubError(f"File '{name}' ({mt}) is not a supported text/PDF document.", code="unsupported_text_type", status=415)

        clipped = text[: max(256, min(max_chars, 60000))]
        # Persist snippet into cloud_index.db for future FTS5 searches
        uid = f"{provider}:{item_id}"
        conn = self._conn()
        try:
            self._upsert_item(conn, {
                "uid": uid,
                "provider": provider,
                "remote_id": item_id,
                "filename": name,
                "mime_type": mt,
                "kind": "doc",
                "size_bytes": len(raw),
                "extracted_text": clipped[:8000],
            })
            conn.commit()
        finally:
            conn.close()
        return {
            "ok": True,
            "provider": provider,
            "item_id": item_id,
            "filename": name,
            "mime_type": mt,
            "truncated": len(text) > len(clipped),
            "text": clipped,
        }

    # -------------------- Async Cross-Cloud Transfer Queue --------------------

    def list_jobs(self, *, limit: int = 30) -> list[dict[str, Any]]:
        conn = self._conn()
        try:
            rows = conn.execute("SELECT * FROM sync_jobs ORDER BY job_id DESC LIMIT ?", (min(max(limit, 1), 100),)).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    d["result"] = json.loads(d.pop("result_json") or "{}")
                except Exception:
                    d["result"] = {}
                out.append(d)
            return out
        finally:
            conn.close()

    def _update_job(self, job_id: int, **fields: Any) -> None:
        fields["updated_at"] = int(time.time())
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [job_id]
        conn = self._conn()
        try:
            conn.execute(f"UPDATE sync_jobs SET {cols} WHERE job_id = ?", vals)
            conn.commit()
        finally:
            conn.close()

    def start_transfer(
        self,
        *,
        source_provider: str,
        source_id: str,
        target_provider: str,
        target_folder: str = "",
        filename: str = "",
        media_url: str = "",
        sync: bool = False,
    ) -> dict[str, Any]:
        now = int(time.time())
        conn = self._conn()
        try:
            cur = conn.execute(
                """
                INSERT INTO sync_jobs (kind, source_provider, source_id, target_provider, target_spec, filename, state, created_at, updated_at)
                VALUES ('cross_copy', ?, ?, ?, ?, ?, 'queued', ?, ?)
                """,
                (source_provider, source_id, target_provider, target_folder, filename, now, now),
            )
            job_id = int(cur.lastrowid)
            conn.commit()
        finally:
            conn.close()

        def _worker() -> None:
            self._update_job(job_id, state="running")
            try:
                raw, mt, dl_name = self.download_item(
                    provider=source_provider,
                    item_id=source_id,
                    media_url=media_url,
                    filename=filename,
                )
                out_name = os.path.basename((filename or dl_name or "cloud-file.bin").strip()) or "cloud-file.bin"
                self._update_job(job_id, filename=out_name, bytes_total=len(raw), bytes_done=len(raw) // 2)

                tgt = target_provider.strip().lower()
                result: dict[str, Any]
                if tgt in ("local", "local_cloud", "sas"):
                    sub = target_folder.strip().strip("/")
                    if not sub:
                        sub = {
                            "gdrive": "GDRIVE",
                            "gphotos": "GPHOTOS",
                            "photos_picker": "GPHOTOS",
                            "drive_media": "GPHOTOS",
                            "icloud_drive": "ICLOUD_DRIVE",
                            "icloud_photos": "ICLOUD_PHOTOS",
                        }.get(source_provider.lower(), "IMPORT")
                    dest_dir = (self.local_cloud_root / sub).resolve()
                    if not dest_dir.is_relative_to(self.local_cloud_root.resolve()):
                        raise CloudHubError("Invalid local target folder", code="invalid_target", status=400)
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    out_fp = dest_dir / out_name
                    out_fp.write_bytes(raw)
                    result = {"local_path": str(out_fp), "size": len(raw), "mime_type": mt}
                elif tgt in ("gdrive", "google_drive"):
                    result = self.google.upload_file(parent_id=target_folder or "root", filename=out_name, data=raw, mime_type=mt)
                elif tgt in ("icloud", "icloud_drive"):
                    result = self.icloud.upload_drive_file(parent_path=target_folder, filename=out_name, data=raw)
                else:
                    raise CloudHubError(f"Unsupported transfer target: {target_provider}", code="invalid_target", status=400)

                self._update_job(
                    job_id,
                    state="done",
                    bytes_done=len(raw),
                    bytes_total=len(raw),
                    result_json=json.dumps(result),
                )
            except Exception as exc:
                self._update_job(job_id, state="failed", error_msg=str(exc)[:500])

        if sync:
            _worker()
            jobs = [j for j in self.list_jobs(limit=10) if j["job_id"] == job_id]
            return {"ok": True, "job": jobs[0] if jobs else {"job_id": job_id}}

        t = threading.Thread(target=_worker, name=f"cloud-xfer-{job_id}", daemon=True)
        t.start()
        return {"ok": True, "job_id": job_id, "state": "queued"}

    # -------------------- 1-Click Cockpit AI Dispatches --------------------

    def dispatch(
        self,
        *,
        action: str,
        provider: str,
        item_id: str = "",
        media_url: str = "",
        filename: str = "",
        engine: str = "venice",
        preset: str = "describe",
        custom_prompt: str = "",
    ) -> dict[str, Any]:
        act = (action or "").strip().lower()
        raw, mt, dl_name = self.download_item(provider=provider, item_id=item_id, media_url=media_url, filename=filename)
        fname = os.path.basename((filename or dl_name or "cloud_item.jpg").strip()) or "cloud_item.jpg"

        if act == "studio":
            import aios_grok_archive

            img_bytes, img_mt, img_name = _to_jpeg_if_heif(raw, fname, mt)
            saved = aios_grok_archive.save_uploaded_ref(img_bytes, filename=img_name)
            return {"ok": True, "action": "studio", "filename": img_name, "mime_type": img_mt, **saved}

        if act in ("local", "stash"):
            sub = "ICLOUD_PHOTOS" if "icloud" in provider.lower() else ("GPHOTOS" if "photo" in provider.lower() else "GDRIVE")
            dest_dir = (self.local_cloud_root / sub).resolve()
            dest_dir.mkdir(parents=True, exist_ok=True)
            out_fp = dest_dir / fname
            out_fp.write_bytes(raw)
            sha = hashlib.sha256(raw).hexdigest()
            uid = f"{provider}:{item_id or fname}"
            tpath, ph = self._cache_thumb_bytes(uid, raw, fname, mt) if aios_icloud.is_image(fname, mt) else ("", "")
            conn = self._conn()
            try:
                self._upsert_item(conn, {
                    "uid": uid,
                    "provider": provider,
                    "remote_id": item_id or fname,
                    "filename": fname,
                    "mime_type": mt,
                    "kind": "image" if aios_icloud.is_image(fname, mt) else ("video" if aios_icloud.is_video(fname, mt) else "doc"),
                    "size_bytes": len(raw),
                    "sha256": sha,
                    "phash": ph,
                    "local_path": str(out_fp),
                    "thumb_path": tpath,
                })
                conn.commit()
            finally:
                conn.close()
            return {"ok": True, "action": act, "local_path": str(out_fp), "filename": fname, "size": len(raw), "sha256": sha, "phash": ph}

        if act == "vision":
            import aios_vision

            img_bytes, img_mt, img_name = _to_jpeg_if_heif(raw, fname, mt)
            b64 = f"data:{img_mt};base64,{base64.b64encode(img_bytes).decode('ascii')}"
            vres = aios_vision.analyze(
                source={"kind": "frame", "image_b64": b64},
                engine=engine or "venice",
                preset=preset or "describe",
                custom_prompt=custom_prompt,
            )
            caption = str(vres.get("answer") or vres.get("text") or "").strip()
            tags: list[str] = []
            if caption.startswith("{"):
                try:
                    parsed = json.loads(caption)
                    if isinstance(parsed, dict):
                        tags = [str(t) for t in (parsed.get("tags") or []) if str(t).strip()]
                        if parsed.get("details"):
                            caption = str(parsed["details"])
                except Exception:
                    pass
            uid = f"{provider}:{item_id or fname}"
            tpath, ph = self._cache_thumb_bytes(uid, img_bytes, img_name, img_mt)
            conn = self._conn()
            try:
                self._upsert_item(
                    conn,
                    {
                        "uid": uid,
                        "provider": provider,
                        "remote_id": item_id or fname,
                        "filename": fname,
                        "mime_type": mt,
                        "kind": "image",
                        "size_bytes": len(raw),
                        "phash": ph,
                        "thumb_path": tpath,
                        "ai_caption": caption[:2000],
                    },
                    tags=tags,
                )
                conn.commit()
            finally:
                conn.close()
            return {"ok": True, "action": "vision", "uid": uid, "caption": caption, "tags": tags, "vision": vres}

        raise CloudHubError(f"Unsupported dispatch action: {action}", code="invalid_action", status=400)


_HUB: CloudHub | None = None
_HUB_LOCK = threading.Lock()


def get_hub() -> CloudHub:
    global _HUB
    with _HUB_LOCK:
        if _HUB is None:
            _HUB = CloudHub()
        return _HUB
