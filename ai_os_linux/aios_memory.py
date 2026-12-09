#!/usr/bin/env python3
"""
aios_memory.py - Durable Mental-State & Long-Term Memory Database for AI_OS.

Stored separately from os_knowledge.db (which is rebuilt cleanly on refresh)
so accumulated decisions, collaboration preferences, machine-specific lessons,
change logs, runbooks, and active goals persist across every session and reboot.
"""

from __future__ import annotations

import datetime
import json
import sqlite3
from pathlib import Path
from typing import Any

MEMORY_DB_PATH = Path("/home/mknuteson/AI_OS/aios_memory.db")

SCHEMA_SQL = """
PRAGMA page_size = 8192;
PRAGMA journal_mode = DELETE;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS preferences (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    rationale TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic TEXT NOT NULL,
    decision TEXT NOT NULL,
    rationale TEXT,
    status TEXT NOT NULL DEFAULT 'active', -- active | superseded | reverted
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lessons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    domain TEXT NOT NULL, -- hardware | storage | audio | rclone | desktop | kernel | security | virtualization | general
    title TEXT NOT NULL UNIQUE,
    detail TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 1.0,
    verified_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS change_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    area TEXT NOT NULL,
    summary TEXT NOT NULL,
    artifacts_json TEXT,
    verification TEXT,
    rollback_note TEXT
);

CREATE TABLE IF NOT EXISTS goals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'active', -- active | done | blocked | idea
    priority INTEGER NOT NULL DEFAULT 50,  -- lower = higher priority
    notes TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runbooks (
    name TEXT PRIMARY KEY,
    purpose TEXT NOT NULL,
    command TEXT NOT NULL,
    requires_root INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS experiments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'host', -- host | docker_sandbox
    numa_policy TEXT NOT NULL DEFAULT 'auto',
    status TEXT NOT NULL, -- ok | failed
    duration_sec REAL,
    peak_rss_mb REAL,
    metrics_json TEXT,
    notes TEXT,
    artifact_dir TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS timeline_journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    window_hours REAL NOT NULL,
    state TEXT NOT NULL, -- nominal | busy | stressed | degraded
    metrics_json TEXT,
    summary TEXT NOT NULL,
    reflection TEXT
);

CREATE TABLE IF NOT EXISTS mesh_nodes (
    node_id TEXT PRIMARY KEY,
    hostname TEXT NOT NULL,
    os_name TEXT NOT NULL,
    arch TEXT NOT NULL,
    cpu_model TEXT,
    cpu_threads INTEGER,
    ram_gb REAL,
    worker_url TEXT,
    capabilities_json TEXT,
    status TEXT NOT NULL DEFAULT 'online',
    last_seen TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
    kind,
    ref_id,
    title,
    body,
    tokenize="unicode61 tokenchars '-_./:'"
);

CREATE INDEX IF NOT EXISTS idx_decisions_status ON decisions(status, topic);
CREATE INDEX IF NOT EXISTS idx_lessons_domain ON lessons(domain);
CREATE INDEX IF NOT EXISTS idx_goals_status ON goals(status, priority);
CREATE INDEX IF NOT EXISTS idx_changelog_area ON change_log(area, timestamp);
CREATE INDEX IF NOT EXISTS idx_experiments_name ON experiments(name, created_at);
CREATE INDEX IF NOT EXISTS idx_journal_ts ON timeline_journal(ts);
"""


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def connect_rw(path: Path = MEMORY_DB_PATH) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    return conn


