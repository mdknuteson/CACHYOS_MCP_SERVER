#!/usr/bin/env python3
"""
aios_watchdog.py - Autonomous closed-loop self-healing watchdog for AI_OS.

Runs every 5 minutes (aios-watchdog.timer). Reads services.json (shared registry):
  1. For every service with "watch": true it checks systemd state + HTTP health.
  2. It restarts a unit (via `sudo -n aios-ctl daemon restart`) ONLY when it is genuinely down:
       - never during the post-boot grace window (default 240 s of system uptime),
       - never while the unit is still inside its own start grace (llama 480 s, VMs 240 s, ...),
       - never inside the per-unit cooldown after a previous restart,
       - never more than max_restarts_per_hour times (then it raises RESTART_CAP and stops).
  3. Disk thresholds (/, /boot, /mnt/nvme-fast, /mnt/sas3008 < 85%).

Status values: nominal | starting (units still inside grace) | healed | degraded.
Exit code is non-zero only for real alerts (FAILED_HEAL, RESTART_CAP, DISK_HIGH).
"""

from __future__ import annotations

import datetime
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

AI_OS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(AI_OS_DIR))
import aios_services  # noqa: E402

AIOS_CTL = "/usr/local/bin/aios-ctl"
STATE_FILE = Path("/mnt/nvme-fast/scratch/watchdog_state.json")
HISTORY_FILE = Path("/mnt/nvme-fast/scratch/watchdog_history.json")
WATCHED_MOUNTS = ["/", "/boot", "/mnt/nvme-fast", "/mnt/sas3008"]

try:
    import aios_memory  # type: ignore
