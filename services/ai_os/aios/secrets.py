"""One accessor for the secrets file. TTL plus mtime invalidation."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from aios import config

_LOCK = threading.Lock()
_CACHE: dict[str, str] = {}
_STAMP: tuple[float, int] | None = None
_TTL = 60.0


def _stamp(path: Path) -> tuple[float, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (time.monotonic(), st.st_mtime_ns)


def _load() -> dict[str, str]:
    global _CACHE, _STAMP
    with _LOCK:
        now = _stamp(config.SECRETS_FILE)
        if _STAMP and now and _STAMP[1] == now[1] and now[0] - _STAMP[0] < _TTL:
            return _CACHE
        data: dict[str, str] = {}
        try:
            for line in config.SECRETS_FILE.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if s and not s.startswith("#") and "=" in s:
                    k, v = s.split("=", 1)
                    data[k.strip()] = v.strip().strip("'\"")
        except OSError:
            pass
        _CACHE, _STAMP = data, now
        return data


def get(key: str, default: str = "") -> str:
    return os.environ.get(key, "").strip() or _load().get(key, "").strip() or default


def token_from_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
