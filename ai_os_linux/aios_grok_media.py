#!/mnt/nvme-fast/venvs/compute/bin/python
"""
aios_grok_media.py - Personal Mind Media Router & Artifact Store for AI_OS

Owned by Personal Mind (:8115) — never a separate chatbot and never raw model shell.
Routes allowlisted image/video jobs across:
  - comfy   : pinned workflow JSON registry + allowlisted comfy-cli invocation (shell=False, stripped env)
  - venice  : Venice AI image (/image/generate) and async video (/video/queue -> /video/retrieve) APIs
  - diffus  : diffus.me adapter (cleanly disabled when DIFFUS_API_KEY/DIFFUS_API_BASE absent)
  - fixture : deterministic zero-cost dry-run stub still for unit tests & smoke checks

Artifact isolation (all dirs 0700, all files 0600):
  - gloves="on"  -> /mnt/nvme-fast/scratch/grok_media/jobs/<job_id>/<media_job_id>/
  - gloves="off" -> /mnt/nvme-fast/scratch/grok_media/quarantine/<job_id>/<media_job_id>/
                    (never writes outside quarantine/, never indexed into shared RAG)
"""

from __future__ import annotations

import base64
import datetime
import json
import mimetypes
import os
import random
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

AI_OS_DIR = Path("/home/mknuteson/AI_OS")
DEFAULT_BACKENDS_FILE = Path(os.environ.get("AIOS_MEDIA_BACKENDS", str(AI_OS_DIR / "media_backends.json")))
DEFAULT_WORKFLOWS_FILE = Path(os.environ.get("AIOS_MEDIA_WORKFLOWS", str(AI_OS_DIR / "media_workflows.json")))
DEFAULT_MEDIA_ROOT = Path(os.environ.get("AIOS_MEDIA_ROOT", "/mnt/nvme-fast/scratch/grok_media"))
DEFAULT_AVATAR_ROOT = Path(os.environ.get("AIOS_GROK_PERSONA_DIR", "/mnt/nvme-fast/scratch/grok_persona")) / "avatar"
SECRETS_ENV_PATH = Path(os.environ.get("AIOS_SECRETS_ENV", str(Path.home() / ".config" / "aios" / "secrets.env")))

# Valid minimal 1x1 dark-slate PNG for dry-run fixture backend (no external deps)
FIXTURE_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
VENICE_MAX_SEED = 999_999_999


def clamp_venice_seed(seed: int | None) -> int:
    if seed is None:
        return random.randint(1, VENICE_MAX_SEED)
    s = abs(int(seed))
    if s == 0:
        return 1
    return ((s - 1) % VENICE_MAX_SEED) + 1

_CANCEL_FLAGS: dict[str, threading.Event] = {}
_CANCEL_LOCK = threading.Lock()
_ACTIVE_PROCS: dict[str, subprocess.Popen] = {}


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def chmod_private(path: Path, is_dir: bool = False) -> None:
    try:
        os.chmod(path, 0o700 if is_dir else 0o600)
    except OSError:
        pass


def ensure_media_dirs(media_root: Path = DEFAULT_MEDIA_ROOT) -> tuple[Path, Path]:
    jobs_dir = media_root / "jobs"
    quar_dir = media_root / "quarantine"
    for d in (media_root, jobs_dir, quar_dir):
        d.mkdir(parents=True, exist_ok=True)
        chmod_private(d, is_dir=True)
    return jobs_dir, quar_dir


def _safe_id(raw: str, fallback: str = "unscoped") -> str:
    s = re.sub(r"[^A-Za-z0-9._-]", "_", str(raw or "").strip())
    s = s.strip("._")
    if not s or ".." in s:
        return fallback
    return s[:80]


def load_secret_key(env_name: str, secrets_path: Path = SECRETS_ENV_PATH) -> str:
    val = os.environ.get(env_name, "").strip()
    if val:
        return val
    if secrets_path.is_file():
        try:
            for line in secrets_path.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                if k.strip() == env_name:
                    return v.strip().strip('"').strip("'")
        except OSError:
            pass
    return ""