except Exception:  # pragma: no cover
    aios_memory = None


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def log_event(summary: str, verification: str) -> None:
    if aios_memory is None:
        return
    try:
        conn = aios_memory.connect_rw()
        try:
            conn.execute(
                "INSERT INTO change_log (timestamp, area, summary, artifacts_json, verification, rollback_note) VALUES (?, ?, ?, ?, ?, ?)",
                (utc_now(), "watchdog", summary, "[]", verification, ""),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


# ------------------------------------------------------------------ decision logic (pure, unit-tested)


def decide(
    *,
    state: str,
    http_ok: bool | None,
    age_sec: float | None,
    sys_uptime_sec: float,
    grace_sec: float,
    boot_grace_sec: float,
    restart_times: list[float],
    now: float,
    cooldown_sec: float,
    max_per_hour: int,
) -> tuple[str, str]:
    """Return (action, reason). action in: ok | starting | restart | cap | cooldown."""
    healthy = state == "active" and http_ok is not False
    if healthy:
        return "ok", "healthy"
    if sys_uptime_sec < boot_grace_sec and state in ("active", "activating", "reloading", "inactive"):
        return "starting", f"post-boot grace ({int(sys_uptime_sec)}s < {int(boot_grace_sec)}s)"
    if state in ("activating", "reloading"):
        return "starting", f"unit {state}"
    if state == "active" and age_sec is not None and age_sec < grace_sec:
        return "starting", f"inside start grace ({int(age_sec)}s < {int(grace_sec)}s)"
    recent = [t for t in restart_times if now - t < 3600]
    if len(recent) >= max_per_hour:
        return "cap", f"{len(recent)} restarts in the last hour (cap {max_per_hour})"
    if recent and now - max(recent) < cooldown_sec:
        return "cooldown", f"last restart {int(now - max(recent))}s ago (cooldown {int(cooldown_sec)}s)"
    return "restart", f"state={state} http_ok={http_ok}"


def load_history() -> dict[str, list[float]]:
    try:
        raw = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        return {k: [float(x) for x in v] for k, v in raw.items()}
    except Exception:
        return {}


def save_history(hist: dict[str, list[float]]) -> None:
    now = time.time()
    pruned = {k: [t for t in v if now - t < 86400] for k, v in hist.items()}
    try:
        HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        HISTORY_FILE.write_text(json.dumps(pruned), encoding="utf-8")
    except Exception:
        pass


def unit_state(unit: str) -> str:
    p = subprocess.run(["systemctl", "is-active", unit], text=True, capture_output=True)
    return p.stdout.strip() or "unknown"


def restart_unit(unit: str) -> int:
    return subprocess.run(["sudo", "-n", AIOS_CTL, "daemon", "restart", unit], text=True, capture_output=True).returncode


def start_unit(unit: str) -> int:
    return subprocess.run(["sudo", "-n", AIOS_CTL, "daemon", "start", unit], text=True, capture_output=True).returncode


def check_login_planes(report: dict[str, Any]) -> dict[str, Any]:
    """Verify text TTY, graphical DM / NVIDIA health, RDP VM proxy, and loopback console."""
    p_def = subprocess.run(["systemctl", "get-default"], text=True, capture_output=True)
    default_target = p_def.stdout.strip() or "unknown"
    tty1 = unit_state("getty@tty1.service")
    tty2 = unit_state("getty@tty2.service")
    lightdm = unit_state("lightdm.service")
    nv_susp = unit_state("nvidia-suspend.service")
    nv_res = unit_state("nvidia-resume.service")
    rdp_proxy = unit_state("aios-vm-rdp-proxy.service")
    ttyd = unit_state("aios-console-ttyd.service")
    hmi = unit_state("aios-hmi.service")

    text_unit = "getty@tty1.service" if default_target == "multi-user.target" else "getty@tty2.service"
    text_state = tty1 if text_unit == "getty@tty1.service" else tty2
    if text_state != "active":
        rc = start_unit(text_unit)
        if rc == 0:
            time.sleep(0.5)
            text_state = unit_state(text_unit)
            if text_unit == "getty@tty1.service":
                tty1 = text_state
            else:
                tty2 = text_state
            if text_state == "active":
                report["healed"].append({"unit": text_unit, "action": "start", "reason": "text login getty restored"})
                log_event(f"aios-watchdog restored text login {text_unit}", "Started getty via aios-ctl.")

    gpu_wedged = (nv_susp == "failed") or (nv_res in ("activating", "failed"))
    if gpu_wedged:
        report["alerts"].append(f"LOGIN_PLANE_GPU_STUCK:nvidia-suspend={nv_susp},nvidia-resume={nv_res}")

    text_ok = (tty1 == "active") or (tty2 == "active")
    if not text_ok:
        report["alerts"].append(f"TEXT_LOGIN_DOWN:{text_unit}={text_state}")

    available_planes = sum(
        [
            1 if text_ok else 0,
            1 if rdp_proxy == "active" else 0,
            1 if ttyd == "active" else 0,
            1 if hmi == "active" else 0,
        ]
    )
    if available_planes < 2:
        report["alerts"].append(f"LOW_LOGIN_REDUNDANCY:only {available_planes} access plane(s) active")

    return {
        "default_target": default_target,
        "text_login": {"ok": text_ok, "primary_unit": text_unit, "tty1": tty1, "tty2": tty2},
        "graphical_console": {
            "ok": (lightdm == "active" and not gpu_wedged) if default_target == "graphical.target" else True,
            "lightdm": lightdm,
            "gpu_wedged": gpu_wedged,
            "nvidia_suspend": nv_susp,
            "nvidia_resume": nv_res,
        },
        "rdp_vm_proxy": rdp_proxy,
        "cockpit_console_ttyd": ttyd,
        "crowpanel_hmi": hmi,
        "available_planes": available_planes,
    }


def main() -> int:
    reg = aios_services.load_registry()
    d = reg["defaults"]
    boot_grace = float(d["boot_grace_sec"])
    up_sec = aios_services.uptime_sec()
    now = time.time()
    hist = load_history()

    report: dict[str, Any] = {
        "ts": utc_now(),
        "status": "nominal",
        "uptime_sec": int(up_sec),
        "services": {},
        "disks": {},
        "healed": [],
        "starting": [],
        "skipped": [],
        "alerts": [],
    }

    for s in aios_services.probe_services(only_watch=True):
        unit = s["unit"]
        spec = next(x for x in aios_services.service_list(reg) if x["unit"] == unit)
        action, reason = decide(
            state=s["state"],
            http_ok=s["http_ok"],
            age_sec=s["age_sec"],
            sys_uptime_sec=up_sec,
            grace_sec=float(spec["grace_sec"]),
            boot_grace_sec=boot_grace,
            restart_times=hist.get(unit, []),
            now=now,
            cooldown_sec=float(spec.get("cooldown_sec", d["cooldown_sec"])),
            max_per_hour=int(spec.get("max_restarts_per_hour", d["max_restarts_per_hour"])),
        )
        entry: dict[str, Any] = {"state": s["state"], "http_ok": s["http_ok"], "action": action, "reason": reason}

        if action == "restart":
            rc = restart_unit(unit)
            hist.setdefault(unit, []).append(time.time())
            time.sleep(1.5)
            after = aios_services.probe_services(only_watch=True)
            a = next((x for x in after if x["unit"] == unit), None) or {}
            # slow starters (VMs, llama) legitimately need a while: wait up to the unit's grace
            wait_budget = min(float(spec["grace_sec"]), 60.0)
            waited = 0.0
            while a and a.get("state") == "active" and a.get("http_ok") is False and waited < wait_budget:
                time.sleep(3.0)
                waited += 3.0
                a = next((x for x in aios_services.probe_services(only_watch=True) if x["unit"] == unit), a)
            healed = rc == 0 and a.get("state") == "active" and a.get("http_ok") is not False
            entry["after"] = {"state": a.get("state"), "http_ok": a.get("http_ok")}
            entry["healed"] = healed
            if healed:
                report["healed"].append({"unit": unit, **entry})
                log_event(f"aios-watchdog auto-healed {unit}", f"Restarted via aios-ctl; verified active + healthy ({reason}).")
            elif a.get("state") == "active":
                # restarted fine, model/VM still warming up - not an alert, the next run re-checks after grace
                report["starting"].append({"unit": unit, "reason": "restarted, warming up"})
                entry["action"] = "restarted-warming"
            else:
                report["alerts"].append(f"FAILED_HEAL:{unit} ({a.get('state')}, http={a.get('http_ok')})")
                log_event(f"aios-watchdog ALERT: failed to recover {unit}", f"aios-ctl restart rc={rc}; state={a.get('state')} http={a.get('http_ok')}.")
        elif action == "starting":
            report["starting"].append({"unit": unit, "reason": reason})
        elif action in ("cap", "cooldown"):
            report["skipped"].append({"unit": unit, "action": action, "reason": reason})
            if action == "cap":
                report["alerts"].append(f"RESTART_CAP:{unit} ({reason})")
                log_event(f"aios-watchdog ALERT: restart cap hit for {unit}", reason)
        report["services"][unit] = entry

    for mnt in WATCHED_MOUNTS:
        if not Path(mnt).exists():
            continue
        du = shutil.disk_usage(mnt)
        pct = round(100.0 * du.used / du.total, 1) if du.total else 0.0
        report["disks"][mnt] = {"used_pct": pct, "free_gb": round(du.free / (1024**3), 1)}
        if pct >= 85.0:
            report["alerts"].append(f"DISK_HIGH:{mnt}={pct}%")

    report["login_planes"] = check_login_planes(report)

    if report["alerts"] or report["skipped"]:
        report["status"] = "degraded"
    elif report["healed"]:
        report["status"] = "healed"
    elif report["starting"]:
        report["status"] = "starting"

    save_history(hist)
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0 if not report["alerts"] else 1


if __name__ == "__main__":
    sys.exit(main())
