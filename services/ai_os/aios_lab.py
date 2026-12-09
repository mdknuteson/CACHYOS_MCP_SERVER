#!/usr/bin/env python3
"""
aios_lab.py - AI_OS Instant XFS CoW VM & Docker Sandbox Lab (Track B)

Features:
  - Golden read-only cloud-init qcow2 images at /mnt/nvme-fast/vms/.golden/
    (arch-cloud.qcow2, nixos-cloud.qcow2)
  - Sub-second CoW VM cloning via XFS `cp --reflink=always` on /mnt/nvme-fast
  - NUMA Node 1 pinning (local to /mnt/nvme-fast PCIe root a1:00.0)
  - Zero-root KVM acceleration (/dev/kvm) with deterministic localhost SSH port
    forwarding (SLIRP), cloud-init NoCloud ISO via xorriso, and automatic SSH key injection
  - Instant XFS reflink VM disk snapshots & rollbacks
  - Disposable Docker sandbox runner

Usage:
  aios_lab.py images
  aios_lab.py create <name> --base <arch|nixos> [--vcpus 4] [--ram 4096] [--disk 20G] [--numa 1]
  aios_lab.py list
  aios_lab.py ssh <name> [-- <command...>]
  aios_lab.py snap <name> <snap_name>
  aios_lab.py rollback <name> <snap_name>
  aios_lab.py stop <name>
  aios_lab.py start <name>
  aios_lab.py destroy <name>
  aios_lab.py docker-sandbox <name> [--image python:3.13-slim] [--cmd "python3 --version"]
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

VMS_ROOT = Path("/mnt/nvme-fast/vms")
GOLDEN_DIR = VMS_ROOT / ".golden"
INSTANCES_DIR = VMS_ROOT / "instances"
SSH_PUB_CANDIDATES = [
    Path.home() / ".ssh" / "id_ed25519.pub",
    Path.home() / ".ssh" / "id_rsa.pub",
    Path("/home/arkan/.ssh/id_ed25519.pub"),
]
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

BASE_MAP = {
    "arch": ("arch-cloud.qcow2", "arch"),
    "nixos": ("nixos-cloud.qcow2", "nixos"),
}


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def find_ssh_pubkey() -> str:
    for p in SSH_PUB_CANDIDATES:
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
    raise FileNotFoundError("No SSH public key found (~/.ssh/id_ed25519.pub). Run ssh-keygen first.")


def find_ssh_privkey() -> str:
    for p in SSH_PUB_CANDIDATES:
        priv = p.with_suffix("")
        if priv.is_file():
            return str(priv)
    return str(Path.home() / ".ssh" / "id_ed25519")


def pick_free_port(start: int = 22220, end: int = 22299) -> int:
    used_ports: set[int] = set()
    if INSTANCES_DIR.is_dir():
        for meta in INSTANCES_DIR.glob("*/meta.json"):
            try:
                used_ports.add(int(json.loads(meta.read_text())["ssh_port"]))
            except Exception:
                pass
    for port in range(start, end + 1):
        if port in used_ports:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError("No free SSH forwarding port available in 22220-22299")


def is_pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def build_cloud_init_iso(vm_dir: Path, name: str, user: str, ssh_pubkey: str) -> Path:
    ci_dir = vm_dir / "cloud-init"
    ci_dir.mkdir(parents=True, exist_ok=True)
    meta_data = f"instance-id: aios-{name}\nlocal-hostname: {name}\n"
    user_data = (
        "#cloud-config\n"
        f"hostname: {name}\n"
        "manage_etc_hosts: true\n"
        "ssh_pwauth: false\n"
        "users:\n"
        "  - default\n"
        f"  - name: {user}\n"
        "    sudo: ALL=(ALL) NOPASSWD:ALL\n"
        "    groups: wheel,sudo\n"
        "    shell: /bin/bash\n"
        "    lock_passwd: true\n"
        "    ssh_authorized_keys:\n"
        f"      - {ssh_pubkey}\n"
        "  - name: root\n"
        "    ssh_authorized_keys:\n"
        f"      - {ssh_pubkey}\n"
    )
    (ci_dir / "meta-data").write_text(meta_data, encoding="utf-8")
    (ci_dir / "user-data").write_text(user_data, encoding="utf-8")

    iso_path = vm_dir / "cidata.iso"
    cmd = [
        "xorriso",
        "-as",
        "genisoimage",
        "-output",
        str(iso_path),
        "-volid",
        "cidata",
        "-joliet",
        "-rock",
        str(ci_dir / "user-data"),
        str(ci_dir / "meta-data"),
    ]
    res = subprocess.run(cmd, text=True, capture_output=True)
    if res.returncode != 0:
        raise RuntimeError(f"xorriso failed: {res.stderr}")
    return iso_path


def systemd_unit_for(name: str) -> str | None:
    unit = f"aios-vm-{name}.service"
    if Path(f"/etc/systemd/system/{unit}").is_file():
        return unit
    return None


VIRTIOFSD_BIN = "/usr/lib/virtiofsd"


def start_virtiofsd(meta: dict[str, Any], vm_dir: Path) -> list[tuple[str, Path]]:
    """Spawn rootless virtiofsd helpers for any configured virtiofs_shares."""
    shares = meta.get("virtiofs_shares") or []
    if not shares or not os.path.isfile(VIRTIOFSD_BIN):
        return []
    stop_virtiofsd(vm_dir)
    vfs_dir = vm_dir / "virtiofs"
    vfs_dir.mkdir(parents=True, exist_ok=True)
    pids: list[int] = []
    mounted: list[tuple[str, Path]] = []
    for share in shares:
        tag = str(share.get("tag") or "").strip()
        host_dir = str(share.get("dir") or "").strip()
        if not tag or not host_dir or not os.path.isdir(host_dir):
            continue
        sock = vfs_dir / f"{tag}.sock"
        sock.unlink(missing_ok=True)
        logf = open(vfs_dir / f"{tag}.log", "ab")
        cmd = [
            VIRTIOFSD_BIN,
            f"--socket-path={sock}",
            f"--shared-dir={host_dir}",
            "--sandbox=none",
            "--cache=auto",
        ]
        if share.get("readonly"):
            cmd.append("--readonly")
        proc = subprocess.Popen(cmd, stdout=logf, stderr=logf, start_new_session=True)
        logf.close()
        pids.append(proc.pid)
        for _ in range(40):
            if sock.exists():
                break
            time.sleep(0.05)
        if sock.exists():
            mounted.append((tag, sock))
    (vfs_dir / "pids.json").write_text(json.dumps(pids), encoding="utf-8")
    return mounted


def stop_virtiofsd(vm_dir: Path) -> None:
    vfs_dir = vm_dir / "virtiofs"
    pids_f = vfs_dir / "pids.json"
    if pids_f.is_file():
        try:
            for pid in json.loads(pids_f.read_text(encoding="utf-8")):
                if is_pid_alive(pid):
                    try:
                        os.kill(int(pid), signal.SIGTERM)
                    except OSError:
                        pass
        except Exception:
            pass
        pids_f.unlink(missing_ok=True)
    if vfs_dir.is_dir():
        for sock in vfs_dir.glob("*.sock"):
            sock.unlink(missing_ok=True)


def qmp_powerdown(vm_dir: Path, timeout: float = 25.0) -> bool:
    """Gracefully shut down a running VM via QMP ACPI system_powerdown, falling back to SIGTERM."""
    meta_path = vm_dir / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    pid = meta.get("pid")
    if not is_pid_alive(pid):
        return True
    qmp_sock = vm_dir / "qmp.sock"
    sent = False
    if qmp_sock.exists():
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(3.0)
                s.connect(str(qmp_sock))
                s.recv(4096)
                s.sendall(b'{"execute":"qmp_capabilities"}\n')
                s.recv(4096)
                s.sendall(b'{"execute":"system_powerdown"}\n')
                s.recv(4096)
                sent = True
        except Exception:
            sent = False
    deadline = time.monotonic() + (timeout if sent else 1.0)
    while time.monotonic() < deadline:
        if not is_pid_alive(pid):
            return True
        time.sleep(0.25)
    if is_pid_alive(pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        for _ in range(30):
            if not is_pid_alive(pid):
                return False
            time.sleep(0.2)
        if is_pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    return not is_pid_alive(pid)


def build_qemu_cmd(
    meta: dict[str, Any],
    vm_dir: Path,
    daemonize: bool = True,
    virtiofs_socks: list[tuple[str, Path]] | None = None,
) -> list[str]:
    disk_path = vm_dir / "disk.qcow2"
    iso_path = vm_dir / "cidata.iso"
    pid_file = vm_dir / "qemu.pid"
    serial_log = vm_dir / "serial.log"
    qmp_sock = vm_dir / "qmp.sock"
    qmp_sock.unlink(missing_ok=True)

    netdev_spec = f"user,id=net0,hostfwd=tcp:127.0.0.1:{meta['ssh_port']}-:22"
    for hport, gport in meta.get("extra_ports", []):
        netdev_spec += f",hostfwd=tcp:127.0.0.1:{int(hport)}-:{int(gport)}"

    qemu_cmd = [
        "qemu-system-x86_64",
        "-name",
        f"aios-{meta['name']}",
        "-machine",
        "q35,accel=kvm",
        "-cpu",
        "host",
        "-smp",
        str(meta["vcpus"]),
        "-m",
        str(meta["ram_mb"]),
    ]
    if virtiofs_socks:
        qemu_cmd += [
            "-object",
            f"memory-backend-memfd,id=mem,size={meta['ram_mb']}M,share=on",
            "-numa",
            "node,memdev=mem",
        ]
        for idx, (tag, sock) in enumerate(virtiofs_socks):
            qemu_cmd += [
                "-chardev",
                f"socket,id=vfs{idx},path={sock}",
                "-device",
                f"vhost-user-fs-pci,queue-size=1024,chardev=vfs{idx},tag={tag}",
            ]
    qemu_cmd += [
        "-drive",
        f"file={disk_path},if=virtio,format=qcow2,cache=none,aio=io_uring,discard=unmap",
        "-drive",
        f"file={iso_path},media=cdrom,readonly=on",
        "-netdev",
        netdev_spec,
        "-device",
        "virtio-net-pci,netdev=net0",
        "-device",
        "virtio-rng-pci",
        "-display",
        "none",
        "-serial",
        f"file:{serial_log}",
        "-monitor",
        "none",
        "-qmp",
        f"unix:{qmp_sock},server=on,wait=off",
        "-pidfile",
        str(pid_file),
    ]
    if daemonize:
        qemu_cmd.append("-daemonize")
    numa_node = meta.get("numa_node")
    if numa_node is not None and shutil.which("numactl"):
        qemu_cmd = ["numactl", f"--cpunodebind={numa_node}", f"--membind={numa_node}", *qemu_cmd]
    return qemu_cmd


def launch_qemu(meta: dict[str, Any], vm_dir: Path) -> int:
    pid_file = vm_dir / "qemu.pid"
    vfs_socks = start_virtiofsd(meta, vm_dir)
    qemu_cmd = build_qemu_cmd(meta, vm_dir, daemonize=True, virtiofs_socks=vfs_socks)
    res = subprocess.run(qemu_cmd, text=True, capture_output=True)
    if res.returncode != 0:
        stop_virtiofsd(vm_dir)
        raise RuntimeError(f"QEMU launch failed: {res.stderr or res.stdout}")
    return int(pid_file.read_text(encoding="utf-8").strip())


def cmd_images() -> int:
    GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
    imgs = sorted(GOLDEN_DIR.glob("*.qcow2"))
    if not imgs:
        print(f"No golden images in {GOLDEN_DIR}")
        return 0
    for img in imgs:
        sz_mb = img.stat().st_size / (1024 * 1024)
        print(f"  {img.name:<24} {sz_mb:7.1f} MiB  ({img})")
    return 0


def cmd_create(args: argparse.Namespace) -> int:
    if not NAME_RE.match(args.name):
        print(f"Invalid VM name: {args.name}", file=sys.stderr)
        return 2
    if args.base not in BASE_MAP:
        print(f"Unknown base '{args.base}'. Choose from: {', '.join(BASE_MAP)}", file=sys.stderr)
        return 2

    if args.from_snap:
        golden_img = Path(args.from_snap)
        default_user = BASE_MAP[args.base][1]
        if not golden_img.is_file():
            print(f"Snapshot image not found: {golden_img}", file=sys.stderr)
            return 1
    else:
        img_name, default_user = BASE_MAP[args.base]
        golden_img = GOLDEN_DIR / img_name
        if not golden_img.is_file():
            print(f"Golden image not found: {golden_img}", file=sys.stderr)
            return 1

    extra_ports: list[list[int]] = []
    for spec in (args.port or []):
        try:
            hp, gp = spec.split(":", 1)
            extra_ports.append([int(hp), int(gp)])
        except Exception:
            print(f"Invalid --port spec '{spec}' (expected HOST:GUEST)", file=sys.stderr)
            return 2

    vm_dir = INSTANCES_DIR / args.name
    if vm_dir.exists():
        print(f"VM '{args.name}' already exists at {vm_dir}", file=sys.stderr)
        return 1
    vm_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.monotonic()
    disk_path = vm_dir / "disk.qcow2"
    # Sub-second XFS CoW clone
    cp_res = subprocess.run(["cp", "--reflink=always", str(golden_img), str(disk_path)], text=True, capture_output=True)
    if cp_res.returncode != 0:
        shutil.copy2(golden_img, disk_path)
    os.chmod(disk_path, 0o664)
    clone_ms = (time.monotonic() - t0) * 1000.0

    if args.disk:
        subprocess.run(["qemu-img", "resize", str(disk_path), args.disk], check=True, capture_output=True)

    ssh_pubkey = find_ssh_pubkey()
    build_cloud_init_iso(vm_dir, args.name, default_user, ssh_pubkey)

    ssh_port = pick_free_port()
    meta: dict[str, Any] = {
        "name": args.name,
        "base": args.base,
        "user": default_user,
        "vcpus": args.vcpus,
        "ram_mb": args.ram,
        "disk_size": args.disk,
        "numa_node": args.numa,
        "ssh_port": ssh_port,
        "extra_ports": extra_ports,
        "created_at": utc_now(),
        "pid": None,
    }
    pid = launch_qemu(meta, vm_dir)
    meta["pid"] = pid
    (vm_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    print(
        json.dumps(
            {
                "ok": True,
                "name": args.name,
                "base": args.base,
                "pid": pid,
                "numa_node": args.numa,
                "vcpus": args.vcpus,
                "ram_mb": args.ram,
                "ssh_port": ssh_port,
                "cow_clone_ms": round(clone_ms, 2),
                "ssh_cmd": f"python3 /home/mknuteson/AI_OS/aios_lab.py ssh {args.name}",
            },
            indent=2,
        )
    )
    return 0


def load_vm(name: str) -> tuple[Path, dict[str, Any]]:
    vm_dir = INSTANCES_DIR / name
    meta_path = vm_dir / "meta.json"
    if not meta_path.is_file():
        raise FileNotFoundError(f"VM '{name}' not found")
    return vm_dir, json.loads(meta_path.read_text(encoding="utf-8"))


def list_vms() -> list[dict[str, Any]]:
    INSTANCES_DIR.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []
    for mp in sorted(INSTANCES_DIR.glob("*/meta.json")):
        m = json.loads(mp.read_text(encoding="utf-8"))
        alive = is_pid_alive(m.get("pid"))
        rows.append(
            {
                "name": m["name"],
                "base": m.get("base"),
                "state": "running" if alive else "stopped",
                "pid": m.get("pid") if alive else None,
                "ssh_port": m.get("ssh_port"),
                "vcpus": m.get("vcpus"),
                "ram_mb": m.get("ram_mb"),
                "numa_node": m.get("numa_node"),
                "mode": "systemd" if systemd_unit_for(m["name"]) else "direct",
            }
        )
    return rows


def cmd_list() -> int:
    rows = list_vms()
    if not rows:
        print("No VMs created yet.")
        return 0
    print(f"{'NAME':<16} {'BASE':<8} {'STATE':<10} {'PID':<8} {'SSH':<7} {'CPU/RAM':<12} {'NUMA':<7} {'MODE'}")
    for m in rows:
        pid_s = str(m["pid"] or "-") if m["state"] == "running" else "-"
        print(
            f"{m['name']:<16} {m['base']:<8} {m['state']:<10} {pid_s:<8} :{m['ssh_port']:<6} {m['vcpus']}T/{m['ram_mb']}M  node{m['numa_node']}   {m['mode']}"
        )
    return 0


def cmd_ssh(args: argparse.Namespace) -> int:
    _, meta = load_vm(args.name)
    priv = find_ssh_privkey()
    cmd = [
        "ssh",
        "-i",
        priv,
        "-p",
        str(meta["ssh_port"]),
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "ConnectTimeout=5",
    ]
    if args.remote_cmd:
        cmd += ["-o", "BatchMode=yes"]
    cmd += [f"{meta['user']}@127.0.0.1", *args.remote_cmd]
    return subprocess.call(cmd)


def cmd_stop(args: argparse.Namespace) -> int:
    unit = systemd_unit_for(args.name)
    if unit and not getattr(args, "direct", False):
        res = subprocess.run(["sudo", "-n", "/usr/local/bin/aios-ctl", "daemon", "stop", unit], text=True, capture_output=True)
        if res.returncode == 0:
            print(f"Stopped VM '{args.name}' via systemd ({unit})")
            return 0
    vm_dir, meta = load_vm(args.name)
    if is_pid_alive(meta.get("pid")):
        qmp_powerdown(vm_dir, timeout=20.0)
    stop_virtiofsd(vm_dir)
    meta["pid"] = None
    (vm_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(f"Stopped VM '{args.name}'")
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    unit = systemd_unit_for(args.name)
    if unit and not getattr(args, "direct", False):
        res = subprocess.run(["sudo", "-n", "/usr/local/bin/aios-ctl", "daemon", "start", unit], text=True, capture_output=True)
        if res.returncode == 0:
            print(f"Started VM '{args.name}' via systemd ({unit})")
            return 0
    vm_dir, meta = load_vm(args.name)
    if is_pid_alive(meta.get("pid")):
        print(f"VM '{args.name}' is already running (PID {meta['pid']})")
        return 0
    pid = launch_qemu(meta, vm_dir)
    meta["pid"] = pid
    (vm_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(f"Started VM '{args.name}' (PID {pid}, SSH :{meta['ssh_port']})")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """Run VM in foreground for systemd supervision (aios-vm-<name>.service under aios.slice)."""
    vm_dir, meta = load_vm(args.name)
    if is_pid_alive(meta.get("pid")):
        print(f"VM '{args.name}' already running (PID {meta['pid']})", file=sys.stderr)
        return 1
    qemu_cmd = build_qemu_cmd(meta, vm_dir, daemonize=False)
    proc = subprocess.Popen(qemu_cmd)
    meta["pid"] = proc.pid
    (vm_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    def _forward_stop(signum, _frame):
        if proc.poll() is None:
            proc.terminate()

    signal.signal(signal.SIGTERM, _forward_stop)
    signal.signal(signal.SIGINT, _forward_stop)
    try:
        rc = proc.wait()
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
        meta["pid"] = None
        (vm_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return 0 if rc in (0, -signal.SIGTERM, 143) else rc


def cmd_snap(args: argparse.Namespace) -> int:
    vm_dir, _ = load_vm(args.name)
    if not NAME_RE.match(args.snap_name):
        print(f"Invalid snapshot name: {args.snap_name}", file=sys.stderr)
        return 2
    snaps_dir = vm_dir / "snaps"
    snaps_dir.mkdir(exist_ok=True)
    dst = snaps_dir / f"{args.snap_name}.qcow2"
    subprocess.run(["cp", "--reflink=always", str(vm_dir / "disk.qcow2"), str(dst)], check=True)
    print(f"Created instant XFS CoW snapshot: {dst}")
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    vm_dir, meta = load_vm(args.name)
    if is_pid_alive(meta.get("pid")):
        print("Stop VM before rolling back disk.", file=sys.stderr)
        return 1
    src = vm_dir / "snaps" / f"{args.snap_name}.qcow2"
    if not src.is_file():
        print(f"Snapshot not found: {src}", file=sys.stderr)
        return 1
    subprocess.run(["cp", "--reflink=always", str(src), str(vm_dir / "disk.qcow2")], check=True)
    print(f"Rolled back '{args.name}' disk to snapshot '{args.snap_name}'")
    return 0


def cmd_destroy(args: argparse.Namespace) -> int:
    cmd_stop(args)
    vm_dir = INSTANCES_DIR / args.name
    shutil.rmtree(vm_dir, ignore_errors=True)
    print(f"Destroyed VM '{args.name}'")
    return 0


def cmd_docker_sandbox(args: argparse.Namespace) -> int:
    if not NAME_RE.match(args.name):
        print(f"Invalid container name: {args.name}", file=sys.stderr)
        return 2
    cmd = [
        "docker",
        "run",
        "--rm",
        "--name",
        f"aios-box-{args.name}",
        "--cpus",
        str(args.cpus),
        "--memory",
        args.memory,
        "--pids-limit",
        "512",
        "--security-opt",
        "no-new-privileges:true",
        args.image,
        "sh",
        "-c",
        args.cmd,
    ]
    return subprocess.call(cmd)


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS XFS CoW VM & Docker Sandbox Lab")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("images", help="List golden cloud-init qcow2 images")
    sub.add_parser("list", help="List VM instances")

    p_cr = sub.add_parser("create", help="Clone & boot a disposable CoW KVM VM")
    p_cr.add_argument("name")
    p_cr.add_argument("--base", choices=sorted(BASE_MAP), default="arch")
    p_cr.add_argument("--from-snap", default="", help="Clone from an existing qcow2 snapshot instead of .golden")
    p_cr.add_argument("--port", action="append", default=[], help="Extra localhost port forward HOST:GUEST (repeatable)")
    p_cr.add_argument("--vcpus", type=int, default=4)
    p_cr.add_argument("--ram", type=int, default=4096, help="RAM in MiB")
    p_cr.add_argument("--disk", default="20G", help="Virtual disk size (e.g. 20G)")
    p_cr.add_argument("--numa", type=int, default=1, help="NUMA node binding (default 1 = NVMe-local)")

    p_ssh = sub.add_parser("ssh", help="SSH into a running VM")
    p_ssh.add_argument("name")
    p_ssh.add_argument("remote_cmd", nargs="*")

    for act in ("start", "stop", "run", "destroy"):
        pa = sub.add_parser(act)
        pa.add_argument("name")
        if act in ("start", "stop"):
            pa.add_argument("--direct", action="store_true", help="Bypass systemd delegation")

    p_sn = sub.add_parser("snap", help="Create instant XFS reflink VM disk snapshot")
    p_sn.add_argument("name")
    p_sn.add_argument("snap_name")

    p_rb = sub.add_parser("rollback", help="Restore VM disk from XFS reflink snapshot")
    p_rb.add_argument("name")
    p_rb.add_argument("snap_name")

    p_dk = sub.add_parser("docker-sandbox", help="Run a resource-capped ephemeral Docker sandbox")
    p_dk.add_argument("name")
    p_dk.add_argument("--image", default="python:3.13-slim")
    p_dk.add_argument("--cpus", default="8")
    p_dk.add_argument("--memory", default="8g")
    p_dk.add_argument("--cmd", default="uname -a && python3 --version")

    args = p.parse_args()
    if args.cmd == "images":
        return cmd_images()
    if args.cmd == "list":
        return cmd_list()
    if args.cmd == "create":
        return cmd_create(args)
    if args.cmd == "ssh":
        return cmd_ssh(args)
    if args.cmd == "start":
        return cmd_start(args)
    if args.cmd == "stop":
        return cmd_stop(args)
    if args.cmd == "run":
        return cmd_run(args)
    if args.cmd == "snap":
        return cmd_snap(args)
    if args.cmd == "rollback":
        return cmd_rollback(args)
    if args.cmd == "destroy":
        return cmd_destroy(args)
    if args.cmd == "docker-sandbox":
        return cmd_docker_sandbox(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
