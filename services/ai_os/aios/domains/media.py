"""Media Shop generation router (Venice, comfy-cli, diffus.me) and direct Venice NSFW shortcut."""
from __future__ import annotations

from typing import Any

import aios_grok_archive
import aios_grok_media

from aios.errors import ValidationError
from aios.mcp.registry import tool

_VENICE_MODEL_TO_WF = {
    "grok-imagine-image-2-0": "venice_grok_imagine",
    "grok-imagine-image": "venice_grok_imagine",
    "lustify-v8": "venice_lustify",
    "lustify-sdxl": "venice_lustify_sdxl",
    "venice-sd35": "venice_sd35",
    "flux-2-pro": "venice_flux2",
    "seedream-v5-5": "venice_seedream",
    "qwen-edit-uncensored": "venice_qwen_edit",
    "qwen-image-3-pro-edit": "venice_qwen3_edit",
    "seedream-v5-5-edit": "venice_seedream_edit",
}
_VENICE_EDIT_MODELS = frozenset({"qwen-edit-uncensored", "qwen-image-3-pro-edit", "seedream-v5-5-edit"})


def _resolve_refs(refs: list[str] | None, use_self_ref: bool) -> list[str]:
    out = list(refs) if isinstance(refs, list) else []
    if use_self_ref:
        av = aios_grok_archive.get_avatar_info()
        if av.get("has_avatar") and av.get("path") and av["path"] not in out:
            out.insert(0, av["path"])
    return out


def _generate_media(
    *,
    prompt: str,
    kind: str = "image",
    backend: str = "auto",
    workflow_id: str | None = None,
    job_id: str = "ad-hoc",
    uncensored: bool = False,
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
    use_self_ref: bool = False,
    sync: bool = False,
    record_scratchpad: bool = False,
) -> dict[str, Any]:
    resolved_refs = _resolve_refs(refs, use_self_ref)
    req_wf = workflow_id or None
    if not req_wf and resolved_refs:
        req_wf = "venice_i2v" if kind == "video" else "venice_qwen_edit"
    kwargs: dict[str, Any] = {
        "prompt": prompt,
        "kind": kind,
        "backend": backend,
        "workflow_id": req_wf,
        "job_id": job_id,
        "gloves": "on",
        "seed": seed,
        "refs": resolved_refs,
        "sync": sync,
    }
    if uncensored:
        kwargs["aspect_ratio"] = aspect_ratio or "1:1"
        kwargs["resolution"] = resolution or "1K"
        kwargs["img_format"] = img_format or "webp"
    else:
        kwargs["negative"] = negative
        kwargs["width"] = width
        kwargs["height"] = height
        kwargs["steps"] = steps
        kwargs["frames"] = frames
        kwargs["fps"] = fps
        if record_scratchpad and job_id != "ad-hoc":
            kwargs["on_complete"] = lambda mj: aios_grok_archive.append_media_scratchpad(job_id, mj)
    return aios_grok_media.enqueue_media_job(**kwargs)


