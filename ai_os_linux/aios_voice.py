#!/usr/bin/env python3
"""
aios_voice.py - Private Local Neural Voice Engine for AI_OS (64-thread Xeon CPU).
- TTS: kokoro-onnx v1.0 (warm natural neural voices: am_michael, am_fenrir, am_onyx, am_adam, bm_george, bm_lewis)
- STT: faster-whisper (base.en, int8, CPU) with ffmpeg container transcoding for mobile WebM/MP4/M4A/OGG.
Zero cloud audio leaves this workstation.
"""

from __future__ import annotations

import io
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

MODEL_DIR = Path(os.environ.get("AIOS_VOICE_MODELS", "/mnt/nvme-fast/scratch/voice_models"))
os.environ.setdefault("HF_HOME", str(MODEL_DIR / "hf_cache"))
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
KOKORO_MODEL = MODEL_DIR / "kokoro-v1.0.onnx"
KOKORO_VOICES = MODEL_DIR / "voices-v1.0.bin"
WHISPER_CACHE = MODEL_DIR / "whisper"

CURATED_VOICES = [
    {"id": "am_fenrir", "label": "Fenrir — Deep Gruff Masculine (Default)"},
    {"id": "am_michael", "label": "Michael — Warm Grounded American Male"},
    {"id": "am_onyx", "label": "Onyx — Smooth Low Velvet Male"},
    {"id": "am_adam", "label": "Adam — Classic Deep Male"},
    {"id": "am_eric", "label": "Eric — Relaxed Conversational Male"},
    {"id": "bm_george", "label": "George — Warm Deep British Male"},
    {"id": "bm_lewis", "label": "Lewis — Crisp British Male"},
]
DEFAULT_VOICE = "am_fenrir"

_TTS_LOCK = threading.Lock()
_STT_LOCK = threading.Lock()
_KOKORO: Any = None
_WHISPER: Any = None


def _clean_tts_text(raw: str) -> str:
    txt = str(raw or "")
    txt = re.sub(r"```[\s\S]*?```", " ", txt)
    txt = re.sub(r"(?m)^###\s+(?:DRAW|MEDIA_RUN|SCRATCHPAD|PROPOSAL|STONE_CANDIDATE)[\s\S]*$", "", txt)
    txt = re.sub(r"VENICE_IMAGE_REQUEST[\s\S]*$", "", txt)
    txt = re.sub(r"[*_`#>~]+", "", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt[:1200]


def _get_kokoro() -> Any:
    global _KOKORO
    with _TTS_LOCK:
        if _KOKORO is not None:
            return _KOKORO
        if not KOKORO_MODEL.is_file() or not KOKORO_VOICES.is_file():
            raise FileNotFoundError(f"Kokoro models missing under {MODEL_DIR}")
        import kokoro_onnx  # type: ignore

        _KOKORO = kokoro_onnx.Kokoro(str(KOKORO_MODEL), str(KOKORO_VOICES))
        return _KOKORO


def _get_whisper() -> Any:
    global _WHISPER
    with _STT_LOCK:
        if _WHISPER is not None:
            return _WHISPER
        from faster_whisper import WhisperModel  # type: ignore

        WHISPER_CACHE.mkdir(parents=True, exist_ok=True)
        _WHISPER = WhisperModel(
            os.environ.get("AIOS_WHISPER_MODEL", "base.en"),
            device="cpu",
            compute_type="int8",
            cpu_threads=min(12, max(4, (os.cpu_count() or 8) // 4)),
            download_root=str(WHISPER_CACHE),
        )
        return _WHISPER


def voice_status() -> dict[str, Any]:
    tts_ready = KOKORO_MODEL.is_file() and KOKORO_VOICES.is_file()
    stt_ready = False
    try:
        import faster_whisper  # noqa: F401
        stt_ready = True
    except Exception:
        pass
    return {
        "ok": True,
        "tts_ready": tts_ready,
        "stt_ready": stt_ready,
        "default_voice": DEFAULT_VOICE,
        "voices": CURATED_VOICES,
        "model_dir": str(MODEL_DIR),
    }


def synthesize_wav(text: str, voice: str = DEFAULT_VOICE, speed: float = 0.96) -> tuple[bytes, dict[str, Any]]:
    import soundfile as sf  # type: ignore

    clean = _clean_tts_text(text)
    if not clean:
        raise ValueError("Empty text for TTS")
    t0 = time.monotonic()
    k = _get_kokoro()
    avail = set(k.get_voices())
    v = voice if voice in avail else (DEFAULT_VOICE if DEFAULT_VOICE in avail else "am_michael")
    lang = "en-gb" if v.startswith("b") else "en-us"
    spd = max(0.7, min(1.35, float(speed or 0.96)))
    with _TTS_LOCK:
        samples, sr = k.create(clean, voice=v, speed=spd, lang=lang)
    buf = io.BytesIO()
    sf.write(buf, samples, sr, format="WAV", subtype="PCM_16")
    wav_bytes = buf.getvalue()
    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
    return wav_bytes, {"voice": v, "sr": sr, "duration_sec": round(len(samples) / float(sr), 2), "elapsed_ms": elapsed_ms}


def transcribe_audio(audio_bytes: bytes, filename: str = "mic.webm") -> dict[str, Any]:
    import numpy as np  # type: ignore
    import soundfile as sf  # type: ignore

    if not audio_bytes:
        raise ValueError("Empty audio payload")
    t0 = time.monotonic()
    ext = Path(filename or "mic.webm").suffix.lower() or ".webm"
    if ext not in (".webm", ".wav", ".ogg", ".mp4", ".m4a", ".mp3", ".flac"):
        ext = ".webm"
    with tempfile.TemporaryDirectory(prefix="aios-stt-") as td:
        src = Path(td) / f"in{ext}"
        wav = Path(td) / "in_16k.wav"
        src.write_bytes(audio_bytes)
        proc = subprocess.run(
            ["ffmpeg", "-y", "-i", str(src), "-ac", "1", "-ar", "16000", "-f", "wav", str(wav)],
            capture_output=True,
            timeout=30,
        )
        if proc.returncode != 0 or not wav.is_file():
            raise RuntimeError(f"ffmpeg audio decode failed: {proc.stderr.decode('utf-8', errors='replace')[:240]}")
        audio_np, _ = sf.read(str(wav), dtype="float32")
        if audio_np.ndim > 1:
            audio_np = audio_np.mean(axis=1).astype(np.float32)
        model = _get_whisper()
        with _STT_LOCK:
            segs, info = model.transcribe(audio_np, beam_size=1, vad_filter=True)
            text = " ".join(s.text.strip() for s in segs if s.text.strip()).strip()
    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
    return {
        "ok": True,
        "text": text,
        "language": getattr(info, "language", "en"),
        "duration_sec": round(float(getattr(info, "duration", 0.0) or 0.0), 2),
        "elapsed_ms": elapsed_ms,
    }
