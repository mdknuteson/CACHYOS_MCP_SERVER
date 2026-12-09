#!/usr/bin/env python3
"""Package, secret-audit, and publish the AI_OS project for Google Antigravity.

Targets:
  1. Clean staged tree + deterministic <8 MiB .zip bundle (for Antigravity Uploaded Files)
  2. Google Drive via rclone (for Antigravity Remote Project Google Drive Resources)
  3. Private GitHub monorepo via gh/git (for full R/W Antigravity Remote Agent checkouts)
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Iterable

EXPORT_ROOT = Path("/mnt/nvme-fast/scratch/antigravity-export")
STAGE_DIR = EXPORT_ROOT / "AI_OS_Antigravity"
BUNDLES_DIR = EXPORT_ROOT / "bundles"
GH_REPO_DIR = EXPORT_ROOT / "repo"

AI_OS_SRC = Path("/mnt/nvme-fast/cloud-stack/AI_OS_LINUX")
CONSOLE_SRC = Path("/mnt/nvme-fast/cloud-stack/antigravity-web-console")
SCRATCH_STACK_SRC = Path("/mnt/nvme-fast/scratch/cloud-stack")
MEMORY_DB_PATH = AI_OS_SRC / "aios_memory.db"

MAX_ZIP_BYTES = 8 * 1024 * 1024  # 8 MiB Antigravity Uploaded Files single-file limit

# Directories skipped during staging
COMMON_SKIP_DIRS = {
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    ".pio",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
}

AI_OS_SKIP_DIRS = COMMON_SKIP_DIRS | {"archive_stale", "research"}
CONSOLE_SKIP_DIRS = COMMON_SKIP_DIRS | {".claude", ".cursor"}
SCRATCH_STACK_SKIP_DIRS = COMMON_SKIP_DIRS | {"stash-runtime", "projects", "stash-ai-server", "config"}

# Filenames / suffixes always excluded from staging
SKIP_EXACT_NAMES = {
    ".g4b_probe",
    ".sbx_probe",
    "token",
    "creds.txt",
    "rclone.conf",
    ".aios_bridge_token",
    "os_knowledge.db",
    "aios_memory.db",
    "console.db",
    "mack_interior.db",
    "grok_personal.db",
    "grok_personal_rag.duckdb",
}

SKIP_SUFFIXES = (
    ".pyc",
    ".pyo",
    ".db",
    ".db-wal",
    ".db-shm",
    ".db.tmp",
    ".sqlite",
    ".sqlite-wal",
    ".sqlite-shm",
    ".duckdb",
    ".bak",
    ".restored",
    ".key",
    ".pem",
)

SKIP_REGEX_NAMES = [
    re.compile(r"^t[1-5]\.sh$"),
    re.compile(r"^sbx.*\.sh$"),
    re.compile(r".*\.env$"),  # *.env excluded (secrets.env.example is .example, allowed)
    re.compile(r".*secret.*(?<!\.example)$", re.IGNORECASE),
]

HOST_BINS = [
    Path("/usr/local/bin/aios"),
    Path("/usr/local/bin/aios-ctl"),
    Path("/usr/local/bin/aios-refresh"),
    Path("/usr/local/bin/aios-session-boot"),
]

SYSTEMD_SKIP_UNITS = {
    "aios-g4b-probe.service",
    "antigravity-sbxprobe.service",
}

# Fail-closed secret audit patterns (never print matched values!)
FORBIDDEN_STAGE_NAME_PATTERNS = [
    ("forbidden_env_file", re.compile(r"(^|/)[^/]+\.env$", re.IGNORECASE)),
    ("forbidden_key_or_pem", re.compile(r"(^|/)[^/]+\.(key|pem|p12|pfx)$", re.IGNORECASE)),
    ("forbidden_ssh_key", re.compile(r"(^|/)(id_rsa|id_ed25519|id_ecdsa)(\.priv)?$", re.IGNORECASE)),
    ("forbidden_creds_file", re.compile(r"(^|/)(creds\.txt|rclone\.conf|token|\.aios_bridge_token)$", re.IGNORECASE)),
    ("forbidden_private_db", re.compile(r"(^|/)(grok_personal|mack_interior|console\.db|os_knowledge\.db)", re.IGNORECASE)),
    ("forbidden_secret_file", re.compile(r"(^|/)[^/]*secret[^/]*(?<!\.example)$", re.IGNORECASE)),
]

SECRET_CONTENT_PATTERNS = [
    ("private_key_block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("openai_or_anthropic_key", re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{24,}\b")),
    ("xai_api_key", re.compile(r"\bxai-[A-Za-z0-9_-]{24,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b")),
    ("github_fine_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}\b")),
    ("tailscale_key", re.compile(r"\btskey-(?:auth|api|client)-[A-Za-z0-9_-]{16,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    (
        "hardcoded_secret_assignment",
        re.compile(
            r"^(?!\s*#)\s*(?:export\s+)?[A-Z0-9_]*(?:API_KEY|SECRET_KEY|ACCESS_TOKEN|AUTH_TOKEN|PASSWORD)\s*=\s*['\"]([^'\"\s$]{16,})['\"]"
        ),
    ),
]

PLACEHOLDER_SUBSTRINGS = (
    "example",
    "changeme",
    "change_me",
    "replace_me",
    "your_",
    "redacted",
    "placeholder",
    "dummy",
    "sample",
    "xxxx",
    "00000000",
    "12345678",
)


def run_cmd(cmd: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, text=True, capture_output=True, check=check)


def git_rev_short(repo: Path) -> str:
    try:
        r = run_cmd(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"], check=True)
        dirty = run_cmd(["git", "-C", str(repo), "status", "--porcelain"], check=True).stdout.strip()
        return f"{r.stdout.strip()}{'-dirty' if dirty else ''}"
    except Exception:
        return "unknown"


def should_skip_file(path: Path) -> bool:
    name = path.name
    if name in SKIP_EXACT_NAMES:
        return True
    if any(name.endswith(sfx) for sfx in SKIP_SUFFIXES):
        return True
    if any(rx.match(name) for rx in SKIP_REGEX_NAMES):
        return True
    return False


def copy_filtered_tree(src: Path, dst: Path, skip_dirs: set[str]) -> int:
    count = 0
    for root, dirs, files in os.walk(src, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in skip_dirs)
        rel_root = Path(root).relative_to(src)
        target_dir = dst / rel_root
        for fname in sorted(files):
            src_file = Path(root) / fname
            if src_file.is_symlink() or not src_file.is_file():
                continue
            if should_skip_file(src_file):
                continue
            target_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, target_dir / fname)
            count += 1
    return count


def copy_host_system(dst: Path) -> int:
    count = 0
    bin_dst = dst / "usr-local-bin"
    bin_dst.mkdir(parents=True, exist_ok=True)
    for b in HOST_BINS:
        if b.is_file() and not b.is_symlink():
            shutil.copy2(b, bin_dst / b.name)
            count += 1

    sys_dst = dst / "systemd" / "system"
    sys_dst.mkdir(parents=True, exist_ok=True)
    sys_src = Path("/etc/systemd/system")
    if sys_src.is_dir():
        for p in sorted(sys_src.iterdir()):
            if not p.is_file() or p.is_symlink():
                continue
            if p.name in SYSTEMD_SKIP_UNITS:
                continue
            if p.name.startswith(("aios", "antigravity-web-console")) and p.suffix in (
                ".service",
                ".timer",
                ".slice",
            ):
                shutil.copy2(p, sys_dst / p.name)
                count += 1

    user_dst = dst / "systemd" / "user"
    user_dst.mkdir(parents=True, exist_ok=True)
    user_src = Path("/home/arkan/.config/systemd/user")
    if user_src.is_dir():
        for fname in ("antigravity-web-console-avahi.service", "rclone-gdrive.service"):
            p = user_src / fname
            if p.is_file() and not p.is_symlink():
                shutil.copy2(p, user_dst / fname)
                count += 1
    return count


def scrub_text(text: str) -> str:
    if not text:
        return ""
    out = text
    for _, rx in SECRET_CONTENT_PATTERNS:
        out = rx.sub("[REDACTED_BY_EXPORT_GATE]", out)
    return out


def export_sanitized_memory_markdown(db_path: Path, out_path: Path) -> None:
    if not db_path.is_file():
        out_path.write_text("# AI_OS Memory Export\n\n_aios_memory.db not found at export time._\n", encoding="utf-8")
        return

    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    lines: list[str] = [
        "# AI_OS Memory Export (Sanitized Snapshot)",
        "",
        f"- Generated UTC: `{dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}`",
        f"- Source: `{db_path}` (read-only snapshot; all secret patterns scrubbed)",
        "",
    ]

    def section(title: str) -> None:
        lines.extend([f"## {title}", ""])

    section("Active & Recent Goals")
    for row in con.execute("SELECT title, status, priority, notes, updated_at FROM goals ORDER BY priority ASC, updated_at DESC"):
        notes = scrub_text((row["notes"] or "").strip().replace("\n", " "))
        lines.append(f"- **[{row['status']} | p={row['priority']}]** {scrub_text(row['title'])} _(updated {row['updated_at']})_")
        if notes:
            lines.append(f"  - {notes[:400]}")
    lines.append("")

    section("Mesh Nodes")
    for row in con.execute("SELECT node_id, hostname, os_name, arch, cpu_model, cpu_threads, ram_gb, worker_url, status, last_seen FROM mesh_nodes ORDER BY node_id"):
        lines.append(
            f"- `{row['node_id']}` ({row['hostname']}, {row['os_name']}/{row['arch']}): "
            f"{row['cpu_model'] or 'n/a'} ({row['cpu_threads'] or '?'}T, {row['ram_gb'] or '?'} GiB) "
            f"| status=`{row['status']}` | url=`{row['worker_url'] or 'n/a'}`"
        )
    lines.append("")

    section("Decisions")
    for row in con.execute("SELECT topic, decision, rationale, status, updated_at FROM decisions ORDER BY updated_at DESC LIMIT 25"):
        lines.append(f"- **[{row['status']}] {scrub_text(row['topic'])}** ({row['updated_at']}): {scrub_text(row['decision'])}")
        if row["rationale"]:
            lines.append(f"  - Rationale: {scrub_text(row['rationale']).replace(chr(10), ' ')[:400]}")
    lines.append("")

    section("Operational Preferences")
    for row in con.execute("SELECT key, value, rationale, updated_at FROM preferences ORDER BY key"):
        val = scrub_text((row["value"] or "").replace("\n", " "))
        lines.append(f"- `{row['key']}`: {val[:300]}")
    lines.append("")

    section("Empirical Machine Lessons")
    for row in con.execute("SELECT domain, title, detail, confidence, verified_at FROM lessons ORDER BY domain, verified_at DESC"):
        detail = scrub_text((row["detail"] or "").replace("\n", " "))
        lines.append(f"- **[{row['domain']}] {scrub_text(row['title'])}** ({row['verified_at']}): {detail[:400]}")
    lines.append("")

    section("Runbooks")
    for row in con.execute("SELECT name, purpose, command, requires_root, updated_at FROM runbooks ORDER BY name"):
        root_tag = " *(root)*" if row["requires_root"] else ""
        lines.append(f"- `{row['name']}`{root_tag}: {scrub_text(row['purpose'])} -> `{scrub_text(row['command'])}`")
    lines.append("")

    section("Recent Change Log (Latest 25)")
    for row in con.execute("SELECT timestamp, area, summary, verification FROM change_log ORDER BY id DESC LIMIT 25"):
        ver = f" | verified: {scrub_text(row['verification'])[:160]}" if row["verification"] else ""
        lines.append(f"- `{row['timestamp']}` **[{row['area']}]** {scrub_text(row['summary'])[:300]}{ver}")
    lines.append("")

    con.close()
    out_path.write_text("\n".join(lines), encoding="utf-8")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def write_readme_and_manifest(stage_dir: Path, counts: dict[str, int]) -> None:
    now_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ai_os_sha = git_rev_short(AI_OS_SRC)
    console_sha = git_rev_short(CONSOLE_SRC)

    readme = f"""# AI_OS — Google Antigravity Cloud Snapshot

