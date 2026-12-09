#!/usr/bin/env python3
"""
aios_piano.py - Live MIDI Performance, Interactive Piano Teacher & Auto-Accompanist
for the Roland KR-177 88-Key Digital Piano (USB-MIDI /dev/snd/midiC*D*).

Features:
  1. Direct RawMIDI I/O (/dev/snd/midiC3D0, zero external daemon) with real-time MIDI IN reader,
     expressive MIDI OUT (velocity curves, rolled chords, CC 64 sustain pedal, Roland GS voices),
     and guaranteed All-Notes-Off panic cleanup.
  2. Built-in expressive piano repertoire + uploaded .mid/.midi library + song queue +
     AI Composer/Arranger (via aios-router) that generates playable LH/RH piano scores.
  3. Interactive Learning & Duet Modes:
     - Concert (Mack plays both hands)
     - Duet RH (You play Right Hand, Mack plays Left Hand live on the Roland)
     - Duet LH (You play Left Hand, Mack plays Right Hand live on the Roland)
     - Wait Mode (Mack holds at your assigned hand's notes until you play them on the Roland!)
     - Tempo scaling (30%-150%), Transpose (-12..+12), A-B bar looping, live chord detector.
  4. Auto-Accompanist ("Futz / Jam Mode"):
     - Smart Follow (detects melody/notes anywhere and glides lush chords underneath on Ch 2)
     - Split-Key Arranger (play a bass note below split point -> instant full voicings/arpeggios/blues/jazz)
     - Styles: warm_roll, ballad_arp, whiskey_blues, night_jazz, bossa_pulse
  5. Real-time SSE event broadcast for the 88-key tablet/laptop music-stand UI (/piano).
"""

from __future__ import annotations

import base64
import glob
import io
import json
import math
import os
import queue
import random
import select
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import mido

LIBRARY_DIR = Path(os.environ.get("AIOS_MIDI_LIBRARY", "/mnt/nvme-fast/scratch/midi_library"))
ROUTER_CHAT_URL = os.environ.get("AIOS_ROUTER_URL", "http://127.0.0.1:8099") + "/v1/chat/completions"

