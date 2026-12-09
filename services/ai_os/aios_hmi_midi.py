#!/usr/bin/env python3
"""
aios_hmi_midi.py - CrowPanel HMI MIDI bridge engine.

Turns the CrowPanel 7.0 touch panel into a live MIDI controller surface:

  * Always publishes a DAW-visible ALSA sequencer port "AI_OS CrowPanel HMI"
    (virtual port, so Bitwig/Reaper/Ardour/Carla see the panel as a source).
  * Optionally mirrors every event to a real hardware MIDI OUT port
    (Roland KR-177, Pico 2 W, VirMIDI, USB Midi ...).
  * Monitors a hardware MIDI IN port so external gear lights up the panel.
  * Velocity / octave / channel / sustain / panic / all-notes-off.

Pure ALSA sequencer via python-rtmidi. No daemon, no JACK, no config files.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable

try:
    import rtmidi
except Exception:  # pragma: no cover - surfaced in status()
    rtmidi = None  # type: ignore[assignment]

NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
VIRTUAL_PORT_NAME = "AI_OS CrowPanel HMI"
MAX_LOG = 10


def note_name(note: int) -> str:
    if not 0 <= note <= 127:
        return "--"
    return f"{NOTE_NAMES[note % 12]}{note // 12 - 1}"


class MidiEngine:
    """Thread-safe MIDI surface engine for the CrowPanel HMI."""

    def __init__(self, on_event: Callable[[], None] | None = None) -> None:
        self.lock = threading.RLock()
        self.on_event = on_event
        self.vout = None          # virtual port -> DAWs
        self.hout = None          # hardware MIDI OUT
        self.mon = None           # hardware MIDI IN monitor
        self.ports: list[str] = []
        self.selected: str | None = None
        self.octave = 4
        self.velocity = 100
        self.channel = 0
        self.sustain = False
        self.held: dict[int, float] = {}
        self.log: deque[tuple[float, str]] = deque(maxlen=MAX_LOG)
        self.notes_played = 0
        self.last_note: int | None = None
        self.last_note_ts = 0.0
        self.in_count = 0
        self.in_last = ""
        self.error = ""
        self.running = False
        self._watchdog: threading.Thread | None = None

    # -------------------- lifecycle --------------------

    def start(self) -> bool:
        if rtmidi is None:
            self.error = "python-rtmidi not installed"
            return False
        with self.lock:
            if self.running:
                return True
            try:
                self.vout = rtmidi.MidiOut()
                self.vout.open_virtual_port(VIRTUAL_PORT_NAME)
            except Exception as exc:
                self.error = f"virtual port failed: {exc}"
                self.vout = None
                return False
            self.running = True
        self._log(f"virtual port '{VIRTUAL_PORT_NAME}' published")
        self.refresh_ports()
        self._watchdog = threading.Thread(target=self._watchdog_loop, name="midi-watchdog", daemon=True)
        self._watchdog.start()
        return True

    def stop(self) -> None:
        with self.lock:
            self.running = False
        self.panic()
        for attr in ("mon", "hout", "vout"):
            obj = getattr(self, attr)
            if obj is not None:
                self._release(obj)
                setattr(self, attr, None)

    def _watchdog_loop(self) -> None:
        """Release stuck notes (dropped touch-up packets) after 6 s."""
        while self.running:
            time.sleep(0.5)
            now = time.monotonic()
            with self.lock:
                stuck = [n for n, ts in self.held.items() if now - ts > 6.0]
            for n in stuck:
                self.note_off(n)
                self._log(f"watchdog released {note_name(n)}")

    # -------------------- ports --------------------

    @staticmethod
    def _release(obj) -> None:
        """close_port() only detaches the port; the ALSA sequencer client stays
        allocated until delete(). Without this, every port scan / port switch
        leaks a seq client until the sequencer runs out."""
        try:
            obj.close_port()
        except Exception:
            pass
        try:
            obj.delete()
        except Exception:
            pass

    def refresh_ports(self) -> list[str]:
        if rtmidi is None:
            return []
        found: list[str] = []
        try:
            probe = rtmidi.MidiOut()
            try:
                found = [p for p in probe.get_ports() if VIRTUAL_PORT_NAME not in p]
            finally:
                self._release(probe)
        except Exception as exc:
            self.error = f"port scan failed: {exc}"
        with self.lock:
            self.ports = found
        self._log(f"port scan: {len(found)} hardware port(s)")
        return found

    def select_port(self, index: int) -> str:
        with self.lock:
            if not 0 <= index < len(self.ports):
                return f"no port #{index}"
            name = self.ports[index]
        self._close_hw()
        try:
            hout = rtmidi.MidiOut()
            hout.open_port(index)
            mon = rtmidi.MidiIn()
            mon.ignore_types(sysex=True, timing=True, active_sense=True)
            mon.set_callback(self._on_midi_in)
            mon.open_port(index)
        except Exception as exc:
            self.error = f"open '{name}' failed: {exc}"
            self._log(self.error)
            return self.error
        with self.lock:
            self.hout = hout
            self.mon = mon
            self.selected = name
        self._log(f"OUT+IN -> {name}")
        return ""

    def _close_hw(self) -> None:
        with self.lock:
            for attr in ("mon", "hout"):
                obj = getattr(self, attr)
                if obj is not None:
                    self._release(obj)
                    setattr(self, attr, None)
            self.selected = None

    def deselect_port(self) -> None:
        self.all_notes_off()
        self._close_hw()
        self._log("hardware port closed (virtual only)")

    # -------------------- emit --------------------

    def _emit(self, msg: list[int]) -> None:
        with self.lock:
            targets = [t for t in (self.vout, self.hout) if t is not None]
        for t in targets:
            try:
                t.send_message(msg)
            except Exception:
                pass

    def _log(self, text: str) -> None:
        with self.lock:
            self.log.append((time.monotonic(), text))
        self._notify()

    def _notify(self) -> None:
        if self.on_event:
            try:
                self.on_event()
            except Exception:
                pass

    # -------------------- notes --------------------

    def note_on(self, note: int, velocity: int | None = None) -> None:
        if not 0 <= note <= 127:
            return
        vel = self.velocity if velocity is None else velocity
        vel = max(1, min(127, vel))
        with self.lock:
            self.held[note] = time.monotonic()
            self.notes_played += 1
            self.last_note = note
            self.last_note_ts = time.monotonic()
            ch = self.channel
        self._emit([0x90 | ch, note, vel])
        self._log(f"ON  {note_name(note)} v{vel}")
        self._notify()

    def note_off(self, note: int) -> None:
        with self.lock:
            if note not in self.held:
                return
            del self.held[note]
            ch = self.channel
        self._emit([0x80 | ch, note, 0])
        self._notify()

    def all_notes_off(self) -> None:
        with self.lock:
            notes = list(self.held)
            ch = self.channel
        for n in notes:
            self._emit([0x80 | ch, n, 0])
        with self.lock:
            self.held.clear()
        self._notify()

    def panic(self) -> None:
        """All notes off + reset all controllers + sustain up on every channel."""
        for ch in range(16):
            self._emit([0xB0 | ch, 123, 0])
            self._emit([0xB0 | ch, 121, 0])
            self._emit([0xB0 | ch, 64, 0])
        with self.lock:
            self.held.clear()
            self.sustain = False
        self._log("PANIC (all notes off)")
        self._notify()

    def set_sustain(self, on: bool) -> None:
        with self.lock:
            self.sustain = bool(on)
            ch = self.channel
        self._emit([0xB0 | ch, 64, 127 if on else 0])
        self._log(f"sustain {'ON' if on else 'OFF'}")
        self._notify()

    def set_velocity(self, vel: int) -> None:
        with self.lock:
            self.velocity = max(1, min(127, int(vel)))
        self._notify()

    def set_octave(self, octv: int) -> None:
        with self.lock:
            self.octave = max(0, min(8, int(octv)))
        self._notify()

    def set_channel(self, ch: int) -> None:
        self.all_notes_off()
        with self.lock:
            self.channel = max(0, min(15, int(ch)))
        self._notify()

    # -------------------- inbound --------------------

    def _on_midi_in(self, event, _data=None) -> None:
        msg, _delta = event
        if not msg:
            return
        status = msg[0] & 0xF0
        with self.lock:
            self.in_count += 1
            if status == 0x90 and len(msg) >= 3 and msg[2] > 0:
                self.in_last = f"IN {note_name(msg[1])} v{msg[2]}"
                self.last_note = msg[1]
                self.last_note_ts = time.monotonic()
            elif status == 0x80 and len(msg) >= 3:
                self.in_last = f"IN off {note_name(msg[1])}"
            elif status == 0xB0 and len(msg) >= 3:
                self.in_last = f"IN CC{msg[1]}={msg[2]}"
        self._notify()

    # -------------------- status --------------------

    def status(self) -> dict:
        with self.lock:
            now = time.monotonic()
            return {
                "running": self.running,
                "virtual_port": VIRTUAL_PORT_NAME if self.running else "",
                "ports": list(self.ports),
                "selected": self.selected,
                "octave": self.octave,
                "velocity": self.velocity,
                "channel": self.channel,
                "sustain": self.sustain,
                "held": sorted(self.held),
                "notes_played": self.notes_played,
                "last_note": self.last_note,
                "last_note_age": round(now - self.last_note_ts, 2) if self.last_note_ts else None,
                "in_count": self.in_count,
                "in_last": self.in_last,
                "log": [t for _, t in list(self.log)[-MAX_LOG:]],
                "error": self.error,
            }
