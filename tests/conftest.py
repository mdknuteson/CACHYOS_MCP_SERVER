import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "ai_os"))

SNAP = Path(__file__).parent / "snapshots" / "tools.json"


def pytest_configure(config):
    SNAP.parent.mkdir(exist_ok=True)
    if not SNAP.exists():
        SNAP.write_text(json.dumps({}, indent=2), encoding="utf-8")
