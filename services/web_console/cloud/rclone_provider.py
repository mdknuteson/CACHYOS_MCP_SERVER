"""Universal multi-cloud adapter powered by host rclone (Google Drive, Dropbox, OneDrive, S3/R2/B2, WebDAV, iCloud, Box)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .base import (
    CloudError,
    CloudProvider,
    RCLONE_TYPE_TO_PROVIDER,
    guess_mime,
    is_image_name,
    is_media_name,
    is_video_name,
)
from .store import CloudStore

REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$")


def _clean_rel_path(path: str) -> str:
    p = (path or "").strip().replace("\\", "/")
    parts = [seg for seg in p.split("/") if seg and seg not in (".", "..")]
    return "/".join(parts)


class RcloneCloudProvider(CloudProvider):
    """Wraps host rclone CLI for multi-provider cloud file & photo library access."""

    def __init__(self, store: CloudStore, rclone_bin: str | None = None):
        self.store = store
        self.rclone_bin = rclone_bin or shutil.which("rclone") or "/usr/bin/rclone"

    def is_available(self) -> bool:
        return bool(self.rclone_bin and Path(self.rclone_bin).is_file())

    def _config_args(self, account: dict[str, Any] | None) -> list[str]:
        if account:
            cfg = account.get("config") or {}
            src = str(cfg.get("rclone_config_source") or "host")
            if src == "console":
                return ["--config", str(self.store.rclone_conf)]
        return []

    def _run(
        self,
        args: list[str],
        *,
        account: dict[str, Any] | None = None,
        timeout: int = 30,
        binary: bool = False,
    ) -> tuple[int, bytes, str]:
        if not self.is_available():
            raise CloudError("rclone binary not found on host", code="rclone_missing", status=503)
        cmd = [self.rclone_bin, *self._config_args(account), *args]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            if binary:
                return proc.returncode, proc.stdout, err
            return proc.returncode, proc.stdout, err
        except subprocess.TimeoutExpired as exc:
            raise CloudError(f"rclone command timed out after {timeout}s", code="timeout", status=504) from exc
        except Exception as exc:
            raise CloudError(f"rclone execution error: {exc}", code="rclone_exec_error", status=500) from exc

    def discover_remotes(self) -> list[dict[str, Any]]:
        """Discover configured rclone remotes from both host config and console-managed config."""
        if not self.is_available():
            return []
        found: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        sources: list[tuple[str, list[str]]] = [("host", [])]
        if self.store.rclone_conf.is_file():
            sources.append(("console", ["--config", str(self.store.rclone_conf)]))

        for src, extra in sources:
            rc, out_b, _err = self._run([*extra, "listremotes", "--long"], timeout=10)
            if rc != 0:
                continue
            for line in out_b.decode("utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line or ":" not in line:
                    continue
                name_part, _, rest = line.partition(":")
                rname = name_part.strip()
                rtype = rest.strip().lower()
                if not rname or (src, rname) in seen:
                    continue
                seen.add((src, rname))
                found.append(
                    {
                        "remote_name": rname,
                        "rclone_type": rtype,
                        "provider": RCLONE_TYPE_TO_PROVIDER.get(rtype, "s3" if "s3" in rtype else "webdav"),
                        "config_source": src,
                    }
                )
        return found

    def create_console_remote(self, *, remote_name: str, rclone_type: str, params: dict[str, str]) -> dict[str, Any]:
        """Create a non-interactive rclone remote (e.g. S3/R2/B2 or WebDAV) in console-owned writable rclone.conf."""
        if not REMOTE_NAME_RE.match(remote_name):
            raise CloudError("Invalid remote name (alphanumeric, -, _ only)", code="invalid_name", status=400)
        args = ["--config", str(self.store.rclone_conf), "config", "create", remote_name, rclone_type, "--non-interactive"]
        for k, v in params.items():
            if v is None or str(v) == "":
                continue
            args.extend([f"{k}={v}"])
        rc, _out, err = self._run(args, timeout=20)
        if rc != 0:
            raise CloudError(f"Failed to configure rclone remote: {err}", code="rclone_config_error", status=400)
        try:
            os.chmod(self.store.rclone_conf, 0o600)
        except OSError:
            pass
        return {"remote_name": remote_name, "rclone_type": rclone_type, "config_source": "console"}

    def _remote_spec(self, account: dict[str, Any], rel_path: str = "") -> str:
        cfg = account.get("config") or {}
        rname = str(cfg.get("remote_name") or "").strip().rstrip(":")
        if not rname or not REMOTE_NAME_RE.match(rname):
            raise CloudError("Invalid or missing rclone remote name", code="invalid_remote", status=400)
        base_prefix = _clean_rel_path(str(cfg.get("root_path") or ""))
        rel = _clean_rel_path(rel_path)
        full = "/".join(p for p in (base_prefix, rel) if p)
        return f"{rname}:{full}"

    @staticmethod
    def _is_auth_error(err: str) -> bool:
        low = (err or "").lower()
        return any(
            k in low
            for k in (
                "401",
                "invalid authentication credentials",
                "invalid credentials",
                "token expired",
                "oauth",
                "unauthorized",
                "couldn't fetch token",
                "autherror",
            )
        )

    def status(self, account: dict[str, Any]) -> dict[str, Any]:
        cfg = account.get("config") or {}
        rname = str(cfg.get("remote_name") or "")
        spec = self._remote_spec(account)
        rc, out_b, err = self._run(["about", spec, "--json"], account=account, timeout=15)
        if rc == 0:
            quota = None
            try:
                q = json.loads(out_b.decode("utf-8", errors="replace") or "{}")
                if isinstance(q, dict) and any(k in q for k in ("used", "total", "free")):
                    quota = {
                        "used_bytes": int(q.get("used") or 0),
                        "total_bytes": int(q.get("total") or 0),
                        "free_bytes": int(q.get("free") or 0) if "free" in q else None,
                        "trash_bytes": int(q.get("trashed") or 0),
                    }
            except Exception:
                pass
            return {
                "connected": True,
                "state": "connected",
                "message": f"rclone remote '{rname}:' online",
                "quota": quota,
            }
        # Some remotes (like S3) don't support `about`; fall back to `lsd --max-depth 1`
        if not self._is_auth_error(err):
            rc2, _o2, err2 = self._run(["lsjson", spec, "--max-depth", "1"], account=account, timeout=15)
            if rc2 == 0:
                return {
                    "connected": True,
                    "state": "connected",
                    "message": f"rclone remote '{rname}:' online",
                    "quota": None,
                }
            err = err2 or err
        needs_auth = self._is_auth_error(err)
        hint = ""
        if needs_auth:
            hint = f" Run `rclone config reconnect {rname}:` in Terminal or switch to Google OAuth."
        return {
            "connected": False,
            "state": "needs_auth" if needs_auth else "error",
            "message": f"{(err or 'Unable to reach remote')[:220]}{hint}",
            "quota": None,
        }

    def list_files(
        self,
        account: dict[str, Any],
        *,
        path: str = "",
        query: str = "",
        page_token: str = "",
        limit: int = 150,
    ) -> dict[str, Any]:
        rel = _clean_rel_path(path)
        spec = self._remote_spec(account, rel)
        args = ["lsjson", spec]
        if query.strip():
            args.extend(["-R", "--max-depth", "4"])
        rc, out_b, err = self._run(args, account=account, timeout=30)
        if rc != 0:
            raise CloudError(
                f"rclone list failed: {err[:240]}",
                code="rclone_list_failed",
                status=401 if self._is_auth_error(err) else 502,
                needs_auth=self._is_auth_error(err),
            )
        raw_items = json.loads(out_b.decode("utf-8", errors="replace") or "[]")
        qlow = query.strip().lower()
        entries: list[dict[str, Any]] = []
        for item in raw_items:
            name = str(item.get("Name") or "")
            ipath = _clean_rel_path(f"{rel}/{item.get('Path') or name}" if rel else str(item.get("Path") or name))
            if qlow and qlow not in name.lower() and qlow not in ipath.lower():
                continue
            is_dir = bool(item.get("IsDir"))
            mt = str(item.get("MimeType") or ("" if is_dir else guess_mime(name)))
            entries.append(
                {
                    "id": str(item.get("ID") or ipath),
                    "name": name,
                    "path": ipath,
                    "is_dir": is_dir,
                    "mime_type": mt,
                    "size": int(item.get("Size") or 0) if not is_dir else 0,
                    "modified_time": str(item.get("ModTime") or ""),
                    "web_url": "",
                    "has_thumb": (not is_dir) and is_image_name(name, mt),
                    "thumb_url": "",
                    "is_media": (not is_dir) and is_media_name(name, mt),
                    "provider": str(account.get("provider") or "rclone"),
                    "account_id": str(account["id"]),
                }
            )
        entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
        parent = "/".join(rel.split("/")[:-1]) if "/" in rel else ("" if rel else None)
        return {
            "path": rel,
            "parent": parent,
            "entries": entries[:limit],
            "next_page_token": "",
        }

    def list_albums(self, account: dict[str, Any]) -> list[dict[str, Any]]:
        cfg = account.get("config") or {}
        photos_root = _clean_rel_path(str(cfg.get("photos_path") or ""))
        spec = self._remote_spec(account, photos_root)
        rc, out_b, _err = self._run(["lsjson", spec, "--dirs-only"], account=account, timeout=20)
        if rc != 0:
            return []
        raw = json.loads(out_b.decode("utf-8", errors="replace") or "[]")
        albums: list[dict[str, Any]] = []
        for d in raw[:40]:
            name = str(d.get("Name") or "")
            apath = _clean_rel_path(f"{photos_root}/{name}" if photos_root else name)
            albums.append(
                {
                    "id": apath,
                    "title": name,
                    "item_count": 0,
                    "cover_url": "",
                    "source": "rclone_folder",
                    "provider": str(account.get("provider") or "rclone"),
                }
            )
        return albums

    def list_photos(
        self,
        account: dict[str, Any],
        *,
        album_id: str = "",
        query: str = "",
        source: str = "auto",
        page_token: str = "",
        limit: int = 80,
    ) -> dict[str, Any]:
        cfg = account.get("config") or {}
        base = _clean_rel_path(album_id or str(cfg.get("photos_path") or ""))
        spec = self._remote_spec(account, base)
        rc, out_b, err = self._run(
            ["lsjson", spec, "-R", "--files-only", "--max-depth", "4"],
            account=account,
            timeout=35,
        )
        if rc != 0:
            raise CloudError(
                f"rclone photo scan failed: {err[:240]}",
                code="rclone_photos_failed",
                status=401 if self._is_auth_error(err) else 502,
                needs_auth=self._is_auth_error(err),
            )
        raw = json.loads(out_b.decode("utf-8", errors="replace") or "[]")
        qlow = query.strip().lower()
        photos: list[dict[str, Any]] = []
        for item in raw:
            name = str(item.get("Name") or "")
            mt = str(item.get("MimeType") or guess_mime(name))
            if not is_media_name(name, mt):
                continue
            rel = _clean_rel_path(f"{base}/{item.get('Path') or name}" if base else str(item.get("Path") or name))
            if qlow and qlow not in name.lower() and qlow not in rel.lower():
                continue
            photos.append(
                {
                    "id": str(item.get("ID") or rel),
                    "path": rel,
                    "filename": name,
                    "mime_type": mt,
                    "size": int(item.get("Size") or 0),
                    "is_video": is_video_name(name, mt),
                    "width": 0,
                    "height": 0,
                    "creation_time": str(item.get("ModTime") or ""),
                    "description": rel,
                    "thumb_url": "",
                    "media_url": "",
                    "web_url": "",
                    "source": "rclone_media",
                    "camera": "",
                    "provider": str(account.get("provider") or "rclone"),
                    "account_id": str(account["id"]),
                }
            )
        photos.sort(key=lambda p: p["creation_time"], reverse=True)
        return {
            "source": "rclone_media",
            "photos": photos[:limit],
            "next_page_token": "",
            "note": "",
        }

    def create_folder(self, account: dict[str, Any], *, parent_path: str, name: str) -> dict[str, Any]:
        clean = name.strip().strip("/")
        if not clean or "/" in clean or clean in (".", ".."):
            raise CloudError("Invalid folder name", code="invalid_name", status=400)
        rel = _clean_rel_path(f"{parent_path}/{clean}" if parent_path else clean)
        spec = self._remote_spec(account, rel)
        rc, _out, err = self._run(["mkdir", spec], account=account, timeout=20)
        if rc != 0:
            raise CloudError(f"rclone mkdir failed: {err[:240]}", code="mkdir_failed", status=502)
        return {"id": rel, "name": clean, "path": rel, "is_dir": True, "mime_type": "inode/directory"}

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
        rel = _clean_rel_path(f"{parent_path}/{clean}" if parent_path else clean)
        spec = self._remote_spec(account, rel)
        with tempfile.NamedTemporaryFile(prefix="agy_cloud_up_", delete=False) as tf:
            tf.write(data)
            tmp_path = tf.name
        try:
            rc, _out, err = self._run(["copyto", tmp_path, spec], account=account, timeout=120)
            if rc != 0:
                raise CloudError(f"rclone upload failed: {err[:240]}", code="upload_failed", status=502)
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        return {
            "id": rel,
            "name": clean,
            "path": rel,
            "is_dir": False,
            "mime_type": mime_type or guess_mime(clean),
            "size": len(data),
        }

    def download_file(
        self,
        account: dict[str, Any],
        *,
        file_id: str = "",
        path: str = "",
        media_url: str = "",
    ) -> tuple[bytes, str, str]:
        rel = _clean_rel_path(path or file_id)
        if not rel:
            raise CloudError("Missing remote path", code="missing_path", status=400)
        spec = self._remote_spec(account, rel)
        rc, out_b, err = self._run(["cat", spec], account=account, timeout=90, binary=True)
        if rc != 0:
            raise CloudError(f"rclone download failed: {err[:240]}", code="download_failed", status=502)
        name = os.path.basename(rel) or "file"
        return out_b, guess_mime(name), name

    def delete_file(self, account: dict[str, Any], *, file_id: str = "", path: str = "") -> dict[str, Any]:
        rel = _clean_rel_path(path or file_id)
        if not rel:
            raise CloudError("Missing remote path", code="missing_path", status=400)
        spec = self._remote_spec(account, rel)
        rc, _out, err = self._run(["deletefile", spec], account=account, timeout=30)
        if rc != 0:
            rc2, _o2, err2 = self._run(["rmdir", spec], account=account, timeout=30)
            if rc2 != 0:
                raise CloudError(f"rclone delete failed: {(err or err2)[:240]}", code="delete_failed", status=502)
        return {"ok": True, "path": rel}
