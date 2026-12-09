# tendril_agent.py -- serial-driven network probe agent for Pico 2 W
# Protocol: one JSON object per line on USB CDC stdin/stdout.
# Never crashes: every command is wrapped. Heartbeats when idle.
import os, sys, time, gc, json, select
import supervisor, microcontroller
import wifi, socketpool

HB = 5.0
T0 = time.monotonic()
stats = {"cmds": 0, "errs": 0, "tx": 0, "rx": 0}


def out(o):
    try:
        sys.stdout.write(json.dumps(o) + "\n")
        sys.stdout.flush()
    except Exception:
        pass


def connect():
    ssid = os.getenv("CIRCUITPY_WIFI_SSID")
    pw = os.getenv("CIRCUITPY_WIFI_PASSWORD")
    if not ssid:
        out({"ev": "fatal", "err": "no SSID in settings.toml"})
        return False
    for i in range(20):
        try:
            if wifi.radio.ipv4_address is not None:
                return True
            wifi.radio.connect(ssid, pw, timeout=15)
            out({"ev": "wifi_up", "ip": str(wifi.radio.ipv4_address)})
            return True
        except Exception as e:
            out({"ev": "wifi_retry", "n": i, "err": str(e)})
            time.sleep(3)
    return False


def pool():
    return socketpool.SocketPool(wifi.radio)


def cmd_ping(a):
    return {"ok": True, "pong": True, "up": round(time.monotonic() - T0, 1)}


def cmd_net(a):
    r = wifi.radio
    d = {"ok": True}
    try:
        d["ip"] = str(r.ipv4_address)
    except Exception as e:
        d["ip"] = "err:" + str(e)
    try:
        d["gw"] = str(r.ipv4_gateway)
    except Exception as e:
        d["gw"] = "err:" + str(e)
    try:
        d["mac"] = ":".join("%02x" % b for b in r.mac_address)
    except Exception as e:
        d["mac"] = "err:" + str(e)
    try:
        d["rssi"] = r.ap_info.rssi
    except Exception:
        d["rssi"] = None
    d["connected"] = bool(r.ipv4_address)
    return d


def cmd_scan(a):
    r = wifi.radio
    res = []
    try:
        r.start_scanning()
        dl = time.monotonic() + float(a.get("wait", 6))
        while time.monotonic() < dl:
            time.sleep(0.2)
        for n in r.start_scanning():
            pass
        r.stop_scanning()
        for n in r.start_scanning():
            res.append({"ssid": n.ssid, "rssi": n.rssi, "ch": n.channel})
        r.stop_scanning()
    except Exception as e:
        try:
            r.stop_scanning()
        except Exception:
            pass
        return {"ok": False, "err": str(e), "partial": res}
    return {"ok": True, "n": len(res), "aps": res}


def cmd_dns(a):
    p = pool()
    try:
        addr = p.getaddrinfo(a["host"], int(a.get("port", 80)))[0][-1]
        return {"ok": True, "addr": str(addr[0])}
    except Exception as e:
        return {"ok": False, "err": str(e)}


def cmd_tcp(a):
    host = a["host"]
    port = int(a.get("port", 80))
    data = a.get("data", "").encode()
    to = float(a.get("timeout", 3))
    cap = int(a.get("cap", 4096))
    p = pool()
    s = p.socket(p.AF_INET, p.SOCK_STREAM)
    s.settimeout(to)
    t0 = time.monotonic()
    try:
        s.connect((host, port))
    except Exception as e:
        try:
            s.close()
        except Exception:
            pass
        return {"ok": False, "err": "connect:" + str(e)}
    conn_ms = round((time.monotonic() - t0) * 1000, 1)
    buf = b""
    try:
        if data:
            s.send(data)
            stats["tx"] += len(data)
        while len(buf) < cap:
            try:
                chunk = s.recv(512)
            except Exception:
                break
            if not chunk:
                break
            buf += chunk
            stats["rx"] += len(chunk)
    except Exception as e:
        pass
    try:
        s.close()
    except Exception:
        pass
    txt = buf.decode("utf-8", "replace")
    return {
        "ok": True,
        "conn_ms": conn_ms,
        "bytes": len(buf),
        "text": txt[:cap],
        "hex": buf[:64].hex(),
    }


