#!/usr/bin/env python3
"""
aios_keys.py (aios-keys) - Sealed Interactive API Key Console for AI_OS.

Stores API keys strictly inside ~/.config/aios/secrets.env (dir 0700, file 0600):
  - Hidden terminal input via getpass (never echoes, never hits shell history)
  - Strictly outside /home/mknuteson/AI_OS Git repo, SQLite DBs, and RAID10 backups
  - Automatically reloads aios-router.service after saving
  - Can live-probe provider /models endpoints (Venice, Grok, etc.) without printing keys

Usage:
  aios-keys            Launch interactive key entry console
  aios-keys --status   Show masked status of configured keys (safe non-interactive check)
  aios-keys --probe    Test live /models auth against configured cloud APIs
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import stat
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

SECRETS_DIR = Path.home() / ".config" / "aios"
SECRETS_FILE = SECRETS_DIR / "secrets.env"
ROUTER_CFG = Path("/home/mknuteson/AI_OS/router_config.json")

KEY_SPECS = [
    ("1", "VENICE_API_KEY", "Venice AI (https://api.venice.ai/api/v1)", "https://api.venice.ai/api/v1/models"),
    ("2", "XAI_API_KEY", "xAI Grok (https://api.x.ai/v1)", "https://api.x.ai/v1/models"),
    ("3", "GEMINI_API_KEY", "Google Gemini API", "https://generativelanguage.googleapis.com/v1beta/models"),
    ("4", "OPENROUTER_API_KEY", "OpenRouter", "https://openrouter.ai/api/v1/models"),
    ("5", "OPENAI_API_KEY", "OpenAI", "https://api.openai.com/v1/models"),
    ("6", "ANTHROPIC_API_KEY", "Anthropic", ""),
]


def has_control_chars(val: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in val)


def mask_val(val: str) -> str:
    if not val:
        return "(not set)"
    if len(val) <= 8:
        return "••••••••"
    return f"{val[:4]}••••••{val[-4:]} ({len(val)} chars)"


def read_env_file() -> dict[str, str]:
    data: dict[str, str] = {}
    if not SECRETS_FILE.is_file():
        return data
    for line in SECRETS_FILE.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        data[k.strip()] = v.strip().strip('"').strip("'")
    return data


def write_env_file(data: dict[str, str]) -> None:
    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(SECRETS_DIR, 0o700)
    tmp = SECRETS_FILE.with_suffix(".env.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("# AI_OS Sealed API Keys (mode 0600 — outside Git, DBs, and backups)\n")
        for _, key, _, _ in KEY_SPECS:
            val = data.get(key, "").strip()
            if val:
                safe = val.replace("\\", "\\\\").replace('"', '\\"')
                f.write(f'{key}="{safe}"\n')
        # Preserve any extra custom keys the user may have added manually
        known = {k for _, k, _, _ in KEY_SPECS}
        for k, val in sorted(data.items()):
            if k not in known and val.strip():
                safe = val.strip().replace("\\", "\\\\").replace('"', '\\"')
                f.write(f'{k}="{safe}"\n')
    os.chmod(tmp, 0o600)
    os.replace(tmp, SECRETS_FILE)
    os.chmod(SECRETS_FILE, 0o600)


def restart_router() -> None:
    p = subprocess.run(["systemctl", "--user", "restart", "aios-router.service"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if p.returncode == 0:
        print("  -> Restarted aios-router.service (new keys active on 127.0.0.1:8099)")
    else:
        print(f"  -> Warning: could not restart aios-router.service: {p.stderr.strip()}")


def show_status(data: dict[str, str]) -> None:
    mode_str = oct(stat.S_IMODE(SECRETS_FILE.stat().st_mode)) if SECRETS_FILE.exists() else "not created yet"
    print(f"\n=== AI_OS SEALED KEY VAULT ({SECRETS_FILE} | mode={mode_str}) ===")
    for num, key, label, _ in KEY_SPECS:
        val = data.get(key, "")
        badge = "\033[1;32mSET\033[0m" if val else "\033[0;33m---\033[0m"
        print(f"  [{num}] {badge}  {key:20s} {mask_val(val):26s} | {label}")


def probe_keys(data: dict[str, str]) -> None:
    print("\n=== LIVE API KEY PROBE (no keys printed) ===")
    for _, key, label, url in KEY_SPECS:
        val = data.get(key, "").strip()
        if not val:
            continue
        if has_control_chars(val):
            print(f"  {key:20s} \033[1;31mINVALID CHAR\033[0m (contains control character — likely Ctrl+V; re-paste with Ctrl+Shift+V or clear with [c])")
            continue
        if not url:
            print(f"  {key:20s} SET (ready; no /models probe configured)")
            continue
        headers = {"User-Agent": "AI_OS-KeyProbe/1.0"}
        if key == "GEMINI_API_KEY":
            headers["x-goog-api-key"] = val
        else:
            headers["Authorization"] = f"Bearer {val}"
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = json.loads(resp.read().decode("utf-8", errors="replace"))
                if key == "GEMINI_API_KEY":
                    models = [m.get("name", "").replace("models/", "") for m in body.get("models", []) if isinstance(m, dict)]
                else:
                    models = [m.get("id", "") for m in body.get("data", []) if isinstance(m, dict)]
                print(f"  {key:20s} \033[1;32mAUTH OK\033[0m ({len(models)} models; sample: {models[:6]})")
        except urllib.error.HTTPError as e:
            print(f"  {key:20s} \033[1;31mHTTP {e.code}\033[0m ({e.reason})")
        except Exception as e:
            print(f"  {key:20s} \033[1;31mERROR\033[0m ({e})")


def interactive_console() -> int:
    data = read_env_file()
    by_num = {num: (key, label) for num, key, label, _ in KEY_SPECS}
    dirty = False

    while True:
        show_status(data)
        print("\nActions: [1-6] Set/Update key (hidden input) | [c] Clear a key | [p] Probe live auth | [q] Save & Quit")
        try:
            choice = input("aios-keys> ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if choice in by_num:
            key, label = by_num[choice]
            print(f"\nEnter {key} for {label} (input is hidden; use Ctrl+Shift+V to paste; Enter blank to cancel):")
            val = getpass.getpass("  Key: ").strip()
            if val:
                if has_control_chars(val):
                    print("  \033[1;31mRejected:\033[0m Control character detected (e.g. Ctrl+V). Use Ctrl+Shift+V or right-click -> Paste.")
                else:
                    data[key] = val
                    write_env_file(data)
                    dirty = True
                    print(f"  Saved {key} -> {mask_val(val)} (mode 0600)")
            else:
                print("  Cancelled (unchanged).")
        elif choice == "c":
            num = input("  Number [1-6] to clear: ").strip()
            if num in by_num:
                key, _ = by_num[num]
                data.pop(key, None)
                write_env_file(data)
                dirty = True
                print(f"  Cleared {key}.")
        elif choice == "p":
            probe_keys(data)
        elif choice in ("q", "quit", "exit"):
            break
        else:
            print("  Invalid selection.")

    if dirty:
        restart_router()
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS Sealed API Key Console")
    p.add_argument("--status", action="store_true", help="Print masked status only")
    p.add_argument("--probe", action="store_true", help="Probe live /models auth for set keys")
    args = p.parse_args()
    data = read_env_file()
    if args.status:
        show_status(data)
        return 0
    if args.probe:
        probe_keys(data)
        return 0
    return interactive_console()


if __name__ == "__main__":
    sys.exit(main())
