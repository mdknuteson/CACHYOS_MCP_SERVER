#!/usr/bin/env python3
"""
AI_OS System Knowledge Collector (Read-Only)
Discovers the full makeup of this CachyOS system and stores it in an
SQLite database optimized for fast AI-agent querying (indexed relational
tables + FTS5 unified search + pre-built views).
"""

from __future__ import annotations

import datetime
import grp
import hashlib
import json
import os
import pwd
import re
import shlex
import socket
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

DB_PATH = Path("/home/mknuteson/AI_OS/os_knowledge.db")
COLLECTOR_VERSION = "1.0.0"

# Strictly exclude virtual/pseudo filesystems, snapshot mirrors, and remote network mounts
SKIP_WALK_ROOTS = {
    "/proc",
    "/sys",
    "/dev",
    "/run",
    "/tmp",
    "/.snapshots",
    "/home/mknuteson/GoogleDrive",
}

# Directories whose deep contents shouldn't be expanded into filesystem_tree
PRUNE_DIR_NAMES = {
    ".cache",
    "__pycache__",
    "node_modules",
    ".git",
    "Trash",
    ".nv",
    "Cache",
    "Code Cache",
    "GPUCache",
    "CachedData",
    "Service Worker",
    "IndexedDB",
    "Local Storage",
}

# Sensitive filenames/patterns whose contents must NEVER be ingested
SENSITIVE_PATH_PATTERNS = [
    re.compile(r"(?i)(^|/)(shadow|gshadow|sudoers|passwd-|\.ssh|\.gnupg|\.pki|\.netrc|\.git-credentials)"),
    re.compile(r"(?i)(secret|token|password|passwd|credential|private|keytab|wallet|keyring|cookie)"),
    re.compile(r"(?i)\.(key|pem|p12|pfx|kdbx|jks|ovpn|env)$"),
    re.compile(r"(?i)(rclone\.conf|system-connections|wg\d*\.conf|id_rsa|id_ed25519|id_ecdsa)"),
]

SENSITIVE_LINE_RE = re.compile(
    r"(?i)^(\s*(?:export\s+)?[\w.-]*(?:password|passwd|secret|token|api[_-]?key|private[_-]?key|client_secret|auth[_-]?key)[\w.-]*\s*[:=]\s*)(.+)$"
)


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def run_cmd(cmd: list[str], timeout: int = 20) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            errors="replace",
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", f"command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s: {' '.join(cmd)}"
    except Exception as e:
        return 1, "", str(e)


def safe_read_text(path: Path, max_bytes: int = 131072) -> tuple[str | None, bool, str | None]:
    """Read text file safely, redacting inline secret lines. Returns (content, truncated, error)."""
    p_str = str(path)
    for pat in SENSITIVE_PATH_PATTERNS:
        if pat.search(p_str):
            return None, False, "skipped: sensitive path pattern"
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode):
            return None, False, "not a regular file"
        with path.open("rb") as f:
            raw = f.read(max_bytes + 1)
        truncated = len(raw) > max_bytes
        if truncated:
            raw = raw[:max_bytes]
        if b"\x00" in raw[:4096]:
            return None, False, "binary file"
        text = raw.decode("utf-8", errors="replace")
        redacted_lines = []
        for line in text.splitlines():
            m = SENSITIVE_LINE_RE.match(line)
            if m:
                redacted_lines.append(f"{m.group(1)}<REDACTED>")
            else:
                redacted_lines.append(line)
        return "\n".join(redacted_lines), truncated, None
    except PermissionError:
        return None, False, "permission denied"
    except Exception as e:
        return None, False, str(e)


