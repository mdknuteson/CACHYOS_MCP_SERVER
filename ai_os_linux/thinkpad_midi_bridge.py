#!/usr/bin/env python3
"""
thinkpad_midi_bridge.py - Zero-dependency Linux RawMIDI <-> AI_OS Cockpit bridge
for the Manjaro ThinkPad (kernel 7.3.4) connected to a Roland KR-177 88-key piano.

Pure Python 3 standard library (no pip/mido/rtmidi needed on Manjaro!).

Quick run on Manjaro ThinkPad:
  curl -fsSL http://192.168.8.222:8100/api/piano/bridge.py -o ~/thinkpad_midi_bridge.py
  python3 ~/thinkpad_midi_bridge.py --host 192.168.8.222

Or over Tailscale:
  python3 ~/thinkpad_midi_bridge.py --url https://cachyos.tail68d22d.ts.net:10000

Optional flags:
  --device /dev/snd/midiC1D0   Explicit RawMIDI device (auto-detects USB Midi by default)
  --test                       Play a soft Cmaj9 roll directly on the local Roland KR-177 and exit
  --install-service            Install & enable ~/.config/systemd/user/aios-piano-bridge.service
"""

from __future__ import annotations

import argparse
import glob
import http.client
import json
import os
import select
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any


def list_midi_devices() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for p in sorted(glob.glob("/dev/snd/midiC*D*")):
        name = Path(p).name
        card = "".join(ch for ch in name.split("D")[0] if ch.isdigit())
        label = name
        if card:
            id_file = Path(f"/proc/asound/card{card}/id")
            if id_file.is_file():
                label = f"{id_file.read_text(encoding='utf-8', errors='ignore').strip()} ({name})"
        out.append((p, label))
    return out


def pick_device(explicit: str = "") -> tuple[str, str] | None:
    devs = list_midi_devices()
    if explicit:
        for p, lbl in devs:
            if p == explicit:
                return (p, lbl)
        return (explicit, explicit) if Path(explicit).exists() else None
    for p, lbl in devs:
        if any(k in lbl.lower() for k in ("usb", "midi", "roland")):
            return (p, lbl)
    return devs[0] if devs else None


class RawMidiByteParser:
    """Minimal pure-Python MIDI 1.0 byte stream parser (handles running status & realtime bytes)."""

    def __init__(self) -> None:
        self._status = 0
        self._data: list[int] = []

    @staticmethod
    def _expected_len(status: int) -> int:
        hi = status & 0xF0
        if hi in (0x80, 0x90, 0xA0, 0xB0, 0xE0):
            return 2
        if hi in (0xC0, 0xD0):
            return 1
        return 0

    def feed(self, chunk: bytes) -> list[tuple[int, int, int]]:
        events: list[tuple[int, int, int]] = []
        for b in chunk:
            if b >= 0xF8:
                continue  # ignore realtime clock/active-sensing
            if b >= 0x80:
                if b >= 0xF0:
                    self._status = 0
                    self._data.clear()
                else:
                    self._status = b
                    self._data.clear()
                continue
            if not self._status:
                continue
            self._data.append(b)
            need = self._expected_len(self._status)
            if need and len(self._data) >= need:
                d1 = self._data[0]
                d2 = self._data[1] if need == 2 else 0
                events.append((self._status, d1, d2))
                self._data.clear()
        return events


class PersistentPoster:
    """Keep-alive HTTP/HTTPS JSON POST helper for sub-5ms MIDI IN forwarding."""

    def __init__(self, base_url: str, token: str = "") -> None:
        parsed = urllib.parse.urlparse(base_url.rstrip("/"))
        self.scheme = parsed.scheme or "http"
        self.host = parsed.hostname or "192.168.8.222"
        self.port = parsed.port or (443 if self.scheme == "https" else 80)
        self.base_path = parsed.path.rstrip("/")
        self.token = token
        self._lock = threading.Lock()
        self._conn: http.client.HTTPConnection | None = None

    def _connect(self) -> http.client.HTTPConnection:
        if self.scheme == "https":
            return http.client.HTTPSConnection(self.host, self.port, timeout=4.0, context=ssl.create_default_context())
        return http.client.HTTPConnection(self.host, self.port, timeout=4.0)

    def post(self, path: str, payload: dict[str, Any]) -> bool:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json", "Connection": "keep-alive"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        full_path = self.base_path + path
        with self._lock:
            for _ in range(2):
                try:
                    if self._conn is None:
                        self._conn = self._connect()
                    self._conn.request("POST", full_path, body=body, headers=headers)
                    resp = self._conn.getresponse()
                    resp.read()
                    return 200 <= resp.status < 300
                except Exception:
                    try:
                        if self._conn:
                            self._conn.close()
                    except Exception:
                        pass
                    self._conn = None
        return False


