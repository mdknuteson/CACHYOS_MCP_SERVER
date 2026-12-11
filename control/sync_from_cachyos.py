#!/usr/bin/env python3
"""
sync_from_cachyos.py — Reproducibly assemble/refresh the CACHYOS_MCP_SERVER git repo
from the live cachyos host over SSH (LAN or Tailscale).

Pulls:
  - ai_os_linux/             (/mnt/nvme-fast/cloud-stack/AI_OS_LINUX source tree)
  - antigravity_web_console/ (/mnt/nvme-fast/cloud-stack/antigravity-web-console source tree)
  - cloud_stack_mcps/        (/mnt/nvme-fast/scratch/cloud-stack MCPs, scripts, configs)
  - host_bin/                (/usr/local/bin/aios* host control scripts + symlink map)
  - systemd/                 (/etc/systemd/system/aios*, antigravity*, + user units)
  - manifests/               (Python venv manifests, pacman list, tailscale serve, live MCP tool schemas)
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def run_ssh(host: str, bash_script: str, *, binary: bool = False, timeout: int = 120) -> bytes | str:
    clean_script = bash_script.replace("\r\n", "\n").replace("\r", "")
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, "tr -d '\\r' | bash -s"]
    res = subprocess.run(
        cmd,
        input=clean_script.encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace")
        raise RuntimeError(f"SSH command failed (rc={res.returncode}):\n{err}")
    return res.stdout if binary else res.stdout.decode("utf-8", errors="replace")


import time


def _force_rmtree(path: Path) -> None:
    def _onexc(func, p, exc):
        try:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
            func(p)
        except Exception:
            pass
    for attempt in range(4):
        try:
            shutil.rmtree(path, onexc=_onexc)
            return
        except PermissionError:
            time.sleep(0.25 * (attempt + 1))
    shutil.rmtree(path, ignore_errors=True)


def extract_tar_gz(blob: bytes, dest: Path, *, clean_first: bool = True) -> int:
    if clean_first and dest.exists():
        _force_rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    count = 0
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
        for member in tf.getmembers():
            # Skip symlinks/devices for Windows compatibility and safety
            if member.issym() or member.islnk() or member.isdev():
                continue
            # Prevent path traversal
            rel = Path(member.name)
            if rel.is_absolute() or ".." in rel.parts:
                continue
            target = dest / rel
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is not None:
                    with open(target, "wb") as out:
                        shutil.copyfileobj(src, out)
                    count += 1
    return count


def sync_ai_os_linux(host: str) -> int:
    print("[1/6] Syncing /srv/aicockpit/repo/services/ai_os -> services/ai_os/ ...")
    script = """
sudo -Hu aicockpit tar czf - -C /srv/aicockpit/repo/services/ai_os \
  --exclude='.git' \
  --exclude='.venv' \
  --exclude='settings.toml' \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='*.db' \
  --exclude='*.db-wal' \
  --exclude='*.db-shm' \
  --exclude='*.db.tmp' \
  --exclude='.env' \
  --exclude='*.env' \
  --exclude='*secret*' \
  --exclude='wifi_secrets.h' \
  --exclude='icloud_session.json' \
  --exclude='icloud_cookies' \
  --exclude='google_cloud.json' \
  --exclude='google_photos_picked.json' \
  --exclude='cloud_index.db*' \
  --exclude='BUNDLE.md' \
  --exclude='research' \
  --exclude='archive_stale' \
  --exclude='.pio' \
  --exclude='*/.pio' \
  --exclude='*/*/.pio' \
  --exclude='android/*/build' \
  --exclude='aios-ctl.orig' \
  --exclude='state.md' \
  --exclude='changes.log' \
  --exclude='*.bak*' \
  --exclude='*.uf2' \
  --exclude='note8_kvm/*.jpg' \
  --exclude='note8_kvm/*.png' \
  --exclude='t[1-5].sh' \
  .
