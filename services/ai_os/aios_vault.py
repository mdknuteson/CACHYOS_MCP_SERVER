#!/usr/bin/env python3
"""
aios_vault.py - AI_OS 3-2-1 Encrypted Backup & Archive Vault Engine (Track C)

Architecture:
  - Tier 1 (Bootable OS): Limine + Snapper on / (handled by aios-ctl + 10-limine-snapper-sync)
  - Tier 2 (Local Encrypted Dedup Vault): restic repository on /mnt/sas3008/AI_OS/archives/restic-repo
    (14.5 TiB Btrfs RAID10) with consistent SQLite online-backup staging and automated pruning/verification.
  - Tier 3 (Off-Site Cloud Push): optional batch `rclone sync` of the ALREADY-ENCRYPTED restic repo
    and SHA256SUMS-verified daily backups (never FUSE-mounted; zero Baloo/rclone cache churn).

Secret Hygiene:
  - Repository password is stored strictly in a 0600 keyfile outside Git, SQLite, and the repo itself
    (default: ~/.config/aios/vault.key, override with AIOS_VAULT_PASSWORD_FILE).
  - Never prints or logs key contents. Excludes vault.key, secrets.env, and bridge tokens from backups.

Usage:
  aios_vault.py init
  aios_vault.py backup [--tag TAG] [--no-prune]
  aios_vault.py verify [--subset 5%]
  aios_vault.py snapshots
  aios_vault.py prune
  aios_vault.py cloud-sync [--remote REMOTE:PATH] [--dry-run]
  aios_vault.py status
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

AI_OS_DIR = Path("/home/mknuteson/AI_OS")
CONFIG_PATH = AI_OS_DIR / "vault_config.json"
DEFAULT_KEY_PATH = Path.home() / ".config" / "aios" / "vault.key"
STAGE_DIR = Path("/mnt/nvme-fast/scratch/vault-stage")
RESTIC_CACHE_DIR = Path("/mnt/nvme-fast/scratch/restic-cache")

sys.path.insert(0, str(AI_OS_DIR))
try:
    import aios_memory  # type: ignore
except Exception:
    aios_memory = None


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.is_file():
        raise FileNotFoundError(f"Missing vault config: {CONFIG_PATH}")
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def get_password_file(cli_override: str | None = None) -> Path:
    env_override = os.environ.get("AIOS_VAULT_PASSWORD_FILE", "").strip()
    if cli_override:
        return Path(cli_override).expanduser()
    if env_override:
        return Path(env_override).expanduser()
    return DEFAULT_KEY_PATH


def ensure_password_file(key_path: Path, create: bool = False) -> Path:
    if key_path.is_file():
        os.chmod(key_path, 0o600)
        return key_path
    if not create:
        raise FileNotFoundError(
            f"Vault password file not found: {key_path}. Run `aios_vault.py init` first."
        )
    key_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(key_path.parent, 0o700)
    pw = secrets.token_urlsafe(48)
    fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, (pw + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    print(f"Generated sealed 384-bit vault keyfile: {key_path} (mode 0600)")
    print("IMPORTANT: Back up this keyfile offline (e.g. password manager) — encrypted backups cannot be restored without it.")
    return key_path


def restic_env(cfg: dict[str, Any], key_path: Path) -> dict[str, str]:
    RESTIC_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["RESTIC_REPOSITORY"] = str(cfg["repo_path"])
    env["RESTIC_PASSWORD_FILE"] = str(key_path)
    env["RESTIC_CACHE_DIR"] = str(RESTIC_CACHE_DIR)
    env["GOMAXPROCS"] = str(cfg.get("gomaxprocs", 8))
    return env


def run_restic(
    args: list[str],
    cfg: dict[str, Any],
    key_path: Path,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    cmd = ["restic", *args]
    return subprocess.run(
        cmd,
        env=restic_env(cfg, key_path),
        text=True,
        capture_output=capture,
        check=False,
    )


def stage_sqlite_databases(cfg: dict[str, Any]) -> list[str]:
    """Create consistent online snapshots of live SQLite DBs before restic reads them."""
    STAGE_DIR.mkdir(parents=True, exist_ok=True)
    staged: list[str] = []
    for raw_db in cfg.get("sqlite_dbs", []):
        src_path = Path(raw_db)
        if not src_path.is_file() or not os.access(src_path, os.R_OK):
            continue
        dst_name = src_path.as_posix().lstrip("/").replace("/", "__")
        dst_path = STAGE_DIR / dst_name
        tmp_path = STAGE_DIR / (dst_name + ".tmp")
        try:
            src_conn = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=10.0)
            dst_conn = sqlite3.connect(str(tmp_path))
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
                src_conn.close()
            os.replace(tmp_path, dst_path)
            staged.append(str(dst_path))
        except Exception as exc:
            print(f"[warn] SQLite staging skipped for {src_path}: {exc}", file=sys.stderr)
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
    return staged


def record_experiment(name: str, status: str, duration_sec: float, metrics: dict[str, Any], notes: str) -> None:
    if aios_memory is None:
        return
    try:
        run_id = f"vault_{int(time.time())}_{secrets.token_hex(3)}"
        conn = aios_memory.connect_rw()
        try:
            conn.execute(
                """
                INSERT INTO experiments (run_id, name, mode, numa_policy, status, duration_sec, peak_rss_mb, metrics_json, notes, artifact_dir, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    name,
                    "host",
                    "auto",
                    status,
                    round(duration_sec, 3),
                    0.0,
                    json.dumps(metrics),
                    notes,
                    "",
                    utc_now(),
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        print(f"[warn] Could not log vault event to aios_memory.db: {exc}", file=sys.stderr)


def cmd_init(cfg: dict[str, Any], key_path: Path) -> int:
    ensure_password_file(key_path, create=True)
    repo = Path(cfg["repo_path"])
    repo.parent.mkdir(parents=True, exist_ok=True)
    if (repo / "config").is_file():
        print(f"Restic repository already initialized at {repo}")
        return 0
    proc = run_restic(["init"], cfg, key_path, capture=True)
    if proc.returncode != 0:
        print(proc.stderr or proc.stdout, file=sys.stderr)
        return proc.returncode
    print(proc.stdout.strip())
    return 0


def cmd_backup(cfg: dict[str, Any], key_path: Path, tag: str | None, do_prune: bool) -> int:
    ensure_password_file(key_path, create=False)
    t0 = time.monotonic()

    staged = stage_sqlite_databases(cfg)
    targets: list[str] = []
    skipped: list[str] = []
    for raw in cfg.get("include_paths", []):
        p = Path(raw)
        if p.exists() and os.access(p, os.R_OK):
            targets.append(str(p))
        else:
            skipped.append(raw)
    if staged:
        targets.append(str(STAGE_DIR))

    if not targets:
        print("ERROR: No readable backup targets found.", file=sys.stderr)
        return 1

    args = [
        "backup",
        "--json",
        "--one-file-system",
        "--exclude-caches",
        "--tag",
        tag or "scheduled",
        "--tag",
        "aios-vault",
    ]
    for pat in cfg.get("exclude_patterns", []):
        args += ["--exclude", pat]
    args += targets

    proc = run_restic(args, cfg, key_path, capture=True)
    dur = time.monotonic() - t0

    summary: dict[str, Any] = {}
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
            if obj.get("message_type") == "summary":
                summary = obj
        except json.JSONDecodeError:
            continue

    ok = proc.returncode in (0, 3)  # 3 = completed with some unreadable files warned
    metrics = {
        "returncode": proc.returncode,
        "snapshot_id": summary.get("snapshot_id", "")[:12],
        "files_new": summary.get("files_new", 0),
        "files_changed": summary.get("files_changed", 0),
        "files_unmodified": summary.get("files_unmodified", 0),
        "data_added_mb": round((summary.get("data_added", 0) or 0) / (1024 * 1024), 2),
        "total_bytes_processed_mb": round((summary.get("total_bytes_processed", 0) or 0) / (1024 * 1024), 2),
        "staged_dbs": len(staged),
        "targets_count": len(targets),
        "skipped_unreadable": skipped,
    }
    record_experiment(
        "aios_vault_backup",
        "ok" if ok else "failed",
        dur,
        metrics,
        f"Encrypted restic backup to {cfg['repo_path']} (tag={tag or 'scheduled'})",
    )

    if not ok:
        print(proc.stderr or proc.stdout, file=sys.stderr)
        return proc.returncode

    print(json.dumps({"ok": True, "duration_sec": round(dur, 2), **metrics}, indent=2))
    if do_prune:
        return cmd_prune(cfg, key_path)
    return 0


def cmd_prune(cfg: dict[str, Any], key_path: Path) -> int:
    ensure_password_file(key_path, create=False)
    ret = cfg.get("retention", {})
    args = [
        "forget",
        "--prune",
        "--keep-daily",
        str(ret.get("keep_daily", 7)),
        "--keep-weekly",
        str(ret.get("keep_weekly", 4)),
        "--keep-monthly",
        str(ret.get("keep_monthly", 6)),
    ]
    proc = run_restic(args, cfg, key_path, capture=True)
    if proc.returncode != 0:
        print(proc.stderr or proc.stdout, file=sys.stderr)
        return proc.returncode
    print("Prune/retention check complete.")
    return 0


def cmd_verify(cfg: dict[str, Any], key_path: Path, subset: str) -> int:
    ensure_password_file(key_path, create=False)
    t0 = time.monotonic()
    proc = run_restic(["check", f"--read-data-subset={subset}"], cfg, key_path, capture=True)
    dur = time.monotonic() - t0
    ok = proc.returncode == 0
    metrics = {"subset": subset, "returncode": proc.returncode}
    record_experiment(
        "aios_vault_verify",
        "ok" if ok else "failed",
        dur,
        metrics,
        f"Restic integrity check ({subset}) on {cfg['repo_path']}",
    )
    if not ok:
        print(proc.stderr or proc.stdout, file=sys.stderr)
        return proc.returncode
    print(proc.stdout.strip() or f"Integrity check ({subset}) PASSED in {dur:.2f}s")
    return 0


def cmd_snapshots(cfg: dict[str, Any], key_path: Path) -> int:
    ensure_password_file(key_path, create=False)
    proc = run_restic(["snapshots", "--compact"], cfg, key_path, capture=False)
    return proc.returncode


def cmd_cloud_sync(cfg: dict[str, Any], remote_override: str | None, dry_run: bool) -> int:
    remote = (remote_override or cfg.get("cloud_remote") or "").strip()
    if not remote:
        print(
            "No cloud_remote configured yet in vault_config.json (or pass --remote <rclone_remote:path>). Skipping off-site sync."
        )
        return 0
    repo = str(cfg["repo_path"])
    bwlimit = str(cfg.get("cloud_bwlimit", "10M"))
    cmd = [
        "rclone",
        "sync",
        repo,
        remote,
        "--transfers",
        "4",
        "--checkers",
        "8",
        "--fast-list",
        "--bwlimit",
        bwlimit,
        "--stats-one-line",
    ]
    if dry_run:
        cmd.append("--dry-run")
    rclone_cfg = (cfg.get("rclone_config") or "").strip()
    if rclone_cfg:
        cmd += ["--config", rclone_cfg]

    t0 = time.monotonic()
    proc = subprocess.run(cmd, text=True, capture_output=True, check=False)
    dur = time.monotonic() - t0
    ok = proc.returncode == 0
    record_experiment(
        "aios_vault_cloud_sync",
        "ok" if ok else "failed",
        dur,
        {"remote": remote, "dry_run": dry_run, "returncode": proc.returncode},
        f"Encrypted rclone batch sync -> {remote}",
    )
    if proc.stdout:
        print(proc.stdout.strip())
    if not ok:
        print(proc.stderr, file=sys.stderr)
        return proc.returncode
    return 0


def cmd_status(cfg: dict[str, Any], key_path: Path) -> int:
    repo = Path(cfg["repo_path"])
    info: dict[str, Any] = {
        "repo_path": str(repo),
        "repo_initialized": (repo / "config").is_file(),
        "keyfile_exists": key_path.is_file(),
        "keyfile_path": str(key_path),
        "cloud_remote": cfg.get("cloud_remote") or "(not configured)",
        "retention": cfg.get("retention", {}),
    }
    if info["repo_initialized"] and info["keyfile_exists"]:
        proc = run_restic(["snapshots", "--json"], cfg, key_path, capture=True)
        if proc.returncode == 0 and proc.stdout.strip():
            snaps = json.loads(proc.stdout)
            info["snapshot_count"] = len(snaps)
            if snaps:
                last = snaps[-1]
                info["latest_snapshot"] = {
                    "id": last.get("short_id"),
                    "time": last.get("time"),
                    "tags": last.get("tags", []),
                    "paths": last.get("paths", []),
                }
        stats = run_restic(["stats", "--mode", "raw-data", "--json"], cfg, key_path, capture=True)
        if stats.returncode == 0 and stats.stdout.strip():
            st = json.loads(stats.stdout)
            info["repo_raw_size_mb"] = round((st.get("total_size", 0) or 0) / (1024 * 1024), 2)
            info["total_blobs"] = st.get("total_blob_count", 0)
    print(json.dumps(info, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="AI_OS 3-2-1 Encrypted Backup Vault (restic + rclone)")
    parser.add_argument("--password-file", default=None, help="Override path to 0600 vault keyfile")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="Initialize keyfile (if missing) and encrypted restic repo on SAS3008")

    p_bk = sub.add_parser("backup", help="Stage SQLite DBs and run encrypted restic backup")
    p_bk.add_argument("--tag", default=None, help="Snapshot tag (default: scheduled)")
    p_bk.add_argument("--no-prune", action="store_true", help="Skip retention prune after backup")

    p_ver = sub.add_parser("verify", help="Verify repository data integrity")
    p_ver.add_argument("--subset", default="5%", help="Read-data subset (e.g. 5%%, 10%%, 100%%)")

    sub.add_parser("snapshots", help="List encrypted snapshots")
    sub.add_parser("prune", help="Apply retention policy and prune old pack data")

    p_cloud = sub.add_parser("cloud-sync", help="Batch-sync encrypted restic repo to off-site cloud remote via rclone")
    p_cloud.add_argument("--remote", default=None, help="Override rclone remote:path")
    p_cloud.add_argument("--dry-run", action="store_true", help="Dry-run rclone sync")

    sub.add_parser("status", help="JSON status summary of vault repository")

    args = parser.parse_args()
    cfg = load_config()
    key_path = get_password_file(args.password_file)

    if args.cmd == "init":
        return cmd_init(cfg, key_path)
    if args.cmd == "backup":
        return cmd_backup(cfg, key_path, args.tag, not args.no_prune)
    if args.cmd == "verify":
        return cmd_verify(cfg, key_path, args.subset)
    if args.cmd == "snapshots":
        return cmd_snapshots(cfg, key_path)
    if args.cmd == "prune":
        return cmd_prune(cfg, key_path)
    if args.cmd == "cloud-sync":
        return cmd_cloud_sync(cfg, args.remote, args.dry_run)
    if args.cmd == "status":
        return cmd_status(cfg, key_path)
    return 2


if __name__ == "__main__":
    sys.exit(main())
