#!/usr/bin/env python3
"""
aios_workspace_sync.py - Phase D: one-way live -> SAS archival mirror (canonical workspace).

Live canonical tree: /home/mknuteson/AI_OS
Read-only mirror:      /mnt/sas3008/AI_OS/live-mirror/
Pointer manifest:      /mnt/sas3008/AI_OS/workspace_canonical.json

Never copies secrets, vault keys, or os_knowledge.db.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

AI_OS_DIR = Path("/home/mknuteson/AI_OS")
CONFIG_PATH = AI_OS_DIR / "workspace_sync.json"


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def load_config() -> dict[str, Any]:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def paths(cfg: dict[str, Any]) -> tuple[Path, Path, Path]:
    live = Path(cfg["live_root"])
    archive = Path(cfg["archive_root"])
    mirror = archive / cfg["mirror_rel"]
    return live, archive, mirror


def status(cfg: dict[str, Any]) -> dict[str, Any]:
    live, archive, mirror = paths(cfg)
    stamp = mirror / ".sync_stamp.json"
    canon = archive / "workspace_canonical.json"
    out: dict[str, Any] = {
        "canonical_live": str(live),
        "archive_mirror": str(mirror),
        "mirror_exists": mirror.is_dir(),
        "stamp": json.loads(stamp.read_text()) if stamp.is_file() else None,
        "canonical_manifest": json.loads(canon.read_text()) if canon.is_file() else None,
    }
    return out


def run_sync(cfg: dict[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
    live, archive, mirror = paths(cfg)
    if not live.is_dir():
        raise FileNotFoundError(f"Live root missing: {live}")
    if not archive.is_dir():
        raise FileNotFoundError(f"Archive root missing: {archive}")

    mirror.mkdir(parents=True, exist_ok=True)
    excludes = list(cfg.get("rsync_excludes") or [])
    cmd = ["rsync", "-a", "--delete", "--info=stats2"]
    if dry_run:
        cmd.append("--dry-run")
    for ex in excludes:
        cmd.extend(["--exclude", ex])
    cmd.extend([f"{live}/", f"{mirror}/"])

    proc = subprocess.run(cmd, text=True, capture_output=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"rsync failed ({proc.returncode}): {proc.stderr[-2000:] or proc.stdout[-2000:]}")

    copied_root: list[str] = []
    for rel in cfg.get("archive_root_files") or []:
        src = live / rel
        if src.is_file():
            dst = archive / rel
            if not dry_run:
                if dst.is_symlink():
                    dst.unlink()
                shutil.copy2(src, dst)
            copied_root.append(rel)

    if cfg.get("memory_db_copy") and not dry_run:
        mem = live / "aios_memory.db"
        if mem.is_file():
            dst_mem = mirror / "aios_memory.db"
            if dst_mem.is_symlink():
                dst_mem.unlink()
            shutil.copy2(mem.resolve(), dst_mem)

    stamp = {
        "synced_at": utc_now(),
        "live_root": str(live),
        "mirror": str(mirror),
        "dry_run": dry_run,
        "rsync_tail": (proc.stdout or "").splitlines()[-8:],
    }
    manifest = {
        "canonical_live": str(live),
        "archive_mirror": str(mirror),
        "cursor_open_preferred": str(live),
        "cursor_archive_fallback": str(mirror),
        "last_sync_utc": stamp["synced_at"],
        "phase": "D",
    }

    rag_result: dict[str, Any] | None = None
    if not dry_run:
        (mirror / ".sync_stamp.json").write_text(json.dumps(stamp, indent=2), encoding="utf-8")
        (archive / "workspace_canonical.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        rag_bin = Path("/mnt/nvme-fast/venvs/compute/bin/python")
        rag_script = AI_OS_DIR / "aios_rag.py"
        if rag_bin.is_file() and rag_script.is_file():
            rag_proc = subprocess.run(
                [str(rag_bin), str(rag_script), "index"],
                text=True,
                capture_output=True,
                timeout=900,
                check=False,
            )
            rag_result = {"returncode": rag_proc.returncode, "tail": (rag_proc.stdout or rag_proc.stderr or "")[-500:]}

    if not dry_run:
        try:
            sys.path.insert(0, str(AI_OS_DIR))
            import aios_memory

            conn = aios_memory.connect_rw()
            with conn:
                aios_memory.add_change(
                    conn,
                    "storage",
                    "SAS live-mirror workspace sync",
                    [str(mirror)],
                    stamp["synced_at"],
                    "one-way rsync; canonical live remains /home/mknuteson/AI_OS",
                )
                aios_memory.add_journal_entry(
                    conn,
                    0.5,
                    "land_sync",
                    {"mirror": str(mirror), "rag": rag_result},
                    "Workspace mirror pushed to SAS; operator leases, Mack holds the map.",
                    "No audits requested — only continuity.",
                )
                aios_memory.rebuild_fts(conn)
            conn.close()
        except Exception:
            pass

    if rag_result is not None:
        stamp["rag_index"] = rag_result

    return {"ok": True, "stamp": stamp, "manifest": manifest, "copied_root_files": copied_root}


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS live -> SAS workspace mirror")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--status", action="store_true")
    args = p.parse_args()
    cfg = load_config()
    if args.status:
        print(json.dumps(status(cfg), indent=2))
        return 0
    result = run_sync(cfg, dry_run=args.dry_run)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())