This repository/folder is the sanitized, self-contained snapshot of the **AI_OS** workstation control plane from `cachyos` (Dell Precision Tower 7910, Dual-Socket Xeon E5-2697A v4 64T, 251 GiB RAM, CachyOS Linux), packaged for **Google Antigravity** (`antigravity.google.com` & `agy --remote-agent`).

## Layout

| Folder / File | Contents | Source on `cachyos` |
|---|---|---|
| `AI_OS_LINUX/` | Core AI_OS services, cockpit, router, MCP, HMI bridge, watchdog, vault, Android/firmware/NixOS modules ({counts['AI_OS_LINUX']} files) | `/mnt/nvme-fast/cloud-stack/AI_OS_LINUX` (`{ai_os_sha}`) |
| `antigravity-web-console/` | Antigravity OS Control Center web app on `:8110` ({counts['antigravity-web-console']} files) | `/mnt/nvme-fast/cloud-stack/antigravity-web-console` (`{console_sha}`) |
| `cloud-stack-custom/` | Custom cloud chat, Stash MCP, AI Overhaul MCP, build scripts & unit templates ({counts['cloud-stack-custom']} files) | `/mnt/nvme-fast/scratch/cloud-stack` |
| `host-system/` | Live `/usr/local/bin/aios*` wrappers & active systemd service/timer units ({counts['host-system']} files) | `/usr/local/bin`, `/etc/systemd/system`, `~/.config/systemd/user` |
| `AI_OS_MEMORY_EXPORT.md` | Sanitized Markdown export of active goals, decisions, machine lessons, preferences, runbooks & recent changes | `aios_memory.db` |
| `ANTIGRAVITY_PROJECT_MANIFEST.md` | Full architecture map, service ports, exclusions, and SHA256 file inventory | Generated `{now_utc}` |

