#!/usr/bin/env python3
"""
collect_root_supplement.py - Strictly read-only root supplement for AI_OS.
Run by the human-in-the-middle via:
    sudo python3 /home/mknuteson/AI_OS/collect_root_supplement.py

Collects high-value, non-secret root-only system makeup (bootloader/limine,
SMBIOS/RAM DIMM tables, Btrfs subvolumes & Snapper snapshots, UFW firewall,
UEFI boot order, SMART drive health) and merges it into os_knowledge.db
without reading private keys, passwords, or credential stores.
"""

from __future__ import annotations

import datetime
import json
import os
import pwd
import sqlite3
import subprocess
import sys
from pathlib import Path

DB_PATH = Path("/home/mknuteson/AI_OS/os_knowledge.db")
OWNER_USER = "mknuteson"


def run_cmd(cmd: list[str], timeout: int = 20) -> tuple[int, str, str]:
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout, errors="replace")
        return p.returncode, p.stdout, p.stderr
    except FileNotFoundError:
        return 127, "", f"not found: {cmd[0]}"
    except Exception as e:
        return 1, "", str(e)


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def main() -> int:
    if os.geteuid() != 0:
        print("Please run with sudo: sudo python3 /home/mknuteson/AI_OS/collect_root_supplement.py", file=sys.stderr)
        return 1
    if not DB_PATH.exists():
        print(f"Base DB not found at {DB_PATH}. Run collect_os_knowledge.py first.", file=sys.stderr)
        return 1

    now = utc_now()
    facts: list[tuple[str, str, str, str | None, str]] = []
    configs: list[tuple[str, str, str]] = []

    # 1. /boot & Limine
    boot_p = Path("/boot")
    if boot_p.is_dir():
        boot_entries = sorted(str(p.relative_to(boot_p)) for p in boot_p.rglob("*") if len(p.relative_to(boot_p).parts) <= 3)
        facts.append(("boot_root", "boot_tree", f"{len(boot_entries)} entries", json.dumps(boot_entries[:200]), "/boot"))
        for cand in [boot_p / "limine.conf", boot_p / "EFI" / "limine" / "limine.conf"]:
            if cand.is_file():
                txt = cand.read_text(errors="replace")[:131072]
                configs.append(("boot", str(cand), txt))
                facts.append(("boot_root", "limine_conf_path", str(cand), None, str(cand)))

    # 2. UEFI boot order
    rc, out, _ = run_cmd(["efibootmgr", "-v"])
    if rc == 0 and out.strip():
        facts.append(("boot_root", "efibootmgr", out.strip().splitlines()[0], json.dumps({"raw": out.strip()}), "efibootmgr -v"))

    # 3. SMBIOS / RAM DIMMs via dmidecode
    for dtype in ["system", "bios", "baseboard", "memory"]:
        rc, out, _ = run_cmd(["dmidecode", "-t", dtype])
        if rc == 0 and out.strip():
            # Strip serial/UUID lines if desired? No, serial isn't a secret, keep technical specs clean
            summary = f"{len(out.splitlines())} lines"
            if dtype == "memory":
                dimms = [l.strip() for l in out.splitlines() if l.strip().startswith(("Size:", "Speed:", "Type:", "Locator:", "Manufacturer:", "Configured Memory Speed:"))]
                summary = f"{sum(1 for x in dimms if x.startswith('Size:') and 'No Module' not in x)} populated DIMMs"
                facts.append(("hardware_root", "dmidecode_memory", summary, json.dumps({"summary_lines": dimms, "raw": out[:65536]}), "dmidecode -t memory"))
            else:
                facts.append(("hardware_root", f"dmidecode_{dtype}", summary, json.dumps({"raw": out[:32768]}), f"dmidecode -t {dtype}"))

    # 4. Btrfs subvolumes & Snapper
    for mp in ["/", "/mnt/sas3008"]:
        rc, out, _ = run_cmd(["btrfs", "subvolume", "list", mp])
        if rc == 0:
            lines = [l for l in out.splitlines() if l.strip()]
            facts.append(("storage_root", f"btrfs_subvols_{mp.strip('/') or 'root'}", f"{len(lines)} subvolumes", json.dumps(lines[:200]), f"btrfs subvolume list {mp}"))

    rc, out, _ = run_cmd(["snapper", "list-configs"])
    if rc == 0 and out.strip():
        facts.append(("storage_root", "snapper_configs", f"{max(0, len(out.splitlines())-2)} config(s)", json.dumps({"raw": out.strip()}), "snapper list-configs"))
    rc, out, _ = run_cmd(["snapper", "list"])
    if rc == 0 and out.strip():
        lines = out.strip().splitlines()
        facts.append(("storage_root", "snapper_snapshots", f"{max(0, len(lines)-2)} snapshot(s)", json.dumps({"raw": out.strip()[:32768]}), "snapper list"))
    snap_dir = Path("/etc/snapper/configs")
    if snap_dir.is_dir():
        for p in sorted(snap_dir.iterdir()):
            if p.is_file():
                configs.append(("storage", str(p), p.read_text(errors="replace")[:32768]))

    # 5. Firewall (UFW)
    rc, out, _ = run_cmd(["ufw", "status", "verbose"])
    if rc == 0 and out.strip():
        first = out.strip().splitlines()[0]
        facts.append(("security_root", "ufw_status", first, json.dumps({"raw": out.strip()}), "ufw status verbose"))

    # 6. SMART disk health (NVMe + SAS)
    rc, out, _ = run_cmd(["smartctl", "--scan"])
    if rc == 0 and out.strip():
        devs = [l.split()[0] for l in out.splitlines() if l.strip() and not l.startswith("#")]
        smart_summary = {}
        for d in devs:
            rc2, out2, _ = run_cmd(["smartctl", "-H", "-i", d], timeout=10)
            smart_summary[d] = out2.strip()[:4096]
        facts.append(("storage_root", "smart_health", f"{len(devs)} device(s) scanned", json.dumps(smart_summary), "smartctl -H -i"))

    # 7. Polkit & sudoers filenames only (no secret content)
    for d in ["/etc/polkit-1/rules.d", "/etc/sudoers.d"]:
        dp = Path(d)
        if dp.is_dir():
            names = sorted(p.name for p in dp.iterdir())
            facts.append(("security_root", f"dir_{dp.name}", ", ".join(names) or "(empty)", json.dumps(names), d))

    # Merge into DB
    conn = sqlite3.connect(str(DB_PATH))
    with conn:
        for cat, k, v, vj, src in facts:
            conn.execute(
                "INSERT OR REPLACE INTO kv_facts(category, key, value, value_json, source, updated_at) VALUES (?,?,?,?,?,?)",
                (cat, k, v, vj, src, now),
            )
            conn.execute("DELETE FROM fts_index WHERE entity_type='fact' AND entity_id=?", (f"{cat}.{k}",))
            conn.execute(
                "INSERT INTO fts_index(entity_type, entity_id, title, body) VALUES (?,?,?,?)",
                ("fact", f"{cat}.{k}", f"{cat}: {k}", f"{v} {(vj or '')[:800]}"),
            )
        for cat, path_str, content in configs:
            conn.execute(
                "INSERT OR REPLACE INTO config_files(path, category, size_bytes, mtime, sha256, content, truncated, redacted_reason) VALUES (?,?,?,?,?,?,0,NULL)",
                (path_str, cat, len(content), now, "", content),
            )
            conn.execute("DELETE FROM fts_index WHERE entity_type='config' AND entity_id=?", (path_str,))
            conn.execute(
                "INSERT INTO fts_index(entity_type, entity_id, title, body) VALUES (?,?,?,?)",
                ("config", path_str, f"[{cat}] {path_str}", content[:2000]),
            )
        # Clear satisfied access gaps
        conn.execute("DELETE FROM access_gaps WHERE target IN ('/boot','dmidecode','ufw status','btrfs subvolumes & snapshots','SMART disk health')")

    conn.execute("ANALYZE")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()

    # Restore user ownership on DB and WAL/SHM files
    pw = pwd.getpwnam(OWNER_USER)
    for p in [DB_PATH, Path(str(DB_PATH) + "-wal"), Path(str(DB_PATH) + "-shm")]:
        if p.exists():
            os.chown(p, pw.pw_uid, pw.pw_gid)

    print(f"Root supplement merged: {len(facts)} facts, {len(configs)} config files into {DB_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
