"""Local / NAS / Synced Cloud Vault provider — instant unified File & Photo library over any local mount."""

from __future__ import annotations

import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .base import CloudError, CloudProvider, guess_mime, is_image_name, is_media_name, is_video_name


def _iso_mtime(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


class LocalVaultProvider(CloudProvider):
    """Exposes a local or mounted cloud/NAS directory as a first-class Cloud File + Photo Library."""

    def _root(self, account: dict[str, Any]) -> Path:
        cfg = account.get("config") or {}
        raw = str(cfg.get("local_path") or "").strip()
        if not raw:
            raise CloudError("Missing local_path for Local Vault account", code="invalid_config", status=400)
        root = Path(raw).expanduser().resolve()
        if not root.exists() or not root.is_dir():
            raise CloudError(f"Directory does not exist: {root}", code="not_found", status=404)
        return root

    def _resolve_subpath(self, root: Path, rel: str) -> Path:
        clean = (rel or "").strip().lstrip("/")
        target = (root / clean).resolve() if clean else root
        if target != root and root not in target.parents:
            raise CloudError("Path traversal outside vault root blocked", code="forbidden_path", status=403)
        return target

    def status(self, account: dict[str, Any]) -> dict[str, Any]:
        try:
            root = self._root(account)
            du = shutil.disk_usage(root)
            return {
                "connected": True,
                "state": "connected",
                "message": f"Mounted vault at {root}",
                "quota": {
                    "used_bytes": int(du.used),
                    "total_bytes": int(du.total),
                    "free_bytes": int(du.free),
                    "trash_bytes": 0,
                },
            }
        except CloudError as exc:
            return {"connected": False, "state": "error", "message": exc.message, "quota": None}
        except Exception as exc:
            return {"connected": False, "state": "error", "message": str(exc), "quota": None}

    def list_files(
        self,
        account: dict[str, Any],
        *,
        path: str = "",
        query: str = "",
        page_token: str = "",
        limit: int = 200,
    ) -> dict[str, Any]:
        root = self._root(account)
        cur = self._resolve_subpath(root, path)
        if not cur.exists() or not cur.is_dir():
            raise CloudError(f"Folder not found: {path}", code="not_found", status=404)

        qlow = query.strip().lower()
        entries: list[dict[str, Any]] = []

        if qlow:
            count = 0
            for dirpath, dirnames, filenames in os.walk(cur):
                dp = Path(dirpath)
                depth = len(dp.relative_to(cur).parts)
                if depth > 4:
                    dirnames[:] = []
                    continue
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for name in dirnames + filenames:
                    if name.startswith(".") or qlow not in name.lower():
                        continue
                    item = dp / name
                    try:
                        st = item.stat()
                    except OSError:
                        continue
                    rel = str(item.relative_to(root)).replace("\\", "/")
                    is_dir = item.is_dir()
                    mt = "inode/directory" if is_dir else guess_mime(name)
                    entries.append(
                        {
                            "id": rel,
                            "name": name,
                            "path": rel,
                            "is_dir": is_dir,
                            "mime_type": mt,
                            "size": 0 if is_dir else int(st.st_size),
                            "modified_time": _iso_mtime(st.st_mtime),
                            "web_url": "",
                            "has_thumb": (not is_dir) and is_image_name(name, mt),
                            "thumb_url": "",
                            "is_media": (not is_dir) and is_media_name(name, mt),
                            "provider": "local_vault",
                            "account_id": str(account["id"]),
                        }
                    )
                    count += 1
                    if count >= limit:
                        break
                if count >= limit:
                    break
        else:
            for item in sorted(cur.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
                if item.name.startswith("."):
                    continue
                try:
                    st = item.stat()
                except OSError:
                    continue
                rel = str(item.relative_to(root)).replace("\\", "/")
                is_dir = item.is_dir()
                mt = "inode/directory" if is_dir else guess_mime(item.name)
                entries.append(
                    {
                        "id": rel,
                        "name": item.name,
                        "path": rel,
                        "is_dir": is_dir,
                        "mime_type": mt,
                        "size": 0 if is_dir else int(st.st_size),
                        "modified_time": _iso_mtime(st.st_mtime),
                        "web_url": "",
                        "has_thumb": (not is_dir) and is_image_name(item.name, mt),
                        "thumb_url": "",
                        "is_media": (not is_dir) and is_media_name(item.name, mt),
                        "provider": "local_vault",
                        "account_id": str(account["id"]),
                    }
                )
                if len(entries) >= limit:
                    break

        rel_cur = "" if cur == root else str(cur.relative_to(root)).replace("\\", "/")
        parent = None if not rel_cur else ("/".join(rel_cur.split("/")[:-1]) if "/" in rel_cur else "")
        return {"path": rel_cur, "parent": parent, "entries": entries, "next_page_token": ""}

    def list_albums(self, account: dict[str, Any]) -> list[dict[str, Any]]:
        root = self._root(account)
        albums: list[dict[str, Any]] = []
        for item in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if not item.is_dir() or item.name.startswith("."):
                continue
            media_count = 0
            try:
                for child in item.iterdir():
                    if child.is_file() and is_media_name(child.name):
                        media_count += 1
            except OSError:
                pass
            albums.append(
                {
                    "id": item.name,
                    "title": item.name,
                    "item_count": media_count,
                    "cover_url": "",
                    "source": "local_folder",
                    "provider": "local_vault",
                }
            )
            if len(albums) >= 40:
                break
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
        root = self._root(account)
        scan_root = self._resolve_subpath(root, album_id) if album_id else root
        if not scan_root.exists() or not scan_root.is_dir():
            raise CloudError(f"Album folder not found: {album_id}", code="not_found", status=404)
        qlow = query.strip().lower()
        photos: list[dict[str, Any]] = []
        for dirpath, dirnames, filenames in os.walk(scan_root):
            dp = Path(dirpath)
            if len(dp.relative_to(scan_root).parts) > 4:
                dirnames[:] = []
                continue
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for name in filenames:
                if name.startswith("."):
                    continue
                mt = guess_mime(name)
                if not is_media_name(name, mt):
                    continue
                item = dp / name
                rel = str(item.relative_to(root)).replace("\\", "/")
                if qlow and qlow not in name.lower() and qlow not in rel.lower():
                    continue
                try:
                    st = item.stat()
                except OSError:
                    continue
                photos.append(
                    {
                        "id": rel,
                        "path": rel,
                        "filename": name,
                        "mime_type": mt,
                        "size": int(st.st_size),
                        "is_video": is_video_name(name, mt),
                        "width": 0,
                        "height": 0,
                        "creation_time": _iso_mtime(st.st_mtime),
                        "description": rel,
                        "thumb_url": "",
                        "media_url": "",
                        "web_url": "",
                        "source": "local_media",
                        "camera": "",
                        "provider": "local_vault",
                        "account_id": str(account["id"]),
                    }
                )
        photos.sort(key=lambda p: p["creation_time"], reverse=True)
        return {"source": "local_media", "photos": photos[:limit], "next_page_token": "", "note": ""}

    def create_folder(self, account: dict[str, Any], *, parent_path: str, name: str) -> dict[str, Any]:
        clean = name.strip().strip("/")
        if not clean or "/" in clean or clean in (".", ".."):
            raise CloudError("Invalid folder name", code="invalid_name", status=400)
        root = self._root(account)
        parent = self._resolve_subpath(root, parent_path)
        target = self._resolve_subpath(root, str((parent / clean).relative_to(root)))
        target.mkdir(parents=True, exist_ok=True)
        rel = str(target.relative_to(root)).replace("\\", "/")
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
        root = self._root(account)
        parent = self._resolve_subpath(root, parent_path)
        parent.mkdir(parents=True, exist_ok=True)
        target = self._resolve_subpath(root, str((parent / clean).relative_to(root)))
        target.write_bytes(data)
        rel = str(target.relative_to(root)).replace("\\", "/")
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
        root = self._root(account)
        target = self._resolve_subpath(root, path or file_id)
        if not target.exists() or not target.is_file():
            raise CloudError(f"File not found: {path or file_id}", code="not_found", status=404)
        return target.read_bytes(), guess_mime(target.name), target.name

    def delete_file(self, account: dict[str, Any], *, file_id: str = "", path: str = "") -> dict[str, Any]:
        root = self._root(account)
        target = self._resolve_subpath(root, path or file_id)
        if target == root:
            raise CloudError("Cannot delete vault root", code="forbidden_path", status=403)
        if not target.exists():
            raise CloudError("File not found", code="not_found", status=404)
        if target.is_dir():
            target.rmdir()
        else:
            target.unlink()
        return {"ok": True, "path": path or file_id}
