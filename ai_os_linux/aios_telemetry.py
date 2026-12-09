#!/usr/bin/env python3
"""
aios_telemetry.py - Continuous real-world physical vitals & anomaly monitor for AI_OS.
Writes rolling 30-day time-series samples to /mnt/nvme-fast/scratch/telemetry.db
(keeping high-frequency mutable writes off the OS NVMe and immutable SAS3008 archive).

Usage:
  aios_telemetry.py sample    Record one live telemetry snapshot & evaluate anomalies
  aios_telemetry.py pulse     Display live vitals, 1h rolling summary, and recent anomalies
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

TELEMETRY_DB = Path("/mnt/nvme-fast/scratch/telemetry.db")
RETENTION_DAYS = 30

SCHEMA = """
PRAGMA journal_mode = DELETE;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS samples (
    ts TEXT PRIMARY KEY,
    load1 REAL,
    load5 REAL,
    load15 REAL,
    cpu_pkg0_c REAL,
    cpu_pkg1_c REAL,
    sas3008_c REAL,
    nvme_os_c REAL,
    nvme_fast_c REAL,
    gpu_c REAL,
    gpu_vram_used_mb REAL,
    gpu_util_pct REAL,
    gpu_power_w REAL,
    mem_used_gb REAL,
    mem_avail_gb REAL,
    swap_used_mb REAL,
    root_use_pct REAL,
    nvme_fast_use_pct REAL,
    sas3008_use_pct REAL,
    net_rx_bytes INTEGER,
    net_tx_bytes INTEGER,
    sched_ext_ops TEXT,
    failed_sys_units INTEGER,
    failed_usr_units INTEGER
);

CREATE TABLE IF NOT EXISTS anomalies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    severity TEXT NOT NULL,
    metric TEXT NOT NULL,
    value TEXT NOT NULL,
    message TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_anom_ts ON anomalies(ts);