class ThinkPadMidiBridge:
    def __init__(self, base_url: str, explicit_dev: str = "", token: str = "") -> None:
        self.base_url = base_url.rstrip("/")
        self.explicit_dev = explicit_dev
        self.token = token
        self.hostname = socket.gethostname()
        self.poster = PersistentPoster(self.base_url, token=token)
        self._stop = threading.Event()
        self._fd_lock = threading.Lock()
        self._fd: int | None = None
        self._dev_path = ""
        self._dev_label = ""

    def open_device(self) -> bool:
        with self._fd_lock:
            self.close_device()
            picked = pick_device(self.explicit_dev)
            if not picked:
                return False
            path, label = picked
            try:
                self._fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
                self._dev_path = path
                self._dev_label = label
                print(f"[bridge] Connected local MIDI: {label} ({path})", flush=True)
                return True
            except OSError as exc:
                print(f"[bridge] Cannot open {path}: {exc}", file=sys.stderr, flush=True)
                self._fd = None
                return False

    def close_device(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def write_midi(self, raw: bytes) -> None:
        with self._fd_lock:
            if self._fd is None:
                return
            try:
                os.write(self._fd, raw)
            except OSError:
                self.close_device()
                print("[bridge] Local MIDI device disconnected; waiting to reconnect…", file=sys.stderr, flush=True)

    def panic(self) -> None:
        for ch in (0, 1):
            self.write_midi(bytes([0xB0 | ch, 64, 0]))
            self.write_midi(bytes([0xB0 | ch, 123, 0]))
            self.write_midi(bytes([0xB0 | ch, 120, 0]))

    def local_test_chord(self) -> int:
        if not self.open_device():
            print("No local USB-MIDI device found under /dev/snd/midiC*D*", file=sys.stderr)
            return 1
        print(f"[bridge] Sending warm Cmaj9 roll to {self._dev_label}…")
        self.write_midi(bytes([0xC0, 0]))
        self.write_midi(bytes([0xB0, 64, 127]))
        chord = [48, 55, 60, 64, 67, 71, 74]
        for i, n in enumerate(chord):
            self.write_midi(bytes([0x90, n, 58 + i * 5]))
            time.sleep(0.055)
        time.sleep(1.3)
        for n in chord:
            self.write_midi(bytes([0x80, n, 0]))
        time.sleep(0.15)
        self.write_midi(bytes([0xB0, 64, 0]))
        self.close_device()
        print("[bridge] Done!")
        return 0

    def _midi_in_loop(self) -> None:
        parser = RawMidiByteParser()
        next_try = 0.0
        while not self._stop.is_set():
            fd = self._fd
            if fd is None:
                if time.time() >= next_try:
                    next_try = time.time() + 2.5
                    self.open_device()
                time.sleep(0.2)
                continue
            try:
                r, _, _ = select.select([fd], [], [], 0.15)
                if not r:
                    continue
                chunk = os.read(fd, 256)
                if not chunk:
                    continue
                for status, d1, d2 in parser.feed(chunk):
                    cmd = status & 0xF0
                    if cmd == 0x90 and d2 > 0:
                        self.poster.post("/api/piano/remote_in", {"type": "note_on", "note": d1, "velocity": d2})
                    elif cmd == 0x80 or (cmd == 0x90 and d2 == 0):
                        self.poster.post("/api/piano/remote_in", {"type": "note_off", "note": d1, "velocity": 0})
                    elif cmd == 0xB0 and d1 == 64:
                        self.poster.post("/api/piano/remote_in", {"type": "cc", "control": 64, "value": d2})
            except OSError:
                with self._fd_lock:
                    self.close_device()
                time.sleep(0.5)

    def _heartbeat_loop(self) -> None:
        while not self._stop.is_set():
            self.poster.post(
                "/api/piano/bridge_heartbeat",
                {
                    "host": self.hostname,
                    "connected": self._fd is not None,
                    "device": self._dev_label,
                    "path": self._dev_path,
                },
            )
            self._stop.wait(timeout=5.0)

    def _sse_out_loop(self) -> None:
        parsed = urllib.parse.urlparse(self.base_url)
        scheme = parsed.scheme or "http"
        host = parsed.hostname or "192.168.8.222"
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path.rstrip("/") + "/api/piano/events"
        headers = {"Accept": "text/event-stream"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        while not self._stop.is_set():
            conn: http.client.HTTPConnection | None = None
            try:
                conn = (
                    http.client.HTTPSConnection(host, port, timeout=25.0, context=ssl.create_default_context())
                    if scheme == "https"
                    else http.client.HTTPConnection(host, port, timeout=25.0)
                )
                conn.request("GET", path, headers=headers)
                resp = conn.getresponse()
                if resp.status != 200:
                    raise RuntimeError(f"SSE HTTP {resp.status}")
                print(f"[bridge] Subscribed to AI_OS Cockpit SSE ({self.base_url})", flush=True)
                while not self._stop.is_set():
                    line = resp.readline()
                    if not line:
                        break
                    if not line.startswith(b"data:"):
                        continue
                    try:
                        ev = json.loads(line[5:].decode("utf-8", errors="replace"))
                    except Exception:
                        continue
                    self._dispatch_out(ev)
            except Exception as exc:
                if not self._stop.is_set():
                    print(f"[bridge] SSE reconnecting ({exc})…", file=sys.stderr, flush=True)
                    self.panic()
                    self._stop.wait(timeout=2.0)
            finally:
                try:
                    if conn:
                        conn.close()
                except Exception:
                    pass

    def _dispatch_out(self, ev: dict[str, Any]) -> None:
        t = ev.get("type")
        ch = int(ev.get("ch", 0)) & 0x0F
        if t == "note" and ev.get("who") == "mack":
            n = int(ev.get("note", 60)) & 0x7F
            if ev.get("on"):
                v = max(1, min(127, int(ev.get("vel", 72))))
                self.write_midi(bytes([0x90 | ch, n, v]))
            else:
                self.write_midi(bytes([0x80 | ch, n, 0]))
        elif t == "cc":
            self.write_midi(bytes([0xB0 | ch, int(ev.get("control", 64)) & 0x7F, int(ev.get("value", 0)) & 0x7F]))
        elif t == "program":
            self.write_midi(bytes([0xC0 | ch, int(ev.get("program", 0)) & 0x7F]))
        elif t == "panic":
            self.panic()

    def run(self) -> int:
        def _sig(_signum: int, _frame: Any) -> None:
            print("\n[bridge] Stopping cleanly (All Notes Off)…", flush=True)
            self._stop.set()
            self.panic()
            self.close_device()

        signal.signal(signal.SIGINT, _sig)
        signal.signal(signal.SIGTERM, _sig)

        self.open_device()
        t_in = threading.Thread(target=self._midi_in_loop, daemon=True)
        t_hb = threading.Thread(target=self._heartbeat_loop, daemon=True)
        t_in.start()
        t_hb.start()
        self._sse_out_loop()
        self.panic()
        self.close_device()
        return 0


def install_user_service(base_url: str, script_path: Path) -> int:
    unit_dir = Path.home() / ".config/systemd/user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit_file = unit_dir / "aios-piano-bridge.service"
    unit = f"""[Unit]
Description=AI_OS Roland KR-177 USB-MIDI Bridge (ThinkPad -> CachyOS Cockpit)
After=network-online.target

[Service]
Type=simple
ExecStart={sys.executable} {script_path.resolve()} --url {base_url}
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
"""
    unit_file.write_text(unit, encoding="utf-8")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "--user", "enable", "--now", "aios-piano-bridge.service"], check=False)
    print(f"Installed & started {unit_file}")
    print("Status: systemctl --user status aios-piano-bridge.service")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Zero-dependency Linux RawMIDI bridge for AI_OS Piano Bench")
    ap.add_argument("--host", default="192.168.8.222", help="CachyOS Cockpit LAN IP/hostname (default: 192.168.8.222)")
    ap.add_argument("--port", type=int, default=8100, help="Cockpit port (default: 8100)")
    ap.add_argument("--url", default="", help="Full Cockpit URL (overrides --host/--port, e.g. https://cachyos.tail68d22d.ts.net:10000)")
    ap.add_argument("--device", default="", help="Explicit /dev/snd/midiC*D* path (auto-detects USB Midi)")
    ap.add_argument("--token", default=os.environ.get("AIOS_SERVICE_TOKEN", ""), help="Optional AIOS service token")
    ap.add_argument("--test", action="store_true", help="Play a local Cmaj9 roll on the Roland KR-177 and exit")
    ap.add_argument("--install-service", action="store_true", help="Install & enable user systemd service on this laptop")
    args = ap.parse_args()

    base_url = args.url.strip() or f"http://{args.host}:{args.port}"
    if args.install_service:
        return install_user_service(base_url, Path(__file__))

    bridge = ThinkPadMidiBridge(base_url=base_url, explicit_dev=args.device, token=args.token)
    if args.test:
        return bridge.local_test_chord()
    return bridge.run()


if __name__ == "__main__":
    raise SystemExit(main())
