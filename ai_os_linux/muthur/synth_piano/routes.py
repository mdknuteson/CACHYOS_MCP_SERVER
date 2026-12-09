"""USCSS Nostromo // MU-TH-UR 6000 — Deck 06 — Acoustic Deck: Roland KR-177 Piano Studio & Wireless MIDI Bridge."""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import aios_cockpit_auth as auth
import aios_grok_archive
import aios_grok_media
import aios_home_orchestrator
import aios_piano
import aios_rea
import aios_services
import aios_telemetry
import aios_vision
import aios_voice
import aios_wireless_midi

from muthur.core.router import CockpitHandler, Ctx, HttpError, route
from muthur.core.runtime import (
    AI_OS_DIR,
    FAVORITES_FILE,
    GROK_BIN,
    GROK_HOME,
    HMI_STATE_FILE,
    KNOWLEDGE_DB,
    MAX_BODY_BYTES,
    MEMORY_DB,
    ROUTER_CFG,
    ROUTER_CHAT_URL,
    ROUTER_DB,
    SHARED_CLIP_MAX,
    TELEMETRY_DB,
    WEB_DIR,
    _decode_b64_image,
    get_compat_attr,
    ro_conn,
    set_compat_attr,
)


# ==================== PIANO / ROLAND KR-177 MIDI STUDIO ====================


@route("GET", "/api/piano/status")
def r_piano_status(c: Ctx) -> None:
    inc = c.q("notes", "0") in ("1", "true", "yes")
    c.json(200, aios_piano.get_engine().get_status(include_piece_notes=inc))


@route("GET", "/api/piano/library")
def r_piano_library(c: Ctx) -> None:
    c.json(200, {"ok": True, "pieces": aios_piano.get_engine().list_library()})


@route("GET", "/api/piano/piece")
def r_piano_piece(c: Ctx) -> None:
    pid = c.q("id", "").strip()
    piece = aios_piano.get_engine().get_piece(pid)
    if not piece:
        raise HttpError(404, "piece not found")
    c.json(200, {"ok": True, "piece": piece})


@route("POST", "/api/piano/connect")
def r_piano_connect(c: Ctx) -> None:
    c.json(200, aios_piano.get_engine().connect(str(c.body.get("device") or "")))


@route("POST", "/api/piano/test")
def r_piano_test(c: Ctx) -> None:
    res = aios_piano.get_engine().play_test_chord()
    c.json(200 if res.get("ok") else 503, res)


@route("POST", "/api/piano/panic")
def r_piano_panic(c: Ctx) -> None:
    aios_piano.get_engine().panic()
    c.json(200, {"ok": True})


@route("POST", "/api/piano/note")
def r_piano_note(c: Ctx) -> None:
    body = c.body
    note = int(body.get("note", 60))
    vel = int(body.get("velocity", 80))
    on = bool(body.get("on", True))
    aios_piano.get_engine().inject_virtual_note(note, vel, on)
    c.json(200, {"ok": True})


@route("POST", "/api/piano/remote_in")
def r_piano_remote_in(c: Ctx) -> None:
    aios_piano.get_engine().handle_remote_midi_in(c.body)
    c.json(200, {"ok": True})


@route("POST", "/api/piano/bridge_heartbeat")
def r_piano_bridge_hb(c: Ctx) -> None:
    c.json(200, aios_piano.get_engine().update_remote_bridge(c.body))


@route("GET", "/api/piano/bridge.py", public=True)
def r_piano_bridge_script(c: Ctx) -> None:
    fp = AI_OS_DIR / "thinkpad_midi_bridge.py"
    if not fp.is_file():
        raise HttpError(404, "thinkpad_midi_bridge.py not found")
    c.h.send_bytes(200, "text/x-python; charset=utf-8", fp.read_bytes(), {"Cache-Control": "no-cache"})


@route("POST", "/api/piano/settings")
def r_piano_settings(c: Ctx) -> None:
    c.json(200, aios_piano.get_engine().update_settings(c.body))


@route("POST", "/api/piano/transport")
def r_piano_transport(c: Ctx) -> None:
    body = c.body
    action = str(body.get("action") or "").strip().lower()
    if action not in ("play", "pause", "stop", "next", "seek"):
        raise HttpError(400, "invalid transport action")
    seek = body.get("seek")
    c.json(200, aios_piano.get_engine().transport(action, seek=float(seek) if seek is not None else None))


@route("POST", "/api/piano/queue/add")
def r_piano_q_add(c: Ctx) -> None:
    body = c.body
    pid = str(body.get("id") or "").strip()
    if not pid:
        raise HttpError(400, "piece id required")
    try:
        c.json(200, aios_piano.get_engine().queue_add(pid, play_now=bool(body.get("play_now", False))))
    except FileNotFoundError as exc:
        raise HttpError(404, str(exc))


