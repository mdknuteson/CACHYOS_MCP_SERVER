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

import socket
import serial

PORT = os.environ.get("TENDRIL_PORT", "/dev/ttyACM0")
SOCK = os.environ.get("TENDRIL_SOCK", "/tmp/tendril.sock")
PIDF = "/tmp/tendril.pid"


def _daemon_alive():
    try:
        pid = int(open(PIDF).read().strip())
        return os.path.exists("/proc/" + str(pid))
    except Exception:
        return False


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
    def __init__(self, port=PORT, autostart=True):
        self.sock = None
        if os.path.exists(SOCK) and _daemon_alive():
            self.sock = SOCK
            self.seq = 0
            return
        self.s = serial.Serial(port, BAUD, timeout=0.2)
        self.seq = 0
        time.sleep(0.2)
        self.s.reset_input_buffer()
        if autostart:
            self.ensure_agent()

    def _drain(self, secs=0.4):
        dl = time.monotonic() + secs
        while time.monotonic() < dl:
            self.s.readline()

    def ensure_agent(self):
        """Make sure the agent loop is running, not a bare REPL.

        A hard reset, a Ctrl-C, or a crash leaves the board at `>>>` where it
        answers nothing. Probe with ping; if it does not answer, send Ctrl-B
        (friendly REPL) then Ctrl-D (soft reset -> runs main.py) and re-probe.
        """
        for attempt in range(3):
            if self._probe():
                return True
            self.s.write(b"\x02")
            time.sleep(0.2)
            self.s.write(b"\x04")
            self.s.flush()
            self._drain(1.5)
        return self._probe()

    def _probe(self):
        try:
            self.s.reset_input_buffer()
            self.s.write(b'{"c":"ping","id":0}\n')
            self.s.flush()
            dl = time.monotonic() + 3.0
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
                if obj.get("pong"):
                    return True
        except Exception:
            pass
        return False

    def close(self):
        if self.sock is not None:
            return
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
        """Read lines until the response with matching id (and an ok/err status) arrives."""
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
            if "ok" not in obj and "ev" not in obj:
                continue
            audit({"dir": "rx", "resp": obj})
            if obj.get("id") == want_id and "ok" in obj:
                return obj
        return {"ok": False, "err": "timeout"}

    def call(self, cmd, timeout=20.0, board_timeout=None, **kw):
        """Send a command and wait for its reply.

        `timeout` is the host-side wait budget. `board_timeout` is forwarded to
        the agent as its own socket timeout. They are deliberately separate:
        the host budget must always exceed the board's, or the driver gives up
        while the agent is still blocked and the serial stream desyncs.
        """
        if board_timeout is not None:
            kw["timeout"] = board_timeout
        budget = timeout
        if board_timeout is not None:
            budget = max(timeout, float(board_timeout) + 5.0)
        if self.sock is not None:
            out = self._call_daemon(cmd, budget, **kw)
            if not str(out.get("err", "")).startswith("daemon:"):
                return out
            # Socket is dead (stale pidfile, reused pid, crashed daemon).
            # Drop to direct serial rather than failing the command.
            if self._attach_serial():
                return self.wait(self.send(cmd, **kw), budget)
            return out
        return self.wait(self.send(cmd, **kw), budget)

    def _attach_serial(self):
        """Open the tty directly. False if the port is still held."""
        try:
            self.s = serial.Serial(PORT, BAUD, timeout=0.2)
            self.sock = None
            self.seq = 0
            time.sleep(0.2)
            return True
        except Exception:
            return False

    def _call_daemon(self, cmd, budget, **kw):
        """Route through the daemon so unsolicited events keep being logged."""
        self.seq += 1
        req = {"c": cmd, "id": self.seq}
        req.update(kw)
        try:
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.settimeout(budget + 5)
            c.connect(self.sock)
            c.sendall((json.dumps(req) + "\n").encode())
            buf = b""
            while b"\n" not in buf:
                chunk = c.recv(65536)
                if not chunk:
                    break
                buf += chunk
            c.close()
            return json.loads(buf.split(b"\n")[0].decode("utf-8", "replace"))
        except Exception as e:
            return {"ok": False, "err": "daemon:" + str(e)}


def fmt(o):
    return json.dumps(o, indent=2)


def sweep(t, cidr, ports):
    import ipaddress

    net = ipaddress.ip_network(cidr, strict=False)
    hits = []
    for ip in net.hosts():
        for p in ports:
            r = t.call("tcp", host=str(ip), port=p, board_timeout=1.2, cap=256)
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
            cidr = sys.argv[2] if len(sys.argv) > 2 else "192.168.8.0/24"
            ports = [int(x) for x in (sys.argv[3] if len(sys.argv) > 3 else "80").split(",")]
            hits = sweep(t, cidr, ports)
            print(fmt({"ok": True, "hits": hits}))
        elif verb == "tcp":
            host = sys.argv[2]
            port = int(sys.argv[3]) if len(sys.argv) > 3 else 80
            data = sys.argv[4] if len(sys.argv) > 4 else ""
            print(fmt(t.call("tcp", host=host, port=port, data=data, board_timeout=4, cap=8192)))
        elif verb == "udp":
            host = sys.argv[2]
            port = int(sys.argv[3]) if len(sys.argv) > 3 else 9
            data = sys.argv[4] if len(sys.argv) > 4 else ""
            print(fmt(t.call("udp", host=host, port=port, data=data, board_timeout=2)))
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
