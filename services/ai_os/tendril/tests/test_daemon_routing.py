"""Tests for the Tendril daemon routing layer.

These cover the regression that motivated the daemon: unsolicited board events
(hb, link_down, link_restored, wifi_up, loop_err) were flushed and lost because
nothing held the port open between one-shot CLI runs.

No hardware required. The serial port is faked; the daemon's socket protocol is
exercised for real over a temp unix socket.
"""
import json
import os
import socket
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tendril  # noqa: E402


class FakeSerial:
    """Minimal stand-in: records writes, replays queued lines."""

    def __init__(self, *a, **kw):
        self.written = []
        self.lines = []
        self._lock = threading.Lock()

    def write(self, b):
        self.written.append(b)

    def flush(self):
        pass

    def reset_input_buffer(self):
        with self._lock:
            self.lines.clear()

    def readline(self):
        with self._lock:
            if self.lines:
                return self.lines.pop(0)
        time.sleep(0.01)
        return b""

    def close(self):
        pass

    def push(self, obj):
        with self._lock:
            self.lines.append((json.dumps(obj) + "\n").encode())


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolate socket, pidfile and audit log per test."""
    sock = str(tmp_path / "t.sock")
    pidf = str(tmp_path / "t.pid")
    log = str(tmp_path / "t.jsonl")
    monkeypatch.setattr(tendril, "SOCK", sock)
    monkeypatch.setattr(tendril, "PIDF", pidf)
    monkeypatch.setattr(tendril, "LOG", log)
    return {"sock": sock, "pidf": pidf, "log": log}


def _alive(pidf):
    try:
        return os.path.exists("/proc/" + open(pidf).read().strip())
    except Exception:
        return False


def test_daemon_alive_false_without_pidfile(env):
    assert tendril._daemon_alive() is False


def test_daemon_alive_true_for_live_pid(env):
    open(env["pidf"], "w").write(str(os.getpid()))
    assert tendril._daemon_alive() is True


def test_daemon_alive_false_for_dead_pid(env):
    open(env["pidf"], "w").write("999999")
    assert tendril._daemon_alive() is False


def test_init_prefers_socket_when_daemon_live(env, monkeypatch):
    open(env["pidf"], "w").write(str(os.getpid()))
    open(env["sock"], "w").close()
    monkeypatch.setattr(tendril.serial, "Serial", FakeSerial)
    t = tendril.Tendril()
    assert t.sock == env["sock"]
    assert not hasattr(t, "s")


def test_init_falls_back_to_serial_without_daemon(env, monkeypatch):
    monkeypatch.setattr(tendril.serial, "Serial", FakeSerial)
    t = tendril.Tendril()
    assert t.sock is None
    assert isinstance(t.s, FakeSerial)


def test_close_is_noop_in_socket_mode(env, monkeypatch):
    open(env["pidf"], "w").write(str(os.getpid()))
    open(env["sock"], "w").close()
    monkeypatch.setattr(tendril.serial, "Serial", FakeSerial)
    t = tendril.Tendril()
    t.close()  # must not raise on the absent .s


def test_call_daemon_roundtrip(env, monkeypatch):
    """A command sent through the socket returns the daemon's reply."""
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(env["sock"])
    srv.listen(1)
    seen = {}

    def serve():
        conn, _ = srv.accept()
        req = json.loads(conn.makefile("rb").readline())
        seen.update(req)
        conn.sendall((json.dumps({"ok": True, "pong": True, "id": req["id"]}) + "\n").encode())
        conn.close()

    threading.Thread(target=serve, daemon=True).start()
    open(env["pidf"], "w").write(str(os.getpid()))
    monkeypatch.setattr(tendril.serial, "Serial", FakeSerial)

    t = tendril.Tendril()
    out = t.call("ping", timeout=5)
    srv.close()

    assert out["ok"] is True and out["pong"] is True
    assert seen["c"] == "ping"
    assert "id" in seen


def test_call_daemon_forwards_board_timeout(env, monkeypatch):
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(env["sock"])
    srv.listen(1)
    seen = {}

    def serve():
        conn, _ = srv.accept()
        req = json.loads(conn.makefile("rb").readline())
        seen.update(req)
        conn.sendall((json.dumps({"ok": True, "id": req["id"]}) + "\n").encode())
        conn.close()

    threading.Thread(target=serve, daemon=True).start()
    open(env["pidf"], "w").write(str(os.getpid()))
    monkeypatch.setattr(tendril.serial, "Serial", FakeSerial)

    tendril.Tendril().call("net", timeout=5, board_timeout=3)
    srv.close()
    assert seen["timeout"] == 3


def test_call_dead_socket_degrades_to_serial(env, monkeypatch):
    """Stale socket file with no listener must not hang or raise.

    With a usable tty it degrades to direct serial, so the failure surfaces as
    the board's own timeout rather than a daemon error.
    """
    open(env["pidf"], "w").write(str(os.getpid()))
    open(env["sock"], "w").close()
    monkeypatch.setattr(tendril.serial, "Serial", FakeSerial)
    out = tendril.Tendril().call("ping", timeout=1)
    assert out["ok"] is False
    assert out["err"] == "timeout"