"""
    blob = run_ssh(host, script, binary=True)
    n = extract_tar_gz(blob, REPO_ROOT / "services" / "ai_os")
    print(f"      Extracted {n} files.")
    return n


def sync_web_console(host: str) -> int:
    print("[2/6] Syncing /srv/aicockpit/repo/services/web_console -> services/web_console/ ...")
    script = """
sudo -Hu aicockpit tar czf - -C /srv/aicockpit/repo/services/web_console \
  --exclude='.git' \
  --exclude='.venv' \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='console.db*' \
  --exclude='*.bak' \
  --exclude='*.restored' \
  --exclude='token' \
  --exclude='.g4b_probe' \
  --exclude='.sbx_probe' \
  --exclude='sbx*.sh' \
  --exclude='rea_data' \
  --exclude='router/refusals.log' \
  --exclude='router/demotions.json' \
  --exclude='*secret*' \
  --exclude='*.env' \
  .
"""
    blob = run_ssh(host, script, binary=True)
    n = extract_tar_gz(blob, REPO_ROOT / "services" / "web_console")
    print(f"      Extracted {n} files.")
    return n


def sync_cloud_stack_mcps(host: str) -> int:
    print("[3/6] Syncing /srv/aicockpit/repo/services/cloud_stack -> services/cloud_stack/ ...")
    script = """
sudo -Hu aicockpit tar czf - -C /srv/aicockpit/repo/services/cloud_stack \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='*secret*' \
  --exclude='*.env' \
  README.md cloud_chat.py cloud_stack.json cloud-stack.code-workspace \
  stash-mcp ai-overhaul scripts systemd 2>/dev/null || true
"""
    blob = run_ssh(host, script, binary=True)
    n = extract_tar_gz(blob, REPO_ROOT / "services" / "cloud_stack")
    print(f"      Extracted {n} files.")
    return n


def sync_host_bin(host: str) -> int:
    print("[4/6] Syncing /srv/aicockpit/repo/bin -> bin/ ...")
    dest = REPO_ROOT / "bin"
    if dest.exists():
        _force_rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)

    script = """
python3 - <<'PY'
import json, os, stat
out = {"scripts": {}, "symlinks": {}}
for name in sorted(os.listdir("/usr/local/bin")):
    if not (name.startswith("aios") or name == "osq"):
        continue
    full = os.path.join("/usr/local/bin", name)
    if os.path.islink(full):
        out["symlinks"][name] = os.readlink(full)
    elif os.path.isfile(full):
        with open(full, "r", encoding="utf-8", errors="replace") as f:
            out["scripts"][name] = f.read()
print(json.dumps(out))
PY
"""
    raw = run_ssh(host, script)
    data = json.loads(raw)
    count = 0
    for name, content in data["scripts"].items():
        (dest / name).write_text(content, encoding="utf-8", newline="\n")
        count += 1
    (dest / "symlinks.json").write_text(json.dumps(data["symlinks"], indent=2) + "\n", encoding="utf-8")
    print(f"      Synced {count} scripts + {len(data['symlinks'])} symlink entries.")
    return count


def sync_systemd(host: str) -> int:
    print("[5/6] Syncing systemd system & user units -> systemd/ ...")
    dest = REPO_ROOT / "systemd"
    if dest.exists():
        _force_rmtree(dest)
    (dest / "system").mkdir(parents=True, exist_ok=True)
    (dest / "user" / "arkan").mkdir(parents=True, exist_ok=True)
    (dest / "user" / "mknuteson").mkdir(parents=True, exist_ok=True)

    script = """
sudo python3 - <<'PY'
import json, os, glob

result = {"system": {}, "user_arkan": {}, "user_mknuteson": {}}

for pat in ["/etc/systemd/system/aios*", "/etc/systemd/system/antigravity*"]:
    for path in sorted(glob.glob(pat)):
        rel = os.path.basename(path)
        if os.path.isfile(path) and not os.path.islink(path):
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                result["system"][rel] = f.read()
        elif os.path.isdir(path):
            for fn in sorted(os.listdir(path)):
                fp = os.path.join(path, fn)
                if os.path.isfile(fp):
                    with open(fp, "r", encoding="utf-8", errors="replace") as f:
                        result["system"][f"{rel}/{fn}"] = f.read()