SCHEMA_SQL = """
PRAGMA page_size = 8192;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA temp_store = MEMORY;
PRAGMA foreign_keys = OFF;

DROP VIEW IF EXISTS v_overview;
DROP VIEW IF EXISTS v_explicit_packages;
DROP VIEW IF EXISTS v_aur_packages;
DROP VIEW IF EXISTS v_active_services;
DROP VIEW IF EXISTS v_failed_units;
DROP VIEW IF EXISTS v_listening_ports;
DROP VIEW IF EXISTS v_storage_summary;
DROP VIEW IF EXISTS v_access_gaps;

DROP TABLE IF EXISTS fts_index;
DROP TABLE IF EXISTS snapshots;
DROP TABLE IF EXISTS kv_facts;
DROP TABLE IF EXISTS hardware_devices;
DROP TABLE IF EXISTS storage_topology;
DROP TABLE IF EXISTS mounts;
DROP TABLE IF EXISTS btrfs_info;
DROP TABLE IF EXISTS packages;
DROP TABLE IF EXISTS package_files;
DROP TABLE IF EXISTS package_history;
DROP TABLE IF EXISTS systemd_units;
DROP TABLE IF EXISTS network_interfaces;
DROP TABLE IF EXISTS network_sockets;
DROP TABLE IF EXISTS running_processes;
DROP TABLE IF EXISTS kernel_modules;
DROP TABLE IF EXISTS sysctls;
DROP TABLE IF EXISTS users;
DROP TABLE IF EXISTS groups;
DROP TABLE IF EXISTS executables;
DROP TABLE IF EXISTS desktop_apps;
DROP TABLE IF EXISTS config_files;
DROP TABLE IF EXISTS filesystem_tree;
DROP TABLE IF EXISTS access_gaps;

CREATE TABLE snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    captured_at TEXT NOT NULL,
    hostname TEXT,
    kernel_release TEXT,
    os_pretty TEXT,
    collector_version TEXT,
    duration_seconds REAL,
    notes TEXT
);

CREATE TABLE kv_facts (
    category TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT,
    value_json TEXT,
    source TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (category, key)
);

CREATE TABLE hardware_devices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bus TEXT NOT NULL,
    device_id TEXT,
    vendor TEXT,
    model TEXT,
    device_class TEXT,
    driver TEXT,
    kernel_module TEXT,
    sysfs_path TEXT,
    details_json TEXT
);

CREATE TABLE storage_topology (
    name TEXT PRIMARY KEY,
    kname TEXT,
    parent TEXT,
    type TEXT,
    size_bytes INTEGER,
    fstype TEXT,
    uuid TEXT,
    label TEXT,
    mountpoints_json TEXT,
    model TEXT,
    serial TEXT,
    tran TEXT,
    rota INTEGER,
    sched TEXT,
    details_json TEXT
);

CREATE TABLE mounts (
    target TEXT PRIMARY KEY,
    source TEXT,
    fstype TEXT,
    options TEXT,
    subvol TEXT,
    size_bytes INTEGER,
    used_bytes INTEGER,
    avail_bytes INTEGER,
    use_pct REAL
);

CREATE TABLE btrfs_info (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mountpoint TEXT,
    section TEXT,
    raw_text TEXT,
    parsed_json TEXT
);

CREATE TABLE packages (
    name TEXT PRIMARY KEY,
    pkg_manager TEXT NOT NULL DEFAULT 'pacman',
    version TEXT,
    repo TEXT,
    install_reason TEXT,
    is_foreign INTEGER NOT NULL DEFAULT 0,
    installed_size_bytes INTEGER,
    build_date TEXT,
    install_date TEXT,
    description TEXT,
    url TEXT,
    groups_json TEXT,
    depends_json TEXT,
    optdepends_json TEXT
);

CREATE TABLE package_files (
    pkg_name TEXT NOT NULL,
    path TEXT NOT NULL,
    basename TEXT NOT NULL,
    is_dir INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE package_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT,
    action TEXT,
    pkg_name TEXT,
    detail TEXT
);

CREATE TABLE systemd_units (
    scope TEXT NOT NULL,
    unit TEXT NOT NULL,
    unit_type TEXT,
    load_state TEXT,
    active_state TEXT,
    sub_state TEXT,
    enabled_state TEXT,
    preset TEXT,
    description TEXT,
    fragment_path TEXT,
    PRIMARY KEY (scope, unit)
);

CREATE TABLE network_interfaces (
    name TEXT PRIMARY KEY,
    operstate TEXT,
    mac TEXT,
    mtu INTEGER,
    driver TEXT,
    ipv4_json TEXT,
    ipv6_json TEXT,
    details_json TEXT
);

CREATE TABLE network_sockets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proto TEXT,
    state TEXT,
    local_addr TEXT,
    local_port INTEGER,
    peer_addr TEXT,
    peer_port INTEGER,
    process TEXT,
    pid INTEGER
);

CREATE TABLE running_processes (
    pid INTEGER PRIMARY KEY,
    ppid INTEGER,
    user TEXT,
    comm TEXT,
    cmdline TEXT,
    rss_kb INTEGER,
    cpu_pct REAL,
    state TEXT
);

CREATE TABLE kernel_modules (
    name TEXT PRIMARY KEY,
    size_bytes INTEGER,
    used_by_count INTEGER,
    used_by_json TEXT
);

CREATE TABLE sysctls (
    key TEXT PRIMARY KEY,
    domain TEXT NOT NULL,
    value TEXT
);

CREATE TABLE users (
    username TEXT PRIMARY KEY,
    uid INTEGER,
    gid INTEGER,
    gecos TEXT,
    home TEXT,
    shell TEXT,
    groups_json TEXT
);

CREATE TABLE groups (
    groupname TEXT PRIMARY KEY,
    gid INTEGER,
    members_json TEXT
);

CREATE TABLE executables (
    name TEXT NOT NULL,
    path TEXT PRIMARY KEY,
    pkg_name TEXT,
    is_symlink INTEGER NOT NULL DEFAULT 0,
    target TEXT,
    source_dir TEXT
);

CREATE TABLE desktop_apps (
    desktop_file TEXT PRIMARY KEY,
    name TEXT,
    generic_name TEXT,
    exec_cmd TEXT,
    categories TEXT,
    comment TEXT,
    no_display INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE config_files (
    path TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    size_bytes INTEGER,
    mtime TEXT,
    sha256 TEXT,
    content TEXT,
    truncated INTEGER NOT NULL DEFAULT 0,
    redacted_reason TEXT
);

CREATE TABLE filesystem_tree (
    path TEXT PRIMARY KEY,
    parent_path TEXT,
    name TEXT,
    entry_type TEXT,
    size_bytes INTEGER,
    mode TEXT,
    owner TEXT,
    group_name TEXT,
    mtime TEXT,
    target_if_symlink TEXT,
    fs_root TEXT,
    depth INTEGER,
    readable INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE access_gaps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL,
    target TEXT NOT NULL,
    reason TEXT,
    suggested_sudo_cmd TEXT
);

CREATE VIRTUAL TABLE fts_index USING fts5(
    entity_type,
    entity_id,
    title,
    body,
    tokenize="unicode61 tokenchars '-_./:'"
);

-- Performance indexes
CREATE INDEX idx_hw_bus ON hardware_devices(bus);
CREATE INDEX idx_hw_class ON hardware_devices(device_class);
CREATE INDEX idx_pkg_reason ON packages(install_reason, is_foreign);
CREATE INDEX idx_pkg_repo ON packages(repo);
CREATE INDEX idx_pkgfiles_pkg ON package_files(pkg_name);
CREATE INDEX idx_pkgfiles_path ON package_files(path);
CREATE INDEX idx_pkgfiles_base ON package_files(basename);
CREATE INDEX idx_pkghist_pkg ON package_history(pkg_name);
CREATE INDEX idx_systemd_state ON systemd_units(scope, active_state, enabled_state);
CREATE INDEX idx_systemd_type ON systemd_units(unit_type);
CREATE INDEX idx_sockets_port ON network_sockets(proto, local_port);
CREATE INDEX idx_procs_comm ON running_processes(comm);
CREATE INDEX idx_sysctls_domain ON sysctls(domain);
CREATE INDEX idx_exec_name ON executables(name);
CREATE INDEX idx_cfg_cat ON config_files(category);
CREATE INDEX idx_fstree_parent ON filesystem_tree(parent_path);
CREATE INDEX idx_fstree_root ON filesystem_tree(fs_root, depth);
CREATE INDEX idx_fstree_name ON filesystem_tree(name);

-- Convenience Views
CREATE VIEW v_overview AS
SELECT category, key, value FROM kv_facts ORDER BY category, key;

CREATE VIEW v_explicit_packages AS
SELECT name, version, repo, is_foreign, ROUND(installed_size_bytes/1048576.0, 2) AS size_mb, description
FROM packages WHERE install_reason = 'explicit' ORDER BY name;

CREATE VIEW v_aur_packages AS
SELECT name, version, install_reason, ROUND(installed_size_bytes/1048576.0, 2) AS size_mb, description
FROM packages WHERE is_foreign = 1 ORDER BY name;

CREATE VIEW v_active_services AS
SELECT scope, unit, active_state, sub_state, enabled_state, description
FROM systemd_units WHERE active_state = 'active' AND unit_type IN ('service', 'timer', 'socket')
ORDER BY scope, unit_type, unit;

CREATE VIEW v_failed_units AS
SELECT scope, unit, load_state, active_state, sub_state, description
FROM systemd_units WHERE active_state = 'failed' OR load_state = 'error';

CREATE VIEW v_listening_ports AS
SELECT proto, local_addr, local_port, process, pid
FROM network_sockets WHERE state IN ('LISTEN', 'UNCONN') ORDER BY proto, local_port;

CREATE VIEW v_storage_summary AS
SELECT target, source, fstype, subvol,
       ROUND(size_bytes/1073741824.0, 2) AS size_gib,
       ROUND(used_bytes/1073741824.0, 2) AS used_gib,
       ROUND(avail_bytes/1073741824.0, 2) AS avail_gib,
       use_pct
FROM mounts WHERE fstype NOT IN ('proc','sysfs','devtmpfs','devpts','cgroup2','pstore','bpf','tracefs','debugfs','securityfs','hugetlbfs','mqueue','configfs','autofs','fusectl','ramfs','efivarfs')
ORDER BY target;

CREATE VIEW v_access_gaps AS
SELECT category, target, reason, suggested_sudo_cmd FROM access_gaps ORDER BY category, target;
"""


