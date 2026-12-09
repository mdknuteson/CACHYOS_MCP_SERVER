"""CloudManager: orchestrates multi-provider cloud accounts, File Library, Photo Library, and local sync."""

from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import Any

from .base import PROVIDER_BY_ID, PROVIDER_CATALOG, CloudError, CloudProvider, guess_mime
from .google_provider import GoogleCloudProvider, parse_google_client_json
from .icloud_provider import ICloudBridgeProvider
from .local_provider import LocalVaultProvider
from .rclone_provider import RcloneCloudProvider
from .store import CloudStore, redact_account

DEFAULT_PULL_DIR = Path("/mnt/nvme-fast/cloud-stack/cloud-sync")
MAX_CLOUD_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MiB


class CloudManager:
    """Unified multi-provider Cloud domain manager (Google first + rclone + local vault)."""

    def __init__(self, store: CloudStore | None = None, rclone_bin: str | None = None):
        self.store = store or CloudStore()
        self.google = GoogleCloudProvider(self.store)
        self.icloud = ICloudBridgeProvider()
        self.rclone = RcloneCloudProvider(self.store, rclone_bin=rclone_bin)
        self.local = LocalVaultProvider()
        self._bootstrap_discovered_remotes()

    def _bootstrap_discovered_remotes(self) -> None:
        """Auto-register existing host rclone remotes (like gdrive:) if no account references them yet."""
        try:
            self.discover_and_sync_rclone_remotes()
        except Exception:
            pass

    def discover_and_sync_rclone_remotes(self) -> list[dict[str, Any]]:
        remotes = self.rclone.discover_remotes()
        existing = self.store.list_accounts()
        known_keys = {
            (
                str((a.get("config") or {}).get("rclone_config_source") or "host"),
                str((a.get("config") or {}).get("remote_name") or ""),
            )
            for a in existing
            if a.get("auth_mode") == "rclone"
        }
        added: list[dict[str, Any]] = []
        for rem in remotes:
            key = (rem["config_source"], rem["remote_name"])
            if key in known_keys:
                continue
            prov_id = rem["provider"] if rem["provider"] in PROVIDER_BY_ID else "google"
            prov = PROVIDER_BY_ID[prov_id]
            acc = self.store.upsert_account(
                {
                    "id": f"rclone-{rem['config_source']}-{rem['remote_name']}",
                    "provider": prov_id,
                    "label": f"{prov.name.split(' ')[0]} ({rem['remote_name']}:)",
                    "auth_mode": "rclone",
                    "auto_discovered": True,
                    "config": {
                        "remote_name": rem["remote_name"],
                        "rclone_type": rem["rclone_type"],
                        "rclone_config_source": rem["config_source"],
                        "root_path": "",
                        "photos_path": "",
                    },
                }
            )
            added.append(redact_account(acc))
        return added

    def _adapter_for(self, account: dict[str, Any]) -> CloudProvider:
        prov = str(account.get("provider") or "")
        mode = str(account.get("auth_mode") or "")
        if mode == "local_path" or prov == "local_vault":
            return self.local
        if prov == "google" and mode == "oauth":
            return self.google
        if prov == "icloud" and mode in ("icloud_srp", ""):
            return self.icloud
        if mode in ("rclone", "s3_keys", "webdav_creds"):
            return self.rclone
        if prov == "google":
            return self.google
        if prov == "icloud":
            return self.icloud
        return self.rclone

    def list_providers(self) -> list[dict[str, Any]]:
        return [p.to_dict() for p in PROVIDER_CATALOG]

    def list_accounts(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for acc in self.store.list_accounts():
            red = redact_account(acc)
            spec = PROVIDER_BY_ID.get(str(acc.get("provider") or ""))
            if spec:
                red["provider_name"] = spec.name
                red["provider_icon"] = spec.icon
                red["capabilities"] = list(spec.capabilities)
            out.append(red)
        return out

    def overview(self) -> dict[str, Any]:
        return {
            "providers": self.list_providers(),
            "accounts": self.list_accounts(),
            "rclone_available": self.rclone.is_available(),
            "rclone_remotes": self.rclone.discover_remotes(),
            "default_pull_dir": str(DEFAULT_PULL_DIR),
        }

    def _require_account(self, account_id: str) -> dict[str, Any]:
        acc = self.store.get_account(account_id)
        if not acc:
            raise CloudError(f"Cloud account not found: {account_id}", code="account_not_found", status=404)
        return acc

    def create_account(self, payload: dict[str, Any]) -> dict[str, Any]:
        prov_id = str(payload.get("provider") or "google").strip().lower()
        if prov_id not in PROVIDER_BY_ID:
            raise CloudError(f"Unsupported cloud provider: {prov_id}", code="invalid_provider", status=400)
        spec = PROVIDER_BY_ID[prov_id]
        auth_mode = str(payload.get("auth_mode") or (spec.auth_modes[0] if spec.auth_modes else "rclone")).strip()
        label = str(payload.get("label") or "").strip() or spec.name
        cfg = dict(payload.get("config") or {})

        if prov_id == "google" and auth_mode == "oauth":
            raw_json = str(payload.get("client_json") or cfg.pop("client_json", "") or "").strip()
            if raw_json:
                cid, csec = parse_google_client_json(raw_json)
                cfg["client_id"] = cid
                if csec:
                    cfg["client_secret"] = csec
            elif payload.get("client_id"):
                cfg["client_id"] = str(payload.get("client_id")).strip()
                if payload.get("client_secret"):
                    cfg["client_secret"] = str(payload.get("client_secret")).strip()
            cfg.setdefault("readonly", bool(payload.get("readonly", False)))

        elif prov_id == "icloud" and auth_mode == "icloud_srp":
            apple_id = str(payload.get("apple_id") or cfg.get("apple_id") or "").strip()
            rail = str(payload.get("rail") or cfg.get("rail") or "auto").strip().lower()
            peer_url = str(payload.get("macos_peer_url") or cfg.get("macos_peer_url") or "").strip()
            readonly = bool(payload.get("readonly", cfg.get("readonly", False)))
            adp_enabled = bool(payload.get("adp_enabled", cfg.get("adp_enabled", False)))
            # Never persist plaintext Apple password in accounts.json
            cfg.pop("password", None)
            cfg["apple_id"] = apple_id
            cfg["rail"] = rail
            cfg["macos_peer_url"] = peer_url
            cfg["readonly"] = readonly
            cfg["adp_enabled"] = adp_enabled
            try:
                self.icloud.sync_config(cfg)
            except CloudError:
                pass

        elif auth_mode == "local_path" or prov_id == "local_vault":
            auth_mode = "local_path"
            lp = str(payload.get("local_path") or cfg.get("local_path") or "").strip()
            if not lp:
                raise CloudError("local_path is required for Local Vault", code="invalid_config", status=400)
            p = Path(lp).expanduser().resolve()
            if not p.exists() or not p.is_dir():
                raise CloudError(f"Directory not found: {p}", code="not_found", status=400)
            cfg["local_path"] = str(p)

        elif auth_mode == "s3_keys":
            remote_name = str(cfg.get("remote_name") or f"s3_{secrets.token_hex(3)}").strip()
            params = {
                "provider": str(cfg.get("s3_provider") or "Other"),
                "access_key_id": str(cfg.get("access_key_id") or "").strip(),
                "secret_access_key": str(cfg.get("secret_access_key") or "").strip(),
                "endpoint": str(cfg.get("endpoint") or "").strip(),
                "region": str(cfg.get("region") or "").strip(),
            }
            self.rclone.create_console_remote(remote_name=remote_name, rclone_type="s3", params=params)
            cfg = {
                "remote_name": remote_name,
                "rclone_type": "s3",
                "rclone_config_source": "console",
                "root_path": str(cfg.get("bucket") or cfg.get("root_path") or "").strip(),
                "photos_path": str(cfg.get("photos_path") or "").strip(),
            }
            auth_mode = "rclone"

        elif auth_mode == "webdav_creds":
            remote_name = str(cfg.get("remote_name") or f"webdav_{secrets.token_hex(3)}").strip()
            params = {
                "url": str(cfg.get("url") or "").strip(),
                "vendor": str(cfg.get("vendor") or "nextcloud").strip(),
                "user": str(cfg.get("user") or "").strip(),
                "pass": str(cfg.get("password") or cfg.get("pass") or "").strip(),
            }
            if not params["url"]:
                raise CloudError("WebDAV URL is required", code="invalid_config", status=400)
            self.rclone.create_console_remote(remote_name=remote_name, rclone_type="webdav", params=params)
            cfg = {
                "remote_name": remote_name,
                "rclone_type": "webdav",
                "rclone_config_source": "console",
                "root_path": str(cfg.get("root_path") or "").strip(),
                "photos_path": str(cfg.get("photos_path") or "").strip(),
            }
            auth_mode = "rclone"

        elif auth_mode == "rclone":
            rname = str(payload.get("remote_name") or cfg.get("remote_name") or "").strip().rstrip(":")
            if not rname:
                raise CloudError("rclone remote_name is required", code="invalid_config", status=400)
            cfg["remote_name"] = rname
            cfg.setdefault("rclone_type", spec.rclone_type or "drive")
            cfg.setdefault("rclone_config_source", "host")
            cfg.setdefault("root_path", str(payload.get("root_path") or cfg.get("root_path") or ""))
            cfg.setdefault("photos_path", str(payload.get("photos_path") or cfg.get("photos_path") or ""))

        acc = self.store.upsert_account(
            {
                "id": str(payload.get("id") or "").strip(),
                "provider": prov_id,
                "label": label,
                "auth_mode": auth_mode,
                "config": cfg,
            }
        )
        red = redact_account(acc)
        red["provider_name"] = spec.name
        red["provider_icon"] = spec.icon
        red["capabilities"] = list(spec.capabilities)
        return red

    def update_google_oauth_config(self, account_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        acc = self._require_account(account_id)
        if acc.get("provider") != "google":
            raise CloudError("OAuth config update is only valid for Google accounts", code="invalid_provider", status=400)
        patch: dict[str, Any] = {}
        raw_json = str(payload.get("client_json") or "").strip()
        if raw_json:
            cid, csec = parse_google_client_json(raw_json)
            patch["client_id"] = cid
            if csec:
                patch["client_secret"] = csec
        if payload.get("client_id"):
            patch["client_id"] = str(payload["client_id"]).strip()
        if payload.get("client_secret"):
            patch["client_secret"] = str(payload["client_secret"]).strip()
        if "readonly" in payload:
            patch["readonly"] = bool(payload["readonly"])
        updated = self.store.update_account_config(account_id, patch)
        if acc.get("auth_mode") != "oauth":
            updated = self.store.upsert_account({"id": account_id, "auth_mode": "oauth"})
        return redact_account(updated or acc)

    def start_google_oauth(self, account_id: str, *, redirect_uri: str, readonly: bool | None = None) -> dict[str, Any]:
        acc = self._require_account(account_id)
        if acc.get("provider") != "google":
            raise CloudError("Google OAuth is only for Google accounts", code="invalid_provider", status=400)
        ro = bool((acc.get("config") or {}).get("readonly", False)) if readonly is None else readonly
        return self.google.build_oauth_start(acc, redirect_uri=redirect_uri, readonly=ro)

    def complete_google_oauth_callback(self, *, state: str, code: str) -> dict[str, Any]:
        rec = self.store.consume_oauth_state(state)
        if not rec or rec.get("provider") != "google":
            raise CloudError("Invalid or expired OAuth state token", code="invalid_state", status=400)
        acc = self._require_account(str(rec["account_id"]))
        updated = self.google.exchange_oauth_code(
            acc,
            code=code,
            redirect_uri=str(rec["redirect_uri"]),
            code_verifier=str(rec.get("code_verifier") or ""),
        )
        return redact_account(updated)

    def manual_google_oauth_exchange(self, account_id: str, *, code: str, redirect_uri: str) -> dict[str, Any]:
        acc = self._require_account(account_id)
        updated = self.google.exchange_oauth_code(acc, code=code, redirect_uri=redirect_uri)
        return redact_account(updated)

    def start_icloud_auth(self, account_id: str, *, apple_id: str = "", password: str = "") -> dict[str, Any]:
        acc = self._require_account(account_id)
        if acc.get("provider") != "icloud":
            raise CloudError("iCloud auth is only for Apple iCloud accounts", code="invalid_provider", status=400)
        aid = (apple_id or str((acc.get("config") or {}).get("apple_id") or "")).strip()
        if aid:
            self.store.update_account_config(account_id, {"apple_id": aid})
        return self.icloud.start_auth(apple_id=aid, password=password)

    def verify_icloud_2fa(self, account_id: str, *, code: str, challenge_id: str = "") -> dict[str, Any]:
        acc = self._require_account(account_id)
        if acc.get("provider") != "icloud":
            raise CloudError("iCloud 2FA is only for Apple iCloud accounts", code="invalid_provider", status=400)
        return self.icloud.verify_2fa(code=code, challenge_id=challenge_id)

    def disconnect_icloud(self, account_id: str) -> dict[str, Any]:
        acc = self._require_account(account_id)
        if acc.get("provider") != "icloud":
            raise CloudError("iCloud disconnect is only for Apple iCloud accounts", code="invalid_provider", status=400)
        return self.icloud.disconnect()

    def delete_account(self, account_id: str) -> bool:
        return self.store.delete_account(account_id)

    def account_status(self, account_id: str) -> dict[str, Any]:
        acc = self._require_account(account_id)
        st = self._adapter_for(acc).status(acc)
        st["account_id"] = account_id
        st["provider"] = acc.get("provider")
        st["auth_mode"] = acc.get("auth_mode")
        return st

    def list_files(
        self,
        account_id: str,
        *,
        path: str = "",
        query: str = "",
        page_token: str = "",
        limit: int = 120,
    ) -> dict[str, Any]:
        acc = self._require_account(account_id)
        res = self._adapter_for(acc).list_files(acc, path=path, query=query, page_token=page_token, limit=limit)
        res["account_id"] = account_id
        res["provider"] = acc.get("provider")
        return res

    def list_photos(
        self,
        account_id: str,
        *,
        album_id: str = "",
        query: str = "",
        source: str = "auto",
        page_token: str = "",
        limit: int = 80,
    ) -> dict[str, Any]:
        acc = self._require_account(account_id)
        res = self._adapter_for(acc).list_photos(
            acc,
            album_id=album_id,
            query=query,
            source=source,
            page_token=page_token,
            limit=limit,
        )
        res["account_id"] = account_id
        res["provider"] = acc.get("provider")
        return res

    def list_albums(self, account_id: str) -> dict[str, Any]:
        acc = self._require_account(account_id)
        albums = self._adapter_for(acc).list_albums(acc)
        return {"account_id": account_id, "provider": acc.get("provider"), "albums": albums}

    def create_folder(self, account_id: str, *, parent_path: str, name: str) -> dict[str, Any]:
        acc = self._require_account(account_id)
        return self._adapter_for(acc).create_folder(acc, parent_path=parent_path, name=name)

    def upload_file(
        self,
        account_id: str,
        *,
        parent_path: str,
        filename: str,
        data: bytes,
        mime_type: str = "",
    ) -> dict[str, Any]:
        if len(data) > MAX_CLOUD_UPLOAD_BYTES:
            raise CloudError(f"File exceeds {MAX_CLOUD_UPLOAD_BYTES // (1024 * 1024)} MiB upload limit", code="too_large", status=413)
        acc = self._require_account(account_id)
        return self._adapter_for(acc).upload_file(
            acc,
            parent_path=parent_path,
            filename=filename,
            data=data,
            mime_type=mime_type,
        )

    def download_file(
        self,
        account_id: str,
        *,
        file_id: str = "",
        path: str = "",
        media_url: str = "",
    ) -> tuple[bytes, str, str]:
        acc = self._require_account(account_id)
        return self._adapter_for(acc).download_file(acc, file_id=file_id, path=path, media_url=media_url)

    def get_thumbnail(
        self,
        account_id: str,
        *,
        file_id: str = "",
        path: str = "",
        thumb_url: str = "",
        size: int = 360,
    ) -> tuple[bytes, str]:
        acc = self._require_account(account_id)
        return self._adapter_for(acc).get_thumbnail(
            acc,
            file_id=file_id,
            path=path,
            thumb_url=thumb_url,
            size=size,
        )

    def delete_file(self, account_id: str, *, file_id: str = "", path: str = "") -> dict[str, Any]:
        acc = self._require_account(account_id)
        return self._adapter_for(acc).delete_file(acc, file_id=file_id, path=path)

    def pull_to_local(
        self,
        account_id: str,
        *,
        file_id: str = "",
        path: str = "",
        media_url: str = "",
        filename: str = "",
        dest_dir: str = "",
    ) -> dict[str, Any]:
        data, mt, dl_name = self.download_file(account_id, file_id=file_id, path=path, media_url=media_url)
        out_name = os.path.basename((filename or dl_name or "download.bin").strip()) or "download.bin"
        target_dir = Path(dest_dir.strip()).expanduser().resolve() if dest_dir.strip() else DEFAULT_PULL_DIR
        target_dir.mkdir(parents=True, exist_ok=True)
        out_path = target_dir / out_name
        out_path.write_bytes(data)
        return {
            "ok": True,
            "local_path": str(out_path),
            "size": len(data),
            "mime_type": mt,
            "filename": out_name,
        }

    def push_from_local(
        self,
        account_id: str,
        *,
        local_path: str,
        parent_path: str = "",
    ) -> dict[str, Any]:
        src = Path(local_path.strip()).expanduser().resolve()
        if not src.exists() or not src.is_file():
            raise CloudError(f"Local file not found: {src}", code="not_found", status=404)
        st = src.stat()
        if st.st_size > MAX_CLOUD_UPLOAD_BYTES:
            raise CloudError("Local file exceeds upload limit", code="too_large", status=413)
        data = src.read_bytes()
        return self.upload_file(
            account_id,
            parent_path=parent_path,
            filename=src.name,
            data=data,
            mime_type=guess_mime(src.name),
        )


CLOUD_MANAGER = CloudManager()
