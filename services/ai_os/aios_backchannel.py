#!/usr/bin/env python3
"""
aios_backchannel.py - Audited Antigravity OS Backchannel & Configuration Drift Ledger.

Provides a single transactional backchannel for Antigravity (via aios-mcp / HTTP) and
AI Cockpit (/ops) to:
  1. Fingerprint and track all critical OS configuration state (kernel, packages,
     systemd units, /etc configs, UFW rules, allowlisted sysctls, Snapper baseline).
  2. Detect real-time configuration drift against the latest recorded baseline.
  3. Execute allowlisted transactional OS updates & config changes through
     `sudo -n /usr/local/bin/aios-ctl` with automatic before/after config diffing,
     Snapper pre/post snapshot capture, and unified recording to:
       - /mnt/nvme-fast/scratch/aios_backchannel.db  (structured snapshots + op diffs)
       - /home/mknuteson/AI_OS/aios_memory.db        (change_log table)
       - /home/mknuteson/AI_OS/changes.log           (via `aios-ctl log`)
"""

from __future__ import annotations

import datetime
import glob
import hashlib
import json
import os
import platform
import re
import socket
import sqlite3
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

AI_OS_DIR = Path("/home/mknuteson/AI_OS")
MEMORY_DB = AI_OS_DIR / "aios_memory.db"
BACKCHANNEL_DB = Path(os.environ.get("AIOS_BACKCHANNEL_DB", "/mnt/nvme-fast/scratch/aios_backchannel.db"))
AIOS_CTL = "/usr/local/bin/aios-ctl"

TRACKED_CONFIG_GLOBS: tuple[str, ...] = (
    "/etc/fstab",
    "/etc/nsswitch.conf",
    "/etc/sysctl.d/*.conf",
    "/etc/modules-load.d/*.conf",
    "/etc/udev/rules.d/*.rules",
    "/etc/avahi/services/*",
    "/etc/docker/daemon.json",
    "/etc/systemd/system/aios.slice",
    "/etc/systemd/system/aios-*.service",
    "/etc/systemd/system/aios-*.timer",
    "/etc/systemd/system/antigravity-*.service",
    "/etc/systemd/system/ollama.service.d/*.conf",
    "/etc/systemd/journald.conf.d/*.conf",
    "/etc/systemd/resolved.conf.d/*.conf",
    "/usr/local/bin/aios-ctl",
    "/home/mknuteson/AI_OS/services.json",
    "/home/mknuteson/AI_OS/router_config.json",
    "/mnt/nvme-fast/scratch/cloud-stack/stash-runtime/config/config.yml",
    "/mnt/nvme-fast/scratch/cloud-stack/projects/Stash-AIServer/backend/config.env",
)

TRACKED_SYSCTLS: tuple[str, ...] = (
    "vm.dirty_bytes",
    "vm.dirty_background_bytes",
    "vm.swappiness",
    "vm.vfs_cache_pressure",
    "vm.max_map_count",
    "fs.inotify.max_user_watches",
    "fs.inotify.max_user_instances",
    "fs.inotify.max_queued_events",
    "kernel.numa_balancing",
    "kernel.sched_autogroup_enabled",
    "net.core.rmem_max",
    "net.core.wmem_max",
    "net.core.netdev_max_backlog",
    "net.core.somaxconn",
)

READONLY_VERBS = frozenset(
    {
        "version",
        "doctor",
        "telemetry",
        "audit",
        "diff",
        "rollback-info",
    }
)

MUTATING_VERBS = frozenset(
    {
        "refresh",
        "snapshot",
        "tx-begin",
        "tx-end",
        "rollback",
        "pkg-install",
        "pkg-remove",
        "pkg-upgrade",
        "unit-install",
        "unit-remove",
        "ufw-lan",
        "sysctl-tune",
        "mdns-ad",
        "ssh",
        "scx",
        "daemon",
        "service",
        "btrfs-maint",
        "backup",
        "usb",
        "flash",
        "tool",
        "udev-install",
        "log",
    }
)

ALL_ALLOWED_VERBS = READONLY_VERBS | MUTATING_VERBS


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    try:
        return _sha256_bytes(path.read_bytes())[:16]
    except OSError:
        return "unreadable"


