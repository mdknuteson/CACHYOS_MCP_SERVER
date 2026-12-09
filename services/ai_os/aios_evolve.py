#!/usr/bin/env python3
"""
aios_evolve.py - Autonomous A/B Custom OS Evolution & Promotion Harness

Runs controlled A/B experiments for AI_OS Nix inside ephemeral, zero-blast-radius
XFS CoW KVM sandboxes cloned from a warm NixOS snapshot (~2ms clone):
  1. Clones baseline snapshot (default: nix-dev/snaps/aios-v03.qcow2) via XFS reflink
  2. Boots isolated KVM VM on NUMA Node 1 (8 vCPUs / 8 GiB RAM)
  3. Runs N-round Baseline Suite (A): stability/security gates + CPU/MEM/IO benchmarks
  4. Pushes candidate NixOS flake & runs `nixos-rebuild switch` inside the sandbox
  5. Runs identical N-round Candidate Suite (B)
  6. Evaluates hard safety + performance promotion gates
  7. Logs full A/B deltas to aios_memory.db & /mnt/nvme-fast/scratch/runs/
  8. Destroys ephemeral sandbox VM cleanly; optionally promotes winning flake to custom-os/

Usage:
  aios_evolve.py run --name v0.4-tuning --candidate /home/mknuteson/AI_OS/custom-os-candidates/v0.4 [--rounds 3] [--promote]
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import secrets
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

AI_OS_DIR = Path("/home/mknuteson/AI_OS")
CUSTOM_OS_DIR = AI_OS_DIR / "custom-os"
SNAPS_DIR = Path("/mnt/nvme-fast/vms/instances/nix-dev/snaps")
RUNS_DIR = Path("/mnt/nvme-fast/scratch/runs")


def latest_baseline_snap() -> Path:
    if SNAPS_DIR.is_dir():
        cands = sorted(SNAPS_DIR.glob("aios-v*.qcow2"), key=lambda p: p.stat().st_mtime, reverse=True)
        if cands:
            return cands[0]
    return SNAPS_DIR / "aios-v04.qcow2"

sys.path.insert(0, str(AI_OS_DIR))
import aios_lab  # noqa: E402
import aios_memory  # noqa: E402

BENCH_SCRIPT = r'''
import concurrent.futures, json, os, random, shutil, statistics, subprocess, sys, tempfile, time, urllib.request

def cmd_out(cmd):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return p.returncode, p.stdout.strip(), p.stderr.strip()

def _mc(args):
    n, seed = args
    rng = random.Random(seed)
    r = rng.random
    hits = 0
    for _ in range(n):
        x = r(); y = r()
        if x*x + y*y <= 1.0:
            hits += 1
    return hits

def bench_cpu_slice(samples=12_000_000, workers=8):
    # Execute inside aios.slice so slice cgroup tuning is directly measured!
    code = f"""
import concurrent.futures, multiprocessing, random, time
def _mc(a):
    n, s = a; rng = random.Random(s); r = rng.random; h = 0
    for _ in range(n):
        x = r(); y = r()
        if x*x + y*y <= 1.0: h += 1
    return h
t0 = time.perf_counter()
n = {samples}; w = {workers}; per = n // w
ctx = multiprocessing.get_context("fork")
with concurrent.futures.ProcessPoolExecutor(max_workers=w, mp_context=ctx) as ex:
    sum(ex.map(_mc, [(per, 1000 + i*7919) for i in range(w)]))