## First Read for Antigravity Agents

Start with `ANTIGRAVITY_PROJECT_MANIFEST.md`, `AI_OS_LINUX/AGENTS.md`, and `AI_OS_MEMORY_EXPORT.md`.

## Refreshing This Snapshot from `cachyos`

```bash
python3 /mnt/nvme-fast/cloud-stack/AI_OS_LINUX/aios_google_sync.py --all
```
"""
    (stage_dir / "README.md").write_text(readme, encoding="utf-8")

    file_entries: list[tuple[str, int, str]] = []
    total_bytes = 0
    for p in sorted(stage_dir.rglob("*")):
        if p.is_file() and p.name != "ANTIGRAVITY_PROJECT_MANIFEST.md":
            rel = p.relative_to(stage_dir).as_posix()
            sz = p.stat().st_size
            total_bytes += sz
            file_entries.append((rel, sz, sha256_file(p)))

    manifest_lines = [
        "# ANTIGRAVITY PROJECT MANIFEST — AI_OS (`cachyos`)",
        "",
        f"- **Exported (UTC):** `{now_utc}`",
        f"- **AI_OS_LINUX commit:** `{ai_os_sha}`",
        f"- **antigravity-web-console commit:** `{console_sha}`",
        f"- **Staged files:** `{len(file_entries) + 1}` ({total_bytes / (1024 * 1024):.2f} MiB uncompressed)",
        "",
        "## Live Machine Topology (Reference)",
        "- **Host:** `cachyos` (CachyOS Linux, Dual-Socket NUMA, Xeon E5-2697A v4 64T, 251 GiB RAM, GTX 960 2 GiB display-only)",
        "- **Storage:** OS NVMe `/` (1.9T), Fast NVMe `/mnt/nvme-fast` (932G), RAID10 `/mnt/sas3008` (15T)",
        "- **Key Live Ports:**",
        "  - `:8110` — `antigravity-web-console` (Tailscale HTTPS root)",
        "  - `:8100` — `aios-cockpit` (V3 Studio, Ops at `/ops`, Tailscale `:10000`)",
        "  - `:8099` — `aios-router`",
        "  - `:8105` — `aios-bridge`",
        "  - `:8109` — `aios-mcp`",
        "  - `:8112` — `aios-stash-mcp`",
        "  - `:8113` — `aios-cloud-chat`",
        "  - `:8114` — `aios-overhaul-mcp`",
        "  - `:8115` — `aios-grok-personal`",
        "  - `:8080` — `aios-llama` (`llama-server`)",
        "  - `:5001` — `aios-hmi`",
        "",
        "## Intentionally Excluded (Security & Size Hygiene)",
        "- All secrets & credentials (`~/.config/aios/secrets.env`, `~/.config/antigravity-web-console/token`, `~/creds.txt`, `~/.ssh/`, `rclone.conf`, `.aios_bridge_token`)",
        "- Private personal archives/DBs (`grok_personal.db`, `grok_personal_rag.duckdb`, `grok_media/`, `grok_persona/`, `/mnt/nvme-fast/grok/`, `mack_interior.db`, `console.db`)",
        "- Regenerable build/runtime bloat (`firmware/crowpanel-hmi-v2/.pio/` 229M, `os_knowledge.db` 178M, `.venv/` 195M, `stash-runtime/` 14G, upstream `projects/*` 1.2G, `models/` 35G, `vms/` 59G)",
        "",
        "## Staged File Inventory (SHA256)",
        "",
        "| File | Bytes | SHA256 |",
        "|---|---:|---|",
    ]
    for rel, sz, digest in file_entries:
        manifest_lines.append(f"| `{rel}` | {sz} | `{digest[:16]}` |")
    manifest_lines.append("")

    (stage_dir / "ANTIGRAVITY_PROJECT_MANIFEST.md").write_text("\n".join(manifest_lines), encoding="utf-8")


def audit_staged_tree(stage_dir: Path) -> list[str]:
    findings: list[str] = []
    for p in sorted(stage_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(stage_dir).as_posix()
        for rule, rx in FORBIDDEN_STAGE_NAME_PATTERNS:
            if rx.search(rel):
                findings.append(f"{rel}:0:{rule}")

        # Skip obviously binary files for line scanning
        try:
            raw = p.read_bytes()
        except OSError as exc:
            findings.append(f"{rel}:0:unreadable({exc})")
            continue
        if b"\x00" in raw[:4096]:
            continue
        text = raw.decode("utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), start=1):
            lower = line.lower()
            if any(ph in lower for ph in PLACEHOLDER_SUBSTRINGS):
                continue
            for rule, rx in SECRET_CONTENT_PATTERNS:
                if rx.search(line):
                    findings.append(f"{rel}:{lineno}:{rule}")
    return findings


def build_zip_bundle(stage_dir: Path, bundles_dir: Path) -> tuple[Path, Path, int]:
    bundles_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%SZ")
    versioned = bundles_dir / f"ai_os_antigravity_{stamp}.zip"
    latest = bundles_dir / "ai_os_antigravity_latest.zip"

    with zipfile.ZipFile(versioned, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for p in sorted(stage_dir.rglob("*")):
            if p.is_file():
                arcname = Path("AI_OS_Antigravity") / p.relative_to(stage_dir)
                zf.write(p, arcname.as_posix())

    with zipfile.ZipFile(versioned, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise RuntimeError(f"Zip integrity verification failed on member: {bad}")

    size = versioned.stat().st_size
    if size >= MAX_ZIP_BYTES:
        raise RuntimeError(
            f"Bundle exceeds Antigravity 8 MiB single-file limit: {size} bytes ({size / (1024 * 1024):.2f} MiB)"
        )
    shutil.copy2(versioned, latest)
    return versioned, latest, size


def stage_all(include_memory_db: bool = False) -> tuple[dict[str, int], Path, Path, int]:
    if STAGE_DIR.exists():
        shutil.rmtree(STAGE_DIR)
    STAGE_DIR.mkdir(parents=True, exist_ok=True)

    counts = {
        "AI_OS_LINUX": copy_filtered_tree(AI_OS_SRC, STAGE_DIR / "AI_OS_LINUX", AI_OS_SKIP_DIRS),
        "antigravity-web-console": copy_filtered_tree(
            CONSOLE_SRC, STAGE_DIR / "antigravity-web-console", CONSOLE_SKIP_DIRS
        ),
        "cloud-stack-custom": copy_filtered_tree(
            SCRATCH_STACK_SRC, STAGE_DIR / "cloud-stack-custom", SCRATCH_STACK_SKIP_DIRS
        ),
        "host-system": copy_host_system(STAGE_DIR / "host-system"),
    }

    export_sanitized_memory_markdown(MEMORY_DB_PATH, STAGE_DIR / "AI_OS_MEMORY_EXPORT.md")
    if include_memory_db and MEMORY_DB_PATH.is_file():
        shutil.copy2(MEMORY_DB_PATH, STAGE_DIR / "aios_memory.db")

    write_readme_and_manifest(STAGE_DIR, counts)

    findings = audit_staged_tree(STAGE_DIR)
    if findings:
        print("SECRET AUDIT FAILED — aborting packaging/upload (no values printed):", file=sys.stderr)
        for item in findings:
            print(f"  - {item}", file=sys.stderr)
        sys.exit(2)

    versioned, latest, zsize = build_zip_bundle(STAGE_DIR, BUNDLES_DIR)
    return counts, versioned, latest, zsize


def check_rclone_auth(remote_root: str) -> None:
    remote_name = remote_root.split(":", 1)[0] + ":"
    res = run_cmd(["rclone", "about", remote_name], check=False)
    if res.returncode != 0:
        msg = (res.stderr or res.stdout).strip()
        print(f"rclone remote '{remote_name}' is not authenticated or unreachable:\n{msg}", file=sys.stderr)
        print(f"\nFix in your host terminal with:\n  rclone config reconnect {remote_name}", file=sys.stderr)
        sys.exit(3)


def upload_gdrive(remote_root: str, versioned_zip: Path, latest_zip: Path, dry_run: bool = False) -> None:
    check_rclone_auth(remote_root)
    current_target = f"{remote_root.rstrip('/')}/current"
    bundles_target = f"{remote_root.rstrip('/')}/bundles"

    sync_cmd = ["rclone", "sync", str(STAGE_DIR), current_target, "--fast-list", "--transfers", "8", "--checkers", "16"]
    if dry_run:
        sync_cmd.append("--dry-run")
    print(f"+ {' '.join(sync_cmd)}")
    res = subprocess.run(sync_cmd, text=True)
    if res.returncode != 0:
        sys.exit(res.returncode)

    for zf in (versioned_zip, latest_zip):
        cp_cmd = ["rclone", "copyto", str(zf), f"{bundles_target}/{zf.name}"]
        if dry_run:
            cp_cmd.append("--dry-run")
        print(f"+ {' '.join(cp_cmd)}")
        res = subprocess.run(cp_cmd, text=True)
        if res.returncode != 0:
            sys.exit(res.returncode)

    if not dry_run:
        chk_cmd = ["rclone", "check", str(STAGE_DIR), current_target, "--one-way"]
        print(f"+ {' '.join(chk_cmd)}")
        res = subprocess.run(chk_cmd, text=True)
        if res.returncode != 0:
            sys.exit(res.returncode)


def push_github(repo_name: str, dry_run: bool = False) -> None:
    auth = run_cmd(["gh", "auth", "status"], check=False)
    if auth.returncode != 0:
        print("GitHub CLI is not authenticated. Fix in your host terminal with:\n  gh auth login --web --git-protocol https", file=sys.stderr)
        sys.exit(4)

    GH_REPO_DIR.mkdir(parents=True, exist_ok=True)
    if not (GH_REPO_DIR / ".git").exists():
        run_cmd(["git", "init", "-b", "main"], cwd=GH_REPO_DIR)
        run_cmd(["git", "config", "user.name", "AI_OS Control Plane"], cwd=GH_REPO_DIR)
        run_cmd(["git", "config", "user.email", "aios@cachyos.local"], cwd=GH_REPO_DIR)

    # Mirror STAGE_DIR into GH_REPO_DIR while preserving .git
    for item in list(GH_REPO_DIR.iterdir()):
        if item.name == ".git":
            continue
        if item.is_dir():
            shutil.rmtree(item)
        else:
            item.unlink()
    for item in STAGE_DIR.iterdir():
        dest = GH_REPO_DIR / item.name
        if item.is_dir():
            shutil.copytree(item, dest)
        else:
            shutil.copy2(item, dest)

    run_cmd(["git", "add", "-A"], cwd=GH_REPO_DIR)
    status = run_cmd(["git", "status", "--porcelain"], cwd=GH_REPO_DIR).stdout.strip()
    if status:
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        run_cmd(["git", "commit", "-m", f"chore(sync): AI_OS snapshot ({stamp})"], cwd=GH_REPO_DIR)
    else:
        print("GitHub export repo already up to date with staged snapshot.")

    if dry_run:
        print(f"[dry-run] Would push {GH_REPO_DIR} -> private GitHub repo '{repo_name}'")
        return

    remotes = run_cmd(["git", "remote"], cwd=GH_REPO_DIR).stdout.split()
    if "origin" not in remotes:
        # Check if repo already exists on GitHub for the authenticated user
        view = run_cmd(["gh", "repo", "view", repo_name, "--json", "url"], check=False)
        if view.returncode == 0:
            owner_login = run_cmd(["gh", "api", "user", "--jq", ".login"]).stdout.strip()
            run_cmd(["git", "remote", "add", "origin", f"https://github.com/{owner_login}/{repo_name}.git"], cwd=GH_REPO_DIR)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(GH_REPO_DIR), check=True)
        else:
            subprocess.run(
                ["gh", "repo", "create", repo_name, "--private", "--source=.", "--remote=origin", "--push"],
                cwd=str(GH_REPO_DIR),
                check=True,
            )
    else:
        subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(GH_REPO_DIR), check=True)


def parse_args(argv: Iterable[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Package, secret-audit, and publish AI_OS for Google Antigravity.")
    ap.add_argument("--stage-only", action="store_true", help="Build staged tree, manifest, secret audit, and <8 MiB zip only.")
    ap.add_argument("--dry-run", action="store_true", help="Stage + audit + preview remote sync/push without writing remotely.")
    ap.add_argument("--upload-gdrive", action="store_true", help="Upload staged tree + zip bundle to Google Drive via rclone.")
    ap.add_argument("--push-github", action="store_true", help="Commit & push staged tree to private GitHub monorepo via gh.")
    ap.add_argument("--all", action="store_true", help="Run stage, audit, zip, Google Drive upload, and GitHub push.")
    ap.add_argument("--include-memory-db", action="store_true", help="Also copy raw aios_memory.db (default: sanitized Markdown export only).")
    ap.add_argument("--remote", default="gdrive:AI_OS_Antigravity", help="rclone destination root (default: gdrive:AI_OS_Antigravity).")
    ap.add_argument("--github-repo", default="ai-os-antigravity", help="Private GitHub repository name (default: ai-os-antigravity).")
    return ap.parse_args(list(argv) if argv is not None else None)


def main() -> None:
    args = parse_args()
    counts, versioned_zip, latest_zip, zsize = stage_all(include_memory_db=args.include_memory_db)

    print("Stage + Secret Audit: PASS")
    for k, v in counts.items():
        print(f"  - {k}: {v} files")
    print(f"  - Stage dir: {STAGE_DIR}")
    print(f"  - Latest zip: {latest_zip} ({zsize / (1024 * 1024):.2f} MiB / 8.00 MiB cap)")
    print(f"  - Versioned zip: {versioned_zip}")

    if args.stage_only:
        return

    do_gdrive = args.all or args.upload_gdrive or (args.dry_run and not args.push_github)
    do_github = args.all or args.push_github

    if do_gdrive:
        upload_gdrive(args.remote, versioned_zip, latest_zip, dry_run=args.dry_run)
    if do_github:
        push_github(args.github_repo, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
