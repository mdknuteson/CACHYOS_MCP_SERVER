"""Dedicated OS & Hardware Control telemetry, transactional sudo (aios-ctl), and Venice tool-calling agent."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterator

from engines import ThinkTagSplitter, load_sealed_secrets, redact

AIOS_CTL_BIN = "/usr/local/bin/aios-ctl"
VENICE_API_URL = "https://api.venice.ai/api/v1/chat/completions"
VENICE_OPS_MODEL_DEFAULT = "deepseek-v4-1-flash-1017-uncensored"

VENICE_OPS_MODELS = [
    {"id": "deepseek-v4-1-flash-1017-uncensored", "label": "Venice DeepSeek v4.1 Flash (Fast · Tools)"},
    {"id": "deepseek-v4-pro-0813", "label": "Venice DeepSeek v4 Pro (Deep · Tools)"},
    {"id": "qwen-4-max", "label": "Venice Qwen 4 Max (262k · Tools)"},
    {"id": "venice-uncensored-1-2", "label": "Venice Uncensored 1.2 (128k · Tools)"},
    {"id": "deepseek-v4-1-flash-1017-ultrafast", "label": "Venice DeepSeek v4.1 Ultrafast"},
]

ALLOWED_AIOS_CTL_SUBCMDS = frozenset(
    {
        "version",
        "doctor",
        "snapshot",
        "tx-begin",
        "tx-end",
        "diff",
        "scx",
        "journal",
        "backup",
        "telemetry",
        "audit",
        "daemon",
        "service",
        "ssh",
        "btrfs-maint",
        "sysctl-tune",
        "ufw-lan",
        "mdns-ad",
        "pkg-install",
        "pkg-remove",
        "pkg-upgrade",
        "unit-install",
        "unit-remove",
        "rollback-info",
        "rollback",
        "refresh",
        # Level 5 hardware & flash control plane (aios-ctl v5)
        "usb",
        "flash",
        "tool",
        "udev-install",
        "log",
    }
)


def _run(args: list[str], timeout: float = 8.0, cwd: str | None = None) -> tuple[int, str, str]:
    try:
        p = subprocess.run(
            args,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return p.returncode, p.stdout or "", p.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"Timed out after {timeout}s"
    except Exception as exc:
        return 1, "", str(exc)


def _clip(text: str, limit: int = 8000) -> str:
    text = redact(text or "")
    if len(text) > limit:
        return text[:limit] + "\n…[truncated]"
    return text


def _dedup_pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Preserve duplicate sensor labels (e.g. dell_smm Processor Fan / SODIMM)."""
    out: dict[str, Any] = {}
    counts: dict[str, int] = {}
    for k, v in pairs:
        if k in out:
            counts[k] = counts.get(k, 1) + 1
            out[f"{k} #{counts[k]}"] = v
        else:
            out[k] = v
    return out


def _parse_sensors() -> dict[str, Any]:
    result: dict[str, Any] = {
        "cpu_packages": [],
        "fans": [],
        "nvme_temps": [],
        "dimm_temps": [],
    }
    if not shutil.which("sensors"):
        return result
    rc, out, _ = _run(["sensors", "-j"], timeout=4.0)
    if not out.strip():
        return result
    try:
        data = json.loads(out, object_pairs_hook=_dedup_pairs_hook)
    except Exception:
        return result

    for chip, body in data.items():
        if not isinstance(body, dict):
            continue
        if chip.startswith("coretemp-"):
            pkg_temp = None
            pkg_max = None
            pkg_crit = None
            pkg_name = chip
            core_temps: list[float] = []
            for feat, vals in body.items():
                if not isinstance(vals, dict):
                    continue
                if feat.startswith("Package id"):
                    pkg_name = feat
                    for k, v in vals.items():
                        if k.endswith("_input"):
                            pkg_temp = round(float(v), 1)
                        elif k.endswith("_max"):
                            pkg_max = round(float(v), 1)
                        elif k.endswith("_crit"):
                            pkg_crit = round(float(v), 1)
                elif feat.startswith("Core "):
                    for k, v in vals.items():
                        if k.endswith("_input"):
                            core_temps.append(float(v))
            if pkg_temp is not None:
                result["cpu_packages"].append(
                    {
                        "name": pkg_name,
                        "chip": chip,
                        "temp_c": pkg_temp,
                        "max_c": pkg_max,
                        "crit_c": pkg_crit,
                        "core_avg_c": round(sum(core_temps) / len(core_temps), 1) if core_temps else pkg_temp,
                        "core_max_c": round(max(core_temps), 1) if core_temps else pkg_temp,
                    }
                )
        elif chip.startswith("nvme-"):
            comp = body.get("Composite")
            if isinstance(comp, dict):
                t_in = next((float(v) for k, v in comp.items() if k.endswith("_input")), None)
                t_crit = next((float(v) for k, v in comp.items() if k.endswith("_crit")), None)
                if t_in is not None:
                    result["nvme_temps"].append(
                        {"chip": chip, "temp_c": round(t_in, 1), "crit_c": round(t_crit, 1) if t_crit else None}
                    )
        else:
            for feat, vals in body.items():
                if not isinstance(vals, dict):
                    continue
                for k, v in vals.items():
                    if k.startswith("fan") and k.endswith("_input"):
                        result["fans"].append(
                            {"name": feat, "chip": chip, "rpm": int(round(float(v)))}
                        )
                    elif ("SODIMM" in feat or "DIMM" in feat) and k.endswith("_input"):
                        result["dimm_temps"].append(
                            {"name": feat, "temp_c": round(float(v), 1)}
                        )

    result["cpu_packages"].sort(key=lambda x: x["name"])
    result["nvme_temps"].sort(key=lambda x: x["chip"])
    return result


