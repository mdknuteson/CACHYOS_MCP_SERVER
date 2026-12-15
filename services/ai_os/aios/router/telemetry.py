"""In-process per-route counters."""
from __future__ import annotations

import threading
from typing import Any

_LOCK = threading.Lock()
_STATS: dict[str, dict[str, float]] = {}


def record(route: str, ok: bool, seconds: float) -> None:
    with _LOCK:
        row = _STATS.setdefault(route, {"attempts": 0, "failures": 0, "seconds": 0.0})
        row["attempts"] += 1
        row["seconds"] += seconds
        if not ok:
            row["failures"] += 1


def snapshot() -> dict[str, Any]:
    with _LOCK:
        return {k: dict(v) for k, v in _STATS.items()}
