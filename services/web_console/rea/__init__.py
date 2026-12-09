"""REA Multimodal Auto-Routing Chat Dispatcher package (in-process on :8110)."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
REA_DATA_DIR = Path(os.environ.get("REA_DATA_DIR", str(APP_DIR / "rea_data")))
STAGED_DIR = REA_DATA_DIR / "staged"
UPLOADS_DIR = REA_DATA_DIR / "uploads"
MEDIA_DIR = REA_DATA_DIR / "media"
FRAMES_DIR = REA_DATA_DIR / "frames"
CHANGES_PATH = REA_DATA_DIR / "CHANGES.md"
PREFS_PATH = REA_DATA_DIR / "prefs.yaml"
RATELIMIT_PATH = REA_DATA_DIR / "ratelimit.json"


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_dirs(base: Path | None = None) -> dict[str, Path]:
    root = base or REA_DATA_DIR
    dirs = {
        "root": root,
        "staged": root / "staged",
        "uploads": root / "uploads",
        "media": root / "media",
        "frames": root / "frames",
    }
    for p in dirs.values():
        p.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(p, 0o700)
        except OSError:
            pass
    return dirs