def connect_ro(path: Path = MEMORY_DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def rebuild_fts(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM memory_fts")
    rows: list[tuple[str, str, str, str]] = []
    for r in conn.execute("SELECT key, value, rationale FROM preferences"):
        rows.append(("preference", r["key"], r["key"], f"{r['value']} {r['rationale'] or ''}"))
    for r in conn.execute("SELECT id, topic, decision, rationale, status FROM decisions"):
        rows.append(("decision", str(r["id"]), f"[{r['status']}] {r['topic']}", f"{r['decision']} {r['rationale'] or ''}"))
    for r in conn.execute("SELECT id, domain, title, detail FROM lessons"):
        rows.append(("lesson", str(r["id"]), f"[{r['domain']}] {r['title']}", r["detail"]))
    for r in conn.execute("SELECT id, area, summary, verification, rollback_note FROM change_log"):
        rows.append(("change", str(r["id"]), f"[{r['area']}] {r['summary']}", f"{r['verification'] or ''} {r['rollback_note'] or ''}"))
    for r in conn.execute("SELECT id, title, status, notes FROM goals"):
        rows.append(("goal", str(r["id"]), f"[{r['status']}] {r['title']}", r["notes"] or ""))
    for r in conn.execute("SELECT name, purpose, command FROM runbooks"):
        rows.append(("runbook", r["name"], r["name"], f"{r['purpose']} {r['command']}"))
    for r in conn.execute("SELECT run_id, name, mode, status, metrics_json, notes FROM experiments"):
        rows.append(("experiment", r["run_id"], f"[{r['status']}/{r['mode']}] {r['name']}", f"{r['notes'] or ''} {(r['metrics_json'] or '')[:600]}"))
    for r in conn.execute("SELECT id, ts, state, summary, reflection FROM timeline_journal"):
        rows.append(("journal", str(r["id"]), f"[{r['state']}] {r['ts'][:16]}", f"{r['summary']} {r['reflection'] or ''}"))
    for r in conn.execute("SELECT node_id, hostname, os_name, arch, cpu_model, cpu_threads, ram_gb, status FROM mesh_nodes"):
        rows.append(("mesh_node", r["node_id"], f"[{r['status']}] {r['hostname']} ({r['os_name']}/{r['arch']})", f"{r['cpu_model'] or ''} {r['cpu_threads']}T {r['ram_gb']}GiB"))
    conn.executemany("INSERT INTO memory_fts(kind, ref_id, title, body) VALUES (?,?,?,?)", rows)


def set_preference(conn: sqlite3.Connection, key: str, value: str, rationale: str = "") -> None:
    conn.execute(
        "INSERT OR REPLACE INTO preferences(key, value, rationale, updated_at) VALUES (?,?,?,?)",
        (key, value, rationale, utc_now()),
    )


def add_decision(conn: sqlite3.Connection, topic: str, decision: str, rationale: str = "", status: str = "active") -> None:
    existing = conn.execute("SELECT id FROM decisions WHERE topic = ? AND decision = ?", (topic, decision)).fetchone()
    now = utc_now()
    if existing:
        conn.execute("UPDATE decisions SET rationale=?, status=?, updated_at=? WHERE id=?", (rationale, status, now, existing["id"]))
    else:
        conn.execute(
            "INSERT INTO decisions(topic, decision, rationale, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
            (topic, decision, rationale, status, now, now),
        )


def add_lesson(conn: sqlite3.Connection, domain: str, title: str, detail: str, confidence: float = 1.0) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO lessons(domain, title, detail, confidence, verified_at) VALUES (?,?,?,?,?)",
        (domain, title, detail, confidence, utc_now()),
    )


def add_change(conn: sqlite3.Connection, area: str, summary: str, artifacts: list[str] | None = None, verification: str = "", rollback_note: str = "") -> None:
    existing = conn.execute("SELECT id FROM change_log WHERE area = ? AND summary = ?", (area, summary)).fetchone()
    if existing:
        conn.execute(
            "UPDATE change_log SET artifacts_json=?, verification=?, rollback_note=? WHERE id=?",
            (json.dumps(artifacts or []), verification, rollback_note, existing["id"]),
        )
    else:
        conn.execute(
            "INSERT INTO change_log(timestamp, area, summary, artifacts_json, verification, rollback_note) VALUES (?,?,?,?,?,?)",
            (utc_now(), area, summary, json.dumps(artifacts or []), verification, rollback_note),
        )


def upsert_goal(conn: sqlite3.Connection, title: str, status: str = "active", priority: int = 50, notes: str = "") -> None:
    conn.execute(
        "INSERT OR REPLACE INTO goals(title, status, priority, notes, updated_at) VALUES (?,?,?,?,?)",
        (title, status, priority, notes, utc_now()),
    )


def upsert_runbook(conn: sqlite3.Connection, name: str, purpose: str, command: str, requires_root: bool = False) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO runbooks(name, purpose, command, requires_root, updated_at) VALUES (?,?,?,?,?)",
        (name, purpose, command, 1 if requires_root else 0, utc_now()),
    )


