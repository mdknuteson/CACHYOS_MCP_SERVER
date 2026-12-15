"""AI_OS service package. Entry points live in aios/mcp/."""
from __future__ import annotations

import sys
from pathlib import Path

__version__ = "3.0.0"

_LEGACY = Path("/home/mknuteson/AI_OS")
if _LEGACY.is_dir() and str(_LEGACY) not in sys.path:
    sys.path.append(str(_LEGACY))


def assert_roots() -> None:
    """Fail loudly if a legacy module resolves outside the legacy root."""
    import os

    legacy = Path(os.environ.get("AIOS_LEGACY_ROOT", _LEGACY)).resolve()
    for mod in ("aios_memory", "aios_rag"):
        try:
            origin = Path(__import__(mod).__file__).resolve()
        except ImportError:
            continue
        if legacy not in origin.parents:
            raise RuntimeError(f"{mod} resolved outside {legacy}: {origin}")