def _run(cmd: list[str], timeout: float = 15.0) -> tuple[int, str, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except Exception as exc:
        return 1, "", str(exc)


def _connect() -> sqlite3.Connection:
    BACKCHANNEL_DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(BACKCHANNEL_DB), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS config_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            caller TEXT NOT NULL,
            reason TEXT NOT NULL,
            overall_sha256 TEXT NOT NULL,
            kernel TEXT NOT NULL,
            aios_ctl_version TEXT NOT NULL,
            scx_sched TEXT NOT NULL,
            packages_count INTEGER NOT NULL,
            packages_sha256 TEXT NOT NULL,
            units_count INTEGER NOT NULL,
            config_files_count INTEGER NOT NULL,
            ufw_sha256 TEXT NOT NULL,
            snapper_latest_id TEXT NOT NULL,
            state_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS backchannel_ops (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            op_id TEXT NOT NULL UNIQUE,
            ts TEXT NOT NULL,
            caller TEXT NOT NULL,
            reason TEXT NOT NULL,
            verb TEXT NOT NULL,
            args_json TEXT NOT NULL,
            ok INTEGER NOT NULL,
            returncode INTEGER NOT NULL,
            duration_sec REAL NOT NULL,
            snapper_pre TEXT NOT NULL,
            snapper_post TEXT NOT NULL,
            snap_before_id INTEGER,
            snap_after_id INTEGER,
            drift_count INTEGER NOT NULL DEFAULT 0,
            diff_json TEXT NOT NULL,
            rollback_cmd TEXT NOT NULL,
            output_tail TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_bc_ops_ts ON backchannel_ops(ts DESC);
        CREATE INDEX IF NOT EXISTS idx_bc_snaps_ts ON config_snapshots(ts DESC);
        """
    )
    return conn


def collect_os_config_state() -> dict[str, Any]:
    """Collect a deterministic snapshot of the host OS configuration."""
    kernel = platform.release()
    hostname = socket.gethostname()

    rc, ctl_out, _ = _run(["sudo", "-n", AIOS_CTL, "version"], timeout=5.0)
    ctl_ver = ctl_out.splitlines()[0].strip() if rc == 0 and ctl_out else "unknown"

    scx_sched = "none"
    try:
        state_p = Path("/sys/kernel/sched_ext/state")
        ops_p = Path("/sys/kernel/sched_ext/root/ops")
        if state_p.is_file() and state_p.read_text().strip() == "enabled" and ops_p.is_file():
            scx_sched = ops_p.read_text().strip() or "enabled"
    except OSError:
        pass

    # Packages (pacman -Q)
    packages: dict[str, str] = {}
    rc, pkg_out, _ = _run(["/usr/bin/pacman", "-Q"], timeout=10.0)
    if rc == 0 and pkg_out:
        for line in pkg_out.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2:
                packages[parts[0]] = parts[1]
    pkg_blob = "\n".join(f"{k}={packages[k]}" for k in sorted(packages)).encode("utf-8")
    packages_sha = _sha256_bytes(pkg_blob)[:16]

    # Critical config files
    config_files: dict[str, str] = {}
    for pattern in TRACKED_CONFIG_GLOBS:
        for match in sorted(glob.glob(pattern)):
            p = Path(match)
            if p.is_file():
                config_files[match] = _sha256_file(p)

    # Managed systemd units state
    units: dict[str, dict[str, str]] = {}
    unit_names: set[str] = set()
    for p in sorted(glob.glob("/etc/systemd/system/aios-*.service") + glob.glob("/etc/systemd/system/aios-*.timer") + glob.glob("/etc/systemd/system/antigravity-*.service")):
        unit_names.add(Path(p).name)
    for extra in ("ollama.service", "sshd.service", "tailscaled.service", "scx_loader.service"):
        unit_names.add(extra)

    if unit_names:
        sorted_units = sorted(unit_names)
        _, act_out, _ = _run(["/usr/bin/systemctl", "is-active", *sorted_units], timeout=6.0)
        _, en_out, _ = _run(["/usr/bin/systemctl", "is-enabled", *sorted_units], timeout=6.0)
        act_lines = act_out.splitlines() if act_out else []
        en_lines = en_out.splitlines() if en_out else []
        for idx, uname in enumerate(sorted_units):
            uf = Path("/etc/systemd/system") / uname
            units[uname] = {
                "active": act_lines[idx].strip() if idx < len(act_lines) else "unknown",
                "enabled": en_lines[idx].strip() if idx < len(en_lines) else "unknown",
                "file_sha": _sha256_file(uf) if uf.is_file() else "",
            }

    # Allowlisted sysctls
    sysctls: dict[str, str] = {}
    for key in TRACKED_SYSCTLS:
        p = Path("/proc/sys") / key.replace(".", "/")
        try:
            if p.is_file():
                sysctls[key] = p.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            pass

    # UFW rules + latest Snapper snapshot via `aios-ctl telemetry`
    ufw_rules: list[str] = []
    snapper_latest = ""
    rc, tel_out, _ = _run(["sudo", "-n", AIOS_CTL, "telemetry"], timeout=10.0)
    if rc == 0 and tel_out:
        section = ""
        for line in tel_out.splitlines():
            s = line.strip()
            if s.startswith("=== ") and s.endswith(" ==="):
                section = s
                continue
            if section == "=== UFW ===" and ("ALLOW" in s or "DENY" in s or "REJECT" in s or s.startswith("Status:") or s.startswith("Default:")):
                ufw_rules.append(s)
            elif section == "=== SNAPPER (latest 10) ===":
                m = re.match(r"^\s*(\d+)\s*\|", line)
                if m:
                    snapper_latest = m.group(1)

    ufw_sha = _sha256_bytes("\n".join(ufw_rules).encode("utf-8"))[:16]

    state = {
        "ts": _utc_now(),
        "hostname": hostname,
        "kernel": kernel,
        "aios_ctl_version": ctl_ver,
        "scx_sched": scx_sched,
        "packages_count": len(packages),
        "packages_sha256": packages_sha,
        "packages": packages,
        "config_files": config_files,
        "units": units,
        "sysctls": sysctls,
        "ufw_rules": ufw_rules,
        "ufw_sha256": ufw_sha,
        "snapper_latest_id": snapper_latest,
    }
    fp_payload = json.dumps(
        {
            "kernel": kernel,
            "ctl": ctl_ver,
            "scx": scx_sched,
            "pkg": packages_sha,
            "cfg": config_files,
            "units": units,
            "sysctls": sysctls,
            "ufw": ufw_sha,
        },
        sort_keys=True,
    ).encode("utf-8")
    state["overall_sha256"] = _sha256_bytes(fp_payload)[:16]
    return state


def diff_config_states(before: dict[str, Any] | None, after: dict[str, Any]) -> dict[str, Any]:
    """Compute a concise structured diff between two OS config snapshots."""
    if not before:
        return {"baseline_created": True, "has_drift": False, "change_count": 0}

    b_pkgs = before.get("packages") or {}
    a_pkgs = after.get("packages") or {}
    pkgs_added = sorted(set(a_pkgs) - set(b_pkgs))
    pkgs_removed = sorted(set(b_pkgs) - set(a_pkgs))
    pkgs_upgraded = [
        {"pkg": k, "from": b_pkgs[k], "to": a_pkgs[k]}
        for k in sorted(set(a_pkgs) & set(b_pkgs))
        if b_pkgs[k] != a_pkgs[k]
    ]

    b_cfg = before.get("config_files") or {}
    a_cfg = after.get("config_files") or {}
    cfg_added = sorted(set(a_cfg) - set(b_cfg))
    cfg_removed = sorted(set(b_cfg) - set(a_cfg))
    cfg_modified = sorted(k for k in (set(a_cfg) & set(b_cfg)) if b_cfg[k] != a_cfg[k])

    b_units = before.get("units") or {}
    a_units = after.get("units") or {}
    units_changed: list[dict[str, Any]] = []
    for u in sorted(set(b_units) | set(a_units)):
        if b_units.get(u) != a_units.get(u):
            units_changed.append({"unit": u, "before": b_units.get(u), "after": a_units.get(u)})

    b_sys = before.get("sysctls") or {}
    a_sys = after.get("sysctls") or {}
    sysctls_changed = [
        {"key": k, "from": b_sys.get(k), "to": a_sys.get(k)}
        for k in sorted(set(b_sys) | set(a_sys))
        if b_sys.get(k) != a_sys.get(k)
    ]

    b_ufw = set(before.get("ufw_rules") or [])
    a_ufw = set(after.get("ufw_rules") or [])
    ufw_added = sorted(a_ufw - b_ufw)
    ufw_removed = sorted(b_ufw - a_ufw)

    scalars_changed: dict[str, Any] = {}
    for k in ("kernel", "aios_ctl_version", "scx_sched"):
        if before.get(k) != after.get(k):
            scalars_changed[k] = {"from": before.get(k), "to": after.get(k)}

    change_count = (
        len(pkgs_added)
        + len(pkgs_removed)
        + len(pkgs_upgraded)
        + len(cfg_added)
        + len(cfg_removed)
        + len(cfg_modified)
        + len(units_changed)
        + len(sysctls_changed)
        + len(ufw_added)
        + len(ufw_removed)
        + len(scalars_changed)
    )

    return {
        "has_drift": change_count > 0,
        "change_count": change_count,
        "scalars_changed": scalars_changed,
        "packages_added": pkgs_added[:50],
        "packages_removed": pkgs_removed[:50],
        "packages_upgraded": pkgs_upgraded[:50],
        "config_files_added": cfg_added,
        "config_files_removed": cfg_removed,
        "config_files_modified": cfg_modified,
        "units_changed": units_changed,
        "sysctls_changed": sysctls_changed,
        "ufw_added": ufw_added,
        "ufw_removed": ufw_removed,
    }


def _summarize_snapshot_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "ts": row["ts"],
        "caller": row["caller"],
        "reason": row["reason"],
        "overall_sha256": row["overall_sha256"],
        "kernel": row["kernel"],
        "aios_ctl_version": row["aios_ctl_version"],
        "scx_sched": row["scx_sched"],
        "packages_count": row["packages_count"],
        "packages_sha256": row["packages_sha256"],
        "units_count": row["units_count"],
        "config_files_count": row["config_files_count"],
        "ufw_sha256": row["ufw_sha256"],
        "snapper_latest_id": row["snapper_latest_id"],
    }


def _save_snapshot(conn: sqlite3.Connection, state: dict[str, Any], reason: str, caller: str) -> int:
    cur = conn.execute(
        """
        INSERT INTO config_snapshots (
            ts, caller, reason, overall_sha256, kernel, aios_ctl_version, scx_sched,
            packages_count, packages_sha256, units_count, config_files_count,
            ufw_sha256, snapper_latest_id, state_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            state["ts"],
            caller,
            reason,
            state["overall_sha256"],
            state["kernel"],
            state["aios_ctl_version"],
            state["scx_sched"],
            state["packages_count"],
            state["packages_sha256"],
            len(state.get("units") or {}),
            len(state.get("config_files") or {}),
            state["ufw_sha256"],
            state.get("snapper_latest_id") or "",
            json.dumps(state, separators=(",", ":")),
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def _latest_snapshot(conn: sqlite3.Connection) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    row = conn.execute("SELECT * FROM config_snapshots ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return None, None
    return _summarize_snapshot_row(row), json.loads(row["state_json"])


def capture_snapshot(reason: str = "manual baseline", caller: str = "antigravity") -> dict[str, Any]:
    state = collect_os_config_state()
    conn = _connect()
    try:
        prev_meta, prev_state = _latest_snapshot(conn)
        diff = diff_config_states(prev_state, state)
        snap_id = _save_snapshot(conn, state, reason=reason, caller=caller)
        return {
            "ok": True,
            "snapshot_id": snap_id,
            "previous_snapshot_id": prev_meta["id"] if prev_meta else None,
            "overall_sha256": state["overall_sha256"],
            "kernel": state["kernel"],
            "aios_ctl_version": state["aios_ctl_version"],
            "scx_sched": state["scx_sched"],
            "packages_count": state["packages_count"],
            "units_count": len(state.get("units") or {}),
            "config_files_count": len(state.get("config_files") or {}),
            "snapper_latest_id": state.get("snapper_latest_id") or "",
            "diff": diff,
        }
    finally:
        conn.close()


def get_live_state_and_drift() -> dict[str, Any]:
    live = collect_os_config_state()
    conn = _connect()
    try:
        base_meta, base_state = _latest_snapshot(conn)
        if base_meta is None:
            snap_id = _save_snapshot(conn, live, reason="initial auto-baseline", caller="system")
            base_meta, base_state = _latest_snapshot(conn)
        drift = diff_config_states(base_state, live)
        ops = [
            {
                "op_id": r["op_id"],
                "ts": r["ts"],
                "caller": r["caller"],
                "reason": r["reason"],
                "verb": r["verb"],
                "args": json.loads(r["args_json"]),
                "ok": bool(r["ok"]),
                "returncode": r["returncode"],
                "duration_sec": r["duration_sec"],
                "snapper_pre": r["snapper_pre"],
                "snapper_post": r["snapper_post"],
                "drift_count": r["drift_count"],
                "rollback_cmd": r["rollback_cmd"],
            }
            for r in conn.execute("SELECT * FROM backchannel_ops ORDER BY id DESC LIMIT 10").fetchall()
        ]
        snap_count = conn.execute("SELECT COUNT(*) FROM config_snapshots").fetchone()[0]
        ops_count = conn.execute("SELECT COUNT(*) FROM backchannel_ops").fetchone()[0]
        return {
            "ok": True,
            "db_path": str(BACKCHANNEL_DB),
            "snapshots_total": snap_count,
            "ops_total": ops_count,
            "baseline": base_meta,
            "live_summary": {
                "ts": live["ts"],
                "hostname": live["hostname"],
                "kernel": live["kernel"],
                "aios_ctl_version": live["aios_ctl_version"],
                "scx_sched": live["scx_sched"],
                "overall_sha256": live["overall_sha256"],
                "packages_count": live["packages_count"],
                "packages_sha256": live["packages_sha256"],
                "units_count": len(live["units"]),
                "config_files_count": len(live["config_files"]),
                "ufw_rules_count": len(live["ufw_rules"]),
                "ufw_sha256": live["ufw_sha256"],
                "snapper_latest_id": live["snapper_latest_id"],
            },
            "drift": drift,
            "recent_ops": ops,
        }
    finally:
        conn.close()


def _record_memory_changelog(area: str, summary: str, artifacts: list[str], verification: str, rollback_note: str) -> None:
    if not MEMORY_DB.is_file():
        return
    try:
        conn = sqlite3.connect(str(MEMORY_DB), timeout=5.0)
        conn.execute(
            "INSERT INTO change_log (timestamp, area, summary, artifacts_json, verification, rollback_note) VALUES (?, ?, ?, ?, ?, ?)",
            (_utc_now(), area, summary[:500], json.dumps(artifacts), verification[:500], rollback_note[:300]),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass


def _parse_snapper_ids(output: str) -> tuple[str, str]:
    pre = ""
    post = ""
    m_pre = re.search(r"pre=#(\d+)", output)
    m_post = re.search(r"post=#(\d+)", output)
    if m_pre:
        pre = m_pre.group(1)
    if m_post:
        post = m_post.group(1)
    return pre, post


def execute_backchannel_op(
    args: list[str],
    *,
    reason: str = "",
    caller: str = "antigravity",
    dry_run: bool = False,
    timeout: float = 120.0,
) -> tuple[int, dict[str, Any]]:
    clean = [str(a).strip() for a in args if str(a).strip()]
    if not clean:
        return 400, {"ok": False, "error": "args list required"}
    verb = clean[0]
    if verb not in ALL_ALLOWED_VERBS:
        return 400, {"ok": False, "error": f"Disallowed backchannel verb '{verb}'. Allowed: {', '.join(sorted(ALL_ALLOWED_VERBS))}"}
    if len(clean) >= 2 and verb == "usb" and clean[1] == "watch":
        return 400, {"ok": False, "error": "'usb watch' streams indefinitely and cannot run over RPC"}

    is_mutating = verb in MUTATING_VERBS and not (verb == "ssh" and len(clean) >= 2 and clean[1] == "status") and not (verb == "scx" and (len(clean) == 1 or clean[1] == "get")) and not (verb == "daemon" and len(clean) >= 2 and clean[1] == "status") and not (verb == "service" and len(clean) >= 2 and clean[1] == "status") and not (verb == "usb" and len(clean) >= 2 and clean[1] in ("list", "resolve")) and not (verb == "tool" and len(clean) >= 2 and clean[1] == "doctor") and not (verb == "flash" and len(clean) >= 2 and clean[1] in ("status", "verify"))

    if dry_run:
        return 200, {
            "ok": True,
            "dry_run": True,
            "verb": verb,
            "mutating": is_mutating,
            "command": ["sudo", "-n", AIOS_CTL, *clean],
            "reason": reason,
            "caller": caller,
        }

    op_id = f"bc-{uuid.uuid4().hex[:10]}"
    conn = _connect()
    try:
        snap_before_id: int | None = None
        state_before: dict[str, Any] | None = None
        if is_mutating:
            state_before = collect_os_config_state()
            snap_before_id = _save_snapshot(conn, state_before, reason=f"pre:{op_id} {' '.join(clean[:3])}", caller=caller)

        t0 = time.monotonic()
        rc, out, err = _run(["sudo", "-n", AIOS_CTL, *clean], timeout=timeout)
        dt = round(time.monotonic() - t0, 2)
        combined = (out + ("\n" + err if err else "")).strip()
        snap_pre, snap_post = _parse_snapper_ids(combined)

        snap_after_id: int | None = None
        diff: dict[str, Any] = {"has_drift": False, "change_count": 0}
        if is_mutating:
            state_after = collect_os_config_state()
            snap_after_id = _save_snapshot(conn, state_after, reason=f"post:{op_id} {' '.join(clean[:3])}", caller=caller)
            diff = diff_config_states(state_before, state_after)

        rollback_cmd = f"sudo /usr/local/bin/aios-ctl rollback {snap_pre}" if snap_pre else ""
        conn.execute(
            """
            INSERT INTO backchannel_ops (
                op_id, ts, caller, reason, verb, args_json, ok, returncode, duration_sec,
                snapper_pre, snapper_post, snap_before_id, snap_after_id, drift_count,
                diff_json, rollback_cmd, output_tail
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                op_id,
                _utc_now(),
                caller,
                reason or f"backchannel {verb}",
                verb,
                json.dumps(clean),
                1 if rc == 0 else 0,
                rc,
                dt,
                snap_pre,
                snap_post,
                snap_before_id,
                snap_after_id,
                int(diff.get("change_count") or 0),
                json.dumps(diff, separators=(",", ":")),
                rollback_cmd,
                combined[-8000:],
            ),
        )
        conn.commit()

        if is_mutating and verb != "log":
            outcome = f"{'ok' if rc == 0 else f'err rc={rc}'} ({dt}s, drift={diff.get('change_count', 0)}" + (f", pre=#{snap_pre} post=#{snap_post}" if snap_pre else "") + ")"
            _run(["sudo", "-n", AIOS_CTL, "log", f"backchannel:{op_id} {' '.join(clean[:4])}", f"{outcome} {reason}".strip()], timeout=8.0)
            _record_memory_changelog(
                area="backchannel",
                summary=f"[{op_id}] ({caller}) aios-ctl {' '.join(clean)} — {reason or outcome}",
                artifacts=diff.get("config_files_modified", []) + diff.get("packages_added", []) + diff.get("packages_removed", []),
                verification=outcome,
                rollback_note=rollback_cmd,
            )

        res = {
            "ok": rc == 0,
            "op_id": op_id,
            "verb": verb,
            "args": clean,
            "mutating": is_mutating,
            "returncode": rc,
            "duration_sec": dt,
            "snapper_pre": snap_pre,
            "snapper_post": snap_post,
            "snap_before_id": snap_before_id,
            "snap_after_id": snap_after_id,
            "diff": diff,
            "rollback_cmd": rollback_cmd,
            "output": combined[:12000],
        }
        return (200 if rc == 0 else 400), res
    finally:
        conn.close()


def list_history(limit: int = 25) -> dict[str, Any]:
    lim = max(1, min(100, int(limit)))
    conn = _connect()
    try:
        ops = [
            {
                "op_id": r["op_id"],
                "ts": r["ts"],
                "caller": r["caller"],
                "reason": r["reason"],
                "verb": r["verb"],
                "args": json.loads(r["args_json"]),
                "ok": bool(r["ok"]),
                "returncode": r["returncode"],
                "duration_sec": r["duration_sec"],
                "snapper_pre": r["snapper_pre"],
                "snapper_post": r["snapper_post"],
                "snap_before_id": r["snap_before_id"],
                "snap_after_id": r["snap_after_id"],
                "drift_count": r["drift_count"],
                "diff": json.loads(r["diff_json"]),
                "rollback_cmd": r["rollback_cmd"],
                "output_tail": r["output_tail"][-1200:],
            }
            for r in conn.execute("SELECT * FROM backchannel_ops ORDER BY id DESC LIMIT ?", (lim,)).fetchall()
        ]
        snaps = [
            _summarize_snapshot_row(r)
            for r in conn.execute("SELECT * FROM config_snapshots ORDER BY id DESC LIMIT ?", (min(lim, 20),)).fetchall()
        ]
        return {"ok": True, "ops": ops, "snapshots": snaps}
    finally:
        conn.close()