def cmd_udp(a):
    host = a["host"]
    port = int(a.get("port", 9))
    data = a.get("data", "").encode()
    to = float(a.get("timeout", 2))
    p = pool()
    s = p.socket(p.AF_INET, p.SOCK_DGRAM)
    s.settimeout(to)
    try:
        s.sendto(data, (host, port))
        stats["tx"] += len(data)
        buf, addr = s.recvfrom(1024)
        stats["rx"] += len(buf)
        s.close()
        return {"ok": True, "from": str(addr[0]), "bytes": len(buf), "hex": buf[:64].hex()}
    except Exception as e:
        try:
            s.close()
        except Exception:
            pass
        return {"ok": False, "err": str(e)}


def cmd_stats(a):
    return {
        "ok": True,
        "cmds": stats["cmds"],
        "errs": stats["errs"],
        "tx": stats["tx"],
        "rx": stats["rx"],
        "up": round(time.monotonic() - T0, 1),
        "mem": gc.mem_free(),
    }


def cmd_setwifi(a):
    ssid = a["ssid"]
    pw = a.get("pw", "")
    try:
        with open("/settings.toml", "w") as f:
            f.write('CIRCUITPY_WIFI_SSID = "%s"\n' % ssid)
            f.write('CIRCUITPY_WIFI_PASSWORD = "%s"\n' % pw)
            f.write('PORT = 80\n')
        return {"ok": True, "ssid": ssid, "note": "reload to apply"}
    except Exception as e:
        return {"ok": False, "err": str(e)}


def cmd_reload(a):
    supervisor.reload()
    return {"ok": True}


def cmd_reset(a):
    microcontroller.reset()
    return {"ok": True}


CMDS = {
    "ping": cmd_ping,
    "net": cmd_net,
    "scan": cmd_scan,
    "dns": cmd_dns,
    "tcp": cmd_tcp,
    "udp": cmd_udp,
    "stats": cmd_stats,
    "setwifi": cmd_setwifi,
    "reload": cmd_reload,
    "reset": cmd_reset,
}


def main():
    out({"ev": "boot", "fw": "tendril_agent/1", "ver": sys.implementation.version})
    if not connect():
        out({"ev": "fatal", "err": "wifi failed"})
    out({"ev": "ready", "ip": str(wifi.radio.ipv4_address)})

    poll = select.poll()
    poll.register(sys.stdin, select.POLLIN)
    last_hb = time.monotonic()

    while True:
        try:
            if poll.poll(1000):
                line = sys.stdin.readline()
                if not line:
                    continue
                line = line.strip()
                if not line:
                    continue
                stats["cmds"] += 1
                try:
                    req = json.loads(line)
                except Exception as e:
                    stats["errs"] += 1
                    out({"ok": False, "err": "badjson:" + str(e)})
                    continue
                fn = CMDS.get(req.get("c"))
                if fn is None:
                    stats["errs"] += 1
                    out({"ok": False, "err": "unknown:" + str(req.get("c"))})
                    continue
                try:
                    r = fn(req)
                except Exception as e:
                    stats["errs"] += 1
                    r = {"ok": False, "err": "exc:" + str(e)}
                r["c"] = req.get("c")
                r["id"] = req.get("id")
                out(r)
                gc.collect()
            else:
                if time.monotonic() - last_hb > HB:
                    last_hb = time.monotonic()
                    out({"ev": "hb", "up": round(time.monotonic() - T0, 1), "ip": str(wifi.radio.ipv4_address), "mem": gc.mem_free()})
        except Exception as e:
            stats["errs"] += 1
            out({"ev": "loop_err", "err": str(e)})
            time.sleep(0.5)


main()
