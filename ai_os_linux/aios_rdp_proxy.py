#!/usr/bin/env python3
"""
aios_rdp_proxy.py - Rootless On-Demand Wake-on-Connect TCP Proxy for the AI_OS RDP VM.

Keeps the KVM RDP VM (`aios-rdp`) completely stopped (0% CPU, 0 RAM) when idle.
When an RDP client connects to AIOS_RDP_LISTEN_PORT (default 3390 staging, 3389 cutover):
  1. Immediately accepts the TCP connection so Windows mstsc.exe does not get ECONNREFUSED.
  2. Starts `aios-rdp` via aios_lab.py if stopped, and waits until guest xrdp is genuinely ready
     (verified via guest HTTP probe on 127.0.0.1:AIOS_RDP_GUEST_HEALTH_PORT, avoiding SLIRP's
     immediate-accept false positive).
  3. Pipes raw TCP/TLS/NLA/H.264 bytes bidirectionally with TCP_NODELAY.
  4. Tracks active connections; after AIOS_RDP_IDLE_SEC (default 900s) with 0 active clients,
     sends a clean QMP ACPI `system_powerdown` via aios_lab.py to return the VM to 0% CPU / 0 RAM.

Also serves a tiny loopback-only HTTP control/status API on 127.0.0.1:13390:
  GET  /status   -> JSON {ok, vm, vm_state, listen_port, active_connections, idle_sec, ...}
  POST /wake     -> starts VM immediately
  POST /stop     -> cleanly stops VM via QMP powerdown
"""

from __future__ import annotations

import asyncio
import http.server
import json
import os
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

AI_OS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(AI_OS_DIR))
import aios_lab  # noqa: E402

VM_NAME = os.environ.get("AIOS_RDP_VM", "aios-rdp")
LISTEN_HOST = os.environ.get("AIOS_RDP_LISTEN_HOST", "::")
LISTEN_PORT = int(os.environ.get("AIOS_RDP_LISTEN_PORT", "3389"))
GUEST_RDP_PORT = int(os.environ.get("AIOS_RDP_GUEST_FWD_PORT", "13389"))
GUEST_HEALTH_PORT = int(os.environ.get("AIOS_RDP_GUEST_HEALTH_PORT", "13399"))
STATUS_PORT = int(os.environ.get("AIOS_RDP_STATUS_PORT", "13390"))
IDLE_SEC = int(os.environ.get("AIOS_RDP_IDLE_SEC", "900"))
WAKE_TIMEOUT_SEC = float(os.environ.get("AIOS_RDP_WAKE_TIMEOUT_SEC", "40"))


class ProxyState:
    def __init__(self) -> None:
        self.active_connections = 0
        self.total_connections = 0
        self.last_activity_ts = 0.0
        self.last_wake_ms: float | None = None
        self.waking = False
        self.last_error = ""
        self.started_at = time.time()
        self.lock = threading.Lock()
        self.wake_lock: asyncio.Lock | None = None

    def vm_running(self) -> tuple[bool, int | None]:
        try:
            _, meta = aios_lab.load_vm(VM_NAME)
            pid = meta.get("pid")
            alive = aios_lab.is_pid_alive(pid)
            return alive, (pid if alive else None)
        except Exception:
            return False, None

    def guest_xrdp_ready(self) -> bool:
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{GUEST_HEALTH_PORT}/health")
            with urllib.request.urlopen(req, timeout=0.6) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                    return bool(data.get("ok"))
        except Exception:
            return False
        return False

    def snapshot(self) -> dict[str, Any]:
        alive, pid = self.vm_running()
        ready = self.guest_xrdp_ready() if alive else False
        with self.lock:
            now = time.time()
            idle = round(now - self.last_activity_ts, 1) if (alive and self.active_connections == 0 and self.last_activity_ts > 0) else 0.0
            state = "waking" if self.waking else ("running" if (alive and ready) else ("booting" if alive else "stopped"))
            return {
                "ok": True,
                "vm": VM_NAME,
                "vm_state": state,
                "vm_pid": pid,
                "xrdp_ready": ready,
                "listen_port": LISTEN_PORT,
                "guest_rdp_port": GUEST_RDP_PORT,
                "active_connections": self.active_connections,
                "total_connections": self.total_connections,
                "idle_sec": idle,
                "idle_timeout_sec": IDLE_SEC,
                "last_wake_ms": self.last_wake_ms,
                "last_error": self.last_error,
                "uptime_sec": int(now - self.started_at),
            }


