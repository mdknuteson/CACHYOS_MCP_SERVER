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
import fcntl
import json
import os
import socket
import sys
import threading
import time

import tendril

def _rt_dir():
    """Pick a rendezvous dir that is shared between the systemd user manager
    and interactive shells. /tmp is NOT safe: the user manager and the
    antigravity-web-console service each get a private tmpfs, so a socket bound
    in one /tmp is invisible (ECONNREFUSED) to clients in the other.
    /run/user/<uid> is a single shared tmpfs, so prefer it."""
    for cand in (os.environ.get("XDG_RUNTIME_DIR"), "/run/user/%d" % os.getuid()):
        if cand and os.path.isdir(cand) and os.access(cand, os.W_OK):
            return cand
    return "/tmp"


_RT = _rt_dir()
SOCK = os.environ.get("TENDRIL_SOCK", os.path.join(_RT, "tendril.sock"))
PIDF = os.path.join(_RT, "tendril.pid")

_pending = {}
_subs = set()
_sublock = threading.Lock()
_own_ino = None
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


def broadcast(obj):
    """Fan an unsolicited board event out to every subscribed client."""
    data = (json.dumps(obj) + "\n").encode()
    with _sublock:
        dead = []
        for c in _subs:
            try:
                c.sendall(data)
            except Exception:
                dead.append(c)
        for c in dead:
            _subs.discard(c)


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
            broadcast(obj)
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
            if req.get("c") == "subscribe":
                f.write((json.dumps({"ok": True, "c": "subscribe", "sub": True}) + "\n").encode())
                f.flush()
                with _sublock:
                    _subs.add(conn)
                audit({"dir": "daemon", "ev": "subscribe"})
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
        with _sublock:
            _subs.discard(conn)
        try:
            conn.close()
        except Exception:
            pass


def serve():
    global _own_ino
    if os.path.exists(SOCK):
        os.unlink(SOCK)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(SOCK)
    os.chmod(SOCK, 0o600)
    try:
        _own_ino = os.stat(SOCK).st_ino
    except OSError:
        _own_ino = None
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

    # Exclusive lock: a second daemon must fail fast instead of unlinking the
    # live daemon's socket and orphaning it (that left a dead socket on disk
    # while the real daemon kept running, so every CLI call fell back to the
    # tty and collided).
    lockf = open(os.path.join(_RT, "tendril.lock"), "w")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another daemon holds the lock", file=sys.stderr)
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
            # Only unlink if the path still points at our own socket. A dying
            # daemon must not delete the socket a freshly started daemon just
            # bound, or the path is left dangling and every client gets
            # ECONNREFUSED while the live daemon keeps listening on an
            # unreachable inode.
            if _own_ino is not None and os.stat(SOCK).st_ino == _own_ino:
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
