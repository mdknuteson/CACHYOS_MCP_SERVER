#!/usr/bin/env python3
"""
aios_doctor.py - Unified OS Health Auditor & Bounded Self-Healer for AI_OS.

Checks:
  1. Root-level hardware & kernel health via 'sudo -n /usr/local/bin/aios-ctl doctor'
     (Btrfs device error stats, NVMe/SAS SMART health, kernel errors, Snapper, UFW, scx)
  2. Core user-level AI_OS & desktop services:
     rclone-gdrive.service, app-org.kde.krdpserver.service, aios-router.service,
     aios-telemetry.timer, aios-digest.timer
  3. Mount integrity (/mnt/nvme-fast, /mnt/sas3008, ~/GoogleDrive) & local AI router health

With --heal, safely restarts any stopped/failed allowlisted user service or managed
daemon (ollama/avahi-daemon/scx_loader via aios-ctl) and logs every recovery action
into aios_memory.db.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import aios_memory  # noqa: E402

USER_SERVICES = [
    "rclone-gdrive.service",
    "app-org.kde.krdpserver.service",
    "aios-router.service",
    "aios-telemetry.timer",
    "aios-digest.timer",
]

MANAGED_SYS_SERVICES = [
    "ollama.service",
    "avahi-daemon.service",
    "scx_loader.service",
    "docker.socket",
    "virtqemud.socket",
]

REQUIRED_MOUNTS = [
    "/",
    "/mnt/nvme-fast",
    "/mnt/sas3008",
    "/home/mknuteson/GoogleDrive",
]


def run_cmd(cmd: list[str], timeout: int = 15) -> tuple[int, str, str]:
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout, errors="replace")
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except Exception as e:
        return 1, "", str(e)


def check_user_services(heal: bool) -> list[str]:
    issues: list[str] = []
    print("=== USER SERVICES ===")
    for u in USER_SERVICES:
        rc, out, _ = run_cmd(["systemctl", "--user", "is-active", u])
        state = out or "unknown"
        ok = rc == 0 and state == "active"
        print(f"  {u:34s} {state}")
        if not ok:
            issues.append(f"user:{u}={state}")
            if heal:
                r2, _, err2 = run_cmd(["systemctl", "--user", "restart", u])
                healed = "HEALED" if r2 == 0 else f"HEAL_FAILED({err2[:80]})"
                print(f"    -> {healed}")
                log_heal(f"Restarted user unit {u}", f"Was {state}; outcome={healed}")
    return issues


def check_sys_services(heal: bool) -> list[str]:
    issues: list[str] = []
    print("\n=== MANAGED SYSTEM DAEMONS ===")
    for u in MANAGED_SYS_SERVICES:
        rc, out, _ = run_cmd(["systemctl", "is-active", u])
        state = out or "unknown"
        ok = rc == 0 and state == "active"
        print(f"  {u:34s} {state}")
        if not ok:
            issues.append(f"sys:{u}={state}")
            if heal:
                r2, _, err2 = run_cmd(["sudo", "-n", "/usr/local/bin/aios-ctl", "daemon", "restart", u])
                healed = "HEALED" if r2 == 0 else f"HEAL_FAILED({err2[:80]})"
                print(f"    -> {healed}")
                log_heal(f"Restarted managed system unit {u} via aios-ctl", f"Was {state}; outcome={healed}")
    return issues


def check_mounts_and_router() -> list[str]:
    issues: list[str] = []
    print("\n=== MOUNTS & LOCAL AI GATEWAY ===")
    for mp in REQUIRED_MOUNTS:
        rc, out, _ = run_cmd(["findmnt", "-n", "-o", "FSTYPE,SOURCE", mp])
        if rc == 0 and out:
            print(f"  {mp:34s} OK ({out})")
        else:
            print(f"  {mp:34s} MISSING")
            issues.append(f"mount_missing:{mp}")

    try:
        with urllib.request.urlopen("http://127.0.0.1:8099/health", timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            ready = [p["name"] for p in data.get("providers", []) if p.get("status") in ("ready", "key_ready")]
            print(f"  {'aios-router (127.0.0.1:8099)':34s} OK (ready={ready})")
    except Exception as e:
        print(f"  {'aios-router (127.0.0.1:8099)':34s} UNREACHABLE ({e})")
        issues.append("router_unreachable")
    return issues


def check_root_doctor() -> None:
    print("\n=== ROOT PIPELINE AUDIT (aios-ctl doctor) ===")
    rc, out, err = run_cmd(["sudo", "-n", "/usr/local/bin/aios-ctl", "doctor"], timeout=25)
    if rc == 0:
        print(out)
    else:
        print(f"  (aios-ctl doctor unavailable yet — apply upgrade_os_pipeline.sh: {err or out})")


def log_heal(summary: str, verification: str) -> None:
    try:
        conn = aios_memory.connect_rw()
        with conn:
            aios_memory.add_change(conn, "self_heal", summary, [], verification, "Bounded service restart")
            aios_memory.rebuild_fts(conn)
        conn.close()
    except Exception:
        pass


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS health auditor & bounded self-healer")
    p.add_argument("--heal", action="store_true", help="Auto-restart failed allowlisted units")
    args = p.parse_args()

    issues = []
    issues.extend(check_user_services(args.heal))
    issues.extend(check_sys_services(args.heal))
    issues.extend(check_mounts_and_router())
    check_root_doctor()

    print(f"\nSummary: {'ALL NOMINAL' if not issues else f'{len(issues)} issue(s): ' + ', '.join(issues)}")
    return 0 if not issues else 1


if __name__ == "__main__":
    sys.exit(main())
