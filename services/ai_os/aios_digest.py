#!/usr/bin/env python3
"""
aios_digest.py - Continuous Real-World Continuity & Timeline Observer for AI_OS.

Synthesizes what actually happened on the workstation over a rolling window:
  - Physical telemetry (/mnt/nvme-fast/scratch/telemetry.db): thermals, load, RAM, net delta, anomalies
  - Multi-AI routing activity (/mnt/nvme-fast/scratch/router.db): calls, outcomes, failovers
  - Package changes (/var/log/pacman.log)
  - Systemd journal warnings/errors (journalctl -p warning..emerg)
  - Completed experiments & changes (aios_memory.db)

Writes concise chronological entries to timeline_journal in aios_memory.db.
Optional --reflect invokes the local AI via aios-router to add a brief synthesis.
"""

from __future__ import annotations

import argparse
import collections
import datetime
import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import aios_memory  # noqa: E402

TELEMETRY_DB = Path("/mnt/nvme-fast/scratch/telemetry.db")
ROUTER_DB = Path("/mnt/nvme-fast/scratch/router.db")
PACMAN_LOG = Path("/var/log/pacman.log")


def utc_cutoff(hours: float) -> str:
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)).isoformat(timespec="seconds")


def summarize_telemetry(cutoff: str) -> dict[str, Any]:
    if not TELEMETRY_DB.exists():
        return {"samples": 0}
    conn = sqlite3.connect(f"file:{TELEMETRY_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    r = conn.execute(
        """SELECT COUNT(*) AS n,
                  ROUND(AVG(load1),2) AS avg_load, ROUND(MAX(load1),2) AS max_load,
                  ROUND(MAX(cpu_pkg0_c),1) AS max_cpu0, ROUND(MAX(cpu_pkg1_c),1) AS max_cpu1,
                  ROUND(MAX(nvme_os_c),1) AS max_nvme_os, ROUND(MAX(nvme_fast_c),1) AS max_nvme_fast,
                  ROUND(MAX(gpu_c),1) AS max_gpu, ROUND(MAX(mem_used_gb),2) AS max_mem_gb,
                  MAX(failed_sys_units) AS max_fail_sys, MAX(failed_usr_units) AS max_fail_usr,
                  MIN(net_rx_bytes) AS min_rx, MAX(net_rx_bytes) AS max_rx,
                  MIN(net_tx_bytes) AS min_tx, MAX(net_tx_bytes) AS max_tx
           FROM samples WHERE ts >= ?""",
        (cutoff,),
    ).fetchone()
    anoms = conn.execute("SELECT severity, metric, message FROM anomalies WHERE ts >= ? ORDER BY id DESC LIMIT 10", (cutoff,)).fetchall()
    conn.close()
    rx_mb = round(max(0, (r["max_rx"] or 0) - (r["min_rx"] or 0)) / (1024 * 1024), 1)
    tx_mb = round(max(0, (r["max_tx"] or 0) - (r["min_tx"] or 0)) / (1024 * 1024), 1)
    return {
        "samples": r["n"],
        "avg_load": r["avg_load"],
        "max_load": r["max_load"],
        "max_cpu_c": max(filter(None, [r["max_cpu0"], r["max_cpu1"]]), default=None),
        "max_nvme_c": max(filter(None, [r["max_nvme_os"], r["max_nvme_fast"]]), default=None),
        "max_gpu_c": r["max_gpu"],
        "max_mem_gb": r["max_mem_gb"],
        "failed_units_seen": (r["max_fail_sys"] or 0) + (r["max_fail_usr"] or 0),
        "net_rx_mb": rx_mb,
        "net_tx_mb": tx_mb,
        "anomalies": [dict(a) for a in anoms],
    }


def summarize_router(cutoff: str) -> dict[str, Any]:
    if not ROUTER_DB.exists():
        return {"events": 0}
    conn = sqlite3.connect(f"file:{ROUTER_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT outcome, COUNT(*) AS n FROM routing_events WHERE ts >= ? GROUP BY outcome", (cutoff,)).fetchall()
    conn.close()
    by_outcome = {r["outcome"]: r["n"] for r in rows}
    return {"events": sum(by_outcome.values()), "outcomes": by_outcome}