for user_key, user_dir in [
    ("user_arkan", "/home/arkan/.config/systemd/user"),
    ("user_mknuteson", "/home/mknuteson/.config/systemd/user"),
]:
    if os.path.isdir(user_dir):
        for fn in sorted(os.listdir(user_dir)):
            fp = os.path.join(user_dir, fn)
            if os.path.isfile(fp) and not os.path.islink(fp):
                with open(fp, "r", encoding="utf-8", errors="replace") as f:
                    result[user_key][fn] = f.read()

print(json.dumps(result))
PY
"""
    raw = run_ssh(host, script)
    data = json.loads(raw)
    count = 0
    for rel, content in data["system"].items():
        p = dest / "system" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8", newline="\n")
        count += 1
    for fn, content in data["user_arkan"].items():
        (dest / "user" / "arkan" / fn).write_text(content, encoding="utf-8", newline="\n")
        count += 1
    for fn, content in data["user_mknuteson"].items():
        (dest / "user" / "mknuteson" / fn).write_text(content, encoding="utf-8", newline="\n")
        count += 1
    print(f"      Synced {count} systemd unit files.")
    return count


def sync_manifests(host: str) -> None:
    print("[6/6] Capturing library, package, Tailscale, and live MCP manifests -> manifests/ ...")
    mdir = REPO_ROOT / "manifests"
    mdir.mkdir(parents=True, exist_ok=True)

    script = r"""
python3 - <<'PY'
import importlib.metadata, json, os, subprocess, urllib.request

def venv_packages(py_bin):
    if not os.path.exists(py_bin):
        return []
    code = (
        'import importlib.metadata as m, json; '
        'pkgs = sorted({(d.metadata["Name"] + "==" + d.version) for d in m.distributions() if d.metadata.get("Name")}); '
        'print(json.dumps(pkgs))'
    )
    r = subprocess.run([py_bin, "-c", code], capture_output=True, text=True)
    return json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else []

def sh(cmd):
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    return r.stdout.strip()