class Collector:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.now = utc_now()
        self.uid_cache: dict[int, str] = {}
        self.gid_cache: dict[int, str] = {}
        self.file_to_pkg: dict[str, str] = {}
        self.gaps_seen: set[tuple[str, str]] = set()

    def kv(self, category: str, key: str, value: Any, value_json: Any = None, source: str = "") -> None:
        v_str = None if value is None else str(value)
        j_str = None if value_json is None else json.dumps(value_json, default=str)
        self.conn.execute(
            "INSERT OR REPLACE INTO kv_facts(category, key, value, value_json, source, updated_at) VALUES (?,?,?,?,?,?)",
            (category, key, v_str, j_str, source, self.now),
        )

    def add_gap(self, category: str, target: str, reason: str, suggested_sudo_cmd: str = "") -> None:
        k = (category, target)
        if k in self.gaps_seen:
            return
        self.gaps_seen.add(k)
        self.conn.execute(
            "INSERT INTO access_gaps(category, target, reason, suggested_sudo_cmd) VALUES (?,?,?,?)",
            (category, target, reason, suggested_sudo_cmd),
        )

    def uid_name(self, uid: int) -> str:
        if uid not in self.uid_cache:
            try:
                self.uid_cache[uid] = pwd.getpwuid(uid).pw_name
            except KeyError:
                self.uid_cache[uid] = str(uid)
        return self.uid_cache[uid]

    def gid_name(self, gid: int) -> str:
        if gid not in self.gid_cache:
            try:
                self.gid_cache[gid] = grp.getgrgid(gid).gr_name
            except KeyError:
                self.gid_cache[gid] = str(gid)
        return self.gid_cache[gid]

    # 1. Core OS, Host, DMI, Kernel, Boot, Security
    def collect_core_os(self) -> tuple[str, str, str]:
        hostname = socket.gethostname()
        uname = os.uname()
        self.kv("host", "hostname", hostname, source="socket")
        self.kv("kernel", "sysname", uname.sysname, source="uname")
        self.kv("kernel", "release", uname.release, source="uname")
        self.kv("kernel", "version", uname.version, source="uname")
        self.kv("kernel", "machine", uname.machine, source="uname")

        os_pretty = "CachyOS"
        if Path("/etc/os-release").exists():
            os_rel = {}
            for line in Path("/etc/os-release").read_text(errors="replace").splitlines():
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    os_rel[k.strip()] = v.strip().strip('"')
            os_pretty = os_rel.get("PRETTY_NAME", os_pretty)
            self.kv("os", "os_release", os_pretty, value_json=os_rel, source="/etc/os-release")

        if Path("/proc/cmdline").exists():
            self.kv("boot", "kernel_cmdline", Path("/proc/cmdline").read_text().strip(), source="/proc/cmdline")

        if Path("/proc/uptime").exists():
            up = Path("/proc/uptime").read_text().split()[0]
            self.kv("host", "uptime_seconds", up, source="/proc/uptime")

        rc, out, _ = run_cmd(["hostnamectl", "--json=short"])
        if rc == 0 and out.strip():
            try:
                hj = json.loads(out)
                self.kv("host", "hostnamectl", hj.get("HardwareModel", hostname), value_json=hj, source="hostnamectl")
            except Exception:
                pass

        # DMI fields from sysfs
        dmi_dir = Path("/sys/class/dmi/id")
        if dmi_dir.exists():
            dmi = {}
            for p in sorted(dmi_dir.iterdir()):
                if p.is_file():
                    try:
                        dmi[p.name] = p.read_text(errors="replace").strip()
                    except PermissionError:
                        self.add_gap("hardware_dmi", str(p), "permission denied (root-only DMI field)", "sudo dmidecode")
                    except Exception:
                        pass
            self.kv("hardware", "dmi", f"{dmi.get('sys_vendor','')} {dmi.get('product_name','')}".strip(), value_json=dmi, source="/sys/class/dmi/id")

        # Bootloader / UEFI / Secure Boot / LSM / sched_ext
        self.kv("boot", "uefi_present", Path("/sys/firmware/efi").exists(), source="/sys/firmware/efi")
        lsm_p = Path("/sys/kernel/security/lsm")
        if lsm_p.exists():
            self.kv("security", "lsm", lsm_p.read_text().strip(), source=str(lsm_p))
        scx_state = Path("/sys/kernel/sched_ext/state")
        if scx_state.exists():
            state = scx_state.read_text().strip()
            ops_p = Path("/sys/kernel/sched_ext/root/ops")
            ops = ops_p.read_text().strip() if ops_p.exists() else ""
            self.kv("kernel", "sched_ext", f"{state} ({ops})" if ops else state, {"state": state, "ops": ops}, source="/sys/kernel/sched_ext")

        # Boot timing
        rc, out, _ = run_cmd(["systemd-analyze"])
        if rc == 0:
            self.kv("boot", "systemd_analyze", out.strip().splitlines()[0] if out.strip() else "", {"raw": out.strip()}, source="systemd-analyze")
        rc, out, _ = run_cmd(["systemd-analyze", "blame", "--no-pager"])
        if rc == 0:
            top_blame = [l.strip() for l in out.splitlines()[:25] if l.strip()]
            self.kv("boot", "systemd_blame_top25", f"{len(top_blame)} units", top_blame, source="systemd-analyze blame")

        # Desktop & Session environment
        env_keys = [
            "DESKTOP_SESSION", "XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP", "XDG_SESSION_TYPE",
            "WAYLAND_DISPLAY", "DISPLAY", "SHELL", "LANG", "PATH", "XDG_CONFIG_DIRS", "XDG_DATA_DIRS",
            "QT_WAYLAND_RECONNECT", "GTK_MODULES", "EDITOR", "VISUAL", "TERM",
        ]
        env_map = {k: os.environ.get(k) for k in env_keys if k in os.environ}
        self.kv("session", "desktop", os.environ.get("XDG_CURRENT_DESKTOP", "unknown"), value_json=env_map, source="env")
        for tool in ["fish", "zsh", "bash", "python3", "node", "deno", "gcc", "clang", "git", "rclone", "docker", "podman", "virsh", "ollama", "uv", "duckdb"]:
            rc, out, _ = run_cmd([tool, "--version"], timeout=5)
            if rc == 0 and out.strip():
                self.kv("toolchains", tool, out.strip().splitlines()[0][:200], source=f"{tool} --version")
        # Query GUI desktop versions via pacman instead of spawning Qt GUI binaries headless (avoids Qt QPA SIGABRT)
        for gui_pkg, label in [("plasma-workspace", "plasmashell"), ("kwin", "kwin_wayland")]:
            rc, out, _ = run_cmd(["pacman", "-Q", gui_pkg], timeout=5)
            if rc == 0 and out.strip():
                self.kv("toolchains", label, out.strip(), source=f"pacman -Q {gui_pkg}")

        # Virtualization & IOMMU
        self.kv("virtualization", "kvm_device_present", Path("/dev/kvm").exists(), source="/dev/kvm")
        iommu_dir = Path("/sys/kernel/iommu_groups")
        iommu_groups = len(list(iommu_dir.iterdir())) if iommu_dir.exists() else 0
        self.kv("virtualization", "iommu_group_count", iommu_groups, source="/sys/kernel/iommu_groups")

        # Check root-only commands we know would give extra depth if user wants
        self.add_gap("hardware", "dmidecode", "requires root for full SMBIOS/RAM DIMM tables", "sudo dmidecode -t memory -t bios -t system")
        self.add_gap("security", "ufw status", "requires root to inspect active firewall rules", "sudo ufw status verbose")
        self.add_gap("boot", "/boot", "mounted with umask=0077 (root-only); hides limine.conf & kernel images", "sudo ls -la /boot && sudo cat /boot/limine.conf")
        self.add_gap("storage", "btrfs subvolumes & snapshots", "requires root for btrfs subvolume list and snapper list", "sudo btrfs subvolume list / && sudo snapper list")
        self.add_gap("storage", "SMART disk health", "requires root to query NVMe/SAS SMART health", "sudo smartctl --scan")

        return hostname, uname.release, os_pretty

    # 2. Hardware: CPU, NUMA, Memory, ZRAM, GPU, PCI, USB, DRM, Audio, Sensors
    def collect_hardware(self) -> None:
        # CPU
        rc, out, _ = run_cmd(["lscpu", "-J"])
        if rc == 0:
            try:
                data = json.loads(out)
                cpu_kv = {item["field"].rstrip(":"): item["data"] for item in data.get("lscpu", [])}
                self.kv("hardware", "cpu_model", cpu_kv.get("Model name", ""), value_json=cpu_kv, source="lscpu -J")
                self.kv("hardware", "cpu_threads", cpu_kv.get("CPU(s)", ""), source="lscpu -J")
                self.kv("hardware", "cpu_sockets", cpu_kv.get("Socket(s)", ""), source="lscpu -J")
                self.kv("hardware", "numa_nodes", cpu_kv.get("NUMA node(s)", ""), source="lscpu -J")
            except Exception:
                pass

        # CPU frequency & scaling governor
        cpufreq_dir = Path("/sys/devices/system/cpu/cpu0/cpufreq")
        if cpufreq_dir.exists():
            cf = {}
            for fn in ["scaling_driver", "scaling_governor", "scaling_available_governors", "energy_performance_preference", "cpuinfo_min_freq", "cpuinfo_max_freq"]:
                p = cpufreq_dir / fn
                if p.exists():
                    try:
                        cf[fn] = p.read_text().strip()
                    except Exception:
                        pass
            self.kv("hardware", "cpu_cpufreq", cf.get("scaling_governor", ""), value_json=cf, source=str(cpufreq_dir))

        # NUMA nodes
        numa_root = Path("/sys/devices/system/node")
        if numa_root.exists():
            for nd in sorted(numa_root.glob("node[0-9]*")):
                cpulist = (nd / "cpulist").read_text().strip() if (nd / "cpulist").exists() else ""
                mem_lines = (nd / "meminfo").read_text(errors="replace").splitlines() if (nd / "meminfo").exists() else []
                mem_map = {}
                for l in mem_lines[:10]:
                    parts = l.split(":")
                    if len(parts) == 2:
                        mem_map[parts[0].strip()] = parts[1].strip()
                self.conn.execute(
                    "INSERT INTO hardware_devices(bus, device_id, vendor, model, device_class, sysfs_path, details_json) VALUES (?,?,?,?,?,?,?)",
                    ("cpu_numa", nd.name, "Intel", f"NUMA {nd.name} CPUs {cpulist}", "NUMA Node", str(nd), json.dumps({"cpulist": cpulist, "meminfo": mem_map})),
                )

        # Memory & ZRAM
        if Path("/proc/meminfo").exists():
            mem = {}
            for line in Path("/proc/meminfo").read_text().splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    mem[k.strip()] = v.strip()
            self.kv("hardware", "memory_total", mem.get("MemTotal", ""), value_json=mem, source="/proc/meminfo")

        rc, out, _ = run_cmd(["zramctl", "--json", "--bytes"])
        if rc == 0 and out.strip():
            try:
                zj = json.loads(out)
                self.kv("hardware", "zram", f"{len(zj.get('blockdevices', []))} device(s)", value_json=zj, source="zramctl")
            except Exception:
                pass

        # GPU (NVIDIA + Vulkan + OpenCL + DRM)
        rc, out, _ = run_cmd([
            "nvidia-smi",
            "--query-gpu=index,name,pci.bus_id,driver_version,memory.total,memory.used,memory.free,temperature.gpu,power.draw,power.limit,pstate,compute_cap,vbios_version",
            "--format=csv,noheader",
        ])
        if rc == 0 and out.strip():
            gpus = []
            for line in out.strip().splitlines():
                cols = [c.strip() for c in line.split(",")]
                if len(cols) >= 13:
                    g = {
                        "index": cols[0], "name": cols[1], "pci_bus_id": cols[2],
                        "driver_version": cols[3], "memory_total": cols[4],
                        "memory_used": cols[5], "memory_free": cols[6],
                        "temperature_c": cols[7], "power_draw": cols[8],
                        "power_limit": cols[9], "pstate": cols[10],
                        "compute_cap": cols[11], "vbios_version": cols[12],
                    }
                    gpus.append(g)
                    self.conn.execute(
                        "INSERT INTO hardware_devices(bus, device_id, vendor, model, device_class, driver, details_json) VALUES (?,?,?,?,?,?,?)",
                        ("gpu", g["pci_bus_id"], "NVIDIA", g["name"], "GPU", f"nvidia {g['driver_version']}", json.dumps(g)),
                    )
            if gpus:
                self.kv("hardware", "gpu_nvidia", f"{gpus[0]['name']} ({gpus[0]['memory_total']}, driver {gpus[0]['driver_version']})", value_json=gpus, source="nvidia-smi")

        # Skip vulkaninfo --summary by default: on GTX 960 / headless refresh it aborts and logs systemd-coredump noise.
        # Full GPU telemetry is already captured via nvidia-smi above; opt in with AIOS_PROBE_VULKAN=1 if ever needed.
        if os.environ.get("AIOS_PROBE_VULKAN") == "1" and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            rc, out, _ = run_cmd(["vulkaninfo", "--summary"], timeout=10)
            if rc == 0 and out.strip():
                self.kv("graphics", "vulkan_summary", "available", {"raw": out.strip()[:4000]}, source="vulkaninfo --summary")
        rc, out, _ = run_cmd(["clinfo", "-l"], timeout=10)
        if rc == 0 and out.strip():
            self.kv("graphics", "opencl_devices", out.strip().replace("\n", " | "), {"raw": out.strip()}, source="clinfo -l")

        # DRM displays
        drm_dir = Path("/sys/class/drm")
        if drm_dir.exists():
            for conn_dir in sorted(drm_dir.glob("card*-*")):
                status_p = conn_dir / "status"
                if status_p.exists():
                    st = status_p.read_text(errors="replace").strip()
                    modes_p = conn_dir / "modes"
                    modes = modes_p.read_text(errors="replace").splitlines()[:15] if modes_p.exists() else []
                    enabled_p = conn_dir / "enabled"
                    enabled = enabled_p.read_text(errors="replace").strip() if enabled_p.exists() else ""
                    self.conn.execute(
                        "INSERT INTO hardware_devices(bus, device_id, vendor, model, device_class, sysfs_path, details_json) VALUES (?,?,?,?,?,?,?)",
                        ("drm", conn_dir.name, "", f"{conn_dir.name} ({st})", "Display Connector", str(conn_dir), json.dumps({"status": st, "enabled": enabled, "modes": modes})),
                    )

        # PCI devices via lspci -vmmnnk
        rc, out, _ = run_cmd(["lspci", "-vmmnnk"])
        if rc == 0:
            blocks = out.strip().split("\n\n")
            for blk in blocks:
                info: dict[str, Any] = {}
                modules = []
                for line in blk.splitlines():
                    if ":\t" in line:
                        k, v = line.split(":\t", 1)
                        if k == "Module":
                            modules.append(v.strip())
                        else:
                            info[k.strip()] = v.strip()
                if modules:
                    info["Modules"] = modules
                slot = info.get("Slot", "")
                if not slot:
                    continue
                self.conn.execute(
                    "INSERT INTO hardware_devices(bus, device_id, vendor, model, device_class, driver, kernel_module, sysfs_path, details_json) VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        "pci",
                        slot,
                        info.get("Vendor", ""),
                        info.get("Device", ""),
                        info.get("Class", ""),
                        info.get("Driver", ""),
                        ",".join(modules),
                        f"/sys/bus/pci/devices/0000:{slot}" if ":" in slot and len(slot) <= 7 else "",
                        json.dumps(info),
                    ),
                )

        # USB devices via lsusb
        rc, out, _ = run_cmd(["lsusb"])
        if rc == 0:
            usb_re = re.compile(r"^Bus (\d+) Device (\d+): ID ([0-9a-fA-F:]+)\s*(.*)$")
            for line in out.splitlines():
                m = usb_re.match(line.strip())
                if m:
                    bus, dev, usbid, desc = m.groups()
                    self.conn.execute(
                        "INSERT INTO hardware_devices(bus, device_id, vendor, model, device_class, details_json) VALUES (?,?,?,?,?,?)",
                        ("usb", f"{bus}:{dev} ({usbid})", usbid.split(":")[0], desc.strip() or usbid, "USB Device", json.dumps({"bus": bus, "device": dev, "usb_id": usbid, "description": desc.strip()})),
                    )

        # Sensors
        rc, out, _ = run_cmd(["sensors", "-j"])
        if rc == 0 and out.strip():
            try:
                sj = json.loads(out)
                self.kv("hardware", "sensors", f"{len(sj)} sensor chips", value_json=sj, source="sensors -j")
                for chip, vals in sj.items():
                    self.conn.execute(
                        "INSERT INTO hardware_devices(bus, device_id, model, device_class, details_json) VALUES (?,?,?,?,?)",
                        ("hwmon", chip, chip, "Sensor", json.dumps(vals)),
                    )
            except Exception:
                pass

        # Audio / PipeWire / PulseAudio
        rc, out, _ = run_cmd(["wpctl", "status"])
        if rc == 0 and out.strip():
            self.kv("audio", "pipewire_wpctl", "PipeWire/WirePlumber active", {"raw": out}, source="wpctl status")
        rc, out, _ = run_cmd(["pactl", "info"])
        if rc == 0 and out.strip():
            pa = {}
            for l in out.splitlines():
                if ":" in l:
                    k, v = l.split(":", 1)
                    pa[k.strip()] = v.strip()
            self.kv("audio", "pulse_server", f"{pa.get('Server Name','')} {pa.get('Server Version','')}".strip(), value_json=pa, source="pactl info")

    # 3. Storage, Mounts, Btrfs
    def collect_storage(self) -> None:
        rc, out, _ = run_cmd(["lsblk", "-J", "-b", "-o", "NAME,KNAME,PKNAME,TYPE,SIZE,FSTYPE,UUID,LABEL,MOUNTPOINTS,MODEL,SERIAL,TRAN,ROTA,SCHED,PARTLABEL,FSAVAIL,FSUSE%"])
        if rc == 0 and out.strip():
            try:
                data = json.loads(out)

                def walk_dev(dev: dict[str, Any], parent: str | None = None) -> None:
                    name = dev.get("name")
                    if name:
                        mps = [m for m in (dev.get("mountpoints") or []) if m]
                        self.conn.execute(
                            """INSERT OR REPLACE INTO storage_topology
                               (name, kname, parent, type, size_bytes, fstype, uuid, label, mountpoints_json, model, serial, tran, rota, sched, details_json)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (
                                name,
                                dev.get("kname"),
                                dev.get("pkname") or parent,
                                dev.get("type"),
                                dev.get("size"),
                                dev.get("fstype"),
                                dev.get("uuid"),
                                dev.get("label"),
                                json.dumps(mps),
                                (dev.get("model") or "").strip(),
                                (dev.get("serial") or "").strip(),
                                dev.get("tran"),
                                1 if dev.get("rota") else 0,
                                dev.get("sched"),
                                json.dumps({k: v for k, v in dev.items() if k != "children"}),
                            ),
                        )
                    for ch in dev.get("children") or []:
                        walk_dev(ch, name)

                for d in data.get("blockdevices", []):
                    walk_dev(d)
            except Exception as e:
                self.kv("errors", "lsblk_parse", str(e), source="lsblk")

        # df usage map
        df_map: dict[str, tuple[int, int, int, float]] = {}
        rc, out, _ = run_cmd(["df", "-B1", "--output=target,size,used,avail,pcent"])
        if rc == 0:
            for line in out.splitlines()[1:]:
                parts = line.split()
                if len(parts) >= 5:
                    target = parts[0]
                    try:
                        sz = int(parts[1])
                        used = int(parts[2])
                        avail = int(parts[3])
                        pct = float(parts[4].rstrip("%")) if parts[4].rstrip("%").replace(".", "", 1).isdigit() else 0.0
                        df_map[target] = (sz, used, avail, pct)
                    except ValueError:
                        pass

        # findmnt
        rc, out, _ = run_cmd(["findmnt", "-J", "-l"])
        btrfs_mounts = set()
        if rc == 0 and out.strip():
            try:
                fm = json.loads(out)
                for fs in fm.get("filesystems", []):
                    target = fs.get("target", "")
                    source = fs.get("source", "")
                    fstype = fs.get("fstype", "")
                    opts = fs.get("options", "")
                    subvol = ""
                    m = re.search(r"subvol=([^,]+)", opts)
                    if m:
                        subvol = m.group(1)
                    sz, used, avail, pct = df_map.get(target, (None, None, None, None))
                    self.conn.execute(
                        "INSERT OR REPLACE INTO mounts(target, source, fstype, options, subvol, size_bytes, used_bytes, avail_bytes, use_pct) VALUES (?,?,?,?,?,?,?,?,?)",
                        (target, source, fstype, opts, subvol, sz, used, avail, pct),
                    )
                    if fstype == "btrfs" and target in ("/", "/mnt/sas3008"):
                        btrfs_mounts.add(target)
            except Exception as e:
                self.kv("errors", "findmnt_parse", str(e), source="findmnt")

        # Btrfs info
        rc, out, err = run_cmd(["btrfs", "filesystem", "show"])
        self.conn.execute(
            "INSERT INTO btrfs_info(mountpoint, section, raw_text) VALUES (?,?,?)",
            ("*", "filesystem_show", (out + "\n" + err).strip()),
        )
        for mp in sorted(btrfs_mounts):
            rc, out, err = run_cmd(["btrfs", "filesystem", "df", mp])
            self.conn.execute(
                "INSERT INTO btrfs_info(mountpoint, section, raw_text) VALUES (?,?,?)",
                (mp, "filesystem_df", (out or err).strip()),
            )

    # 4. Packages (pacman, AUR, flatpak, pacman history, package files)
    def collect_packages(self) -> None:
        # Map package -> repo from sync DB
        pkg_repo: dict[str, str] = {}
        rc, out, _ = run_cmd(["pacman", "-Sl"], timeout=15)
        if rc == 0:
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 4 and parts[3] == "[installed]":
                    pkg_repo[parts[1]] = parts[0]
                elif len(parts) >= 2 and parts[1] not in pkg_repo:
                    # fallback only if installed check had version diff
                    if "[installed" in line:
                        pkg_repo[parts[1]] = parts[0]

        foreign_set: set[str] = set()
        rc, out, _ = run_cmd(["pacman", "-Qmq"])
        if rc == 0:
            foreign_set = {l.strip() for l in out.splitlines() if l.strip()}

        explicit_set: set[str] = set()
        rc, out, _ = run_cmd(["pacman", "-Qeq"])
        if rc == 0:
            explicit_set = {l.strip() for l in out.splitlines() if l.strip()}

        def parse_size(s: str) -> int:
            m = re.match(r"([\d.]+)\s*(\w+)", s.strip())
            if not m:
                return 0
            val = float(m.group(1))
            unit = m.group(2).lower()
            mult = {"b": 1, "kib": 1024, "mib": 1024**2, "gib": 1024**3, "kb": 1000, "mb": 1000**2, "gb": 1000**3}.get(unit, 1)
            return int(val * mult)

        rc, out, _ = run_cmd(["pacman", "-Qi"], timeout=30)
        pkg_rows = []
        if rc == 0:
            current: dict[str, str] = {}
            last_key = ""
            for line in out.splitlines():
                if not line.strip():
                    if current.get("Name"):
                        name = current["Name"]
                        is_f = 1 if name in foreign_set else 0
                        repo = "AUR/foreign" if is_f else pkg_repo.get(name, "unknown")
                        reason = "explicit" if name in explicit_set else "dependency"
                        groups = [] if current.get("Groups", "None") == "None" else current.get("Groups", "").split()
                        deps = [] if current.get("Depends On", "None") == "None" else current.get("Depends On", "").split()
                        optdeps = [] if current.get("Optional Deps", "None") == "None" else [x.strip() for x in current.get("Optional Deps", "").split("\n") if x.strip()]
                        pkg_rows.append((
                            name,
                            "pacman",
                            current.get("Version", ""),
                            repo,
                            reason,
                            is_f,
                            parse_size(current.get("Installed Size", "0 B")),
                            current.get("Build Date", ""),
                            current.get("Install Date", ""),
                            current.get("Description", ""),
                            current.get("URL", ""),
                            json.dumps(groups),
                            json.dumps(deps),
                            json.dumps(optdeps),
                        ))
                    current = {}
                    last_key = ""
                    continue
                if " : " in line and not line.startswith(" "):
                    k, v = line.split(" : ", 1)
                    last_key = k.strip()
                    current[last_key] = v.strip()
                elif last_key:
                    current[last_key] = current.get(last_key, "") + "\n" + line.strip()

            self.conn.executemany(
                """INSERT OR REPLACE INTO packages
                   (name, pkg_manager, version, repo, install_reason, is_foreign, installed_size_bytes,
                    build_date, install_date, description, url, groups_json, depends_json, optdepends_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                pkg_rows,
            )

        self.kv("packages", "pacman_total", len(pkg_rows), source="pacman -Qi")
        self.kv("packages", "pacman_explicit", len(explicit_set), source="pacman -Qeq")
        self.kv("packages", "pacman_foreign_aur", len(foreign_set), value_json=sorted(foreign_set), source="pacman -Qmq")

        # Package files (pacman -Ql)
        rc, out, _ = run_cmd(["pacman", "-Ql"], timeout=30)
        if rc == 0:
            batch = []
            for line in out.splitlines():
                idx = line.find(" ")
                if idx <= 0:
                    continue
                pkg = line[:idx]
                path = line[idx + 1 :]
                is_dir = 1 if path.endswith("/") else 0
                clean = path.rstrip("/")
                base = os.path.basename(clean) or "/"
                batch.append((pkg, clean, base, is_dir))
                if not is_dir and (clean.startswith("/usr/bin/") or clean.startswith("/etc/")):
                    self.file_to_pkg[clean] = pkg
                if len(batch) >= 50000:
                    self.conn.executemany("INSERT INTO package_files(pkg_name, path, basename, is_dir) VALUES (?,?,?,?)", batch)
                    batch.clear()
            if batch:
                self.conn.executemany("INSERT INTO package_files(pkg_name, path, basename, is_dir) VALUES (?,?,?,?)", batch)

        # Pacman history (/var/log/pacman.log)
        plog = Path("/var/log/pacman.log")
        if plog.exists():
            try:
                hist_re = re.compile(r"^\[([^\]]+)\]\s+\[ALPM\]\s+(installed|upgraded|removed|reinstalled)\s+(\S+)\s+\((.*)\)$")
                hist_rows = []
                for line in plog.read_text(errors="replace").splitlines():
                    m = hist_re.match(line)
                    if m:
                        hist_rows.append(m.groups())
                # Keep all if <= 5000, else latest 5000
                self.conn.executemany(
                    "INSERT INTO package_history(timestamp, action, pkg_name, detail) VALUES (?,?,?,?)",
                    hist_rows[-5000:],
                )
                self.kv("packages", "pacman_log_events", len(hist_rows), source="/var/log/pacman.log")
            except Exception:
                pass

        # Flatpak
        rc, out, _ = run_cmd(["flatpak", "list", "--columns=application,version,branch,origin,name"])
        if rc == 0 and out.strip():
            fp_rows = []
            for line in out.splitlines():
                cols = line.split("\t")
                if cols and cols[0].strip():
                    app_id = cols[0].strip()
                    ver = cols[1].strip() if len(cols) > 1 else ""
                    origin = cols[3].strip() if len(cols) > 3 else "flatpak"
                    desc = cols[4].strip() if len(cols) > 4 else ""
                    fp_rows.append((f"flatpak:{app_id}", "flatpak", ver, origin, "explicit", 0, 0, "", "", desc, "", "[]", "[]", "[]"))
            if fp_rows:
                self.conn.executemany(
                    """INSERT OR REPLACE INTO packages
                       (name, pkg_manager, version, repo, install_reason, is_foreign, installed_size_bytes,
                        build_date, install_date, description, url, groups_json, depends_json, optdepends_json)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    fp_rows,
                )
            self.kv("packages", "flatpak_total", len(fp_rows), source="flatpak list")

    # 5. Systemd Units (System & User)
    def collect_systemd(self) -> None:
        for scope, base_cmd in [("system", ["systemctl"]), ("user", ["systemctl", "--user"])]:
            units: dict[str, dict[str, str]] = {}

            rc, out, _ = run_cmd(base_cmd + ["list-unit-files", "--no-pager", "--no-legend"])
            if rc == 0:
                for line in out.splitlines():
                    parts = line.split()
                    if len(parts) >= 2:
                        u = parts[0]
                        utype = u.rsplit(".", 1)[-1] if "." in u else ""
                        units[u] = {
                            "unit_type": utype,
                            "load_state": "",
                            "active_state": "",
                            "sub_state": "",
                            "enabled_state": parts[1],
                            "preset": parts[2] if len(parts) > 2 else "",
                            "description": "",
                            "fragment_path": "",
                        }

            rc, out, _ = run_cmd(base_cmd + ["list-units", "--all", "--no-pager", "--no-legend", "--full"])
            if rc == 0:
                for line in out.splitlines():
                    s = line.lstrip("●×○ ").strip()
                    parts = s.split(None, 4)
                    if len(parts) >= 4:
                        u, load, active, sub = parts[0], parts[1], parts[2], parts[3]
                        desc = parts[4] if len(parts) > 4 else ""
                        utype = u.rsplit(".", 1)[-1] if "." in u else ""
                        entry = units.setdefault(u, {"unit_type": utype, "enabled_state": "", "preset": "", "fragment_path": ""})
                        entry["load_state"] = load
                        entry["active_state"] = active
                        entry["sub_state"] = sub
                        entry["description"] = desc

            rows = [
                (scope, u, d["unit_type"], d["load_state"], d["active_state"], d["sub_state"], d["enabled_state"], d["preset"], d["description"], d["fragment_path"])
                for u, d in units.items()
            ]
            self.conn.executemany(
                """INSERT OR REPLACE INTO systemd_units
                   (scope, unit, unit_type, load_state, active_state, sub_state, enabled_state, preset, description, fragment_path)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                rows,
            )

    # 6. Network (Interfaces, Routes, Sockets, NM)
    def collect_network(self) -> None:
        rc, out, _ = run_cmd(["ip", "-j", "addr"])
        if rc == 0 and out.strip():
            try:
                ifaces = json.loads(out)
                for iface in ifaces:
                    name = iface.get("ifname", "")
                    if not name:
                        continue
                    v4 = [f"{a['local']}/{a.get('prefixlen','')}" for a in iface.get("addr_info", []) if a.get("family") == "inet"]
                    v6 = [f"{a['local']}/{a.get('prefixlen','')}" for a in iface.get("addr_info", []) if a.get("family") == "inet6"]
                    drv_link = Path(f"/sys/class/net/{name}/device/driver")
                    driver = os.path.basename(os.readlink(drv_link)) if drv_link.is_symlink() else ""
                    self.conn.execute(
                        """INSERT OR REPLACE INTO network_interfaces
                           (name, operstate, mac, mtu, driver, ipv4_json, ipv6_json, details_json)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        (name, iface.get("operstate", ""), iface.get("address", ""), iface.get("mtu"), driver, json.dumps(v4), json.dumps(v6), json.dumps(iface)),
                    )
            except Exception:
                pass

        rc, out, _ = run_cmd(["ip", "-j", "route"])
        if rc == 0 and out.strip():
            try:
                routes = json.loads(out)
                default_gw = next((r.get("gateway") for r in routes if r.get("dst") == "default"), "")
                self.kv("network", "routes", f"{len(routes)} routes (default via {default_gw})", value_json=routes, source="ip -j route")
            except Exception:
                pass

        rc, out, _ = run_cmd(["ss", "-tulnpH"])
        if rc == 0:
            proc_re = re.compile(r'users:\(\("([^"]+)",pid=(\d+)')
            for line in out.splitlines():
                parts = line.split()
                if len(parts) < 6:
                    continue
                proto, state, local, peer = parts[0], parts[1], parts[4], parts[5]
                rest = " ".join(parts[6:])

                def split_hp(hp: str) -> tuple[str, int | None]:
                    if hp.startswith("["):
                        m = re.match(r"^\[([^\]]+)\]:(.*)$", hp)
                        if m:
                            return m.group(1), int(m.group(2)) if m.group(2).isdigit() else None
                    if ":" in hp:
                        a, p = hp.rsplit(":", 1)
                        return a, int(p) if p.isdigit() else None
                    return hp, None

                la, lp = split_hp(local)
                pa, pp = split_hp(peer)
                pm = proc_re.search(rest)
                pname, pid = (pm.group(1), int(pm.group(2))) if pm else ("", None)
                self.conn.execute(
                    "INSERT INTO network_sockets(proto, state, local_addr, local_port, peer_addr, peer_port, process, pid) VALUES (?,?,?,?,?,?,?,?)",
                    (proto, state, la, lp, pa, pp, pname, pid),
                )

        rc, out, _ = run_cmd(["nmcli", "-t", "-f", "NAME,UUID,TYPE,DEVICE,STATE", "con", "show"])
        if rc == 0 and out.strip():
            conns = [line.split(":") for line in out.splitlines() if line.strip()]
            self.kv("network", "nm_connections", f"{len(conns)} profiles", value_json=conns, source="nmcli")

    # 7. Processes, Kernel Modules, Sysctls, Users, Groups
    def collect_runtime(self) -> None:
        # Processes
        rc, out, _ = run_cmd(["ps", "-eo", "pid=,ppid=,user=,stat=,pcpu=,rss=,comm=,args=", "--no-headers"])
        if rc == 0:
            rows = []
            for line in out.splitlines():
                parts = line.split(None, 7)
                if len(parts) >= 7:
                    try:
                        pid = int(parts[0])
                        ppid = int(parts[1])
                        user = parts[2]
                        st = parts[3]
                        pcpu = float(parts[4])
                        rss = int(parts[5])
                        comm = parts[6]
                        args = parts[7] if len(parts) > 7 else comm
                        rows.append((pid, ppid, user, comm, args[:1000], rss, pcpu, st))
                    except ValueError:
                        pass
            self.conn.executemany(
                "INSERT OR REPLACE INTO running_processes(pid, ppid, user, comm, cmdline, rss_kb, cpu_pct, state) VALUES (?,?,?,?,?,?,?,?)",
                rows,
            )

        # Kernel modules
        if Path("/proc/modules").exists():
            mod_rows = []
            for line in Path("/proc/modules").read_text(errors="replace").splitlines():
                parts = line.split()
                if len(parts) >= 4:
                    used = [x for x in parts[3].split(",") if x and x != "-"]
                    mod_rows.append((parts[0], int(parts[1]), int(parts[2]), json.dumps(used)))
            self.conn.executemany(
                "INSERT OR REPLACE INTO kernel_modules(name, size_bytes, used_by_count, used_by_json) VALUES (?,?,?,?)",
                mod_rows,
            )

        # Sysctls (all readable ones)
        rc, out, _ = run_cmd(["sysctl", "-a"], timeout=20)
        if out:
            sys_rows = []
            for line in out.splitlines():
                if " = " in line:
                    k, v = line.split(" = ", 1)
                    k = k.strip()
                    dom = k.split(".", 1)[0]
                    sys_rows.append((k, dom, v.strip()))
            self.conn.executemany("INSERT OR REPLACE INTO sysctls(key, domain, value) VALUES (?,?,?)", sys_rows)

        # Users & Groups
        all_groups = grp.getgrall()
        user_groups: dict[str, list[str]] = {}
        grp_rows = []
        for g in all_groups:
            grp_rows.append((g.gr_name, g.gr_gid, json.dumps(g.gr_mem)))
            for m in g.gr_mem:
                user_groups.setdefault(m, []).append(g.gr_name)
        self.conn.executemany("INSERT OR REPLACE INTO groups(groupname, gid, members_json) VALUES (?,?,?)", grp_rows)

        usr_rows = []
        for u in pwd.getpwall():
            glist = sorted(set(user_groups.get(u.pw_name, []) + [self.gid_name(u.pw_gid)]))
            usr_rows.append((u.pw_name, u.pw_uid, u.pw_gid, u.pw_gecos, u.pw_dir, u.pw_shell, json.dumps(glist)))
        self.conn.executemany("INSERT OR REPLACE INTO users(username, uid, gid, gecos, home, shell, groups_json) VALUES (?,?,?,?,?,?,?)", usr_rows)

    # 8. Executables & Desktop Apps
    def collect_executables_and_apps(self) -> None:
        search_dirs = []
        seen_dirs = set()
        for d in os.environ.get("PATH", "").split(":") + ["/usr/local/bin", "/usr/bin", "/opt/rocm/bin", "/home/mknuteson/.local/bin"]:
            if not d:
                continue
            rp = os.path.realpath(d) if os.path.exists(d) else d
            if rp not in seen_dirs and os.path.isdir(d):
                seen_dirs.add(rp)
                search_dirs.append(d)

        # Also check /opt/*/bin
        if Path("/opt").is_dir():
            for b in Path("/opt").glob("*/bin"):
                if b.is_dir() and os.path.realpath(str(b)) not in seen_dirs:
                    seen_dirs.add(os.path.realpath(str(b)))
                    search_dirs.append(str(b))

        exec_rows = []
        seen_paths = set()
        for d in search_dirs:
            try:
                with os.scandir(d) as it:
                    for ent in it:
                        p = ent.path
                        if p in seen_paths:
                            continue
                        try:
                            if ent.is_dir(follow_symlinks=True):
                                continue
                            if not os.access(p, os.X_OK):
                                continue
                            is_sym = 1 if ent.is_symlink() else 0
                            tgt = os.readlink(p) if is_sym else ""
                            pkg = self.file_to_pkg.get(p) or self.file_to_pkg.get(f"/usr/bin/{ent.name}", "")
                            exec_rows.append((ent.name, p, pkg, is_sym, tgt, d))
                            seen_paths.add(p)
                        except OSError:
                            pass
            except PermissionError:
                pass
        self.conn.executemany(
            "INSERT OR REPLACE INTO executables(name, path, pkg_name, is_symlink, target, source_dir) VALUES (?,?,?,?,?,?)",
            exec_rows,
        )

        # Desktop apps
        app_dirs = [Path("/usr/share/applications"), Path("/home/mknuteson/.local/share/applications")]
        app_rows = []
        for ad in app_dirs:
            if not ad.is_dir():
                continue
            for df in sorted(ad.glob("*.desktop")):
                content, _, err = safe_read_text(df, max_bytes=16384)
                if not content:
                    continue
                in_entry = False
                vals: dict[str, str] = {}
                for line in content.splitlines():
                    s = line.strip()
                    if s == "[Desktop Entry]":
                        in_entry = True
                        continue
                    if s.startswith("[") and s.endswith("]"):
                        if in_entry:
                            break
                        continue
                    if in_entry and "=" in s:
                        k, v = s.split("=", 1)
                        if k in ("Name", "GenericName", "Exec", "Categories", "Comment", "NoDisplay") and k not in vals:
                            vals[k] = v.strip()
                if vals.get("Name"):
                    app_rows.append((
                        str(df),
                        vals.get("Name", ""),
                        vals.get("GenericName", ""),
                        vals.get("Exec", ""),
                        vals.get("Categories", ""),
                        vals.get("Comment", ""),
                        1 if vals.get("NoDisplay", "").lower() == "true" else 0,
                    ))
        self.conn.executemany(
            "INSERT OR REPLACE INTO desktop_apps(desktop_file, name, generic_name, exec_cmd, categories, comment, no_display) VALUES (?,?,?,?,?,?,?)",
            app_rows,
        )

    # 9. Key Configuration Files (Strict secret-safe ingestion)
    def collect_config_files(self) -> None:
        targets: list[tuple[str, Path]] = []
        single_files = [
            ("storage", Path("/etc/fstab")),
            ("storage", Path("/etc/crypttab")),
            ("pacman", Path("/etc/pacman.conf")),
            ("boot", Path("/etc/mkinitcpio.conf")),
            ("boot", Path("/etc/default/limine")),
            ("boot", Path("/etc/default/grub")),
            ("network", Path("/etc/hosts")),
            ("network", Path("/etc/hostname")),
            ("network", Path("/etc/resolv.conf")),
            ("network", Path("/etc/nsswitch.conf")),
            ("network", Path("/etc/NetworkManager/NetworkManager.conf")),
            ("system", Path("/etc/environment")),
            ("system", Path("/etc/locale.conf")),
            ("system", Path("/etc/vconsole.conf")),
            ("system", Path("/etc/shells")),
            ("system", Path("/etc/profile")),
            ("system", Path("/etc/security/limits.conf")),
            ("system", Path("/etc/systemd/system.conf")),
            ("system", Path("/etc/systemd/journald.conf")),
            ("system", Path("/etc/systemd/resolved.conf")),
            ("system", Path("/etc/systemd/zram-generator.conf")),
            ("display", Path("/etc/lightdm/lightdm.conf")),
            ("containers", Path("/etc/docker/daemon.json")),
            ("user_shell", Path("/home/mknuteson/.bashrc")),
            ("user_shell", Path("/home/mknuteson/.bash_profile")),
            ("user_shell", Path("/home/mknuteson/.zshrc")),
            ("user_shell", Path("/home/mknuteson/.config/fish/config.fish")),
            ("user_desktop", Path("/home/mknuteson/.config/kwinrc")),
            ("user_desktop", Path("/home/mknuteson/.config/kdeglobals")),
            ("user_desktop", Path("/home/mknuteson/.config/kxkbrc")),
            ("user_desktop", Path("/home/mknuteson/.nvidia-settings-rc")),
            ("user_pacman", Path("/home/mknuteson/.config/paru/paru.conf")),
            ("user_dev", Path("/home/mknuteson/.gitconfig")),
        ]
        for cat, p in single_files:
            if p.exists() or p.is_symlink():
                targets.append((cat, p))

        glob_specs = [
            ("sysctl", Path("/etc/sysctl.d"), "*.conf"),
            ("kernel", Path("/etc/modprobe.d"), "*.conf"),
            ("kernel", Path("/etc/modules-load.d"), "*.conf"),
            ("boot", Path("/etc/mkinitcpio.d"), "*.preset"),
            ("pacman", Path("/etc/pacman.d/hooks"), "*.hook"),
            ("udev", Path("/etc/udev/rules.d"), "*.rules"),
            ("systemd_custom", Path("/etc/systemd/system"), "*.service"),
            ("systemd_custom", Path("/etc/systemd/system"), "*.timer"),
            ("systemd_custom", Path("/etc/systemd/system"), "*/*.conf"),
            ("display", Path("/etc/X11/xorg.conf.d"), "*.conf"),
            ("display", Path("/etc/lightdm/lightdm.conf.d"), "*.conf"),
            ("profile", Path("/etc/profile.d"), "*.sh"),
            ("user_systemd", Path("/home/mknuteson/.config/systemd/user"), "*.service"),
            ("user_systemd", Path("/home/mknuteson/.config/systemd/user"), "*.timer"),
            ("user_autostart", Path("/home/mknuteson/.config/autostart"), "*.desktop"),
            ("user_env", Path("/home/mknuteson/.config/environment.d"), "*.conf"),
            ("user_shell", Path("/home/mknuteson/.config/fish/conf.d"), "*.fish"),
        ]
        for cat, base, pat in glob_specs:
            if base.is_dir():
                try:
                    for p in sorted(base.glob(pat)):
                        if p.is_file():
                            targets.append((cat, p))
                except PermissionError:
                    self.add_gap("config", str(base), "permission denied", f"sudo ls -la {shlex.quote(str(base))}")

        seen = set()
        for cat, p in targets:
            sp = str(p)
            if sp in seen:
                continue
            seen.add(sp)
            try:
                st = p.stat()
            except PermissionError:
                self.add_gap("config", sp, "permission denied", f"sudo cat {shlex.quote(sp)}")
                continue
            except OSError:
                continue
            content, trunc, err = safe_read_text(p)
            sha = hashlib.sha256(content.encode("utf-8")).hexdigest() if content is not None else ""
            mtime = datetime.datetime.fromtimestamp(st.st_mtime, datetime.timezone.utc).isoformat(timespec="seconds")
            self.conn.execute(
                """INSERT OR REPLACE INTO config_files
                   (path, category, size_bytes, mtime, sha256, content, truncated, redacted_reason)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (sp, cat, st.st_size, mtime, sha, content, 1 if trunc else 0, err),
            )

    # 10. Filesystem Layout Walk (Smart, safe, full-system coverage)
    def collect_filesystem_tree(self) -> None:
        batch: list[tuple[Any, ...]] = []

        def flush() -> None:
            if batch:
                self.conn.executemany(
                    """INSERT OR REPLACE INTO filesystem_tree
                       (path, parent_path, name, entry_type, size_bytes, mode, owner, group_name, mtime, target_if_symlink, fs_root, depth, readable)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    batch,
                )
                batch.clear()

        def record_entry(p: str, parent: str, name: str, fs_root: str, depth: int) -> tuple[bool, bool]:
            """Record a single path. Returns (is_dir, readable)."""
            try:
                st = os.lstat(p)
            except PermissionError:
                batch.append((p, parent, name, "unknown", None, "", "", "", "", "", fs_root, depth, 0))
                return False, False
            except OSError:
                return False, False

            mode_str = stat.filemode(st.st_mode)
            owner = self.uid_name(st.st_uid)
            group = self.gid_name(st.st_gid)
            mtime = datetime.datetime.fromtimestamp(st.st_mtime, datetime.timezone.utc).isoformat(timespec="seconds")
            target = ""
            if stat.S_ISLNK(st.st_mode):
                etype = "symlink"
                try:
                    target = os.readlink(p)
                except OSError:
                    target = ""
                is_dir = False
            elif stat.S_ISDIR(st.st_mode):
                etype = "dir"
                is_dir = True
            elif stat.S_ISREG(st.st_mode):
                etype = "file"
                is_dir = False
            else:
                etype = "other"
                is_dir = False

            readable = 1 if os.access(p, os.R_OK) else 0
            batch.append((p, parent, name, etype, st.st_size, mode_str, owner, group, mtime, target, fs_root, depth, readable))
            if len(batch) >= 5000:
                flush()
            return is_dir, bool(readable)

        def walk_limited(root_path: str, max_depth: int, fs_root: str, max_entries: int = 40000) -> None:
            count = 0
            stack: list[tuple[str, int]] = [(root_path, 0)]
            while stack and count < max_entries:
                cur, depth = stack.pop()
                if cur in SKIP_WALK_ROOTS and depth > 0:
                    continue
                if depth >= max_depth:
                    continue
                try:
                    with os.scandir(cur) as it:
                        entries = sorted(it, key=lambda e: e.name)
                except PermissionError:
                    if depth <= 2:
                        self.add_gap("filesystem", cur, "permission denied", f"sudo ls -la {shlex.quote(cur)}")
                    continue
                except OSError:
                    continue

                for ent in entries:
                    if count >= max_entries:
                        break
                    ep = ent.path
                    is_dir, readable = record_entry(ep, cur, ent.name, fs_root, depth + 1)
                    count += 1
                    if is_dir and ep not in SKIP_WALK_ROOTS:
                        if not readable:
                            if depth <= 1:
                                self.add_gap("filesystem", ep, "permission denied", f"sudo ls -la {shlex.quote(ep)}")
                            continue
                        if ent.name in PRUNE_DIR_NAMES:
                            continue
                        if ep in ("/var/cache", "/var/lib/pacman/local", "/var/lib/pacman/sync"):
                            continue
                        stack.append((ep, depth + 1))

        # Top-level /
        record_entry("/", "", "/", "/", 0)
        try:
            for ent in sorted(os.scandir("/"), key=lambda e: e.name):
                record_entry(ent.path, "/", ent.name, "/", 1)
        except OSError:
            pass

        # Targeted depth-controlled walks covering the whole local OS cleanly
        walk_plans = [
            ("/etc", 4, "/etc", 25000),
            ("/opt", 3, "/opt", 15000),
            ("/srv", 4, "/srv", 10000),
            ("/mnt", 4, "/mnt", 20000),
            ("/usr/local", 4, "/usr/local", 10000),
            ("/var", 3, "/var", 15000),
            ("/home/mknuteson", 4, "/home/mknuteson", 25000),
        ]
        for rpath, mdepth, froot, limit in walk_plans:
            if os.path.isdir(rpath):
                walk_limited(rpath, mdepth, froot, limit)

        flush()

    # 11. Build Unified FTS5 Search Index
    def build_fts_index(self) -> None:
        rows: list[tuple[str, str, str, str]] = []

        for cat, k, v, vj in self.conn.execute("SELECT category, key, value, value_json FROM kv_facts"):
            body = f"{v or ''} {(vj or '')[:800]}"
            rows.append(("fact", f"{cat}.{k}", f"{cat}: {k}", body))

        for name, ver, repo, reason, is_f, desc, url, groups in self.conn.execute(
            "SELECT name, version, repo, install_reason, is_foreign, description, url, groups_json FROM packages"
        ):
            rows.append(("package", name, f"{name} {ver}", f"{repo} {reason} {'AUR' if is_f else ''} {desc or ''} {url or ''} {groups or ''}"))

        for scope, unit, utype, active, sub, enabled, desc in self.conn.execute(
            "SELECT scope, unit, unit_type, active_state, sub_state, enabled_state, description FROM systemd_units"
        ):
            rows.append(("systemd", f"{scope}:{unit}", unit, f"{scope} {utype} {active} {sub} {enabled} {desc or ''}"))

        for hid, bus, dev_id, vendor, model, dclass, drv, mod, det in self.conn.execute(
            "SELECT id, bus, device_id, vendor, model, device_class, driver, kernel_module, details_json FROM hardware_devices"
        ):
            rows.append(("hardware", f"{bus}:{dev_id or hid}", f"{vendor or ''} {model or ''}".strip(), f"{bus} {dclass or ''} {drv or ''} {mod or ''} {(det or '')[:400]}"))

        for name, typ, fstype, model, tran, mps in self.conn.execute(
            "SELECT name, type, fstype, model, tran, mountpoints_json FROM storage_topology"
        ):
            rows.append(("storage", name, f"{name} ({model or typ})", f"{typ} {fstype or ''} {tran or ''} {mps or ''}"))

        for path, cat, content in self.conn.execute("SELECT path, category, content FROM config_files"):
            rows.append(("config", path, f"[{cat}] {path}", (content or "")[:2000]))

        for key, dom, val in self.conn.execute("SELECT key, domain, value FROM sysctls"):
            rows.append(("sysctl", key, key, f"{dom} {val or ''}"))

        for name, path, pkg in self.conn.execute("SELECT name, path, pkg_name FROM executables"):
            rows.append(("executable", path, name, f"{path} {pkg or ''}"))

        for df, name, gname, ex, cats, comm in self.conn.execute(
            "SELECT desktop_file, name, generic_name, exec_cmd, categories, comment FROM desktop_apps"
        ):
            rows.append(("app", df, name, f"{gname or ''} {ex or ''} {cats or ''} {comm or ''}"))

        for path, etype, fs_root in self.conn.execute(
            "SELECT path, entry_type, fs_root FROM filesystem_tree WHERE depth <= 3"
        ):
            rows.append(("path", path, os.path.basename(path) or "/", f"{path} {etype} {fs_root}"))

        self.conn.executemany("INSERT INTO fts_index(entity_type, entity_id, title, body) VALUES (?,?,?,?)", rows)


def main() -> int:
    t0 = time.monotonic()
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = DB_PATH.with_suffix(f".db.tmp.{os.getpid()}")
    for ext in ("", "-wal", "-shm"):
        p = Path(str(tmp_db) + ext)
        if p.exists():
            p.unlink()

    conn = sqlite3.connect(str(tmp_db))
    conn.executescript(SCHEMA_SQL)

    col = Collector(conn)
    with conn:
        hostname, kernel_rel, os_pretty = col.collect_core_os()
        col.collect_hardware()
        col.collect_storage()
        col.collect_packages()
        col.collect_systemd()
        col.collect_network()
        col.collect_runtime()
        col.collect_executables_and_apps()
        col.collect_config_files()
        col.collect_filesystem_tree()
        col.build_fts_index()

        dur = round(time.monotonic() - t0, 2)
        conn.execute(
            "INSERT INTO snapshots(captured_at, hostname, kernel_release, os_pretty, collector_version, duration_seconds, notes) VALUES (?,?,?,?,?,?,?)",
            (col.now, hostname, kernel_rel, os_pretty, COLLECTOR_VERSION, dur, "Full read-only baseline discovery"),
        )

    conn.execute("ANALYZE")
    conn.execute("PRAGMA optimize")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.close()
    try:
        os.chmod(tmp_db, 0o664)
    except OSError:
        pass

    # Atomically swap into place and clear any stale WAL/SHM sidecars
    for ext in ("-wal", "-shm"):
        for base in (tmp_db, DB_PATH):
            p = Path(str(base) + ext)
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass
    os.replace(tmp_db, DB_PATH)

    # Print summary
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    tables = [
        "kv_facts", "hardware_devices", "storage_topology", "mounts", "btrfs_info",
        "packages", "package_files", "package_history", "systemd_units",
        "network_interfaces", "network_sockets", "running_processes",
        "kernel_modules", "sysctls", "users", "groups", "executables",
        "desktop_apps", "config_files", "filesystem_tree", "access_gaps", "fts_index",
    ]
    print(f"DB built: {DB_PATH} ({DB_PATH.stat().st_size / (1024*1024):.2f} MiB) in {dur:.2f}s")
    for t in tables:
        cnt = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        print(f"  {t:22s}: {cnt:,}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