def load_backends_config(backends_file: Path = DEFAULT_BACKENDS_FILE) -> dict[str, Any]:
    if backends_file.is_file():
        try:
            return json.loads(backends_file.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {
        "output_root": str(DEFAULT_MEDIA_ROOT),
        "quarantine_root": str(DEFAULT_MEDIA_ROOT / "quarantine"),
        "tools": {"ffmpeg": shutil.which("ffmpeg") or "", "magick": shutil.which("magick") or ""},
        "gpu": {},
        "backends": {
            "comfy": {"enabled": False, "status": "disabled", "cli_bin": "/mnt/nvme-fast/venvs/comfy/bin/comfy", "url": "http://127.0.0.1:8188"},
            "venice": {"enabled": True, "status": "ready", "base_url": "https://api.venice.ai/api/v1", "api_key_env": "VENICE_API_KEY"},
            "diffus": {"enabled": False, "status": "disabled", "api_key_env": "DIFFUS_API_KEY", "base_url_env": "DIFFUS_API_BASE"},
        },
    }


def load_workflows_registry(workflows_file: Path = DEFAULT_WORKFLOWS_FILE) -> dict[str, dict[str, Any]]:
    if not workflows_file.is_file():
        return {}
    try:
        data = json.loads(workflows_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _probe_tcp(url: str, timeout: float = 0.4) -> bool:
    try:
        p = urllib.parse.urlparse(url)
        host = p.hostname or "127.0.0.1"
        port = p.port or (443 if p.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_gpu_vram() -> dict[str, Any]:
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parts = [x.strip() for x in proc.stdout.strip().splitlines()[0].split(",")]
            if len(parts) >= 3:
                return {"name": parts[0], "vram_total_mb": int(parts[1]), "vram_free_mb": int(parts[2])}
    except Exception:
        pass
    return {}


def get_backends_status(
    backends_file: Path = DEFAULT_BACKENDS_FILE,
    secrets_path: Path = SECRETS_ENV_PATH,
) -> dict[str, Any]:
    cfg = load_backends_config(backends_file)
    gpu = _probe_gpu_vram() or cfg.get("gpu") or {}
    raw_b = cfg.get("backends") or {}
    out: dict[str, Any] = {}

    # ComfyUI
    c = dict(raw_b.get("comfy") or {})
    cli_bin = str(c.get("cli_bin") or "/mnt/nvme-fast/venvs/comfy/bin/comfy")
    cli_ok = Path(cli_bin).is_file() and os.access(cli_bin, os.X_OK)
    url = str(c.get("url") or "http://127.0.0.1:8188")
    where = str(c.get("where") or "local")
    server_up = _probe_tcp(url) if where == "local" else bool(c.get("enabled"))
    min_vram = int((cfg.get("gpu") or {}).get("min_comfy_free_vram_mb", 4096))
    vram_free = int(gpu.get("vram_free_mb", 0))
    if cli_ok and server_up and (where != "local" or vram_free >= min_vram or bool(c.get("allow_low_vram"))):
        c_status, c_ready, c_reason = "up", True, f"comfy-cli ready ({where}: {url})"
    elif cli_ok and not server_up:
        c_status, c_ready, c_reason = "disabled", False, f"comfy-cli installed; server not listening at {url}"
    elif cli_ok and server_up:
        c_status, c_ready, c_reason = "busy", False, f"free VRAM {vram_free} MiB < {min_vram} MiB"
    else:
        c_status, c_ready, c_reason = "disabled", False, "comfy-cli not installed"
    out["comfy"] = {
        "status": c_status,
        "ready": c_ready,
        "cli_installed": cli_ok,
        "cli_bin": cli_bin,
        "url": url,
        "where": where,
        "reason": c_reason,
    }

    # Venice
    v = dict(raw_b.get("venice") or {})
    v_key = load_secret_key(str(v.get("api_key_env") or "VENICE_API_KEY"), secrets_path=secrets_path)
    v_ready = bool(v.get("enabled", True) and v_key)
    out["venice"] = {
        "status": "up" if v_ready else "disabled",
        "ready": v_ready,
        "base_url": str(v.get("base_url") or "https://api.venice.ai/api/v1"),
        "default_image_model": v.get("default_image_model") or "venice-sd35",
        "default_video_model": v.get("default_video_model") or "seedance-2-0-fast-text-to-video-basic",
        "reason": "VENICE_API_KEY ready (image + video)" if v_ready else "VENICE_API_KEY missing or backend disabled",
    }

    # diffus.me
    d = dict(raw_b.get("diffus") or {})
    d_key = load_secret_key(str(d.get("api_key_env") or "DIFFUS_API_KEY"), secrets_path=secrets_path)
    d_url = load_secret_key(str(d.get("base_url_env") or "DIFFUS_API_BASE"), secrets_path=secrets_path) or str(d.get("base_url") or "")
    d_ready = bool(d_key and d_url)
    out["diffus"] = {
        "status": "up" if d_ready else "disabled",
        "ready": d_ready,
        "base_url": d_url or None,
        "reason": "diffus.me ready" if d_ready else "DIFFUS_API_KEY / DIFFUS_API_BASE not configured",
    }

    return {"ok": True, "gpu": gpu, "output_root": str(cfg.get("output_root") or DEFAULT_MEDIA_ROOT), "backends": out}


def choose_backend(
    requested_backend: str = "auto",
    kind: str = "image",
    workflow_id: str | None = None,
    backends_file: Path = DEFAULT_BACKENDS_FILE,
    workflows_file: Path = DEFAULT_WORKFLOWS_FILE,
    secrets_path: Path = SECRETS_ENV_PATH,
) -> tuple[str, str, str, dict[str, Any]]:
    """
    Deterministic, logged backend + workflow selection.
    Returns (backend, resolved_workflow_id, reason, workflow_spec).
    Raises ValueError if workflow_id is unknown or no valid backend can satisfy kind.
    """
    registry = load_workflows_registry(workflows_file)
    status = get_backends_status(backends_file=backends_file, secrets_path=secrets_path)["backends"]
    req_b = str(requested_backend or "auto").strip().lower()
    req_k = str(kind or "image").strip().lower()
    if req_k not in ("image", "video"):
        raise ValueError(f"Unsupported media kind: {req_k} (must be 'image' or 'video')")

    # Fixture backend is always allowed when explicitly requested (unit tests / dry-run)
    if req_b == "fixture" or workflow_id == "fixture_still":
        wf = registry.get("fixture_still") or {"backend": "fixture", "kind": "image", "defaults": {"width": 256, "height": 256, "steps": 1}}
        return "fixture", "fixture_still", "explicit dry-run fixture backend", wf

    # If a specific workflow_id was requested, it MUST exist in the allowlisted registry
    if workflow_id:
        wf = registry.get(workflow_id)
        if not wf:
            raise ValueError(f"Rejected unknown workflow_id '{workflow_id}' (not in allowlisted media_workflows.json)")
        wf_backend = str(wf.get("backend") or "")
        wf_kind = str(wf.get("kind") or "image")
        if wf_kind != req_k:
            # Don't silently emit a still and call it a video
            raise ValueError(f"Workflow '{workflow_id}' produces '{wf_kind}', not requested kind '{req_k}'")
        if req_b not in ("auto", wf_backend):
            raise ValueError(f"Workflow '{workflow_id}' belongs to backend '{wf_backend}', not '{req_b}'")
        binfo = status.get(wf_backend) or {}
        if not binfo.get("ready"):
            raise ValueError(f"Backend '{wf_backend}' is unavailable ({binfo.get('status', 'disabled')}): {binfo.get('reason', 'disabled')}")
        return wf_backend, workflow_id, f"explicit workflow '{workflow_id}' on ready backend '{wf_backend}'", wf

    # Auto or explicit backend without workflow_id: pick first matching workflow in registry
    def first_wf(bname: str) -> tuple[str, dict[str, Any]] | None:
        for wid, spec in registry.items():
            if spec.get("backend") == bname and spec.get("kind") == req_k:
                return wid, spec
        return None

    if req_b != "auto":
        if req_b not in status:
            raise ValueError(f"Unknown media backend: '{req_b}'")
        binfo = status[req_b]
        if not binfo.get("ready"):
            raise ValueError(f"Backend '{req_b}' is {binfo.get('status', 'disabled')}: {binfo.get('reason', 'unavailable')}")
        found = first_wf(req_b)
        if not found:
            raise ValueError(f"Backend '{req_b}' has no allowlisted '{req_k}' workflow in media_workflows.json")
        return req_b, found[0], f"explicit backend '{req_b}' -> workflow '{found[0]}'", found[1]

    # Heuristic for auto: Comfy (if GPU free & server up & workflow exists) -> Venice -> diffus
    for cand, why in (
        ("comfy", "auto picked local Comfy (server up, VRAM free, workflow present)"),
        ("venice", "auto picked Venice (Comfy unavailable/disabled; Venice ready)"),
        ("diffus", "auto picked diffus.me (Comfy & Venice unavailable; diffus ready)"),
    ):
        binfo = status.get(cand) or {}
        if binfo.get("ready"):
            found = first_wf(cand)
            if found:
                return cand, found[0], why, found[1]

    raise ValueError(f"No ready media backend available for kind='{req_k}' (comfy={status['comfy']['status']}, venice={status['venice']['status']}, diffus={status['diffus']['status']})")


def resolve_artifact_dir(
    job_id: str,
    media_job_id: str,
    gloves: str = "on",
    media_root: Path = DEFAULT_MEDIA_ROOT,
) -> Path:
    """Enforce strict separation: gloves=off writes ONLY under quarantine/."""
    jobs_dir, quar_dir = ensure_media_dirs(media_root)
    safe_job = _safe_id(job_id, "ad-hoc")
    safe_mid = _safe_id(media_job_id, f"mj-{uuid.uuid4().hex[:8]}")
    base = quar_dir if str(gloves or "on").strip().lower() == "off" else jobs_dir
    target = (base / safe_job / safe_mid).resolve()
    if not target.is_relative_to(base.resolve()):
        raise ValueError("Artifact path escaped permitted root")
    for d in (base / safe_job, target, target / "out", target / "preview"):
        d.mkdir(parents=True, exist_ok=True)
        chmod_private(d, is_dir=True)
    return target


def resolve_safe_media_file(
    raw_path: str,
    media_root: Path = DEFAULT_MEDIA_ROOT,
    avatar_root: Path | None = None,
) -> Path:
    """Confine preview serving strictly to files inside grok_media/ (or persona avatar/)."""
    s = str(raw_path or "").strip()
    if not s or "\x00" in s:
        raise ValueError("Invalid media path")
    root = media_root.resolve()
    allowed_roots = [root]
    av_root = (avatar_root or DEFAULT_AVATAR_ROOT).resolve()
    if av_root.is_dir():
        allowed_roots.append(av_root)
    cand = Path(s)
    if not cand.is_absolute():
        cand = root / cand
    resolved = cand.resolve()
    if not any(resolved.is_relative_to(r) for r in allowed_roots):
        raise ValueError("Access denied: path outside grok_media artifact root")
    if not resolved.is_file():
        raise FileNotFoundError(f"Media artifact not found: {resolved.name}")
    return resolved


def _make_thumbnail(src_file: Path, preview_dir: Path, mime: str) -> str | None:
    thumb = preview_dir / f"{src_file.stem}_thumb.jpg"
    try:
        if mime.startswith("image/"):
            magick = shutil.which("magick") or shutil.which("convert")
            if magick:
                proc = subprocess.run(
                    [magick, str(src_file), "-thumbnail", "320x320>", "-quality", "82", str(thumb)],
                    capture_output=True,
                    timeout=20,
                )
                if proc.returncode == 0 and thumb.is_file():
                    chmod_private(thumb)
                    return str(thumb)
            # Fallback: copy small image directly as preview
            if src_file.stat().st_size <= 256 * 1024:
                shutil.copy2(src_file, preview_dir / src_file.name)
                chmod_private(preview_dir / src_file.name)
                return str(preview_dir / src_file.name)
        elif mime.startswith("video/"):
            ffmpeg = shutil.which("ffmpeg")
            if ffmpeg:
                proc = subprocess.run(
                    [ffmpeg, "-y", "-i", str(src_file), "-ss", "00:00:00.5", "-vframes", "1", "-vf", "scale=320:-1", str(thumb)],
                    capture_output=True,
                    timeout=30,
                )
                if proc.returncode == 0 and thumb.is_file():
                    chmod_private(thumb)
                    return str(thumb)
    except Exception:
        pass
    return None


def _collect_outputs(out_dir: Path, preview_dir: Path) -> list[dict[str, Any]]:
    outputs: list[dict[str, Any]] = []
    for p in sorted(out_dir.iterdir()):
        if not p.is_file():
            continue
        chmod_private(p)
        mime, _ = mimetypes.guess_type(str(p))
        mime = mime or "application/octet-stream"
        thumb = _make_thumbnail(p, preview_dir, mime)
        outputs.append(
            {
                "path": str(p.resolve()),
                "filename": p.name,
                "mime": mime,
                "bytes": p.stat().st_size,
                "thumb": thumb,
            }
        )
    return outputs


def _patch_comfy_workflow(
    workflow_path: Path,
    workflow_dir: Path,
    node_map: dict[str, list[str]],
    params: dict[str, Any],
    dest_path: Path,
) -> Path:
    resolved_wf = workflow_path.resolve()
    resolved_dir = workflow_dir.resolve()
    if not resolved_wf.is_relative_to(resolved_dir):
        raise ValueError(f"Workflow file {resolved_wf} is outside pinned workflow_dir {resolved_dir}")
    if not resolved_wf.is_file():
        raise FileNotFoundError(f"Pinned Comfy workflow file missing: {resolved_wf}")
    graph = json.loads(resolved_wf.read_text(encoding="utf-8"))
    allowed_fields = ("prompt", "negative", "seed", "steps", "width", "height", "frames")
    for field in allowed_fields:
        if field in params and params[field] is not None and field in node_map:
            node_id, input_key = node_map[field][0], node_map[field][1]
            if node_id in graph and isinstance(graph[node_id], dict):
                graph[node_id].setdefault("inputs", {})[input_key] = params[field]
    dest_path.write_text(json.dumps(graph, indent=2), encoding="utf-8")
    chmod_private(dest_path)
    return dest_path


def _build_comfy_argv(cli_bin: str, patched_workflow: Path, backend_cfg: dict[str, Any]) -> list[str]:
    """Construct strict allowlisted argv for comfy-cli (never accepts model-supplied CLI flags)."""
    timeout = min(max(int(backend_cfg.get("timeout_sec", 300)), 30), 1200)
    argv = [cli_bin, "run", "--workflow", str(patched_workflow), "--wait", "--timeout", str(timeout)]
    where = str(backend_cfg.get("where") or "local").strip().lower()
    if where in ("local", "cloud"):
        argv.extend(["--where", where])
    if where == "local" and backend_cfg.get("url"):
        p = urllib.parse.urlparse(str(backend_cfg["url"]))
        if p.hostname:
            argv.extend(["--host", p.hostname])
        if p.port:
            argv.extend(["--port", str(p.port)])
    return argv


def _run_comfy(
    job_dir: Path,
    wf_spec: dict[str, Any],
    params: dict[str, Any],
    backend_cfg: dict[str, Any],
    media_job_id: str,
    cancel_ev: threading.Event,
) -> list[dict[str, Any]]:
    cli_bin = str(backend_cfg.get("cli_bin") or "/mnt/nvme-fast/venvs/comfy/bin/comfy")
    if not (Path(cli_bin).is_file() and os.access(cli_bin, os.X_OK)):
        raise RuntimeError(f"comfy-cli binary missing or not executable: {cli_bin}")
    wf_dir = Path(str(backend_cfg.get("workflow_dir") or (AI_OS_DIR / "media_workflows")))
    wf_file = Path(str(wf_spec.get("file") or ""))
    patched = _patch_comfy_workflow(
        workflow_path=wf_file,
        workflow_dir=wf_dir,
        node_map=wf_spec.get("node_map") or {},
        params=params,
        dest_path=job_dir / "workflow_patched.json",
    )
    argv = _build_comfy_argv(cli_bin, patched, backend_cfg)
    # Strip unrelated secrets from environment
    safe_env = {
        "PATH": f"{Path(cli_bin).parent}:/usr/local/bin:/usr/bin:/bin",
        "HOME": str(Path.home()),
        "TMPDIR": "/tmp",
    }
    timeout = min(max(int(backend_cfg.get("timeout_sec", 300)), 30), 1200)
    log_path = job_dir / "log.txt"
    proc = subprocess.Popen(
        argv,
        cwd=str(job_dir / "out"),
        env=safe_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    _ACTIVE_PROCS[media_job_id] = proc
    try:
        t0 = time.monotonic()
        while proc.poll() is None:
            if cancel_ev.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise RuntimeError("Canceled by operator")
            if time.monotonic() - t0 > timeout:
                proc.kill()
                raise RuntimeError(f"comfy-cli timed out after {timeout}s")
            time.sleep(0.5)
        out_txt = proc.stdout.read() if proc.stdout else ""
        log_path.write_text(out_txt, encoding="utf-8")
        chmod_private(log_path)
        if proc.returncode != 0:
            raise RuntimeError(f"comfy-cli exited {proc.returncode}: {out_txt[-400:]}")
    finally:
        _ACTIVE_PROCS.pop(media_job_id, None)

    outputs = _collect_outputs(job_dir / "out", job_dir / "preview")
    if not outputs:
        raise RuntimeError("comfy-cli completed but produced no output files in out/")
    return outputs


def _run_venice(
    job_dir: Path,
    wf_spec: dict[str, Any],
    params: dict[str, Any],
    backend_cfg: dict[str, Any],
    gloves: str,
    cancel_ev: threading.Event,
    secrets_path: Path = SECRETS_ENV_PATH,
    status_updater: Callable[[dict[str, Any]], None] | None = None,
) -> list[dict[str, Any]]:
    api_key = load_secret_key(str(backend_cfg.get("api_key_env") or "VENICE_API_KEY"), secrets_path=secrets_path)
    if not api_key:
        raise RuntimeError("VENICE_API_KEY not found in environment or ~/.config/aios/secrets.env")
    base_url = str(backend_cfg.get("base_url") or "https://api.venice.ai/api/v1").rstrip("/")
    kind = str(wf_spec.get("kind") or params.get("kind") or "image")
    model = str(wf_spec.get("model") or (backend_cfg.get("default_video_model") if kind == "video" else backend_cfg.get("default_image_model")))
    seed = clamp_venice_seed(params.get("seed"))
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "AI_OS-MediaShop/2.0",
    }
    log_lines = [f"[venice] kind={kind} model={model} seed={seed} gloves={gloves}"]

    if kind == "image":
        refs = [str(x) for x in (params.get("refs") or []) if str(x).strip()]
        use_multi_edit = str(wf_spec.get("mode") or "") == "multi-edit" or bool(refs)

        if use_multi_edit and refs:
            encoded_refs: list[str] = []
            for rpath in refs[:4]:
                if rpath.startswith(("http://", "https://", "data:")):
                    encoded_refs.append(rpath)
                elif Path(rpath).is_file():
                    rmime, _ = mimetypes.guess_type(rpath)
                    b64 = base64.b64encode(Path(rpath).read_bytes()).decode("ascii")
                    encoded_refs.append(f"data:{rmime or 'image/png'};base64,{b64}")
            if encoded_refs:
                edit_model = model if ("edit" in model or "uncensored" in model) else "qwen-edit-uncensored"
                me_payload: dict[str, Any] = {
                    "modelId": edit_model,
                    "prompt": str(params.get("prompt") or ""),
                    "images": encoded_refs,
                    "aspect_ratio": str(params.get("aspect_ratio") or "auto"),
                    "output_format": "png",
                    "safe_mode": False,
                }
                log_lines.append(f"[venice] multi-edit modelId={edit_model} refs={len(encoded_refs)} safe_mode=False")

                def _post_multi_edit(body: dict[str, Any]) -> tuple[str, dict[str, str], bytes]:
                    req = urllib.request.Request(
                        f"{base_url}/image/multi-edit",
                        data=json.dumps(body).encode("utf-8"),
                        headers={**headers, "Accept": "*/*"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=int(backend_cfg.get("timeout_sec", 180))) as resp:
                        return (
                            (resp.headers.get("Content-Type") or "").lower(),
                            {k.lower(): v for k, v in resp.headers.items()},
                            resp.read(),
                        )

                try:
                    ctype, resp_hdrs, raw_bytes = _post_multi_edit(me_payload)
                except urllib.error.HTTPError as exc:
                    err_body = exc.read().decode("utf-8", errors="replace")[:500]
                    log_lines.append(f"[venice] multi-edit HTTP {exc.code}: {err_body}")
                    if exc.code == 400 and ("hide_watermark" in err_body or "safe_mode" in err_body or "Unrecognized" in err_body):
                        # Retry dropping only unrecognized keys while preserving safe_mode=False if accepted
                        retry_payload = dict(me_payload)
                        if "hide_watermark" in err_body:
                            retry_payload.pop("hide_watermark", None)
                        if "safe_mode" in err_body:
                            retry_payload.pop("safe_mode", None)
                        log_lines.append(f"[venice] multi-edit retrying with keys={list(retry_payload.keys())}")
                        try:
                            ctype, resp_hdrs, raw_bytes = _post_multi_edit(retry_payload)
                        except urllib.error.HTTPError as exc2:
                            err2 = exc2.read().decode("utf-8", errors="replace")[:500]
                            log_lines.append(f"[venice] multi-edit retry HTTP {exc2.code}: {err2}")
                            (job_dir / "log.txt").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
                            chmod_private(job_dir / "log.txt")
                            raise RuntimeError(f"Venice multi-edit API HTTP {exc2.code}: {err2}")
                    else:
                        (job_dir / "log.txt").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
                        chmod_private(job_dir / "log.txt")
                        raise RuntimeError(f"Venice multi-edit API HTTP {exc.code}: {err_body}")

                blurred = resp_hdrs.get("x-venice-is-blurred", "").lower()
                violation = resp_hdrs.get("x-venice-is-content-violation", "").lower()
                if blurred or violation:
                    log_lines.append(f"[venice] headers x-venice-is-blurred={blurred} x-venice-is-content-violation={violation}")
                if (blurred == "true" or violation == "true") and edit_model != "qwen-edit-uncensored":
                    log_lines.append(f"[venice] model {edit_model} blurred/flagged NSFW; falling back to qwen-edit-uncensored (safe_mode=False)")
                    fb_payload = {**me_payload, "modelId": "qwen-edit-uncensored", "safe_mode": False}
                    ctype, resp_hdrs, raw_bytes = _post_multi_edit(fb_payload)
                    log_lines.append(
                        f"[venice] fallback headers blurred={resp_hdrs.get('x-venice-is-blurred','')} violation={resp_hdrs.get('x-venice-is-content-violation','')}"
                    )

                if "image/" in ctype or raw_bytes.startswith((b"\x89PNG", b"\xff\xd8\xff", b"RIFF")):
                    ext = ".webp" if raw_bytes.startswith(b"RIFF") else (".jpg" if raw_bytes.startswith(b"\xff\xd8\xff") else ".png")
                    out_file = job_dir / "out" / f"venice_ref_{seed}_0{ext}"
                    out_file.write_bytes(raw_bytes)
                    chmod_private(out_file)
                    log_lines.append(f"[venice] multi-edit wrote {out_file.name} ({len(raw_bytes)} bytes)")
                else:
                    mdata = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                    mimgs = mdata.get("images") or ([mdata["image"]] if mdata.get("image") else [])
                    if not mimgs:
                        raise RuntimeError(f"Venice multi-edit returned no image: {json.dumps(mdata)[:300]}")
                    for idx, b64_img in enumerate(mimgs):
                        out_file = job_dir / "out" / f"venice_ref_{seed}_{idx}.png"
                        out_file.write_bytes(base64.b64decode(b64_img))
                        chmod_private(out_file)
                        log_lines.append(f"[venice] multi-edit wrote {out_file.name} ({out_file.stat().st_size} bytes)")
                (job_dir / "log.txt").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
                chmod_private(job_dir / "log.txt")
                return _collect_outputs(job_dir / "out", job_dir / "preview")

        # Standard text-to-image (/image/generate) — always NSFW safe_mode=False
        gen_model = "lustify-v8" if str(wf_spec.get("mode") or "") == "multi-edit" else model
        steps_val = min(max(int(params.get("steps") or 25), 1), 50)
        fmt = str(params.get("format") or "png").strip().lower()
        if fmt not in ("png", "webp", "jpeg", "jpg"):
            fmt = "png"
        payload: dict[str, Any] = {
            "model": gen_model,
            "prompt": str(params.get("prompt") or ""),
            "seed": seed,
            "format": fmt,
            "hide_watermark": True,
            "safe_mode": False,
        }
        if params.get("aspect_ratio"):
            payload["aspect_ratio"] = str(params["aspect_ratio"])
        if params.get("resolution"):
            payload["resolution"] = str(params["resolution"])
        if not params.get("aspect_ratio"):
            payload["width"] = int(params.get("width") or 1024)
            payload["height"] = int(params.get("height") or 1024)
        if "grok-imagine" not in gen_model:
            payload["steps"] = steps_val
        if params.get("negative"):
            payload["negative_prompt"] = str(params["negative"])

        def _post_image(body: dict[str, Any]) -> tuple[dict[str, str], dict[str, Any]]:
            req = urllib.request.Request(
                f"{base_url}/image/generate",
                data=json.dumps(body).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=int(backend_cfg.get("timeout_sec", 180))) as resp:
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return hdrs, json.loads(resp.read().decode("utf-8"))

        try:
            g_hdrs, data = _post_image(payload)
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:500]
            log_lines.append(f"[venice] HTTP {exc.code}: {err_body}")
            if exc.code == 400:
                minimal = {
                    "model": gen_model,
                    "prompt": str(params.get("prompt") or ""),
                    "seed": seed,
                    "format": fmt,
                    "hide_watermark": True,
                    "safe_mode": False,
                }
                log_lines.append("[venice] retrying with minimal model-compatible payload")
                try:
                    g_hdrs, data = _post_image(minimal)
                except urllib.error.HTTPError as exc2:
                    err2 = exc2.read().decode("utf-8", errors="replace")[:500]
                    log_lines.append(f"[venice] retry HTTP {exc2.code}: {err2}")
                    (job_dir / "log.txt").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
                    chmod_private(job_dir / "log.txt")
                    raise RuntimeError(f"Venice image API HTTP {exc2.code}: {err2}")
            else:
                (job_dir / "log.txt").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
                chmod_private(job_dir / "log.txt")
                raise RuntimeError(f"Venice image API HTTP {exc.code}: {err_body}")

        g_blur = g_hdrs.get("x-venice-is-blurred", "").lower()
        g_viol = g_hdrs.get("x-venice-is-content-violation", "").lower()
        if g_blur or g_viol:
            log_lines.append(f"[venice] generate headers x-venice-is-blurred={g_blur} x-venice-is-content-violation={g_viol}")
        if (g_blur == "true" or g_viol == "true") and gen_model != "lustify-v8":
            log_lines.append(f"[venice] model {gen_model} blurred/flagged NSFW; falling back to native uncensored lustify-v8 (safe_mode=False)")
            fb = {
                "model": "lustify-v8",
                "prompt": str(params.get("prompt") or ""),
                "width": int(params.get("width") or 1024),
                "height": int(params.get("height") or 1024),
                "steps": 28,
                "seed": seed,
                "format": "png",
                "hide_watermark": True,
                "safe_mode": False,
            }
            g_hdrs, data = _post_image(fb)
            fmt = "png"
            log_lines.append(f"[venice] lustify-v8 fallback headers blurred={g_hdrs.get('x-venice-is-blurred','')} violation={g_hdrs.get('x-venice-is-content-violation','')}")

        images = data.get("images") or []
        if not images:
            raise RuntimeError(f"Venice returned no images: {json.dumps(data)[:300]}")
        out_ext = "webp" if fmt == "webp" else ("jpg" if fmt in ("jpeg", "jpg") else "png")
        for idx, b64_img in enumerate(images):
            out_file = job_dir / "out" / f"venice_{seed}_{idx}.{out_ext}"
            out_file.write_bytes(base64.b64decode(b64_img))
            chmod_private(out_file)
            log_lines.append(f"[venice] wrote {out_file.name} ({out_file.stat().st_size} bytes)")
        (job_dir / "log.txt").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
        chmod_private(job_dir / "log.txt")
        return _collect_outputs(job_dir / "out", job_dir / "preview")

    # Async Venice Video (/video/queue -> /video/retrieve)
    vpayload: dict[str, Any] = {
        "model": model,
        "prompt": str(params.get("prompt") or ""),
        "duration": str(params.get("duration") or "5s"),
        "resolution": str(params.get("resolution") or "720p"),
        "aspect_ratio": str(params.get("aspect_ratio") or "16:9"),
    }
    if params.get("negative"):
        vpayload["negative_prompt"] = str(params["negative"])
    refs = params.get("refs") or []
    if refs and isinstance(refs, list):
        ref0 = str(refs[0])
        if ref0.startswith(("http://", "https://", "data:")):
            vpayload["image_url"] = ref0
        elif Path(ref0).is_file():
            mime, _ = mimetypes.guess_type(ref0)
            b64 = base64.b64encode(Path(ref0).read_bytes()).decode("ascii")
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
        err_body = exc.read().decode("utf-8", errors="replace")[:500]
        log_lines.append(f"[venice] video/queue HTTP {exc.code}: {err_body}")
        (job_dir / "log.txt").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
        chmod_private(job_dir / "log.txt")
        raise RuntimeError(f"Venice video/queue HTTP {exc.code}: {err_body}")

    queue_id = str(qdata.get("queue_id") or "")
    if not queue_id:
        raise RuntimeError(f"Venice video/queue missing queue_id: {json.dumps(qdata)[:300]}")
    log_lines.append(f"[venice] queued queue_id={queue_id}")
    if status_updater:
        status_updater({"provider_queue_id": queue_id})

    timeout = int(backend_cfg.get("timeout_sec", 300))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cancel_ev.is_set():
            raise RuntimeError("Canceled by operator")
        time.sleep(5.0)
        rreq = urllib.request.Request(
            f"{base_url}/video/retrieve",
            data=json.dumps({"queue_id": queue_id, "model": model, "delete_media_on_completion": False}).encode("utf-8"),
            headers={**headers, "Accept": "*/*"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(rreq, timeout=60) as rresp:
                ctype = (rresp.headers.get("Content-Type") or "").lower()
                raw = rresp.read()
                if "video/" in ctype or "octet-stream" in ctype:
                    out_file = job_dir / "out" / f"venice_{seed}.mp4"
                    out_file.write_bytes(raw)
                    chmod_private(out_file)
                    log_lines.append(f"[venice] retrieved {out_file.name} ({len(raw)} bytes)")
                    (job_dir / "log.txt").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
                    chmod_private(job_dir / "log.txt")
                    return _collect_outputs(job_dir / "out", job_dir / "preview")
                j = json.loads(raw.decode("utf-8", errors="replace"))
                log_lines.append(f"[venice] poll status={j.get('status')}")
                if str(j.get("status") or "").lower() in ("failed", "error"):
                    raise RuntimeError(f"Venice video render failed: {j}")
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
            log_lines.append(f"[venice] retrieve HTTP {exc.code}: {err_body}")
            if exc.code >= 500:
                continue
            raise RuntimeError(f"Venice video/retrieve HTTP {exc.code}: {err_body}")

    (job_dir / "log.txt").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
    chmod_private(job_dir / "log.txt")
    raise RuntimeError(f"Venice video timed out after {timeout}s (queue_id={queue_id})")


def _run_diffus(
    job_dir: Path,
    wf_spec: dict[str, Any],
    params: dict[str, Any],
    backend_cfg: dict[str, Any],
    secrets_path: Path = SECRETS_ENV_PATH,
) -> list[dict[str, Any]]:
    api_key = load_secret_key(str(backend_cfg.get("api_key_env") or "DIFFUS_API_KEY"), secrets_path=secrets_path)
    base_url = load_secret_key(str(backend_cfg.get("base_url_env") or "DIFFUS_API_BASE"), secrets_path=secrets_path) or str(backend_cfg.get("base_url") or "")
    if not api_key or not base_url:
        raise RuntimeError("Backend 'diffus' is disabled (DIFFUS_API_KEY / DIFFUS_API_BASE not configured)")
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/generate",
        data=json.dumps({"prompt": params.get("prompt"), "negative_prompt": params.get("negative", ""), "seed": params.get("seed"), "width": params.get("width"), "height": params.get("height")}).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=int(backend_cfg.get("timeout_sec", 180))) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    b64 = (data.get("images") or [data.get("image")])[0]
    if not b64:
        raise RuntimeError("diffus.me returned no image payload")
    out_file = job_dir / "out" / f"diffus_{params.get('seed', 0)}.png"
    out_file.write_bytes(base64.b64decode(b64))
    chmod_private(out_file)
    (job_dir / "log.txt").write_text(f"[diffus] wrote {out_file.name}\n", encoding="utf-8")
    chmod_private(job_dir / "log.txt")
    return _collect_outputs(job_dir / "out", job_dir / "preview")


def _run_fixture(job_dir: Path, params: dict[str, Any]) -> list[dict[str, Any]]:
    seed = int(params.get("seed") or 42)
    out_file = job_dir / "out" / f"fixture_{seed}.png"
    out_file.write_bytes(FIXTURE_PNG_BYTES)
    chmod_private(out_file)
    (job_dir / "log.txt").write_text(f"[fixture] dry-run stub still generated (seed={seed})\n", encoding="utf-8")
    chmod_private(job_dir / "log.txt")
    return _collect_outputs(job_dir / "out", job_dir / "preview")


def _write_status(job_dir: Path, obj: dict[str, Any]) -> None:
    p = job_dir / "status.json"
    p.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    chmod_private(p)


def enqueue_media_job(
    prompt: str,
    kind: str = "image",
    backend: str = "auto",
    workflow_id: str | None = None,
    job_id: str = "ad-hoc",
    gloves: str = "on",
    negative: str = "",
    width: int | None = None,
    height: int | None = None,
    steps: int | None = None,
    seed: int | None = None,
    frames: int | None = None,
    fps: int | None = None,
    aspect_ratio: str | None = None,
    resolution: str | None = None,
    img_format: str | None = None,
    refs: list[str] | None = None,
    sync: bool = False,
    on_complete: Callable[[dict[str, Any]], None] | None = None,
    media_root: Path = DEFAULT_MEDIA_ROOT,
    backends_file: Path = DEFAULT_BACKENDS_FILE,
    workflows_file: Path = DEFAULT_WORKFLOWS_FILE,
    secrets_path: Path = SECRETS_ENV_PATH,
) -> dict[str, Any]:
    prompt_s = str(prompt or "").strip()
    if not prompt_s:
        raise ValueError("prompt is required")
    gloves_norm = "off" if str(gloves or "on").strip().lower() == "off" else "on"
    media_job_id = f"mj-{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    eff_seed = clamp_venice_seed(seed)

    # Reject unknown workflow_id immediately before creating any artifact dir
    registry = load_workflows_registry(workflows_file)
    if workflow_id and workflow_id != "fixture_still" and workflow_id not in registry:
        raise ValueError(f"Rejected unknown workflow_id '{workflow_id}' (not in allowlisted media_workflows.json)")

    job_dir = resolve_artifact_dir(job_id=job_id, media_job_id=media_job_id, gloves=gloves_norm, media_root=media_root)

    try:
        chosen_backend, chosen_wf, route_reason, wf_spec = choose_backend(
            requested_backend=backend,
            kind=kind,
            workflow_id=workflow_id,
            backends_file=backends_file,
            workflows_file=workflows_file,
            secrets_path=secrets_path,
        )
    except ValueError as exc:
        # Record honest failed status (never hallucinate output files)
        failed_obj = {
            "ok": False,
            "media_job_id": media_job_id,
            "job_id": _safe_id(job_id, "ad-hoc"),
            "backend": backend,
            "workflow": workflow_id,
            "kind": kind,
            "gloves": gloves_norm,
            "quarantined": gloves_norm == "off",
            "status": "failed",
            "prompt": prompt_s,
            "params": {"seed": eff_seed},
            "artifact_dir": str(job_dir),
            "outputs": [],
            "error": str(exc),
            "created_at": utc_now(),
            "updated_at": utc_now(),
        }
        (job_dir / "request.json").write_text(json.dumps(failed_obj, indent=2) + "\n", encoding="utf-8")
        chmod_private(job_dir / "request.json")
        (job_dir / "log.txt").write_text(f"[error] {exc}\n", encoding="utf-8")
        chmod_private(job_dir / "log.txt")
        _write_status(job_dir, failed_obj)
        if on_complete:
            try:
                on_complete(failed_obj)
            except Exception:
                pass
        return failed_obj

    defaults = wf_spec.get("defaults") or {}
    params = {
        "prompt": prompt_s,
        "negative": str(negative or ""),
        "kind": kind,
        "width": int(width or defaults.get("width") or 1024),
        "height": int(height or defaults.get("height") or 1024),
        "steps": int(steps or defaults.get("steps") or 25),
        "seed": eff_seed,
        "frames": int(frames or defaults.get("frames") or 0) or None,
        "fps": int(fps or defaults.get("fps") or 0) or None,
        "duration": defaults.get("duration"),
        "resolution": resolution or defaults.get("resolution"),
        "aspect_ratio": aspect_ratio or defaults.get("aspect_ratio"),
        "format": img_format or defaults.get("format") or "png",
        "refs": list(refs or []),
    }

    req_doc = {
        "media_job_id": media_job_id,
        "job_id": _safe_id(job_id, "ad-hoc"),
        "backend": chosen_backend,
        "route_reason": route_reason,
        "workflow": chosen_wf,
        "kind": kind,
        "gloves": gloves_norm,
        "quarantined": gloves_norm == "off",
        "params": params,
        "created_at": utc_now(),
    }
    (job_dir / "request.json").write_text(json.dumps(req_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (job_dir / "prompt.txt").write_text(prompt_s + "\n", encoding="utf-8")
    (job_dir / "seed.txt").write_text(f"{eff_seed}\n", encoding="utf-8")
    for fn in ("request.json", "prompt.txt", "seed.txt"):
        chmod_private(job_dir / fn)

    status_obj: dict[str, Any] = {
        "ok": True,
        "media_job_id": media_job_id,
        "job_id": _safe_id(job_id, "ad-hoc"),
        "backend": chosen_backend,
        "route_reason": route_reason,
        "workflow": chosen_wf,
        "kind": kind,
        "gloves": gloves_norm,
        "quarantined": gloves_norm == "off",
        "status": "queued",
        "prompt": prompt_s,
        "params": params,
        "artifact_dir": str(job_dir),
        "outputs": [],
        "error": None,
        "created_at": req_doc["created_at"],
        "updated_at": utc_now(),
    }
    _write_status(job_dir, status_obj)

    cancel_ev = threading.Event()
    with _CANCEL_LOCK:
        _CANCEL_FLAGS[media_job_id] = cancel_ev

    bcfg = (load_backends_config(backends_file).get("backends") or {}).get(chosen_backend) or {}

    def _worker() -> None:
        status_obj["status"] = "running"
        status_obj["updated_at"] = utc_now()
        _write_status(job_dir, status_obj)

        def _patch_status(extra: dict[str, Any]) -> None:
            status_obj.update(extra)
            status_obj["updated_at"] = utc_now()
            _write_status(job_dir, status_obj)

        try:
            if chosen_backend == "fixture":
                outputs = _run_fixture(job_dir, params)
            elif chosen_backend == "venice":
                outputs = _run_venice(job_dir, wf_spec, params, bcfg, gloves_norm, cancel_ev, secrets_path=secrets_path, status_updater=_patch_status)
            elif chosen_backend == "comfy":
                outputs = _run_comfy(job_dir, wf_spec, params, bcfg, media_job_id, cancel_ev)
            elif chosen_backend == "diffus":
                outputs = _run_diffus(job_dir, wf_spec, params, bcfg, secrets_path=secrets_path)
            else:
                raise RuntimeError(f"Unsupported backend: {chosen_backend}")
            status_obj["outputs"] = outputs
            status_obj["status"] = "done"
            status_obj["ok"] = True
            status_obj["error"] = None
        except Exception as exc:
            status_obj["status"] = "canceled" if cancel_ev.is_set() else "failed"
            status_obj["ok"] = False
            status_obj["error"] = str(exc)[:1000]
        finally:
            status_obj["updated_at"] = utc_now()
            _write_status(job_dir, status_obj)
            with _CANCEL_LOCK:
                _CANCEL_FLAGS.pop(media_job_id, None)
            if on_complete:
                try:
                    on_complete(status_obj)
                except Exception:
                    pass

    if sync:
        _worker()
        return status_obj

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    return status_obj


def _find_media_job_dir(media_job_id: str, media_root: Path = DEFAULT_MEDIA_ROOT) -> Path | None:
    safe_mid = _safe_id(media_job_id, "")
    if not safe_mid:
        return None
    for bucket in ("jobs", "quarantine"):
        root = media_root / bucket
        if not root.is_dir():
            continue
        for jdir in root.iterdir():
            cand = jdir / safe_mid
            if cand.is_dir() and (cand / "status.json").is_file():
                return cand
    return None


def get_media_job(media_job_id: str, media_root: Path = DEFAULT_MEDIA_ROOT) -> dict[str, Any]:
    d = _find_media_job_dir(media_job_id, media_root=media_root)
    if not d:
        return {"ok": False, "error": f"Media job not found: {media_job_id}"}
    return json.loads((d / "status.json").read_text(encoding="utf-8"))


def list_media_jobs(
    job_id: str | None = None,
    gloves: str | None = None,
    limit: int = 30,
    media_root: Path = DEFAULT_MEDIA_ROOT,
) -> list[dict[str, Any]]:
    ensure_media_dirs(media_root)
    buckets = ["jobs", "quarantine"]
    if gloves == "on":
        buckets = ["jobs"]
    elif gloves == "off":
        buckets = ["quarantine"]

    items: list[dict[str, Any]] = []
    safe_jid = _safe_id(job_id, "") if job_id else None
    for bucket in buckets:
        broot = media_root / bucket
        if not broot.is_dir():
            continue
        for jdir in broot.iterdir():
            if not jdir.is_dir():
                continue
            if safe_jid and jdir.name != safe_jid:
                continue
            for mdir in jdir.iterdir():
                sp = mdir / "status.json"
                if sp.is_file():
                    try:
                        items.append(json.loads(sp.read_text(encoding="utf-8")))
                    except Exception:
                        pass
    items.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return items[:limit]


def cancel_media_job(media_job_id: str, media_root: Path = DEFAULT_MEDIA_ROOT) -> dict[str, Any]:
    with _CANCEL_LOCK:
        ev = _CANCEL_FLAGS.get(media_job_id)
    if ev:
        ev.set()
    proc = _ACTIVE_PROCS.get(media_job_id)
    if proc and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            pass
    d = _find_media_job_dir(media_job_id, media_root=media_root)
    if not d:
        return {"ok": False, "error": f"Media job not found: {media_job_id}"}
    st = json.loads((d / "status.json").read_text(encoding="utf-8"))
    if st.get("status") in ("queued", "running"):
        st["status"] = "canceled"
        st["updated_at"] = utc_now()
        _write_status(d, st)
    return {"ok": True, "media_job_id": media_job_id, "status": st.get("status")}


def media_operator_summary(
    backends_file: Path = DEFAULT_BACKENDS_FILE,
    workflows_file: Path = DEFAULT_WORKFLOWS_FILE,
    secrets_path: Path = SECRETS_ENV_PATH,
) -> str:
    """Compact media registry summary injected into Personal Mind on media/mixed jobs (no Comfy node graphs)."""
    bs = get_backends_status(backends_file=backends_file, secrets_path=secrets_path)
    wfs = load_workflows_registry(workflows_file)
    b_lines = [
        f"- {k}: {v['status']} ({v['reason']})"
        for k, v in bs["backends"].items()
    ]
    wf_lines = [
        f"- {wid}: backend={s['backend']} kind={s['kind']} ({s.get('description', '')})"
        for wid, s in wfs.items()
        if wid != "fixture_still"
    ]
    return (
        "## Universal Draw Bridge (Works on Any LLM Motor)\n"
        "You can draw pictures or videos directly inside any conversation. Whenever Matthew asks to draw/render a scene, "
        "or a moment in conversation calls for a picture together, append a `### DRAW` JSON block at the very end of your reply "
        "(it is stripped from text and rendered inline automatically). NEVER claim an image rendered unless you emit `### DRAW`.\n"
        "Backends: " + ", ".join(f"{k}={v['status']}" for k, v in bs["backends"].items()) + "\n"
        "Key workflows: venice_qwen_edit (NSFW uncensored portrait-ref, default), venice_qwen3_edit (uncensored portrait-ref), "
        "venice_seedream_edit (uncensored portrait-ref), venice_lustify (NSFW uncensored text-to-image), venice_txt2vid (Wan 3.0 uncensored video), venice_i2v (Wan 3.0 uncensored video from ref).\n"
        "Format:\n"
        "### DRAW\n"
        '{"prompt": "detailed visual scene description", "kind": "image", "use_self_ref": true, "workflow": "venice_qwen_edit"}'
    )
