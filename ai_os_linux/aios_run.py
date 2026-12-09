#!/usr/bin/env python3
"""
aios_run.py - Metered, NUMA-aware, reproducible experiment runner for AI_OS.

Runs computational scripts/commands either directly on the host (with optional
numactl pinning) or inside an isolated ephemeral Docker sandbox on /mnt/nvme-fast/docker,
captures stdout/stderr/wall-time/peak-RSS/metrics into /mnt/nvme-fast/scratch/runs/<run_id>/,
and logs every run into aios_memory.db (experiments table + FTS5).

If stdout includes a line prefixed with 'AIOS_METRICS:', the JSON payload after
the prefix is parsed and persisted as structured experiment metrics.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import resource
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import aios_memory  # noqa: E402

COMPUTE_PY = Path("/mnt/nvme-fast/venvs/compute/bin/python")
RUNS_DIR = Path("/mnt/nvme-fast/scratch/runs")


def build_command(args: argparse.Namespace, run_dir: Path) -> tuple[list[str], str]:
    if args.sandbox:
        mode = "docker_sandbox"
        inner = args.cmd if args.cmd else f"python3 /work/{Path(args.py).name}"
        if args.py:
            src = Path(args.py).resolve()
            dst = run_dir / src.name
            dst.write_bytes(src.read_bytes())
        cmd = [
            "docker", "run", "--rm",
            "--network", "none",
            "--cpus", str(args.cpus),
            "--memory", args.memory,
            "-v", f"{run_dir}:/work:rw",
            "-w", "/work",
            args.image,
            "sh", "-c", inner,
        ]
        return cmd, mode

    mode = "host"
    if args.py:
        py_bin = str(COMPUTE_PY) if COMPUTE_PY.exists() else sys.executable
        base = [py_bin, str(Path(args.py).resolve())] + (args.extra_args or [])
    else:
        base = ["bash", "-lc", args.cmd]

    if args.numa == "0":
        cmd = ["numactl", "--cpunodebind=0", "--membind=0"] + base
    elif args.numa == "1":
        cmd = ["numactl", "--cpunodebind=1", "--membind=1"] + base
    elif args.numa == "interleave":
        cmd = ["numactl", "--interleave=all"] + base
    else:
        cmd = base
    return cmd, mode


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS metered computational experiment runner")
    p.add_argument("--name", required=True, help="Experiment name")
    p.add_argument("--py", help="Python script to run using /mnt/nvme-fast/venvs/compute")
    p.add_argument("--cmd", help="Shell command to execute")
    p.add_argument("--numa", choices=["auto", "0", "1", "interleave"], default="auto")
    p.add_argument("--sandbox", action="store_true", help="Run inside ephemeral network-isolated Docker container")
    p.add_argument("--image", default="python:3.13-slim", help="Docker image when using --sandbox")
    p.add_argument("--cpus", default="16", help="CPU cap in --sandbox mode")
    p.add_argument("--memory", default="32g", help="Memory cap in --sandbox mode")
    p.add_argument("--notes", default="", help="Optional notes recorded with experiment")
    p.add_argument("extra_args", nargs="*", help="Extra args passed after --py script")
    args = p.parse_args()

    if not args.py and not args.cmd:
        p.error("Provide either --py or --cmd")

    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"{ts}_{uuid.uuid4().hex[:6]}"
    run_dir = RUNS_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    cmd, mode = build_command(args, run_dir)
    t0 = time.perf_counter()
    ru0 = resource.getrusage(resource.RUSAGE_CHILDREN)
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace")
    dur = round(time.perf_counter() - t0, 3)
    ru1 = resource.getrusage(resource.RUSAGE_CHILDREN)
    peak_rss_mb = round(max(ru1.ru_maxrss, ru0.ru_maxrss) / 1024.0, 2)

    (run_dir / "stdout.log").write_text(proc.stdout)
    (run_dir / "stderr.log").write_text(proc.stderr)
    meta = {"run_id": run_id, "name": args.name, "mode": mode, "numa": args.numa, "cmd": cmd, "returncode": proc.returncode, "duration_sec": dur, "peak_rss_mb": peak_rss_mb}
    (run_dir / "meta.json").write_text(json.dumps(meta, indent=2))

    metrics: dict = {}
    for line in proc.stdout.splitlines():
        if line.startswith("AIOS_METRICS:"):
            try:
                metrics.update(json.loads(line[len("AIOS_METRICS:"):].strip()))
            except Exception:
                pass

    status = "ok" if proc.returncode == 0 else "failed"
    conn = aios_memory.connect_rw()
    with conn:
        aios_memory.add_experiment(conn, run_id, args.name, mode, args.numa, status, dur, peak_rss_mb, metrics, args.notes, str(run_dir))
        aios_memory.rebuild_fts(conn)
    conn.close()

    print(f"Run {run_id} [{status}] name={args.name} mode={mode} numa={args.numa} time={dur}s peak_rss={peak_rss_mb}MiB")
    if metrics:
        print("Metrics:", json.dumps(metrics, indent=2))
    if proc.returncode != 0:
        print("--- STDERR ---", file=sys.stderr)
        print(proc.stderr[-1500:], file=sys.stderr)
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
