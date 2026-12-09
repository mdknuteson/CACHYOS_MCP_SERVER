#!/usr/bin/env python3
"""
aios_rea.py - Backend runner & catalog for the AI_OS Cockpit REA (Reverse Engineer Anything) tab.

Wraps the local REA CLI (`/home/arkan/Downloads/REA/scripts/rea.mjs`) safely without a shell:
  - Status / provider readiness (`rea doctor --json`, cached 60s)
  - Curated quick-action presets + parsed CLI command list (`rea --help`, cached)
  - Bounded command runner (`POST /api/rea/run`) with command-name validation & 0600 history
  - Safe local directory browser (`POST /api/rea/browse`) restricted to allowed workspace roots
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

NODE_BIN = os.environ.get("AIOS_NODE_BIN", shutil.which("node") or "/usr/bin/node")
REA_ROOT = Path(os.environ.get("AIOS_REA_ROOT", "/home/arkan/Downloads/REA"))
REA_SCRIPT = Path(os.environ.get("AIOS_REA_SCRIPT", str(REA_ROOT / "scripts" / "rea.mjs")))
HISTORY_FILE = Path(os.environ.get("AIOS_REA_HISTORY", "/mnt/nvme-fast/scratch/grok_persona/rea_history.jsonl"))

ALLOWED_BROWSE_ROOTS = (
    Path("/home/mknuteson"),
    Path("/home/arkan"),
    Path("/mnt/nvme-fast"),
    Path("/mnt/sas3008"),
    Path("/opt"),
    Path("/usr/local/bin"),
)

_CMD_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,80}$")
_SEM = threading.BoundedSemaphore(2)
_HIST_LOCK = threading.Lock()
_STATUS_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_STATUS_LOCK = threading.Lock()
_CMD_CACHE: dict[str, Any] = {"ts": 0.0, "commands": []}
_CMD_LOCK = threading.Lock()

PRESETS: list[dict[str, Any]] = [
    {"id": "analyze", "label": "App / Binary Overview", "command": "analyze", "needs_target": True, "default_args": ["--json"], "desc": "High-level overview of an app, binary, or package"},
    {"id": "inspect-artifact", "label": "Inspect Artifact", "command": "inspect-artifact", "needs_target": True, "default_args": ["--json"], "desc": "Deep artifact inventory (ELF, PE, Mach-O, APK, archives, firmware)"},
    {"id": "inspect-binary-hardening", "label": "Binary Hardening", "command": "inspect-binary-hardening", "needs_target": True, "default_args": ["--json"], "desc": "PIE, RELRO, NX, canary, Fortify, and security flags"},
    {"id": "inspect-binary-layout", "label": "Binary Layout", "command": "inspect-binary-layout", "needs_target": True, "default_args": ["--json"], "desc": "Sections, segments, headers, entry points"},
    {"id": "inspect-native-exports", "label": "Native Exports", "command": "inspect-native-exports", "needs_target": True, "default_args": ["--json"], "desc": "Exported symbols & dynamic symbol table"},
    {"id": "inspect-elf-dependencies", "label": "ELF Dependencies", "command": "inspect-elf-dependencies", "needs_target": True, "default_args": ["--json"], "desc": "DT_NEEDED libraries, RPATH/RUNPATH, interpreter"},
    {"id": "inspect-byte-entropy", "label": "Byte Entropy", "command": "inspect-byte-entropy", "needs_target": True, "default_args": ["--json"], "desc": "Detect packing, encryption, or compressed payloads"},
    {"id": "audit-release-exposure", "label": "Release Exposure Audit", "command": "audit-release-exposure", "needs_target": True, "default_args": ["--json"], "desc": "Audit shipped artifact + sibling symbols/maps"},
    {"id": "analyze-javascript-application", "label": "JS / Electron App", "command": "analyze-javascript-application", "needs_target": True, "default_args": ["--json"], "desc": "Statically analyze a local JS/Electron bundle"},
    {"id": "capabilities", "label": "Capabilities", "command": "capabilities", "needs_target": False, "default_args": ["--json"], "desc": "List REA provider capabilities & side effects"},
    {"id": "doctor", "label": "Doctor", "command": "doctor", "needs_target": False, "default_args": ["--json"], "desc": "Check REA providers (Ghidra, Node, registrations)"},
]


def _rea_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("NO_COLOR", "1")
    return env


def _try_parse_json(text: str) -> Any:
    s = (text or "").strip()
    if not s:
        return None
    if s[0] in ("{", "["):
        try:
            return json.loads(s)
        except Exception:
            pass
    # Fallback: last JSON object/array in stdout
    for ch in ("{", "["):
        idx = s.find(ch)
        if idx >= 0:
            try:
                return json.loads(s[idx:])
            except Exception:
                continue
    return None


def _run_raw(argv: list[str], timeout: int = 90) -> dict[str, Any]:
    if not REA_SCRIPT.is_file():
        return {"ok": False, "exit_code": -1, "duration_ms": 0, "stdout": "", "stderr": f"REA script not found: {REA_SCRIPT}", "json": None, "argv": argv}
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [NODE_BIN, str(REA_SCRIPT), *argv],
            capture_output=True,
            text=True,
            timeout=max(5, min(int(timeout), 300)),
            env=_rea_env(),
            cwd=str(REA_ROOT),
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "exit_code": 124,
            "duration_ms": round((time.perf_counter() - t0) * 1000),
            "stdout": "",
            "stderr": f"REA command timed out after {timeout}s",
            "json": None,
            "argv": argv,
        }
    except Exception as exc:
        return {
            "ok": False,
            "exit_code": -1,
            "duration_ms": round((time.perf_counter() - t0) * 1000),
            "stdout": "",
            "stderr": str(exc)[:400],
            "json": None,
            "argv": argv,
        }
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    parsed = _try_parse_json(stdout)
    return {
        "ok": proc.returncode == 0,
        "exit_code": proc.returncode,
        "duration_ms": round((time.perf_counter() - t0) * 1000),
        "stdout": stdout[:180_000],
        "stderr": stderr[:40_000],
        "json": parsed,
        "argv": argv,
    }


def get_status(force: bool = False) -> dict[str, Any]:
    with _STATUS_LOCK:
        if not force and _STATUS_CACHE["data"] is not None and time.time() - _STATUS_CACHE["ts"] < 60.0:
            return _STATUS_CACHE["data"]
    installed = REA_SCRIPT.is_file()
    if not installed:
        data = {"ok": False, "installed": False, "rea_script": str(REA_SCRIPT), "error": "REA not found"}
        with _STATUS_LOCK:
            _STATUS_CACHE.update(ts=time.time(), data=data)
        return data
    res = _run_raw(["doctor", "--json"], timeout=30)
    doc = res.get("json") if isinstance(res.get("json"), dict) else {}
    ident = doc.get("identity") or {}
    cat = (ident.get("catalog") or {}).get("counts") or {}
    providers = []
    for p in doc.get("providerInspections") or []:
        providers.append({
            "id": p.get("id"),
            "configured": bool(p.get("configured")),
            "available": bool(p.get("available")),
            "version": p.get("providerVersion"),
        })
    checks = doc.get("checks") or []
    healthy_checks = [c["name"] for c in checks if c.get("ok")]
    data = {
        "ok": True,
        "installed": True,
        "rea_script": str(REA_SCRIPT),
        "node_bin": NODE_BIN,
        "version": ident.get("cli_package_version") or "",
        "cli_commands": cat.get("cli_commands") or 0,
        "mcp_tools": cat.get("mcp_tools") or 0,
        "mcp_prompts": cat.get("mcp_prompts") or 0,
        "providers": providers,
        "healthy_checks": healthy_checks,
        "doctor": doc,
    }
    with _STATUS_LOCK:
        _STATUS_CACHE.update(ts=time.time(), data=data)
    return data


def get_commands(force: bool = False) -> dict[str, Any]:
    with _CMD_LOCK:
        if not force and _CMD_CACHE["commands"] and time.time() - _CMD_CACHE["ts"] < 300.0:
            return {"ok": True, "presets": PRESETS, "commands": _CMD_CACHE["commands"]}
    res = _run_raw(["--help"], timeout=20)
    cmds: list[dict[str, str]] = []
    in_cmds = False
    for line in (res.get("stdout") or "").splitlines():
        if line.strip() == "Commands:":
            in_cmds = True
            continue
        if in_cmds:
            if not line.strip():
                if cmds:
                    break
                continue
            m = re.match(r"^\s{2}([a-z0-9][a-z0-9-]+)\s{2,}(.+)$", line)
            if m:
                cmds.append({"name": m.group(1), "description": m.group(2).strip()})
    with _CMD_LOCK:
        _CMD_CACHE.update(ts=time.time(), commands=cmds)
    return {"ok": True, "presets": PRESETS, "commands": cmds}


def run_command(command: str, target: str = "", extra_args: str | list[str] = "", timeout: int = 120) -> dict[str, Any]:
    cmd = (command or "").strip().lower()
    if not cmd or not _CMD_RE.match(cmd):
        raise ValueError("Invalid REA command name")
    # Verify command exists in REA's command catalog (or presets)
    catalog = get_commands()
    known = {c["name"] for c in catalog.get("commands") or []} | {p["command"] for p in PRESETS}
    if known and cmd not in known:
        raise ValueError(f"Unknown REA command: {cmd}")

    argv: list[str] = [cmd]
    tgt = (target or "").strip()
    if tgt:
        argv.append(tgt)

    if isinstance(extra_args, list):
        argv.extend(str(a) for a in extra_args if str(a).strip())
    elif isinstance(extra_args, str) and extra_args.strip():
        try:
            argv.extend(shlex.split(extra_args))
        except ValueError as exc:
            raise ValueError(f"Bad argument syntax: {exc}") from exc

    if not _SEM.acquire(blocking=False):
        raise RuntimeError("REA busy: another analysis is already running")
    try:
        res = _run_raw(argv, timeout=timeout)
    finally:
        _SEM.release()

    res["command"] = cmd
    res["target"] = tgt
    append_history(res)
    return res


def _is_allowed_browse(p: Path) -> bool:
    try:
        rp = p.resolve()
    except Exception:
        return False
    return any(rp == root or rp.is_relative_to(root) for root in ALLOWED_BROWSE_ROOTS)


def browse_path(raw_path: str = "", limit: int = 120) -> dict[str, Any]:
    if not (raw_path or "").strip():
        roots = []
        for r in ALLOWED_BROWSE_ROOTS:
            if r.is_dir():
                roots.append({"name": str(r), "path": str(r), "is_dir": True, "size": 0})
        return {"ok": True, "path": "", "parent": "", "entries": roots}
    p = Path(raw_path).expanduser()
    if not _is_allowed_browse(p):
        raise ValueError("Path outside allowed roots (/home/mknuteson, /home/arkan, /mnt/nvme-fast, /mnt/sas3008, /opt, /usr/local/bin)")
    rp = p.resolve()
    if rp.is_file():
        rp = rp.parent
    if not rp.is_dir():
        raise FileNotFoundError(f"Directory not found: {rp}")
    entries: list[dict[str, Any]] = []
    try:
        for child in sorted(rp.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            if child.name.startswith(".") and child.name not in (".config", ".gemini"):
                continue
            try:
                st = child.stat()
                is_dir = child.is_dir()
                entries.append({
                    "name": child.name,
                    "path": str(child),
                    "is_dir": is_dir,
                    "size": 0 if is_dir else st.st_size,
                })
            except OSError:
                continue
            if len(entries) >= limit:
                break
    except PermissionError as exc:
        raise PermissionError(f"Permission denied: {rp}") from exc
    parent = str(rp.parent) if _is_allowed_browse(rp.parent) and rp.parent != rp else ""
    return {"ok": True, "path": str(rp), "parent": parent, "entries": entries}


def append_history(res: dict[str, Any]) -> None:
    try:
        HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        preview = (res.get("stdout") or res.get("stderr") or "").strip()[:1600]
        rec = {
            "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "command": res.get("command"),
            "target": res.get("target"),
            "argv": res.get("argv"),
            "ok": bool(res.get("ok")),
            "exit_code": res.get("exit_code"),
            "duration_ms": res.get("duration_ms"),
            "preview": preview,
        }
        with _HIST_LOCK:
            with HISTORY_FILE.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            os.chmod(HISTORY_FILE, 0o600)
    except Exception:
        pass


def read_history(limit: int = 25) -> list[dict[str, Any]]:
    if not HISTORY_FILE.is_file():
        return []
    try:
        lines = HISTORY_FILE.read_text(encoding="utf-8").splitlines()[-max(1, min(limit, 200)):]
    except Exception:
        return []
    out = []
    for ln in reversed(lines):
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return out