def add_experiment(
    conn: sqlite3.Connection,
    run_id: str,
    name: str,
    mode: str,
    numa_policy: str,
    status: str,
    duration_sec: float,
    peak_rss_mb: float,
    metrics: dict[str, Any] | None = None,
    notes: str = "",
    artifact_dir: str = "",
) -> None:
    conn.execute(
        """INSERT OR REPLACE INTO experiments
           (run_id, name, mode, numa_policy, status, duration_sec, peak_rss_mb, metrics_json, notes, artifact_dir, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (run_id, name, mode, numa_policy, status, duration_sec, peak_rss_mb, json.dumps(metrics or {}), notes, artifact_dir, utc_now()),
    )


def add_journal_entry(
    conn: sqlite3.Connection,
    window_hours: float,
    state: str,
    metrics: dict[str, Any],
    summary: str,
    reflection: str = "",
) -> None:
    conn.execute(
        "INSERT INTO timeline_journal(ts, window_hours, state, metrics_json, summary, reflection) VALUES (?,?,?,?,?,?)",
        (utc_now(), window_hours, state, json.dumps(metrics), summary, reflection),
    )


def upsert_mesh_node(
    conn: sqlite3.Connection,
    node_id: str,
    hostname: str,
    os_name: str,
    arch: str,
    cpu_model: str,
    cpu_threads: int,
    ram_gb: float,
    worker_url: str = "",
    capabilities: dict[str, Any] | None = None,
    status: str = "online",
) -> None:
    conn.execute(
        """INSERT OR REPLACE INTO mesh_nodes
           (node_id, hostname, os_name, arch, cpu_model, cpu_threads, ram_gb, worker_url, capabilities_json, status, last_seen)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (node_id, hostname, os_name, arch, cpu_model, cpu_threads, ram_gb, worker_url, json.dumps(capabilities or {}), status, utc_now()),
    )