STATE = ProxyState()


def _start_vm_sync() -> None:
    vm_dir, meta = aios_lab.load_vm(VM_NAME)
    if aios_lab.is_pid_alive(meta.get("pid")):
        return
    pid = aios_lab.launch_qemu(meta, vm_dir)
    meta["pid"] = pid
    (vm_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(f"[rdp-proxy] Launched {VM_NAME} (PID {pid})", flush=True)


def _stop_vm_sync() -> bool:
    try:
        vm_dir, meta = aios_lab.load_vm(VM_NAME)
    except Exception:
        return False
    if not aios_lab.is_pid_alive(meta.get("pid")):
        return True
    print(f"[rdp-proxy] Powering down idle VM {VM_NAME} via QMP ACPI...", flush=True)
    ok = aios_lab.qmp_powerdown(vm_dir, timeout=25.0)
    aios_lab.stop_virtiofsd(vm_dir)
    meta["pid"] = None
    (vm_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(f"[rdp-proxy] VM {VM_NAME} stopped (clean={ok})", flush=True)
    return ok


async def ensure_vm_ready() -> bool:
    if STATE.guest_xrdp_ready():
        return True
    assert STATE.wake_lock is not None
    async with STATE.wake_lock:
        if STATE.guest_xrdp_ready():
            return True
        t0 = time.monotonic()
        with STATE.lock:
            STATE.waking = True
            STATE.last_error = ""
        try:
            await asyncio.to_thread(_start_vm_sync)
            deadline = t0 + WAKE_TIMEOUT_SEC
            while time.monotonic() < deadline:
                if await asyncio.to_thread(STATE.guest_xrdp_ready):
                    ms = round((time.monotonic() - t0) * 1000.0, 1)
                    with STATE.lock:
                        STATE.last_wake_ms = ms
                        STATE.last_activity_ts = time.time()
                    print(f"[rdp-proxy] {VM_NAME} xrdp ready in {ms} ms", flush=True)
                    return True
                await asyncio.sleep(0.15)
            with STATE.lock:
                STATE.last_error = f"Timed out waiting {WAKE_TIMEOUT_SEC}s for guest xrdp"
            print(f"[rdp-proxy] ERROR: {STATE.last_error}", file=sys.stderr, flush=True)
            return False
        except Exception as exc:
            with STATE.lock:
                STATE.last_error = str(exc)
            print(f"[rdp-proxy] ERROR waking {VM_NAME}: {exc}", file=sys.stderr, flush=True)
            return False
        finally:
            with STATE.lock:
                STATE.waking = False


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError, OSError):
        pass
    finally:
        try:
            writer.write_eof()
        except Exception:
            pass


def _set_nodelay(writer: asyncio.StreamWriter) -> None:
    sock = writer.get_extra_info("socket")
    if sock is not None:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass


async def handle_client(c_reader: asyncio.StreamReader, c_writer: asyncio.StreamWriter) -> None:
    peer = c_writer.get_extra_info("peername")
    _set_nodelay(c_writer)
    with STATE.lock:
        STATE.active_connections += 1
        STATE.total_connections += 1
        STATE.last_activity_ts = time.time()
    print(f"[rdp-proxy] Incoming RDP connection from {peer} (active={STATE.active_connections})", flush=True)

    u_writer: asyncio.StreamWriter | None = None
    try:
        ready = await ensure_vm_ready()
        if not ready:
            return
        u_reader, u_writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", GUEST_RDP_PORT),
            timeout=5.0,
        )
        _set_nodelay(u_writer)
        t1 = asyncio.create_task(_pipe(c_reader, u_writer))
        t2 = asyncio.create_task(_pipe(u_reader, c_writer))
        done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
        for p in pending:
            p.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    except Exception as exc:
        print(f"[rdp-proxy] Session error ({peer}): {exc}", file=sys.stderr, flush=True)
    finally:
        for w in (u_writer, c_writer):
            if w is not None:
                try:
                    w.close()
                except Exception:
                    pass
        with STATE.lock:
            STATE.active_connections = max(0, STATE.active_connections - 1)
            STATE.last_activity_ts = time.time()
        print(f"[rdp-proxy] Closed RDP connection from {peer} (active={STATE.active_connections})", flush=True)