def _parse_numa() -> list[dict[str, Any]]:
    if not shutil.which("numactl"):
        return []
    rc, out, _ = _run(["numactl", "--hardware"], timeout=3.0)
    if rc != 0:
        return []
    nodes: dict[int, dict[str, Any]] = {}
    for line in out.splitlines():
        m = re.match(r"^node\s+(\d+)\s+(cpus|size|free):\s*(.*)$", line.strip())
        if not m:
            continue
        nid = int(m.group(1))
        key = m.group(2)
        val = m.group(3).strip()
        rec = nodes.setdefault(nid, {"node": nid, "cpu_count": 0, "size_mb": 0, "free_mb": 0})
        if key == "cpus":
            rec["cpu_count"] = len(val.split()) if val else 0
        elif key == "size":
            rec["size_mb"] = int(val.split()[0]) if val.split()[0].isdigit() else 0
        elif key == "free":
            rec["free_mb"] = int(val.split()[0]) if val.split()[0].isdigit() else 0
    ordered = []
    for nid in sorted(nodes):
        rec = nodes[nid]
        used_mb = max(rec["size_mb"] - rec["free_mb"], 0)
        rec["used_mb"] = used_mb
        rec["used_pct"] = round(100.0 * used_mb / rec["size_mb"], 1) if rec["size_mb"] else 0.0
        ordered.append(rec)
    return ordered


_NVIDIA_FAIL_UNTIL = 0.0


def _parse_gpus() -> list[dict[str, Any]]:
    global _NVIDIA_FAIL_UNTIL
    if not shutil.which("nvidia-smi") or time.monotonic() < _NVIDIA_FAIL_UNTIL:
        return []
    rc, out, _ = _run(
        [
            "nvidia-smi",
            "--query-gpu=index,name,temperature.gpu,fan.speed,utilization.gpu,utilization.memory,memory.used,memory.total,power.draw,power.limit,clocks.gr,clocks.mem,pstate,pcie.link.gen.current,pcie.link.width.current",
            "--format=csv,noheader,nounits",
        ],
        timeout=3.0,
    )
    if rc != 0:
        _NVIDIA_FAIL_UNTIL = time.monotonic() + 60.0
        return []
    gpus: list[dict[str, Any]] = []
    for line in out.strip().splitlines():
        cols = [c.strip() for c in line.split(",")]
        if len(cols) >= 15:
            gpus.append(
                {
                    "index": cols[0],
                    "name": cols[1],
                    "temp_c": cols[2],
                    "fan_pct": cols[3],
                    "util_pct": cols[4],
                    "mem_util_pct": cols[5],
                    "vram_used_mb": cols[6],
                    "vram_total_mb": cols[7],
                    "power_w": cols[8],
                    "power_limit_w": cols[9],
                    "clock_gr_mhz": cols[10],
                    "clock_mem_mhz": cols[11],
                    "pstate": cols[12],
                    "pcie_gen": cols[13],
                    "pcie_width": cols[14],
                }
            )
    return gpus