dur = time.perf_counter() - t0
print(round((n / dur) / 1e6, 3))
"""
    rc, out, err = cmd_out(["sudo", "systemd-run", "--wait", "--pipe", "--quiet", "--slice=aios.slice", "python3", "-c", code])
    if rc != 0:
        raise RuntimeError(f"slice cpu bench failed: {err}")
    return float(out.splitlines()[-1].strip())

def bench_mem_bw(size_mb=256):
    buf = bytearray(size_mb * 1024 * 1024)
    t0 = time.perf_counter()
    for _ in range(4):
        dst = bytes(buf)
        del dst
    dur = time.perf_counter() - t0
    return round((size_mb * 4) / dur, 2)  # MiB/s

def bench_disk_io(size_mb=64):
    fd, path = tempfile.mkstemp(prefix="aios_io_", dir="/var/tmp")
    os.close(fd)
    chunk = os.urandom(1024 * 1024)
    try:
        t0 = time.perf_counter()
        with open(path, "wb") as f:
            for _ in range(size_mb):
                f.write(chunk)
            f.flush()
            os.fsync(f.fileno())
        dur = time.perf_counter() - t0
        return round(size_mb / dur, 2)  # MiB/s fsync'd write
    finally:
        if os.path.exists(path):
            os.unlink(path)

def collect_gates():
    _, failed, _ = cmd_out(["systemctl", "--failed", "--no-pager", "--no-legend"])
    failed_list = [l for l in failed.splitlines() if l.strip()]
    _, bbr, _ = cmd_out(["sysctl", "-n", "net.ipv4.tcp_congestion_control"])
    _, quota, _ = cmd_out(["systemctl", "show", "aios.slice", "-p", "CPUQuotaPerSecUSec", "--value"])
    _, fw_rc_out, _ = cmd_out(["systemctl", "is-active", "firewall.service"])
    health_ok = False
    version = "unknown"
    try:
        with urllib.request.urlopen("http://127.0.0.1:8200/health", timeout=3) as r:
            d = json.loads(r.read().decode())
            health_ok = (r.status == 200 and d.get("status") == "ok")
            version = str(d.get("version", "unknown"))
    except Exception:
        pass
    mem = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v = line.split(":", 1)
            mem[k.strip()] = int(v.strip().split()[0])
    mem_used_mb = round((mem.get("MemTotal", 0) - mem.get("MemAvailable", 0)) / 1024.0, 1)
    gen = os.path.basename(os.path.realpath("/run/current-system"))
    return {
        "failed_units": len(failed_list),
        "failed_unit_names": failed_list,
        "health_ok": health_ok,
        "aios_version": version,
        "firewall_active": (fw_rc_out == "active"),
        "tcp_cc": bbr,
        "cpu_quota": quota,
        "mem_used_mb": mem_used_mb,
        "generation": gen,
    }

def bench_mesh_worker(samples=12_000_000):
    rc, tok, _ = cmd_out(["sudo", "cat", "/etc/aios-mesh/token"])
    if rc != 0 or not tok:
        return None
    req = urllib.request.Request(
        "http://127.0.0.1:8106/v1/compute/run",
        data=json.dumps({"kernel": "monte_carlo_pi", "params": {"samples": samples}}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        d = json.loads(r.read().decode())
    return float(d["result"]["msamples_per_sec"])

rounds = int(sys.argv[1]) if len(sys.argv) > 1 else 3
cmd_out(["sudo", "sync"])
gates = collect_gates()
cpu_runs = [bench_cpu_slice() for _ in range(rounds)]
mem_runs = [bench_mem_bw() for _ in range(rounds)]
io_runs = [bench_disk_io() for _ in range(rounds)]
mesh_runs = []
try:
    for _ in range(rounds):
        v = bench_mesh_worker()
        if v is not None:
            mesh_runs.append(v)
except Exception:
    pass

print(json.dumps({
    "gates": gates,
    "rounds": rounds,
    "cpu_msamples_per_sec": {"runs": cpu_runs, "median": round(statistics.median(cpu_runs), 3)},
    "mem_mib_per_sec": {"runs": mem_runs, "median": round(statistics.median(mem_runs), 2)},
    "disk_fsync_mib_per_sec": {"runs": io_runs, "median": round(statistics.median(io_runs), 2)},
    "mesh_kernel_msamples_per_sec": {"runs": mesh_runs, "median": round(statistics.median(mesh_runs), 2) if mesh_runs else 0.0},
}))
'''


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def ssh_run(port: int, cmd: str, stdin_bytes: bytes | None = None, timeout: int = 300) -> subprocess.CompletedProcess[bytes]:
    priv = aios_lab.find_ssh_privkey()
    full = [
        "ssh",
        "-i",
        priv,
        "-p",
        str(port),
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "ConnectTimeout=5",
        "nixos@127.0.0.1",
        cmd,
    ]
    return subprocess.run(full, input=stdin_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)


def spawn_ephemeral_vm(name: str, snap_path: Path, vcpus: int, ram_mb: int, numa: int) -> tuple[Path, dict[str, Any]]:
    vm_dir = aios_lab.INSTANCES_DIR / name
    if vm_dir.exists():
        shutil.rmtree(vm_dir)
    vm_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.perf_counter()
    disk_path = vm_dir / "disk.qcow2"
    subprocess.run(["cp", "--reflink=always", str(snap_path), str(disk_path)], check=True)
    os.chmod(disk_path, 0o664)
    clone_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    ssh_pubkey = aios_lab.find_ssh_pubkey()
    aios_lab.build_cloud_init_iso(vm_dir, name, "nixos", ssh_pubkey)
    ssh_port = aios_lab.pick_free_port(22240, 22299)
    meta: dict[str, Any] = {
        "name": name,
        "base": "nixos",
        "user": "nixos",
        "vcpus": vcpus,
        "ram_mb": ram_mb,
        "disk_size": "25G",
        "numa_node": numa,
        "ssh_port": ssh_port,
        "created_at": utc_now(),
        "clone_ms": clone_ms,
        "pid": None,
    }
    pid = aios_lab.launch_qemu(meta, vm_dir)
    meta["pid"] = pid
    (vm_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return vm_dir, meta


def wait_for_ssh(port: int, max_wait_sec: int = 90) -> float:
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < max_wait_sec:
        try:
            res = ssh_run(port, "echo READY", timeout=6)
            if res.returncode == 0 and b"READY" in res.stdout:
                return round(time.perf_counter() - t0, 2)
        except Exception:
            pass
        time.sleep(1.5)
    raise TimeoutError(f"Ephemeral VM SSH on :{port} did not become ready within {max_wait_sec}s")


def run_bench_suite(port: int, rounds: int) -> dict[str, Any]:
    res = ssh_run(port, f"python3 - {rounds}", stdin_bytes=BENCH_SCRIPT.encode("utf-8"), timeout=180)
    if res.returncode != 0:
        raise RuntimeError(f"Benchmark suite failed: {res.stderr.decode(errors='replace')}")
    return json.loads(res.stdout.decode("utf-8"))


def apply_candidate_flake(port: int, candidate_dir: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    tar_proc = subprocess.run(["tar", "-C", str(candidate_dir), "-cf", "-", "."], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    push = ssh_run(
        port,
        "sudo rm -rf /etc/aios-os && sudo mkdir -p /etc/aios-os && sudo tar -C /etc/aios-os -xf - && sudo chown -R nixos:users /etc/aios-os",
        stdin_bytes=tar_proc.stdout,
        timeout=30,
    )
    if push.returncode != 0:
        raise RuntimeError(f"Push failed: {push.stderr.decode(errors='replace')}")

    sw = ssh_run(port, "sudo nixos-rebuild switch --flake /etc/aios-os#aios-nix", timeout=300)
    dur = round(time.perf_counter() - t0, 2)
    return {
        "returncode": sw.returncode,
        "switch_sec": dur,
        "stderr_tail": sw.stderr.decode(errors="replace")[-600:],
    }


def pct_delta(base: float, cand: float) -> float:
    if base <= 0:
        return 0.0
    return round(((cand - base) / base) * 100.0, 2)


def evaluate_gates(base: dict[str, Any], cand: dict[str, Any], switch_res: dict[str, Any], min_gain_pct: float) -> dict[str, Any]:
    reasons: list[str] = []
    cg = cand["gates"]
    bg = base["gates"]

    if switch_res["returncode"] != 0:
        reasons.append(f"nixos-rebuild switch failed (rc={switch_res['returncode']})")
    if cg["failed_units"] > 0:
        reasons.append(f"failed systemd units: {cg['failed_unit_names']}")
    if not cg["health_ok"]:
        reasons.append("aios-node-health.service (:8200) failed")
    if not cg["firewall_active"]:
        reasons.append("firewall.service inactive")
    mem_delta_mb = round(cg["mem_used_mb"] - bg["mem_used_mb"], 1)
    if mem_delta_mb > 150.0:
        reasons.append(f"memory footprint regressed by +{mem_delta_mb} MiB (>150 MiB limit)")

    cpu_pct = pct_delta(base["cpu_msamples_per_sec"]["median"], cand["cpu_msamples_per_sec"]["median"])
    mem_pct = pct_delta(base["mem_mib_per_sec"]["median"], cand["mem_mib_per_sec"]["median"])
    io_pct = pct_delta(base["disk_fsync_mib_per_sec"]["median"], cand["disk_fsync_mib_per_sec"]["median"])
    b_mesh = (base.get("mesh_kernel_msamples_per_sec") or {}).get("median", 0.0)
    c_mesh = (cand.get("mesh_kernel_msamples_per_sec") or {}).get("median", 0.0)
    mesh_pct = pct_delta(b_mesh, c_mesh) if b_mesh > 0 and c_mesh > 0 else 0.0

    # Strict no-regression guard on core OS CPU even if mesh kernel accelerates massively
    if cpu_pct < -5.0:
        reasons.append(f"core OS CPU regressed by {cpu_pct:+.2f}% (<-5.0% guard)")

    # Cap mesh kernel contribution at +100% so it can't mask severe OS regressions
    mesh_capped = min(mesh_pct, 100.0)
    composite_pct = round(0.35 * cpu_pct + 0.20 * io_pct + 0.15 * mem_pct + 0.30 * mesh_capped, 2)

    if composite_pct < min_gain_pct:
        reasons.append(f"composite score {composite_pct:+.2f}% below promotion threshold {min_gain_pct:+.2f}%")

    verdict = "PROMOTED" if not reasons else "REJECTED"
    return {
        "verdict": verdict,
        "reasons": reasons,
        "deltas_pct": {
            "cpu_slice": cpu_pct,
            "mem_bw": mem_pct,
            "disk_fsync": io_pct,
            "mesh_kernel": mesh_pct,
            "composite": composite_pct,
            "mem_used_mb_delta": mem_delta_mb,
        },
    }


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS Autonomous A/B Custom OS Evolution Harness")
    sub = p.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("run", help="Run A/B benchmark & promotion gate on a candidate NixOS flake")
    pr.add_argument("--name", required=True, help="Experiment label (e.g. v0.4-tuning)")
    pr.add_argument("--candidate", required=True, help="Path to candidate custom-os flake directory")
    pr.add_argument("--baseline-snap", default=None, help="Baseline qcow2 snapshot path (default: latest aios-v*.qcow2)")
    pr.add_argument("--rounds", type=int, default=3, help="Benchmark rounds per arm (median taken)")
    pr.add_argument("--vcpus", type=int, default=8)
    pr.add_argument("--ram", type=int, default=8192)
    pr.add_argument("--numa", type=int, default=1)
    pr.add_argument("--min-gain", type=float, default=2.0, help="Minimum composite gain %% to promote")
    pr.add_argument("--promote", action="store_true", help="Copy winning candidate into /home/mknuteson/AI_OS/custom-os/")

    args = p.parse_args()
    cand_dir = Path(args.candidate).resolve()
    snap_path = Path(args.baseline_snap).resolve() if args.baseline_snap else latest_baseline_snap()
    if not (cand_dir / "flake.nix").is_file():
        print(f"Missing flake.nix in {cand_dir}", file=sys.stderr)
        return 2
    if not snap_path.is_file():
        print(f"Missing baseline snapshot: {snap_path}", file=sys.stderr)
        return 2

    run_id = f"evolve_{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{secrets.token_hex(3)}"
    vm_name = f"ev-{secrets.token_hex(3)}"
    art_dir = RUNS_DIR / run_id
    art_dir.mkdir(parents=True, exist_ok=True)
    t_all = time.perf_counter()

    vm_dir = None
    try:
        print(f">>> [{run_id}] Spawning ephemeral CoW sandbox '{vm_name}' from {snap_path.name}...", flush=True)
        vm_dir, meta = spawn_ephemeral_vm(vm_name, snap_path, args.vcpus, args.ram, args.numa)
        boot_sec = wait_for_ssh(meta["ssh_port"])
        print(f">>> Sandbox ready in {boot_sec}s (clone {meta['clone_ms']}ms, SSH :{meta['ssh_port']}). Running Baseline (A)...", flush=True)

        base_res = run_bench_suite(meta["ssh_port"], args.rounds)
        print(
            f">>> Baseline (A) {base_res['gates']['aios_version']}: CPU={base_res['cpu_msamples_per_sec']['median']} M/s | MEM={base_res['mem_mib_per_sec']['median']} MiB/s | IO={base_res['disk_fsync_mib_per_sec']['median']} MiB/s",
            flush=True,
        )

        print(f">>> Applying Candidate (B) from {cand_dir}...", flush=True)
        switch_res = apply_candidate_flake(meta["ssh_port"], cand_dir)
        print(f">>> Switch finished in {switch_res['switch_sec']}s (rc={switch_res['returncode']}). Running Candidate (B)...", flush=True)

        cand_res = run_bench_suite(meta["ssh_port"], args.rounds) if switch_res["returncode"] == 0 else base_res
        decision = evaluate_gates(base_res, cand_res, switch_res, args.min_gain)

        promoted_to = None
        promoted_snap = None
        if decision["verdict"] == "PROMOTED" and args.promote:
            for item in cand_dir.iterdir():
                dst = CUSTOM_OS_DIR / item.name
                if item.is_dir():
                    if dst.exists():
                        shutil.rmtree(dst)
                    shutil.copytree(item, dst)
                else:
                    shutil.copy2(item, dst)
            promoted_to = str(CUSTOM_OS_DIR)
            # Advance warm baseline snapshot automatically using the winning sandbox disk
            ssh_run(meta["ssh_port"], "sudo sync", timeout=15)
            ver_tag = "".join(c for c in cand_res["gates"].get("aios_version", "next") if c.isalnum())[:8]
            SNAPS_DIR.mkdir(parents=True, exist_ok=True)
            new_snap = SNAPS_DIR / f"aios-v{ver_tag}.qcow2"
            subprocess.run(["cp", "--reflink=always", str(vm_dir / "disk.qcow2"), str(new_snap)], check=True)
            promoted_snap = str(new_snap)

        total_sec = round(time.perf_counter() - t_all, 2)
        report = {
            "run_id": run_id,
            "experiment": args.name,
            "ts": utc_now(),
            "duration_sec": total_sec,
            "sandbox": {"vm": vm_name, "clone_ms": meta["clone_ms"], "boot_sec": boot_sec, "vcpus": args.vcpus, "ram_mb": args.ram, "numa": args.numa},
            "baseline_A": base_res,
            "candidate_B": cand_res,
            "switch": switch_res,
            "decision": decision,
            "promoted_to": promoted_to,
            "promoted_snap": promoted_snap,
        }
        (art_dir / "evolve_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

        conn = aios_memory.connect_rw()
        with conn:
            conn.execute(
                """
                INSERT INTO experiments (run_id, name, mode, numa_policy, status, duration_sec, peak_rss_mb, metrics_json, notes, artifact_dir, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    f"aios_evolve_{args.name}",
                    "kvm_cow_ab",
                    f"node{args.numa}",
                    "ok" if decision["verdict"] == "PROMOTED" else "failed",
                    total_sec,
                    0.0,
                    json.dumps(decision),
                    f"A/B OS evolution {base_res['gates']['aios_version']} -> {cand_res['gates']['aios_version']} ({decision['verdict']})",
                    str(art_dir),
                    utc_now(),
                ),
            )
            aios_memory.rebuild_fts(conn)
        conn.close()

        print(json.dumps(report, indent=2))
        return 0 if decision["verdict"] == "PROMOTED" else 1
    finally:
        if vm_dir is not None:
            try:
                aios_lab.cmd_destroy(argparse.Namespace(name=vm_name))
            except Exception:
                shutil.rmtree(vm_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
