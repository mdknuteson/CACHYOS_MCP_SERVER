#!/usr/bin/env python3
"""
aios_home_orchestrator.py - Google Home Matter Interface & Smart Home Orchestrator for AI_OS (cachyos).

Capabilities (zero extra pip dependencies — pure Python 3 stdlib):
  1. Live LAN Fabric Discovery (via Avahi mDNS/DNS-SD):
     - Google Cast / Nest Displays, Speakers & Speaker Groups (_googlecast._tcp, _googlezone._tcp)
     - Matter Operational Nodes (_matter._tcp) & Commissionable Devices (_matterc._tcp)
     - Thread Border Routers (_meshcop._udp, _trel._udp)
     - Local Nest/Cast :8008/setup/eureka_info enrichment
  2. Native Local Google Cast v2 Controller (TLS :8009 / dynamic group ports, minimal wire protobuf):
     - Live receiver status (volume, mute, active app)
     - Set volume / mute / stop active app
     - Cast local audio URLs & live Kokoro Neural TTS voice announcements (zero cloud audio!)
  3. Matter Interface Layer:
     - Matter Manual Pairing Code (11-digit & 21-digit) parser + Verhoeff checksum validator
     - Matter QR Code (MT:...) Base-38 payload decoder (VID, PID, Discriminator, Passcode, Rendezvous)
     - Optional Matter Controller / Home Assistant / Google SDM / chip-tool command bridge
  4. Google Home Orchestrator:
     - Persistent multi-step Scenes & Routines (Cast volume/mute/speak/media/stop, Matter commands,
       Wireless MIDI / Roland Piano actions, delays, local webhooks)
     - Optional MIDI-to-Home Trigger Rules (control home scenes from Roland KR-177 or Wireless MIDI!)
     - AI Natural Language Orchestrator via aios-router (:8099) with dry-run & execute modes
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

AI_OS_DIR = Path("/home/mknuteson/AI_OS")
if str(AI_OS_DIR) not in sys.path:
    sys.path.insert(0, str(AI_OS_DIR))

from aios_wireless_midi import unescape_avahi  # noqa: E402

STATE_PATH = Path(os.environ.get("AIOS_HOME_STATE", "/mnt/nvme-fast/scratch/home_orchestrator.json"))
TTS_CLIPS_DIR = Path(os.environ.get("AIOS_HOME_TTS_DIR", "/mnt/nvme-fast/scratch/home_tts_clips"))
ROUTER_CHAT_URL = os.environ.get("AIOS_ROUTER_URL", "http://127.0.0.1:8099") + "/v1/chat/completions"
COCKPIT_PORT = int(os.environ.get("AIOS_COCKPIT_PORT", "8100"))
DEFAULT_MEDIA_RECEIVER_APP = "CC1AD845"

# ======================================================================
# MATTER VERHOEFF CHECKSUM, MANUAL CODE & QR (MT:) BASE-38 DECODER
# ======================================================================

_VERHOEFF_D = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 2, 3, 4, 0, 6, 7, 8, 9, 5),
    (2, 3, 4, 0, 1, 7, 8, 9, 5, 6),
    (3, 4, 0, 1, 2, 8, 9, 5, 6, 7),
    (4, 0, 1, 2, 3, 9, 5, 6, 7, 8),
    (5, 9, 8, 7, 6, 0, 4, 3, 2, 1),
    (6, 5, 9, 8, 7, 1, 0, 4, 3, 2),
    (7, 6, 5, 9, 8, 2, 1, 0, 4, 3),
    (8, 7, 6, 5, 9, 3, 2, 1, 0, 4),
    (9, 8, 7, 6, 5, 4, 3, 2, 1, 0),
)
_VERHOEFF_P = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 5, 7, 6, 2, 8, 3, 0, 9, 4),
    (5, 8, 0, 3, 7, 9, 6, 1, 4, 2),
    (8, 9, 1, 6, 0, 4, 3, 5, 2, 7),
    (9, 4, 5, 3, 1, 2, 6, 8, 7, 0),
    (4, 2, 8, 6, 5, 7, 3, 9, 0, 1),
    (2, 7, 9, 3, 8, 0, 6, 4, 1, 5),
    (7, 0, 4, 6, 9, 1, 3, 2, 5, 8),
)
_VERHOEFF_INV = (0, 4, 3, 2, 1, 5, 6, 7, 8, 9)
_BASE38_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ-."
_BASE38_MAP = {ch: idx for idx, ch in enumerate(_BASE38_CHARS)}


def verhoeff_checksum_digit(digits: str) -> int:
    """Compute the Verhoeff check digit for a string of decimal digits (without check digit)."""
    c = 0
    for i, ch in enumerate(reversed(digits), start=1):
        c = _VERHOEFF_D[c][_VERHOEFF_P[i % 8][int(ch)]]
    return _VERHOEFF_INV[c]


def verhoeff_validate(full_digits: str) -> bool:
    if not full_digits or not full_digits.isdigit():
        return False
    c = 0
    for i, ch in enumerate(reversed(full_digits)):
        c = _VERHOEFF_D[c][_VERHOEFF_P[i % 8][int(ch)]]
    return c == 0


def _decode_base38(s: str) -> bytes:
    """Decode Matter Base-38 string (3 chars -> 16 bits, 2 chars -> 8 bits, 5 chars -> 24 bits)."""
    out = bytearray()
    i = 0
    n = len(s)
    while i < n:
        rem = n - i
        if rem >= 5:
            chunk_len, byte_len = 5, 3
        elif rem >= 4:
            chunk_len, byte_len = 4, 2
        elif rem == 3:
            chunk_len, byte_len = 3, 2
        elif rem == 2:
            chunk_len, byte_len = 2, 1
        else:
            raise ValueError("Invalid Base-38 trailing length")
        val = 0
        mult = 1
        for ch in s[i : i + chunk_len]:
            if ch not in _BASE38_MAP:
                raise ValueError(f"Invalid Base-38 character: {ch!r}")
            val += _BASE38_MAP[ch] * mult
            mult *= 38
        for b_idx in range(byte_len):
            out.append((val >> (8 * b_idx)) & 0xFF)
        i += chunk_len
    return bytes(out)


def decode_matter_setup_code(code: str) -> dict[str, Any]:
    """Decode a Matter QR code ('MT:...') or 11/21-digit manual pairing code."""
    raw = str(code or "").strip()
    if not raw:
        return {"ok": False, "error": "Empty Matter setup code"}

    # QR Code: MT:...
    if raw.upper().startswith("MT:"):
        body = raw[3:].strip().upper()
        try:
            payload = _decode_base38(body)
        except Exception as exc:
            return {"ok": False, "error": f"Base-38 decode failed: {exc}"}
        if len(payload) < 11:
            return {"ok": False, "error": "Matter QR payload too short (<11 bytes)"}
        bits = int.from_bytes(payload[:11], "little")
        version = bits & 0x07
        vendor_id = (bits >> 3) & 0xFFFF
        product_id = (bits >> 19) & 0xFFFF
        custom_flow = (bits >> 35) & 0x03
        discovery_caps = (bits >> 37) & 0xFF
        discriminator = (bits >> 45) & 0x0FFF
        passcode = (bits >> 57) & 0x07FFFFFF
        caps = []
        if discovery_caps & 0x01:
            caps.append("SoftAP")
        if discovery_caps & 0x02:
            caps.append("BLE")
        if discovery_caps & 0x04:
            caps.append("OnNetwork")
        return {
            "ok": True,
            "kind": "qr",
            "version": version,
            "vendor_id": vendor_id,
            "vendor_id_hex": f"0x{vendor_id:04X}",
            "product_id": product_id,
            "product_id_hex": f"0x{product_id:04X}",
            "custom_flow": custom_flow,
            "discovery_capabilities": caps,
            "discriminator": discriminator,
            "short_discriminator": (discriminator >> 8) & 0x0F,
            "passcode": passcode,
        }

    # Manual Pairing Code: 11 or 21 digits (ignoring dashes/spaces)
    digits = re.sub(r"[\s-]+", "", raw)
    if not digits.isdigit() or len(digits) not in (11, 21):
        return {"ok": False, "error": "Expected Matter QR ('MT:...') or 11/21-digit manual code"}

    checksum_ok = verhoeff_validate(digits)
    c1 = int(digits[0])
    c2 = int(digits[1:6])
    c3 = int(digits[6:10])
    vid_pid_present = bool((c1 >> 2) & 0x01)
    short_disc = ((c1 & 0x03) << 2) | ((c2 >> 14) & 0x03)
    passcode = (c2 & 0x3FFF) | ((c3 & 0x1FFF) << 14)

    res: dict[str, Any] = {
        "ok": True,
        "kind": "manual",
        "length": len(digits),
        "checksum_valid": checksum_ok,
        "vid_pid_present": vid_pid_present,
        "short_discriminator": short_disc,
        "passcode": passcode,
        "formatted": (
            f"{digits[:4]}-{digits[4:7]}-{digits[7:11]}"
            if len(digits) == 11
            else f"{digits[:4]}-{digits[4:7]}-{digits[7:11]}-{digits[11:16]}-{digits[16:21]}"
        ),
    }
    if len(digits) == 21:
        vid = int(digits[10:15])
        pid = int(digits[15:20])
        res["vendor_id"] = vid
        res["vendor_id_hex"] = f"0x{vid:04X}"
        res["product_id"] = pid
        res["product_id_hex"] = f"0x{pid:04X}"
    return res


# ======================================================================
# PURE-PYTHON GOOGLE CAST V2 PROTOCOL (MINIMAL PROTOBUF + TLS)
# ======================================================================


def _pb_varint(val: int) -> bytes:
    out = bytearray()
    v = int(val) & 0xFFFFFFFFFFFFFFFF
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_str(field_num: int, text: str) -> bytes:
    raw = text.encode("utf-8")
    return _pb_varint((field_num << 3) | 2) + _pb_varint(len(raw)) + raw


def encode_cast_message(
    source_id: str,
    destination_id: str,
    namespace: str,
    payload: dict[str, Any] | str,
) -> bytes:
    """Encode an extensions.api.cast_channel.CastMessage with 4-byte length prefix."""
    payload_str = payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":"))
    msg = (
        _pb_varint((1 << 3) | 0) + _pb_varint(0)  # protocol_version = CASTV2_1_0 (0)
        + _pb_str(2, source_id)
        + _pb_str(3, destination_id)
        + _pb_str(4, namespace)
        + _pb_varint((5 << 3) | 0) + _pb_varint(0)  # payload_type = STRING (0)
        + _pb_str(6, payload_str)
    )
    return struct.pack("!I", len(msg)) + msg


def decode_cast_message(raw: bytes) -> dict[str, Any]:
    """Decode a wire CastMessage protobuf (without 4-byte length prefix)."""
    pos = 0
    n = len(raw)
    out: dict[str, Any] = {}

    def read_varint() -> int:
        nonlocal pos
        res = 0
        shift = 0
        while pos < n:
            b = raw[pos]
            pos += 1
            res |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        return res

    while pos < n:
        tag = read_varint()
        field = tag >> 3
        wire = tag & 0x07
        if wire == 0:
            val = read_varint()
            if field == 1:
                out["protocol_version"] = val
            elif field == 5:
                out["payload_type"] = val
        elif wire == 2:
            ln = read_varint()
            chunk = raw[pos : pos + ln]
            pos += ln
            if field == 2:
                out["source_id"] = chunk.decode("utf-8", errors="replace")
            elif field == 3:
                out["destination_id"] = chunk.decode("utf-8", errors="replace")
            elif field == 4:
                out["namespace"] = chunk.decode("utf-8", errors="replace")
            elif field == 6:
                txt = chunk.decode("utf-8", errors="replace")
                out["payload_utf8"] = txt
                try:
                    out["payload"] = json.loads(txt)
                except Exception:
                    pass
            elif field == 7:
                out["payload_binary"] = chunk
        elif wire == 5:
            pos += 4
        elif wire == 1:
            pos += 8
        else:
            break
    return out


class CastV2Session:
    """Short-lived synchronous Google Cast v2 TLS client for local LAN speakers/displays/groups."""

    NS_CONN = "urn:x-cast:com.google.cast.tp.connection"
    NS_HEARTBEAT = "urn:x-cast:com.google.cast.tp.heartbeat"
    NS_RECEIVER = "urn:x-cast:com.google.cast.receiver"
    NS_MEDIA = "urn:x-cast:com.google.cast.media"

    def __init__(self, host: str, port: int = 8009, timeout: float = 5.0) -> None:
        self.host = host
        self.port = int(port or 8009)
        self.timeout = timeout
        self.source_id = f"sender-aios-{secrets.token_hex(3)}"
        self._req_id = 0
        self._sock: ssl.SSLSocket | None = None

    def __enter__(self) -> "CastV2Session":
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        raw = socket.create_connection((self.host, self.port), timeout=self.timeout)
        self._sock = ctx.wrap_socket(raw, server_hostname=self.host)
        self._sock.settimeout(self.timeout)
        self.send("receiver-0", self.NS_CONN, {"type": "CONNECT"})
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self._sock:
            try:
                self.send("receiver-0", self.NS_CONN, {"type": "CLOSE"})
            except Exception:
                pass
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

    def next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def send(self, dest: str, namespace: str, payload: dict[str, Any]) -> None:
        if not self._sock:
            raise RuntimeError("Cast socket not connected")
        self._sock.sendall(encode_cast_message(self.source_id, dest, namespace, payload))

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        buf = bytearray()
        while len(buf) < n:
            chunk = self._sock.recv(n - len(buf))
            if not chunk:
                raise EOFError("Cast device closed connection")
            buf.extend(chunk)
        return bytes(buf)

    def recv(self) -> dict[str, Any]:
        hdr = self._recv_exact(4)
        (length,) = struct.unpack("!I", hdr)
        if length <= 0 or length > 2_000_000:
            raise ValueError(f"Invalid Cast frame length: {length}")
        msg = decode_cast_message(self._recv_exact(length))
        # Auto-respond to heartbeat PINGs
        if msg.get("namespace") == self.NS_HEARTBEAT and (msg.get("payload") or {}).get("type") == "PING":
            try:
                self.send("receiver-0", self.NS_HEARTBEAT, {"type": "PONG"})
            except Exception:
                pass
        return msg

    def request(self, dest: str, namespace: str, payload: dict[str, Any], expect_types: tuple[str, ...], wait_sec: float = 4.0) -> dict[str, Any]:
        rid = self.next_id()
        body = dict(payload)
        body["requestId"] = rid
        self.send(dest, namespace, body)
        deadline = time.monotonic() + wait_sec
        last_msg: dict[str, Any] = {}
        while time.monotonic() < deadline:
            try:
                msg = self.recv()
            except socket.timeout:
                break
            p = msg.get("payload") or {}
            if not isinstance(p, dict):
                continue
            last_msg = p
            ptype = str(p.get("type") or "")
            if ptype in expect_types and (p.get("requestId") in (None, rid) or rid == p.get("requestId")):
                return p
            if ptype in ("INVALID_REQUEST", "LOAD_FAILED", "LAUNCH_ERROR"):
                return p
        return last_msg


def cast_get_status(host: str, port: int = 8009, timeout: float = 4.0) -> dict[str, Any]:
    with CastV2Session(host, port, timeout=timeout) as sess:
        resp = sess.request("receiver-0", sess.NS_RECEIVER, {"type": "GET_STATUS"}, ("RECEIVER_STATUS",))
    st = resp.get("status") or {}
    vol = st.get("volume") or {}
    apps = [
        {
            "app_id": a.get("appId"),
            "name": a.get("displayName"),
            "status_text": a.get("statusText"),
            "session_id": a.get("sessionId"),
            "transport_id": a.get("transportId"),
            "is_idle": bool(a.get("isIdleScreen", False)),
        }
        for a in (st.get("applications") or [])
    ]
    return {
        "ok": True,
        "host": host,
        "port": port,
        "volume": round(float(vol.get("level", 0.0)), 3) if "level" in vol else None,
        "volume_pct": int(round(float(vol.get("level", 0.0)) * 100)) if "level" in vol else None,
        "muted": bool(vol.get("muted", False)) if "muted" in vol else None,
        "is_active_input": st.get("isActiveInput"),
        "is_standby": st.get("isStandBy"),
        "applications": apps,
    }


def cast_set_volume(host: str, port: int = 8009, level: float | None = None, muted: bool | None = None, timeout: float = 4.0) -> dict[str, Any]:
    vol_obj: dict[str, Any] = {}
    if level is not None:
        lv = float(level)
        if lv > 1.0:
            lv = lv / 100.0
        vol_obj["level"] = max(0.0, min(1.0, round(lv, 3)))
    if muted is not None:
        vol_obj["muted"] = bool(muted)
    if not vol_obj:
        return {"ok": False, "error": "Provide level (0..1 or 0..100) and/or muted"}
    with CastV2Session(host, port, timeout=timeout) as sess:
        resp = sess.request("receiver-0", sess.NS_RECEIVER, {"type": "SET_VOLUME", "volume": vol_obj}, ("RECEIVER_STATUS",))
    st = (resp.get("status") or {}).get("volume") or {}
    return {
        "ok": True,
        "host": host,
        "port": port,
        "volume": round(float(st.get("level", vol_obj.get("level", 0.0))), 3),
        "volume_pct": int(round(float(st.get("level", vol_obj.get("level", 0.0))) * 100)),
        "muted": bool(st.get("muted", vol_obj.get("muted", False))),
    }


def cast_stop(host: str, port: int = 8009, timeout: float = 4.0) -> dict[str, Any]:
    with CastV2Session(host, port, timeout=timeout) as sess:
        resp = sess.request("receiver-0", sess.NS_RECEIVER, {"type": "GET_STATUS"}, ("RECEIVER_STATUS",))
        apps = (resp.get("status") or {}).get("applications") or []
        stopped = []
        for app in apps:
            sid = app.get("sessionId")
            if sid and not app.get("isIdleScreen"):
                sess.request("receiver-0", sess.NS_RECEIVER, {"type": "STOP", "sessionId": sid}, ("RECEIVER_STATUS",), wait_sec=2.5)
                stopped.append(app.get("displayName") or sid)
    return {"ok": True, "host": host, "port": port, "stopped": stopped}


def cast_play_media(
    host: str,
    port: int,
    media_url: str,
    content_type: str = "audio/wav",
    title: str = "AI_OS Broadcast",
    timeout: float = 8.0,
) -> dict[str, Any]:
    with CastV2Session(host, port, timeout=timeout) as sess:
        launch = sess.request(
            "receiver-0",
            sess.NS_RECEIVER,
            {"type": "LAUNCH", "appId": DEFAULT_MEDIA_RECEIVER_APP},
            ("RECEIVER_STATUS",),
            wait_sec=6.0,
        )
        apps = (launch.get("status") or {}).get("applications") or []
        app = next((a for a in apps if a.get("appId") == DEFAULT_MEDIA_RECEIVER_APP), apps[0] if apps else None)
        if not app or not app.get("transportId"):
            return {"ok": False, "error": "Failed to launch Default Media Receiver", "raw": launch}
        tid = str(app["transportId"])
        sess.send(tid, sess.NS_CONN, {"type": "CONNECT"})
        load_resp = sess.request(
            tid,
            sess.NS_MEDIA,
            {
                "type": "LOAD",
                "autoplay": True,
                "currentTime": 0,
                "media": {
                    "contentId": media_url,
                    "streamType": "BUFFERED",
                    "contentType": content_type,
                    "metadata": {"metadataType": 0, "title": title},
                },
            },
            ("MEDIA_STATUS",),
            wait_sec=5.0,
        )
    ok = str(load_resp.get("type") or "") == "MEDIA_STATUS"
    return {
        "ok": ok,
        "host": host,
        "port": port,
        "media_url": media_url,
        "title": title,
        "response_type": load_resp.get("type"),
        "error": None if ok else str(load_resp.get("reason") or load_resp),
    }


# ======================================================================
# LIVE LAN DISCOVERY (GOOGLE CAST / MATTER / THREAD)
# ======================================================================


def _parse_txt_field(txt_raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in re.finditer(r'"([^"]*)"', txt_raw):
        item = unescape_avahi(m.group(1))
        if "=" in item:
            k, v = item.split("=", 1)
            out[k] = v
        elif item:
            out[item] = "1"
    return out


def _decode_cast_caps(ca_str: str) -> list[str]:
    try:
        ca = int(ca_str)
    except (TypeError, ValueError):
        return []
    caps = []
    if ca & 0x0001:
        caps.append("video_out")
    if ca & 0x0004:
        caps.append("audio_out")
    if ca & 0x0020:
        caps.append("multizone_group")
    if ca & 0x0800:
        caps.append("master_or_fixed_vol")
    return caps


def _probe_eureka_info(ip: str, timeout: float = 1.2) -> dict[str, Any]:
    """Quick local HTTP probe of Cast :8008/setup/eureka_info (safe public fields only)."""
    try:
        req = urllib.request.Request(f"http://{ip}:8008/setup/eureka_info", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            d = json.loads(resp.read().decode("utf-8", errors="replace"))
        return {
            "name": d.get("name"),
            "build_version": d.get("build_version"),
            "cast_build_revision": d.get("cast_build_revision"),
            "locale": d.get("locale"),
            "connected": d.get("connected"),
            "ethernet_connected": d.get("ethernet_connected"),
        }
    except Exception:
        return {}


def get_primary_lan_ip() -> str:
    """Return this workstation's primary LAN IPv4 address (e.g. 192.168.8.222)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.8.1", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "192.168.8.222"