def _parse_cpufreq() -> dict[str, Any]:
    gov = "unknown"
    avg_mhz = None
    try:
        gov = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor").read_text(encoding="utf-8").strip()
    except OSError:
        pass
    freqs: list[int] = []
    try:
        for p in sorted(Path("/sys/devices/system/cpu").glob("cpu[0-9]*/cpufreq/scaling_cur_freq"))[:64]:
            try:
                freqs.append(int(p.read_text(encoding="utf-8").strip()))
            except Exception:
                continue
    except OSError:
        pass
    if freqs:
        avg_mhz = round((sum(freqs) / len(freqs)) / 1000.0)
    return {
        "governor": gov,
        "avg_mhz": avg_mhz,
        "max_mhz": round(max(freqs) / 1000.0) if freqs else None,
        "min_mhz": round(min(freqs) / 1000.0) if freqs else None,
    }


_SUDO_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_SUDO_CACHE_LOCK = threading.Lock()
_SUDO_VERSION_TTL = 300.0  # aios-ctl version rarely changes: 5 min
_SUDO_AUDIT_TTL = 30.0     # audit tail: 30 s


def _sudo_probe_cached(key: str, args: list[str], ttl: float) -> dict[str, Any]:
    """Cache slow sudo aios-ctl probes so live telemetry doesn't spawn sudo every poll."""
    now = time.monotonic()
    with _SUDO_CACHE_LOCK:
        hit = _SUDO_CACHE.get(key)
        if hit and (now - hit[0]) < ttl:
            return hit[1]
    ok, out = False, ""
    if Path(AIOS_CTL_BIN).exists():
        rc, stdout, _ = _run(["sudo", "-n", AIOS_CTL_BIN, *args], timeout=4.0)
        if rc == 0:
            ok, out = True, stdout.strip()
    result = {"ok": ok, "out": out}
    with _SUDO_CACHE_LOCK:
        _SUDO_CACHE[key] = (now, result)
    return result


def get_hardware_telemetry() -> dict[str, Any]:
    load_sealed_secrets()
    sensors = _parse_sensors()
    numa = _parse_numa()
    gpus = _parse_gpus()
    cpufreq = _parse_cpufreq()

    scx_state = "unknown"
    if shutil.which("scxctl"):
        rc, out, _ = _run(["scxctl", "get"], timeout=3.0)
        if rc == 0 and out.strip():
            scx_state = out.strip()

    version_probe = _sudo_probe_cached("version", ["version"], _SUDO_VERSION_TTL)
    aios_ctl_ok = bool(version_probe["ok"])
    aios_ctl_ver = version_probe["out"] if aios_ctl_ok else ""

    audit_tail = ""
    if aios_ctl_ok:
        audit_probe = _sudo_probe_cached("audit", ["audit", "12"], _SUDO_AUDIT_TTL)
        if audit_probe["ok"]:
            audit_tail = _clip(audit_probe["out"], 3000)

    kernel = ""
    rc, out, _ = _run(["uname", "-r"], timeout=2.0)
    if rc == 0:
        kernel = out.strip()

    venice_ready = bool(os.environ.get("VENICE_API_KEY", "").strip())

    return {
        "kernel": kernel,
        "cpufreq": cpufreq,
        "scx": scx_state,
        "sensors": sensors,
        "numa": numa,
        "gpus": gpus,
        "sudo": {
            "aios_ctl_ready": aios_ctl_ok,
            "aios_ctl_version": aios_ctl_ver,
            "audit_tail": audit_tail,
        },
        "venice": {
            "ready": venice_ready,
            "default_model": VENICE_OPS_MODEL_DEFAULT,
            "models": VENICE_OPS_MODELS,
        },
    }


def run_aios_ctl(args: list[str], timeout: float = 60.0) -> dict[str, Any]:
    if not args:
        return {"ok": False, "returncode": 2, "output": "Missing aios-ctl subcommand"}
    sub = str(args[0]).strip()
    if sub not in ALLOWED_AIOS_CTL_SUBCMDS:
        return {
            "ok": False,
            "returncode": 2,
            "output": f"Unknown aios-ctl subcommand '{sub}'. Allowed: {', '.join(sorted(ALLOWED_AIOS_CTL_SUBCMDS))}",
        }
    clean_args = [str(a) for a in args if str(a).strip()]
    if len(clean_args) >= 2 and clean_args[0] == "usb" and clean_args[1] == "watch":
        return {
            "ok": False,
            "returncode": 2,
            "output": "Streaming 'aios-ctl usb watch' cannot run in non-interactive RPC; use 'aios-ctl usb list', 'aios-ctl usb port <path> status', or run 'aios-ctl usb watch' in the Terminal tab.",
        }
    t0 = time.monotonic()
    rc, out, err = _run(["sudo", "-n", AIOS_CTL_BIN, *clean_args], timeout=timeout)
    dt = round(time.monotonic() - t0, 2)
    combined = (out + ("\n" + err if err else "")).strip()
    return {
        "ok": rc == 0,
        "returncode": rc,
        "duration_seconds": dt,
        "command": "sudo -n aios-ctl " + " ".join(clean_args),
        "output": _clip(combined or "(no output)", 8000),
    }


