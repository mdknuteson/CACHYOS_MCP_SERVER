#!/usr/bin/env python3
"""
aios_wireless_midi.py - Zero-dependency Wireless MIDI Bridge for AI_OS (cachyos).

Implements:
  1. RFC 6295 AppleMIDI / RTP-MIDI Server & Peer Client (UDP 5004 control / 5005 data):
     - Full IN / OK / NO / BY / CK (3-step clock sync + RTT) / RS handshake
     - Full RFC 6295 MIDI command section encode/decode (short & long headers, delta VLQ, running status)
     - Avahi mDNS/Bonjour advertisement & discovery (_apple-midi._udp) for macOS, iOS, Windows rtpMIDI
  2. Low-Latency Raw UDP MIDI Bridge (UDP 5006):
     - Direct raw MIDI 1.0 datagram bridge for Raspberry Pi Pico 2 W, ESP32-S3, and LAN nodes
     - Optional JSON heartbeat packets (b"AIOS-MIDI-HELLO:{...}") for named peer registration
  3. Bidirectional Integration with aios_piano.py (Roland KR-177 / host RawMIDI):
     - Forwards inbound wireless MIDI into RolandPianoEngine (Wait Mode, Auto-Chords, SSE UI)
     - Broadcasts outbound MIDI from RolandPianoEngine to all connected RTP-MIDI & UDP peers
     - Optional MIDI-to-Home trigger callback for Google Home Orchestrator rules

Pure Python 3 standard library. Can run in-process inside aios_cockpit.py or standalone via CLI.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import select
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

CONFIG_PATH = Path(os.environ.get("AIOS_WIRELESS_MIDI_CONFIG", "/mnt/nvme-fast/scratch/wireless_midi_config.json"))
DEFAULT_CONTROL_PORT = int(os.environ.get("AIOS_RTPMIDI_PORT", "5004"))
DEFAULT_UDP_PORT = int(os.environ.get("AIOS_UDPMIDI_PORT", "5006"))
DEFAULT_SESSION_NAME = os.environ.get("AIOS_RTPMIDI_NAME", "AI_OS Wireless MIDI")

APPLEMIDI_SIG = 0xFFFF
CMD_INVITATION = b"IN"
CMD_ACCEPT = b"OK"
CMD_REJECT = b"NO"
CMD_END = b"BY"
CMD_SYNC = b"CK"
CMD_FEEDBACK = b"RS"
CMD_BITRATE = b"RL"

# Pre-compiled Avahi octal escape sequence decoder (e.g. \032 -> space, \226\128\153 -> UTF-8 right quote)
_AVAHI_ESC_RE = re.compile(rb"\\([0-9]{3})")


def unescape_avahi(text: str) -> str:
    raw = text.encode("utf-8", errors="surrogateescape")
    decoded = _AVAHI_ESC_RE.sub(lambda m: bytes([int(m.group(1), 10) & 0xFF]), raw)
    return decoded.decode("utf-8", errors="replace")


def midi_clock_10khz() -> int:
    """RFC 6295 100-microsecond (10 kHz) monotonic timestamp."""
    return int(time.monotonic() * 10_000) & 0xFFFFFFFFFFFFFFFF


# ======================================================================
# MIDI 1.0 STREAM PARSER & RFC 6295 PACKET CODEC
# ======================================================================


def expected_midi_data_len(status: int) -> int:
    hi = status & 0xF0
    if hi in (0x80, 0x90, 0xA0, 0xB0, 0xE0):
        return 2
    if hi in (0xC0, 0xD0):
        return 1
    if status in (0xF1, 0xF3):
        return 1
    if status == 0xF2:
        return 2
    return 0


def parse_raw_midi_bytes(data: bytes) -> list[bytes]:
    """Parse a raw MIDI 1.0 byte buffer (supporting running status & ignoring realtime bytes)."""
    msgs: list[bytes] = []
    status = 0
    buf: list[int] = []
    in_sysex = False
    for b in data:
        if b >= 0xF8:
            continue  # realtime clock / active sensing
        if b == 0xF0:
            in_sysex = True
            status = 0
            buf.clear()
            continue
        if b == 0xF7:
            in_sysex = False
            continue
        if in_sysex:
            continue
        if b >= 0x80:
            status = b
            buf.clear()
            if expected_midi_data_len(status) == 0:
                status = 0
            continue
        if not status:
            continue
        buf.append(b)
        need = expected_midi_data_len(status)
        if need and len(buf) >= need:
            msgs.append(bytes([status, *buf[:need]]))
            buf.clear()
            if status >= 0xF0:
                status = 0
    return msgs


def decode_midi_event(msg: bytes) -> dict[str, Any] | None:
    """Convert a 2- or 3-byte MIDI 1.0 channel message into a normalized dict."""
    if len(msg) < 2:
        return None
    st = msg[0]
    cmd = st & 0xF0
    ch = st & 0x0F
    d1 = msg[1] & 0x7F
    d2 = (msg[2] & 0x7F) if len(msg) > 2 else 0
    if cmd == 0x90 and d2 > 0:
        return {"type": "note_on", "channel": ch, "note": d1, "velocity": d2, "raw": list(msg)}
    if cmd == 0x80 or (cmd == 0x90 and d2 == 0):
        return {"type": "note_off", "channel": ch, "note": d1, "velocity": 0, "raw": list(msg)}
    if cmd == 0xB0:
        return {"type": "cc", "channel": ch, "control": d1, "value": d2, "raw": list(msg)}
    if cmd == 0xC0:
        return {"type": "program", "channel": ch, "program": d1, "raw": list(msg)}
    if cmd == 0xE0:
        bend = ((d2 << 7) | d1) - 8192
        return {"type": "pitchwheel", "channel": ch, "pitch": bend, "raw": list(msg)}
    return {"type": "raw", "status": st, "channel": ch, "d1": d1, "d2": d2, "raw": list(msg)}


def build_applemidi_invitation(cmd: bytes, initiator_token: int, ssrc: int, name: str) -> bytes:
    """Build IN / OK / NO / BY packet per AppleMIDI specification."""
    if cmd == CMD_END:
        return struct.pack("!H2sIII", APPLEMIDI_SIG, cmd, 2, initiator_token & 0xFFFFFFFF, ssrc & 0xFFFFFFFF)
    encoded = name.encode("utf-8", errors="ignore")[:63] + b"\x00"
    return struct.pack("!H2sIII", APPLEMIDI_SIG, cmd, 2, initiator_token & 0xFFFFFFFF, ssrc & 0xFFFFFFFF) + encoded


def parse_applemidi_control(data: bytes) -> dict[str, Any] | None:
    """Parse an AppleMIDI control/sync packet starting with 0xFFFF."""
    if len(data) < 4:
        return None
    sig, cmd = struct.unpack("!H2s", data[:4])
    if sig != APPLEMIDI_SIG:
        return None
    if cmd in (CMD_INVITATION, CMD_ACCEPT, CMD_REJECT, CMD_END):
        if len(data) < 16:
            return None
        version, token, ssrc = struct.unpack("!III", data[4:16])
        name = ""
        if len(data) > 16:
            name = data[16:].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
        return {
            "cmd": cmd.decode("ascii", errors="replace"),
            "version": version,
            "token": token,
            "ssrc": ssrc,
            "name": name,
        }
    if cmd == CMD_SYNC:
        if len(data) < 36:
            return None
        ssrc, count, ts1, ts2, ts3 = struct.unpack("!IB3xQQQ", data[4:36])
        return {
            "cmd": "CK",
            "ssrc": ssrc,
            "count": count,
            "ts1": ts1,
            "ts2": ts2,
            "ts3": ts3,
        }
    if cmd == CMD_FEEDBACK:
        if len(data) < 12:
            return None
        ssrc, seq = struct.unpack("!IH2x", data[4:12])
        return {"cmd": "RS", "ssrc": ssrc, "seq": seq}
    return {"cmd": cmd.decode("ascii", errors="replace")}


def build_applemidi_sync(ssrc: int, count: int, ts1: int, ts2: int = 0, ts3: int = 0) -> bytes:
    return struct.pack(
        "!H2sIB3xQQQ",
        APPLEMIDI_SIG,
        CMD_SYNC,
        ssrc & 0xFFFFFFFF,
        count & 0xFF,
        ts1 & 0xFFFFFFFFFFFFFFFF,
        ts2 & 0xFFFFFFFFFFFFFFFF,
        ts3 & 0xFFFFFFFFFFFFFFFF,
    )


def build_applemidi_feedback(ssrc: int, seq: int) -> bytes:
    return struct.pack("!H2sIH2x", APPLEMIDI_SIG, CMD_FEEDBACK, ssrc & 0xFFFFFFFF, seq & 0xFFFF)


def build_rtpmidi_packet(seq: int, timestamp: int, ssrc: int, midi_messages: list[bytes]) -> bytes:
    """Build an RFC 6295 RTP-MIDI packet carrying one or more MIDI 1.0 messages."""
    payload = bytearray()
    for idx, msg in enumerate(midi_messages):
        if not msg:
            continue
        if idx > 0:
            payload.append(0x00)  # delta-time = 0 for subsequent messages in same packet
        payload.extend(msg)
    mlen = len(payload)
    if mlen < 16:
        # Short header: B=0, J=0, Z=0, P=0, len (4 bits)
        cmd_hdr = bytes([mlen & 0x0F])
    else:
        # Long header: B=1, J=0, Z=0, P=0, len (12 bits)
        mlen = min(mlen, 0x0FFF)
        cmd_hdr = bytes([0x80 | ((mlen >> 8) & 0x0F), mlen & 0xFF])
        payload = payload[:mlen]
    rtp_hdr = struct.pack("!BBHII", 0x80, 0x61, seq & 0xFFFF, timestamp & 0xFFFFFFFF, ssrc & 0xFFFFFFFF)
    return rtp_hdr + cmd_hdr + bytes(payload)


def _read_vlq(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    for _ in range(4):
        if pos >= len(buf):
            break
        b = buf[pos]
        pos += 1
        val = (val << 7) | (b & 0x7F)
        if not (b & 0x80):
            break
    return val, pos


def parse_rtpmidi_packet(data: bytes) -> dict[str, Any] | None:
    """Parse an RFC 6295 RTP-MIDI data packet into RTP header fields + list of MIDI 1.0 messages."""
    if len(data) < 13:
        return None
    b0, b1, seq, ts, ssrc = struct.unpack("!BBHII", data[:12])
    version = (b0 >> 6) & 0x03
    if version != 2:
        return None
    csrc_count = b0 & 0x0F
    has_ext = bool(b0 & 0x10)
    pt = b1 & 0x7F
    if pt != 97:
        return None

    pos = 12 + csrc_count * 4
    if has_ext:
        if pos + 4 > len(data):
            return None
        _, ext_words = struct.unpack("!HH", data[pos : pos + 4])
        pos += 4 + ext_words * 4
    if pos >= len(data):
        return None

    # MIDI Command Section Header
    h0 = data[pos]
    long_hdr = bool(h0 & 0x80)
    z_flag = bool(h0 & 0x20)
    if long_hdr:
        if pos + 2 > len(data):
            return None
        mlen = ((h0 & 0x0F) << 8) | data[pos + 1]
        pos += 2
    else:
        mlen = h0 & 0x0F
        pos += 1

    end = min(len(data), pos + mlen)
    cmd_bytes = data[pos:end]
    if not cmd_bytes:
        return {"seq": seq, "timestamp": ts, "ssrc": ssrc, "messages": []}

    messages: list[bytes] = []
    i = 0
    running_status = 0
    first = True
    while i < len(cmd_bytes):
        if not first or z_flag:
            _, i = _read_vlq(cmd_bytes, i)
        first = False
        if i >= len(cmd_bytes):
            break
        b = cmd_bytes[i]
        if b >= 0xF8:
            i += 1
            continue
        if b == 0xF0:
            # Skip SysEx up to 0xF7 or end
            end_sx = cmd_bytes.find(b"\xF7", i + 1)
            i = (end_sx + 1) if end_sx >= 0 else len(cmd_bytes)
            continue
        if b >= 0x80:
            status = b
            i += 1
            if status < 0xF0:
                running_status = status
        else:
            status = running_status
            if not status:
                i += 1
                continue
        need = expected_midi_data_len(status)
        if need == 0:
            continue
        if i + need > len(cmd_bytes):
            break
        messages.append(bytes([status]) + cmd_bytes[i : i + need])
        i += need

    return {"seq": seq, "timestamp": ts, "ssrc": ssrc, "messages": messages}


# ======================================================================
# MDNS / AVAHI DISCOVERY FOR LAN RTP-MIDI PEERS
# ======================================================================


def discover_rtpmidi_peers(timeout: float = 2.0) -> list[dict[str, Any]]:
    """Discover LAN AppleMIDI/RTP-MIDI peers advertising _apple-midi._udp via avahi-browse."""
    if not shutil.which("avahi-browse"):
        return []
    try:
        proc = subprocess.run(
            ["avahi-browse", "-r", "-p", "-t", "_apple-midi._udp"],
            capture_output=True,
            text=True,
            timeout=max(1.0, min(timeout + 1.5, 8.0)),
            check=False,
        )
    except Exception:
        return []

    found: dict[tuple[str, int], dict[str, Any]] = {}
    for line in proc.stdout.splitlines():
        if not line.startswith("="):
            continue
        parts = line.split(";")
        if len(parts) < 9:
            continue
        proto = parts[2]
        name = unescape_avahi(parts[3])
        hostname = unescape_avahi(parts[6])
        ip = parts[7]
        try:
            port = int(parts[8])
        except ValueError:
            continue
        if proto != "IPv4" and (ip, port) in found:
            continue
        key = (ip, port)
        found[key] = {
            "name": name,
            "hostname": hostname,
            "ip": ip,
            "port": port,
            "protocol": proto,
            "service": "_apple-midi._udp",
        }
    return sorted(found.values(), key=lambda x: (x["name"].lower(), x["ip"]))


# ======================================================================
# WIRELESS MIDI BRIDGE ENGINE
# ======================================================================


class WirelessMidiBridge:
    """In-process & standalone RTP-MIDI (RFC 6295) + Raw UDP Wireless MIDI bridge."""

    def __init__(
        self,
        session_name: str = DEFAULT_SESSION_NAME,
        control_port: int = DEFAULT_CONTROL_PORT,
        udp_port: int = DEFAULT_UDP_PORT,
        config_path: Path = CONFIG_PATH,
        enable_mdns: bool = True,
    ) -> None:
        self.session_name = session_name
        self.control_port = int(control_port)
        self.data_port = self.control_port + 1
        self.udp_port = int(udp_port)
        self.config_path = config_path
        self.enable_mdns = enable_mdns

        self.ssrc = random.randint(0x10000000, 0xFFFFFFFE)
        self._seq = random.randint(1, 30000)
        self._lock = threading.RLock()
        self._stop_ev = threading.Event()
        self._running = False

        self._ctrl_sock: socket.socket | None = None
        self._data_sock: socket.socket | None = None
        self._udp_sock: socket.socket | None = None
        self._io_thread: threading.Thread | None = None
        self._maint_thread: threading.Thread | None = None
        self._avahi_proc: subprocess.Popen[bytes] | None = None

        # Active RTP-MIDI peers keyed by remote SSRC
        self._rtp_peers: dict[int, dict[str, Any]] = {}
        # Pending outbound invitations keyed by initiator_token -> {"host":..., "control_port":..., "data_port":..., "stage": "ctrl"|"data", "ts":...}
        self._pending_out: dict[int, dict[str, Any]] = {}
        # Raw UDP MIDI peers keyed by "ip:port"
        self._udp_peers: dict[str, dict[str, Any]] = {}

        # Telemetry & recent event ring buffer
        self._started_at: float = 0.0
        self._rx_total: int = 0
        self._tx_total: int = 0
        self._recent_events: list[dict[str, Any]] = []
        self._last_error: str = ""

        # Inbound MIDI subscribers: cb(raw_midi_bytes, source_meta)
        self._callbacks: list[Callable[[bytes, dict[str, Any]], None]] = []

        # Settings loaded from disk
        self.echo_to_host_midi: bool = True
        self.saved_peers: list[dict[str, Any]] = []
        self._load_config()

    # ---------------- Config Persistence ----------------

    def _load_config(self) -> None:
        if not self.config_path.is_file():
            return
        try:
            cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
            if cfg.get("session_name"):
                self.session_name = str(cfg["session_name"])[:63]
            if "echo_to_host_midi" in cfg:
                self.echo_to_host_midi = bool(cfg["echo_to_host_midi"])
            if isinstance(cfg.get("saved_peers"), list):
                self.saved_peers = cfg["saved_peers"][:24]
        except Exception:
            pass

    def _save_config(self) -> None:
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "session_name": self.session_name,
                "control_port": self.control_port,
                "data_port": self.data_port,
                "udp_port": self.udp_port,
                "echo_to_host_midi": self.echo_to_host_midi,
                "saved_peers": self.saved_peers,
                "updated_at": time.time(),
            }
            tmp = self.config_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.replace(self.config_path)
        except Exception:
            pass

    def register_inbound_callback(self, cb: Callable[[bytes, dict[str, Any]], None]) -> None:
        with self._lock:
            if cb not in self._callbacks:
                self._callbacks.append(cb)

    # ---------------- Lifecycle ----------------

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._running:
                return {"ok": True, "already_running": True, "status": self.get_status()}
            self._stop_ev.clear()
            self._last_error = ""
            try:
                self._ctrl_sock = self._make_udp_socket(self.control_port)
                self._data_sock = self._make_udp_socket(self.data_port)
                self._udp_sock = self._make_udp_socket(self.udp_port)
            except Exception as exc:
                self._close_sockets()
                self._last_error = str(exc)
                return {"ok": False, "error": str(exc)}

            self._running = True
            self._started_at = time.time()
            self._io_thread = threading.Thread(target=self._io_loop, name="aios-wmidi-io", daemon=True)
            self._maint_thread = threading.Thread(target=self._maint_loop, name="aios-wmidi-maint", daemon=True)
            self._io_thread.start()
            self._maint_thread.start()
            if self.enable_mdns:
                self._start_mdns_publish()
            return {"ok": True, "status": self.get_status()}

    def stop(self) -> dict[str, Any]:
        with self._lock:
            if not self._running:
                return {"ok": True, "running": False}
            # Send BY to all active RTP-MIDI peers
            for ssrc, peer in list(self._rtp_peers.items()):
                try:
                    by_pkt = build_applemidi_invitation(CMD_END, int(peer.get("token", 0)), self.ssrc, self.session_name)
                    if self._ctrl_sock and peer.get("ctrl_addr"):
                        self._ctrl_sock.sendto(by_pkt, peer["ctrl_addr"])
                    if self._data_sock and peer.get("data_addr"):
                        self._data_sock.sendto(by_pkt, peer["data_addr"])
                except Exception:
                    pass
            self._stop_ev.set()
            self._running = False
            self._stop_mdns_publish()
            self._close_sockets()
            self._rtp_peers.clear()
            self._pending_out.clear()
        if self._io_thread and self._io_thread.is_alive():
            self._io_thread.join(timeout=1.5)
        if self._maint_thread and self._maint_thread.is_alive():
            self._maint_thread.join(timeout=1.5)
        return {"ok": True, "running": False}

    @staticmethod
    def _make_udp_socket(port: int) -> socket.socket:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("0.0.0.0", port))
        s.setblocking(False)
        return s

    def _close_sockets(self) -> None:
        for attr in ("_ctrl_sock", "_data_sock", "_udp_sock"):
            sock = getattr(self, attr, None)
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
                setattr(self, attr, None)

    def _start_mdns_publish(self) -> None:
        self._stop_mdns_publish()
        bin_path = shutil.which("avahi-publish-service") or shutil.which("avahi-publish")
        if not bin_path:
            return
        try:
            cmd = (
                [bin_path, "-s", self.session_name, "_apple-midi._udp", str(self.control_port)]
                if os.path.basename(bin_path) == "avahi-publish"
                else [bin_path, self.session_name, "_apple-midi._udp", str(self.control_port)]
            )
            self._avahi_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            self._avahi_proc = None

    def _stop_mdns_publish(self) -> None:
        proc = self._avahi_proc
        self._avahi_proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    # ---------------- Outbound Peer Management ----------------

    def connect_rtp_peer(self, host: str, port: int = 5004, name: str = "", save: bool = False) -> dict[str, Any]:
        """Initiate an RFC 6295 AppleMIDI session invitation to a remote peer."""
        host = host.strip()
        port = int(port or 5004)
        if not host:
            return {"ok": False, "error": "host required"}
        if not self._running:
            res = self.start()
            if not res.get("ok"):
                return res
        try:
            ip = socket.gethostbyname(host)
        except OSError as exc:
            return {"ok": False, "error": f"Cannot resolve {host}: {exc}"}

        token = random.randint(1, 0xFFFFFFFE)
        inv = build_applemidi_invitation(CMD_INVITATION, token, self.ssrc, self.session_name)
        with self._lock:
            self._pending_out[token] = {
                "host": host,
                "ip": ip,
                "name": name or host,
                "control_port": port,
                "data_port": port + 1,
                "stage": "ctrl",
                "ts": time.time(),
            }
            if save:
                entry = {"kind": "rtp", "host": host, "port": port, "name": name or host}
                if entry not in self.saved_peers:
                    self.saved_peers.append(entry)
                    self._save_config()
            if self._ctrl_sock:
                self._ctrl_sock.sendto(inv, (ip, port))
        return {"ok": True, "invited": {"host": host, "ip": ip, "control_port": port, "data_port": port + 1, "token": token}}

    def add_udp_peer(self, host: str, port: int = 5006, name: str = "", save: bool = False) -> dict[str, Any]:
        """Register a raw UDP wireless MIDI peer (e.g. Raspberry Pi Pico 2 W or ESP32-S3)."""
        host = host.strip()
        port = int(port or DEFAULT_UDP_PORT)
        if not host:
            return {"ok": False, "error": "host required"}
        try:
            ip = socket.gethostbyname(host)
        except OSError as exc:
            return {"ok": False, "error": f"Cannot resolve {host}: {exc}"}
        key = f"{ip}:{port}"
        now = time.time()
        with self._lock:
            self._udp_peers[key] = {
                "key": key,
                "name": (name or host)[:64],
                "ip": ip,
                "port": port,
                "connected_at": now,
                "last_seen": now,
                "rx_msgs": 0,
                "tx_msgs": 0,
                "meta": {},
            }
            if save:
                entry = {"kind": "udp", "host": host, "port": port, "name": name or host}
                if entry not in self.saved_peers:
                    self.saved_peers.append(entry)
                    self._save_config()
        return {"ok": True, "peer": self._udp_peers[key]}

    def disconnect_peer(self, peer_id: str) -> dict[str, Any]:
        """Disconnect an RTP-MIDI peer (by SSRC hex/int) or UDP peer (by ip:port)."""
        pid = str(peer_id or "").strip()
        with self._lock:
            if pid in self._udp_peers:
                self._udp_peers.pop(pid, None)
                return {"ok": True, "removed": pid, "kind": "udp"}
            try:
                ssrc = int(pid, 16) if pid.lower().startswith("0x") else int(pid)
            except ValueError:
                ssrc = -1
            peer = self._rtp_peers.pop(ssrc, None)
            if peer:
                by_pkt = build_applemidi_invitation(CMD_END, int(peer.get("token", 0)), self.ssrc, self.session_name)
                try:
                    if self._ctrl_sock and peer.get("ctrl_addr"):
                        self._ctrl_sock.sendto(by_pkt, peer["ctrl_addr"])
                    if self._data_sock and peer.get("data_addr"):
                        self._data_sock.sendto(by_pkt, peer["data_addr"])
                except Exception:
                    pass
                return {"ok": True, "removed": pid, "kind": "rtp"}
        return {"ok": False, "error": f"Peer not found: {pid}"}

    # ---------------- Broadcast MIDI Out ----------------

    def broadcast_midi(self, raw_midi: bytes, exclude_source: str = "") -> int:
        """Send MIDI 1.0 message(s) to all connected RTP-MIDI and Raw UDP peers. Returns peer count sent."""
        if not raw_midi or not self._running:
            return 0
        msgs = parse_raw_midi_bytes(raw_midi)
        if not msgs:
            return 0
        sent = 0
        with self._lock:
            # 1. RTP-MIDI peers
            if self._data_sock and self._rtp_peers:
                self._seq = (self._seq + 1) & 0xFFFF
                ts32 = midi_clock_10khz() & 0xFFFFFFFF
                pkt = build_rtpmidi_packet(self._seq, ts32, self.ssrc, msgs)
                for ssrc, peer in list(self._rtp_peers.items()):
                    if exclude_source == f"rtp:{ssrc}":
                        continue
                    addr = peer.get("data_addr")
                    if not addr or not peer.get("data_ready"):
                        continue
                    try:
                        self._data_sock.sendto(pkt, addr)
                        peer["tx_packets"] = int(peer.get("tx_packets", 0)) + 1
                        peer["tx_msgs"] = int(peer.get("tx_msgs", 0)) + len(msgs)
                        sent += 1
                    except OSError:
                        pass

            # 2. Raw UDP peers
            if self._udp_sock and self._udp_peers:
                joined = b"".join(msgs)
                for key, peer in list(self._udp_peers.items()):
                    if exclude_source == f"udp:{key}":
                        continue
                    try:
                        self._udp_sock.sendto(joined, (peer["ip"], int(peer["port"])))
                        peer["tx_msgs"] = int(peer.get("tx_msgs", 0)) + len(msgs)
                        sent += 1
                    except OSError:
                        pass

            if sent:
                self._tx_total += len(msgs)
        return sent

    def send_test_chord(self) -> dict[str, Any]:
        """Send a warm Cmaj9 roll to all connected wireless peers."""
        if not self._running:
            self.start()
        peer_count = len(self._rtp_peers) + len(self._udp_peers)

        def _roll() -> None:
            self.broadcast_midi(bytes([0xC0, 0]))
            self.broadcast_midi(bytes([0xB0, 64, 127]))
            chord = [48, 55, 60, 64, 67, 71, 74]
            for i, n in enumerate(chord):
                self.broadcast_midi(bytes([0x90, n, 58 + i * 5]))
                time.sleep(0.055)
            time.sleep(1.25)
            for n in chord:
                self.broadcast_midi(bytes([0x80, n, 0]))
            time.sleep(0.15)
            self.broadcast_midi(bytes([0xB0, 64, 0]))

        threading.Thread(target=_roll, daemon=True).start()
        return {"ok": True, "peers": peer_count, "chord": "Cmaj9"}

    def panic(self) -> dict[str, Any]:
        sent = 0
        for ch in (0, 1):
            sent = max(sent, self.broadcast_midi(bytes([0xB0 | ch, 64, 0, 0xB0 | ch, 123, 0, 0xB0 | ch, 120, 0])))
        return {"ok": True, "peers_notified": sent}

    # ---------------- I/O & Protocol Handling ----------------

    def _io_loop(self) -> None:
        while not self._stop_ev.is_set():
            socks = [s for s in (self._ctrl_sock, self._data_sock, self._udp_sock) if s is not None]
            if not socks:
                time.sleep(0.1)
                continue
            try:
                readable, _, _ = select.select(socks, [], [], 0.15)
            except (OSError, ValueError):
                time.sleep(0.05)
                continue
            for sock in readable:
                try:
                    data, addr = sock.recvfrom(4096)
                except OSError:
                    continue
                if not data:
                    continue
                if sock is self._ctrl_sock:
                    self._handle_rtp_control(data, addr, is_data_port=False)
                elif sock is self._data_sock:
                    self._handle_rtp_data(data, addr)
                elif sock is self._udp_sock:
                    self._handle_raw_udp(data, addr)

    def _handle_rtp_control(self, data: bytes, addr: tuple[str, int], *, is_data_port: bool) -> None:
        pkt = parse_applemidi_control(data)
        if not pkt:
            return
        cmd = pkt.get("cmd")
        now = time.time()
        sock = self._data_sock if is_data_port else self._ctrl_sock
        if sock is None:
            return

        if cmd == "IN":
            remote_ssrc = int(pkt["ssrc"])
            token = int(pkt["token"])
            name = str(pkt.get("name") or addr[0])[:64]
            with self._lock:
                peer = self._rtp_peers.setdefault(
                    remote_ssrc,
                    {
                        "ssrc": remote_ssrc,
                        "ssrc_hex": f"0x{remote_ssrc:08x}",
                        "name": name,
                        "ip": addr[0],
                        "ctrl_addr": None,
                        "data_addr": None,
                        "data_ready": False,
                        "token": token,
                        "direction": "inbound",
                        "connected_at": now,
                        "last_seen": now,
                        "rtt_ms": None,
                        "rx_packets": 0,
                        "tx_packets": 0,
                        "rx_msgs": 0,
                        "tx_msgs": 0,
                    },
                )
                peer["name"] = name or peer["name"]
                peer["ip"] = addr[0]
                peer["token"] = token
                peer["last_seen"] = now
                if is_data_port:
                    peer["data_addr"] = addr
                    peer["data_ready"] = True
                else:
                    peer["ctrl_addr"] = addr
            ok_pkt = build_applemidi_invitation(CMD_ACCEPT, token, self.ssrc, self.session_name)
            try:
                sock.sendto(ok_pkt, addr)
            except OSError:
                pass

        elif cmd == "OK":
            remote_ssrc = int(pkt["ssrc"])
            token = int(pkt["token"])
            name = str(pkt.get("name") or addr[0])[:64]
            with self._lock:
                pend = self._pending_out.get(token)
                peer = self._rtp_peers.setdefault(
                    remote_ssrc,
                    {
                        "ssrc": remote_ssrc,
                        "ssrc_hex": f"0x{remote_ssrc:08x}",
                        "name": name,
                        "ip": addr[0],
                        "ctrl_addr": None,
                        "data_addr": None,
                        "data_ready": False,
                        "token": token,
                        "direction": "outbound",
                        "connected_at": now,
                        "last_seen": now,
                        "rtt_ms": None,
                        "rx_packets": 0,
                        "tx_packets": 0,
                        "rx_msgs": 0,
                        "tx_msgs": 0,
                    },
                )
                peer["name"] = name or peer["name"]
                peer["last_seen"] = now
                if not is_data_port:
                    peer["ctrl_addr"] = addr
                    data_port = pend["data_port"] if pend else (addr[1] + 1)
                    if pend:
                        pend["stage"] = "data"
                    if self._data_sock:
                        inv2 = build_applemidi_invitation(CMD_INVITATION, token, self.ssrc, self.session_name)
                        try:
                            self._data_sock.sendto(inv2, (addr[0], data_port))
                        except OSError:
                            pass
                else:
                    peer["data_addr"] = addr
                    peer["data_ready"] = True
                    self._pending_out.pop(token, None)
                    # Kick off initial CK timestamp sync
                    if self._data_sock:
                        ck0 = build_applemidi_sync(self.ssrc, 0, midi_clock_10khz())
                        try:
                            self._data_sock.sendto(ck0, addr)
                        except OSError:
                            pass

        elif cmd in ("BY", "NO"):
            remote_ssrc = int(pkt.get("ssrc", 0))
            token = int(pkt.get("token", 0))
            with self._lock:
                self._rtp_peers.pop(remote_ssrc, None)
                self._pending_out.pop(token, None)

        elif cmd == "CK":
            remote_ssrc = int(pkt["ssrc"])
            count = int(pkt["count"])
            ts_now = midi_clock_10khz()
            with self._lock:
                peer = self._rtp_peers.get(remote_ssrc)
                if peer:
                    peer["last_seen"] = now
            if count == 0:
                reply = build_applemidi_sync(self.ssrc, 1, int(pkt["ts1"]), ts_now, 0)
                try:
                    sock.sendto(reply, addr)
                except OSError:
                    pass
            elif count == 1:
                rtt_ticks = (ts_now - int(pkt["ts1"])) & 0xFFFFFFFFFFFFFFFF
                with self._lock:
                    if peer:
                        peer["rtt_ms"] = round(rtt_ticks / 10.0, 2)
                reply = build_applemidi_sync(self.ssrc, 2, int(pkt["ts1"]), int(pkt["ts2"]), ts_now)
                try:
                    sock.sendto(reply, addr)
                except OSError:
                    pass
            elif count == 2:
                rtt_ticks = (int(pkt["ts3"]) - int(pkt["ts1"])) & 0xFFFFFFFFFFFFFFFF
                with self._lock:
                    if peer:
                        peer["rtt_ms"] = round(rtt_ticks / 10.0, 2)

        elif cmd == "RS":
            remote_ssrc = int(pkt.get("ssrc", 0))
            with self._lock:
                peer = self._rtp_peers.get(remote_ssrc)
                if peer:
                    peer["last_seen"] = now

    def _handle_rtp_data(self, data: bytes, addr: tuple[str, int]) -> None:
        if len(data) >= 2 and data[0] == 0xFF and data[1] == 0xFF:
            self._handle_rtp_control(data, addr, is_data_port=True)
            return
        parsed = parse_rtpmidi_packet(data)
        if not parsed:
            return
        remote_ssrc = int(parsed["ssrc"])
        seq = int(parsed["seq"])
        msgs = parsed["messages"]
        now = time.time()
        peer_name = addr[0]
        with self._lock:
            peer = self._rtp_peers.get(remote_ssrc)
            if peer:
                peer["last_seen"] = now
                peer["rx_packets"] = int(peer.get("rx_packets", 0)) + 1
                peer["rx_msgs"] = int(peer.get("rx_msgs", 0)) + len(msgs)
                peer_name = str(peer.get("name") or addr[0])
        if msgs:
            source_meta = {
                "transport": "rtp-midi",
                "source_id": f"rtp:{remote_ssrc}",
                "peer": peer_name,
                "ip": addr[0],
                "port": addr[1],
            }
            self._dispatch_inbound(msgs, source_meta)
        # Send receiver feedback (RS) on control port if known
        if peer and peer.get("ctrl_addr") and self._ctrl_sock:
            try:
                self._ctrl_sock.sendto(build_applemidi_feedback(self.ssrc, seq), peer["ctrl_addr"])
            except OSError:
                pass

    def _handle_raw_udp(self, data: bytes, addr: tuple[str, int]) -> None:
        now = time.time()
        key = f"{addr[0]}:{addr[1]}"
        # Support Pico 2 W / ESP32-S3 named hello heartbeat: b"AIOS-MIDI-HELLO:{...}"
        if data.startswith(b"AIOS-MIDI-HELLO:"):
            try:
                info = json.loads(data[len(b"AIOS-MIDI-HELLO:") :].decode("utf-8", errors="replace"))
            except Exception:
                info = {}
            with self._lock:
                peer = self._udp_peers.setdefault(
                    key,
                    {
                        "key": key,
                        "name": str(info.get("name") or f"UDP-{addr[0]}")[:64],
                        "ip": addr[0],
                        "port": addr[1],
                        "connected_at": now,
                        "last_seen": now,
                        "rx_msgs": 0,
                        "tx_msgs": 0,
                        "meta": {},
                    },
                )
                if info.get("name"):
                    peer["name"] = str(info["name"])[:64]
                peer["last_seen"] = now
                peer["meta"] = {k: v for k, v in info.items() if k != "name"}
            if self._udp_sock:
                ack = b"AIOS-MIDI-ACK:" + json.dumps({"ok": True, "session": self.session_name, "ts": int(now)}).encode("utf-8")
                try:
                    self._udp_sock.sendto(ack, addr)
                except OSError:
                    pass
            return

        msgs = parse_raw_midi_bytes(data)
        if not msgs:
            return
        with self._lock:
            peer = self._udp_peers.setdefault(
                key,
                {
                    "key": key,
                    "name": f"UDP-{addr[0]}",
                    "ip": addr[0],
                    "port": addr[1],
                    "connected_at": now,
                    "last_seen": now,
                    "rx_msgs": 0,
                    "tx_msgs": 0,
                    "meta": {},
                },
            )
            peer["last_seen"] = now
            peer["rx_msgs"] = int(peer.get("rx_msgs", 0)) + len(msgs)
            peer_name = str(peer["name"])
        source_meta = {
            "transport": "udp-midi",
            "source_id": f"udp:{key}",
            "peer": peer_name,
            "ip": addr[0],
            "port": addr[1],
        }
        self._dispatch_inbound(msgs, source_meta)

    def _dispatch_inbound(self, msgs: list[bytes], source_meta: dict[str, Any]) -> None:
        now = time.time()
        with self._lock:
            self._rx_total += len(msgs)
            cbs = list(self._callbacks)
            for m in msgs:
                ev = decode_midi_event(m)
                if ev:
                    ev["ts"] = round(now, 3)
                    ev["peer"] = source_meta.get("peer", "")
                    ev["transport"] = source_meta.get("transport", "")
                    self._recent_events.append(ev)
            self._recent_events = self._recent_events[-40:]
        for m in msgs:
            for cb in cbs:
                try:
                    cb(m, source_meta)
                except Exception:
                    pass

    def _maint_loop(self) -> None:
        while not self._stop_ev.wait(timeout=10.0):
            now = time.time()
            with self._lock:
                # Expire stale pending invitations (>20s)
                for tok, p in list(self._pending_out.items()):
                    if now - float(p.get("ts", 0)) > 20.0:
                        self._pending_out.pop(tok, None)
                # Periodic CK sync & stale peer reaping (>120s)
                for ssrc, peer in list(self._rtp_peers.items()):
                    if now - float(peer.get("last_seen", 0)) > 120.0:
                        self._rtp_peers.pop(ssrc, None)
                        continue
                    if peer.get("data_ready") and peer.get("data_addr") and self._data_sock:
                        try:
                            self._data_sock.sendto(build_applemidi_sync(self.ssrc, 0, midi_clock_10khz()), peer["data_addr"])
                        except OSError:
                            pass
                # Mark stale UDP peers (>180s) only if not in saved_peers
                saved_udp = {f"{p.get('host')}:{p.get('port')}" for p in self.saved_peers if p.get("kind") == "udp"}
                for key, peer in list(self._udp_peers.items()):
                    if key not in saved_udp and now - float(peer.get("last_seen", 0)) > 180.0:
                        self._udp_peers.pop(key, None)

    # ---------------- Status Snapshot ----------------

    def get_status(self, include_discovery: bool = False) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            rtp_list = [
                {
                    "id": p["ssrc_hex"],
                    "ssrc": p["ssrc"],
                    "name": p["name"],
                    "ip": p["ip"],
                    "ctrl_port": p["ctrl_addr"][1] if p.get("ctrl_addr") else None,
                    "data_port": p["data_addr"][1] if p.get("data_addr") else None,
                    "ready": bool(p.get("data_ready")),
                    "direction": p.get("direction", "inbound"),
                    "rtt_ms": p.get("rtt_ms"),
                    "rx_msgs": p.get("rx_msgs", 0),
                    "tx_msgs": p.get("tx_msgs", 0),
                    "age_sec": round(now - float(p.get("last_seen", now)), 1),
                }
                for p in self._rtp_peers.values()
            ]
            udp_list = [
                {
                    "id": p["key"],
                    "name": p["name"],
                    "ip": p["ip"],
                    "port": p["port"],
                    "rx_msgs": p.get("rx_msgs", 0),
                    "tx_msgs": p.get("tx_msgs", 0),
                    "meta": p.get("meta") or {},
                    "age_sec": round(now - float(p.get("last_seen", now)), 1),
                }
                for p in self._udp_peers.values()
            ]
            out: dict[str, Any] = {
                "ok": True,
                "running": self._running,
                "session_name": self.session_name,
                "ssrc_hex": f"0x{self.ssrc:08x}",
                "control_port": self.control_port,
                "data_port": self.data_port,
                "udp_port": self.udp_port,
                "mdns_advertising": bool(self._avahi_proc and self._avahi_proc.poll() is None),
                "uptime_sec": round(now - self._started_at, 1) if self._running and self._started_at else 0.0,
                "echo_to_host_midi": self.echo_to_host_midi,
                "rtp_peers": rtp_list,
                "udp_peers": udp_list,
                "peer_count": len(rtp_list) + len(udp_list),
                "saved_peers": list(self.saved_peers),
                "rx_total": self._rx_total,
                "tx_total": self._tx_total,
                "recent_events": list(self._recent_events[-15:]),
                "last_error": self._last_error,
            }
        if include_discovery:
            out["discovered_lan_peers"] = discover_rtpmidi_peers(timeout=2.0)
        return out


_BRIDGE: WirelessMidiBridge | None = None
_BRIDGE_LOCK = threading.Lock()


def get_bridge(auto_start: bool = False) -> WirelessMidiBridge:
    global _BRIDGE
    with _BRIDGE_LOCK:
        if _BRIDGE is None:
            _BRIDGE = WirelessMidiBridge()
        if auto_start and not _BRIDGE._running:
            _BRIDGE.start()
        return _BRIDGE


def main() -> int:
    ap = argparse.ArgumentParser(description="AI_OS Wireless MIDI Bridge (RTP-MIDI RFC 6295 + Raw UDP)")
    ap.add_argument("--serve", action="store_true", help="Run standalone Wireless MIDI bridge foreground loop")
    ap.add_argument("--discover", action="store_true", help="Discover LAN _apple-midi._udp peers and print JSON")
    ap.add_argument("--name", default=DEFAULT_SESSION_NAME, help="mDNS / AppleMIDI session name")
    ap.add_argument("--port", type=int, default=DEFAULT_CONTROL_PORT, help="RTP-MIDI control port (default: 5004)")
    ap.add_argument("--udp-port", type=int, default=DEFAULT_UDP_PORT, help="Raw UDP MIDI port (default: 5006)")
    ap.add_argument("--connect", default="", help="Optional peer host:port to invite on startup")
    ap.add_argument("--no-mdns", action="store_true", help="Disable avahi-publish advertisement")
    args = ap.parse_args()

    if args.discover:
        print(json.dumps({"ok": True, "peers": discover_rtpmidi_peers()}, indent=2))
        return 0

    bridge = WirelessMidiBridge(
        session_name=args.name,
        control_port=args.port,
        udp_port=args.udp_port,
        enable_mdns=not args.no_mdns,
    )
    res = bridge.start()
    if not res.get("ok"):
        print(json.dumps(res, indent=2), file=sys.stderr)
        return 1
    if args.connect:
        h, _, p = args.connect.partition(":")
        print(json.dumps(bridge.connect_rtp_peer(h, int(p or 5004)), indent=2), flush=True)
    print(f"[wireless-midi] Listening RTP-MIDI UDP :{bridge.control_port}/:{bridge.data_port} & Raw UDP :{bridge.udp_port} ({bridge.session_name})", flush=True)
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        bridge.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