def discover_home_fabric(probe_eureka: bool = False, timeout: float = 3.0) -> dict[str, Any]:
    """Scan local LAN mDNS/Avahi for Google Home Cast, Apple HomeKit/AirPlay, Matter nodes, and Thread routers."""
    cast_devices: dict[str, dict[str, Any]] = {}
    cast_groups: dict[str, dict[str, Any]] = {}
    matter_nodes: dict[str, dict[str, Any]] = {}
    matter_commissionable: dict[str, dict[str, Any]] = {}
    thread_routers: dict[str, dict[str, Any]] = {}
    apple_home_devices: dict[str, dict[str, Any]] = {}
    airplay_devices: dict[str, dict[str, Any]] = {}

    if not shutil.which("avahi-browse"):
        return {
            "ok": False,
            "error": "avahi-browse not found in PATH",
            "cast_devices": [],
            "cast_groups": [],
            "matter_nodes": [],
            "matter_commissionable": [],
            "thread_routers": [],
            "apple_home_devices": [],
            "airplay_devices": [],
            "scanned_at": time.time(),
        }

    from concurrent.futures import ThreadPoolExecutor

    def _browse_type(svc: str) -> str:
        try:
            proc = subprocess.run(
                ["avahi-browse", "-r", "-p", "-t", svc],
                capture_output=True,
                text=True,
                timeout=max(2.0, min(timeout + 2.0, 8.0)),
                check=False,
            )
            return proc.stdout
        except Exception:
            return ""

    target_types = (
        "_googlecast._tcp",
        "_matter._tcp",
        "_matterc._udp",
        "_matterc._tcp",
        "_meshcop._udp",
        "_hap._tcp",
        "_hap._udp",
        "_airplay._tcp",
    )
    try:
        with ThreadPoolExecutor(max_workers=len(target_types)) as pool:
            stdout = "\n".join(pool.map(_browse_type, target_types))
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc),
            "cast_devices": [],
            "cast_groups": [],
            "matter_nodes": [],
            "matter_commissionable": [],
            "thread_routers": [],
            "apple_home_devices": [],
            "airplay_devices": [],
            "scanned_at": time.time(),
        }

    for line in stdout.splitlines():
        if not line.startswith("="):
            continue
        parts = line.split(";")
        if len(parts) < 10:
            continue
        proto = parts[2]
        svc_name = unescape_avahi(parts[3])
        svc_type = parts[4]
        hostname = unescape_avahi(parts[6])
        ip = parts[7]
        try:
            port = int(parts[8])
        except ValueError:
            continue
        txt = _parse_txt_field(";".join(parts[9:]))

        if svc_type == "_googlecast._tcp":
            dev_id = txt.get("id") or svc_name
            md = txt.get("md") or "Google Cast"
            fn = txt.get("fn") or svc_name
            is_group = "group" in md.lower() or svc_name.startswith("Google-Cast-Group-")
            target = cast_groups if is_group else cast_devices
            existing = target.get(dev_id)
            # Prefer IPv4 address for direct Cast v2 socket connections
            if existing and existing.get("protocol") == "IPv4" and proto != "IPv4":
                continue
            target[dev_id] = {
                "id": dev_id,
                "name": fn,
                "model": md,
                "kind": "cast_group" if is_group else "cast_device",
                "ip": ip,
                "port": port,
                "hostname": hostname,
                "protocol": proto,
                "capabilities": _decode_cast_caps(txt.get("ca", "")),
                "raw_service": svc_name,
            }

        elif svc_type == "_matter._tcp":
            fabric_id, _, node_id = svc_name.partition("-")
            existing = matter_nodes.get(svc_name)
            if existing and existing.get("protocol") == "IPv4" and proto != "IPv4":
                continue
            matter_nodes[svc_name] = {
                "id": svc_name,
                "fabric_id": fabric_id,
                "node_id": node_id or svc_name,
                "hostname": hostname,
                "ip": ip,
                "port": port,
                "protocol": proto,
                "txt": txt,
            }

        elif svc_type in ("_matterc._udp", "_matterc._tcp"):
            existing = matter_commissionable.get(svc_name)
            if existing and existing.get("protocol") == "IPv4" and proto != "IPv4":
                continue
            matter_commissionable[svc_name] = {
                "id": svc_name,
                "name": txt.get("DN") or svc_name,
                "discriminator": txt.get("D"),
                "vendor_product": txt.get("VP"),
                "device_type": txt.get("DT"),
                "pairing_hint": txt.get("PH"),
                "pairing_instruction": txt.get("PI"),
                "hostname": hostname,
                "ip": ip,
                "port": port,
                "protocol": proto,
                "transport": svc_type,
                "txt": txt,
            }

        elif svc_type == "_meshcop._udp":
            key = txt.get("nn") or svc_name
            existing = thread_routers.get(key)
            if existing and existing.get("protocol") == "IPv4" and proto != "IPv4":
                continue
            thread_routers[key] = {
                "id": svc_name,
                "network_name": txt.get("nn") or svc_name,
                "thread_version": txt.get("tv") or "",
                "vendor": txt.get("vn") or "",
                "model": txt.get("mn") or "",
                "hostname": hostname,
                "ip": ip,
                "port": port,
                "protocol": proto,
            }

        elif svc_type in ("_hap._tcp", "_hap._udp"):
            key = txt.get("id") or svc_name
            existing = apple_home_devices.get(key)
            if existing and existing.get("protocol") == "IPv4" and proto != "IPv4":
                continue
            sf = txt.get("sf", "")
            apple_home_devices[key] = {
                "id": key,
                "name": svc_name,
                "model": txt.get("md") or "HomeKit Accessory",
                "category_id": txt.get("ci") or "",
                "paired": sf == "0",
                "pairing_ready": sf == "1",
                "transport": svc_type,
                "hostname": hostname,
                "ip": ip,
                "port": port,
                "protocol": proto,
                "txt": txt,
            }

        elif svc_type == "_airplay._tcp":
            key = txt.get("deviceid") or svc_name
            existing = airplay_devices.get(key)
            if existing and existing.get("protocol") == "IPv4" and proto != "IPv4":
                continue
            airplay_devices[key] = {
                "id": key,
                "name": svc_name,
                "model": txt.get("model") or "Apple AirPlay",
                "os_version": txt.get("osvers") or "",
                "hostname": hostname,
                "ip": ip,
                "port": port,
                "protocol": proto,
            }

    if probe_eureka:
        for d in cast_devices.values():
            if d.get("protocol") == "IPv4":
                info = _probe_eureka_info(d["ip"])
                if info:
                    d["eureka"] = info

    return {
        "ok": True,
        "scanned_at": time.time(),
        "cast_devices": sorted(cast_devices.values(), key=lambda x: x["name"].lower()),
        "cast_groups": sorted(cast_groups.values(), key=lambda x: x["name"].lower()),
        "matter_nodes": sorted(matter_nodes.values(), key=lambda x: x["id"]),
        "matter_commissionable": sorted(matter_commissionable.values(), key=lambda x: x["name"].lower()),
        "thread_routers": sorted(thread_routers.values(), key=lambda x: x["network_name"].lower()),
        "apple_home_devices": sorted(apple_home_devices.values(), key=lambda x: x["name"].lower()),
        "airplay_devices": sorted(airplay_devices.values(), key=lambda x: x["name"].lower()),
    }


