#!/usr/bin/env python3
"""
aios_kvm.py - NanoKVM out-of-band control for the cachyos workstation.

Talks to the Sipeed NanoKVM (192.168.8.175) over its authenticated HTTP API:
AES-CBC login (Salted__ envelope), cookie session, then power/HDMI/SSH/MCP calls.

Credentials live in ~/.config/aios/secrets.env (0600) as NANOKVM_HOST,
NANOKVM_USER, NANOKVM_PASSWORD. Never printed.

Empirical contract notes (verified live, app 2.5.4):
  - GPIO accepts only type=power|reset; actions click|long|short|force.
  - HDMI state is {enabled,signal,idleTimeout}; writes are POST /api/vm/hdmi/enable|disable.
  - Login body is AES-CBC over the password, but the AES key is derived from the
    device's fixed transport key (NANOKVM_DEVICE_KEY, default "nanokvm-sipeed-2024"),
    NOT from the password. Deriving from the password yields code -2.
  - The KVM's HDMI RX holds hot-plug asserted unconditionally: the host GPU sees
    HDMI-A-1 "connected" with a 0-byte EDID even when capture is disabled. Disabling
    HDMI therefore does NOT free VRAM. Scanout cost is ~46 MiB / P8 / 14.5 W.

Usage:
  aios_kvm.py status
  aios_kvm.py hdmi on|off|toggle
  aios_kvm.py power click|long|short|force
  aios_kvm.py ssh on|off
  aios_kvm.py hpd
  aios_kvm.py mcp tools
  aios_kvm.py raw <METHOD> <PATH> [json]
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.cookiejar
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from aios_keys import read_env_file  # noqa: E402

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
except ImportError:  # pragma: no cover
    Cipher = None

DRM_HDMI = Path("/sys/class/drm/card1-HDMI-A-1")
TIMEOUT = 20


class KVMError(RuntimeError):
    pass


DEFAULT_DEVICE_KEY = "nanokvm-sipeed-2024"


def _creds() -> tuple[str, str, str, str]:
    env = read_env_file()
    host = env.get("NANOKVM_HOST", "").strip()
    user = env.get("NANOKVM_USER", "").strip()
    pw = env.get("NANOKVM_PASSWORD", "").strip()
    dkey = env.get("NANOKVM_DEVICE_KEY", "").strip() or DEFAULT_DEVICE_KEY
    if not (host and user and pw):
        raise KVMError(
            "missing NANOKVM_HOST/NANOKVM_USER/NANOKVM_PASSWORD in ~/.config/aios/secrets.env"
        )
    return host, user, pw, dkey


def _derive(pw: bytes, salt: bytes, klen: int = 32, ivlen: int = 16) -> tuple[bytes, bytes]:
    d = b""
    p = b""
    while len(d) < klen + ivlen:
        p = hashlib.md5(p + pw + salt).digest()
        d += p
    return d[:klen], d[klen : klen + ivlen]


def _encrypt(plain: str, pw: str) -> str:
    if Cipher is None:
        raise KVMError("python-cryptography not installed")
    salt = os.urandom(8)
    key, iv = _derive(pw.encode(), salt)
    pad = 16 - (len(plain) % 16)
    data = plain.encode() + bytes([pad]) * pad
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    blob = b"Salted__" + salt + enc.update(data) + enc.finalize()
    return urllib.parse.quote(base64.b64encode(blob).decode(), safe="")


class KVM:
    def __init__(self) -> None:
        self.host, self.user, self.pw, self.dkey = _creds()
        self.base = f"http://{self.host}"
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def call(self, method: str, path: str, body: dict | None = None) -> tuple[int, str]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with self.op.open(req, timeout=TIMEOUT) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()
        except urllib.error.URLError as e:
            raise KVMError(f"unreachable {self.base}: {e.reason}") from e

    def login(self) -> None:
        st, body = self.call("POST", "/api/auth/login",
                             {"username": self.user, "password": _encrypt(self.pw, self.dkey)})
        if st != 200 or json.loads(body).get("code") != 0:
            raise KVMError(f"login failed: {st} {body[:200]}")

    def data(self, method: str, path: str, body: dict | None = None):
        st, raw = self.call(method, path, body)
        try:
            j = json.loads(raw)
        except json.JSONDecodeError:
            raise KVMError(f"{method} {path} -> {st} non-JSON: {raw[:200]}") from None
        if j.get("code") != 0:
            raise KVMError(f"{method} {path} -> {st} {j.get('msg')}")
        return j.get("data")


def _hpd() -> dict:
    status = DRM_HDMI.joinpath("status")
    edid = DRM_HDMI.joinpath("edid")
    out = {"connector": str(DRM_HDMI), "present": DRM_HDMI.exists()}
    if out["present"]:
        out["status"] = status.read_text().strip() if status.exists() else "?"
        out["edid_bytes"] = edid.stat().st_size if edid.exists() else 0
    return out


def cmd_status(k: KVM) -> int:
    hdmi = k.data("GET", "/api/vm/hdmi")
    gpio = k.data("GET", "/api/vm/gpio")
    ssh = k.data("GET", "/api/vm/ssh")
    info = k.data("GET", "/api/vm/info")
    print(f"host      {k.host}  app={info.get('application')} image={info.get('image')}")
    print(f"hdmi      enabled={hdmi.get('enabled')} signal={hdmi.get('signal')} idle={hdmi.get('idleTimeout')}")
    print(f"gpio      pwr={gpio.get('pwr')} hdd={gpio.get('hdd')}")
    print(f"ssh       enabled={ssh.get('enabled')}")
    h = _hpd()
    print(f"host-hpd  status={h.get('status')} edid_bytes={h.get('edid_bytes')}")
    if h.get("status") == "connected" and not h.get("edid_bytes"):
        print("note      HPD held by KVM RX with no EDID; disabling HDMI will not free VRAM")
    return 0


def cmd_hdmi(k: KVM, action: str) -> int:
    if action == "toggle":
        cur = k.data("GET", "/api/vm/hdmi").get("enabled")
        action = "off" if cur else "on"
    k.data("POST", f"/api/vm/hdmi/{'enable' if action == 'on' else 'disable'}")
    print(f"hdmi {action}: {k.data('GET', '/api/vm/hdmi')}")
    return 0


def cmd_power(k: KVM, action: str) -> int:
    k.data("POST", "/api/vm/gpio", {"type": "power", "action": action})
    print(f"power {action}: ok")
    return 0


def cmd_ssh(k: KVM, action: str) -> int:
    # Write route is /api/vm/ssh/enable|disable (POST /api/vm/ssh is 404).
    k.data("POST", f"/api/vm/ssh/{'enable' if action == 'on' else 'disable'}")
    print(f"ssh {action}: {k.data('GET', '/api/vm/ssh')}")
    return 0


def cmd_hpd(_k: KVM) -> int:
    print(json.dumps(_hpd(), indent=2))
    return 0


def cmd_mcp(k: KVM) -> int:
    """List MCP tools. /api/mcp requires Bearer auth with the key from /api/mcp/config."""
    cfg = k.data("GET", "/api/mcp/config")
    if not cfg.get("enabled"):
        raise KVMError("MCP disabled on device")
    key = cfg.get("apiKey", "")
    if not key:
        raise KVMError("no MCP apiKey returned by /api/mcp/config")
    req = urllib.request.Request(
        k.base + "/api/mcp", method="POST",
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode(),
        headers={"Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream",
                 "Authorization": f"Bearer {key}"},
    )
    with k.op.open(req, timeout=TIMEOUT) as r:
        raw = r.read().decode()
    # Device answers plain JSON; tolerate SSE framing too.
    payloads = [ln[5:] for ln in raw.splitlines() if ln.startswith("data:")] or [raw]
    tools: list[dict] = []
    for pl in payloads:
        try:
            tools += json.loads(pl).get("result", {}).get("tools", [])
        except json.JSONDecodeError:
            continue
    if not tools:
        raise KVMError(f"no tools parsed from /api/mcp ({len(raw)} bytes)")
    for t in tools:
        print(f"{t['name']:24} {t.get('description', '')[:70]}")
    print(f"\n{len(tools)} tools")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(prog="aios-kvm", description="NanoKVM out-of-band control")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    h = sub.add_parser("hdmi"); h.add_argument("action", choices=["on", "off", "toggle"])
    pw = sub.add_parser("power"); pw.add_argument("action", choices=["click", "long", "short", "force"])
    s = sub.add_parser("ssh"); s.add_argument("action", choices=["on", "off"])
    sub.add_parser("hpd")
    m = sub.add_parser("mcp"); m.add_argument("action", nargs="?", default="tools", choices=["tools"])
    r = sub.add_parser("raw"); r.add_argument("method"); r.add_argument("path"); r.add_argument("body", nargs="?")
    a = p.parse_args()

    try:
        k = KVM()
        k.login()
        if a.cmd == "status":
            return cmd_status(k)
        if a.cmd == "hdmi":
            return cmd_hdmi(k, a.action)
        if a.cmd == "power":
            return cmd_power(k, a.action)
        if a.cmd == "ssh":
            return cmd_ssh(k, a.action)
        if a.cmd == "hpd":
            return cmd_hpd(k)
        if a.cmd == "mcp":
            return cmd_mcp(k)
        if a.cmd == "raw":
            print(k.call(a.method, a.path, json.loads(a.body) if a.body else None))
            return 0
    except KVMError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