async def idle_reaper() -> None:
    while True:
        await asyncio.sleep(15.0)
        alive, _ = STATE.vm_running()
        if not alive:
            continue
        with STATE.lock:
            active = STATE.active_connections
            waking = STATE.waking
            last_ts = STATE.last_activity_ts
        if active > 0 or waking:
            continue
        if last_ts == 0.0:
            with STATE.lock:
                STATE.last_activity_ts = time.time()
            continue
        if time.time() - last_ts >= IDLE_SEC:
            assert STATE.wake_lock is not None
            async with STATE.wake_lock:
                with STATE.lock:
                    if STATE.active_connections > 0:
                        continue
                await asyncio.to_thread(_stop_vm_sync)


def start_status_server(loop: asyncio.AbstractEventLoop) -> None:
    class StatusHandler(http.server.BaseHTTPRequestHandler):
        def _send(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path in ("/status", "/health"):
                self._send(200, STATE.snapshot())
            else:
                self._send(404, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:
            if self.path == "/wake":
                fut = asyncio.run_coroutine_threadsafe(ensure_vm_ready(), loop)
                try:
                    ok = fut.result(timeout=WAKE_TIMEOUT_SEC + 5)
                    self._send(200 if ok else 504, {"ok": ok, **STATE.snapshot()})
                except Exception as exc:
                    self._send(500, {"ok": False, "error": str(exc)})
            elif self.path == "/stop":
                ok = _stop_vm_sync()
                self._send(200 if ok else 500, {"ok": ok, **STATE.snapshot()})
            else:
                self._send(404, {"ok": False, "error": "not found"})

        def log_message(self, *args: Any) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", STATUS_PORT), StatusHandler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()


async def main() -> None:
    STATE.wake_lock = asyncio.Lock()
    loop = asyncio.get_running_loop()
    start_status_server(loop)

    if ":" in LISTEN_HOST:
        sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        sock.bind((LISTEN_HOST, LISTEN_PORT))
        sock.listen(128)
        sock.setblocking(False)
        server = await asyncio.start_server(handle_client, sock=sock)
    else:
        server = await asyncio.start_server(handle_client, LISTEN_HOST, LISTEN_PORT, reuse_address=True)
    print(
        f"[rdp-proxy] Listening on {LISTEN_HOST}:{LISTEN_PORT} -> VM {VM_NAME} "
        f"(guest_rdp=:{GUEST_RDP_PORT}, health=:{GUEST_HEALTH_PORT}, status=127.0.0.1:{STATUS_PORT}, idle={IDLE_SEC}s)",
        flush=True,
    )

    reaper = asyncio.create_task(idle_reaper())
    stop_evt = asyncio.Event()

    def _on_sig() -> None:
        stop_evt.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _on_sig)
        except NotImplementedError:
            pass

    await stop_evt.wait()
    reaper.cancel()
    server.close()
    await server.wait_closed()
    # Cleanly shut down VM on service stop so no orphan QEMU remains
    await asyncio.to_thread(_stop_vm_sync)


if __name__ == "__main__":
    asyncio.run(main())
