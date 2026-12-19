#!/usr/bin/env python3
"""tendril_daemon - persistent owner of the Tendril serial port.

The board emits unsolicited events (hb, link_down, link_restored, wifi_up,
loop_err). Nothing reads the port between one-shot CLI runs, so those events
were flushed and lost. This daemon holds the port open, logs every event, and
serves commands over a unix socket so CLI runs never touch the tty directly.

  python3 tendril_daemon.py            # run in foreground
  python3 tendril_daemon.py --status   # is it alive?
  python3 tendril_daemon.py --stop
"""
import json
import os
import socket
import sys
import threading
import time

import tendril

SOCK = os.environ.get("TENDRIL_SOCK", "/tmp/tendril.sock")
PIDF = "/tmp/tendril.pid"

_pending = {}
_plock = threading.Lock()
_ser = None
_stop = threading.Event()


def audit(rec):
    rec["ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        with open(tendril.LOG, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception:
        pass


def reader():
    """Sole reader of the serial port. Routes replies, logs events."""
    while not _stop.is_set():
        try:
            raw = _ser.readline()
        except Exception as e:
            audit({"dir": "daemon", "err": "read:" + str(e)})
            time.sleep(0.5)
            continue
        if not raw:
            continue
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if "ev" in obj:
            audit({"dir": "rx", "resp": obj})
            continue
        rid = obj.get("id")
        with _plock:
            slot = _pending.pop(rid, None)
        if slot is not None:
            slot["resp"] = obj
            slot["done"].set()
        else:
            audit({"dir": "rx", "resp": obj, "orphan": True})


def handle(conn):
    f = conn.makefile("rwb")
    try:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except Exception as e:
                f.write((json.dumps({"ok": False, "err": "badjson:" + str(e)}) + "\n").encode())
                f.flush()
                continue
            rid = req.get("id") or int(time.time() * 1000) % 100000
            req["id"] = rid
            slot = {"done": threading.Event(), "resp": None}
            with _plock:
                _pending[rid] = slot
            audit({"dir": "tx", "req": req})
            try:
                _ser.write((json.dumps(req) + "\n").encode())
                _ser.flush()
            except Exception as e:
                with _plock:
                    _pending.pop(rid, None)
                f.write((json.dumps({"ok": False, "err": "write:" + str(e)}) + "\n").encode())
                f.flush()
                continue
            to = float(req.get("timeout", 20)) + 5
            got = slot["done"].wait(to)
            with _plock:
                _pending.pop(rid, None)
            resp = slot["resp"] if got else {"ok": False, "err": "timeout"}
            if got:
                audit({"dir": "rx", "resp": resp})
            f.write((json.dumps(resp) + "\n").encode())
            f.flush()
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def serve():
    if os.path.exists(SOCK):
        os.unlink(SOCK)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(SOCK)
    os.chmod(SOCK, 0o600)
    srv.listen(8)
    srv.settimeout(1.0)
    while not _stop.is_set():
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            continue
        except Exception:
            break
        threading.Thread(target=handle, args=(conn,), daemon=True).start()
    srv.close()


def main():
    global _ser
    if "--status" in sys.argv:
        if os.path.exists(PIDF):
            pid = open(PIDF).read().strip()
            alive = os.path.exists("/proc/" + pid)
            print(json.dumps({"running": alive, "pid": pid, "sock": os.path.exists(SOCK)}))
            return 0 if alive else 1
        print(json.dumps({"running": False}))
        return 1
    if "--stop" in sys.argv:
        if os.path.exists(PIDF):
            pid = int(open(PIDF).read().strip())
            try:
                os.kill(pid, 15)
                print("stopped", pid)
            except Exception as e:
                print("stop failed", e)
            try:
                os.unlink(PIDF)
            except Exception:
                pass
        return 0

    _ser = tendril.serial.Serial(tendril.PORT, tendril.BAUD, timeout=0.5)
    time.sleep(0.2)
    _ser.reset_input_buffer()
    t = tendril.Tendril.__new__(tendril.Tendril)
    t.s = _ser
    t.seq = 0
    if not t.ensure_agent():
        audit({"dir": "daemon", "err": "agent_unreachable"})
        print("agent unreachable", file=sys.stderr)
        return 1
    open(PIDF, "w").write(str(os.getpid()))
    audit({"dir": "daemon", "ev": "start", "pid": os.getpid()})
    threading.Thread(target=reader, daemon=True).start()
    try:
        serve()
    finally:
        _stop.set()
        audit({"dir": "daemon", "ev": "stop"})
        try:
            os.unlink(SOCK)
        except Exception:
            pass
        try:
            os.unlink(PIDF)
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
