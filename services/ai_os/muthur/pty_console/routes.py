"""USCSS Nostromo // MU-TH-UR 6000 — Deck 03 — Engineering Terminal: Live CachyOS PTY (ttyd + tmux) Proxy."""

from __future__ import annotations

import base64
import http.client
import json
import mimetypes
import os
import re
import select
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

TTYD_HOST = "127.0.0.1"
TTYD_PORT = int(os.environ.get("AIOS_TTYD_PORT", "7681"))


@route("POST", "/api/ops/console/paste")
def r_console_paste(c: Ctx) -> None:
    text = str(c.body.get("text") or "")[:SHARED_CLIP_MAX]
    if not text:
        raise HttpError(400, "text required")
    p1 = subprocess.run(["/usr/bin/tmux", "load-buffer", "-"], input=text, text=True, capture_output=True, timeout=5)
    if p1.returncode != 0:
        raise HttpError(502, f"tmux load-buffer failed: {p1.stderr.strip()}")
    p2 = subprocess.run(["/usr/bin/tmux", "paste-buffer", "-d", "-t", "ops-console"], text=True, capture_output=True, timeout=5)
    if p2.returncode != 0:
        raise HttpError(502, f"tmux paste-buffer failed (open /console first): {p2.stderr.strip()}")
    c.json(200, {"ok": True, "bytes": len(text.encode("utf-8"))})


@route("GET", "/api/ops/console/capture")
def r_console_capture(c: Ctx) -> None:
    p = subprocess.run(
        ["/usr/bin/tmux", "capture-pane", "-p", "-S", "-200", "-t", "ops-console"],
        text=True,
        capture_output=True,
        timeout=5,
    )
    if p.returncode != 0:
        raise HttpError(502, f"tmux capture failed: {p.stderr.strip()}")
    c.json(200, {"ok": True, "text": p.stdout.rstrip()})


def _proxy_ttyd(c: Ctx) -> None:
    """Reverse-proxy /ops/console/* (HTTP + WebSocket Upgrade) to loopback ttyd (127.0.0.1:7681)."""
    import http.client
    import select as _select

    h = c.h
    if c.path == "/ops/console":
        h.send_response(302)
        h.send_header("Location", "/ops/console/")
        h.send_header("Content-Length", "0")
        h.end_headers()
        return

    target_path = h.path
    upgrade = (h.headers.get("Upgrade") or "").strip().lower()

    if upgrade == "websocket":
        upstream: socket.socket | None = None
        try:
            upstream = socket.create_connection((TTYD_HOST, TTYD_PORT), timeout=5.0)
            upstream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            lines = [f"{c.method} {target_path} HTTP/1.1\r\n"]
            for k, v in h.headers.items():
                if k.lower() == "host":
                    lines.append(f"Host: {TTYD_HOST}:{TTYD_PORT}\r\n")
                else:
                    lines.append(f"{k}: {v}\r\n")
            lines.append("\r\n")
            upstream.sendall("".join(lines).encode("latin-1"))

            client_sock = h.connection
            client_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            h.close_connection = True

            socks = [client_sock, upstream]
            while True:
                rlist, _, xlist = _select.select(socks, [], socks, 60.0)
                if xlist:
                    break
                if not rlist:
                    continue
                for s in rlist:
                    other = upstream if s is client_sock else client_sock
                    data = s.recv(65536)
                    if not data:
                        return
                    other.sendall(data)
        except OSError:
            return
        finally:
            if upstream is not None:
                try:
                    upstream.close()
                except OSError:
                    pass
        return

    conn = http.client.HTTPConnection(TTYD_HOST, TTYD_PORT, timeout=10.0)
    try:
        fwd_headers = {k: v for k, v in h.headers.items() if k.lower() not in ("host", "connection", "accept-encoding")}
        fwd_headers["Host"] = f"{TTYD_HOST}:{TTYD_PORT}"
        body = b""
        cl = int(h.headers.get("Content-Length") or "0")
        if cl > 0:
            body = h.rfile.read(min(cl, 1048576))
        conn.request(c.method, target_path, body=body if body else None, headers=fwd_headers)
        resp = conn.getresponse()
        payload = resp.read()
        h.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() in ("transfer-encoding", "connection", "content-length"):
                continue
            h.send_header(k, v)
        h.send_header("Content-Length", str(len(payload)))
        h.end_headers()
        h.wfile.write(payload)
    except Exception as exc:
        c.json(502, {"ok": False, "error": f"ttyd loopback console unavailable: {exc}"})
    finally:
        conn.close()


@route("GET", "/ops/console")
def r_ops_console_root(c: Ctx) -> None:
    _proxy_ttyd(c)


@route("GET", "/ops/console/", prefix=True)
def r_ops_console_get(c: Ctx) -> None:
    _proxy_ttyd(c)


@route("POST", "/ops/console/", prefix=True)
def r_ops_console_post(c: Ctx) -> None:
    _proxy_ttyd(c)