def run_sudo_command(command: str, timeout: float = 60.0) -> dict[str, Any]:
    raw = (command or "").strip()
    if not raw:
        return {"ok": False, "returncode": 2, "output": "Empty command"}

    # Strip leading 'sudo' / 'sudo -n' if the model included it
    stripped = re.sub(r"^sudo(\s+-n)?\s+", "", raw).strip()
    try:
        tokens = shlex.split(stripped)
    except ValueError as exc:
        return {"ok": False, "returncode": 2, "output": f"Invalid command syntax: {exc}"}
    if not tokens:
        return {"ok": False, "returncode": 2, "output": "Empty command"}

    # Route aios-ctl directly through NOPASSWD /usr/local/bin/aios-ctl
    if tokens[0] in ("aios-ctl", AIOS_CTL_BIN):
        return run_aios_ctl(tokens[1:], timeout=timeout)

    if tokens[0] in ("aios-refresh", "/usr/local/bin/aios-refresh"):
        t0 = time.monotonic()
        rc, out, err = _run(["sudo", "-n", "/usr/local/bin/aios-refresh"], timeout=timeout)
        dt = round(time.monotonic() - t0, 2)
        return {
            "ok": rc == 0,
            "returncode": rc,
            "duration_seconds": dt,
            "command": "sudo -n /usr/local/bin/aios-refresh",
            "output": _clip((out + ("\n" + err if err else "")).strip() or "(no output)", 8000),
        }

    # Attempt sudo -n directly for any other privileged command (will succeed if sudoers permits NOPASSWD)
    t0 = time.monotonic()
    rc, out, err = _run(["sudo", "-n", "/bin/bash", "-lc", stripped], timeout=timeout)
    dt = round(time.monotonic() - t0, 2)
    combined = (out + ("\n" + err if err else "")).strip()
    if rc != 0 and "password is required" in combined.lower():
        combined += (
            "\n\n[Policy note] Non-interactive passwordless root on this host is scoped to "
            "`sudo -n /usr/local/bin/aios-ctl` (transactional Snapper-protected daemon, scx, sysctl-tune, "
            "btrfs-maint, ufw-lan, pkg-install/upgrade, unit-install, snapshot, doctor, audit, rollback). "
            "Use `run_aios_ctl` for managed root operations, or run arbitrary interactive sudo commands in the Terminal tab."
        )
    return {
        "ok": rc == 0,
        "returncode": rc,
        "duration_seconds": dt,
        "command": f"sudo -n {stripped}",
        "output": _clip(combined or "(no output)", 8000),
    }


