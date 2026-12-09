"""Multimodal intake, ffmpeg video frame extraction & deterministic motion metrics, and Venice image/video generation."""

from __future__ import annotations

import base64
import json
import math
import mimetypes
import os
import random
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from engines import load_sealed_secrets, redact
from rea import FRAMES_DIR, MEDIA_DIR, UPLOADS_DIR, ensure_dirs
from rea.traits import resolve_traits

FFMPEG_BIN = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
FFPROBE_BIN = shutil.which("ffprobe") or "/usr/bin/ffprobe"
MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MiB

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _chmod_private(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def guess_kind(filename: str, mime: str = "") -> str:
    m = (mime or "").lower()
    n = (filename or "").lower()
    if m.startswith("video/") or n.endswith((".mp4", ".mov", ".mkv", ".webm", ".avi")):
        return "video"
    if m.startswith("image/") or n.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
        return "image"
    return "log"


def save_upload(
    filename: str,
    raw_bytes: bytes,
    mime: str = "",
    uploads_dir: Path | None = None,
) -> dict[str, Any]:
    ensure_dirs()
    target_dir = uploads_dir or UPLOADS_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise ValueError(f"Upload exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB limit")
    clean_name = _SAFE_NAME_RE.sub("_", Path(filename or "upload.bin").name)[:80] or "upload.bin"
    att_id = uuid.uuid4().hex[:10]
    out_path = target_dir / f"{att_id}_{clean_name}"
    out_path.write_bytes(raw_bytes)
    _chmod_private(out_path)
    guessed_mime = mime or mimetypes.guess_type(clean_name)[0] or "application/octet-stream"
    return {
        "id": att_id,
        "name": clean_name,
        "path": str(out_path),
        "mime": guessed_mime,
        "kind": guess_kind(clean_name, guessed_mime),
        "size": len(raw_bytes),
    }


def safe_media_path(filename: str, media_dir: Path | None = None) -> Path | None:
    base = (media_dir or MEDIA_DIR).resolve()
    name = Path(filename or "").name
    if not name or name != filename or "/" in filename or "\\" in filename:
        return None
    cand = (base / name).resolve()
    if cand.parent != base or not cand.is_file():
        return None
    return cand


def probe_video_meta(video_path: str | Path) -> dict[str, Any]:
    p = Path(video_path)
    if not p.is_file():
        raise FileNotFoundError(f"Video not found: {p}")
    cmd = [
        FFPROBE_BIN,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,r_frame_rate,duration,nb_frames",
        "-show_entries",
        "format=duration,size",
        "-of",
        "json",
        str(p),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
    if proc.returncode != 0:
        return {"path": str(p), "error": (proc.stderr or "ffprobe failed")[:300]}
    try:
        data = json.loads(proc.stdout or "{}")
    except Exception:
        return {"path": str(p)}
    streams = data.get("streams") or [{}]
    st = streams[0] if streams else {}
    fmt = data.get("format") or {}
    dur = float(st.get("duration") or fmt.get("duration") or 0.0)
    return {
        "width": int(st.get("width") or 0),
        "height": int(st.get("height") or 0),
        "r_frame_rate": str(st.get("r_frame_rate") or ""),
        "duration_sec": round(dur, 3),
        "size_bytes": int(fmt.get("size") or p.stat().st_size),
    }


def extract_video_frames(
    video_path: str | Path,
    mode: str = "cadence",
    max_frames: int = 12,
    frames_root: Path | None = None,
) -> dict[str, Any]:
    """Extract <=12 video frames with ffmpeg into base64 image blocks; always cleans per-run temp dir."""
    p = Path(video_path)
    if not p.is_file():
        raise FileNotFoundError(f"Video not found: {p}")
    cap = max(1, min(int(max_frames), 12))
    root = frames_root or FRAMES_DIR
    root.mkdir(parents=True, exist_ok=True)
    run_dir = root / f"run_{uuid.uuid4().hex[:10]}"
    run_dir.mkdir(parents=True, exist_ok=True)
    meta = probe_video_meta(p)

    try:
        vf = "select='gt(scene,0.25)',scale='min(768,iw)':-2" if mode == "scene" else "fps=1,scale='min(768,iw)':-2"
        out_pat = str(run_dir / "frame_%03d.jpg")
        cmd = [
            FFMPEG_BIN,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(p),
            "-vf",
            vf,
            "-vsync",
            "vfr",
            "-frames:v",
            str(cap),
            "-q:v",
            "4",
            out_pat,
        ]
        subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        files = sorted(run_dir.glob("frame_*.jpg"))
        # Fallback if scene filter found 0 frames (e.g. static or very short clip)
        if not files:
            cmd_fb = [
                FFMPEG_BIN,
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(p),
                "-vf",
                "fps=1,scale='min(768,iw)':-2",
                "-frames:v",
                str(cap),
                "-q:v",
                "4",
                out_pat,
            ]
            subprocess.run(cmd_fb, capture_output=True, text=True, timeout=60, check=False)
            files = sorted(run_dir.glob("frame_*.jpg"))

        image_blocks: list[dict[str, Any]] = []
        for idx, fpath in enumerate(files[:cap]):
            raw = fpath.read_bytes()
            b64 = base64.b64encode(raw).decode("ascii")
            image_blocks.append(
                {
                    "index": idx,
                    "name": fpath.name,
                    "bytes": len(raw),
                    "data_url": f"data:image/jpeg;base64,{b64}",
                }
            )
        return {
            "mode": mode,
            "frame_count": len(image_blocks),
            "max_frames": cap,
            "meta": meta,
            "frames": image_blocks,
            "temp_dir": str(run_dir),
            "cleaned": True,
        }
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


def _frame_ssim_64(a: bytes, b: bytes, w: int = 64, h: int = 64, block: int = 8) -> float:
    """Deterministic Wang et al. SSIM over non-overlapping 8x8 blocks on grayscale bytes."""
    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2
    total = 0.0
    count = 0
    n = block * block
    for by in range(0, h, block):
        for bx in range(0, w, block):
            sa = sb = saa = sbb = sab = 0.0
            for dy in range(block):
                row = (by + dy) * w + bx
                for dx in range(block):
                    va = a[row + dx]
                    vb = b[row + dx]
                    sa += va
                    sb += vb
                    saa += va * va
                    sbb += vb * vb
                    sab += va * vb
            ma = sa / n
            mb = sb / n
            va_var = max(0.0, saa / n - ma * ma)
            vb_var = max(0.0, sbb / n - mb * mb)
            cov = sab / n - ma * mb
            num = (2.0 * ma * mb + c1) * (2.0 * cov + c2)
            den = (ma * ma + mb * mb + c1) * (va_var + vb_var + c2)
            total += num / den if den > 0 else 1.0
            count += 1
    return round(max(0.0, min(1.0, total / max(1, count))), 4)


def _histogram_drift(a: bytes, b: bytes, bins: int = 16) -> float:
    """Normalized L1 luma histogram drift in [0, 1]."""
    ha = [0] * bins
    hb = [0] * bins
    shift = 8 - int(math.log2(bins))
    for v in a:
        ha[v >> shift] += 1
    for v in b:
        hb[v >> shift] += 1
    n = max(1, len(a))
    l1 = sum(abs(ha[i] - hb[i]) for i in range(bins)) / (2.0 * n)
    return round(l1, 4)


def _block_flow_magnitude(a: bytes, b: bytes, w: int = 64, h: int = 64, block: int = 8, radius: int = 3) -> float:
    """Deterministic coarse block-matching optical-flow magnitude (pixels) on 64x64 grayscale frames."""
    mags: list[float] = []
    for by in range(radius, h - block - radius + 1, block):
        for bx in range(radius, w - block - radius + 1, block):
            # Baseline zero-shift SAD (prefers zero motion on flat regions)
            best_sad = 0
            for dy in range(block):
                row = (by + dy) * w + bx
                for dx in range(block):
                    best_sad += abs(a[row + dx] - b[row + dx])
            best_dx = 0
            best_dy = 0
            if best_sad > block * block * 2:
                for sy in range(-radius, radius + 1):
                    for sx in range(-radius, radius + 1):
                        if sx == 0 and sy == 0:
                            continue
                        sad = 0
                        for dy in range(block):
                            ra = (by + dy) * w + bx
                            rb = (by + sy + dy) * w + (bx + sx)
                            for dx in range(block):
                                sad += abs(a[ra + dx] - b[rb + dx])
                            if sad >= best_sad:
                                break
                        if sad < best_sad:
                            best_sad = sad
                            best_dx = sx
                            best_dy = sy
            mags.append(math.hypot(best_dx, best_dy))
    return round(sum(mags) / max(1, len(mags)), 4)


def compute_video_motion(video_path: str | Path, max_frames: int = 12, fps: float = 2.0) -> dict[str, Any]:
    """Compute deterministic per-frame-pair motion metrics with zero model calls."""
    p = Path(video_path)
    if not p.is_file():
        raise FileNotFoundError(f"Video not found: {p}")
    cap = max(2, min(int(max_frames), 24))
    w, h = 64, 64
    meta = probe_video_meta(p)

    cmd = [
        FFMPEG_BIN,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(p),
        "-vf",
        f"fps={fps},scale={w}:{h}:flags=area",
        "-frames:v",
        str(cap),
        "-f",
        "rawvideo",
        "-pix_fmt",
        "gray",
        "pipe:1",
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=60, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg motion decode failed: {(proc.stderr or b'').decode('utf-8', errors='replace')[:300]}")

    raw = proc.stdout or b""
    frame_size = w * h
    n_frames = len(raw) // frame_size
    frames = [raw[i * frame_size : (i + 1) * frame_size] for i in range(n_frames)]

    pairs: list[dict[str, Any]] = []
    for i in range(len(frames) - 1):
        fa, fb = frames[i], frames[i + 1]
        ssim = _frame_ssim_64(fa, fb, w, h)
        ssim_delta = round(1.0 - ssim, 4)
        flow_mag = _block_flow_magnitude(fa, fb, w, h)
        hist_drift = _histogram_drift(fa, fb)
        discontinuity = bool(ssim < 0.72 or hist_drift > 0.35 or flow_mag > 3.2)
        pairs.append(
            {
                "pair": [i, i + 1],
                "ssim": ssim,
                "ssim_delta": ssim_delta,
                "optical_flow_mag": flow_mag,
                "histogram_drift": hist_drift,
                "continuity_flag": not discontinuity,
                "discontinuity": discontinuity,
            }
        )

    if pairs:
        mean_ssim = round(sum(x["ssim"] for x in pairs) / len(pairs), 4)
        max_ssim_delta = round(max(x["ssim_delta"] for x in pairs), 4)
        mean_flow = round(sum(x["optical_flow_mag"] for x in pairs) / len(pairs), 4)
        max_hist = round(max(x["histogram_drift"] for x in pairs), 4)
        disc_count = sum(1 for x in pairs if x["discontinuity"])
    else:
        mean_ssim, max_ssim_delta, mean_flow, max_hist, disc_count = 1.0, 0.0, 0.0, 0.0, 0

    return {
        "video": p.name,
        "meta": meta,
        "sampled_fps": fps,
        "frame_count": n_frames,
        "pair_count": len(pairs),
        "pairs": pairs,
        "summary": {
            "mean_ssim": mean_ssim,
            "max_ssim_delta": max_ssim_delta,
            "mean_optical_flow_mag": mean_flow,
            "max_histogram_drift": max_hist,
            "discontinuity_count": disc_count,
            "coverage_continuity_ok": disc_count == 0,
        },
    }


def venice_generate_image(
    prompt: str,
    negative_prompt: str = "",
    model: str | None = None,
    seed: int | None = None,
    width: int = 1024,
    height: int = 1024,
    steps: int = 25,
    media_dir: Path | None = None,
) -> dict[str, Any]:
    """Generate an uncensored image via Venice /image/generate (reusing verified aios_grok_media contract)."""
    load_sealed_secrets()
    api_key = os.environ.get("VENICE_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("VENICE_API_KEY unset")

    traits = resolve_traits()
    mb = traits.get("media_backends") or {}
    base_url = str(mb.get("venice_base_url") or "https://api.venice.ai/api/v1").rstrip("/")
    gen_model = str(model or mb.get("image_model") or "lustify-v8")
    timeout = int(mb.get("timeout_sec") or 180)
    use_seed = int(seed) if seed is not None else random.randint(1, 2_147_483_647)

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "AI_OS-REA/1.0",
    }
    payload: dict[str, Any] = {
        "model": gen_model,
        "prompt": prompt,
        "seed": use_seed,
        "width": int(width),
        "height": int(height),
        "steps": min(max(int(steps), 1), 50),
        "format": "png",
        "hide_watermark": True,
        "safe_mode": False,
    }
    if negative_prompt:
        payload["negative_prompt"] = negative_prompt

    def _post(body: dict[str, Any]) -> tuple[dict[str, str], dict[str, Any]]:
        req = urllib.request.Request(
            f"{base_url}/image/generate",
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return hdrs, json.loads(resp.read().decode("utf-8"))

    try:
        hdrs, data = _post(payload)
    except urllib.error.HTTPError as exc:
        err = redact(exc.read().decode("utf-8", errors="replace")[:400])
        if exc.code == 400:
            minimal = {
                "model": gen_model,
                "prompt": prompt,
                "seed": use_seed,
                "format": "png",
                "hide_watermark": True,
                "safe_mode": False,
            }
            hdrs, data = _post(minimal)
        else:
            raise RuntimeError(f"Venice image API HTTP {exc.code}: {err}")

    if (
        hdrs.get("x-venice-is-blurred", "").lower() == "true"
        or hdrs.get("x-venice-is-content-violation", "").lower() == "true"
    ) and gen_model != "lustify-v8":
        payload["model"] = "lustify-v8"
        gen_model = "lustify-v8"
        hdrs, data = _post(payload)

    images = data.get("images") or []
    if not images:
        raise RuntimeError("Venice returned no images")

    out_dir = media_dir or MEDIA_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    fname = f"rea_img_{uuid.uuid4().hex[:8]}_{use_seed}.png"
    out_file = out_dir / fname
    out_file.write_bytes(base64.b64decode(images[0]))
    _chmod_private(out_file)
    return {
        "kind": "image",
        "filename": fname,
        "path": str(out_file),
        "url": f"/rea/media/{fname}",
        "model": gen_model,
        "seed": use_seed,
        "bytes": out_file.stat().st_size,
        "blurred": hdrs.get("x-venice-is-blurred", ""),
    }


def venice_generate_video(
    prompt: str,
    negative_prompt: str = "",
    model: str | None = None,
    ref_image_path: str | None = None,
    duration: str = "5s",
    resolution: str = "720p",
    aspect_ratio: str = "16:9",
    media_dir: Path | None = None,
) -> dict[str, Any]:
    """Generate a video via Venice async /video/queue -> /video/retrieve (Wan 3.0)."""
    load_sealed_secrets()
    api_key = os.environ.get("VENICE_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("VENICE_API_KEY unset")

    traits = resolve_traits()
    mb = traits.get("media_backends") or {}
    base_url = str(mb.get("venice_base_url") or "https://api.venice.ai/api/v1").rstrip("/")
    gen_model = str(model or mb.get("video_model") or "wan-3-0-text-to-video")
    timeout = int(mb.get("timeout_sec") or 300)

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "AI_OS-REA/1.0",
    }
    vpayload: dict[str, Any] = {
        "model": gen_model,
        "prompt": prompt,
        "duration": duration,
        "resolution": resolution,
        "aspect_ratio": aspect_ratio,
    }
    if negative_prompt:
        vpayload["negative_prompt"] = negative_prompt
    if ref_image_path and Path(ref_image_path).is_file():
        mime, _ = mimetypes.guess_type(ref_image_path)
        b64 = base64.b64encode(Path(ref_image_path).read_bytes()).decode("ascii")
        vpayload["image_url"] = f"data:{mime or 'image/png'};base64,{b64}"

    req = urllib.request.Request(
        f"{base_url}/video/queue",
        data=json.dumps(vpayload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            qdata = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err = redact(exc.read().decode("utf-8", errors="replace")[:400])
        raise RuntimeError(f"Venice video/queue HTTP {exc.code}: {err}")

    queue_id = str(qdata.get("queue_id") or "")
    if not queue_id:
        raise RuntimeError(f"Venice video/queue missing queue_id: {json.dumps(qdata)[:240]}")

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(5.0)
        rreq = urllib.request.Request(
            f"{base_url}/video/retrieve",
            data=json.dumps({"queue_id": queue_id, "model": gen_model, "delete_media_on_completion": False}).encode("utf-8"),
            headers={**headers, "Accept": "*/*"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(rreq, timeout=60) as rresp:
                ctype = (rresp.headers.get("Content-Type") or "").lower()
                raw = rresp.read()
                if "video/" in ctype or "octet-stream" in ctype:
                    out_dir = media_dir or MEDIA_DIR
                    out_dir.mkdir(parents=True, exist_ok=True)
                    fname = f"rea_vid_{uuid.uuid4().hex[:8]}.mp4"
                    out_file = out_dir / fname
                    out_file.write_bytes(raw)
                    _chmod_private(out_file)
                    return {
                        "kind": "video",
                        "filename": fname,
                        "path": str(out_file),
                        "url": f"/rea/media/{fname}",
                        "model": gen_model,
                        "queue_id": queue_id,
                        "bytes": len(raw),
                    }
                j = json.loads(raw.decode("utf-8", errors="replace"))
                if str(j.get("status") or "").lower() in ("failed", "error"):
                    raise RuntimeError(f"Venice video render failed: {j}")
        except urllib.error.HTTPError as exc:
            if exc.code >= 500:
                continue
            err = redact(exc.read().decode("utf-8", errors="replace")[:300])
            raise RuntimeError(f"Venice video/retrieve HTTP {exc.code}: {err}")

    raise RuntimeError(f"Venice video timed out after {timeout}s (queue_id={queue_id})")