def seed_baseline() -> dict[str, int]:
    conn = connect_rw()
    with conn:
        # Collaboration preferences
        set_preference(conn, "collaboration_style", "Move swiftly, take initiative, show verified final results rather than step-by-step narration.", "User explicitly requested swift execution and studying final results.")
        set_preference(conn, "privilege_model", "Human-in-the-middle is root key-holder; agent uses dedicated least-privilege 'aios' identity and auditable aios-ctl wrapper.", "Maintains auditability, safety, and clear attribution while enabling rapid iteration.")
        set_preference(conn, "shared_goal", "Co-evolve CachyOS into a high-performance workstation that serves both the human and AI collaborator simultaneously.", "Core mission stated at project kickoff.")
        set_preference(conn, "secret_hygiene", "Never ingest private keys, passwords, tokens, rclone.conf secrets, or shadow files into os_knowledge.db or aios_memory.db.", "Keep databases safe, clean, and inspectable.")
        set_preference(conn, "desktop_headroom", "Always preserve interactive KDE Plasma headroom (cap heavy AI/background slices at 48/64 threads and 210/251 GiB RAM).", "Workstation is shared simultaneously for desktop and heavy workloads.")

        # Key decisions
        add_decision(conn, "knowledge_architecture", "Split telemetry (os_knowledge.db, rebuilt cleanly on refresh) from durable mental state (aios_memory.db, persistent).", "Prevents automated refreshes from ever overwriting accumulated reasoning, lessons, and change history.")
        add_decision(conn, "audio_stack", "Unify on PipeWire + WirePlumber + pipewire-pulse + pipewire-jack; remove standalone pulseaudio.", "Eliminated dual audio daemon conflict.")
        add_decision(conn, "storage_writeback", "Cap dirty writeback in fixed bytes (256 MiB background / 1 GiB max) instead of RAM percentages.", "On 251 GiB RAM, default 3%/10% caused 7.5-25 GiB burst stalls on NVMe & Btrfs RAID10.")
        add_decision(conn, "firewall_posture", "UFW default deny incoming, allow outgoing; explicitly permit KDE Connect, LAN/NanoKVM RDP (3389), and tailscale0.", "Fixed prior misconfiguration where active UFW defaulted to allow incoming.")
        add_decision(conn, "container_vm_activation", "Use socket activation for docker.socket and virtqemud.socket with mknuteson + aios in docker/libvirt/kvm groups.", "Zero idle overhead while enabling instant passwordless container/VM launches.")
        add_decision(conn, "scheduler_policy", "Enable scx_loader.service with default_sched = scx_bpfland (Auto).", "NUMA-aware sched-ext keeps KDE responsive under 64-thread dual-Xeon saturation.")

        # Empirical machine lessons
        add_lesson(conn, "hardware", "Dell Precision Tower 7910 dual-Xeon NUMA topology", "2x Xeon E5-2697A v4 (32C/64T, AVX2/FMA/VT-x, 2 NUMA nodes), 8x32GiB Samsung DDR4-2400 (251 GiB RAM) + 251.8 GiB zram, BIOS A34 (Oct 2020), ~97s workstation POST.")
        add_lesson(conn, "hardware", "NVIDIA GTX 960 GM206 2GiB + Wayland GTK4 quirk", "Driver 580.196.07 / CUDA 13.0 works with Vulkan & OpenCL, but GTK4/WebKitGTK/Wails v3 apps (e.g. Rclone UI AppImage) segfault on Wayland unless launched with WEBKIT_DISABLE_DMABUF_RENDERER=1 GSK_RENDERER=cairo.")
        add_lesson(conn, "hardware", "Unprogrammed second onboard NIC (Intel I210)", "PCI 06:00.0 reports as Intel I210 Gigabit Unprogrammed (blank EEPROM); active LAN is Intel I217-LM (enp0s25, 192.168.8.222/24). Sipeed NanoKVM is on USB + enp0s20u13 (10.232.129.100/24).")
        add_lesson(conn, "storage", "Two Btrfs pools + unmounted Netac NVMe", "Root NVMe (Samsung 990 PRO 2TB) uses Limine + Snapper + Btrfs zstd:1; 4x8TB Seagate SAS drives on Broadcom SAS3008 form a 14.5 TiB Btrfs RAID10 pool (zstd:3) at /mnt/sas3008; Netac 1TB NVMe (/dev/nvme1n1p2) holds an unmounted NTFS partition. All 6 drives SMART OK.")
        add_lesson(conn, "rclone", "Never allow KDE Baloo or plocate to index ~/GoogleDrive", "Baloo previously had $HOME/GoogleDrive/ in includeFolders, pulling 5,570+ files (7.4 GiB) into ~/.cache/rclone and locking unmounts. Keep ~/GoogleDrive excluded in baloofilerc and fuse.rclone in /etc/updatedb.conf PRUNEFS.")
        add_lesson(conn, "virtualization", "Intel VT-d / IOMMU enabled with 96 groups", "intel_iommu=on iommu=pt is active in /etc/default/limine and /proc/cmdline; /dev/kvm + edk2-ovmf + swtpm + 96 IOMMU groups are ready for isolated VMs and PCIe passthrough.")

        # Change log
        add_change(conn, "knowledge", "Created SQLite OS knowledge base (os_knowledge.db), read-only collector, root supplement, and osq CLI", ["/home/mknuteson/AI_OS/collect_os_knowledge.py", "/home/mknuteson/AI_OS/collect_root_supplement.py", "/home/mknuteson/AI_OS/osq.py"], "Verified 0.16-0.32ms indexed lookups, ~4ms FTS5 queries, full root supplement merged.", "Purely additive inside /home/mknuteson/AI_OS")
        add_change(conn, "rclone", "Excluded ~/GoogleDrive & ~/.cache from KDE Baloo, hardened rclone-gdrive.service, reclaimed 7.4 GiB stale cache, patched Rclone UI desktop launcher", ["/home/mknuteson/.config/baloofilerc", "/home/mknuteson/.config/systemd/user/rclone-gdrive.service", "/home/mknuteson/.local/share/applications/org.rclone.ui.desktop"], "rclone RAM dropped 7.4 GiB -> 43.7 MiB, 0 open scanner FDs, 0 failed units, 1006 entries live.", "Reversible via unit/config edits")
        add_change(conn, "system_tuning", "Applied optimize_ai_os.sh --all (audio PipeWire-Pulse, 18 CLI/VM pkgs, 251GiB sysctl/BBR, paccache/journald/Btrfs scrub/updatedb, Docker+KVM sockets, UFW deny-incoming, IOMMU, scx_loader, Tailscale, daily DB refresh)", ["/home/mknuteson/AI_OS/optimize_ai_os.sh", "/etc/sysctl.d/99-ai-os.conf", "/etc/systemd/journald.conf.d/99-ai-os.conf"], "Verified post-reboot: 0 missing pkgs, 96 IOMMU groups, BBR active, PipeWire-Pulse active, UFW deny-incoming, docker & virsh live as mknuteson, 0 failed units.", "Snapper pre-flight snapshot 'Pre AI_OS optimization' in Limine")
        add_change(conn, "identity", "Prepared provision_aios_identity.sh (dedicated aios user, ai-collab group, /mnt/sas3008/AI_OS, aios.slice, aios-ctl, 50-aios sudoers, scx_bpfland config)", ["/home/mknuteson/AI_OS/provision_aios_identity.sh"], "Syntax & dry-run verified; awaiting/checking apply.", "Snapper pre-flight snapshot 'Pre AI_OS identity provisioning'")

        # Goals
        upsert_goal(conn, "Complete baseline OS discovery & SQLite knowledge DB", "done", 10, "Built os_knowledge.db + root supplement + daily refresh timer.")
        upsert_goal(conn, "Fix Google Drive rclone churn, unmount errors, and UI launcher", "done", 15, "Baloo excluded, plocate pruned, service hardened, 7.4 GiB cache reclaimed.")
        upsert_goal(conn, "Apply workstation performance, security, hygiene & container tuning", "done", 20, "All 11 modules of optimize_ai_os.sh verified post-reboot.")
        upsert_goal(conn, "Establish durable AI mental-state DB (aios_memory.db) integrated into osq", "done", 25, "Separated persistent reasoning/memory from rebuilt telemetry snapshots.")
        upsert_goal(conn, "Provision dedicated least-privilege 'aios' identity & activate scx_bpfland", "active", 30, "Run provision_aios_identity.sh --apply and verify live identity + post-reboot DB refresh.")
        upsert_goal(conn, "Design next shared capability layer (local AI/compute stack, VM/container templates, or automated SAS3008/cloud backups)", "idea", 50, "Align with user on highest-value workload for 64T / 251 GiB RAM / 14.5 TiB RAID10.")

        # Runbooks
        upsert_runbook(conn, "cold_start_briefing", "Instant <5ms mental-state + OS briefing for any new AI session", "osq boot", False)
        upsert_runbook(conn, "full_db_refresh", "Rebuild os_knowledge.db with both user and root telemetry", "sudo aios-refresh", True)
        upsert_runbook(conn, "pre_change_snapshot", "Create labeled Btrfs/Snapper root snapshot before risky edits", "sudo aios-ctl snapshot \"<description>\"", True)
        upsert_runbook(conn, "recall_memory", "Full-text search across decisions, lessons, preferences, changes, goals", "osq recall '<query>'", False)

        rebuild_fts(conn)
    conn.execute("ANALYZE")
    counts = {
        t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        for t in ("preferences", "decisions", "lessons", "change_log", "goals", "runbooks", "memory_fts")
    }
    conn.close()
    return counts


if __name__ == "__main__":
    c = seed_baseline()
    print(f"Memory DB ready: {MEMORY_DB_PATH}")
    for k, v in c.items():
        print(f"  {k:14s}: {v}")