def test_call_dead_socket_reports_daemon_err_when_port_busy(env, monkeypatch):
    """Dead socket and no tty: surface the daemon error, do not crash."""
    open(env["pidf"], "w").write(str(os.getpid()))
    open(env["sock"], "w").close()

    def boom(*a, **kw):
        raise OSError("device busy")

    monkeypatch.setattr(tendril.serial, "Serial", boom)
    out = tendril.Tendril().call("ping", timeout=1)
    assert out["ok"] is False
    assert out["err"].startswith("daemon:")


def test_daemon_logs_unsolicited_events(env, monkeypatch):
    """The regression: events must land in the audit log with no client."""
    import tendril_daemon as d

    fake = FakeSerial()
    monkeypatch.setattr(d, "_ser", fake)
    monkeypatch.setattr(d, "_stop", threading.Event())
    monkeypatch.setattr(d, "audit", lambda rec: open(env["log"], "a").write(json.dumps(rec) + "\n"))

    fake.push({"ev": "hb", "up": 12.0, "mem": 400000})
    fake.push({"ev": "link_down"})
    th = threading.Thread(target=d.reader, daemon=True)
    th.start()
    time.sleep(0.4)
    d._stop.set()
    th.join(timeout=2)

    rows = [json.loads(x) for x in open(env["log"]) if x.strip()]
    evs = [r["resp"]["ev"] for r in rows if "resp" in r and "ev" in r["resp"]]
    assert evs == ["hb", "link_down"]


def test_daemon_routes_reply_to_pending_slot(env, monkeypatch):
    import tendril_daemon as d

    fake = FakeSerial()
    monkeypatch.setattr(d, "_ser", fake)
    monkeypatch.setattr(d, "_stop", threading.Event())
    monkeypatch.setattr(d, "audit", lambda rec: None)

    slot = {"done": threading.Event(), "resp": None}
    d._pending[7] = slot
    fake.push({"ok": True, "id": 7, "pong": True})
    th = threading.Thread(target=d.reader, daemon=True)
    th.start()
    assert slot["done"].wait(2) is True
    d._stop.set()
    th.join(timeout=2)

    assert slot["resp"]["pong"] is True
    assert 7 not in d._pending


def test_daemon_marks_orphan_replies(env, monkeypatch):
    import tendril_daemon as d

    fake = FakeSerial()
    monkeypatch.setattr(d, "_ser", fake)
    monkeypatch.setattr(d, "_stop", threading.Event())
    rows = []
    monkeypatch.setattr(d, "audit", lambda rec: rows.append(rec))

    fake.push({"ok": True, "id": 4242})
    th = threading.Thread(target=d.reader, daemon=True)
    th.start()
    time.sleep(0.3)
    d._stop.set()
    th.join(timeout=2)

    assert any(r.get("orphan") for r in rows)


def test_daemon_ignores_non_json_noise(env, monkeypatch):
    import tendril_daemon as d

    fake = FakeSerial()
    monkeypatch.setattr(d, "_ser", fake)
    monkeypatch.setattr(d, "_stop", threading.Event())
    rows = []
    monkeypatch.setattr(d, "audit", lambda rec: rows.append(rec))

    fake.lines.append(b"boot banner\n")
    fake.lines.append(b"{broken\n")
    th = threading.Thread(target=d.reader, daemon=True)
    th.start()
    time.sleep(0.3)
    d._stop.set()
    th.join(timeout=2)

    assert rows == []


def test_call_falls_back_to_serial_on_dead_socket(env, monkeypatch):
    """Stale pidfile + dead socket must degrade to direct serial, not fail."""
    open(env["pidf"], "w").write(str(os.getpid()))
    open(env["sock"], "w").close()  # no listener
    monkeypatch.setattr(tendril.serial, "Serial", FakeSerial)

    t = tendril.Tendril()
    assert t.sock == env["sock"]

    # Direct path: send() writes to the fake port, wait() reads the reply.
    def fake_send(cmd, **kw):
        t.s.write((json.dumps({"c": cmd, "id": t.seq}) + "\n").encode())
        t.s.push({"ok": True, "pong": True, "id": t.seq})
        return t.seq

    monkeypatch.setattr(t, "send", fake_send)
    out = t.call("ping", timeout=2)

    assert out["ok"] is True and out["pong"] is True
    assert t.sock is None  # permanently degraded for this instance
    assert t.s.written


def test_attach_serial_false_when_port_busy(env, monkeypatch):
    def boom(*a, **kw):
        raise OSError("device busy")

    monkeypatch.setattr(tendril.serial, "Serial", boom)
    t = tendril.Tendril.__new__(tendril.Tendril)
    t.sock = "/tmp/x.sock"
    assert t._attach_serial() is False
    assert t.sock == "/tmp/x.sock"
