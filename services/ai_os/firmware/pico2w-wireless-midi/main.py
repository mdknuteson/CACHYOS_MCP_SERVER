"""
AI_OS Wireless MIDI Bridge Firmware for Raspberry Pi Pico 2 W (MicroPython)
- Bridges 31250-baud DIN-5 UART MIDI (TX=GP0, RX=GP1) <-> cachyos UDP Wireless MIDI (:5006)
- Registers named node via AIOS-MIDI-HELLO heartbeat so it appears live in /piano and /home
- Includes MANDATORY Wireless OTA HTTP endpoint (:8088/health and POST :8088/ota) with SHA-256 verification
"""

import hashlib
import json
import machine
import network
import socket
import time

# ---- User Configuration (override via wifi_config.json on Pico filesystem) ----
DEFAULT_CFG = {
    "ssid": "YOUR_WIFI_SSID",
    "password": "YOUR_WIFI_PASSWORD",
    "bridge_host": "192.168.8.222",
    "bridge_port": 5006,
    "node_name": "Pico2W-Roland-MIDI",
    "ota_port": 8088,
    "ota_token": "",
    "uart_id": 0,
    "tx_pin": 0,
    "rx_pin": 1,
}


def load_cfg():
    cfg = dict(DEFAULT_CFG)
    try:
        with open("wifi_config.json", "r") as f:
            cfg.update(json.loads(f.read()))
    except Exception:
        pass
    return cfg


def connect_wifi(ssid, password, timeout_s=20):
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    if not wlan.isconnected():
        wlan.connect(ssid, password)
        t0 = time.ticks_ms()
        while not wlan.isconnected() and time.ticks_diff(time.ticks_ms(), t0) < timeout_s * 1000:
            time.sleep_ms(250)
    return wlan


def start_ota_socket(port):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", port))
    srv.listen(2)
    srv.setblocking(False)
    return srv


def handle_ota_http(srv, cfg, ip_addr):
    try:
        conn, _ = srv.accept()
    except OSError:
        return
    try:
        conn.settimeout(4.0)
        raw = b""
        while b"\r\n\r\n" not in raw and len(raw) < 4096:
            chunk = conn.recv(512)
            if not chunk:
                break
            raw += chunk
        head, _, rest = raw.partition(b"\r\n\r\n")
        lines = head.decode("utf-8", "ignore").split("\r\n")
        if not lines:
            return
        parts = lines[0].split(" ")
        method = parts[0] if len(parts) > 0 else "GET"
        path = parts[1] if len(parts) > 1 else "/"
        headers = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        if method == "GET" and path == "/health":
            body = json.dumps({"ok": True, "node": cfg["node_name"], "ip": ip_addr, "ota": True})
            conn.sendall("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n" + body)
            return

        if method == "POST" and path.startswith("/ota"):
            tok = cfg.get("ota_token", "")
            if tok and headers.get("x-ota-token", "") != tok:
                conn.sendall("HTTP/1.1 403 Forbidden\r\n\r\n{\"ok\":false,\"error\":\"bad token\"}")
                return
            clen = int(headers.get("content-length", "0"))
            target_file = headers.get("x-ota-file", "main.py").lstrip("/")
            if "/" in target_file or ".." in target_file or not target_file.endswith((".py", ".json")):
                conn.sendall("HTTP/1.1 400 Bad Request\r\n\r\n{\"ok\":false,\"error\":\"invalid filename\"}")
                return
            expected_sha = headers.get("x-ota-sha256", "").lower()
            h = hashlib.sha256()
            tmp_name = target_file + ".new"
            written = 0
            with open(tmp_name, "wb") as f:
                if rest:
                    f.write(rest)
                    h.update(rest)
                    written += len(rest)
                while written < clen:
                    chunk = conn.recv(min(1024, clen - written))
                    if not chunk:
                        break
                    f.write(chunk)
                    h.update(chunk)
                    written += len(chunk)
            actual_sha = "".join("{:02x}".format(b) for b in h.digest())
            if expected_sha and actual_sha != expected_sha:
                conn.sendall("HTTP/1.1 400 Bad Request\r\n\r\n{\"ok\":false,\"error\":\"sha256 mismatch\"}")
                return
            import os
            try:
                os.remove(target_file)
            except OSError:
                pass
            os.rename(tmp_name, target_file)
            conn.sendall(
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n"
                + json.dumps({"ok": True, "file": target_file, "bytes": written, "sha256": actual_sha, "rebooting": True})
            )
            conn.close()
            time.sleep_ms(300)
            machine.reset()
            return

        conn.sendall("HTTP/1.1 404 Not Found\r\n\r\n{\"ok\":false}")
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def main():
    cfg = load_cfg()
    wlan = connect_wifi(cfg["ssid"], cfg["password"])
    ip_addr = wlan.ifconfig()[0] if wlan.isconnected() else "0.0.0.0"

    uart = machine.UART(
        cfg["uart_id"],
        baudrate=31250,
        bits=8,
        parity=None,
        stop=1,
        tx=machine.Pin(cfg["tx_pin"]),
        rx=machine.Pin(cfg["rx_pin"]),
    )

    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("0.0.0.0", int(cfg["bridge_port"])))
    udp.setblocking(False)
    dest = (cfg["bridge_host"], int(cfg["bridge_port"]))

    ota_srv = start_ota_socket(int(cfg["ota_port"]))
    next_hb = 0

    while True:
        now = time.ticks_ms()
        if time.ticks_diff(now, next_hb) >= 0:
            next_hb = time.ticks_add(now, 10000)
            hello = b"AIOS-MIDI-HELLO:" + json.dumps(
                {
                    "name": cfg["node_name"],
                    "board": "pico2w",
                    "ota_url": "http://{}:{}/ota".format(ip_addr, cfg["ota_port"]),
                    "rssi": wlan.status("rssi") if wlan.isconnected() else None,
                }
            ).encode("utf-8")
            try:
                udp.sendto(hello, dest)
            except OSError:
                pass

        # UART MIDI IN -> Wi-Fi UDP -> cachyos
        if uart.any():
            raw = uart.read(64)
            if raw:
                try:
                    udp.sendto(raw, dest)
                except OSError:
                    pass

        # Wi-Fi UDP -> UART MIDI OUT -> Roland KR-177
        try:
            pkt, _ = udp.recvfrom(512)
            if pkt and not pkt.startswith(b"AIOS-MIDI-"):
                uart.write(pkt)
        except OSError:
            pass

        # Non-blocking Wireless OTA HTTP check
        handle_ota_http(ota_srv, cfg, ip_addr)
        time.sleep_ms(1)


if __name__ == "__main__":
    main()