NOTE_NAMES = ["C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]

# Roland GS / General MIDI curated piano & backing voices
GM_VOICES: list[dict[str, Any]] = [
    {"program": 0, "name": "Acoustic Grand Piano"},
    {"program": 1, "name": "Bright Acoustic Piano"},
    {"program": 2, "name": "Electric Grand Piano"},
    {"program": 4, "name": "Rhodes Electric Piano"},
    {"program": 5, "name": "DX Chorused EP"},
    {"program": 11, "name": "Vibraphone"},
    {"program": 16, "name": "Drawbar Organ"},
    {"program": 19, "name": "Church Organ"},
    {"program": 24, "name": "Nylon Acoustic Guitar"},
    {"program": 32, "name": "Acoustic Upright Bass"},
    {"program": 33, "name": "Finger Electric Bass"},
    {"program": 48, "name": "Warm String Ensemble"},
    {"program": 49, "name": "Slow Strings"},
    {"program": 88, "name": "New Age Pad"},
    {"program": 89, "name": "Warm Pad"},
]

ACCOMP_STYLES: list[dict[str, str]] = [
    {"id": "warm_roll", "label": "Warm Rolled Chords", "desc": "Lush rolled piano voicings with soft sustain on chord changes"},
    {"id": "ballad_arp", "label": "Ballad Arpeggio", "desc": "Flowing broken-chord accompaniment pattern at your BPM"},
    {"id": "whiskey_blues", "label": "Smoky Whiskey Blues", "desc": "Slow swung 7th/9th blues comping & walking root movement"},
    {"id": "night_jazz", "label": "Late-Night Jazz", "desc": "Soft 7th/9th lounge voicings with gentle syncopated comping"},
    {"id": "bossa_pulse", "label": "Bossa / Soft Pulse", "desc": "Gentle syncopated chord pulse"},
]

KEY_SCALES: dict[str, tuple[int, list[int], str]] = {
    "auto": (0, [0, 2, 4, 5, 7, 9, 11], "major"),
    "C": (0, [0, 2, 4, 5, 7, 9, 11], "major"),
    "G": (7, [0, 2, 4, 5, 7, 9, 11], "major"),
    "D": (2, [0, 2, 4, 5, 7, 9, 11], "major"),
    "A": (9, [0, 2, 4, 5, 7, 9, 11], "major"),
    "F": (5, [0, 2, 4, 5, 7, 9, 11], "major"),
    "Bb": (10, [0, 2, 4, 5, 7, 9, 11], "major"),
    "Am": (9, [0, 2, 3, 5, 7, 8, 10], "minor"),
    "Dm": (2, [0, 2, 3, 5, 7, 8, 10], "minor"),
    "Em": (4, [0, 2, 3, 5, 7, 8, 10], "minor"),
    "Cm": (0, [0, 2, 3, 5, 7, 8, 10], "minor"),
    "C#m": (1, [0, 2, 3, 5, 7, 8, 10], "minor"),
}


def note_name(n: int) -> str:
    return f"{NOTE_NAMES[n % 12]}{(n // 12) - 1}"


def detect_chord_name(notes: list[int]) -> str:
    """Identify a chord name from a set of held MIDI notes."""
    if not notes:
        return ""
    uniq = sorted({n % 12 for n in notes})
    if len(uniq) == 1:
        return note_name(min(notes))
    if len(uniq) == 2:
        iv = (uniq[1] - uniq[0]) % 12
        names = {3: "m3", 4: "M3", 5: "4", 7: "5", 10: "7"}
        return f"{NOTE_NAMES[min(notes) % 12]} {names.get(iv, '')}".strip()

    templates = [
        ("maj9", {0, 4, 7, 11, 2}),
        ("m9", {0, 3, 7, 10, 2}),
        ("9", {0, 4, 7, 10, 2}),
        ("maj7", {0, 4, 7, 11}),
        ("m7", {0, 3, 7, 10}),
        ("7", {0, 4, 7, 10}),
        ("m7b5", {0, 3, 6, 10}),
        ("dim7", {0, 3, 6, 9}),
        ("add9", {0, 4, 7, 2}),
        ("sus4", {0, 5, 7}),
        ("sus2", {0, 2, 7}),
        ("dim", {0, 3, 6}),
        ("aug", {0, 4, 8}),
        ("m", {0, 3, 7}),
        ("", {0, 4, 7}),
    ]
    bass_pc = min(notes) % 12
    best = ("", -1)
    pc_set = set(uniq)
    for root in uniq:
        rel = {(p - root) % 12 for p in pc_set}
        for suf, tmpl in templates:
            overlap = len(rel & tmpl)
            extra = len(rel - tmpl)
            missing = len(tmpl - rel)
            score = overlap * 4 - extra * 3 - missing * 2 + (2 if root == bass_pc else 0)
            if score > best[1] and overlap >= min(3, len(tmpl)):
                slash = f"/{NOTE_NAMES[bass_pc]}" if root != bass_pc else ""
                best = (f"{NOTE_NAMES[root]}{suf}{slash}", score)
    return best[0] or " ".join(NOTE_NAMES[p] for p in uniq[:4])


# ======================================================================
# BUILT-IN EXPRESSIVE PIANO REPERTOIRE
# Each event: {"t": sec, "dur": sec, "note": int, "vel": int, "hand": "lh"|"rh"}
# Plus optional pedal events: {"t": sec, "val": 0..127}
# ======================================================================


def _build_piece(
    piece_id: str,
    title: str,
    artist: str,
    bpm: float,
    key: str,
    difficulty: str,
    mood: str,
    bars_spec: list[dict[str, Any]],
) -> dict[str, Any]:
    """Expand a musical bar specification into expressive timed notes + CC64 pedal."""
    beat_sec = 60.0 / bpm
    notes: list[dict[str, Any]] = []
    pedals: list[dict[str, Any]] = []
    t_bar = 0.0
    for bar_idx, bar in enumerate(bars_spec):
        beats = float(bar.get("beats", 4.0))
        if bar.get("pedal", True):
            # Clean re-pedaling slightly after downbeat so harmony never blurs
            if bar_idx > 0:
                pedals.append({"t": round(max(0.0, t_bar - 0.03), 4), "val": 0})
            pedals.append({"t": round(t_bar + 0.04, 4), "val": 127})
        for hand in ("lh", "rh"):
            for ev in bar.get(hand) or []:
                b_off = float(ev[0])
                dur_b = float(ev[1])
                pitches = ev[2] if isinstance(ev[2], (list, tuple)) else [ev[2]]
                base_vel = int(ev[3]) if len(ev) > 3 else (60 if hand == "lh" else 76)
                roll = float(ev[4]) if len(ev) > 4 else (0.024 if len(pitches) >= 3 else 0.0)
                for idx, pitch in enumerate(pitches):
                    t_note = t_bar + b_off * beat_sec + idx * roll
                    # Gentle phrasing contour (slight arc across the bar)
                    contour = int(round(math.sin((b_off / max(beats, 1.0)) * math.pi) * 5))
                    vel = max(24, min(116, base_vel + contour + (3 if idx == len(pitches) - 1 and hand == "rh" else 0)))
                    notes.append({
                        "t": round(t_note, 4),
                        "dur": round(max(0.12, dur_b * beat_sec * 0.94), 4),
                        "note": int(pitch),
                        "vel": vel,
                        "hand": hand,
                    })
        t_bar += beats * beat_sec
    pedals.append({"t": round(t_bar + 0.35, 4), "val": 0})
    notes.sort(key=lambda x: (x["t"], x["note"]))
    return {
        "id": piece_id,
        "title": title,
        "artist": artist,
        "source": "builtin",
        "bpm": bpm,
        "key": key,
        "difficulty": difficulty,
        "mood": mood,
        "duration": round(t_bar + 0.5, 2),
        "notes": notes,
        "pedals": pedals,
    }


def _make_builtin_repertoire() -> list[dict[str, Any]]:
    # 1. Midnight Ranch Blues (A minor slow smoky blues — 12 bars)
    blues_bars = [
        # Bar 1: Am9
        {"lh": [(0, 2, [45, 52, 55], 58, 0.03), (2, 2, [52, 55, 59], 54, 0.02)],
         "rh": [(0.5, 1.0, 69, 76), (1.5, 0.5, 72, 74), (2.0, 1.5, 76, 82), (3.5, 0.5, 75, 72)]},
        # Bar 2: Am7 -> D9
        {"lh": [(0, 2, [45, 52, 55], 56, 0.03), (2, 2, [50, 54, 57, 60], 58, 0.025)],
         "rh": [(0, 1.5, 74, 78), (1.5, 0.5, 72, 72), (2.0, 1.5, 69, 75), (3.5, 0.5, 67, 68)]},
        # Bar 3: Am9
        {"lh": [(0, 2, [45, 52, 55, 59], 56, 0.03), (2, 2, [48, 52, 55], 52, 0.02)],
         "rh": [(0, 2.0, [64, 69], 74, 0.02), (2.0, 1.0, 72, 78), (3.0, 1.0, 74, 80)]},
        # Bar 4: Am7 -> A7b9 turnaround into Dm
        {"lh": [(0, 2, [45, 52, 55], 56, 0.025), (2, 2, [45, 55, 61], 60, 0.025)],
         "rh": [(0, 1.0, 76, 82), (1.0, 1.0, 75, 78), (2.0, 1.0, 74, 76), (3.0, 1.0, 72, 74)]},
        # Bar 5: Dm9
        {"lh": [(0, 2, [50, 57, 60, 64], 58, 0.03), (2, 2, [50, 57, 60], 54, 0.02)],
         "rh": [(0, 1.5, 69, 80), (1.5, 0.5, 72, 76), (2.0, 1.5, 74, 84), (3.5, 0.5, 77, 80)]},
        # Bar 6: Dm9 -> G13
        {"lh": [(0, 2, [50, 57, 60], 56, 0.025), (2, 2, [43, 53, 59, 64], 58, 0.03)],
         "rh": [(0, 1.0, 76, 82), (1.0, 1.0, 74, 78), (2.0, 2.0, [67, 72], 74, 0.02)]},
        # Bar 7: Am9
        {"lh": [(0, 2, [45, 52, 55, 59], 56, 0.03), (2, 2, [48, 55, 59], 54, 0.02)],
         "rh": [(0, 1.5, 72, 78), (1.5, 0.5, 71, 74), (2.0, 2.0, 69, 76)]},
        # Bar 8: F#m7b5 -> B7
        {"lh": [(0, 2, [42, 48, 52, 57], 56, 0.025), (2, 2, [47, 51, 57, 60], 58, 0.025)],
         "rh": [(0.5, 1.0, 72, 78), (1.5, 0.5, 74, 80), (2.0, 2.0, 75, 84)]},
        # Bar 9: Fmaj7
        {"lh": [(0, 4, [41, 48, 52, 57], 60, 0.035)],
         "rh": [(0, 1.5, 76, 84), (1.5, 0.5, 74, 78), (2.0, 1.0, 72, 76), (3.0, 1.0, 69, 74)]},
        # Bar 10: E7#9
        {"lh": [(0, 2, [40, 47, 50, 56], 62, 0.03), (2, 2, [40, 50, 56, 59], 58, 0.025)],
         "rh": [(0, 1.5, 71, 82), (1.5, 0.5, 74, 80), (2.0, 2.0, [68, 75], 82, 0.025)]},
        # Bar 11: Am9 -> Fmaj7
        {"lh": [(0, 2, [45, 52, 55, 59], 56, 0.03), (2, 2, [41, 48, 52, 57], 54, 0.03)],
         "rh": [(0, 2.0, [69, 76], 76, 0.03), (2.0, 2.0, [69, 72], 70, 0.03)]},
        # Bar 12: E7b9 -> Am9 resolve
        {"lh": [(0, 2, [40, 47, 50, 56], 54, 0.03), (2, 2, [45, 52, 55, 59], 52, 0.04)],
         "rh": [(0, 1.5, 71, 72), (1.5, 0.5, 68, 68), (2.0, 2.5, [64, 69, 72, 76], 70, 0.045)]},
    ]

    # 2. Moonlight Nocturne (C# minor flowing triplets — Beethoven-inspired)
    def _trip(chord: list[int], repeats: int = 4, vel: int = 56) -> list[tuple[Any, ...]]:
        out = []
        for r in range(repeats):
            for i, p in enumerate(chord):
                out.append((r + i / 3.0, 0.36, p, vel + (i * 3)))
        return out

    nocturne_bars = [
        {"lh": [(0, 4, [37, 49], 54, 0.02)], "rh": _trip([56, 61, 64], 4, 54)},
        {"lh": [(0, 4, [35, 47], 52, 0.02)], "rh": _trip([56, 61, 64], 4, 52)},
        {"lh": [(0, 2, [33, 45], 54, 0.02), (2, 2, [30, 42], 54, 0.02)],
         "rh": _trip([57, 61, 64], 2, 56) + _trip([57, 62, 66], 2, 58)},
        {"lh": [(0, 2, [32, 44], 55, 0.02), (2, 2, [32, 44], 53, 0.02)],
         "rh": _trip([56, 60, 66], 2, 58) + _trip([56, 61, 64], 2, 54)},
        {"lh": [(0, 4, [37, 49], 56, 0.02)],
         "rh": _trip([56, 61, 64], 4, 52) + [(3.0, 0.75, 68, 76), (3.75, 0.25, 68, 74)]},
        {"lh": [(0, 4, [35, 47], 56, 0.02)],
         "rh": _trip([56, 61, 64], 4, 52) + [(0.0, 3.0, 68, 78), (3.0, 0.75, 68, 74), (3.75, 0.25, 68, 72)]},
        {"lh": [(0, 4, [33, 45], 58, 0.02)],
         "rh": _trip([57, 61, 64], 4, 54) + [(0.0, 2.0, 69, 80), (2.0, 2.0, 69, 76)]},
        {"lh": [(0, 2, [32, 44], 58, 0.02), (2, 2, [37, 49], 52, 0.03)],
         "rh": _trip([56, 60, 63], 2, 56) + [(0.0, 2.0, 68, 78), (2.0, 2.5, [56, 61, 64, 68], 66, 0.045)]},
    ]

    # 3. Whiskey & Rain (Late-Night Jazz Ballad in F major / Dm9)
    jazz_bars = [
        {"lh": [(0, 4, [50, 57, 60, 64], 54, 0.035)],
         "rh": [(0.5, 1.5, 69, 76), (2.0, 1.0, 72, 78), (3.0, 1.0, 74, 80)]},
        {"lh": [(0, 4, [43, 53, 59, 64], 54, 0.035)],
         "rh": [(0, 2.0, 76, 82), (2.0, 1.0, 74, 76), (3.0, 1.0, 72, 74)]},
        {"lh": [(0, 4, [48, 55, 59, 64], 52, 0.035)],
         "rh": [(0, 2.5, [67, 71], 74, 0.025), (2.5, 0.5, 69, 72), (3.0, 1.0, 72, 76)]},
        {"lh": [(0, 4, [45, 55, 61, 64], 55, 0.035)],
         "rh": [(0, 2.0, 74, 78), (2.0, 1.5, 73, 74), (3.5, 0.5, 72, 72)]},
        {"lh": [(0, 4, [46, 53, 57, 62], 54, 0.035)],
         "rh": [(0, 1.5, 74, 80), (1.5, 0.5, 72, 76), (2.0, 2.0, 69, 76)]},
        {"lh": [(0, 4, [45, 52, 55, 60], 52, 0.035)],
         "rh": [(0, 1.5, 67, 74), (1.5, 0.5, 69, 76), (2.0, 2.0, 72, 78)]},
        {"lh": [(0, 2, [43, 53, 58, 62], 54, 0.03), (2, 2, [48, 55, 58, 64], 56, 0.03)],
         "rh": [(0, 2.0, 74, 80), (2.0, 1.0, 72, 76), (3.0, 1.0, 70, 74)]},
        {"lh": [(0, 4, [41, 48, 52, 57, 60], 52, 0.045)],
         "rh": [(0, 3.5, [65, 69, 72, 76], 72, 0.05)]},
    ]

    # 4. Autumn Preludes (Lyrical Romantic Study in C Major — great beginner/intermediate duet!)
    prelude_bars = [
        {"lh": [(0, 1, 48, 56), (1, 1, 55, 52), (2, 1, 60, 54), (3, 1, 55, 50)],
         "rh": [(0, 2, 72, 76), (2, 1, 74, 78), (3, 1, 76, 80)]},
        {"lh": [(0, 1, 45, 56), (1, 1, 52, 52), (2, 1, 57, 54), (3, 1, 52, 50)],
         "rh": [(0, 2, 76, 80), (2, 1, 74, 76), (3, 1, 72, 74)]},
        {"lh": [(0, 1, 41, 56), (1, 1, 48, 52), (2, 1, 53, 54), (3, 1, 57, 52)],
         "rh": [(0, 2, 74, 78), (2, 1, 72, 76), (3, 1, 69, 74)]},
        {"lh": [(0, 1, 43, 58), (1, 1, 50, 54), (2, 1, 55, 56), (3, 1, 59, 54)],
         "rh": [(0, 3, 71, 78), (3, 1, 74, 76)]},
        {"lh": [(0, 1, 48, 56), (1, 1, 55, 52), (2, 1, 60, 54), (3, 1, 64, 52)],
         "rh": [(0, 1.5, 76, 82), (1.5, 0.5, 77, 80), (2, 2, 79, 84)]},
        {"lh": [(0, 1, 41, 56), (1, 1, 48, 52), (2, 1, 53, 54), (3, 1, 57, 52)],
         "rh": [(0, 1.5, 77, 80), (1.5, 0.5, 76, 78), (2, 2, 74, 76)]},
        {"lh": [(0, 1, 43, 58), (1, 1, 50, 54), (2, 1, 55, 56), (3, 1, 59, 52)],
         "rh": [(0, 2, 74, 78), (2, 2, 71, 74)]},
        {"lh": [(0, 4, [36, 48, 55, 60], 54, 0.04)],
         "rh": [(0, 3.5, [64, 67, 72], 74, 0.045)]},
    ]

    # 5. Canon & Grace (D Major flowing piano — classic LH/RH learning piece)
    canon_bars = [
        {"lh": [(0, 2, [38, 50, 54], 56, 0.025), (2, 2, [33, 45, 52], 54, 0.025)],
         "rh": [(0, 2, 78, 76), (2, 2, 76, 74)]},
        {"lh": [(0, 2, [35, 47, 54], 56, 0.025), (2, 2, [42, 49, 54], 54, 0.025)],
         "rh": [(0, 2, 74, 76), (2, 2, 73, 74)]},
        {"lh": [(0, 2, [43, 50, 55], 56, 0.025), (2, 2, [38, 50, 54], 54, 0.025)],
         "rh": [(0, 2, 71, 76), (2, 2, 69, 74)]},
        {"lh": [(0, 2, [43, 50, 55], 56, 0.025), (2, 2, [45, 52, 57], 56, 0.025)],
         "rh": [(0, 2, 71, 78), (2, 2, 73, 80)]},
        {"lh": [(0, 2, [38, 50, 54], 56, 0.025), (2, 2, [33, 45, 52], 54, 0.025)],
         "rh": [(0, 1, 74, 78), (1, 1, 78, 80), (2, 1, 81, 82), (3, 1, 79, 78)]},
        {"lh": [(0, 2, [35, 47, 54], 56, 0.025), (2, 2, [42, 49, 54], 54, 0.025)],
         "rh": [(0, 1, 78, 80), (1, 1, 74, 76), (2, 1, 78, 78), (3, 1, 76, 76)]},
        {"lh": [(0, 2, [43, 50, 55], 56, 0.025), (2, 2, [38, 50, 54], 54, 0.025)],
         "rh": [(0, 1, 74, 78), (1, 1, 71, 76), (2, 1, 74, 78), (3, 1, 69, 74)]},
        {"lh": [(0, 2, [43, 50, 55], 54, 0.025), (2, 2, [38, 45, 50, 54], 52, 0.04)],
         "rh": [(0, 1, 71, 76), (1, 1, 73, 78), (2, 2.5, [66, 69, 74], 74, 0.045)]},
    ]

    return [
        _build_piece("midnight-ranch-blues", "Midnight Ranch Blues", "Mack Original", 64, "Am", "Intermediate", "Smoky Slow Blues", blues_bars),
        _build_piece("moonlight-nocturne", "Moonlight Nocturne (Study)", "Classical Arrangement", 58, "C#m", "Intermediate", "Expressive Classical", nocturne_bars),
        _build_piece("whiskey-and-rain", "Whiskey & Rain", "Mack Original", 68, "F", "Intermediate", "Late-Night Jazz Ballad", jazz_bars),
        _build_piece("autumn-preludes", "Autumn Preludes", "Mack Teaching Etude", 76, "C", "Beginner", "Lyrical Duet Study", prelude_bars),
        _build_piece("canon-and-grace", "Canon & Grace", "Classical Arrangement", 72, "D", "Beginner", "Flowing Barcarolle", canon_bars),
    ]


BUILTIN_PIECES: dict[str, dict[str, Any]] = {p["id"]: p for p in _make_builtin_repertoire()}


# ======================================================================
# MIDI FILE PARSER (uploaded .mid / .midi -> LH/RH note & pedal list)
# ======================================================================


def parse_midi_file(path: Path) -> dict[str, Any]:
    mid = mido.MidiFile(str(path))
    tempo = 500000  # 120 bpm default
    tpb = mid.ticks_per_beat or 480
    # Flatten tracks with absolute seconds while preserving track index for LH/RH separation
    raw_events: list[tuple[int, int, int, Any]] = []
    for tr_idx, track in enumerate(mid.tracks):
        abs_tick = 0
        for ev_idx, msg in enumerate(track):
            abs_tick += msg.time
            raw_events.append((abs_tick, tr_idx, ev_idx, msg))
    raw_events.sort(key=lambda x: (x[0], 0 if x[3].type == "set_tempo" else 1, x[1], x[2]))

    cur_tick = 0
    cur_sec = 0.0
    first_bpm = 120.0
    bpm_set = False
    active: dict[tuple[int, int, int], tuple[float, int]] = {}
    notes: list[dict[str, Any]] = []
    pedals: list[dict[str, Any]] = []
    track_pitch_sums: dict[int, list[int]] = {}

    for abs_tick, tr_idx, _, msg in raw_events:
        dt = abs_tick - cur_tick
        if dt > 0:
            cur_sec += mido.tick2second(dt, tpb, tempo)
            cur_tick = abs_tick
        if msg.type == "set_tempo":
            tempo = msg.tempo
            if not bpm_set and tempo > 0:
                first_bpm = round(60_000_000.0 / tempo, 1)
                bpm_set = True
        elif msg.type == "control_change" and msg.control == 64:
            pedals.append({"t": round(cur_sec, 4), "val": int(msg.value)})
        elif msg.type == "note_on" and msg.velocity > 0:
            if getattr(msg, "channel", 0) == 9:
                continue  # skip percussion channel for piano hands
            active[(tr_idx, msg.channel, msg.note)] = (cur_sec, int(msg.velocity))
            track_pitch_sums.setdefault(tr_idx, []).append(int(msg.note))
        elif msg.type in ("note_off", "note_on"):
            key = (tr_idx, getattr(msg, "channel", 0), msg.note)
            if key in active:
                t0, vel = active.pop(key)
                dur = max(0.06, cur_sec - t0)
                notes.append({"t": round(t0, 4), "dur": round(dur, 4), "note": int(msg.note), "vel": vel, "track": tr_idx})

    # Assign hands: if 2 melodic tracks exist with distinct average pitch, assign lower -> lh, higher -> rh; else split at C4 (60)
    melodic_tracks = sorted(track_pitch_sums.items(), key=lambda kv: sum(kv[1]) / max(len(kv[1]), 1))
    lh_tracks: set[int] = set()
    if len(melodic_tracks) == 2:
        avg_lo = sum(melodic_tracks[0][1]) / len(melodic_tracks[0][1])
        avg_hi = sum(melodic_tracks[1][1]) / len(melodic_tracks[1][1])
        if avg_hi - avg_lo >= 6.0:
            lh_tracks.add(melodic_tracks[0][0])

    for n in notes:
        if lh_tracks:
            n["hand"] = "lh" if n.pop("track") in lh_tracks else "rh"
        else:
            n.pop("track", None)
            n["hand"] = "lh" if n["note"] < 60 else "rh"

    notes.sort(key=lambda x: (x["t"], x["note"]))
    dur_total = max((n["t"] + n["dur"] for n in notes), default=0.0)
    return {
        "id": f"file:{path.name}",
        "title": path.stem.replace("_", " ").replace("-", " ").title(),
        "artist": "MIDI Library",
        "source": "file",
        "filename": path.name,
        "bpm": first_bpm,
        "key": "Auto",
        "difficulty": "MIDI",
        "mood": f"{len(notes)} notes",
        "duration": round(dur_total + 0.5, 2),
        "notes": notes,
        "pedals": pedals,
    }


def save_piece_as_midi(piece: dict[str, Any], out_path: Path) -> None:
    mid = mido.MidiFile(ticks_per_beat=480)
    bpm = float(piece.get("bpm") or 72.0)
    tempo = int(round(60_000_000.0 / max(20.0, bpm)))
    tr = mido.MidiTrack()
    mid.tracks.append(tr)
    tr.append(mido.MetaMessage("set_tempo", tempo=tempo, time=0))
    evs: list[tuple[int, int, mido.Message]] = []
    for n in piece.get("notes") or []:
        t0 = int(round(mido.second2tick(float(n["t"]), 480, tempo)))
        t1 = int(round(mido.second2tick(float(n["t"]) + float(n["dur"]), 480, tempo)))
        ch = 0 if n.get("hand") == "rh" else 1
        evs.append((t0, 1, mido.Message("note_on", note=int(n["note"]), velocity=int(n["vel"]), channel=ch, time=0)))
        evs.append((max(t0 + 1, t1), 0, mido.Message("note_off", note=int(n["note"]), velocity=0, channel=ch, time=0)))
    for p in piece.get("pedals") or []:
        tp = int(round(mido.second2tick(float(p["t"]), 480, tempo)))
        evs.append((tp, 2, mido.Message("control_change", control=64, value=int(p["val"]), channel=0, time=0)))
    evs.sort(key=lambda x: (x[0], x[1]))
    last = 0
    for tick, _, msg in evs:
        msg.time = max(0, tick - last)
        last = tick
        tr.append(msg)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    mid.save(str(out_path))


# ======================================================================
# LIVE ROLAND KR-177 CONTROLLER ENGINE
# ======================================================================


class RolandPianoEngine:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._fd: int | None = None
        self._dev_path: str = ""
        self._dev_name: str = ""
        self._stop_ev = threading.Event()

        # SSE subscribers
        self._subs: list[queue.Queue[dict[str, Any]]] = []
        self._subs_lock = threading.Lock()

        # Live keyboard state
        self.user_notes: dict[int, int] = {}       # note -> velocity
        self.mack_notes: dict[int, int] = {}       # note -> velocity
        self.waiting_notes: set[int] = set()       # target notes in Wait Mode
        self.recent_user_notes: list[tuple[float, int]] = []
        self.last_chord: str = ""
        self.user_sustain: bool = False

        # Voices & MIDI channel setup (Roland KR-177 is 16-ch General MIDI / GS)
        self.solo_channel: int = 0                 # Ch 1 (0-indexed)
        self.accomp_channel: int = 1               # Ch 2 (0-indexed) for duet / auto-chords
        self.solo_program: int = 0                 # Acoustic Grand Piano
        self.accomp_program: int = 0               # Acoustic Grand Piano (or Rhodes / Strings / Bass)

        # Player & Teacher state
        self.state: str = "stopped"                # stopped | playing | paused | waiting
        self.mode: str = "concert"                 # concert | duet_rh | duet_lh
        self.wait_mode: bool = False
        self.tempo_scale: float = 1.0              # 0.30 .. 1.50
        self.transpose: int = 0                    # -12 .. +12
        self.mack_volume: float = 0.85             # 0.25 .. 1.20
        self.use_sustain: bool = True
        self.loop_a: float | None = None
        self.loop_b: float | None = None

        self.current_piece: dict[str, Any] | None = None
        self.play_pos: float = 0.0
        self.song_queue: list[str] = []
        self.notes_hit: int = 0
        self.notes_expected: int = 0
        self._play_wake = threading.Event()

        # Auto-Accompanist ("Futz / Jam Mode")
        self.accomp_enabled: bool = False
        self.accomp_mode: str = "smart"            # smart | split
        self.accomp_style: str = "warm_roll"       # warm_roll | ballad_arp | whiskey_blues | night_jazz | bossa_pulse
        self.accomp_key: str = "auto"
        self.accomp_split: int = 60                # C4
        self.accomp_bpm: float = 78.0
        self.accomp_vel_scale: float = 0.62
        self._accomp_chord: list[int] = []
        self._accomp_chord_name: str = ""
        self._accomp_last_trigger: float = 0.0
        self._accomp_held: set[int] = set()
        self._accomp_step: int = 0

        # Remote ThinkPad/Linux bridge heartbeat tracking
        self.remote_bridge: dict[str, Any] = {"host": "", "connected": False, "device": "", "path": "", "ts": 0.0}

        # Library cache
        LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
        self._custom_pieces: dict[str, dict[str, Any]] = {}
        self._load_library()

        # Connect USB-MIDI and start background threads
        self.connect()
        self._bind_wireless_bridge()
        self._reader_t = threading.Thread(target=self._midi_reader_loop, name="aios-midi-in", daemon=True)
        self._player_t = threading.Thread(target=self._player_loop, name="aios-midi-play", daemon=True)
        self._accomp_t = threading.Thread(target=self._accomp_loop, name="aios-midi-accomp", daemon=True)
        self._reader_t.start()
        self._player_t.start()
        self._accomp_t.start()

    def _bind_wireless_bridge(self) -> None:
        try:
            import aios_wireless_midi

            bridge = aios_wireless_midi.get_bridge(auto_start=False)
            bridge.register_inbound_callback(self._on_wireless_midi_in)
        except Exception:
            pass

    def _on_wireless_midi_in(self, raw_midi: bytes, source_meta: dict[str, Any]) -> None:
        try:
            import aios_wireless_midi

            ev = aios_wireless_midi.decode_midi_event(raw_midi)
            if not ev:
                return
            etype = ev.get("type")
            if etype == "note_on":
                self._handle_midi_in(mido.Message("note_on", note=ev["note"], velocity=ev["velocity"], channel=ev.get("channel", 0)))
            elif etype == "note_off":
                self._handle_midi_in(mido.Message("note_off", note=ev["note"], velocity=0, channel=ev.get("channel", 0)))
            elif etype == "cc":
                self._handle_midi_in(mido.Message("control_change", control=ev["control"], value=ev["value"], channel=ev.get("channel", 0)))
            # Optionally echo inbound wireless MIDI to host USB-MIDI hardware
            bridge = aios_wireless_midi.get_bridge(auto_start=False)
            if bridge.echo_to_host_midi and self._fd is not None:
                with self._lock:
                    if self._fd is not None:
                        try:
                            os.write(self._fd, raw_midi)
                        except OSError:
                            pass
        except Exception:
            pass

    # ---------------- Hardware connection ----------------

    @staticmethod
    def list_devices() -> list[dict[str, str]]:
        out = []
        for p in sorted(glob.glob("/dev/snd/midiC*D*")):
            name = Path(p).name
            # Try to read card name from /proc/asound/cardN/id
            card_num = "".join(ch for ch in name.split("D")[0] if ch.isdigit())
            label = name
            if card_num:
                id_file = Path(f"/proc/asound/card{card_num}/id")
                if id_file.is_file():
                    label = f"{id_file.read_text(encoding='utf-8', errors='ignore').strip()} ({name})"
            out.append({"path": p, "name": label})
        return out

    def connect(self, dev_path: str = "") -> dict[str, Any]:
        with self._lock:
            self._close_fd()
            devs = self.list_devices()
            chosen = None
            if dev_path:
                chosen = next((d for d in devs if d["path"] == dev_path), {"path": dev_path, "name": dev_path})
            elif devs:
                chosen = next((d for d in devs if "usb" in d["name"].lower() or "midi" in d["name"].lower()), devs[0])
            if not chosen:
                return {"ok": False, "connected": False, "error": "No USB-MIDI device found (/dev/snd/midiC*D*)"}
            try:
                self._fd = os.open(chosen["path"], os.O_RDWR | os.O_NONBLOCK)
                self._dev_path = chosen["path"]
                self._dev_name = chosen["name"]
                self.set_program(self.solo_channel, self.solo_program)
                self.set_program(self.accomp_channel, self.accomp_program)
                self._emit({"type": "status", "connected": True, "device": self._dev_name, "path": self._dev_path})
                return {"ok": True, "connected": True, "device": self._dev_name, "path": self._dev_path}
            except Exception as exc:
                self._fd = None
                self._dev_path = ""
                self._dev_name = ""
                return {"ok": False, "connected": False, "error": str(exc)}

    def _close_fd(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def _write_bytes(self, data: bytes) -> bool:
        wireless_sent = 0
        try:
            import aios_wireless_midi

            bridge = aios_wireless_midi.get_bridge(auto_start=False)
            if bridge._running:
                wireless_sent = bridge.broadcast_midi(data)
        except Exception:
            pass
        with self._lock:
            if self._fd is None:
                return wireless_sent > 0
            try:
                os.write(self._fd, data)
                return True
            except OSError:
                self._close_fd()
                self._emit({"type": "status", "connected": False, "device": ""})
                return wireless_sent > 0

    def send_note_on(self, note: int, velocity: int, channel: int = 0, source: str = "mack") -> None:
        note = max(21, min(108, int(note)))
        vel = max(1, min(127, int(velocity)))
        ch = max(0, min(15, int(channel)))
        self._write_bytes(bytes([0x90 | ch, note, vel]))
        if source == "mack":
            self.mack_notes[note] = vel
            self._emit({"type": "note", "who": "mack", "on": True, "note": note, "vel": vel, "ch": ch})

    def send_note_off(self, note: int, channel: int = 0, source: str = "mack") -> None:
        note = max(21, min(108, int(note)))
        ch = max(0, min(15, int(channel)))
        self._write_bytes(bytes([0x80 | ch, note, 0]))
        if source == "mack":
            self.mack_notes.pop(note, None)
            self._emit({"type": "note", "who": "mack", "on": False, "note": note, "vel": 0, "ch": ch})

    def send_cc(self, control: int, value: int, channel: int = 0) -> None:
        ch = max(0, min(15, int(channel)))
        val = max(0, min(127, int(value)))
        self._write_bytes(bytes([0xB0 | ch, control & 0x7F, val]))
        self._emit({"type": "cc", "control": control & 0x7F, "value": val, "ch": ch})

    def set_program(self, channel: int, program: int) -> None:
        ch = max(0, min(15, int(channel)))
        prog = max(0, min(127, int(program)))
        self._write_bytes(bytes([0xC0 | ch, prog]))
        self._emit({"type": "program", "program": prog, "ch": ch})

    def panic(self) -> None:
        """Immediate All-Notes-Off + Sustain-Off across channels."""
        for ch in (self.solo_channel, self.accomp_channel, 0, 1):
            self.send_cc(64, 0, ch)
            self.send_cc(123, 0, ch)
            self.send_cc(120, 0, ch)
        for n in list(self.mack_notes.keys()):
            self.send_note_off(n, self.solo_channel)
            self.send_note_off(n, self.accomp_channel)
        self.mack_notes.clear()
        self._accomp_held.clear()
        self.waiting_notes.clear()
        self._emit({"type": "panic"})

    def play_test_chord(self) -> dict[str, Any]:
        """Play a warm expressive Cmaj9 roll on the Roland KR-177 (host USB-MIDI and/or remote Web MIDI bridge)."""
        if self._fd is None:
            self.connect()
        def _run() -> None:
            self.set_program(self.solo_channel, self.solo_program)
            self.send_cc(64, 127, self.solo_channel)
            chord = [48, 55, 60, 64, 67, 71, 74]  # Lush Cmaj9 spread
            for i, n in enumerate(chord):
                self.send_note_on(n, 58 + i * 5, self.solo_channel)
                time.sleep(0.055)
            time.sleep(1.35)
            for n in chord:
                self.send_note_off(n, self.solo_channel)
            time.sleep(0.15)
            self.send_cc(64, 0, self.solo_channel)
        threading.Thread(target=_run, daemon=True).start()
        return {"ok": True, "device": self._dev_name or "remote-webmidi", "chord": "Cmaj9"}

    def handle_remote_midi_in(self, payload: dict[str, Any]) -> None:
        """Accept MIDI IN events forwarded from a remote laptop/tablet Web MIDI bridge."""
        mtype = str(payload.get("type") or "").strip().lower()
        if mtype == "note_on":
            self._handle_midi_in(mido.Message("note_on", note=max(0, min(127, int(payload.get("note", 60)))), velocity=max(0, min(127, int(payload.get("velocity", 80))))))
        elif mtype == "note_off":
            self._handle_midi_in(mido.Message("note_off", note=max(0, min(127, int(payload.get("note", 60)))), velocity=0))
        elif mtype == "cc":
            self._handle_midi_in(mido.Message("control_change", control=int(payload.get("control", 64)) & 0x7F, value=max(0, min(127, int(payload.get("value", 0))))))

    def update_remote_bridge(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.remote_bridge = {
                "host": str(payload.get("host") or "remote")[:64],
                "connected": bool(payload.get("connected", False)),
                "device": str(payload.get("device") or "")[:96],
                "path": str(payload.get("path") or "")[:96],
                "ts": time.time(),
            }
        self._emit_state()
        return {"ok": True, "remote_bridge": self.remote_bridge}

    # ---------------- SSE Pub/Sub ----------------

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=256)
        with self._subs_lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._subs_lock:
            if q in self._subs:
                self._subs.remove(q)

    def _emit(self, ev: dict[str, Any]) -> None:
        with self._subs_lock:
            dead = []
            for q in self._subs:
                try:
                    q.put_nowait(ev)
                except queue.Full:
                    try:
                        q.get_nowait()
                        q.put_nowait(ev)
                    except Exception:
                        dead.append(q)
            for q in dead:
                self._subs.remove(q)

    # ---------------- MIDI IN Reader ----------------

    def _midi_reader_loop(self) -> None:
        parser = mido.Parser()
        reconnect_at = 0.0
        while not self._stop_ev.is_set():
            fd = self._fd
            if fd is None:
                now = time.time()
                if now >= reconnect_at:
                    reconnect_at = now + 3.0
                    if self.list_devices():
                        self.connect()
                time.sleep(0.25)
                continue
            try:
                r, _, _ = select.select([fd], [], [], 0.15)
                if not r:
                    continue
                chunk = os.read(fd, 256)
                if not chunk:
                    continue
                parser.feed(chunk)
                for msg in parser:
                    self._handle_midi_in(msg)
            except OSError:
                self._close_fd()
                self._emit({"type": "status", "connected": False, "device": ""})
                time.sleep(0.5)
            except Exception:
                time.sleep(0.05)

    def _handle_midi_in(self, msg: Any) -> None:
        if msg.type == "note_on" and msg.velocity > 0:
            n, v = int(msg.note), int(msg.velocity)
            now = time.time()
            self.user_notes[n] = v
            self.recent_user_notes.append((now, n))
            self.recent_user_notes = [(t, x) for t, x in self.recent_user_notes if now - t < 2.2][-24:]
            self.last_chord = detect_chord_name(list(self.user_notes.keys()))
            self._emit({"type": "note", "who": "user", "on": True, "note": n, "vel": v, "chord": self.last_chord})

            # Wait-Mode hit check!
            if self.waiting_notes and n in self.waiting_notes:
                self.waiting_notes.discard(n)
                self.notes_hit += 1
                self._emit({"type": "wait", "notes": sorted(self.waiting_notes), "hit": n, "score": self._score_dict()})
                if not self.waiting_notes:
                    self._play_wake.set()

            # Auto-accompanist live trigger!
            if self.accomp_enabled:
                self._on_user_note_for_accomp(n, v)

        elif msg.type in ("note_off", "note_on"):
            n = int(msg.note)
            self.user_notes.pop(n, None)
            self.last_chord = detect_chord_name(list(self.user_notes.keys())) if self.user_notes else self.last_chord
            self._emit({"type": "note", "who": "user", "on": False, "note": n, "vel": 0, "chord": self.last_chord})
        elif msg.type == "control_change" and msg.control == 64:
            self.user_sustain = msg.value >= 64
            self._emit({"type": "sustain", "who": "user", "on": self.user_sustain})
        # Notify Google Home Orchestrator MIDI-to-Home triggers (no-op unless user enabled rules)
        try:
            import aios_home_orchestrator

            if msg.type == "note_on" and msg.velocity > 0:
                aios_home_orchestrator.get_orchestrator().handle_midi_event(
                    {"type": "note_on", "channel": getattr(msg, "channel", 0), "note": int(msg.note), "velocity": int(msg.velocity)}
                )
            elif msg.type == "control_change":
                aios_home_orchestrator.get_orchestrator().handle_midi_event(
                    {"type": "cc", "channel": getattr(msg, "channel", 0), "control": int(msg.control), "value": int(msg.value)}
                )
        except Exception:
            pass

    def inject_virtual_note(self, note: int, velocity: int, on: bool) -> None:
        """Allow tapping keys on the tablet/laptop screen to play the Roland AND trigger Wait/Accomp."""
        note = max(21, min(108, int(note)))
        vel = max(0, min(127, int(velocity)))
        if on and vel > 0:
            self.send_note_on(note, vel, self.solo_channel, source="virtual")
            self._handle_midi_in(mido.Message("note_on", note=note, velocity=vel))
        else:
            self.send_note_off(note, self.solo_channel, source="virtual")
            self._handle_midi_in(mido.Message("note_off", note=note, velocity=0))

    # ---------------- Library & Queue ----------------

    def _load_library(self) -> None:
        self._custom_pieces.clear()
        if not LIBRARY_DIR.is_dir():
            return
        for p in sorted(LIBRARY_DIR.iterdir()):
            if p.suffix.lower() in (".mid", ".midi"):
                try:
                    piece = parse_midi_file(p)
                    self._custom_pieces[piece["id"]] = piece
                except Exception:
                    continue
            elif p.suffix.lower() == ".json":
                try:
                    piece = json.loads(p.read_text(encoding="utf-8"))
                    if piece.get("id") and piece.get("notes"):
                        self._custom_pieces[piece["id"]] = piece
                except Exception:
                    continue

    def get_piece(self, piece_id: str) -> dict[str, Any] | None:
        if piece_id in BUILTIN_PIECES:
            return BUILTIN_PIECES[piece_id]
        if piece_id in self._custom_pieces:
            return self._custom_pieces[piece_id]
        self._load_library()
        return self._custom_pieces.get(piece_id)

    def list_library(self) -> list[dict[str, Any]]:
        self._load_library()
        out = []
        for p in list(BUILTIN_PIECES.values()) + list(self._custom_pieces.values()):
            out.append({
                "id": p["id"],
                "title": p["title"],
                "artist": p.get("artist", ""),
                "source": p.get("source", "builtin"),
                "bpm": p.get("bpm", 72),
                "key": p.get("key", ""),
                "difficulty": p.get("difficulty", ""),
                "mood": p.get("mood", ""),
                "duration": p.get("duration", 0),
                "note_count": len(p.get("notes") or []),
            })
        return out

    def upload_midi(self, filename: str, raw_b64: str) -> dict[str, Any]:
        safe = "".join(ch if ch.isalnum() or ch in "._- " else "_" for ch in Path(filename or "upload.mid").name).strip()
        if not safe.lower().endswith((".mid", ".midi")):
            safe += ".mid"
        s = (raw_b64 or "").strip()
        if s.startswith("data:") and "," in s:
            s = s.split(",", 1)[1]
        data = base64.b64decode(s, validate=False)
        if not data or len(data) > 4_000_000:
            raise ValueError("Invalid MIDI file size")
        dst = LIBRARY_DIR / safe
        dst.write_bytes(data)
        piece = parse_midi_file(dst)
        self._custom_pieces[piece["id"]] = piece
        return {"ok": True, "piece": {k: piece[k] for k in ("id", "title", "bpm", "duration")}}

    def compose_ai_piece(self, prompt: str, bpm: float = 72.0, bars: int = 8) -> dict[str, Any]:
        """Ask aios-router to compose an expressive two-hand piano piece in compact bar JSON."""
        bars = max(4, min(int(bars or 8), 16))
        sys_msg = (
            "You are a master concert pianist and arranger composing for an 88-key Roland digital piano. "
            "Output ONLY compact valid JSON (no markdown, no explanation) in this exact schema:\n"
            '{"title":"Short Title","key":"Am","bpm":72,"mood":"Mood","bars":['
            '{"beats":4,"pedal":true,"lh":[[beat_offset,dur_beats,[midi_notes],velocity,roll_sec],...],'
            '"rh":[[beat_offset,dur_beats,midi_note_or_list,velocity],...]}]}\n'
            f"Write exactly {bars} musically rich bars around {int(bpm)} BPM. "
            "Use MIDI note numbers: LH in 36..60 (lush bass + warm rolled voicings), RH in 60..84 (singing expressive melody). "
            "Keep velocities musical (LH 48-64, RH 66-88) and smooth voice-leading between bars."
        )
        body = {
            "model": "auto",
            "max_tokens": 2200,
            "temperature": 0.65,
            "messages": [
                {"role": "system", "content": sys_msg},
                {"role": "user", "content": prompt.strip()[:800]},
            ],
        }
        req = urllib.request.Request(
            ROUTER_CHAT_URL,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        raw = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        if raw.startswith("```"):
            lines = raw.splitlines()[1:]
            if lines and lines[-1].strip().startswith("```"):
                lines = lines[:-1]
            raw = "\n".join(lines).strip()
        start, end = raw.find("{"), raw.rfind("}")
        if start >= 0 and end > start:
            raw = raw[start : end + 1]
        spec = json.loads(raw)
        slug = "".join(ch if ch.isalnum() else "-" for ch in str(spec.get("title") or "ai-piece").lower()).strip("-")[:36] or "ai-piece"
        pid = f"ai-{slug}-{int(time.time()) % 10000}"
        piece = _build_piece(
            pid,
            str(spec.get("title") or "Mack Composition")[:80],
            f"Mack AI ({data.get('model') or 'router'})",
            float(spec.get("bpm") or bpm),
            str(spec.get("key") or "C")[:8],
            "AI Arranged",
            str(spec.get("mood") or prompt[:40]),
            spec.get("bars") or [],
        )
        piece["source"] = "ai"
        (LIBRARY_DIR / f"{pid}.json").write_text(json.dumps(piece, ensure_ascii=False), encoding="utf-8")
        save_piece_as_midi(piece, LIBRARY_DIR / f"{pid}.mid")
        self._custom_pieces[pid] = piece
        return {"ok": True, "piece": {k: piece[k] for k in ("id", "title", "artist", "bpm", "key", "duration")}}

    def queue_add(self, piece_id: str, play_now: bool = False) -> dict[str, Any]:
        piece = self.get_piece(piece_id)
        if not piece:
            raise FileNotFoundError(f"Piece not found: {piece_id}")
        with self._lock:
            if play_now:
                self._start_piece_locked(piece)
            else:
                self.song_queue.append(piece_id)
                if self.state == "stopped" and self.current_piece is None:
                    nxt = self.song_queue.pop(0)
                    p2 = self.get_piece(nxt)
                    if p2:
                        self._start_piece_locked(p2)
        self._emit_state()
        return self.get_status()

    def queue_remove(self, index: int) -> dict[str, Any]:
        with self._lock:
            if 0 <= index < len(self.song_queue):
                self.song_queue.pop(index)
        self._emit_state()
        return self.get_status()

    def queue_clear(self) -> dict[str, Any]:
        with self._lock:
            self.song_queue.clear()
        self._emit_state()
        return self.get_status()

    def _start_piece_locked(self, piece: dict[str, Any]) -> None:
        self.panic()
        self.current_piece = piece
        self.play_pos = self.loop_a or 0.0
        self.notes_hit = 0
        self.notes_expected = 0
        self.state = "playing"
        self.set_program(self.solo_channel, self.solo_program)
        self.set_program(self.accomp_channel, self.accomp_program)
        self._play_wake.set()

    def transport(self, action: str, seek: float | None = None) -> dict[str, Any]:
        with self._lock:
            if action == "play":
                if self.current_piece is None:
                    if self.song_queue:
                        nxt = self.get_piece(self.song_queue.pop(0))
                        if nxt:
                            self._start_piece_locked(nxt)
                    else:
                        first = next(iter(BUILTIN_PIECES.values()))
                        self._start_piece_locked(first)
                else:
                    self.state = "playing"
                    self._play_wake.set()
            elif action == "pause":
                if self.state in ("playing", "waiting"):
                    self.state = "paused"
                    self.panic()
            elif action == "stop":
                self.state = "stopped"
                self.play_pos = 0.0
                self.panic()
            elif action == "next":
                self.panic()
                if self.song_queue:
                    nxt = self.get_piece(self.song_queue.pop(0))
                    if nxt:
                        self._start_piece_locked(nxt)
                else:
                    self.state = "stopped"
                    self.play_pos = 0.0
            elif action == "seek" and seek is not None and self.current_piece:
                self.panic()
                self.play_pos = max(0.0, min(float(seek), float(self.current_piece["duration"])))
                self._play_wake.set()
        self._emit_state()
        return self.get_status()

    def update_settings(self, cfg: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if "mode" in cfg and cfg["mode"] in ("concert", "duet_rh", "duet_lh"):
                self.mode = cfg["mode"]
            if "wait_mode" in cfg:
                self.wait_mode = bool(cfg["wait_mode"])
                if not self.wait_mode and self.waiting_notes:
                    self.waiting_notes.clear()
                    self._play_wake.set()
            if "tempo_scale" in cfg:
                self.tempo_scale = max(0.30, min(1.50, float(cfg["tempo_scale"])))
            if "transpose" in cfg:
                self.transpose = max(-12, min(12, int(cfg["transpose"])))
            if "mack_volume" in cfg:
                self.mack_volume = max(0.25, min(1.25, float(cfg["mack_volume"])))
            if "use_sustain" in cfg:
                self.use_sustain = bool(cfg["use_sustain"])
                if not self.use_sustain:
                    self.send_cc(64, 0, self.solo_channel)
                    self.send_cc(64, 0, self.accomp_channel)
            if "solo_program" in cfg:
                self.solo_program = max(0, min(127, int(cfg["solo_program"])))
                self.set_program(self.solo_channel, self.solo_program)
            if "accomp_program" in cfg:
                self.accomp_program = max(0, min(127, int(cfg["accomp_program"])))
                self.set_program(self.accomp_channel, self.accomp_program)
            if "loop_a" in cfg:
                self.loop_a = float(cfg["loop_a"]) if cfg["loop_a"] not in (None, "") else None
            if "loop_b" in cfg:
                self.loop_b = float(cfg["loop_b"]) if cfg["loop_b"] not in (None, "") else None
            # Auto-accompanist settings
            if "accomp_enabled" in cfg:
                self.accomp_enabled = bool(cfg["accomp_enabled"])
                if not self.accomp_enabled:
                    self._release_accomp_notes()
                    self._accomp_chord = []
                    self._accomp_chord_name = ""
            if "accomp_mode" in cfg and cfg["accomp_mode"] in ("smart", "split"):
                self.accomp_mode = cfg["accomp_mode"]
            if "accomp_style" in cfg and cfg["accomp_style"] in {s["id"] for s in ACCOMP_STYLES}:
                self.accomp_style = cfg["accomp_style"]
            if "accomp_key" in cfg and cfg["accomp_key"] in KEY_SCALES:
                self.accomp_key = cfg["accomp_key"]
            if "accomp_split" in cfg:
                self.accomp_split = max(36, min(84, int(cfg["accomp_split"])))
            if "accomp_bpm" in cfg:
                self.accomp_bpm = max(40.0, min(160.0, float(cfg["accomp_bpm"])))
            if "accomp_vel_scale" in cfg:
                self.accomp_vel_scale = max(0.25, min(1.0, float(cfg["accomp_vel_scale"])))
        self._emit_state()
        return self.get_status()

    # ---------------- Player & Duet / Wait-Mode Thread ----------------

    def _score_dict(self) -> dict[str, int]:
        return {"hit": self.notes_hit, "expected": self.notes_expected}

    def _player_loop(self) -> None:
        scheduled_offs: list[tuple[float, int, int]] = []  # (off_time_song, note, ch)
        last_tick = time.perf_counter()
        last_pos_emit = 0.0
        idx_n = 0
        idx_p = 0
        last_piece_id = ""

        while not self._stop_ev.is_set():
            if self.state != "playing" or self.current_piece is None:
                if scheduled_offs:
                    for _, n, ch in scheduled_offs:
                        self.send_note_off(n, ch)
                    scheduled_offs.clear()
                self._play_wake.wait(timeout=0.1)
                self._play_wake.clear()
                last_tick = time.perf_counter()
                continue

            piece = self.current_piece
            notes = piece.get("notes") or []
            pedals = piece.get("pedals") or []
            if piece["id"] != last_piece_id or idx_n > len(notes) or (idx_n > 0 and notes[idx_n - 1]["t"] > self.play_pos + 0.05):
                # Re-sync indices after seek or song change
                last_piece_id = piece["id"]
                idx_n = 0
                while idx_n < len(notes) and notes[idx_n]["t"] < self.play_pos - 0.01:
                    idx_n += 1
                idx_p = 0
                while idx_p < len(pedals) and pedals[idx_p]["t"] < self.play_pos - 0.01:
                    idx_p += 1
                scheduled_offs.clear()

            now = time.perf_counter()
            dt_real = min(0.05, max(0.0, now - last_tick))
            last_tick = now

            # Check if Wait Mode needs to pause for user hand
            user_hand = "rh" if self.mode == "duet_rh" else ("lh" if self.mode == "duet_lh" else "")
            if self.wait_mode and user_hand and idx_n < len(notes):
                # Gather all user-hand notes within 60ms of the next due user note
                next_user_t: float | None = None
                for k in range(idx_n, len(notes)):
                    if notes[k]["t"] > self.play_pos + 0.03:
                        break
                    if notes[k]["hand"] == user_hand:
                        next_user_t = notes[k]["t"]
                        break
                if next_user_t is not None:
                    targets: set[int] = set()
                    for k in range(idx_n, len(notes)):
                        if notes[k]["t"] > next_user_t + 0.06:
                            break
                        if notes[k]["hand"] == user_hand:
                            targets.add(max(21, min(108, notes[k]["note"] + self.transpose)))
                    unpressed = {n for n in targets if n not in self.user_notes}
                    if unpressed:
                        self.waiting_notes = set(unpressed)
                        self.notes_expected += len(unpressed)
                        self._emit({"type": "wait", "notes": sorted(self.waiting_notes), "pos": round(self.play_pos, 3), "score": self._score_dict()})
                        while self.waiting_notes and self.state == "playing" and self.wait_mode and not self._stop_ev.is_set():
                            self._play_wake.wait(timeout=0.05)
                            self._play_wake.clear()
                        last_tick = time.perf_counter()
                        if self.state != "playing":
                            continue

            self.play_pos += dt_real * self.tempo_scale

            # Release expired note-offs
            if scheduled_offs:
                keep = []
                for off_t, n, ch in scheduled_offs:
                    if self.play_pos >= off_t:
                        self.send_note_off(n, ch)
                    else:
                        keep.append((off_t, n, ch))
                scheduled_offs = keep

            # Fire due pedals
            while idx_p < len(pedals) and pedals[idx_p]["t"] <= self.play_pos:
                if self.use_sustain:
                    ch = self.accomp_channel if user_hand else self.solo_channel
                    self.send_cc(64, int(pedals[idx_p]["val"]), ch)
                idx_p += 1

            # Fire due notes
            while idx_n < len(notes) and notes[idx_n]["t"] <= self.play_pos:
                ev = notes[idx_n]
                idx_n += 1
                hand = ev.get("hand", "rh")
                pitch = max(21, min(108, int(ev["note"]) + self.transpose))
                if hand == user_hand:
                    # User plays this hand — highlight cue on screen only
                    self._emit({"type": "cue", "note": pitch, "hand": hand, "dur": ev["dur"]})
                else:
                    vel = max(18, min(124, int(round(ev["vel"] * self.mack_volume))))
                    ch = self.accomp_channel if user_hand else self.solo_channel
                    self.send_note_on(pitch, vel, ch)
                    scheduled_offs.append((self.play_pos + float(ev["dur"]), pitch, ch))

            # Loop A-B check
            if self.loop_b is not None and self.play_pos >= self.loop_b:
                self.play_pos = self.loop_a or 0.0
                for _, n, ch in scheduled_offs:
                    self.send_note_off(n, ch)
                scheduled_offs.clear()
                if self.use_sustain:
                    self.send_cc(64, 0, self.solo_channel)
                    self.send_cc(64, 0, self.accomp_channel)
                idx_n = 0
                idx_p = 0

            # End of piece -> advance queue
            if self.play_pos >= float(piece["duration"]):
                for _, n, ch in scheduled_offs:
                    self.send_note_off(n, ch)
                scheduled_offs.clear()
                if self.use_sustain:
                    self.send_cc(64, 0, self.solo_channel)
                    self.send_cc(64, 0, self.accomp_channel)
                with self._lock:
                    if self.song_queue:
                        nxt = self.get_piece(self.song_queue.pop(0))
                        if nxt:
                            self._start_piece_locked(nxt)
                            self._emit_state()
                            continue
                    self.state = "stopped"
                    self.play_pos = 0.0
                    self._emit_state()
                continue

            if now - last_pos_emit >= 0.05:
                last_pos_emit = now
                self._emit({"type": "pos", "pos": round(self.play_pos, 3), "dur": piece["duration"]})

            time.sleep(0.008)

    # ---------------- Live Auto-Accompanist ("Futz / Jam Mode") ----------------

    def _release_accomp_notes(self) -> None:
        for n in list(self._accomp_held):
            self.send_note_off(n, self.accomp_channel)
        self._accomp_held.clear()
        self.send_cc(64, 0, self.accomp_channel)

    def _choose_voicing_for_note(self, trigger_note: int) -> tuple[list[int], str]:
        """Build a smooth, lush piano voicing (octave 3-4) for a trigger note & current key/style."""
        root_pc, scale_ivs, quality_mode = KEY_SCALES.get(self.accomp_key, KEY_SCALES["auto"])
        note_pc = trigger_note % 12

        if self.accomp_mode == "split":
            # Bass note IS the chord root; pick diatonic quality if key is fixed, else major/minor7
            chord_root = note_pc
            if self.accomp_key != "auto":
                scale_pcs = [(root_pc + iv) % 12 for iv in scale_ivs]
                if chord_root in scale_pcs:
                    deg = scale_pcs.index(chord_root)
                    # Build diatonic 7th/9th from scale degrees
                    third = (scale_pcs[(deg + 2) % 7] - chord_root) % 12
                    fifth = (scale_pcs[(deg + 4) % 7] - chord_root) % 12
                    seventh = (scale_pcs[(deg + 6) % 7] - chord_root) % 12
                    ivs = [0, third, fifth, seventh]
                else:
                    ivs = [0, 4, 7, 10] if self.accomp_style in ("whiskey_blues", "night_jazz") else [0, 4, 7]
            else:
                if self.accomp_style == "whiskey_blues":
                    ivs = [0, 4, 7, 10, 14]
                elif self.accomp_style == "night_jazz":
                    ivs = [0, 3, 7, 10, 14] if chord_root in (2, 4, 9) else [0, 4, 7, 11, 14]
                else:
                    ivs = [0, 3, 7, 10] if chord_root in (2, 4, 9) else [0, 4, 7, 11]
        else:
            # Smart follow: find a diatonic chord containing note_pc (prefer I, IV, V, vi, ii)
            if self.accomp_key == "auto":
                # Infer minor/major root from recent notes or harmonize note_pc directly as 1st/3rd/5th
                chord_root = (note_pc - 4) % 12 if self.accomp_style == "night_jazz" else note_pc
                ivs = [0, 4, 7, 10] if self.accomp_style == "whiskey_blues" else ([0, 4, 7, 11] if chord_root in (0, 5, 7) else [0, 3, 7, 10])
            else:
                scale_pcs = [(root_pc + iv) % 12 for iv in scale_ivs]
                preferred_degs = [0, 5, 3, 4, 1, 2] if quality_mode == "major" else [0, 3, 5, 4, 6, 2]
                chosen_deg = 0
                for deg in preferred_degs:
                    triad = {scale_pcs[deg], scale_pcs[(deg + 2) % 7], scale_pcs[(deg + 4) % 7]}
                    if note_pc in triad:
                        chosen_deg = deg
                        break
                chord_root = scale_pcs[chosen_deg]
                third = (scale_pcs[(chosen_deg + 2) % 7] - chord_root) % 12
                fifth = (scale_pcs[(chosen_deg + 4) % 7] - chord_root) % 12
                seventh = (scale_pcs[(chosen_deg + 6) % 7] - chord_root) % 12
                ivs = [0, third, fifth, seventh] if self.accomp_style in ("night_jazz", "whiskey_blues", "bossa_pulse") else [0, third, fifth]

        # Place bass near C3 (48) and upper voicing tucked below user's hand (or around C4=60)
        bass = 36 + chord_root
        if bass < 40:
            bass += 12
        ceiling = min(66, max(55, trigger_note - 4)) if self.accomp_mode == "smart" else 67
        voicing = [bass]
        for iv in ivs[1:]:
            p = bass + iv
            while p < 48:
                p += 12
            while p > ceiling and p - 12 > bass + 2:
                p -= 12
            if p not in voicing:
                voicing.append(p)
        voicing.sort()
        cname = detect_chord_name(voicing)
        return voicing, cname

    def _on_user_note_for_accomp(self, note: int, vel: int) -> None:
        if self.state == "playing":
            return  # Don't clash with song playback
        if self.accomp_mode == "split" and note >= self.accomp_split:
            return
        now = time.time()
        # Debounce rapid melody notes (only re-harmonize every >= 0.45s in smart mode, or immediately in split mode)
        min_gap = 0.14 if self.accomp_mode == "split" else 0.55
        if now - self._accomp_last_trigger < min_gap:
            return
        voicing, cname = self._choose_voicing_for_note(note)
        if not voicing:
            return
        self._accomp_last_trigger = now
        self._accomp_chord = voicing
        self._accomp_chord_name = cname
        self._accomp_step = 0
        self._emit({"type": "accomp_chord", "chord": cname, "notes": voicing})

        if self.accomp_style == "warm_roll":
            # Immediate lush rolled chord on Channel 2
            def _roll() -> None:
                self._release_accomp_notes()
                if self.use_sustain:
                    self.send_cc(64, 127, self.accomp_channel)
                base_v = max(28, min(86, int(round(vel * self.accomp_vel_scale))))
                for i, p in enumerate(voicing):
                    self.send_note_on(p, min(92, base_v + i * 3), self.accomp_channel)
                    self._accomp_held.add(p)
                    time.sleep(0.032)
            threading.Thread(target=_roll, daemon=True).start()

    def _accomp_loop(self) -> None:
        """Pattern engine for rhythmic styles (ballad_arp, whiskey_blues, night_jazz, bossa_pulse)."""
        while not self._stop_ev.is_set():
            if not self.accomp_enabled or self.state == "playing" or not self._accomp_chord or self.accomp_style == "warm_roll":
                time.sleep(0.06)
                continue
            # Auto-fade out if user stops futzing for > 6 seconds
            if time.time() - self._accomp_last_trigger > 6.0:
                self._release_accomp_notes()
                self._accomp_chord = []
                self._accomp_chord_name = ""
                self._emit({"type": "accomp_chord", "chord": "", "notes": []})
                continue

            chord = list(self._accomp_chord)
            step = self._accomp_step
            self._accomp_step = (self._accomp_step + 1) % 8
            eighth = (60.0 / max(40.0, self.accomp_bpm)) / 2.0
            base_v = max(30, min(84, int(round(80 * self.accomp_vel_scale))))

            if self.accomp_style == "ballad_arp":
                # Flowing 8th-note arpeggio up and down
                seq = chord + list(reversed(chord[1:-1])) if len(chord) > 2 else chord
                p = seq[step % len(seq)]
                if step == 0 and self.use_sustain:
                    self.send_cc(64, 0, self.accomp_channel)
                    time.sleep(0.015)
                    self.send_cc(64, 127, self.accomp_channel)
                self.send_note_on(p, base_v + (6 if step == 0 else 0), self.accomp_channel)
                self._accomp_held.add(p)
                time.sleep(eighth * 0.85)
                self.send_note_off(p, self.accomp_channel)
                self._accomp_held.discard(p)
                time.sleep(eighth * 0.15)

            elif self.accomp_style == "whiskey_blues":
                # Slow swung blues: bass on 0 & 4, upper chord comp on 2 & 6 (with triplet swing)
                swing = 1.28 if (step % 2 == 0) else 0.72
                dur = eighth * swing
                if step in (0, 4):
                    p = chord[0]
                    if step == 0 and self.use_sustain:
                        self.send_cc(64, 0, self.accomp_channel)
                        self.send_cc(64, 127, self.accomp_channel)
                    self.send_note_on(p, base_v + 6, self.accomp_channel)
                    self._accomp_held.add(p)
                    time.sleep(dur * 0.85)
                    self.send_note_off(p, self.accomp_channel)
                    self._accomp_held.discard(p)
                    time.sleep(dur * 0.15)
                elif step in (2, 6):
                    upper = chord[1:] or chord
                    for p in upper:
                        self.send_note_on(p, base_v - 2, self.accomp_channel)
                        self._accomp_held.add(p)
                    time.sleep(dur * 0.75)
                    for p in upper:
                        self.send_note_off(p, self.accomp_channel)
                        self._accomp_held.discard(p)
                    time.sleep(dur * 0.25)
                else:
                    time.sleep(dur)

            elif self.accomp_style == "night_jazz":
                # Soft lounge comping on beat 1 (step 0) and syncopated "& of 2" (step 3)
                if step in (0, 3):
                    if step == 0 and self.use_sustain:
                        self.send_cc(64, 0, self.accomp_channel)
                        self.send_cc(64, 127, self.accomp_channel)
                    for i, p in enumerate(chord):
                        self.send_note_on(p, base_v - 4 + i * 2, self.accomp_channel)
                        self._accomp_held.add(p)
                        time.sleep(0.018)
                    time.sleep(max(0.05, eighth * 0.9))
                    for p in chord:
                        self.send_note_off(p, self.accomp_channel)
                        self._accomp_held.discard(p)
                else:
                    time.sleep(eighth)

            else:  # bossa_pulse
                if step in (0, 3, 6):
                    if step == 0 and self.use_sustain:
                        self.send_cc(64, 0, self.accomp_channel)
                        self.send_cc(64, 127, self.accomp_channel)
                    hit = [chord[0]] if step == 0 else (chord[1:] or chord)
                    for p in hit:
                        self.send_note_on(p, base_v, self.accomp_channel)
                        self._accomp_held.add(p)
                    time.sleep(eighth * 0.72)
                    for p in hit:
                        self.send_note_off(p, self.accomp_channel)
                        self._accomp_held.discard(p)
                    time.sleep(eighth * 0.28)
                else:
                    time.sleep(eighth)

    # ---------------- Status Snapshot ----------------

    def _emit_state(self) -> None:
        self._emit({"type": "state", "status": self.get_status(include_piece_notes=False)})

    def get_status(self, include_piece_notes: bool = False) -> dict[str, Any]:
        cp = self.current_piece
        piece_summary = None
        if cp:
            piece_summary = {
                "id": cp["id"],
                "title": cp["title"],
                "artist": cp.get("artist", ""),
                "bpm": cp.get("bpm", 72),
                "key": cp.get("key", ""),
                "duration": cp.get("duration", 0),
                "note_count": len(cp.get("notes") or []),
            }
            if include_piece_notes:
                piece_summary["notes"] = cp.get("notes") or []
        rb = dict(self.remote_bridge)
        rb_alive = (time.time() - float(rb.get("ts") or 0.0)) < 15.0
        rb["online"] = rb_alive
        wb_status: dict[str, Any] = {"running": False, "peer_count": 0}
        try:
            import aios_wireless_midi

            wb_status = aios_wireless_midi.get_bridge(auto_start=False).get_status(include_discovery=False)
        except Exception:
            pass
        return {
            "ok": True,
            "connected": self._fd is not None,
            "any_midi_ready": (self._fd is not None) or (rb_alive and bool(rb.get("connected"))) or (bool(wb_status.get("running")) and int(wb_status.get("peer_count", 0)) > 0),
            "remote_bridge": rb,
            "wireless_bridge": wb_status,
            "device": self._dev_name,
            "device_path": self._dev_path,
            "devices": self.list_devices(),
            "state": self.state,
            "mode": self.mode,
            "wait_mode": self.wait_mode,
            "tempo_scale": self.tempo_scale,
            "transpose": self.transpose,
            "mack_volume": self.mack_volume,
            "use_sustain": self.use_sustain,
            "solo_program": self.solo_program,
            "accomp_program": self.accomp_program,
            "loop_a": self.loop_a,
            "loop_b": self.loop_b,
            "play_pos": round(self.play_pos, 3),
            "current_piece": piece_summary,
            "queue": [
                {"id": pid, "title": (self.get_piece(pid) or {}).get("title", pid)}
                for pid in self.song_queue
            ],
            "last_chord": self.last_chord,
            "user_notes": sorted(self.user_notes.keys()),
            "mack_notes": sorted(self.mack_notes.keys()),
            "waiting_notes": sorted(self.waiting_notes),
            "score": self._score_dict(),
            "accomp": {
                "enabled": self.accomp_enabled,
                "mode": self.accomp_mode,
                "style": self.accomp_style,
                "key": self.accomp_key,
                "split": self.accomp_split,
                "bpm": self.accomp_bpm,
                "vel_scale": self.accomp_vel_scale,
                "chord": self._accomp_chord_name,
            },
            "voices": GM_VOICES,
            "styles": ACCOMP_STYLES,
            "keys": list(KEY_SCALES.keys()),
        }


_ENGINE: RolandPianoEngine | None = None
_ENGINE_LOCK = threading.Lock()


def get_engine() -> RolandPianoEngine:
    global _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is None:
            _ENGINE = RolandPianoEngine()
        return _ENGINE