def _venice_tools_schema(sudo_enabled: bool) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {
            "type": "function",
            "function": {
                "name": "get_hardware_telemetry",
                "description": "Read live workstation hardware telemetry: dual-socket CPU temperatures, frequencies/governor, 4 Dell chassis/CPU fans, NUMA node memory balance, NVMe drive temperatures, NVIDIA GPU stats, sched-ext scheduler state, and recent aios-ctl audit log.",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "run_shell",
                "description": "Run a bash command on this CachyOS Linux workstation (non-root) to inspect hardware, logs, processes, disks, network, systemd status, sensors, nvidia-smi, btrfs, etc.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string", "description": "Bash command to execute."},
                        "cwd": {"type": "string", "description": "Optional working directory (default /mnt/sas3008/AI_OS)."},
                    },
                    "required": ["command"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read the contents of a local text/config/log file (up to 32 KiB).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Absolute path to file."},
                    },
                    "required": ["path"],
                },
            },
        },
    ]
    if sudo_enabled:
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": "run_aios_ctl",
                    "description": (
                        "Execute transactional root-privileged OS & hardware control via `sudo -n /usr/local/bin/aios-ctl` "
                        "(automatically wrapped in Btrfs/Snapper snapshots + journald audit). "
                        "Supported subcommands: version, doctor, snapshot, scx <get|bpfland|lavd|cosmos|rusty|flash|stop>, "
                        "usb <resolve|list|port|driver|claim> ..., flash <begin|end|verify|status> ..., "
                        "tool <ensure|doctor>, udev-install <android-download>, log <cmd> <outcome>, ssh <status|on|off>, "
                        "daemon <status|start|stop|restart|reload|enable|disable> <unit>, "
                        "btrfs-maint <scrub-status|trim-nvme|balance-light>, sysctl-tune <key> <int_value>, "
                        "ufw-lan <allow|delete> <port> <tcp|udp> [comment], pkg-install <pkg>..., pkg-remove <pkg>..., "
                        "pkg-upgrade, unit-install <unit> <file>, unit-remove <unit>, rollback-info <snap_id>, audit [lines], telemetry, backup."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "args": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Argument list passed to aios-ctl, e.g. ['doctor'] or ['scx', 'bpfland'] or ['daemon', 'restart', 'aios-router.service'].",
                            }
                        },
                        "required": ["args"],
                    },
                },
            }
        )
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": "run_sudo",
                    "description": (
                        "Run a privileged sudo command (`sudo -n`). Automatically routes `aios-ctl ...` commands through "
                        "passwordless transactional `/usr/local/bin/aios-ctl`. Use `run_aios_ctl` whenever possible."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string", "description": "Privileged command to run with sudo."},
                        },
                        "required": ["command"],
                    },
                },
            }
        )
    return tools


def _execute_hw_tool(name: str, args: dict[str, Any], sudo_enabled: bool) -> tuple[str, dict[str, Any]]:
    """Execute one tool call and return (output_text, summary_params)."""
    if name == "get_hardware_telemetry":
        data = get_hardware_telemetry()
        return _clip(json.dumps(data, ensure_ascii=False, indent=2), 8000), {}

    if name == "run_shell":
        cmd = str(args.get("command") or "").strip()
        cwd = str(args.get("cwd") or "/mnt/sas3008/AI_OS").strip()
        if not Path(cwd).is_dir():
            cwd = str(Path.home())
        if not cmd:
            return "Error: empty command", {"command": ""}
        t0 = time.monotonic()
        rc, out, err = _run(["/bin/bash", "-lc", cmd], timeout=45.0, cwd=cwd)
        dt = round(time.monotonic() - t0, 2)
        combined = (out + ("\n" + err if err else "")).strip() or "(no output)"
        return f"exit={rc} ({dt}s)\n{_clip(combined, 8000)}", {"command": cmd, "cwd": cwd}

    if name == "read_file":
        path_str = str(args.get("path") or "").strip()
        try:
            p = Path(path_str).expanduser().resolve()
            if not p.is_file():
                return f"Error: file not found: {path_str}", {"path": path_str}
            # Block reading sealed secrets files directly
            if p.name in ("secrets.env", "vault.key", "token", ".aios_bridge_token"):
                return "Error: refused to read sealed credential file.", {"path": str(p)}
            text = p.read_bytes()[:32768].decode("utf-8", errors="replace")
            return _clip(text, 8000), {"path": str(p)}
        except Exception as exc:
            return f"Error: {exc}", {"path": path_str}

    if name == "run_aios_ctl":
        if not sudo_enabled:
            return "Error: Sudo abilities are currently toggled OFF on the dashboard.", {"args": args.get("args")}
        raw_args = args.get("args") or []
        if isinstance(raw_args, str):
            raw_args = shlex.split(raw_args)
        res = run_aios_ctl([str(x) for x in raw_args])
        return f"exit={res['returncode']} ({res.get('duration_seconds', 0)}s)\n{res['output']}", {"args": raw_args}

    if name == "run_sudo":
        if not sudo_enabled:
            return "Error: Sudo abilities are currently toggled OFF on the dashboard.", {"command": args.get("command")}
        cmd = str(args.get("command") or "").strip()
        res = run_sudo_command(cmd)
        return f"exit={res['returncode']} ({res.get('duration_seconds', 0)}s)\n{res['output']}", {"command": cmd}

    return f"Error: unknown tool '{name}'", args


