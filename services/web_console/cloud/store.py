"""Secure persistent store for Cloud domain accounts, OAuth states, and thumbnail cache."""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

DEFAULT_CLOUD_DIR = Path.home() / ".config" / "antigravity-web-console" / "cloud"
SENSITIVE_KEYS = {
    "client_secret",
    "access_token",
    "refresh_token",
    "secret_access_key",
    "password",
    "pass",
    "token",
    "api_key",
}


def mask_secret(val: Any) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "••••••••"
    return f"{s[:4]}…{s[-4:]}"


def redact_account(acc: dict[str, Any]) -> dict[str, Any]:
    """Return a JSON-safe public view of an account with zero secret values exposed."""
    out: dict[str, Any] = {}
    for k, v in acc.items():
        if k in SENSITIVE_KEYS:
            out[f"has_{k}"] = bool(v)
            continue
        if k == "config" and isinstance(v, dict):
            cfg: dict[str, Any] = {}
            for ck, cv in v.items():
                if ck in SENSITIVE_KEYS:
                    cfg[f"has_{ck}"] = bool(cv)
                    if ck == "client_secret" and cv:
                        cfg["client_secret_hint"] = mask_secret(cv)
                elif ck == "tokens" and isinstance(cv, dict):
                    cfg["has_tokens"] = bool(cv.get("access_token") or cv.get("refresh_token"))
                    cfg["has_refresh_token"] = bool(cv.get("refresh_token"))
                    cfg["token_expires_at"] = cv.get("expires_at")
                    cfg["granted_scopes"] = cv.get("scope", "")
                else:
                    cfg[ck] = cv
            out[k] = cfg
        else:
            out[k] = v
    return out


class CloudStore:
    """Thread-safe JSON store under ~/.config/antigravity-web-console/cloud (0700/0600)."""

    def __init__(self, base_dir: Path | None = None):
        self.base_dir = Path(base_dir) if base_dir is not None else DEFAULT_CLOUD_DIR
        self.accounts_file = self.base_dir / "accounts.json"
        self.rclone_conf = self.base_dir / "rclone.conf"
        self.cache_dir = self.base_dir / "cache"
        self._lock = threading.RLock()
        self._oauth_states: dict[str, dict[str, Any]] = {}
        self._ensure_dirs()

    def _ensure_dirs(self) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.base_dir, 0o700)
        except OSError:
            pass
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.cache_dir, 0o700)
        except OSError:
            pass

    def _read_raw(self) -> dict[str, Any]:
        if not self.accounts_file.is_file():
            return {"version": 1, "accounts": []}
        try:
            data = json.loads(self.accounts_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("accounts"), list):
                return data
        except Exception:
            pass
        return {"version": 1, "accounts": []}

    def _write_raw(self, data: dict[str, Any]) -> None:
        self._ensure_dirs()
        tmp = self.accounts_file.with_suffix(".json.tmp")
        payload = json.dumps(data, indent=2, sort_keys=False)
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, payload.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, self.accounts_file)
        try:
            os.chmod(self.accounts_file, 0o600)
        except OSError:
            pass

    def list_accounts(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._read_raw().get("accounts") or [])

    def get_account(self, account_id: str) -> dict[str, Any] | None:
        with self._lock:
            for acc in self._read_raw().get("accounts") or []:
                if acc.get("id") == account_id:
                    return dict(acc)
        return None

    def upsert_account(self, account: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            data = self._read_raw()
            accounts: list[dict[str, Any]] = list(data.get("accounts") or [])
            now = int(time.time())
            acc_id = str(account.get("id") or "").strip() or f"cld-{secrets.token_hex(4)}"
            account["id"] = acc_id
            account.setdefault("created_at", now)
            account["updated_at"] = now

            replaced = False
            for idx, existing in enumerate(accounts):
                if existing.get("id") == acc_id:
                    merged = dict(existing)
                    merged.update(account)
                    accounts[idx] = merged
                    account = merged
                    replaced = True
                    break
            if not replaced:
                accounts.append(account)
            data["accounts"] = accounts
            self._write_raw(data)
            return dict(account)

    def update_account_config(self, account_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock:
            data = self._read_raw()
            accounts: list[dict[str, Any]] = list(data.get("accounts") or [])
            for idx, acc in enumerate(accounts):
                if acc.get("id") == account_id:
                    cfg = dict(acc.get("config") or {})
                    cfg.update(patch)
                    acc["config"] = cfg
                    acc["updated_at"] = int(time.time())
                    accounts[idx] = acc
                    data["accounts"] = accounts
                    self._write_raw(data)
                    return dict(acc)
        return None

    def delete_account(self, account_id: str) -> bool:
        with self._lock:
            data = self._read_raw()
            accounts: list[dict[str, Any]] = list(data.get("accounts") or [])
            new_accounts = [a for a in accounts if a.get("id") != account_id]
            if len(new_accounts) == len(accounts):
                return False
            data["accounts"] = new_accounts
            self._write_raw(data)
            return True

    def create_oauth_state(
        self,
        *,
        account_id: str,
        provider: str,
        redirect_uri: str,
        code_verifier: str,
        ttl_sec: int = 900,
    ) -> str:
        state = secrets.token_urlsafe(24)
        now = time.time()
        with self._lock:
            # Prune expired states
            expired = [k for k, v in self._oauth_states.items() if v.get("exp", 0) < now]
            for k in expired:
                self._oauth_states.pop(k, None)
            self._oauth_states[state] = {
                "account_id": account_id,
                "provider": provider,
                "redirect_uri": redirect_uri,
                "code_verifier": code_verifier,
                "exp": now + ttl_sec,
            }
        return state

    def consume_oauth_state(self, state: str) -> dict[str, Any] | None:
        if not state:
            return None
        now = time.time()
        with self._lock:
            rec = self._oauth_states.pop(state, None)
        if not rec or rec.get("exp", 0) < now:
            return None
        return rec