def summarize_journal_warnings(hours: float) -> dict[str, Any]:
    mins = max(1, int(hours * 60))
    try:
        p = subprocess.run(
            ["journalctl", "-p", "err..emerg", "--since", f"-{mins} min", "--no-pager", "-o", "json"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=8,
        )
        counts: collections.Counter[str] = collections.Counter()
        total = 0
        for line in p.stdout.splitlines():
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
                unit = ev.get("_SYSTEMD_UNIT") or ev.get("SYSLOG_IDENTIFIER") or "kernel"
                counts[unit] += 1
                total += 1
            except Exception:
                pass
        return {"err_count": total, "top_sources": dict(counts.most_common(5))}
    except Exception:
        return {"err_count": 0, "top_sources": {}}


def summarize_pacman(hours: float) -> list[str]:
    if not PACMAN_LOG.exists():
        return []
    cutoff_dt = datetime.datetime.now().astimezone() - datetime.timedelta(hours=hours)
    ev_re = re.compile(r"^\[([^\]]+)\]\s+\[ALPM\]\s+(installed|upgraded|removed)\s+(\S+)")
    found = []
    for line in PACMAN_LOG.read_text(errors="replace").splitlines()[-500:]:
        m = ev_re.match(line)
        if not m:
            continue
        try:
            dt = datetime.datetime.fromisoformat(m.group(1))
            if dt >= cutoff_dt:
                found.append(f"{m.group(2)}:{m.group(3)}")
        except Exception:
            pass
    return found[-15:]


def classify_state(tel: dict[str, Any], jerr: dict[str, Any]) -> str:
    if tel.get("failed_units_seen", 0) > 0 or len(tel.get("anomalies") or []) > 0:
        return "degraded"
    if (tel.get("max_cpu_c") or 0) >= 75 or (tel.get("max_load") or 0) >= 24:
        return "stressed"
    if (tel.get("max_load") or 0) >= 6 or (tel.get("net_rx_mb") or 0) >= 500 or jerr.get("err_count", 0) > 0:
        return "busy"
    return "nominal"


def run_digest(hours: float, reflect: bool) -> None:
    cutoff = utc_cutoff(hours)
    tel = summarize_telemetry(cutoff)
    rtr = summarize_router(cutoff)
    jerr = summarize_journal_warnings(hours)
    pkgs = summarize_pacman(hours)

    mconn = aios_memory.connect_rw()
    exps = [
        f"{r['name']}({r['status']})"
        for r in mconn.execute("SELECT name, status FROM experiments WHERE created_at >= ? ORDER BY id", (cutoff,))
    ]
    state = classify_state(tel, jerr)

    def _f(v):
        return "--" if v is None else f"{float(v) * 9.0 / 5.0 + 32.0:.1f}"

    parts = [
        f"Window {hours:g}h ({tel.get('samples',0)} telemetry samples): state={state}.",
        f"Load avg/max={tel.get('avg_load')}/{tel.get('max_load')}, peak CPU={_f(tel.get('max_cpu_c'))}°F, NVMe={_f(tel.get('max_nvme_c'))}°F, GPU={_f(tel.get('max_gpu_c'))}°F, RAM peak={tel.get('max_mem_gb')}GiB.",
        f"Net RX/TX={tel.get('net_rx_mb')}/{tel.get('net_tx_mb')} MiB; Router events={rtr.get('events',0)} ({rtr.get('outcomes',{})}).",
    ]
    if pkgs:
        parts.append(f"Packages: {', '.join(pkgs[:8])}{'...' if len(pkgs)>8 else ''}.")
    if exps:
        parts.append(f"Experiments: {', '.join(exps)}.")
    if jerr.get("err_count", 0) > 0:
        parts.append(f"Journal errs={jerr['err_count']} ({jerr['top_sources']}).")
    if tel.get("anomalies"):
        parts.append(f"Anomalies: {len(tel['anomalies'])}.")
    summary = " ".join(parts)

    reflection = ""
    if reflect:
        try:
            import aios_router
            res = aios_router.route_chat(
                [{"role": "user", "content": f"In 2 crisp sentences, give a grounded systems-engineer reflection on this workstation interval (note both stability and any friction):\n{summary}"}],
                route_name="local",
                max_tokens=100,
            )
            if res.get("ok"):
                reflection = res["text"].strip()
        except Exception:
            pass

    metrics = {"telemetry": tel, "router": rtr, "journal_errors": jerr, "packages": pkgs, "experiments": exps}
    with mconn:
        aios_memory.add_journal_entry(mconn, hours, state, metrics, summary, reflection)
        aios_memory.rebuild_fts(mconn)
    mconn.close()

    print(f"[{state}] {summary}")
    if reflection:
        print(f"Reflection: {reflection}")


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS continuity timeline digest")
    p.add_argument("--hours", type=float, default=1.0)
    p.add_argument("--reflect", action="store_true", help="Add local AI reflection via aios-router")
    args = p.parse_args()
    run_digest(args.hours, args.reflect)
    return 0


if __name__ == "__main__":
    sys.exit(main())
