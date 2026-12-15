"""Every path, env var, and limit. Nothing else declares constants."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[3]
SERVICE_DIR = Path(__file__).resolve().parents[1]
LEGACY_ROOT = Path(os.environ.get("AIOS_LEGACY_ROOT", "/home/mknuteson/AI_OS"))
DATA = Path(os.environ.get("AIOS_DATA", "/srv/aicockpit/data"))
SCRATCH = Path(os.environ.get("AIOS_SCRATCH", "/mnt/nvme-fast/scratch"))

_DEFAULT_SECRETS = (
    Path("/etc/aios/secrets.env")
    if Path("/etc/aios/secrets.env").is_file()
    else Path.home() / ".config" / "aios" / "secrets.env"
)
SECRETS_FILE = Path(os.environ.get("AIOS_SECRETS", str(_DEFAULT_SECRETS)))
MCP_TOKEN_ENV = "AIOS_MCP_TOKEN"
MCP_ORIGINS_ENV = "AIOS_MCP_ORIGINS"

ROUTER_API = os.environ.get("AIOS_ROUTER_URL", "http://127.0.0.1:8099").rstrip("/")
ROUTER_CONFIG = Path(os.environ.get("AIOS_ROUTER_CONFIG", SERVICE_DIR / "router_config.json"))
BRIDGE_API = "http://127.0.0.1:8105"
BROWSER_API = "http://127.0.0.1:8108"
COCKPIT_API = "http://127.0.0.1:8100"
OPS_AGENT_API = os.environ.get("AIOS_OPS_AGENT_URL", "http://127.0.0.1:8119").rstrip("/")
BULLETIN_API = os.environ.get("AGY_CONSOLE_BASE", "http://127.0.0.1:8110").rstrip("/")

# DB moved from /home/mknuteson/AI_OS/aios_memory.db during the /srv split.
MEMORY_DB = DATA / "db" / "aios_memory.db"
WATCHDOG_STATE = SCRATCH / "watchdog_state.json"
LATEST_BRIEFING = SCRATCH / "latest_briefing.json"
CALIBRATION_FILE = SCRATCH / "mesh_calibration.json"
BRIDGE_TOKEN_FILE = SCRATCH / ".aios_bridge_token"
BULLETIN_TOKEN_FILE = Path.home() / ".config" / "antigravity-web-console" / "token"

MAX_BODY_BYTES = 8_000_000
MAX_CONCURRENCY = 32
HANDLER_TIMEOUT = 30.0
SESSION_TTL = 3600.0
MAX_SESSIONS = 256
SUPPORTED_VERSIONS = ("2025-03-26", "2024-11-05")
DEFAULT_VERSION = "2025-03-26"


def read_json(path: Path, default: Any = None) -> Any:
    """Best-effort read. Absent or malformed -> default."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
