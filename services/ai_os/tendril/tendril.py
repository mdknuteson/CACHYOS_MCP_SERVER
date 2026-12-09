#!/usr/bin/env python3
"""Host-side driver for the Pico 2 W tendril.

Every command and every response is appended to a JSONL audit log so the
operator can watch exactly how the tendril is being used.

Usage:
  ./tendril.py ping
  ./tendril.py net
  ./tendril.py scan
  ./tendril.py tcp 192.168.11.1 80 "GET / HTTP/1.0\r\n\r\n"
  ./tendril.py udp 192.168.11.1 9 ""
  ./tendril.py stats
  ./tendril.py sweep 192.168.11.0/24 --ports 80,443,22
  ./tendril.py watch            # stream heartbeats
"""
import json
import os
import sys
import time

import serial

PORT = os.environ.get("TENDRIL_PORT", "/dev/ttyACM0")
LOG = os.environ.get("TENDRIL_LOG", "/mnt/nvme-fast/cloud-stack/AI_OS_LINUX/tendril/tendril.jsonl")
BAUD = 115200


def audit(rec):
    rec["ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        with open(LOG, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception:
        pass


class Tendril:
    def __init__(self, port=PORT):
        self.s = serial.Serial(port, BAUD, timeout=0.2)
        self.seq = 0
        time.sleep(0.3)
        self.s.write(b"\x03")
        time.sleep(0.4)
        self.s.reset_input_buffer()

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass

    def send(self, cmd, **kw):
        self.seq += 1
        req = {"c": cmd, "id": self.seq}
        req.update(kw)
        audit({"dir": "tx", "req": req})
        self.s.write((json.dumps(req) + "\n").encode())
        self.s.flush()
        return self.seq

    def wait(self, want_id, timeout=20.0):
        """Read lines until the response with matching id arrives."""
        dl = time.monotonic() + timeout
        while time.monotonic() < dl:
            raw = self.s.readline()
            if not raw:
                continue
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            audit({"dir": "rx", "resp": obj})
            if obj.get("id") == want_id:
                return obj
        return {"ok": False, "err": "timeout"}

    def call(self, cmd, timeout=20.0, **kw):
        return self.wait(self.send(cmd, **kw), timeout)


def fmt(o):
    return json.dumps(o, indent=2)


def sweep(t, cidr, ports):
    import ipaddress

    net = ipaddress.ip_network(cidr, strict=False)
    hits = []
    for ip in net.hosts():
        for p in ports:
            r = t.call("tcp", host=str(ip), port=p, timeout=1.2, cap=256)
            if r.get("ok"):
                hits.append({"ip": str(ip), "port": p, "conn_ms": r.get("conn_ms"), "bytes": r.get("bytes")})
                print("HIT %s:%s (%sms, %sB)" % (ip, p, r.get("conn_ms"), r.get("bytes")), flush=True)
    return hits


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    verb = sys.argv[1]
    t = Tendril()
    try:
        if verb == "watch":
            print("streaming (ctrl-c to stop)", flush=True)
            while True:
                raw = t.s.readline()
                if raw:
                    line = raw.decode("utf-8", "replace").strip()
                    if line.startswith("{"):
                        try:
                            audit({"dir": "rx", "resp": json.loads(line)})
                        except Exception:
                            pass
                        print(line, flush=True)
        elif verb == "sweep":
            cidr = sys.argv[2]
            ports = [int(x) for x in (sys.argv[4] if len(sys.argv) > 4 else "80").split(",")]
            hits = sweep(t, cidr, ports)
            print(fmt({"ok": True, "hits": hits}))
        elif verb == "tcp":
            host = sys.argv[2]
            port = int(sys.argv[3]) if len(sys.argv) > 3 else 80
            data = sys.argv[4] if len(sys.argv) > 4 else ""
            print(fmt(t.call("tcp", host=host, port=port, data=data, timeout=4, cap=8192)))
        elif verb == "udp":
            host = sys.argv[2]
            port = int(sys.argv[3]) if len(sys.argv) > 3 else 9
            data = sys.argv[4] if len(sys.argv) > 4 else ""
            print(fmt(t.call("udp", host=host, port=port, data=data)))
        elif verb == "dns":
            print(fmt(t.call("dns", host=sys.argv[2])))
        elif verb == "setwifi":
            print(fmt(t.call("setwifi", ssid=sys.argv[2], pw=sys.argv[3] if len(sys.argv) > 3 else "")))
        else:
            print(fmt(t.call(verb)))
    finally:
        t.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