def probe_mcp(port):
    url = f"http://127.0.0.1:{port}/mcp"
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    def post(payload):
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=5) as resp:
            txt = resp.read().decode("utf-8", errors="replace")
            for line in txt.splitlines():
                if line.startswith("data:"):
                    return json.loads(line[5:].strip())
            return json.loads(txt)
    try:
        init = post({"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"sync","version":"1.0"}}})
        tools = post({"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}})
        return {"ok": True, "url": url, "serverInfo": init.get("result", {}).get("serverInfo"), "tools": tools.get("result", {}).get("tools", [])}
    except Exception as e:
        return {"ok": False, "url": url, "error": str(e)}

out = {
    "venvs": {
        "compute": venv_packages("/srv/aicockpit/venvs/main/compute/bin/python"),
        "web-console": venv_packages("/srv/aicockpit/app/web_console/.venv/bin/python"),
        "stash-ai-server": venv_packages("/srv/aicockpit/venvs/scratch/stash-ai-server/bin/python"),
        "nsfw-ai-model-server": venv_packages("/srv/aicockpit/venvs/scratch/nsfw-ai-model-server/bin/python"),
        "comfy": venv_packages("/srv/aicockpit/venvs/main/comfy/bin/python"),
        "stash-scrapers": venv_packages("/srv/aicockpit/venvs/main/stash-scrapers/bin/python"),
        "system-python": venv_packages("/usr/bin/python3"),
    },
    "pacman_explicit": sh("pacman -Qe"),
    "tailscale_serve": sh("tailscale serve status 2>/dev/null || true"),
    "mcp_inventory": {
        "aios_mcp_8109": probe_mcp(8109),
    },
    "host": {
        "hostname": sh("hostname"),
        "kernel": sh("uname -r"),
        "os_pretty": sh("grep PRETTY_NAME /etc/os-release | cut -d= -f2").strip('"'),
        "service_user": "aicockpit",
        "service_root": "/srv/aicockpit",
        "lan_ip": sh("ip -4 -o addr show enp0s25 | awk '{print $4}' | cut -d/ -f1"),
        "tailscale_ip": sh("tailscale ip -4 2>/dev/null | head -n1"),
        "tailscale_dns": "cachyos.tail2c7e84.ts.net",
        "ai_os_linux_branch": sh("sudo -Hu aicockpit git -C /srv/aicockpit/app/ai_os rev-parse --abbrev-ref HEAD"),
        "ai_os_linux_head": sh("sudo -Hu aicockpit git -C /srv/aicockpit/app/ai_os rev-parse --short HEAD"),
        "web_console_branch": sh("sudo -Hu aicockpit git -C /srv/aicockpit/app/web_console rev-parse --abbrev-ref HEAD"),
        "web_console_head": sh("sudo -Hu aicockpit git -C /srv/aicockpit/app/web_console rev-parse --short HEAD"),
        "active_aios_units": sh("systemctl list-units 'aios*' 'antigravity*' --state=active --no-legend --no-pager | awk '{print $1}'").splitlines(),
    },
}
print(json.dumps(out))
PY
"""
    raw = run_ssh(host, script)
    data = json.loads(raw)

    for name, pkgs in data["venvs"].items():
        if pkgs:
            (mdir / f"requirements-{name}.txt").write_text("\n".join(pkgs) + "\n", encoding="utf-8", newline="\n")

    (mdir / "pacman-explicit.txt").write_text(data["pacman_explicit"] + "\n", encoding="utf-8", newline="\n")
    (mdir / "tailscale-serve.txt").write_text(data["tailscale_serve"] + "\n", encoding="utf-8", newline="\n")
    (mdir / "mcp-tools-inventory.json").write_text(
        json.dumps(data["mcp_inventory"], indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    data["host"]["synced_at_utc"] = datetime.now(timezone.utc).isoformat()
    (mdir / "host-manifest.json").write_text(
        json.dumps(data["host"], indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    counts = {k: len(v.get("tools", [])) for k, v in data["mcp_inventory"].items()}
    print(f"      Captured venvs, pacman list, tailscale serve, and live MCP tools: {counts}")


SECRET_PATTERNS = [
    re.compile(r"-----BEGIN (?:OPENSSH|RSA|EC|PRIVATE) KEY-----"),
    re.compile(r"\bxai-[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{24,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{36}\b"),
    re.compile(r"WIFI_PASSWORD\s*=\s*[\"'][^\"']{4,}[\"']"),
]

SECRET_ALLOWLIST = {
    "services/web_console/rea/test_rea.py": {"sk-venice-supersecretvalue-9876543210-f4a2"},
    "control/sync_from_cachyos.py": {"sk-venice-supersecretvalue-9876543210-f4a2"},
}


def scan_for_secrets() -> list[str]:
    hits: list[str] = []
    for path in REPO_ROOT.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(REPO_ROOT)
        rel_posix = rel.as_posix()
        if ".git" in rel.parts or "__pycache__" in rel.parts or rel.name == "mandate.md":
            continue
        if path.stat().st_size > 2_000_000:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        allowed = SECRET_ALLOWLIST.get(rel_posix, set())
        for pat in SECRET_PATTERNS:
            for m in pat.finditer(text):
                if m.group(0) not in allowed:
                    hits.append(f"{rel_posix}: matched {pat.pattern}")
                    break
    return hits


def main() -> int:
    ap = argparse.ArgumentParser(description="Sync CachyOS MCP server & AI_OS files into this git repo.")
    ap.add_argument("--host", default="cachyos", help="SSH host alias (default: cachyos)")
    args = ap.parse_args()

    sync_ai_os_linux(args.host)
    sync_web_console(args.host)
    sync_cloud_stack_mcps(args.host)
    sync_host_bin(args.host)
    sync_systemd(args.host)
    sync_manifests(args.host)

    hits = scan_for_secrets()
    if hits:
        print("\n[WARNING] Potential secrets detected in synced files:", file=sys.stderr)
        for h in hits:
            print(f"  - {h}", file=sys.stderr)
        return 2
    print("\n[OK] Sync complete and secret scan clean.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