@route("POST", "/api/piano/queue/remove")
def r_piano_q_rem(c: Ctx) -> None:
    c.json(200, aios_piano.get_engine().queue_remove(int(c.body.get("index", -1))))


@route("POST", "/api/piano/queue/clear")
def r_piano_q_clear(c: Ctx) -> None:
    c.json(200, aios_piano.get_engine().queue_clear())


@route("POST", "/api/piano/upload")
def r_piano_upload(c: Ctx) -> None:
    body = c.body
    try:
        c.json(200, aios_piano.get_engine().upload_midi(str(body.get("filename") or "song.mid"), str(body.get("data_b64") or "")))
    except Exception as exc:
        raise HttpError(400, str(exc))


@route("POST", "/api/piano/compose")
def r_piano_compose(c: Ctx) -> None:
    body = c.body
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise HttpError(400, "prompt required")
    try:
        res = aios_piano.get_engine().compose_ai_piece(prompt, bpm=float(body.get("bpm") or 72), bars=int(body.get("bars") or 8))
        if body.get("play_now"):
            aios_piano.get_engine().queue_add(res["piece"]["id"], play_now=True)
        elif body.get("enqueue", True):
            aios_piano.get_engine().queue_add(res["piece"]["id"], play_now=False)
        c.json(200, res)
    except Exception as exc:
        raise HttpError(502, str(exc))


@route("GET", "/api/piano/events")
def r_piano_events(c: Ctx) -> None:
    eng = aios_piano.get_engine()
    sub = eng.subscribe()
    h = c.h
    h.send_response(200)
    h.send_header("Content-Type", "text/event-stream; charset=utf-8")
    h.send_header("Cache-Control", "no-cache")
    h.send_header("X-Accel-Buffering", "no")
    h.send_header("Connection", "close")
    h.end_headers()
    h.close_connection = True
    try:
        init_ev = {"type": "state", "status": eng.get_status(include_piece_notes=False)}
        h.wfile.write(f"data: {json.dumps(init_ev, ensure_ascii=False)}\n\n".encode("utf-8"))
        h.wfile.flush()
        while True:
            try:
                ev = sub.get(timeout=15.0)
                h.wfile.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8"))
                h.wfile.flush()
            except Exception:
                h.wfile.write(b": ping\n\n")
                h.wfile.flush()
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        eng.unsubscribe(sub)


# ==================== WIRELESS MIDI BRIDGE (RTP-MIDI + RAW UDP) ====================


@route("GET", "/api/midi/wireless/status")
def r_wmidi_status(c: Ctx) -> None:
    disc = c.q("discover", "0") in ("1", "true", "yes")
    c.json(200, aios_wireless_midi.get_bridge(auto_start=False).get_status(include_discovery=disc))


@route("GET", "/api/midi/wireless/discover")
def r_wmidi_discover(c: Ctx) -> None:
    c.json(200, {"ok": True, "peers": aios_wireless_midi.discover_rtpmidi_peers(timeout=2.0)})


@route("POST", "/api/midi/wireless/start")
def r_wmidi_start(c: Ctx) -> None:
    res = aios_wireless_midi.get_bridge(auto_start=False).start()
    c.json(200 if res.get("ok") else 500, res)


@route("POST", "/api/midi/wireless/stop")
def r_wmidi_stop(c: Ctx) -> None:
    c.json(200, aios_wireless_midi.get_bridge(auto_start=False).stop())


@route("POST", "/api/midi/wireless/connect")
def r_wmidi_connect(c: Ctx) -> None:
    body = c.body
    kind = str(body.get("kind") or "rtp").strip().lower()
    host = str(body.get("host") or "").strip()
    name = str(body.get("name") or "").strip()
    save = bool(body.get("save", False))
    bridge = aios_wireless_midi.get_bridge(auto_start=True)
    if kind == "udp":
        res = bridge.add_udp_peer(host, int(body.get("port") or aios_wireless_midi.DEFAULT_UDP_PORT), name=name, save=save)
    else:
        res = bridge.connect_rtp_peer(host, int(body.get("port") or aios_wireless_midi.DEFAULT_CONTROL_PORT), name=name, save=save)
    c.json(200 if res.get("ok") else 400, res)


@route("POST", "/api/midi/wireless/disconnect")
def r_wmidi_disconnect(c: Ctx) -> None:
    pid = str(c.body.get("peer_id") or "").strip()
    res = aios_wireless_midi.get_bridge(auto_start=False).disconnect_peer(pid)
    c.json(200 if res.get("ok") else 404, res)


@route("POST", "/api/midi/wireless/test")
def r_wmidi_test(c: Ctx) -> None:
    c.json(200, aios_wireless_midi.get_bridge(auto_start=True).send_test_chord())


@route("POST", "/api/midi/wireless/panic")
def r_wmidi_panic(c: Ctx) -> None:
    c.json(200, aios_wireless_midi.get_bridge(auto_start=False).panic())