"""


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def run_cmd(cmd: list[str], timeout: int = 5) -> str:
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=timeout)
        return p.stdout if p.returncode == 0 else ""
    except Exception:
        return ""


def read_sensors() -> dict[str, float | None]:
    out = run_cmd(["sensors", "-j"])
    res: dict[str, float | None] = {
        "cpu_pkg0_c": None,
        "cpu_pkg1_c": None,
        "sas3008_c": None,
        "nvme_os_c": None,
        "nvme_fast_c": None,
    }
    if not out:
        return res
    try:
        data = json.loads(out)
    except Exception:
        return res

    for chip, body in data.items():
        if not isinstance(body, dict):
            continue
        if chip.startswith("coretemp-isa-0000"):
            for k, v in body.items():
                if k.startswith("Package id") and isinstance(v, dict):
                    res["cpu_pkg0_c"] = next((float(val) for sk, val in v.items() if sk.endswith("_input")), None)
        elif chip.startswith("coretemp-isa-0001"):
            for k, v in body.items():
                if k.startswith("Package id") and isinstance(v, dict):
                    res["cpu_pkg1_c"] = next((float(val) for sk, val in v.items() if sk.endswith("_input")), None)
        elif "mpt3sas" in chip or "sas" in chip.lower():
            for k, v in body.items():
                if isinstance(v, dict):
                    val = next((float(x) for sk, x in v.items() if sk.endswith("_input")), None)
                    if val is not None:
                        res["sas3008_c"] = val
        elif chip == "nvme-pci-0200":
            comp = body.get("Composite")
            if isinstance(comp, dict):
                res["nvme_os_c"] = next((float(x) for sk, x in comp.items() if sk.endswith("_input")), None)
        elif chip == "nvme-pci-a100":
            comp = body.get("Composite")
            if isinstance(comp, dict):
                res["nvme_fast_c"] = next((float(x) for sk, x in comp.items() if sk.endswith("_input")), None)
    return res


def read_gpu() -> dict[str, float | None]:
    out = run_cmd([
        "nvidia-smi",
        "--query-gpu=temperature.gpu,memory.used,utilization.gpu,power.draw",
        "--format=csv,noheader,nounits",
    ])
    res: dict[str, float | None] = {"gpu_c": None, "gpu_vram_used_mb": None, "gpu_util_pct": None, "gpu_power_w": None}
    if not out.strip():
        return res
    parts = [p.strip() for p in out.strip().splitlines()[0].split(",")]
    keys = ["gpu_c", "gpu_vram_used_mb", "gpu_util_pct", "gpu_power_w"]
    for k, p in zip(keys, parts):
        try:
            res[k] = float(p)
        except ValueError:
            pass
    return res


def read_mem() -> tuple[float, float, float]:
    info: dict[str, int] = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            toks = v.split()
            if toks and toks[0].isdigit():
                info[k.strip()] = int(toks[0])
    total_kb = info.get("MemTotal", 0)
    avail_kb = info.get("MemAvailable", 0)
    swap_total_kb = info.get("SwapTotal", 0)
    swap_free_kb = info.get("SwapFree", 0)
    used_gb = round((total_kb - avail_kb) / (1024 * 1024), 2)
    avail_gb = round(avail_kb / (1024 * 1024), 2)
    swap_used_mb = round((swap_total_kb - swap_free_kb) / 1024, 2)
    return used_gb, avail_gb, swap_used_mb


def disk_pct(path: str) -> float | None:
    try:
        du = shutil.disk_usage(path)
        return round((du.used / du.total) * 100.0, 2) if du.total else None
    except Exception:
        return None


def net_bytes(iface: str = "enp0s25") -> tuple[int, int]:
    try:
        rx = int(Path(f"/sys/class/net/{iface}/statistics/rx_bytes").read_text().strip())
        tx = int(Path(f"/sys/class/net/{iface}/statistics/tx_bytes").read_text().strip())
        return rx, tx
    except Exception:
        return 0, 0


def failed_count(user: bool = False) -> int:
    cmd = ["systemctl", "--user", "--failed", "--no-pager", "--no-legend"] if user else ["systemctl", "--failed", "--no-pager", "--no-legend"]
    out = run_cmd(cmd)
    return len([l for l in out.splitlines() if l.strip()])


def collect_sample() -> dict[str, Any]:
    l1, l5, l15 = os.getloadavg()
    sens = read_sensors()
    gpu = read_gpu()
    mem_used, mem_avail, swap_mb = read_mem()
    rx, tx = net_bytes()
    scx_ops = ""
    ops_p = Path("/sys/kernel/sched_ext/root/ops")
    if ops_p.exists():
        try:
            scx_ops = ops_p.read_text().strip()
        except Exception:
            pass

    return {
        "ts": utc_now(),
        "load1": round(l1, 2),
        "load5": round(l5, 2),
        "load15": round(l15, 2),
        **sens,
        **gpu,
        "mem_used_gb": mem_used,
        "mem_avail_gb": mem_avail,
        "swap_used_mb": swap_mb,
        "root_use_pct": disk_pct("/"),
        "nvme_fast_use_pct": disk_pct("/mnt/nvme-fast"),
        "sas3008_use_pct": disk_pct("/mnt/sas3008"),
        "net_rx_bytes": rx,
        "net_tx_bytes": tx,
        "sched_ext_ops": scx_ops or "disabled",
        "failed_sys_units": failed_count(False),
        "failed_usr_units": failed_count(True),
    }


def _fmt_f(c: float | None, dec: int = 1) -> str:
    if c is None:
        return "--"
    try:
        return f"{float(c) * 9.0 / 5.0 + 32.0:.{dec}f}"
    except (TypeError, ValueError):
        return "--"


def evaluate_anomalies(s: dict[str, Any]) -> list[tuple[str, str, str, str]]:
    checks: list[tuple[str, str, str, str]] = []
    thresholds = [
        ("cpu_pkg0_c", 80.0, "WARN", "CPU Socket 0 temp high"),
        ("cpu_pkg1_c", 80.0, "WARN", "CPU Socket 1 temp high"),
        ("sas3008_c", 65.0, "WARN", "LSI SAS3008 HBA IOC temp high"),
        ("nvme_os_c", 70.0, "WARN", "OS NVMe (990 PRO) temp high"),
        ("nvme_fast_c", 70.0, "WARN", "Racecar NVMe (Netac) temp high"),
        ("gpu_c", 82.0, "WARN", "GTX 960 GPU temp high"),
        ("root_use_pct", 85.0, "WARN", "Root filesystem usage >85%"),
        ("nvme_fast_use_pct", 85.0, "WARN", "Racecar NVMe usage >85%"),
        ("sas3008_use_pct", 85.0, "WARN", "SAS3008 archive usage >85%"),
    ]
    for k, lim, sev, msg in thresholds:
        v = s.get(k)
        if v is not None and v >= lim:
            if k.endswith("_c"):
                checks.append((sev, k, str(v), f"{msg}: {_fmt_f(v)}°F >= {_fmt_f(lim)}°F"))
            else:
                checks.append((sev, k, str(v), f"{msg}: {v} >= {lim}"))
    if s["failed_sys_units"] > 0 or s["failed_usr_units"] > 0:
        checks.append(("ERROR", "systemd_failed", f"sys={s['failed_sys_units']},usr={s['failed_usr_units']}", "Failed systemd unit detected"))
    return checks


def open_db(ro: bool = False) -> sqlite3.Connection:
    if ro:
        conn = sqlite3.connect(f"file:{TELEMETRY_DB}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn
    TELEMETRY_DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(TELEMETRY_DB))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def cmd_sample() -> None:
    s = collect_sample()
    anoms = evaluate_anomalies(s)
    conn = open_db(ro=False)
    cols = list(s.keys())
    with conn:
        conn.execute(
            f"INSERT OR REPLACE INTO samples({','.join(cols)}) VALUES ({','.join('?'*len(cols))})",
            [s[c] for c in cols],
        )
        for sev, metric, val, msg in anoms:
            conn.execute(
                "INSERT INTO anomalies(ts, severity, metric, value, message) VALUES (?,?,?,?,?)",
                (s["ts"], sev, metric, val, msg),
            )
        cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=RETENTION_DAYS)).isoformat(timespec="seconds")
        conn.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
        conn.execute("DELETE FROM anomalies WHERE ts < ?", (cutoff,))
    conn.close()


def cmd_pulse() -> None:
    s = collect_sample()
    anoms = evaluate_anomalies(s)
    print(f"=== AI_OS LIVE PULSE ({s['ts']}) ===")
    print(f"  Load (1/5/15m) : {s['load1']} / {s['load5']} / {s['load15']}  | sched_ext: {s['sched_ext_ops']}")
    print(f"  Thermals       : CPU0={_fmt_f(s['cpu_pkg0_c'])}°F  CPU1={_fmt_f(s['cpu_pkg1_c'])}°F  SAS3008={_fmt_f(s['sas3008_c'])}°F  NVMeOS={_fmt_f(s['nvme_os_c'])}°F  NVMeFast={_fmt_f(s['nvme_fast_c'])}°F")
    print(f"  GPU (GTX 960)  : {_fmt_f(s['gpu_c'])}°F  | VRAM={s['gpu_vram_used_mb']} MiB  | Util={s['gpu_util_pct']}%  | Power={s['gpu_power_w']} W")
    print(f"  Memory / Swap  : {s['mem_used_gb']} GiB used / {s['mem_avail_gb']} GiB avail  | zram swap used: {s['swap_used_mb']} MiB")
    print(f"  Storage Used   : /={s['root_use_pct']}%  | /mnt/nvme-fast={s['nvme_fast_use_pct']}%  | /mnt/sas3008={s['sas3008_use_pct']}%")
    print(f"  Systemd Failed : system={s['failed_sys_units']}  user={s['failed_usr_units']}")
    if anoms:
        print("  ANOMALIES:")
        for sev, metric, val, msg in anoms:
            print(f"    [{sev}] {msg}")
    else:
        print("  Anomalies      : none (all vitals nominal)")

    if TELEMETRY_DB.exists():
        conn = open_db(ro=True)
        cnt = conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
        row = conn.execute(
            """SELECT COUNT(*) AS n, ROUND(AVG(load1),2) AS avg_l1, ROUND(MAX(cpu_pkg0_c),1) AS max_c0,
                      ROUND(MAX(cpu_pkg1_c),1) AS max_c1, ROUND(MAX(sas3008_c),1) AS max_sas
               FROM samples WHERE ts >= datetime('now','-1 hour')"""
        ).fetchone()
        print(f"  Telemetry DB   : {cnt} samples stored ({TELEMETRY_DB}) | 1h avg load={row['avg_l1']} peak CPU0/1={_fmt_f(row['max_c0'])}/{_fmt_f(row['max_c1'])}°F SAS={_fmt_f(row['max_sas'])}°F")
        conn.close()


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS real-world telemetry monitor")
    p.add_argument("action", choices=["sample", "pulse"])
    args = p.parse_args()
    if args.action == "sample":
        cmd_sample()
    else:
        cmd_pulse()
    return 0


if __name__ == "__main__":
    sys.exit(main())
