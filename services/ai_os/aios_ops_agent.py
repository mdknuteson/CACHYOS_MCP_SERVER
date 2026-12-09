#!/usr/bin/env python3
"""
aios_ops_agent.py - Loopback-only (127.0.0.1:8119) privileged action helper for AI_OS Cockpit.

Runs as User=arkan under aios.slice WITHOUT NoNewPrivileges=yes so it can invoke
the audited `sudo -n /usr/local/bin/aios-ctl` control plane while keeping
`aios-cockpit.service` hardened with NoNewPrivileges=yes.

Endpoints (all require loopback + Bearer AIOS_SERVICE_TOKEN if configured):
  GET  /health        -> {ok, service}
  GET  /ssh           -> {ok, active, enabled, listening, aios_ctl_supported}
  POST /ssh           -> {"action": "on"|"off"} -> invokes `aios-ctl ssh on|off`
  GET  /rdp-vm        -> proxies 127.0.0.1:13390/status
  POST /rdp-vm        -> {"action": "wake"|"stop"} -> proxies 127.0.0.1:13390/{wake|stop}
  GET  /login-planes  -> live status of text TTY, lightdm, ttyd, rdp proxy, nvidia lock health
  POST /heal          -> triggers bounded service restart / watchdog check
"""

from __future__ import annotations

import hmac
import http.server
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import aios_backchannel  # noqa: E402

AIOS_CTL = "/usr/local/bin/aios-ctl"
LISTEN_PORT = int(os.environ.get("AIOS_OPS_AGENT_PORT", "8119"))
RDP_STATUS_URL = os.environ.get("AIOS_RDP_STATUS_URL", "http://127.0.0.1:13390")
TTYD_URL = os.environ.get("AIOS_TTYD_URL", "http://127.0.0.1:7681")
SERVICE_TOKEN = os.environ.get("AIOS_SERVICE_TOKEN", "").strip()