@tool(
    name="aios_grok_media",
    description=(
        "Personal Mind Media Shop router (Venice image/video + allowlisted comfy-cli + diffus.me). "
        "Returns artifact paths & thumbs, never giant base64."
    ),
    schema={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["generate", "status", "list", "cancel", "backends"], "default": "list"},
            "media_job_id": {"type": "string"},
            "job_id": {"type": "string"},
            "prompt": {"type": "string"},
            "negative": {"type": "string"},
            "kind": {"type": "string", "enum": ["image", "video"], "default": "image"},
            "backend": {"type": "string", "default": "auto"},
            "workflow": {"type": "string"},
            "gloves": {"type": "string", "enum": ["on", "off"], "default": "on"},
            "width": {"type": "integer"},
            "height": {"type": "integer"},
            "steps": {"type": "integer"},
            "seed": {"type": "integer"},
            "frames": {"type": "integer"},
            "fps": {"type": "integer"},
            "refs": {"type": "array", "items": {"type": "string"}},
            "use_self_ref": {
                "type": "boolean",
                "default": False,
                "description": "Auto-attach persona self-portrait as reference image",
            },
            "sync": {"type": "boolean", "default": False},
        },
        "additionalProperties": False,
    },
    cost="paid",
    timeout=180.0,
)
def aios_grok_media_tool(
    action: str = "list",
    media_job_id: str = "",
    job_id: str | None = None,
    prompt: str = "",
    negative: str = "",
    kind: str = "image",
    backend: str = "auto",
    workflow: str | None = None,
    gloves: str | None = None,
    width: int | None = None,
    height: int | None = None,
    steps: int | None = None,
    seed: int | None = None,
    frames: int | None = None,
    fps: int | None = None,
    refs: list[str] | None = None,
    use_self_ref: bool = False,
    sync: bool = False,
) -> dict[str, Any]:
    act = (action or "list").strip().lower()
    if act == "backends":
        return {
            **aios_grok_media.get_backends_status(),
            "workflows": list(aios_grok_media.load_workflows_registry().keys()),
        }
    if act == "list":
        jid = job_id.strip() if job_id else None
        gl = gloves.strip() if gloves else None
        return {"ok": True, "jobs": aios_grok_media.list_media_jobs(job_id=jid, gloves=gl)}
    if act == "status":
        mid = (media_job_id or "").strip()
        if not mid:
            raise ValidationError("media_job_id is required")
        return aios_grok_media.get_media_job(mid)
    if act == "cancel":
        mid = (media_job_id or "").strip()
        if not mid:
            raise ValidationError("media_job_id is required")
        return aios_grok_media.cancel_media_job(mid)
    if act == "generate":
        jid = (job_id or "ad-hoc").strip() or "ad-hoc"
        return _generate_media(
            prompt=prompt or "",
            kind=kind or "image",
            backend=backend or "auto",
            workflow_id=workflow or None,
            job_id=jid,
            uncensored=False,
            negative=negative or "",
            width=width,
            height=height,
            steps=steps,
            seed=seed,
            frames=frames,
            fps=fps,
            refs=refs,
            use_self_ref=use_self_ref,
            sync=sync,
            record_scratchpad=True,
        )
    raise ValidationError(f"Unsupported media action: {act}")


@tool(
    name="venice_image_generate",
    description=(
        "Direct Venice NSFW image generation tool (safe_mode=false always; supports grok-imagine-image-2-0, "
        "lustify-v8, qwen-edit-uncensored with automatic uncensored fallback and optional self-portrait reference)."
    ),
    schema={
        "type": "object",
        "properties": {
            "prompt": {"type": "string"},
            "model": {"type": "string", "default": "grok-imagine-image-2-0"},
            "aspect_ratio": {"type": "string", "default": "1:1"},
            "resolution": {"type": "string", "default": "1K"},
            "format": {"type": "string", "enum": ["webp", "png", "jpeg"], "default": "webp"},
            "seed": {"type": "integer"},
            "use_self_ref": {"type": "boolean", "default": False},
            "refs": {"type": "array", "items": {"type": "string"}},
            "job_id": {"type": "string", "default": "grok-venice-rolling"},
            "sync": {"type": "boolean", "default": True},
        },
        "required": ["prompt"],
        "additionalProperties": False,
    },
    cost="paid",
    timeout=180.0,
)
def venice_image_generate(
    prompt: str,
    model: str = "grok-imagine-image-2-0",
    aspect_ratio: str = "1:1",
    resolution: str = "1K",
    format: str = "webp",
    seed: int | None = None,
    use_self_ref: bool = False,
    refs: list[str] | None = None,
    job_id: str = "grok-venice-rolling",
    sync: bool = True,
) -> dict[str, Any]:
    clean_prompt = prompt.strip()
    if not clean_prompt:
        raise ValidationError("prompt is required")
    clean_model = (model or "grok-imagine-image-2-0").strip()
    resolved_refs = _resolve_refs(refs, use_self_ref)
    if resolved_refs and clean_model not in _VENICE_EDIT_MODELS:
        wf = "venice_qwen_edit"
    else:
        wf = _VENICE_MODEL_TO_WF.get(clean_model, "venice_lustify")
    jid = (job_id or "grok-venice-rolling").strip() or "grok-venice-rolling"
    return _generate_media(
        prompt=clean_prompt,
        kind="image",
        backend="venice",
        workflow_id=wf,
        job_id=jid,
        uncensored=True,
        aspect_ratio=aspect_ratio or "1:1",
        resolution=resolution or "1K",
        img_format=format or "webp",
        seed=seed,
        refs=resolved_refs,
        use_self_ref=False,
        sync=sync,
    )
