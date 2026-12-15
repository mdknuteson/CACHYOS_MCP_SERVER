"""Port resolution: pick the tty that speaks tendril, not the first ACM node.

Regression: a second CDC-ACM device on the bus (debug console, second board)
made every command time out silently because /dev/ttyACM0 was opened blind.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tendril  # noqa: E402


class ProbeSerial:
    """Answers ping only when the port is in the 'good' set."""

    good = set()

    def __init__(self, port, *a, **kw):
        self.port = port
        self._out = []

    def write(self, b):
        if self.port in self.good:
            self._out.append((json.dumps({"pong": True, "fw": "x"}) + "\n").encode())

    def flush(self):
        pass

    def reset_input_buffer(self):
        pass

    def readline(self):
        return self._out.pop(0) if self._out else b""

    def close(self):
        pass


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.delenv("TENDRIL_PORT", raising=False)
    monkeypatch.setattr(tendril.serial, "Serial", ProbeSerial)
    monkeypatch.setattr(tendril, "_resolved", {"port": None})
    monkeypatch.setattr(tendril.glob, "glob", lambda pat: ["/dev/ttyACM0", "/dev/ttyACM1"]
                        if pat == "/dev/ttyACM*" else [])
    return ProbeSerial


def test_skips_silent_node(fake):
    fake.good = {"/dev/ttyACM1"}
    assert tendril.resolve_port(force=True) == "/dev/ttyACM1"


def test_prefers_first_answering_node(fake):
    fake.good = {"/dev/ttyACM0", "/dev/ttyACM1"}
    assert tendril.resolve_port(force=True) == "/dev/ttyACM0"


def test_no_answer_returns_default(fake):
    fake.good = set()
    assert tendril.resolve_port(force=True) == tendril.PORT


def test_env_override_wins(fake, monkeypatch):
    """An explicit TENDRIL_PORT still beats autodetection while it answers."""
    fake.good = {"/dev/ttyUSB9", "/dev/ttyACM1"}
    monkeypatch.setenv("TENDRIL_PORT", "/dev/ttyUSB9")
    monkeypatch.setattr(tendril.os.path, "exists", lambda p: p == "/dev/ttyUSB9")
    assert tendril.resolve_port(force=True) == "/dev/ttyUSB9"


def test_silent_env_falls_through_when_forced(fake, monkeypatch):
    """A node that exists but never pongs must not shadow a live board."""
    fake.good = {"/dev/ttyACM1"}
    monkeypatch.setenv("TENDRIL_PORT", "/dev/ttyUSB9")
    monkeypatch.setattr(tendril.os.path, "exists", lambda p: p == "/dev/ttyUSB9")
    assert tendril.resolve_port(force=True) == "/dev/ttyACM1"


def test_stale_env_falls_through_to_live_node(fake, monkeypatch):
    """A dead TENDRIL_PORT must not shadow a board that is actually there.

    Regression: the user manager kept TENDRIL_PORT=/dev/pts/4 from an earlier
    session. The pty was long gone, the env value was returned blind, and every
    command failed against a node that no longer existed.
    """
    fake.good = {"/dev/ttyACM1"}
    monkeypatch.setenv("TENDRIL_PORT", "/dev/pts/4")
    monkeypatch.setattr(tendril.os.path, "exists", lambda p: p != "/dev/pts/4")
    assert tendril.resolve_port(force=True) == "/dev/ttyACM1"


def test_stale_env_returned_when_nothing_answers(fake, monkeypatch):
    """With no live node, report the port the operator asked for."""
    fake.good = set()
    monkeypatch.setenv("TENDRIL_PORT", "/dev/pts/4")
    monkeypatch.setattr(tendril.os.path, "exists", lambda p: p != "/dev/pts/4")
    assert tendril.resolve_port(force=True) == "/dev/pts/4"


def test_cached_port_reused(fake, monkeypatch):
    fake.good = {"/dev/ttyACM1"}
    monkeypatch.setattr(tendril.os.path, "exists", lambda p: True)
    assert tendril.resolve_port(force=True) == "/dev/ttyACM1"
    fake.good = set()
    assert tendril.resolve_port() == "/dev/ttyACM1"


def test_probe_rejects_echo_only_node(fake):
    fake.good = set()
    assert tendril._probe("/dev/ttyACM1") is False