def _run(cmd: list[str], timeout: float = 20.0) -> tuple[int, str, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except Exception as exc:
        return 1, "", str(exc)


def _http_get_json(url: str, timeout: float = 2.0) -> tuple[bool, dict[str, Any]]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status == 200, json.loads(r.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        return False, {"ok": False, "error": str(exc)}


def _http_post_json(url: str, timeout: float = 45.0) -> tuple[bool, dict[str, Any]]:
    try:
        req = urllib.request.Request(url, data=b"{}", method="POST", headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status == 200, json.loads(r.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        try:
            return False, json.loads(exc.read().decode("utf-8", errors="replace"))
        except Exception:
            return False, {"ok": False, "error": f"HTTP {exc.code}"}
    except Exception as exc:
        return False, {"ok": False, "error": str(exc)}


def _http_ok(url: str, timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return 200 <= r.status < 500
    except urllib.error.HTTPError as exc:
        return 200 <= exc.code < 500
    except Exception:
        return False


def _unit_state(unit: str, user: bool = False) -> str:
    cmd = ["systemctl", "--user", "is-active", unit] if user else ["systemctl", "is-active", unit]
    _, out, _ = _run(cmd, timeout=4.0)
    return out or "unknown"


def get_ssh_status() -> dict[str, Any]:
    active = _unit_state("sshd.service")
    _, en_out, _ = _run(["systemctl", "is-enabled", "sshd.service"], timeout=4.0)
    # Check whether aios-ctl has the `ssh` subcommand installed yet
    rc_ctl, out_ctl, err_ctl = _run(["sudo", "-n", AIOS_CTL, "ssh", "status"], timeout=6.0)
    ctl_supported = rc_ctl == 0
    return {
        "ok": True,
        "active": active == "active",
        "state": active,
        "enabled": en_out or "unknown",
        "aios_ctl_supported": ctl_supported,
        "detail": out_ctl if ctl_supported else "Run apply_rdp_resilient_root.sh once to enable 1-click SSH toggle",
    }


def toggle_ssh(action: str) -> tuple[int, dict[str, Any]]:
    if action not in ("on", "off"):
        return 400, {"ok": False, "error": "action must be 'on' or 'off'"}
    rc, out, err = _run(["sudo", "-n", AIOS_CTL, "ssh", action], timeout=20.0)
    st = get_ssh_status()
    if rc != 0:
        return 500, {
            "ok": False,
            "error": err or out or f"aios-ctl ssh {action} failed (rc={rc})",
            "ssh": st,
        }
    return 200, {"ok": True, "action": action, "output": out, "ssh": st}


ALLOWED_CTL_SUBCMDS = frozenset(
    {
        "version",
        "doctor",
        "telemetry",
        "audit",
        "scx",
        "snapshot",
        "btrfs-maint",
        "rollback-info",
        "refresh",
        "daemon",
        "service",
        "ssh",
        "usb",
        "flash",
        "tool",
        "udev-install",
        "log",
    }
)


def run_ctl_allowlisted(args: list[str], timeout: float = 45.0) -> tuple[int, dict[str, Any]]:
    clean = [str(a).strip() for a in args if str(a).strip()]
    if not clean:
        return 400, {"ok": False, "returncode": 2, "output": "aios-ctl subcommand required"}
    sub = clean[0]
    if sub not in ALLOWED_CTL_SUBCMDS:
        return 400, {"ok": False, "returncode": 2, "output": f"Disallowed aios-ctl subcommand: {sub}"}
    if len(clean) >= 2 and sub == "usb" and clean[1] == "watch":
        return 400, {"ok": False, "returncode": 2, "output": "'aios-ctl usb watch' streams indefinitely; use 'usb list' or open /console."}
    t0 = time.monotonic()
    rc, out, err = _run(["sudo", "-n", AIOS_CTL, *clean], timeout=timeout)
    dt = round(time.monotonic() - t0, 2)
    combined = (out + ("\n" + err if err else "")).strip()
    return (200 if rc == 0 else 400), {
        "ok": rc == 0,
        "returncode": rc,
        "duration_sec": dt,
        "args": clean,
        "output": combined[:12000],
    }


def get_login_planes() -> dict[str, Any]:
    _, default_target, _ = _run(["systemctl", "get-default"], timeout=4.0)
    tty1 = _unit_state("getty@tty1.service")
    tty2 = _unit_state("getty@tty2.service")
    lightdm = _unit_state("lightdm.service")
    nv_susp = _unit_state("nvidia-suspend.service")
    nv_res = _unit_state("nvidia-resume.service")
    ttyd_unit = _unit_state("aios-console-ttyd.service")
    ttyd_http = _http_ok(f"{TTYD_URL}/ops/console/")
    rdp_unit = _unit_state("aios-vm-rdp-proxy.service")
    rdp_ok, rdp_data = _http_get_json(f"{RDP_STATUS_URL}/status", timeout=1.5)
    hmi_unit = _unit_state("aios-hmi.service")
    krdp_unit = _unit_state("app-org.kde.krdpserver.service", user=True)

    gpu_wedged = (nv_susp == "failed") or (nv_res in ("activating", "failed"))
    text_ok = (tty2 == "active") or (tty1 == "active")
    return {
        "ok": True,
        "ts": time.time(),
        "default_target": default_target or "unknown",
        "text_login": {"ok": text_ok, "tty1": tty1, "tty2": tty2},
        "graphical_console": {"ok": (lightdm == "active" and not gpu_wedged), "lightdm": lightdm, "gpu_wedged": gpu_wedged, "nvidia_suspend": nv_susp, "nvidia_resume": nv_res},
        "host_krdp": {"ok": krdp_unit == "active" and not gpu_wedged, "state": krdp_unit},
        "rdp_vm": {"ok": rdp_unit == "active" and rdp_ok, "unit": rdp_unit, **(rdp_data if rdp_ok else {"vm_state": "offline"})},
        "cockpit_console": {"ok": ttyd_unit == "active" and ttyd_http, "unit": ttyd_unit, "http_ok": ttyd_http},
        "crowpanel_hmi": {"ok": hmi_unit == "active", "unit": hmi_unit},
        "ssh": get_ssh_status(),
    }


class OpsAgentHandler(http.server.BaseHTTPRequestHandler):
    def _send(self, code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _check_auth(self) -> bool:
        if not SERVICE_TOKEN:
            return True
        auth_h = (self.headers.get("Authorization") or "").strip()
        tok = auth_h[7:].strip() if auth_h.lower().startswith("bearer ") else (self.headers.get("X-AIOS-Token") or "").strip()
        if hmac.compare_digest(tok, SERVICE_TOKEN):
            return True
        self._send(401, {"ok": False, "error": "unauthorized"})
        return False

    def _read_json(self) -> dict[str, Any]:
        ln = int(self.headers.get("Content-Length") or "0")
        if ln <= 0:
            return {}
        return json.loads(self.rfile.read(min(ln, 65536)).decode("utf-8", errors="replace") or "{}")

    def do_GET(self) -> None:
        if self.path == "/health":
            self._send(200, {"ok": True, "service": "aios-ops-agent"})
            return
        if not self._check_auth():
            return
        if self.path == "/ssh":
            self._send(200, get_ssh_status())
        elif self.path == "/rdp-vm":
            ok, data = _http_get_json(f"{RDP_STATUS_URL}/status", timeout=2.0)
            self._send(200 if ok else 502, data)
        elif self.path == "/login-planes":
            self._send(200, get_login_planes())
        elif self.path == "/backchannel/state":
            self._send(200, aios_backchannel.get_live_state_and_drift())
        elif self.path.startswith("/backchannel/history"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            lim = int((qs.get("limit") or ["25"])[0])
            self._send(200, aios_backchannel.list_history(limit=lim))
        else:
            self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        if not self._check_auth():
            return
        try:
            body = self._read_json()
        except Exception as exc:
            self._send(400, {"ok": False, "error": f"bad json: {exc}"})
            return

        if self.path == "/ssh":
            code, res = toggle_ssh(str(body.get("action") or "").strip().lower())
            self._send(code, res)
        elif self.path == "/rdp-vm":
            act = str(body.get("action") or "").strip().lower()
            if act not in ("wake", "stop"):
                self._send(400, {"ok": False, "error": "action must be 'wake' or 'stop'"})
                return
            ok, data = _http_post_json(f"{RDP_STATUS_URL}/{act}")
            self._send(200 if ok else 502, data)
        elif self.path == "/heal":
            results: dict[str, int] = {}
            for unit in ("aios-console-ttyd.service", "aios-vm-rdp-proxy.service", "aios-hmi.service"):
                rc, _, _ = _run(["sudo", "-n", AIOS_CTL, "daemon", "restart", unit], timeout=15.0)
                results[unit] = rc
            self._send(200, {"ok": all(v == 0 for v in results.values()), "results": results})
        elif self.path == "/ctl":
            raw = body.get("args")
            if not isinstance(raw, list):
                self._send(400, {"ok": False, "error": "args list required"})
                return
            code, res = run_ctl_allowlisted([str(x) for x in raw], timeout=45.0)
            self._send(code, res)
        elif self.path == "/backchannel/snapshot":
            reason = str(body.get("reason") or "manual baseline").strip()
            caller = str(body.get("caller") or "antigravity").strip()
            self._send(200, aios_backchannel.capture_snapshot(reason=reason, caller=caller))
        elif self.path == "/backchannel/exec":
            raw = body.get("args")
            if not isinstance(raw, list):
                self._send(400, {"ok": False, "error": "args list required"})
                return
            code, res = aios_backchannel.execute_backchannel_op(
                [str(x) for x in raw],
                reason=str(body.get("reason") or "").strip(),
                caller=str(body.get("caller") or "antigravity").strip(),
                dry_run=bool(body.get("dry_run", False)),
                timeout=float(body.get("timeout") or 180.0),
            )
            self._send(code, res)
        else:
            self._send(404, {"ok": False, "error": "not found"})

    def log_message(self, *args: Any) -> None:
        pass


def main() -> int:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", LISTEN_PORT), OpsAgentHandler)
    srv.daemon_threads = True
    print(f"[aios-ops-agent] Listening on 127.0.0.1:{LISTEN_PORT} (token={'set' if SERVICE_TOKEN else 'unset'})", flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
