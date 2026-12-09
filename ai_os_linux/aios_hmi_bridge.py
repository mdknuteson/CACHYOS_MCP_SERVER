#!/usr/bin/env python3
"""
aios_hmi_bridge.py — Pure thin-client touch HMI bridge between AI_OS Cockpit (:8100)
and the Elecrow CrowPanel 7.0" ESP32-S3 (800x480 RGB565 + GT911 touch on TCP :5001).

Supports both:
  - Protocol v2 (auto-negotiated via 0x82 HELLO):
      Anti-aliased Pillow 800x480 JPEG frames (0x10) with TrueType fonts, live
      Companion Studio persona avatars, rolling telemetry sparklines, PWM
      backlight control (0x11), and PING/RSSI telemetry (0x13/0x83).
  - Protocol v1 (automatic fallback):
      Vector opcodes 0x01..0x06.
"""

from __future__ import annotations

import argparse
import collections
import http.server
import io
import json
import math
import os
import select
import signal
import socket
import struct
import subprocess
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont, ImageOps

from aios_hmi_midi import MidiEngine, note_name

# The MIDI surface is a host-wide resource: one ALSA sequencer client, one
# virtual port. PanelSession objects are created per TCP connection (including
# every short-lived probe), so the engine must NOT live on the session.
_MIDI_ENGINE: MidiEngine | None = None
_MIDI_LOCK = threading.Lock()


def get_midi_engine() -> MidiEngine:
    """Process-wide MIDI engine, started once and shared by all sessions."""
    global _MIDI_ENGINE
    with _MIDI_LOCK:
        if _MIDI_ENGINE is None:
            eng = MidiEngine()
            eng.start()
            _MIDI_ENGINE = eng
        return _MIDI_ENGINE

W, H = 800, 480
COCKPIT_BASE = os.environ.get("AIOS_COCKPIT_URL", "http://127.0.0.1:8100").rstrip("/")
SERVICE_TOKEN = os.environ.get("AIOS_SERVICE_TOKEN", "").strip()  # internal auth for cockpit :8100
STATE_FILE = Path(os.environ.get("AIOS_HMI_STATE_FILE", "/mnt/nvme-fast/scratch/aios_hmi_state.json"))
FRAME_FILE = Path(os.environ.get("AIOS_HMI_FRAME_FILE", "/mnt/nvme-fast/scratch/aios_hmi_frame.jpg"))
CTRL_PORT = int(os.environ.get("AIOS_HMI_CTRL_PORT", "5002"))
AIOS_CTL = "/usr/local/bin/aios-ctl"

TS_CACHE_LOCK = threading.Lock()
TS_CACHE: dict[str, Any] = {"ts": 0.0, "data": {"online": False, "ip": "", "dns": "", "peers_online": 0, "peers_total": 0}}


def get_tailscale_status() -> dict[str, Any]:
    now = time.monotonic()
    with TS_CACHE_LOCK:
        if now - TS_CACHE["ts"] < 15.0:
            return dict(TS_CACHE["data"])
    data: dict[str, Any] = {"online": False, "ip": "", "dns": "", "peers_online": 0, "peers_total": 0}
    try:
        proc = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=3.0, check=False)
        if proc.returncode == 0 and proc.stdout.strip():
            raw = json.loads(proc.stdout)
            self_node = raw.get("Self") or {}
            ips = self_node.get("TailscaleIPs") or []
            peers = (raw.get("Peer") or {}).values()
            data = {
                "online": bool(self_node.get("Online")) and raw.get("BackendState") == "Running",
                "state": str(raw.get("BackendState") or ""),
                "ip": str(ips[0]) if ips else "",
                "dns": str(self_node.get("DNSName") or "").rstrip("."),
                "peers_online": sum(1 for p in peers if p.get("Online")),
                "peers_total": len(raw.get("Peer") or {}),
            }
    except Exception:
        pass
    with TS_CACHE_LOCK:
        TS_CACHE["ts"] = now
        TS_CACHE["data"] = data
    return dict(data)

# RGB palette matching AI_OS Cockpit dark theme
BG = (8, 12, 20)
BAR = (13, 18, 28)
CARD = (20, 30, 48)
CARD_HI = (29, 44, 71)
CARD_ALT = (16, 24, 39)
BORDER = (38, 56, 88)
BORDER_HI = (56, 189, 248)
TEXT = (234, 240, 251)
DIM = (154, 169, 196)
MUTED = (101, 117, 148)
ACCENT = (56, 189, 248)
ACCENT2 = (129, 140, 248)
GREEN = (52, 211, 153)
AMBER = (251, 191, 36)
RED = (248, 113, 113)
TRACK = (30, 42, 66)


def rgb565(r: int, g: int, b: int) -> int:
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)


C_BG = rgb565(*BG)
C_BAR = rgb565(*BAR)
C_CARD = rgb565(*CARD)
C_CARD_HI = rgb565(*CARD_HI)
C_BORDER = rgb565(*BORDER)
C_TEXT = rgb565(*TEXT)
C_DIM = rgb565(*DIM)
C_MUTED = rgb565(*MUTED)
C_ACCENT = rgb565(*ACCENT)
C_ACCENT2 = rgb565(*ACCENT2)
C_GREEN = rgb565(*GREEN)
C_AMBER = rgb565(*AMBER)
C_RED = rgb565(*RED)
C_TRACK = rgb565(*TRACK)

_FALLBACK_SERVICES = [
    ("aios-cockpit.service", "Cockpit :8100", True),
    ("aios-router.service", "Router :8099", True),
    ("aios-llama.service", "Llama :8080", True),
    ("aios-mcp.service", "MCP :8109", True),
    ("aios-bridge.service", "Bridge :8105", True),
    ("aios-stash.service", "Stash :9999", True),
    ("aios-watchdog.service", "Watchdog", True),
]


def _load_monitored_services() -> list[tuple[str, str, bool]]:
    """Service list for the HMI Services page comes from the shared services.json registry."""
    try:
        import aios_services

        svcs = aios_services.service_list()
        flagged = [x for x in svcs if x.get("hmi")] or svcs[:10]  # the Services page fits 10 tiles
        items = [(x["unit"], x["label"], bool(x["manageable"])) for x in flagged][:10]
        return items or _FALLBACK_SERVICES
    except Exception:
        return _FALLBACK_SERVICES


MONITORED_SERVICES = _load_monitored_services()

TABS = [
    ("pulse", "PULSE", 118, 9, 72, 36),
    ("services", "SVC", 194, 9, 60, 36),
    ("persona", "PERSONA", 258, 9, 88, 36),
    ("memory", "MEMORY", 350, 9, 82, 36),
    ("eye", "EYE", 436, 9, 58, 36),
    ("midi", "MIDI", 498, 9, 62, 36),
    ("rescue", "RESCUE", 564, 9, 76, 36),
]

# ==================== FONTS ====================