def _venice_stream_once(
    *,
    api_key: str,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    active: dict[str, Any],
    timeout: int = 120,
) -> Iterator[tuple[str, Any]]:
    cancel_ev: threading.Event = active["cancel"]
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": 4096,
        "temperature": 0.2,
        "stream": True,
        "tools": tools,
        "tool_choice": "auto",
        "venice_parameters": {"include_venice_system_prompt": False},
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "AI_OS-HW-Ops/1.0",
    }
    req = urllib.request.Request(
        VENICE_API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    resp = urllib.request.urlopen(req, timeout=timeout)
    active["resp"] = resp
    text_parts: list[str] = []
    tool_calls_by_idx: dict[int, dict[str, Any]] = {}
    usage: dict[str, Any] = {}
    splitter = ThinkTagSplitter()
    try:
        for raw_line in resp:
            if cancel_ev.is_set():
                yield ("cancelled", None)
                return
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line or line.startswith(":") or not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if not data_str:
                continue
            if data_str == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            u = chunk.get("usage")
            if isinstance(u, dict) and u:
                usage = {
                    "input_tokens": int(u.get("prompt_tokens") or u.get("input_tokens") or 0),
                    "output_tokens": int(u.get("completion_tokens") or u.get("output_tokens") or 0),
                    "thinking_tokens": int(
                        (u.get("completion_tokens_details") or {}).get("reasoning_tokens")
                        or u.get("reasoning_tokens")
                        or u.get("thinking_tokens")
                        or 0
                    ),
                }
            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            r_piece = delta.get("reasoning_content") or delta.get("reasoning") or ""
            if r_piece:
                yield ("thinking", str(r_piece))
            content_piece = delta.get("content") or ""
            if content_piece:
                for kind, seg in splitter.feed(content_piece):
                    if kind == "thinking":
                        yield ("thinking", seg)
                    else:
                        text_parts.append(seg)
                        yield ("delta", seg)
            tc_list = delta.get("tool_calls") or []
            for tc in tc_list:
                idx = int(tc.get("index", 0))
                slot = tool_calls_by_idx.setdefault(
                    idx,
                    {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                )
                if tc.get("id"):
                    slot["id"] = str(tc["id"])
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["function"]["name"] += str(fn["name"])
                if fn.get("arguments"):
                    slot["function"]["arguments"] += str(fn["arguments"])
        for kind, seg in splitter.flush():
            if kind == "thinking":
                yield ("thinking", seg)
            else:
                text_parts.append(seg)
                yield ("delta", seg)
        ordered_tcs = [tool_calls_by_idx[i] for i in sorted(tool_calls_by_idx)]
        for i, tc in enumerate(ordered_tcs):
            if not tc["id"]:
                tc["id"] = f"call_{int(time.time() * 1000)}_{i}"
        yield (
            "round_end",
            {
                "text": "".join(text_parts),
                "tool_calls": ordered_tcs,
                "usage": usage,
            },
        )
    finally:
        active.pop("resp", None)
        try:
            resp.close()
        except Exception:
            pass


def stream_venice_hw_agent(
    *,
    messages: list[dict[str, Any]],
    model: str,
    sudo_enabled: bool,
    active: dict[str, Any],
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Run a multi-step streaming Venice LLM agent equipped with OS, hardware, and sudo tools."""
    load_sealed_secrets()
    api_key = os.environ.get("VENICE_API_KEY", "").strip()
    if not api_key:
        yield ("error", {"message": "VENICE_API_KEY is not set in ~/.config/aios/secrets.env."})
        return

    chosen_model = (model or VENICE_OPS_MODEL_DEFAULT).strip() or VENICE_OPS_MODEL_DEFAULT
    cancel_ev = active.setdefault("cancel", threading.Event())
    tools = _venice_tools_schema(sudo_enabled)
    convo = list(messages)
    t0 = time.monotonic()
    step_index = 0
    total_usage = {"input_tokens": 0, "output_tokens": 0}
    assembled_all: list[str] = []

    for _round in range(10):
        if cancel_ev.is_set():
            yield (
                "result",
                {
                    "status": "cancelled",
                    "text": "".join(assembled_all),
                    "duration": round(time.monotonic() - t0, 3),
                    "usage": total_usage,
                },
            )
            return

        round_text = ""
        round_tcs: list[dict[str, Any]] = []
        cancelled = False
        yield ("phase", {"phase": "thinking", "detail": f"Venice reasoning (round {_round + 1})…"})
        try:
            for ev, val in _venice_stream_once(
                api_key=api_key,
                model=chosen_model,
                messages=convo,
                tools=tools,
                active=active,
            ):
                if ev == "thinking":
                    yield ("thinking", {"text": val, "source": chosen_model, "mode": "delta"})
                elif ev == "delta":
                    assembled_all.append(val)
                    yield ("delta", {"text": val})
                elif ev == "cancelled":
                    cancelled = True
                    break
                elif ev == "round_end":
                    round_text = val["text"]
                    round_tcs = val["tool_calls"]
                    u = val.get("usage") or {}
                    total_usage["input_tokens"] += int(u.get("input_tokens") or 0)
                    total_usage["output_tokens"] += int(u.get("output_tokens") or 0)
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:400]
            except Exception:
                pass
            msg = redact(f"Venice API HTTP {exc.code}: {err_body or exc}")
            yield ("error", {"message": msg})
            yield (
                "result",
                {
                    "status": "error",
                    "text": "".join(assembled_all) or f"**Error:** `{msg}`",
                    "duration": round(time.monotonic() - t0, 3),
                    "usage": total_usage,
                },
            )
            return
        except Exception as exc:
            if cancel_ev.is_set():
                cancelled = True
            else:
                msg = redact(str(exc))
                yield ("error", {"message": msg})
                yield (
                    "result",
                    {
                        "status": "error",
                        "text": "".join(assembled_all) or f"**Error:** `{msg}`",
                        "duration": round(time.monotonic() - t0, 3),
                        "usage": total_usage,
                    },
                )
                return

        if cancelled:
            yield (
                "result",
                {
                    "status": "cancelled",
                    "text": "".join(assembled_all),
                    "duration": round(time.monotonic() - t0, 3),
                    "usage": total_usage,
                },
            )
            return

        if not round_tcs:
            # Final assistant answer complete
            if total_usage["input_tokens"] or total_usage["output_tokens"]:
                yield ("usage", {"usage": total_usage, "duration": round(time.monotonic() - t0, 3)})
            yield (
                "result",
                {
                    "status": "done",
                    "text": "".join(assembled_all),
                    "duration": round(time.monotonic() - t0, 3),
                    "usage": total_usage,
                },
            )
            return

        # Append assistant tool-call turn to conversation for the next Venice round
        convo.append(
            {
                "role": "assistant",
                "content": round_text or None,
                "tool_calls": round_tcs,
            }
        )

        # Execute each tool call and stream tool cards to UI
        for tc in round_tcs:
            if cancel_ev.is_set():
                yield (
                    "result",
                    {
                        "status": "cancelled",
                        "text": "".join(assembled_all),
                        "duration": round(time.monotonic() - t0, 3),
                        "usage": total_usage,
                    },
                )
                return
            step_index += 1
            fn_name = (tc.get("function") or {}).get("name") or "tool"
            raw_args = (tc.get("function") or {}).get("arguments") or "{}"
            try:
                parsed_args = json.loads(raw_args) if raw_args.strip() else {}
                if not isinstance(parsed_args, dict):
                    parsed_args = {"raw": raw_args}
            except json.JSONDecodeError:
                parsed_args = {"raw": raw_args}

            t_tool = time.monotonic()
            yield (
                "tool",
                {
                    "step_index": step_index,
                    "type": "tool",
                    "state": "ACTIVE",
                    "tool_name": f"venice:{fn_name}",
                    "parameters": parsed_args,
                    "output": None,
                },
            )
            tool_out, clean_params = _execute_hw_tool(fn_name, parsed_args, sudo_enabled=sudo_enabled)
            yield (
                "tool",
                {
                    "step_index": step_index,
                    "type": "tool",
                    "state": "DONE",
                    "tool_name": f"venice:{fn_name}",
                    "parameters": clean_params,
                    "output": tool_out,
                    "duration_seconds": round(time.monotonic() - t_tool, 2),
                },
            )
            convo.append(
                {
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "name": fn_name,
                    "content": tool_out,
                }
            )
        # Add clean newline separator if the model produced text before tool calls
        if round_text and not round_text.endswith("\n"):
            assembled_all.append("\n\n")
            yield ("delta", {"text": "\n\n"})

    # Reached max tool rounds
    yield (
        "result",
        {
            "status": "done",
            "text": "".join(assembled_all) or "Reached maximum tool iterations.",
            "duration": round(time.monotonic() - t0, 3),
            "usage": total_usage,
        },
    )