def list_bonjour_services(avahi_dir: Path = Path("/etc/avahi/services")) -> dict[str, Any]:
    """Return all locally published Avahi/Bonjour DNS-SD services and active subnet scope."""
    import xml.etree.ElementTree as ET

    services: list[dict[str, Any]] = []
    host = socket.gethostname()
    if avahi_dir.is_dir():
        for xml_path in sorted(avahi_dir.glob("*.service")):
            try:
                root = ET.fromstring(xml_path.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            name_el = root.find("name")
            raw_name = (name_el.text or xml_path.stem).strip() if name_el is not None else xml_path.stem
            disp_name = raw_name.replace("%h", host)
            for svc_el in root.findall("service"):
                stype = (svc_el.findtext("type") or "").strip()
                port_txt = (svc_el.findtext("port") or "0").strip()
                try:
                    port = int(port_txt)
                except ValueError:
                    port = 0
                txts: dict[str, str] = {}
                for t_el in svc_el.findall("txt-record"):
                    tval = (t_el.text or "").strip()
                    if "=" in tval:
                        k, v = tval.split("=", 1)
                        txts[k] = v
                    elif tval:
                        txts[tval] = "1"
                url = None
                if stype == "_http._tcp" and port:
                    path = txts.get("path", "/")
                    if not path.startswith("/"):
                        path = "/" + path
                    url = f"http://{host}.local:{port}{path}"
                services.append(
                    {
                        "file": xml_path.name,
                        "name": disp_name,
                        "type": stype,
                        "port": port,
                        "txt": txts,
                        "url": url,
                    }
                )
    return {
        "ok": True,
        "hostname": f"{host}.local",
        "lan_ip": get_primary_lan_ip(),
        "allowed_subnets": ["192.168.0.0/16", "fdba:bac3:3a9a:aa6a::/64", "fe80::/10", "100.64.0.0/10", "fd7a:115c:a1e0::/48"],
        "count": len(services),
        "services": services,
    }


# ======================================================================
# GOOGLE HOME MATTER INTERFACE & ORCHESTRATOR ENGINE
# ======================================================================


DEFAULT_SCENES: list[dict[str, Any]] = [
    {
        "id": "office-announce",
        "name": "Office Display Intercom",
        "description": "Speak a local Kokoro TTS greeting directly on Office Display.",
        "icon": "📣",
        "steps": [
            {"type": "cast_speak", "target": "Office Display", "text": "AI OS online. Mack at the console, standing by."},
        ],
    },
    {
        "id": "piano-lounge",
        "name": "Piano Lounge Mode",
        "description": "Set Office Display to 35%, announce lounge mode, and arm Night Jazz accompanist on Roland KR-177.",
        "icon": "🎹",
        "steps": [
            {"type": "cast_volume", "target": "Office Display", "level": 35, "muted": False},
            {"type": "midi_action", "action": "accomp", "enabled": True, "style": "night_jazz"},
            {"type": "cast_speak", "target": "Office Display", "text": "Piano lounge armed. Night jazz accompanist ready on the Roland."},
        ],
    },
    {
        "id": "quiet-house",
        "name": "Quiet House",
        "description": "Stop active media and lower volume to 20% on Office Display and Matthew Bedside Display.",
        "icon": "🌙",
        "steps": [
            {"type": "cast_stop", "target": "Office Display"},
            {"type": "cast_volume", "target": "Office Display", "level": 20},
            {"type": "cast_stop", "target": "Matthew Bedside Display"},
            {"type": "cast_volume", "target": "Matthew Bedside Display", "level": 20},
        ],
    },
    {
        "id": "all-house-chime",
        "name": "Remington Home Broadcast",
        "description": "Announce across the Remington Home All Cast speaker group.",
        "icon": "🏠",
        "steps": [
            {"type": "cast_speak", "target": "Remington Home All", "text": "Attention Remington Home. All systems nominal."},
        ],
    },
]

DEFAULT_MIDI_TRIGGERS: list[dict[str, Any]] = [
    {
        "id": "trig-cc16-lounge",
        "name": "MIDI CC 16 -> Piano Lounge Scene",
        "enabled": False,
        "match": {"type": "cc", "control": 16, "min_value": 64},
        "scene_id": "piano-lounge",
        "cooldown_sec": 10,
    },
    {
        "id": "trig-c8-quiet",
        "name": "Top Key C8 (Note 108, vel >= 100) -> Quiet House",
        "enabled": False,
        "match": {"type": "note_on", "note": 108, "min_value": 100},
        "scene_id": "quiet-house",
        "cooldown_sec": 15,
    },
]


class HomeOrchestrator:
    """Manages Google Home Cast control, Matter/Thread interface, Scenes, MIDI triggers & NL orchestration."""

    def __init__(self, state_path: Path = STATE_PATH, clips_dir: Path = TTS_CLIPS_DIR) -> None:
        self.state_path = state_path
        self.clips_dir = clips_dir
        self._lock = threading.RLock()
        self._discovery_cache: dict[str, Any] = {}
        self._discovery_ts: float = 0.0
        self._trigger_last_fired: dict[str, float] = {}
        self._state: dict[str, Any] = self._load_state()
        self.clips_dir.mkdir(parents=True, exist_ok=True)

    # ---------------- State Persistence ----------------

    def _load_state(self) -> dict[str, Any]:
        if self.state_path.is_file():
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data.setdefault("scenes", list(DEFAULT_SCENES))
                    data.setdefault("midi_triggers", list(DEFAULT_MIDI_TRIGGERS))
                    data.setdefault("history", [])
                    data.setdefault("matter_bookmarks", [])
                    return data
            except Exception:
                pass
        return {
            "version": 1,
            "scenes": [dict(s) for s in DEFAULT_SCENES],
            "midi_triggers": [dict(t) for t in DEFAULT_MIDI_TRIGGERS],
            "history": [],
            "matter_bookmarks": [],
        }

    def _save_state(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._state, indent=2), encoding="utf-8")
            tmp.replace(self.state_path)
        except Exception:
            pass

    def _record_history(self, kind: str, summary: str, ok: bool, details: Any = None) -> None:
        with self._lock:
            hist = self._state.setdefault("history", [])
            hist.insert(
                0,
                {
                    "ts": round(time.time(), 2),
                    "kind": kind,
                    "summary": summary[:160],
                    "ok": bool(ok),
                    "details": details,
                },
            )
            self._state["history"] = hist[:40]
            self._save_state()

    # ---------------- Connectors & Discovery ----------------

    def connector_status(self) -> dict[str, Any]:
        matter_url = os.environ.get("AIOS_MATTER_SERVER_URL", "").strip()
        ha_url = os.environ.get("AIOS_HA_URL", "").strip()
        ha_tok = bool(os.environ.get("AIOS_HA_TOKEN", "").strip())
        sdm_proj = bool(os.environ.get("AIOS_GOOGLE_SDM_PROJECT_ID", "").strip())
        sdm_tok = bool(os.environ.get("AIOS_GOOGLE_SDM_TOKEN", "").strip())
        chip_bin = shutil.which("chip-tool")
        return {
            "local_cast_v2": {"ready": True, "mode": "native-tls-protobuf"},
            "local_mdns_matter": {"ready": bool(shutil.which("avahi-browse")), "mode": "avahi-dns-sd"},
            "matter_server": {"configured": bool(matter_url), "url": matter_url or None},
            "home_assistant": {"configured": bool(ha_url and ha_tok), "url": ha_url or None},
            "google_sdm": {"configured": bool(sdm_proj and sdm_tok)},
            "chip_tool": {"installed": bool(chip_bin), "path": chip_bin},
        }

    def discover(self, force: bool = False, probe_eureka: bool = False) -> dict[str, Any]:
        with self._lock:
            if not force and self._discovery_cache and (time.time() - self._discovery_ts) < 20.0:
                return dict(self._discovery_cache)
        res = discover_home_fabric(probe_eureka=probe_eureka)
        with self._lock:
            self._discovery_cache = res
            self._discovery_ts = time.time()
        return dict(res)

    def resolve_cast_target(self, target: str) -> dict[str, Any] | None:
        """Resolve a Cast device/group by friendly name, ID, or explicit 'ip[:port]'."""
        t = str(target or "").strip()
        if not t:
            return None
        # Explicit ip or ip:port
        if re.match(r"^\d+\.\d+\.\d+\.\d+(?::\d+)?$", t):
            ip, _, p = t.partition(":")
            return {"id": t, "name": t, "ip": ip, "port": int(p or 8009), "kind": "explicit"}
        disc = self.discover(force=False)
        all_targets = list(disc.get("cast_devices") or []) + list(disc.get("cast_groups") or [])
        tl = t.lower()
        for item in all_targets:
            if item["id"].lower() == tl or item["name"].lower() == tl:
                return item
        for item in all_targets:
            if tl in item["name"].lower():
                return item
        # Retry once with fresh discovery
        disc = self.discover(force=True)
        all_targets = list(disc.get("cast_devices") or []) + list(disc.get("cast_groups") or [])
        for item in all_targets:
            if item["id"].lower() == tl or tl in item["name"].lower():
                return item
        return None

    # ---------------- Local Kokoro TTS Clip Serving ----------------

    def _prune_old_clips(self) -> None:
        cutoff = time.time() - 1800.0
        try:
            for p in self.clips_dir.glob("*.wav"):
                if p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
        except Exception:
            pass

    def synthesize_broadcast_clip(self, text: str, voice: str = "", speed: float = 0.96) -> dict[str, Any]:
        import aios_voice  # local neural Kokoro TTS

        self.clips_dir.mkdir(parents=True, exist_ok=True)
        self._prune_old_clips()
        wav_bytes, meta = aios_voice.synthesize_wav(text, voice=voice or aios_voice.DEFAULT_VOICE, speed=speed)
        clip_id = secrets.token_hex(12)
        fp = self.clips_dir / f"{clip_id}.wav"
        fp.write_bytes(wav_bytes)
        lan_ip = get_primary_lan_ip()
        url = f"http://{lan_ip}:{COCKPIT_PORT}/api/home/tts/{clip_id}.wav"
        return {"ok": True, "clip_id": clip_id, "path": str(fp), "url": url, "bytes": len(wav_bytes), "meta": meta}

    def get_tts_clip_path(self, clip_name: str) -> Path | None:
        if not re.match(r"^[a-f0-9]{16,32}\.wav$", clip_name or ""):
            return None
        fp = self.clips_dir / clip_name
        return fp if fp.is_file() else None

    # ---------------- Cast Control Wrappers ----------------

    def cast_action(self, action: str, target: str, **kwargs: Any) -> dict[str, Any]:
        resolved = self.resolve_cast_target(target)
        if not resolved:
            return {"ok": False, "error": f"Google Home / Cast target not found: {target!r}"}
        ip, port, name = resolved["ip"], int(resolved["port"]), resolved["name"]
        act = action.strip().lower()
        try:
            if act == "status":
                res = cast_get_status(ip, port)
                res["target_name"] = name
                return res
            if act == "volume":
                res = cast_set_volume(ip, port, level=kwargs.get("level"), muted=kwargs.get("muted"))
                res["target_name"] = name
                self._record_history("cast_volume", f"{name}: vol={res.get('volume_pct')}% muted={res.get('muted')}", True)
                return res
            if act == "stop":
                res = cast_stop(ip, port)
                res["target_name"] = name
                self._record_history("cast_stop", f"{name}: stopped {res.get('stopped')}", True)
                return res
            if act == "play_media":
                media_url = str(kwargs.get("url") or "").strip()
                if not media_url:
                    return {"ok": False, "error": "media url required"}
                res = cast_play_media(
                    ip,
                    port,
                    media_url=media_url,
                    content_type=str(kwargs.get("content_type") or "audio/wav"),
                    title=str(kwargs.get("title") or "AI_OS Audio"),
                )
                res["target_name"] = name
                self._record_history("cast_media", f"{name}: {res.get('title')}", bool(res.get("ok")))
                return res
            if act == "speak":
                text = str(kwargs.get("text") or "").strip()
                if not text:
                    return {"ok": False, "error": "text required for cast_speak"}
                clip = self.synthesize_broadcast_clip(
                    text,
                    voice=str(kwargs.get("voice") or ""),
                    speed=float(kwargs.get("speed") or 0.96),
                )
                res = cast_play_media(ip, port, media_url=clip["url"], content_type="audio/wav", title="AI_OS Intercom")
                res["target_name"] = name
                res["clip"] = {"clip_id": clip["clip_id"], "url": clip["url"], "bytes": clip["bytes"]}
                self._record_history("cast_speak", f"{name}: {text[:80]}", bool(res.get("ok")))
                return res
            return {"ok": False, "error": f"Unknown cast action: {act}"}
        except Exception as exc:
            self._record_history(f"cast_{act}", f"{name}: {exc}", False)
            return {"ok": False, "target_name": name, "host": ip, "port": port, "error": str(exc)}

    # ---------------- Matter Interface Actions ----------------

    def matter_decode(self, code: str) -> dict[str, Any]:
        decoded = decode_matter_setup_code(code)
        if not decoded.get("ok"):
            return decoded
        # Match against any currently discovered commissionable Matter devices on LAN
        disc = self.discover(force=False)
        matches = []
        sdisc = str(decoded.get("short_discriminator", ""))
        fdisc = str(decoded.get("discriminator", ""))
        for dev in disc.get("matter_commissionable") or []:
            dval = str(dev.get("discriminator") or "")
            if dval and (dval == fdisc or (dval.isdigit() and str((int(dval) >> 8) & 0x0F) == sdisc)):
                matches.append(dev)
        decoded["matching_lan_devices"] = matches
        return decoded

    def matter_command(self, node_id: str, cluster: str, command: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        """Dispatch a Matter cluster command to Home Assistant or Matter Server if configured."""
        ha_url = os.environ.get("AIOS_HA_URL", "").strip().rstrip("/")
        ha_tok = os.environ.get("AIOS_HA_TOKEN", "").strip()
        if ha_url and ha_tok:
            # Map common Matter clusters to Home Assistant REST services
            domain_map = {
                "onoff": ("homeassistant", "turn_on" if command.lower() in ("on", "turn_on") else ("turn_off" if command.lower() in ("off", "turn_off") else "toggle")),
                "level": ("light", "turn_on"),
                "thermostat": ("climate", "set_temperature"),
                "lock": ("lock", "lock" if command.lower() == "lock" else "unlock"),
            }
            domain, service = domain_map.get(cluster.lower(), ("homeassistant", command.lower()))
            payload = {"entity_id": node_id, **(args or {})}
            req = urllib.request.Request(
                f"{ha_url}/api/services/{domain}/{service}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Authorization": f"Bearer {ha_tok}", "Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=8) as resp:
                    body = json.loads(resp.read().decode("utf-8", errors="replace") or "[]")
                self._record_history("matter_cmd", f"HA {domain}.{service} -> {node_id}", True)
                return {"ok": True, "backend": "home_assistant", "node_id": node_id, "result": body}
            except Exception as exc:
                self._record_history("matter_cmd", f"HA {node_id}: {exc}", False)
                return {"ok": False, "backend": "home_assistant", "error": str(exc)}

        return {
            "ok": False,
            "error": (
                "No Matter fabric controller credentials configured yet. "
                "LAN discovery of Google Nest Hub Matter/Thread nodes is active; to send encrypted CASE Matter cluster "
                "commands from cachyos, set AIOS_HA_URL + AIOS_HA_TOKEN (Home Assistant Matter bridge) or "
                "AIOS_MATTER_SERVER_URL in ~/.config/aios/secrets.env."
            ),
            "connectors": self.connector_status(),
        }

    # ---------------- Scenes & Routines ----------------

    def list_scenes(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(s) for s in self._state.get("scenes") or []]

    def upsert_scene(self, scene: dict[str, Any]) -> dict[str, Any]:
        name = str(scene.get("name") or "").strip()
        if not name:
            return {"ok": False, "error": "Scene name required"}
        steps = scene.get("steps")
        if not isinstance(steps, list) or not steps:
            return {"ok": False, "error": "Scene must contain at least one step"}
        sid = str(scene.get("id") or "").strip()
        if not sid:
            sid = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")[:36] or f"scene-{secrets.token_hex(3)}"
        clean = {
            "id": sid,
            "name": name[:80],
            "description": str(scene.get("description") or "")[:200],
            "icon": str(scene.get("icon") or "⚡")[:8],
            "steps": steps[:20],
        }
        with self._lock:
            scenes = self._state.setdefault("scenes", [])
            idx = next((i for i, s in enumerate(scenes) if s.get("id") == sid), None)
            if idx is not None:
                scenes[idx] = clean
            else:
                scenes.append(clean)
            self._save_state()
        return {"ok": True, "scene": clean}

    def delete_scene(self, scene_id: str) -> dict[str, Any]:
        with self._lock:
            scenes = self._state.setdefault("scenes", [])
            before = len(scenes)
            self._state["scenes"] = [s for s in scenes if s.get("id") != scene_id]
            removed = len(self._state["scenes"]) < before
            if removed:
                self._save_state()
        return {"ok": removed, "deleted": scene_id if removed else None}

    def _run_step(self, step: dict[str, Any], overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        stype = str(step.get("type") or "").strip().lower()
        ov = overrides or {}
        if stype == "cast_volume":
            return self.cast_action(
                "volume",
                str(step.get("target") or ""),
                level=step.get("level"),
                muted=step.get("muted"),
            )
        if stype == "cast_stop":
            return self.cast_action("stop", str(step.get("target") or ""))
        if stype == "cast_speak":
            text = str(ov.get("text") or step.get("text") or "").strip()
            return self.cast_action(
                "speak",
                str(ov.get("target") or step.get("target") or ""),
                text=text,
                voice=str(step.get("voice") or ""),
            )
        if stype == "cast_media":
            return self.cast_action(
                "play_media",
                str(step.get("target") or ""),
                url=str(step.get("url") or ""),
                content_type=str(step.get("content_type") or "audio/wav"),
                title=str(step.get("title") or "AI_OS Audio"),
            )
        if stype == "matter_command":
            return self.matter_command(
                str(step.get("node_id") or ""),
                str(step.get("cluster") or "onoff"),
                str(step.get("command") or "toggle"),
                step.get("args") if isinstance(step.get("args"), dict) else None,
            )
        if stype == "midi_action":
            return self._run_midi_step(step)
        if stype == "delay":
            sec = max(0.0, min(10.0, float(step.get("seconds") or 0.5)))
            time.sleep(sec)
            return {"ok": True, "delayed_sec": sec}
        return {"ok": False, "error": f"Unknown step type: {stype}"}

    @staticmethod
    def _run_midi_step(step: dict[str, Any]) -> dict[str, Any]:
        import aios_piano
        import aios_wireless_midi

        act = str(step.get("action") or "").strip().lower()
        eng = aios_piano.get_engine()
        if act == "test_chord":
            return eng.play_test_chord()
        if act == "panic":
            eng.panic()
            aios_wireless_midi.get_bridge().panic()
            return {"ok": True, "action": "panic"}
        if act == "accomp":
            patch: dict[str, Any] = {}
            if "enabled" in step:
                patch["accomp_enabled"] = bool(step["enabled"])
            if step.get("style"):
                patch["accomp_style"] = str(step["style"])
            if step.get("key"):
                patch["accomp_key"] = str(step["key"])
            return eng.update_settings(patch)
        if act == "play_piece" and step.get("piece_id"):
            return eng.queue_add(str(step["piece_id"]), play_now=True)
        return {"ok": False, "error": f"Unknown midi_action: {act}"}

    def run_scene(self, scene_id: str, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            scene = next((s for s in (self._state.get("scenes") or []) if s.get("id") == scene_id), None)
        if not scene:
            return {"ok": False, "error": f"Scene not found: {scene_id}"}
        results = []
        all_ok = True
        for step in scene.get("steps") or []:
            r = self._run_step(step, overrides=overrides)
            results.append({"step": step.get("type"), "result": r})
            if not r.get("ok"):
                all_ok = False
        self._record_history("scene", f"Ran scene '{scene['name']}' ({len(results)} steps)", all_ok)
        return {"ok": all_ok, "scene_id": scene_id, "scene_name": scene["name"], "results": results}

    # ---------------- MIDI-to-Home Trigger Rules ----------------

    def list_midi_triggers(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(t) for t in self._state.get("midi_triggers") or []]

    def update_midi_trigger(self, trigger_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            trigs = self._state.setdefault("midi_triggers", [])
            item = next((t for t in trigs if t.get("id") == trigger_id), None)
            if item is None:
                # Allow creating a new trigger rule
                if not patch.get("scene_id") or not isinstance(patch.get("match"), dict):
                    return {"ok": False, "error": f"Trigger not found: {trigger_id}"}
                item = {
                    "id": trigger_id or f"trig-{secrets.token_hex(3)}",
                    "name": str(patch.get("name") or trigger_id)[:80],
                    "enabled": bool(patch.get("enabled", False)),
                    "match": patch["match"],
                    "scene_id": str(patch["scene_id"]),
                    "cooldown_sec": max(1, min(300, int(patch.get("cooldown_sec", 10)))),
                }
                trigs.append(item)
            else:
                if "enabled" in patch:
                    item["enabled"] = bool(patch["enabled"])
                if "name" in patch:
                    item["name"] = str(patch["name"])[:80]
                if "scene_id" in patch:
                    item["scene_id"] = str(patch["scene_id"])
                if "cooldown_sec" in patch:
                    item["cooldown_sec"] = max(1, min(300, int(patch["cooldown_sec"])))
                if isinstance(patch.get("match"), dict):
                    item["match"] = patch["match"]
            self._save_state()
            return {"ok": True, "trigger": dict(item)}

    def handle_midi_event(self, event: dict[str, Any]) -> list[str]:
        """Evaluate inbound MIDI events against enabled MIDI->Home trigger rules (non-blocking)."""
        if not event:
            return []
        fired: list[str] = []
        now = time.time()
        with self._lock:
            triggers = list(self._state.get("midi_triggers") or [])
        for trig in triggers:
            if not trig.get("enabled"):
                continue
            m = trig.get("match") or {}
            if m.get("type") != event.get("type"):
                continue
            if "channel" in m and int(m["channel"]) != int(event.get("channel", -1)):
                continue
            if m.get("type") == "cc":
                if int(m.get("control", -1)) != int(event.get("control", -2)):
                    continue
                if int(event.get("value", 0)) < int(m.get("min_value", 64)):
                    continue
            elif m.get("type") == "note_on":
                if int(m.get("note", -1)) != int(event.get("note", -2)):
                    continue
                if int(event.get("velocity", 0)) < int(m.get("min_value", 1)):
                    continue
            tid = str(trig.get("id") or "")
            cd = float(trig.get("cooldown_sec", 10))
            if now - self._trigger_last_fired.get(tid, 0.0) < cd:
                continue
            self._trigger_last_fired[tid] = now
            sid = str(trig.get("scene_id") or "")
            if sid:
                fired.append(sid)
                threading.Thread(target=self.run_scene, args=(sid,), daemon=True).start()
        return fired

    # ---------------- Natural Language Orchestrator (aios-router) ----------------

    def orchestrate_nl(self, prompt: str, execute: bool = False) -> dict[str, Any]:
        """Translate a natural-language home request into validated orchestrator steps via aios-router."""
        prompt = str(prompt or "").strip()
        if not prompt:
            return {"ok": False, "error": "prompt required"}
        disc = self.discover(force=False)
        devices = [d["name"] for d in (disc.get("cast_devices") or [])]
        groups = [g["name"] for g in (disc.get("cast_groups") or [])]
        scenes = [{"id": s["id"], "name": s["name"]} for s in self.list_scenes()]

        sys_prompt = (
            "You are the AI_OS Google Home & Matter Orchestrator planner. "
            "Output ONLY compact valid JSON (no markdown) matching:\n"
            '{"summary":"short description","scene_id":null,"steps":[...]}\n'
            "Allowed step objects:\n"
            '- {"type":"cast_volume","target":"<device or group name>","level":0..100,"muted":false}\n'
            '- {"type":"cast_speak","target":"<device or group name>","text":"<announcement>"}\n'
            '- {"type":"cast_stop","target":"<device or group name>"}\n'
            '- {"type":"midi_action","action":"test_chord"|"panic"|"accomp","enabled":true,"style":"night_jazz"|"warm_roll"|"whiskey_blues"}\n'
            '- {"type":"matter_command","node_id":"<id>","cluster":"onoff"|"level","command":"on"|"off"|"toggle"}\n'
            f"Live Cast devices: {json.dumps(devices)}\n"
            f"Live Cast speaker groups: {json.dumps(groups)}\n"
            f"Existing scenes: {json.dumps(scenes)}\n"
            "If an existing scene matches directly, set scene_id and leave steps empty. Keep plans safe and concise."
        )
        body = {
            "model": "auto",
            "max_tokens": 600,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": prompt[:600]},
            ],
        }
        req = urllib.request.Request(
            ROUTER_CHAT_URL,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception as exc:
            return {"ok": False, "error": f"Router unreachable: {exc}"}

        raw = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        if raw.startswith("```"):
            raw = "\n".join(raw.splitlines()[1:]).rstrip("`").strip()
        s_i, e_i = raw.find("{"), raw.rfind("}")
        if s_i >= 0 and e_i > s_i:
            raw = raw[s_i : e_i + 1]
        try:
            plan = json.loads(raw)
        except Exception as exc:
            return {"ok": False, "error": f"Invalid planner JSON: {exc}", "raw": raw[:400]}

        out: dict[str, Any] = {
            "ok": True,
            "prompt": prompt,
            "model": data.get("model"),
            "executed": bool(execute),
            "plan": plan,
        }
        if execute:
            if plan.get("scene_id"):
                out["execution"] = self.run_scene(str(plan["scene_id"]))
            else:
                res_list = []
                all_ok = True
                for step in (plan.get("steps") or [])[:10]:
                    r = self._run_step(step)
                    res_list.append({"step": step.get("type"), "result": r})
                    if not r.get("ok"):
                        all_ok = False
                out["execution"] = {"ok": all_ok, "results": res_list}
                self._record_history("nl_orchestrate", f"{plan.get('summary') or prompt[:80]}", all_ok)
        return out

    # ---------------- Full Status Snapshot ----------------

    def get_status(self, force_discover: bool = False, probe_eureka: bool = False) -> dict[str, Any]:
        disc = self.discover(force=force_discover, probe_eureka=probe_eureka)
        with self._lock:
            return {
                "ok": True,
                "lan_ip": get_primary_lan_ip(),
                "connectors": self.connector_status(),
                "fabric": disc,
                "counts": {
                    "cast_devices": len(disc.get("cast_devices") or []),
                    "cast_groups": len(disc.get("cast_groups") or []),
                    "matter_nodes": len(disc.get("matter_nodes") or []),
                    "matter_commissionable": len(disc.get("matter_commissionable") or []),
                    "thread_routers": len(disc.get("thread_routers") or []),
                },
                "scenes": [dict(s) for s in self._state.get("scenes") or []],
                "midi_triggers": [dict(t) for t in self._state.get("midi_triggers") or []],
                "history": list((self._state.get("history") or [])[:20]),
            }


_ORCH: HomeOrchestrator | None = None
_ORCH_LOCK = threading.Lock()


def get_orchestrator() -> HomeOrchestrator:
    global _ORCH
    with _ORCH_LOCK:
        if _ORCH is None:
            _ORCH = HomeOrchestrator()
        return _ORCH


def main() -> int:
    ap = argparse.ArgumentParser(description="AI_OS Google Home Matter Interface & Orchestrator")
    ap.add_argument("--discover", action="store_true", help="Scan LAN for Cast/Matter/Thread devices")
    ap.add_argument("--eureka", action="store_true", help="Also probe Cast :8008/setup/eureka_info")
    ap.add_argument("--cast-status", default="", help="Query live Cast v2 status for device/group name or IP")
    ap.add_argument("--decode-matter", default="", help="Decode a Matter QR (MT:...) or 11/21-digit pairing code")
    args = ap.parse_args()

    orch = get_orchestrator()
    if args.decode_matter:
        print(json.dumps(orch.matter_decode(args.decode_matter), indent=2))
        return 0
    if args.cast_status:
        print(json.dumps(orch.cast_action("status", args.cast_status), indent=2))
        return 0
    print(json.dumps(orch.get_status(force_discover=True, probe_eureka=args.eureka), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