def _load_font(paths: list[str], size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for p in paths:
        if os.path.isfile(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    return ImageFont.load_default()


SANS_BOLD = ["/usr/share/fonts/noto/NotoSans-Bold.ttf", "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf"]
SANS_REG = ["/usr/share/fonts/noto/NotoSans-Regular.ttf", "/usr/share/fonts/TTF/DejaVuSans.ttf"]
MONO_REG = ["/usr/share/fonts/TTF/DejaVuSansMono.ttf", "/usr/share/fonts/TTF/DejaVuSans.ttf"]
MONO_BOLD = ["/usr/share/fonts/TTF/DejaVuSansMono-Bold.ttf", "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf"]

F_TITLE = _load_font(SANS_BOLD, 18)
F_TAB = _load_font(SANS_BOLD, 14)
F_H2 = _load_font(SANS_BOLD, 15)
F_BIG = _load_font(MONO_BOLD, 24)
F_BODY = _load_font(SANS_REG, 13)
F_BODY_B = _load_font(SANS_BOLD, 13)
F_MONO = _load_font(MONO_REG, 12)
F_MONO_B = _load_font(MONO_BOLD, 12)
F_SMALL = _load_font(SANS_REG, 11)


# ==================== WIRE PROTOCOL BUILDER ====================


class DrawBatch:
    def __init__(self) -> None:
        self.buf = bytearray()
        self.count = 0

    def fill_screen(self, color: int) -> None:
        self.buf += struct.pack(">BH", 1, color & 0xFFFF)
        self.count += 1

    def line(self, x0: int, y0: int, x1: int, y1: int, color: int) -> None:
        self.buf += struct.pack(">BHHHHH", 3, x0, y0, x1, y1, color & 0xFFFF)
        self.count += 1

    def rect(self, x: int, y: int, w: int, h: int, color: int) -> None:
        self.buf += struct.pack(">BHHHHH", 4, x, y, w, h, color & 0xFFFF)
        self.count += 1

    def text(self, x: int, y: int, s: str, color: int = C_TEXT, scale: int = 2) -> None:
        clean = s.encode("ascii", errors="replace")[:200]
        if not clean:
            return
        self.buf += struct.pack(">BHHBHB", 5, x, y, max(1, min(8, scale)), color & 0xFFFF, len(clean))
        self.buf += clean
        self.count += 1

    def arc(self, cx: int, cy: int, r_outer: int, r_inner: int, a0: int, a1: int, color: int) -> None:
        self.buf += struct.pack(">BHHHHHHH", 6, cx, cy, r_outer, r_inner, a0 % 360, a1 % 360, color & 0xFFFF)
        self.count += 1

    def jpeg(self, x: int, y: int, jpg_bytes: bytes) -> None:
        self.buf += struct.pack(">BHHI", 0x10, x, y, len(jpg_bytes))
        self.buf += jpg_bytes
        self.count += 1

    def backlight(self, level: int) -> None:
        self.buf += struct.pack(">BB", 0x11, max(12, min(255, int(level))))
        self.count += 1

    def ping(self) -> None:
        self.buf += b"\x13"
        self.count += 1

    def bytes(self) -> bytes:
        return bytes(self.buf)


# ==================== COCKPIT API CLIENT ====================


def _auth_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    hdrs = dict(extra or {})
    if SERVICE_TOKEN:
        hdrs["Authorization"] = f"Bearer {SERVICE_TOKEN}"
    return hdrs


def api_get(path: str, timeout: float = 4.0) -> dict[str, Any]:
    try:
        req = urllib.request.Request(f"{COCKPIT_BASE}{path}", headers=_auth_headers(), method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        return {"ok": False, "_error": str(exc)}


def api_get_bytes(path: str, timeout: float = 4.0) -> bytes | None:
    try:
        req = urllib.request.Request(f"{COCKPIT_BASE}{path}", headers=_auth_headers(), method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                return resp.read()
    except Exception:
        pass
    return None


def api_post(path: str, payload: dict[str, Any], timeout: float = 35.0) -> dict[str, Any]:
    try:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{COCKPIT_BASE}{path}",
            data=data,
            headers=_auth_headers({"Content-Type": "application/json"}),
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        return {"ok": False, "_error": str(exc)}


def get_service_states() -> list[tuple[str, str, bool, bool]]:
    units = [u for u, _, _ in MONITORED_SERVICES]
    states: list[str] = []
    try:
        proc = subprocess.run(
            ["systemctl", "is-active", *units],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        states = [ln.strip() for ln in (proc.stdout or "").splitlines()]
    except Exception:
        states = []
    out: list[tuple[str, str, bool, bool]] = []
    for idx, (unit, label, manageable) in enumerate(MONITORED_SERVICES):
        st = states[idx] if idx < len(states) else "unknown"
        out.append((unit, label, st == "active", manageable))
    return out


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def temp_rgb(c: float | None, warn: float = 68.0, crit: float = 82.0) -> tuple[int, int, int]:
    if c is None:
        return MUTED
    if c >= crit:
        return RED
    if c >= warn:
        return AMBER
    return GREEN


def c_to_f(c: float | None) -> float | None:
    if c is None:
        return None
    try:
        return float(c) * 9.0 / 5.0 + 32.0
    except (TypeError, ValueError):
        return None


def fmt_f(c: float | None, dec: int = 1) -> str:
    f = c_to_f(c)
    if f is None:
        return "--"
    return f"{int(round(f))}" if dec == 0 else f"{f:.{dec}f}"


# ==================== PILLOW UI HELPERS ====================


def draw_rrect(
    d: ImageDraw.ImageDraw,
    x: int,
    y: int,
    w: int,
    h: int,
    r: int = 10,
    fill: tuple[int, int, int] = CARD,
    outline: tuple[int, int, int] | None = BORDER,
    width: int = 1,
) -> None:
    d.rounded_rectangle([x, y, x + w - 1, y + h - 1], radius=r, fill=fill, outline=outline, width=width)


def draw_arc_gauge(
    d: ImageDraw.ImageDraw,
    cx: int,
    cy: int,
    radius: int,
    thickness: int,
    frac: float,
    color: tuple[int, int, int],
    val_text: str,
    title: str,
    sub: str,
) -> None:
    box = [cx - radius, cy - radius, cx + radius, cy + radius]
    d.arc(box, start=135, end=405, fill=TRACK, width=thickness)
    sweep = int(clamp(frac, 0.0, 1.0) * 270)
    if sweep >= 2:
        d.arc(box, start=135, end=135 + sweep, fill=color, width=thickness)
    d.text((cx, cy - 6), val_text, font=F_BIG, fill=TEXT, anchor="mm")
    d.text((cx, cy + 28), title, font=F_SMALL, fill=DIM, anchor="mm")
    if sub:
        d.text((cx, cy + 44), sub, font=F_SMALL, fill=MUTED, anchor="mm")


def draw_sparkline(
    d: ImageDraw.ImageDraw,
    x: int,
    y: int,
    w: int,
    h: int,
    series: list[tuple[list[float], tuple[int, int, int], str]],
    ymin: float,
    ymax: float,
    title: str,
) -> None:
    draw_rrect(d, x, y, w, h, r=8, fill=CARD_ALT, outline=BORDER)
    d.text((x + 10, y + 7), title, font=F_SMALL, fill=DIM)
    # Legend top-right
    lx = x + w - 10
    for vals, col, lbl in reversed(series):
        last_s = f"{lbl} {vals[-1]:.0f}" if vals else lbl
        tw = int(d.textlength(last_s, font=F_SMALL))
        lx -= tw
        d.text((lx, y + 7), last_s, font=F_SMALL, fill=col)
        lx -= 12

    gx0, gy0 = x + 8, y + 24
    gx1, gy1 = x + w - 8, y + h - 8
    gw, gh = max(10, gx1 - gx0), max(10, gy1 - gy0)
    # Grid lines
    for frac in (0.25, 0.5, 0.75):
        gy = int(gy1 - frac * gh)
        d.line([(gx0, gy), (gx1, gy)], fill=(25, 36, 56), width=1)

    span = max(1e-3, ymax - ymin)
    for vals, col, _ in series:
        if len(vals) < 2:
            continue
        pts = []
        n = len(vals)
        for i, v in enumerate(vals):
            px = gx0 + int((i / max(1, n - 1)) * gw)
            py = gy1 - int(clamp((v - ymin) / span, 0.0, 1.0) * gh)
            pts.append((px, py))
        d.line(pts, fill=col, width=2, joint="curve")


# ==================== HMI SESSION ====================


class PanelSession:
    def __init__(self, conn: socket.socket, addr: tuple[str, int], state_cb: Any) -> None:
        self.conn = conn
        self.addr = addr
        self.state_cb = state_cb

        self.proto_ver = 1
        self.caps = 0
        self.psram_mb = 0.0
        self.brightness = 240
        self.brightness_hold = False
        self.promoted = False
        self.rssi_dbm: int | None = None
        self.frames_sent = 0
        self.last_frame_kb = 0.0

        self.page = "pulse"
        self.memory_tab = "decisions"
        self.active_persona = "ginger"
        self.personas: list[dict[str, Any]] = []
        self.avatar_cache: dict[str, Image.Image | None] = {}

        self.selected_service: str | None = None
        self.confirm_action: tuple[str, str, float] | None = None  # (action, arg, expires_ts)
        self.ops_status = ""
        self.rescue_status = "Out-of-band rescue ready (zero Cockpit dependency)"
        self.rescue_lines: list[str] = ["Tap a rescue button below. Destructive actions require 2 taps."]
        self.rescue_triage_busy = False
        self.rescue_lock = threading.Lock()
        self.rescue_last_snap: tuple[str, str] = ("", "")

        self.chat_status = "Tap input bar to type, or tap a quick prompt."
        self.chat_reply_lines: list[str] = []
        self.chat_busy = False
        self.chat_lock = threading.Lock()
        self.eye_vision_text = "Tap SEE for live AI Vision + voice"
        self.eye_vision_busy = False

        # On-screen touch keyboard state (used by PERSONA chat & MEMORY search)
        self.kbd_open = False
        self.kbd_target = "chat"   # "chat" | "search"
        self.kbd_text = ""
        self.kbd_shift = False
        self.kbd_num = False
        self.search_query = ""
        self.search_results: list[dict[str, Any]] = []

        # Rolling telemetry history (last 48 samples)
        self.hist_cpu0: collections.deque[float] = collections.deque(maxlen=48)
        self.hist_cpu1: collections.deque[float] = collections.deque(maxlen=48)
        self.hist_gpu: collections.deque[float] = collections.deque(maxlen=48)
        self.hist_load: collections.deque[float] = collections.deque(maxlen=48)
        self.hist_pwr: collections.deque[float] = collections.deque(maxlen=48)

        # MIDI surface engine (virtual ALSA port + optional hardware mirror)
        self.midi = get_midi_engine()
        self.midi_held: set[int] = set()

        self.needs_redraw = True
        self.last_refresh = 0.0
        self.last_ping = 0.0
        self.last_touch_ts = 0.0
        self.is_touching = False
        self.touch_count = 0
        self.last_touch_xy: tuple[int, int] | None = None
        self.rx_buf = bytearray()
        self.send_lock = threading.Lock()
        self.frame_lock = threading.Lock()
        self.last_img: Image.Image | None = None
        self.last_jpg: bytes | None = None
        self.buttons: list[tuple[int, int, int, int, str, Any]] = []
        self.alive = True

    def send_batch(self, batch: DrawBatch) -> bool:
        if batch.count == 0:
            return True
        payload = batch.bytes()
        with self.send_lock:
            try:
                self.conn.sendall(payload)
                return True
            except OSError:
                self.alive = False
                return False

    def publish_state(self) -> None:
        self.state_cb(
            {
                "connected": self.alive,
                "panel_ip": self.addr[0],
                "panel_port": self.addr[1],
                "protocol_version": self.proto_ver,
                "caps": self.caps,
                "psram_mb": round(self.psram_mb, 1),
                "brightness": self.brightness,
                "rssi_dbm": self.rssi_dbm,
                "page": self.page,
                "active_persona": self.active_persona,
                "touch_count": self.touch_count,
                "last_touch_xy": list(self.last_touch_xy) if self.last_touch_xy else None,
                "frames_sent": self.frames_sent,
                "last_frame_kb": round(self.last_frame_kb, 1),
                "tailscale": get_tailscale_status(),
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }
        )

    def _get_persona_avatar(self, pid: str, size: int = 112) -> Image.Image | None:
        key = f"{pid}:{size}"
        if key in self.avatar_cache:
            return self.avatar_cache[key]
        raw = api_get_bytes(f"/api/personal/avatar/file?slot=persona&persona_id={pid}&thumb=1", timeout=3.0)
        if not raw:
            self.avatar_cache[key] = None
            return None
        try:
            im = Image.open(io.BytesIO(raw)).convert("RGB")
            im = ImageOps.fit(im, (size, size), method=Image.Resampling.LANCZOS)
            mask = Image.new("L", (size, size), 0)
            ImageDraw.Draw(mask).ellipse([0, 0, size - 1, size - 1], fill=255)
            out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            out.paste(im, (0, 0), mask)
            self.avatar_cache[key] = out
            return out
        except Exception:
            self.avatar_cache[key] = None
            return None

    # -------------------- V2 PILLOW RENDERER --------------------

    def _draw_v2_chrome(self, img: Image.Image, d: ImageDraw.ImageDraw) -> None:
        d.rectangle([0, 0, W - 1, 53], fill=BAR)
        d.line([(0, 53), (W - 1, 53)], fill=BORDER, width=1)

        # Logo pill
        draw_rrect(d, 12, 11, 32, 32, r=8, fill=ACCENT, outline=None)
        d.text((28, 27), "AI", font=F_TAB, fill=(7, 16, 29), anchor="mm")
        d.text((52, 14), "AI_OS", font=F_H2, fill=TEXT)
        d.text((52, 31), "COCKPIT", font=F_SMALL, fill=ACCENT)

        for tab_id, label, x, y, w, h in TABS:
            active = self.page == tab_id
            draw_rrect(
                d,
                x,
                y,
                w,
                h,
                r=8,
                fill=CARD_HI if active else CARD,
                outline=BORDER_HI if active else BORDER,
                width=1,
            )
            d.text((x + w // 2, y + h // 2), label, font=F_TAB, fill=ACCENT if active else DIM, anchor="mm")

        # PWM Brightness controls (-  pct  +)
        draw_rrect(d, 646, 11, 30, 32, r=7, fill=CARD, outline=BORDER)
        d.text((661, 27), "-", font=F_TITLE, fill=TEXT, anchor="mm")
        self.buttons.append((646, 11, 30, 32, "dim_down", None))

        pct = int(round((self.brightness / 255.0) * 100))
        d.text((696, 27), f"{pct}%", font=F_MONO_B, fill=DIM, anchor="mm")

        draw_rrect(d, 716, 11, 30, 32, r=7, fill=CARD, outline=BORDER)
        d.text((731, 27), "+", font=F_TITLE, fill=TEXT, anchor="mm")
        self.buttons.append((716, 11, 30, 32, "dim_up", None))

        # Clock + RSSI right
        d.text((790, 18), datetime.now().strftime("%H:%M"), font=F_MONO_B, fill=TEXT, anchor="rm")
        rssi_txt = f"{self.rssi_dbm}dBm" if self.rssi_dbm is not None else "v2"
        d.text((790, 35), rssi_txt, font=F_SMALL, fill=GREEN if (self.rssi_dbm or -60) > -75 else AMBER, anchor="rm")

    def _render_v2_pulse(self, img: Image.Image, d: ImageDraw.ImageDraw) -> None:
        pulse = api_get("/api/pulse")
        live = pulse.get("live") or {}
        pstat = api_get("/api/personal/status")
        if pstat.get("active_persona"):
            self.active_persona = str(pstat["active_persona"])

        cpu0 = live.get("cpu_pkg0_c")
        cpu1 = live.get("cpu_pkg1_c")
        gpu_c = live.get("gpu_c")
        load1 = float(live.get("load1") or 0.0)
        gpu_w = float(live.get("gpu_power_w") or 0.0)
        mem_used = float(live.get("mem_used_gb") or 0.0)
        mem_avail = float(live.get("mem_avail_gb") or 1.0)
        mem_tot = max(1.0, mem_used + mem_avail)
        mem_pct = (mem_used / mem_tot) * 100.0

        if cpu0 is not None:
            self.hist_cpu0.append(float(c_to_f(cpu0)))
        if cpu1 is not None:
            self.hist_cpu1.append(float(c_to_f(cpu1)))
        if gpu_c is not None:
            self.hist_gpu.append(float(c_to_f(gpu_c)))
        self.hist_load.append(load1)
        self.hist_pwr.append(gpu_w)

        # Top row: 4 gauge cards
        gauges = [
            ("CPU PKG 0", f"{fmt_f(cpu0, 0)}F" if cpu0 is not None else "--", (float(cpu0) / 100.0) if cpu0 is not None else 0.0, temp_rgb(cpu0), f"Load {load1:.2f}"),
            ("CPU PKG 1", f"{fmt_f(cpu1, 0)}F" if cpu1 is not None else "--", (float(cpu1) / 100.0) if cpu1 is not None else 0.0, temp_rgb(cpu1), f"5m {float(live.get('load5') or 0):.2f}"),
            ("GPU TEMP", f"{fmt_f(gpu_c, 0)}F" if gpu_c is not None else "--", (float(gpu_c) / 100.0) if gpu_c is not None else 0.0, temp_rgb(gpu_c, 72.0, 86.0), f"{int(live.get('gpu_util_pct') or 0)}% · {gpu_w:.0f}W"),
            ("RAM USED", f"{int(mem_pct)}%", mem_pct / 100.0, ACCENT if mem_pct < 80 else AMBER, f"{mem_used:.0f}/{mem_tot:.0f} GB"),
        ]
        for i, (title, val, frac, col, sub) in enumerate(gauges):
            gx = 14 + i * 195
            draw_rrect(d, gx, 64, 187, 150, r=12, fill=CARD, outline=BORDER)
            draw_arc_gauge(d, gx + 93, 126, 46, 9, frac, col, val, title, sub)

        # Middle-left: Thermal sparkline
        draw_sparkline(
            d,
            14,
            224,
            380,
            106,
            [
                (list(self.hist_cpu0), ACCENT, "C0"),
                (list(self.hist_cpu1), ACCENT2, "C1"),
                (list(self.hist_gpu), AMBER, "GPU"),
            ],
            77.0,
            203.0,
            "THERMALS (F)",
        )

        # Bottom-left: Load & GPU Power sparkline
        draw_sparkline(
            d,
            14,
            338,
            380,
            90,
            [
                (list(self.hist_pwr), GREEN, "W"),
                ([v * 3.0 for v in self.hist_load], RED, "LDx3"),
            ],
            0.0,
            max(60.0, max(self.hist_pwr, default=40.0) * 1.25),
            "GPU POWER & LOAD",
        )

        # Right panel: Storage, NVMe, SchedExt, Systemd
        draw_rrect(d, 404, 224, 382, 204, r=12, fill=CARD, outline=BORDER)
        d.text((420, 236), "WORKSTATION & STORAGE", font=F_H2, fill=ACCENT)

        disks = [
            ("Root /", float(live.get("root_use_pct") or 0.0)),
            ("NVMe Fast", float(live.get("nvme_fast_use_pct") or 0.0)),
            ("SAS3008", float(live.get("sas3008_use_pct") or 0.0)),
        ]
        for idx, (name, pct) in enumerate(disks):
            ry = 264 + idx * 28
            d.text((420, ry), f"{name}", font=F_BODY, fill=TEXT)
            d.text((525, ry), f"{pct:4.1f}%", font=F_MONO_B, fill=DIM, anchor="ra")
            draw_rrect(d, 536, ry + 3, 234, 11, r=5, fill=TRACK, outline=None)
            fw = max(6, int(clamp(pct, 0.0, 100.0) * 2.34))
            draw_rrect(d, 536, ry + 3, fw, 11, r=5, fill=GREEN if pct < 75 else (AMBER if pct < 90 else RED), outline=None)

        nv_os = live.get("nvme_os_c")
        nv_fast = live.get("nvme_fast_c")
        d.text((420, 352), f"NVMe: OS {fmt_f(nv_os, 1)}F · Fast {fmt_f(nv_fast, 1)}F" if (nv_os and nv_fast) else "NVMe: --", font=F_MONO, fill=DIM)
        d.text((420, 370), f"VRAM: {int(live.get('gpu_vram_used_mb') or 0)} MB · Swap: {int(live.get('swap_used_mb') or 0)} MB", font=F_MONO, fill=DIM)
        sched = str(live.get("sched_ext_ops") or "default")[:36]
        d.text((420, 388), f"Sched: {sched}", font=F_MONO, fill=MUTED)

        failed = int(live.get("failed_sys_units") or 0) + int(live.get("failed_usr_units") or 0)
        pill_col = GREEN if failed == 0 else RED
        draw_rrect(d, 420, 405, 178, 18, r=5, fill=(18, 48, 38) if failed == 0 else (62, 22, 28), outline=pill_col)
        d.text((509, 414), "SYSTEMD: ALL HEALTHY" if failed == 0 else f"SYSTEMD: {failed} FAILED", font=F_SMALL, fill=pill_col, anchor="mm")
        d.text((770, 414), f"Persona: {self.active_persona.upper()}", font=F_SMALL, fill=ACCENT2, anchor="rm")

        # Footer
        ts = get_tailscale_status()
        ts_badge = f"TS {ts['ip']}" if ts.get("online") and ts.get("ip") else "TS OFF"
        d.rectangle([0, 438, W - 1, H - 1], fill=BAR)
        d.line([(0, 438), (W - 1, 438)], fill=BORDER, width=1)
        d.text(
            (16, 459),
            f"Panel {self.addr[0]}  ·  {ts_badge}  ·  HMI v{self.proto_ver}  ·  Samples {pulse.get('sample_count', 0)}",
            font=F_SMALL,
            fill=GREEN if ts.get("online") else DIM,
            anchor="lm",
        )
        draw_rrect(d, 676, 444, 110, 30, r=7, fill=CARD_HI, outline=BORDER_HI)
        d.text((731, 459), "REFRESH", font=F_TAB, fill=ACCENT, anchor="mm")
        self.buttons.append((676, 444, 110, 30, "refresh", None))

    def _render_v2_services(self, img: Image.Image, d: ImageDraw.ImageDraw) -> None:
        svcs = get_service_states()
        active_n = sum(1 for _, _, ok, _ in svcs if ok)
        d.text((18, 64), f"AI_OS SERVICE MESH  ({active_n}/{len(svcs)} ACTIVE)", font=F_H2, fill=ACCENT)
        d.text((782, 65), "Tap a service to select for restart", font=F_SMALL, fill=MUTED, anchor="ra")

        for idx, (unit, label, ok, _mgr) in enumerate(svcs):
            col = idx % 2
            row = idx // 2
            x = 16 + col * 388
            y = 92 + row * 66
            sel = self.selected_service == unit
            draw_rrect(d, x, y, 378, 56, r=10, fill=CARD_HI if sel else CARD, outline=BORDER_HI if sel else BORDER, width=2 if sel else 1)
            # Left status bar
            draw_rrect(d, x + 2, y + 8, 5, 40, r=2, fill=GREEN if ok else RED, outline=None)
            d.text((x + 18, y + 12), label, font=F_H2, fill=TEXT)
            d.text((x + 18, y + 33), unit, font=F_MONO, fill=MUTED)
            # Status pill
            pill_bg = (16, 48, 38) if ok else (62, 22, 28)
            pill_fg = GREEN if ok else RED
            draw_rrect(d, x + 292, y + 16, 74, 24, r=6, fill=pill_bg, outline=pill_fg)
            d.text((x + 329, y + 28), "ACTIVE" if ok else "DOWN", font=F_SMALL, fill=pill_fg, anchor="mm")
            self.buttons.append((x, y, 378, 56, "select_service", unit))

        # Action footer
        d.rectangle([0, 428, W - 1, H - 1], fill=BAR)
        d.line([(0, 428), (W - 1, 428)], fill=BORDER, width=1)

        now = time.monotonic()
        if self.confirm_action and now > self.confirm_action[2]:
            self.confirm_action = None

        if self.selected_service:
            is_confirm = bool(self.confirm_action and self.confirm_action[0] == "restart_svc" and self.confirm_action[1] == self.selected_service)
            draw_rrect(d, 16, 436, 224, 36, r=8, fill=(72, 34, 24) if is_confirm else CARD_HI, outline=AMBER if is_confirm else BORDER_HI)
            lbl = f"CONFIRM RESTART?" if is_confirm else f"RESTART {self.selected_service.replace('.service','')[:14]}"
            d.text((128, 454), lbl, font=F_TAB, fill=AMBER if is_confirm else ACCENT, anchor="mm")
            self.buttons.append((16, 436, 224, 36, "restart_svc", self.selected_service))

        is_snap_c = bool(self.confirm_action and self.confirm_action[0] == "snapshot")
        draw_rrect(d, 250, 436, 154, 36, r=8, fill=(72, 34, 24) if is_snap_c else CARD, outline=AMBER if is_snap_c else BORDER)
        d.text((327, 454), "CONFIRM SNAP?" if is_snap_c else "SNAPPER SNAP", font=F_TAB, fill=AMBER if is_snap_c else TEXT, anchor="mm")
        self.buttons.append((250, 436, 154, 36, "snapshot", None))

        if self.ops_status:
            d.text((418, 454), self.ops_status[:36], font=F_SMALL, fill=GREEN, anchor="lm")

        draw_rrect(d, 676, 436, 110, 36, r=8, fill=CARD_HI, outline=BORDER_HI)
        d.text((731, 454), "REFRESH", font=F_TAB, fill=ACCENT, anchor="mm")
        self.buttons.append((676, 436, 110, 36, "refresh", None))

    def _render_v2_persona(self, img: Image.Image, d: ImageDraw.ImageDraw) -> None:
        pdata = api_get("/api/personal/personas")
        if pdata.get("active"):
            self.active_persona = str(pdata["active"])
        if isinstance(pdata.get("personas"), list):
            self.personas = pdata["personas"]

        # Left column: Live Companion Avatar card
        draw_rrect(d, 16, 66, 174, 358, r=12, fill=CARD, outline=BORDER)
        av = self._get_persona_avatar(self.active_persona, size=128)
        cx, cy = 103, 146
        d.ellipse([cx - 68, cy - 68, cx + 68, cy + 68], outline=ACCENT, width=3)
        if av is not None:
            img.paste(av, (cx - 64, cy - 64), av)
        else:
            d.ellipse([cx - 64, cy - 64, cx + 64, cy + 64], fill=CARD_HI)
            d.text((cx, cy), self.active_persona[:2].upper(), font=F_BIG, fill=ACCENT, anchor="mm")

        d.text((cx, 232), self.active_persona.upper(), font=F_TITLE, fill=TEXT, anchor="mm")
        d.text((cx, 254), "ACTIVE PERSONA", font=F_SMALL, fill=GREEN, anchor="mm")

        # Persona switch buttons stacked in left card
        for i, p in enumerate(self.personas[:3]):
            pid = str(p.get("id") or "")
            lbl = str(p.get("label") or pid)[:16]
            py = 276 + i * 44
            is_act = pid == self.active_persona
            draw_rrect(d, 28, py, 150, 36, r=8, fill=CARD_HI if is_act else CARD_ALT, outline=GREEN if is_act else BORDER)
            d.text((103, py + 18), lbl, font=F_BODY_B, fill=GREEN if is_act else DIM, anchor="mm")
            self.buttons.append((28, py, 150, 36, "set_persona", pid))

        # Right column top: Quick prompts
        prompts = [
            ("PULSE BRIEF", "Give a crisp 2-sentence status briefing on this Dell Precision 7910 AI_OS workstation."),
            ("CHECK ALERTS", "Are there any urgent system alerts or tasks right now? Answer in 2 short sentences."),
            ("SAY HELLO", "Give a brief 1-sentence hello to the CrowPanel 7.0 touchscreen operator."),
        ]
        for i, (blbl, ptxt) in enumerate(prompts):
            bx = 204 + i * 196
            draw_rrect(d, bx, 66, 186, 46, r=10, fill=CARD_HI if not self.chat_busy else CARD, outline=BORDER_HI if not self.chat_busy else BORDER)
            d.text((bx + 93, 89), blbl, font=F_TAB, fill=ACCENT if not self.chat_busy else MUTED, anchor="mm")
            self.buttons.append((bx, 66, 186, 46, "quick_chat", (blbl, ptxt)))

        # Right column main: Chat output card
        draw_rrect(d, 204, 120, 580, 246, r=12, fill=CARD, outline=BORDER)
        with self.chat_lock:
            status_line = self.chat_status
            lines = list(self.chat_reply_lines)
        d.text((220, 132), status_line[:74], font=F_BODY_B, fill=AMBER if self.chat_busy else GREEN)
        d.line([(220, 154), (768, 154)], fill=BORDER, width=1)
        for idx, ln in enumerate(lines[:9]):
            d.text((220, 164 + idx * 21), ln[:76], font=F_BODY, fill=TEXT)

        # Right column bottom: Touch input bar (opens QWERTY keyboard)
        draw_rrect(d, 204, 376, 468, 48, r=10, fill=CARD_ALT, outline=BORDER_HI, width=2)
        preview = self.kbd_text if (self.kbd_target == "chat" and self.kbd_text) else f"Tap to type a message to {self.active_persona}..."
        d.text((220, 400), preview[-52:], font=F_BODY, fill=TEXT if (self.kbd_target == "chat" and self.kbd_text) else MUTED, anchor="lm")
        self.buttons.append((204, 376, 468, 48, "open_kbd", "chat"))

        draw_rrect(d, 680, 376, 104, 48, r=10, fill=CARD_HI, outline=BORDER_HI)
        d.text((732, 400), "TYPE", font=F_TAB, fill=ACCENT, anchor="mm")
        self.buttons.append((680, 376, 104, 48, "open_kbd", "chat"))

        # Footer
        d.rectangle([0, 438, W - 1, H - 1], fill=BAR)
        d.line([(0, 438), (W - 1, 438)], fill=BORDER, width=1)
        d.text((16, 459), "Connected to AI_OS Companion Studio :8100 (/api/personal/avatar + /api/chat)", font=F_SMALL, fill=DIM, anchor="lm")

    def _render_v2_memory(self, img: Image.Image, d: ImageDraw.ImageDraw) -> None:
        mem = api_get("/api/memory")
        subtabs = [
            ("decisions", "DECISIONS", 16),
            ("lessons", "LESSONS", 160),
            ("journal", "JOURNAL", 304),
            ("search", "SEARCH", 448),
        ]
        for sid, label, sx in subtabs:
            act = self.memory_tab == sid
            draw_rrect(d, sx, 64, 134, 34, r=8, fill=CARD_HI if act else CARD, outline=BORDER_HI if act else BORDER)
            d.text((sx + 67, 81), label, font=F_TAB, fill=ACCENT if act else DIM, anchor="mm")
            self.buttons.append((sx, 64, 134, 34, "mem_tab", sid))

        # Search input pill on right of subtabs
        draw_rrect(d, 594, 64, 190, 34, r=8, fill=CARD_ALT, outline=BORDER_HI)
        q_lbl = f"Q: {self.search_query[:16]}" if self.search_query else "Tap to search FTS..."
        d.text((606, 81), q_lbl, font=F_SMALL, fill=TEXT if self.search_query else MUTED, anchor="lm")
        self.buttons.append((594, 64, 190, 34, "open_kbd", "search"))

        draw_rrect(d, 16, 108, 768, 320, r=12, fill=CARD, outline=BORDER)
        if self.memory_tab == "search":
            rows = self.search_results
        else:
            rows = mem.get(self.memory_tab) or []
        y = 120
        if not rows:
            empty_msg = "Tap 'Tap to search FTS...' to query AI_OS knowledge." if self.memory_tab == "search" else f"No {self.memory_tab} entries returned from /api/memory."
            d.text((34, y), empty_msg, font=F_H2, fill=MUTED)
        else:
            for item in rows[:7]:
                if self.memory_tab == "search":
                    head = f"[{item.get('entity_type', '')}] {item.get('entity_id', '')}"
                    body = str(item.get("title") or "")
                elif self.memory_tab == "decisions":
                    head = str(item.get("topic") or "decision")
                    body = str(item.get("decision") or "")
                elif self.memory_tab == "lessons":
                    head = f"[{item.get('domain', '')}] {item.get('title', '')}"
                    body = str(item.get("detail") or "")
                else:
                    head = f"{str(item.get('ts') or '')[:16]} · {item.get('state', '')}"
                    body = str(item.get("summary") or "")
                d.text((30, y), head[:84], font=F_BODY_B, fill=ACCENT)
                d.text((30, y + 17), body.replace("\n", " ")[:96], font=F_BODY, fill=TEXT)
                d.line([(30, y + 38), (768, y + 38)], fill=(28, 40, 62), width=1)
                y += 43

        d.rectangle([0, 438, W - 1, H - 1], fill=BAR)
        d.line([(0, 438), (W - 1, 438)], fill=BORDER, width=1)
        d.text((16, 459), f"AI_OS Durable Memory  ·  {self.memory_tab.title()} ({len(rows)} items)", font=F_SMALL, fill=DIM, anchor="lm")
        draw_rrect(d, 676, 444, 110, 30, r=7, fill=CARD_HI, outline=BORDER_HI)
        d.text((731, 459), "REFRESH", font=F_TAB, fill=ACCENT, anchor="mm")
        self.buttons.append((676, 444, 110, 30, "refresh", None))

    def _draw_kbd_input_bar(self, d: ImageDraw.ImageDraw) -> None:
        # Input bar box at (16, 156, 768, 48) — also used for ultra-fast partial JPEG tile updates
        draw_rrect(d, 16, 156, 768, 48, r=10, fill=CARD_ALT, outline=BORDER_HI, width=2)
        tag = f"TO {self.active_persona.upper()}:" if self.kbd_target == "chat" else "FTS SEARCH:"
        d.text((30, 180), tag, font=F_MONO_B, fill=ACCENT, anchor="lm")
        tw = int(d.textlength(tag, font=F_MONO_B))
        shown = (self.kbd_text + "_")[-62:]
        d.text((30 + tw + 12, 180), shown, font=F_H2, fill=TEXT, anchor="lm")

    def _send_kbd_input_tile(self) -> None:
        """Push only the 768x48 input bar (~4 KB JPEG) for instant keystroke feedback."""
        if not (self.proto_ver >= 2 and (self.caps & 0x01)):
            self.needs_redraw = True
            return
        tile = Image.new("RGB", (768, 48), BG)
        td = ImageDraw.Draw(tile)
        draw_rrect(td, 0, 0, 768, 48, r=10, fill=CARD_ALT, outline=BORDER_HI, width=2)
        tag = f"TO {self.active_persona.upper()}:" if self.kbd_target == "chat" else "FTS SEARCH:"
        td.text((14, 24), tag, font=F_MONO_B, fill=ACCENT, anchor="lm")
        tw = int(td.textlength(tag, font=F_MONO_B))
        shown = (self.kbd_text + "_")[-62:]
        td.text((14 + tw + 12, 24), shown, font=F_H2, fill=TEXT, anchor="lm")
        buf = io.BytesIO()
        tile.save(buf, format="JPEG", quality=86, optimize=False, subsampling=0)
        jpg = buf.getvalue()
        b = DrawBatch()
        b.jpeg(16, 156, jpg)
        if self.send_batch(b):
            self.frames_sent += 1
            self.last_frame_kb = len(jpg) / 1024.0
        with self.frame_lock:
            if self.last_img is not None:
                self.last_img.paste(tile, (16, 156))
                fbuf = io.BytesIO()
                self.last_img.save(fbuf, format="JPEG", quality=82, optimize=False)
                self.last_jpg = fbuf.getvalue()

    def _render_v2_keyboard(self, img: Image.Image, d: ImageDraw.ImageDraw) -> None:
        # Top context card (y=62..148): mini avatar + latest AI reply or search hint
        draw_rrect(d, 16, 62, 768, 86, r=10, fill=CARD, outline=BORDER)
        if self.kbd_target == "chat":
            av = self._get_persona_avatar(self.active_persona, size=64)
            if av is not None:
                img.paste(av, (28, 73), av)
                d.ellipse([26, 71, 94, 139], outline=ACCENT, width=2)
            with self.chat_lock:
                st = self.chat_status
                lines = list(self.chat_reply_lines)
            d.text((108, 72), st[:76], font=F_BODY_B, fill=GREEN if not self.chat_busy else AMBER)
            for idx, ln in enumerate(lines[:3]):
                d.text((108, 92 + idx * 17), ln[:82], font=F_SMALL, fill=DIM)
        else:
            d.text((30, 76), "AI_OS KNOWLEDGE FTS5 SEARCH", font=F_H2, fill=ACCENT)
            d.text((30, 102), "Type any keyword (e.g. crowpanel, btrfs, nvidia, router, ollama) and tap SEARCH.", font=F_BODY, fill=DIM)

        # Input bar (16, 156, 768, 48)
        self._draw_kbd_input_bar(d)

        # Keyboard panel background (y=210..479)
        d.rectangle([0, 210, W - 1, H - 1], fill=BAR)
        d.line([(0, 210), (W - 1, 210)], fill=BORDER, width=1)

        if self.kbd_num:
            row0 = list("1234567890")
            row1 = ["@", "#", "$", "%", "&", "*", "(", ")", "-", "BKSP"]
            row2 = ["!", "?", "/", ":", ";", "_", "+", "=", ",", "."]
        else:
            up = self.kbd_shift
            row0 = [c.upper() if up else c for c in "qwertyuiop"]
            row1 = [c.upper() if up else c for c in "asdfghjkl"] + ["BKSP"]
            row2 = ["SHIFT"] + [c.upper() if up else c for c in "zxcvbnm"] + [",", "."]

        for r_idx, row in enumerate((row0, row1, row2)):
            ry = 218 + r_idx * 62
            for c_idx, key in enumerate(row):
                kx = 13 + c_idx * 78
                kw, kh = 72, 56
                if key == "BKSP":
                    draw_rrect(d, kx, ry, kw, kh, r=8, fill=(58, 28, 34), outline=RED)
                    d.text((kx + kw // 2, ry + kh // 2), "DEL", font=F_TAB, fill=RED, anchor="mm")
                    self.buttons.append((kx, ry, kw, kh, "kbd_bksp", None))
                elif key == "SHIFT":
                    draw_rrect(d, kx, ry, kw, kh, r=8, fill=CARD_HI if self.kbd_shift else CARD, outline=BORDER_HI if self.kbd_shift else BORDER)
                    d.text((kx + kw // 2, ry + kh // 2), "SHFT", font=F_TAB, fill=ACCENT if self.kbd_shift else DIM, anchor="mm")
                    self.buttons.append((kx, ry, kw, kh, "kbd_shift", None))
                else:
                    draw_rrect(d, kx, ry, kw, kh, r=8, fill=CARD, outline=BORDER)
                    d.text((kx + kw // 2, ry + kh // 2), key, font=F_TITLE, fill=TEXT, anchor="mm")
                    self.buttons.append((kx, ry, kw, kh, "kbd_char", key))

        # Row 3: 123/ABC | HIDE | SPACE | CLR | SEND/SEARCH
        ry = 406
        kh = 62
        mode_lbl = "ABC" if self.kbd_num else "123"
        draw_rrect(d, 13, ry, 104, kh, r=8, fill=CARD_HI if self.kbd_num else CARD, outline=BORDER_HI if self.kbd_num else BORDER)
        d.text((65, ry + kh // 2), mode_lbl, font=F_TAB, fill=ACCENT if self.kbd_num else TEXT, anchor="mm")
        self.buttons.append((13, ry, 104, kh, "kbd_num", None))

        draw_rrect(d, 125, ry, 96, kh, r=8, fill=CARD, outline=BORDER)
        d.text((173, ry + kh // 2), "HIDE", font=F_TAB, fill=DIM, anchor="mm")
        self.buttons.append((125, ry, 96, kh, "kbd_hide", None))

        draw_rrect(d, 229, ry, 292, kh, r=8, fill=CARD, outline=BORDER)
        d.text((375, ry + kh // 2), "SPACE", font=F_TAB, fill=TEXT, anchor="mm")
        self.buttons.append((229, ry, 292, kh, "kbd_char", " "))

        draw_rrect(d, 529, ry, 96, kh, r=8, fill=CARD, outline=BORDER)
        d.text((577, ry + kh // 2), "CLR", font=F_TAB, fill=AMBER, anchor="mm")
        self.buttons.append((529, ry, 96, kh, "kbd_clear", None))

        go_lbl = "SEND" if self.kbd_target == "chat" else "SEARCH"
        draw_rrect(d, 633, ry, 154, kh, r=8, fill=(18, 66, 54), outline=GREEN, width=2)
        d.text((710, ry + kh // 2), go_lbl, font=F_TITLE, fill=GREEN, anchor="mm")
        self.buttons.append((633, ry, 154, kh, "kbd_submit", None))

    def _render_v2_eye(self, img: Image.Image, d: ImageDraw.ImageDraw) -> None:
        st = api_get("/api/eye/status", timeout=2.5)
        raw_jpg = api_get_bytes("/api/eye/snap.jpg", timeout=2.5)
        ok = bool(st.get("ok"))

        # Left column: Live Note 4 Camera Eye preview (280x364)
        draw_rrect(d, 16, 62, 286, 366, r=12, fill=CARD, outline=BORDER_HI if ok else BORDER)
        if raw_jpg:
            try:
                cam_im = Image.open(io.BytesIO(raw_jpg)).convert("RGB")
                cam_im = ImageOps.fit(cam_im, (270, 350), method=Image.Resampling.BILINEAR)
                img.paste(cam_im, (24, 70))
            except Exception:
                d.text((159, 240), "JPEG DECODE ERR", font=F_TAB, fill=RED, anchor="mm")
        else:
            d.text((159, 240), "EYE OFFLINE", font=F_H2, fill=MUTED, anchor="mm")

        # Right column: Live Note 4 Mobile Sensors + AI Vision
        draw_rrect(d, 314, 62, 470, 294, r=12, fill=CARD, outline=BORDER)
        d.text((330, 74), f"NOTE 4 EYE & SENSORS ({'ONLINE' if ok else 'OFFLINE'})", font=F_H2, fill=GREEN if ok else RED)
        s = st.get("sensors") or {}
        b = st.get("battery") or {}
        c = st.get("camera") or {}
        n = st.get("network") or {}
        rows = [
            f"Camera  : CAM {c.get('active_id', '-')} ({c.get('facing', '-')}) · Frames {c.get('frames', 0)} · Torch {'ON' if c.get('torch') else 'OFF'}",
            f"Light   : {s.get('light_lux', '--')} lux   Proximity: {s.get('proximity_cm', '--')} cm   UV: {s.get('uv_index', '--')}",
            f"Baro    : {s.get('pressure_hpa', '--')} hPa   Alt: {s.get('altitude_m', '--')} m   Compass: {s.get('compass_deg', '--')} deg",
            f"Accel   : {s.get('accel', '--')}   Steps: {s.get('steps', '--')}",
            f"Power   : {b.get('level_pct', '--')}%  {b.get('voltage_mv', '--')} mV  {fmt_f(b.get('temp_c'), 1)}F ({b.get('plugged', '--')})",
            f"Wi-Fi   : {n.get('wifi_ip', '--')} · {n.get('rssi_dbm', '--')} dBm · {n.get('link_mbps', '--')} Mbps · IR {'YES' if st.get('has_ir') else 'NO'}",
        ]
        for idx, line in enumerate(rows):
            d.text((330, 102 + idx * 25), line[:62], font=F_MONO, fill=TEXT if idx < 4 else DIM)

        # Live AI Vision readout panel inside right card
        draw_rrect(d, 326, 258, 446, 86, r=8, fill=BAR, outline=GREEN if self.eye_vision_busy else BORDER)
        v_hdr = "AI VISION · ANALYZING..." if self.eye_vision_busy else "AI VISION"
        d.text((336, 266), v_hdr, font=F_SMALL, fill=GREEN if self.eye_vision_busy else ACCENT)
        vlines = textwrap.wrap(self.eye_vision_text, width=56)[:3]
        for i, vl in enumerate(vlines):
            d.text((336, 284 + i * 18), vl, font=F_BODY, fill=TEXT)

        # Control buttons under sensor card
        eye_btns = [
            ("SEE (AI)", "eye_see", None),
            ("REAR CAM", "eye_cam", 0),
            ("FRONT CAM", "eye_cam", 1),
            ("TORCH", "eye_torch", not bool(c.get("torch"))),
        ]
        for i, (lbl, act, arg) in enumerate(eye_btns):
            bx = 314 + i * 120
            is_see = act == "eye_see"
            draw_rrect(d, bx, 368, 112, 56, r=10, fill=(18, 66, 54) if is_see else CARD_HI, outline=GREEN if is_see else BORDER_HI, width=2 if is_see else 1)
            d.text((bx + 56, 396), lbl, font=F_TAB, fill=GREEN if is_see else ACCENT, anchor="mm")
            self.buttons.append((bx, 368, 112, 56, act, arg))

        d.rectangle([0, 438, W - 1, H - 1], fill=BAR)
        d.line([(0, 438), (W - 1, 438)], fill=BORDER, width=1)
        d.text((16, 459), "Galaxy Note 4 Eye OS (:8120)  ·  OTA ADB :5555  ·  Tailscale /eye", font=F_SMALL, fill=DIM, anchor="lm")
        draw_rrect(d, 676, 444, 110, 30, r=7, fill=CARD_HI, outline=BORDER_HI)
        d.text((731, 459), "REFRESH", font=F_TAB, fill=ACCENT, anchor="mm")
        self.buttons.append((676, 444, 110, 30, "refresh", None))

    def render_v2(self) -> None:
        self.buttons = []
        img = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(img)
        self._draw_v2_chrome(img, d)

        if self.kbd_open:
            self._render_v2_keyboard(img, d)
        elif self.page == "pulse":
            self._render_v2_pulse(img, d)
        elif self.page == "services":
            self._render_v2_services(img, d)
        elif self.page == "persona":
            self._render_v2_persona(img, d)
        elif self.page == "memory":
            self._render_v2_memory(img, d)
        elif self.page == "eye":
            self._render_v2_eye(img, d)
        elif self.page == "midi":
            self._render_v2_midi(img, d)
        elif self.page == "rescue":
            self._render_v2_rescue(img, d)

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=86, optimize=False, subsampling=0)
        jpg = buf.getvalue()

        with self.frame_lock:
            self.last_img = img
            self.last_jpg = jpg
        try:
            FRAME_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp_f = FRAME_FILE.with_suffix(".tmp")
            tmp_f.write_bytes(jpg)
            tmp_f.replace(FRAME_FILE)
        except Exception:
            pass

        b = DrawBatch()
        b.jpeg(0, 0, jpg)
        if self.send_batch(b):
            self.frames_sent += 1
            self.last_frame_kb = len(jpg) / 1024.0

    # -------------------- V1 FALLBACK RENDERER --------------------

    def render_v1(self) -> None:
        pulse = api_get("/api/pulse")
        live = pulse.get("live") or {}
        b = DrawBatch()
        self.buttons = []
        b.fill_screen(C_BG)
        b.rect(0, 0, W, 52, C_BAR)
        b.text(14, 15, "AI_OS COCKPIT (v1)", C_ACCENT, 2)
        b.text(20, 80, f"CPU0: {fmt_f(live.get('cpu_pkg0_c'), 1)}F  CPU1: {fmt_f(live.get('cpu_pkg1_c'), 1)}F  GPU: {fmt_f(live.get('gpu_c'), 1)}F", C_TEXT, 2)
        b.text(20, 120, f"Load: {live.get('load1')}  RAM Used: {live.get('mem_used_gb')} GB", C_TEXT, 2)
        b.text(20, 160, "Flash CrowPanel Thin-Client v2 for JPEG/Avatar/PWM mode.", C_DIM, 1)
        self.send_batch(b)

    def render(self) -> None:
        if self.proto_ver >= 2 and (self.caps & 0x01):
            self.render_v2()
        else:
            self.render_v1()
        self.needs_redraw = False
        self.last_refresh = time.monotonic()
        self.publish_state()

    # -------------------- ACTIONS & TOUCH --------------------

    def _run_quick_chat(self, label: str, prompt_text: str) -> None:
        res = api_post(
            "/api/chat",
            {
                "prompt": prompt_text,
                "model": "personal:auto",
                "conv_id": "crowpanel-hmi",
                "max_tokens": 220,
            },
            timeout=45.0,
        )
        with self.chat_lock:
            self.chat_busy = False
            if res.get("ok"):
                reply = str(res.get("text") or res.get("reply") or "").strip()
                model = str(res.get("model") or "personal:auto")
                self.chat_status = f"{label} ({model}):"
                wrapped: list[str] = []
                for para in reply.splitlines():
                    if para.strip():
                        wrapped.extend(textwrap.wrap(para.strip(), width=70))
                self.chat_reply_lines = wrapped[:11] or ["(empty reply)"]
            else:
                err = str(res.get("error") or res.get("_error") or "request failed")
                self.chat_status = f"{label} error:"
                self.chat_reply_lines = textwrap.wrap(err, width=70)[:8]
        self.needs_redraw = True

    def _run_eye_see(self) -> None:
        res = api_post("/api/eye/see", {"speak": True}, timeout=35.0)
        self.eye_vision_busy = False
        if res.get("ok"):
            self.eye_vision_text = str(res.get("vision") or "(no description)")
        else:
            self.eye_vision_text = f"Vision error: {res.get('error') or res.get('_error') or 'failed'}"
        self.needs_redraw = True

    def _probe_rescue_local(self) -> dict[str, Any]:
        """Collect rescue status directly from systemd/aios-ctl with ZERO Cockpit (:8100) dependency."""
        def ustate(u: str) -> str:
            try:
                p = subprocess.run(["systemctl", "is-active", u], capture_output=True, text=True, timeout=2.5, check=False)
                return p.stdout.strip() or "unknown"
            except Exception:
                return "unknown"

        cockpit = ustate("aios-cockpit.service")
        sshd = ustate("sshd.service")
        rdp_proxy = ustate("aios-vm-rdp-proxy.service")
        ttyd = ustate("aios-console-ttyd.service")
        tty2 = ustate("getty@tty2.service")
        tty1 = ustate("getty@tty1.service")
        nv_susp = ustate("nvidia-suspend.service")
        nv_res = ustate("nvidia-resume.service")
        gpu_wedged = (nv_susp == "failed") or (nv_res in ("activating", "failed"))

        snap_id, snap_desc = self.rescue_last_snap
        try:
            p = subprocess.run(["sudo", "-n", AIOS_CTL, "telemetry"], capture_output=True, text=True, timeout=5.0, check=False)
            for line in reversed(p.stdout.splitlines()):
                if "│" in line and ("pre" in line or "single" in line):
                    parts = [x.strip() for x in line.split("│")]
                    if parts and parts[0].isdigit():
                        snap_id = parts[0]
                        snap_desc = (parts[-1] if len(parts) > 1 else "")[:34]
                        self.rescue_last_snap = (snap_id, snap_desc)
                        break
        except Exception:
            pass

        return {
            "cockpit": cockpit,
            "sshd": sshd,
            "rdp_proxy": rdp_proxy,
            "ttyd": ttyd,
            "text_tty": "active" if ("active" in (tty1, tty2)) else "inactive",
            "gpu_wedged": gpu_wedged,
            "snap_id": snap_id,
            "snap_desc": snap_desc,
        }

    def _render_v2_midi(self, img: Image.Image, d: ImageDraw.ImageDraw) -> None:
        st = self.midi.status()
        held = set(st.get("held") or [])
        sel = st.get("selected") or ""

        d.text((18, 62), "CROW HMI MIDI SURFACE", font=F_H2, fill=ACCENT)
        vtxt = st.get("virtual_port") or "virtual port DOWN"
        d.text((782, 63), vtxt, font=F_SMALL, fill=GREEN if st.get("running") else RED, anchor="ra")

        # ---- Left: hardware port list ----
        d.text((18, 84), "HARDWARE PORTS", font=F_SMALL, fill=MUTED)
        ports = st.get("ports") or []
        if not ports:
            draw_rrect(d, 16, 100, 288, 44, r=8, fill=CARD, outline=BORDER)
            d.text((160, 122), "no hardware MIDI ports", font=F_SMALL, fill=MUTED, anchor="mm")
        for i, name in enumerate(ports[:6]):
            y = 100 + i * 44
            on = name == sel
            draw_rrect(d, 16, y, 288, 38, r=8, fill=CARD_HI if on else CARD, outline=ACCENT if on else BORDER)
            draw_rrect(d, 18, y + 6, 4, 26, r=2, fill=GREEN if on else DIM, outline=None)
            d.text((30, y + 12), name[:34], font=F_SMALL, fill=TEXT if on else DIM)
            self.buttons.append((16, y, 288, 38, "midi_port", i))

        # ---- Right: controls ----
        cx = 316
        d.text((cx, 84), "OCTAVE", font=F_SMALL, fill=MUTED)
        draw_rrect(d, cx, 100, 34, 30, r=7, fill=CARD, outline=BORDER)
        d.text((cx + 17, 115), "-", font=F_TITLE, fill=TEXT, anchor="mm")
        self.buttons.append((cx, 100, 34, 30, "midi_oct_down", None))
        d.text((cx + 56, 115), f"C{st.get('octave', 4)}", font=F_MONO_B, fill=ACCENT, anchor="mm")
        draw_rrect(d, cx + 78, 100, 34, 30, r=7, fill=CARD, outline=BORDER)
        d.text((cx + 95, 115), "+", font=F_TITLE, fill=TEXT, anchor="mm")
        self.buttons.append((cx + 78, 100, 34, 30, "midi_oct_up", None))

        vx = cx + 132
        d.text((vx, 84), "VELOCITY", font=F_SMALL, fill=MUTED)
        draw_rrect(d, vx, 100, 34, 30, r=7, fill=CARD, outline=BORDER)
        d.text((vx + 17, 115), "-", font=F_TITLE, fill=TEXT, anchor="mm")
        self.buttons.append((vx, 100, 34, 30, "midi_vel_down", None))
        d.text((vx + 56, 115), str(st.get("velocity", 100)), font=F_MONO_B, fill=ACCENT, anchor="mm")
        draw_rrect(d, vx + 78, 100, 34, 30, r=7, fill=CARD, outline=BORDER)
        d.text((vx + 95, 115), "+", font=F_TITLE, fill=TEXT, anchor="mm")
        self.buttons.append((vx + 78, 100, 34, 30, "midi_vel_up", None))

        chx = vx + 132
        d.text((chx, 84), "CHANNEL", font=F_SMALL, fill=MUTED)
        draw_rrect(d, chx, 100, 34, 30, r=7, fill=CARD, outline=BORDER)
        d.text((chx + 17, 115), "-", font=F_TITLE, fill=TEXT, anchor="mm")
        self.buttons.append((chx, 100, 34, 30, "midi_ch_down", None))
        d.text((chx + 56, 115), str(int(st.get("channel", 0)) + 1), font=F_MONO_B, fill=ACCENT, anchor="mm")
        draw_rrect(d, chx + 78, 100, 34, 30, r=7, fill=CARD, outline=BORDER)
        d.text((chx + 95, 115), "+", font=F_TITLE, fill=TEXT, anchor="mm")
        self.buttons.append((chx + 78, 100, 34, 30, "midi_ch_up", None))

        # ---- Keyboard: 2 octaves ----
        kx, ky, kw, kh = 316, 150, 462, 132
        base = (int(st.get("octave", 4)) + 1) * 12
        white_off = [0, 2, 4, 5, 7, 9, 11]
        kwid = kw // 14
        for o in range(2):
            for i, off in enumerate(white_off):
                note = base + o * 12 + off
                x = kx + (o * 7 + i) * kwid
                on = note in held
                draw_rrect(d, x, ky, kwid - 2, kh, r=4, fill=ACCENT if on else (238, 240, 244), outline=BORDER)
                d.text((x + (kwid - 2) // 2, ky + kh - 12), note_name(note), font=F_SMALL, fill=(7, 16, 29) if on else (90, 98, 112), anchor="mm")
                self.buttons.append((x, ky, kwid - 2, kh, "midi_note", note))
        for o in range(2):
            for i, off in enumerate([1, 3, 6, 8, 10]):
                note = base + o * 12 + off
                wi = o * 7 + [0, 1, 3, 4, 5][i]
                x = kx + (wi + 1) * kwid - 11
                on = note in held
                draw_rrect(d, x, ky, 22, 82, r=4, fill=ACCENT if on else (24, 30, 42), outline=BORDER)
                self.buttons.append((x, ky, 22, 82, "midi_note", note))

        # ---- Event log ----
        d.text((316, 290), "EVENT LOG", font=F_SMALL, fill=MUTED)
        log = st.get("log") or []
        for i, line in enumerate(log[-5:]):
            d.text((316, 306 + i * 15), line[:52], font=F_MONO, fill=DIM if i < len(log) - 1 else ACCENT)

        # ---- Footer ----
        d.rectangle([0, 428, W - 1, H - 1], fill=BAR)
        d.line([(0, 428), (W - 1, 428)], fill=BORDER, width=1)
        sus = bool(st.get("sustain"))
        draw_rrect(d, 16, 436, 132, 36, r=8, fill=(16, 48, 38) if sus else CARD, outline=GREEN if sus else BORDER)
        d.text((82, 454), "SUSTAIN ON" if sus else "SUSTAIN", font=F_TAB, fill=GREEN if sus else TEXT, anchor="mm")
        self.buttons.append((16, 436, 132, 36, "midi_sustain", None))
        draw_rrect(d, 158, 436, 132, 36, r=8, fill=(62, 22, 28), outline=RED)
        d.text((224, 454), "PANIC", font=F_TAB, fill=RED, anchor="mm")
        self.buttons.append((158, 436, 132, 36, "midi_panic", None))
        draw_rrect(d, 300, 436, 150, 36, r=8, fill=CARD, outline=BORDER)
        d.text((375, 454), "ALL NOTES OFF", font=F_TAB, fill=TEXT, anchor="mm")
        self.buttons.append((300, 436, 150, 36, "midi_off", None))
        d.text((470, 454), f"played {st.get('notes_played', 0)}  in {st.get('in_count', 0)}", font=F_SMALL, fill=MUTED, anchor="lm")
        draw_rrect(d, 676, 436, 110, 36, r=8, fill=CARD_HI, outline=BORDER_HI)
        d.text((731, 454), "RESCAN", font=F_TAB, fill=ACCENT, anchor="mm")
        self.buttons.append((676, 436, 110, 36, "midi_rescan", None))

    def _render_v2_rescue(self, img: Image.Image, d: ImageDraw.ImageDraw) -> None:
        st = self._probe_rescue_local()
        now = time.monotonic()
        if self.confirm_action and now > self.confirm_action[2]:
            self.confirm_action = None

        d.text((16, 63), "OUT-OF-BAND EMERGENCY RESCUE (COCKPIT-INDEPENDENT)", font=F_H2, fill=AMBER if st["cockpit"] != "active" or st["gpu_wedged"] else ACCENT)
        snap_lbl = f"Last Snap: #{st['snap_id']} {st['snap_desc']}" if st["snap_id"] else "Snapper: checking"
        d.text((784, 65), snap_lbl, font=F_SMALL, fill=DIM, anchor="ra")

        planes = [
            ("COCKPIT", st["cockpit"] == "active", st["cockpit"]),
            ("SSH :22", st["sshd"] == "active", "ON" if st["sshd"] == "active" else "OFF"),
            ("RDP VM", st["rdp_proxy"] == "active", st["rdp_proxy"]),
            ("TTYD", st["ttyd"] == "active", st["ttyd"]),
            ("TEXT TTY", st["text_tty"] == "active", st["text_tty"]),
            ("HOST GPU", not st["gpu_wedged"], "WEDGED" if st["gpu_wedged"] else "OK"),
        ]
        pw = 124
        for idx, (lbl, ok, val) in enumerate(planes):
            x = 16 + idx * (pw + 5)
            col = GREEN if ok else (RED if lbl in ("COCKPIT", "HOST GPU") else AMBER)
            draw_rrect(d, x, 86, pw, 48, r=8, fill=CARD, outline=col if not ok else BORDER)
            d.text((x + 8, 93), lbl, font=F_SMALL, fill=DIM)
            d.text((x + 8, 111), str(val).upper()[:11], font=F_MONO_B, fill=col)

        draw_rrect(d, 16, 144, 768, 222, r=10, fill=CARD_ALT, outline=BORDER)
        d.text((28, 154), self.rescue_status[:86], font=F_H2, fill=AMBER if self.rescue_triage_busy else ACCENT)
        with self.rescue_lock:
            lines = list(self.rescue_lines[-10:])
        for i, ln in enumerate(lines):
            d.text((28, 180 + i * 18), ln[:92], font=F_MONO, fill=TEXT if i == len(lines) - 1 else DIM)

        ssh_on = st["sshd"] == "active"
        is_rb_c = bool(self.confirm_action and self.confirm_action[0] == "rescue_rollback")
        is_tr_c = bool(self.confirm_action and self.confirm_action[0] == "rescue_triage")
        is_hl_c = bool(self.confirm_action and self.confirm_action[0] == "rescue_heal")

        btns = [
            (16, 376, 184, 42, "rescue_ssh", "off" if ssh_on else "on", "SSH OFF" if ssh_on else "SSH ON (FAIL-OPEN)", RED if ssh_on else GREEN),
            (210, 376, 184, 42, "rescue_heal", "", "CONFIRM HEAL?" if is_hl_c else "HEAL ACCESS SVCS", AMBER if is_hl_c else ACCENT),
            (404, 376, 184, 42, "rescue_wake_rdp", "", "WAKE RDP VM", ACCENT),
            (598, 376, 186, 42, "refresh", "", "REFRESH", DIM),
            (16, 428, 378, 42, "rescue_rollback", st["snap_id"], f"TAP AGAIN: ROLLBACK #{st['snap_id']}!" if is_rb_c else f"ROLLBACK SNAP #{st['snap_id'] or '?'} (2-TAP)", RED if is_rb_c else AMBER),
            (404, 428, 380, 42, "rescue_triage", "", "RUNNING TRIAGE..." if self.rescue_triage_busy else ("CONFIRM AI TRIAGE?" if is_tr_c else "AI TRIAGE (AGY DIAGNOSE, 2-TAP)"), AMBER if (is_tr_c or self.rescue_triage_busy) else ACCENT2),
        ]
        for bx, by, bw, bh, act, arg, lbl, col in btns:
            draw_rrect(d, bx, by, bw, bh, r=8, fill=CARD_HI if col in (RED, AMBER) else CARD, outline=col)
            d.text((bx + bw // 2, by + bh // 2), lbl, font=F_TAB, fill=col, anchor="mm")
            self.buttons.append((bx, by, bw, bh, act, arg))

    def _append_rescue_log(self, status: str, text: str) -> None:
        wrapped: list[str] = []
        for raw in (text or "").splitlines():
            s = raw.strip()
            if s:
                wrapped.extend(textwrap.wrap(s, width=88))
        with self.rescue_lock:
            self.rescue_status = status
            if wrapped:
                self.rescue_lines = (self.rescue_lines + wrapped)[-24:]
        self.needs_redraw = True

    def _run_rescue_ssh(self, action: str) -> None:
        proc = subprocess.run(["sudo", "-n", AIOS_CTL, "ssh", action], capture_output=True, text=True, timeout=20.0, check=False)
        out = (proc.stdout + "\n" + proc.stderr).strip() or f"rc={proc.returncode}"
        self._append_rescue_log(f"SSH {action.upper()}: {'OK' if proc.returncode == 0 else 'ERR'}", out)

    def _run_rescue_heal(self) -> None:
        lines = []
        for u in ("aios-cockpit.service", "aios-console-ttyd.service", "aios-ops-agent.service", "aios-vm-rdp-proxy.service"):
            p = subprocess.run(["sudo", "-n", AIOS_CTL, "daemon", "restart", u], capture_output=True, text=True, timeout=15.0, check=False)
            lines.append(f"{u}: {'OK' if p.returncode == 0 else f'rc={p.returncode}'}")
        subprocess.run(["sudo", "-n", AIOS_CTL, "daemon", "start", "getty@tty2.service"], capture_output=True, text=True, timeout=8.0, check=False)
        self._append_rescue_log("Heal Access Services complete", "\n".join(lines))

    def _run_rescue_wake_rdp(self) -> None:
        try:
            req = urllib.request.Request("http://127.0.0.1:13390/wake", data=b"{}", method="POST", headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=45.0) as r:
                data = json.loads(r.read().decode("utf-8", errors="replace"))
            self._append_rescue_log("RDP VM Wake: OK", f"state={data.get('vm_state')} port=:{data.get('listen_port')} wake_ms={data.get('last_wake_ms')}")
        except Exception as exc:
            self._append_rescue_log("RDP VM Wake: ERR", str(exc))

    def _run_rescue_rollback(self, snap_id: str) -> None:
        if not snap_id or not snap_id.isdigit():
            self._append_rescue_log("Rollback aborted", "No valid Snapper snapshot ID detected")
            return
        p = subprocess.run(["sudo", "-n", AIOS_CTL, "rollback", snap_id], capture_output=True, text=True, timeout=120.0, check=False)
        out = (p.stdout + "\n" + p.stderr).strip() or f"rc={p.returncode}"
        self._append_rescue_log(f"Rollback #{snap_id}: {'OK' if p.returncode == 0 else 'ERR'}", out)

    def _run_rescue_triage(self) -> None:
        try:
            prompt = (
                "Emergency read-only triage triggered from CrowPanel HMI on cachyos. "
                "Inspect failed systemd units, login planes (getty@tty2, lightdm, aios-cockpit, aios-vm-rdp-proxy, sshd), "
                "and recent kernel errors (journalctl -k -p err -n 30). Do NOT make destructive edits. "
                "Return a concise 6-line root-cause summary and exact recommended fix."
            )
            p = subprocess.run(
                ["/usr/bin/agy", "--mode", "plan", "--print", prompt],
                capture_output=True,
                text=True,
                timeout=120.0,
                check=False,
            )
            out = (p.stdout or p.stderr or f"agy exited rc={p.returncode}").strip()
            self._append_rescue_log("AI Triage (diagnose-only) complete", out[-900:])
        except Exception as exc:
            self._append_rescue_log("AI Triage error", str(exc))
        finally:
            self.rescue_triage_busy = False
            self.needs_redraw = True

    def _run_aios_ctl(self, args: list[str], label: str) -> None:
        try:
            proc = subprocess.run(
                ["sudo", "-n", AIOS_CTL, *args],
                capture_output=True,
                text=True,
                timeout=30.0,
                check=False,
            )
            self.ops_status = f"{label}: OK" if proc.returncode == 0 else f"{label}: rc={proc.returncode}"
        except Exception as exc:
            self.ops_status = f"{label}: {str(exc)[:24]}"
        self.needs_redraw = True

    def _midi_kick(self) -> None:
        """Engine callback: repaint only while the MIDI page is visible.

        The engine is shared, so this fires for every session; only the one
        currently showing the MIDI page repaints.
        """
        if self.page == "midi":
            self.needs_redraw = True

    def release_midi_notes(self) -> None:
        """Touch-up: release every note held by the current gesture."""
        if not self.midi_held:
            return
        for n in list(self.midi_held):
            self.midi.note_off(n)
        self.midi_held.clear()

    def handle_touch_down(self, x: int, y: int) -> None:
        now = time.monotonic()
        min_gap = 0.12 if self.kbd_open else 0.22
        if now - self.last_touch_ts < min_gap:
            return
        self.last_touch_ts = now
        self.touch_count += 1
        self.last_touch_xy = (x, y)

        # Top navigation tabs
        for tab_id, _, tx, ty, tw, th in TABS:
            if tx <= x <= tx + tw and ty <= y <= ty + th:
                self.page = tab_id
                self.kbd_open = False
                self.confirm_action = None
                self.needs_redraw = True
                return

        for bx, by, bw, bh, action, arg in self.buttons:
            if bx <= x <= bx + bw and by <= y <= by + bh:
                if action == "open_kbd":
                    self.kbd_target = str(arg)
                    self.kbd_open = True
                    self.kbd_num = False
                    self.kbd_shift = False
                    if self.kbd_target == "search":
                        self.kbd_text = self.search_query
                    self.needs_redraw = True
                elif action == "kbd_hide":
                    self.kbd_open = False
                    self.needs_redraw = True
                elif action == "kbd_shift":
                    self.kbd_shift = not self.kbd_shift
                    self.needs_redraw = True
                elif action == "kbd_num":
                    self.kbd_num = not self.kbd_num
                    self.needs_redraw = True
                elif action == "kbd_char":
                    if len(self.kbd_text) < 160:
                        self.kbd_text += str(arg)
                    if self.kbd_shift:
                        self.kbd_shift = False
                        self.needs_redraw = True
                    else:
                        self._send_kbd_input_tile()
                elif action == "kbd_bksp":
                    if self.kbd_text:
                        self.kbd_text = self.kbd_text[:-1]
                        self._send_kbd_input_tile()
                elif action == "kbd_clear":
                    self.kbd_text = ""
                    self._send_kbd_input_tile()
                elif action == "kbd_submit":
                    text = self.kbd_text.strip()
                    self.kbd_open = False
                    if not text:
                        self.needs_redraw = True
                        return
                    if self.kbd_target == "chat":
                        self.kbd_text = ""
                        with self.chat_lock:
                            if self.chat_busy:
                                self.needs_redraw = True
                                return
                            self.chat_busy = True
                            self.chat_status = f"You -> {self.active_persona}: {text[:46]}"
                            self.chat_reply_lines = ["Waiting for response from :8100 /api/chat..."]
                        self.needs_redraw = True
                        threading.Thread(target=self._run_quick_chat, args=("CHAT", text), daemon=True).start()
                    else:
                        import urllib.parse
                        self.search_query = text
                        self.memory_tab = "search"
                        res = api_get(f"/api/search?q={urllib.parse.quote(text)}", timeout=4.0)
                        self.search_results = res if isinstance(res, list) else []
                        self.needs_redraw = True
                elif action == "eye_see":
                    if not self.eye_vision_busy:
                        self.eye_vision_busy = True
                        self.eye_vision_text = "Capturing frame and running AI Vision..."
                        self.needs_redraw = True
                        threading.Thread(target=self._run_eye_see, daemon=True).start()
                elif action == "eye_cam":
                    api_post("/api/eye/cam", {"id": int(arg)}, timeout=4.0)
                    time.sleep(0.35)
                    self.needs_redraw = True
                elif action == "eye_torch":
                    api_post("/api/eye/torch", {"on": bool(arg)}, timeout=4.0)
                    self.needs_redraw = True
                elif action == "eye_speak":
                    api_post("/api/eye/speak", {"text": "AI OS Eye node online and streaming."}, timeout=4.0)
                    self.needs_redraw = True
                elif action == "midi_note":
                    note = int(arg)
                    self.midi.note_on(note)
                    self.midi_held.add(note)
                    self.needs_redraw = True
                elif action == "midi_port":
                    idx = int(arg)
                    if self.midi.selected and self.midi.ports and idx < len(self.midi.ports) and self.midi.ports[idx] == self.midi.selected:
                        self.midi.deselect_port()
                    else:
                        self.midi.select_port(idx)
                    self.needs_redraw = True
                elif action == "midi_oct_down":
                    self.midi.set_octave(self.midi.octave - 1)
                    self.needs_redraw = True
                elif action == "midi_oct_up":
                    self.midi.set_octave(self.midi.octave + 1)
                    self.needs_redraw = True
                elif action == "midi_vel_down":
                    self.midi.set_velocity(self.midi.velocity - 10)
                    self.needs_redraw = True
                elif action == "midi_vel_up":
                    self.midi.set_velocity(self.midi.velocity + 10)
                    self.needs_redraw = True
                elif action == "midi_ch_down":
                    self.midi.set_channel(self.midi.channel - 1)
                    self.needs_redraw = True
                elif action == "midi_ch_up":
                    self.midi.set_channel(self.midi.channel + 1)
                    self.needs_redraw = True
                elif action == "midi_sustain":
                    self.midi.set_sustain(not self.midi.sustain)
                    self.needs_redraw = True
                elif action == "midi_panic":
                    self.midi.panic()
                    self.midi_held.clear()
                    self.needs_redraw = True
                elif action == "midi_off":
                    self.midi.all_notes_off()
                    self.midi_held.clear()
                    self.needs_redraw = True
                elif action == "midi_rescan":
                    self.midi.refresh_ports()
                    self.needs_redraw = True
                elif action == "refresh":
                    self.needs_redraw = True
                elif action == "dim_down":
                    self.brightness_hold = True
                    self.brightness = max(24, self.brightness - 36)
                    b = DrawBatch()
                    b.backlight(self.brightness)
                    self.send_batch(b)
                    self.needs_redraw = True
                elif action == "dim_up":
                    self.brightness_hold = True
                    self.brightness = min(255, self.brightness + 36)
                    b = DrawBatch()
                    b.backlight(self.brightness)
                    self.send_batch(b)
                    self.needs_redraw = True
                elif action == "mem_tab":
                    self.memory_tab = str(arg)
                    self.needs_redraw = True
                elif action == "select_service":
                    self.selected_service = str(arg)
                    self.confirm_action = None
                    self.needs_redraw = True
                elif action == "restart_svc":
                    unit = str(arg)
                    if self.confirm_action and self.confirm_action[0] == "restart_svc" and self.confirm_action[1] == unit and now <= self.confirm_action[2]:
                        self.confirm_action = None
                        self.ops_status = f"Restarting {unit.replace('.service','')}..."
                        self.needs_redraw = True
                        threading.Thread(target=self._run_aios_ctl, args=(["daemon", "restart", unit], "Restart"), daemon=True).start()
                    else:
                        self.confirm_action = ("restart_svc", unit, now + 6.0)
                        self.needs_redraw = True
                elif action == "snapshot":
                    if self.confirm_action and self.confirm_action[0] == "snapshot" and now <= self.confirm_action[2]:
                        self.confirm_action = None
                        self.ops_status = "Creating Snapper snapshot..."
                        self.needs_redraw = True
                        threading.Thread(target=self._run_aios_ctl, args=(["snapshot", "crowpanel-hmi"], "Snapshot"), daemon=True).start()
                    else:
                        self.confirm_action = ("snapshot", "", now + 6.0)
                        self.needs_redraw = True
                elif action == "rescue_ssh":
                    act = str(arg)
                    self._append_rescue_log(f"Toggling SSH {act.upper()}...", f"Calling aios-ctl ssh {act}")
                    threading.Thread(target=self._run_rescue_ssh, args=(act,), daemon=True).start()
                elif action == "rescue_heal":
                    if self.confirm_action and self.confirm_action[0] == "rescue_heal" and now <= self.confirm_action[2]:
                        self.confirm_action = None
                        self._append_rescue_log("Healing access services...", "Restarting Cockpit, ttyd, ops-agent, rdp-proxy")
                        threading.Thread(target=self._run_rescue_heal, daemon=True).start()
                    else:
                        self.confirm_action = ("rescue_heal", "", now + 6.0)
                        self.needs_redraw = True
                elif action == "rescue_wake_rdp":
                    self._append_rescue_log("Waking RDP VM...", "POST 127.0.0.1:13390/wake")
                    threading.Thread(target=self._run_rescue_wake_rdp, daemon=True).start()
                elif action == "rescue_rollback":
                    sid = str(arg)
                    if self.confirm_action and self.confirm_action[0] == "rescue_rollback" and self.confirm_action[1] == sid and now <= self.confirm_action[2]:
                        self.confirm_action = None
                        self._append_rescue_log(f"Rolling back to #{sid}...", "Running aios-ctl rollback (takes pre/post safety snaps)")
                        threading.Thread(target=self._run_rescue_rollback, args=(sid,), daemon=True).start()
                    else:
                        self.confirm_action = ("rescue_rollback", sid, now + 6.0)
                        self.needs_redraw = True
                elif action == "rescue_triage":
                    if self.rescue_triage_busy:
                        return
                    if self.confirm_action and self.confirm_action[0] == "rescue_triage" and now <= self.confirm_action[2]:
                        self.confirm_action = None
                        self.rescue_triage_busy = True
                        self._append_rescue_log("AI Triage running (diagnose-only)...", "Invoking /usr/bin/agy --mode plan")
                        threading.Thread(target=self._run_rescue_triage, daemon=True).start()
                    else:
                        self.confirm_action = ("rescue_triage", "", now + 6.0)
                        self.needs_redraw = True
                elif action == "set_persona":
                    res = api_post("/api/personal/personas", {"active": str(arg)}, timeout=5.0)
                    if res.get("active"):
                        self.active_persona = str(res["active"])
                    with self.chat_lock:
                        self.chat_status = f"Switched active persona -> {self.active_persona.upper()}"
                    self.needs_redraw = True
                elif action == "quick_chat":
                    with self.chat_lock:
                        if self.chat_busy:
                            return
                        self.chat_busy = True
                        lbl, ptxt = arg
                        self.chat_status = f"Querying AI_OS ({self.active_persona}) for {lbl}..."
                        self.chat_reply_lines = ["Waiting for response from :8100 /api/chat..."]
                    self.needs_redraw = True
                    threading.Thread(target=self._run_quick_chat, args=(lbl, ptxt), daemon=True).start()
                return

        self.publish_state()

    def process_rx(self, chunk: bytes) -> None:
        self.rx_buf += chunk
        while len(self.rx_buf) >= 5:
            op = self.rx_buf[0]
            if op == 0x80:
                _, x, y = struct.unpack(">BHH", self.rx_buf[:5])
                del self.rx_buf[:5]
                if not self.is_touching:
                    self.is_touching = True
                    if 0 <= x < W and 0 <= y < H:
                        self.handle_touch_down(x, y)
            elif op == 0x81:
                del self.rx_buf[:5]
                self.is_touching = False
                self.release_midi_notes()
            elif op == 0x82:
                _, ver, caps, psram_blocks = struct.unpack(">BBBH", self.rx_buf[:5])
                del self.rx_buf[:5]
                self.proto_ver = ver
                self.caps = caps
                self.psram_mb = (psram_blocks * 16.0) / 1024.0
                print(
                    f"[aios-hmi] HELLO v{ver} caps=0x{caps:02x} psram={self.psram_mb:.1f}MB from {self.addr[0]}",
                    flush=True,
                )
                self.needs_redraw = True
            elif op == 0x83:
                _, bl, rssi_abs, _ = struct.unpack(">BBBH", self.rx_buf[:5])
                del self.rx_buf[:5]
                # Panel echoes its own backlight on every heartbeat. Only adopt it
                # when the host is not actively driving brightness, otherwise each
                # dim_up/dim_down is clobbered back to the panel value before the
                # next tap and the control appears dead.
                if not self.brightness_hold:
                    self.brightness = bl
                self.rssi_dbm = -int(rssi_abs) if rssi_abs > 0 else None
            else:
                del self.rx_buf[:1]

    def run(self) -> None:
        self.conn.setblocking(False)
        print(f"[aios-hmi] CrowPanel connected from {self.addr[0]}:{self.addr[1]}", flush=True)
        try:
            # Wait briefly for optional v2 HELLO packet before first frame
            rlist, _, _ = select.select([self.conn], [], [], 0.35)
            if rlist:
                try:
                    data = self.conn.recv(64)
                    if data:
                        self.process_rx(data)
                except BlockingIOError:
                    pass

            if self.proto_ver >= 2:
                # Real panel: take the active slot and retire any stale session.
                global ACTIVE_SESSION
                with SESSION_LOCK:
                    prev = ACTIVE_SESSION
                    ACTIVE_SESSION = self
                    self.promoted = True
                if prev is not None and prev is not self and prev.alive:
                    prev.alive = False
                b = DrawBatch()
                b.ping()
                self.send_batch(b)
                self.last_ping = time.monotonic()
            elif not self.promoted:
                # Bare probe that never sent HELLO: leave the live panel alone.
                print(f"[aios-hmi] probe {self.addr[0]}:{self.addr[1]} (no HELLO)", flush=True)
                return

            self.render()
            while self.alive:
                rlist, _, _ = select.select([self.conn], [], [], 0.12)
                if rlist:
                    try:
                        data = self.conn.recv(256)
                    except BlockingIOError:
                        data = b""
                    if not data:
                        break
                    self.process_rx(data)

                now = time.monotonic()
                if self.proto_ver >= 2 and (now - self.last_ping >= 10.0):
                    b = DrawBatch()
                    b.ping()
                    self.send_batch(b)
                    self.last_ping = now

                if self.needs_redraw:
                    self.render()
                elif self.page == "eye" and (now - self.last_refresh >= 1.5):
                    self.render()
                elif self.page in ("pulse", "services", "rescue") and (now - self.last_refresh >= 3.0):
                    self.render()
        except Exception as exc:
            print(f"[aios-hmi] Session error ({self.addr[0]}): {exc}", flush=True)
        finally:
            self.alive = False
            # The engine is process-wide, so it survives session teardown;
            # only the held-note bookkeeping is per session.
            self.midi_held.clear()
            try:
                self.conn.close()
            except Exception:
                pass
            # Only the session that actually owns the panel may publish state.
            # A short-lived probe would otherwise overwrite the live panel's
            # state file with connected=False on its way out.
            if self.promoted and ACTIVE_SESSION is self:
                self.publish_state()
                print(f"[aios-hmi] CrowPanel disconnected ({self.addr[0]}:{self.addr[1]})", flush=True)
            else:
                print(f"[aios-hmi] probe closed ({self.addr[0]}:{self.addr[1]})", flush=True)


# ==================== LOOPBACK CONTROL API (:5002) ====================

SESSION_LOCK = threading.Lock()
ACTIVE_SESSION: PanelSession | None = None


def _get_active_session() -> PanelSession | None:
    with SESSION_LOCK:
        if ACTIVE_SESSION and ACTIVE_SESSION.alive:
            return ACTIVE_SESSION
        return None


class HmiControlHandler(http.server.BaseHTTPRequestHandler):
    def _send(self, code: int, ctype: str, body: bytes) -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, code: int, obj: Any) -> None:
        self._send(code, "application/json; charset=utf-8", json.dumps(obj).encode("utf-8"))

    def _read_json(self) -> dict[str, Any]:
        ln = int(self.headers.get("Content-Length", "0") or 0)
        if ln <= 0:
            return {}
        raw = self.rfile.read(min(ln, 65536)).decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}

    def do_GET(self) -> None:
        if self.path.startswith("/frame.jpg"):
            sess = _get_active_session()
            jpg: bytes | None = None
            if sess is not None:
                with sess.frame_lock:
                    jpg = sess.last_jpg
            if jpg is None and FRAME_FILE.is_file():
                try:
                    jpg = FRAME_FILE.read_bytes()
                except Exception:
                    jpg = None
            if jpg:
                self._send(200, "image/jpeg", jpg)
            else:
                self._json(404, {"ok": False, "error": "no frame yet"})
            return
        if self.path.startswith("/midi/status"):
            sess = _get_active_session()
            if sess is None:
                self._json(503, {"ok": False, "error": "CrowPanel not connected"})
                return
            self._json(200, {"ok": True, **sess.midi.status()})
            return
        if self.path.startswith("/status"):
            if STATE_FILE.is_file():
                try:
                    data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                    self._json(200, {"ok": True, **data})
                    return
                except Exception:
                    pass
            self._json(200, {"ok": True, "connected": False, "tailscale": get_tailscale_status()})
            return
        self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        sess = _get_active_session()
        if sess is None:
            self._json(503, {"ok": False, "error": "CrowPanel not connected"})
            return
        try:
            body = self._read_json()
        except Exception as exc:
            self._json(400, {"ok": False, "error": f"invalid json: {exc}"})
            return

        if self.path == "/touch":
            x = int(clamp(int(body.get("x", 0)), 0, W - 1))
            y = int(clamp(int(body.get("y", 0)), 0, H - 1))
            sess.last_touch_ts = 0.0  # allow immediate remote click
            sess.handle_touch_down(x, y)
            self._json(200, {"ok": True, "x": x, "y": y, "page": sess.page, "kbd_open": sess.kbd_open})
            return
        if self.path == "/midi":
            act = str(body.get("action") or "").strip().lower()
            arg = body.get("arg")
            m = sess.midi
            if act == "note_on":
                n = int(clamp(int(arg), 0, 127))
                m.note_on(n)
                sess.midi_held.add(n)
            elif act == "note_off":
                n = int(clamp(int(arg), 0, 127))
                m.note_off(n)
                sess.midi_held.discard(n)
            elif act == "panic":
                m.panic()
                sess.midi_held.clear()
            elif act == "all_off":
                m.all_notes_off()
                sess.midi_held.clear()
            elif act == "sustain":
                m.set_sustain(bool(arg))
            elif act == "velocity":
                m.set_velocity(int(arg))
            elif act == "octave":
                m.set_octave(int(arg))
            elif act == "channel":
                m.set_channel(int(arg))
            elif act == "port":
                m.select_port(int(arg))
            elif act == "deselect":
                m.deselect_port()
            elif act == "rescan":
                m.refresh_ports()
            else:
                self._json(400, {"ok": False, "error": f"unknown midi action '{act}'"})
                return
            sess.needs_redraw = True
            self._json(200, {"ok": True, "action": act, **m.status()})
            return
        if self.path == "/brightness":
            lvl = int(clamp(int(body.get("level", 240)), 12, 255))
            sess.brightness_hold = True
            sess.brightness = lvl
            b = DrawBatch()
            b.backlight(lvl)
            sess.send_batch(b)
            sess.needs_redraw = True
            self._json(200, {"ok": True, "brightness": lvl})
            return
        if self.path == "/page":
            pg = str(body.get("page") or "pulse").strip().lower()
            if pg in ("pulse", "services", "persona", "memory", "eye", "midi", "rescue"):
                sess.page = pg
                sess.kbd_open = False
                sess.needs_redraw = True
                self._json(200, {"ok": True, "page": pg})
            else:
                self._json(400, {"ok": False, "error": "invalid page"})
            return
        if self.path == "/chat":
            text = str(body.get("text") or "").strip()
            if not text:
                self._json(400, {"ok": False, "error": "text required"})
                return
            sess.page = "persona"
            sess.kbd_open = False
            with sess.chat_lock:
                if sess.chat_busy:
                    self._json(409, {"ok": False, "error": "chat busy"})
                    return
                sess.chat_busy = True
                sess.chat_status = f"Remote -> {sess.active_persona}: {text[:44]}"
                sess.chat_reply_lines = ["Waiting for response from :8100 /api/chat..."]
            sess.needs_redraw = True
            threading.Thread(target=sess._run_quick_chat, args=("REMOTE", text), daemon=True).start()
            self._json(200, {"ok": True, "sent": text})
            return
        self._json(404, {"ok": False, "error": "not found"})

    def log_message(self, fmt: str, *args: Any) -> None:
        pass


def start_control_server(port: int) -> http.server.ThreadingHTTPServer:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), HmiControlHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    print(f"[aios-hmi] Control API listening on http://127.0.0.1:{port}", flush=True)
    return srv


# ==================== TCP SERVER ====================


def write_state(payload: dict[str, Any]) -> None:
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(STATE_FILE)
    except Exception:
        pass


def main() -> int:
    global ACTIVE_SESSION
    parser = argparse.ArgumentParser(description="AI_OS CrowPanel 7.0 Touch HMI Bridge")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=5001)
    parser.add_argument("--ctrl-port", type=int, default=CTRL_PORT)
    args = parser.parse_args()

    stop_ev = threading.Event()

    def _sig(_signum: int, _frame: Any) -> None:
        stop_ev.set()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    ctrl_srv = start_control_server(args.ctrl_port)

    write_state(
        {
            "connected": False,
            "listen": f"{args.host}:{args.port}",
            "cockpit_url": COCKPIT_BASE,
            "tailscale": get_tailscale_status(),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
    )

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((args.host, args.port))
    srv.listen(4)
    srv.settimeout(1.0)
    print(f"[aios-hmi] Listening on {args.host}:{args.port} -> Cockpit {COCKPIT_BASE}", flush=True)

    try:
        while not stop_ev.is_set():
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                continue
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with SESSION_LOCK:
                prev = ACTIVE_SESSION
                sess = PanelSession(conn, addr, write_state)
                # Only claim the active slot immediately if nothing live holds it.
                # A bare TCP probe (health check, curl) must not evict the panel;
                # the new session promotes itself once it proves it is a real
                # panel by sending HELLO.
                if prev is None or not prev.alive:
                    ACTIVE_SESSION = sess
                    sess.promoted = True
            t = threading.Thread(target=sess.run, daemon=True)
            t.start()
    finally:
        with SESSION_LOCK:
            if ACTIVE_SESSION:
                ACTIVE_SESSION.alive = False
        srv.close()
        ctrl_srv.shutdown()
        write_state(
            {
                "connected": False,
                "listen": f"{args.host}:{args.port}",
                "tailscale": get_tailscale_status(),
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
