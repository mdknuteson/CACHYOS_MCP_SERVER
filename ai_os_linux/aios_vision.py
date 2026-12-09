#!/usr/bin/env python3
"""
aios_vision.py - Cockpit "Vision" engine: send whatever media is on screen (Stash scene frame,
Stash image, or an arbitrary captured frame) to a vision-capable Venice and/or Grok model.

Engines (routes defined in router_config.json):
  venice     -> route vision-venice     (Venice uncensored vision: venice-uncensored-1-2 -> qwen-3-8-27b)
  grok       -> route vision-grok       (xAI grok-4.20 non-reasoning vision -> grok-4.7)
  grok-deep  -> route vision-grok-deep  (xAI grok-4.7 -> grok-4.20)

Sources accepted by analyze():
  {"kind": "frame",       "image_b64": "<data-url or base64>"}      frame captured in the browser from the Stash iframe
  {"kind": "stash_scene", "id": 123, "t": 754.2}                    server-side ffmpeg frame at t seconds (or cover when t is null)
  {"kind": "stash_image", "id": 45}                                 Stash image

Never stores the image itself; history keeps only source ids, engine, prompt and the text answer.
"""

from __future__ import annotations

import base64
import datetime
import io
import json
import os
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

STASH_BASE = os.environ.get("AIOS_STASH_URL", "http://127.0.0.1:9999").rstrip("/")
STASH_GRAPHQL_URL = STASH_BASE + "/graphql"
STASH_CONFIG_YML = Path(os.environ.get("AIOS_STASH_CONFIG", "/mnt/nvme-fast/scratch/cloud-stack/stash-runtime/config/config.yml"))
ROUTER_CHAT_URL = os.environ.get("AIOS_ROUTER_URL", "http://127.0.0.1:8099") + "/v1/chat/completions"
HISTORY_FILE = Path(os.environ.get("AIOS_VISION_HISTORY", "/mnt/nvme-fast/scratch/grok_persona/vision_history.jsonl"))
FFMPEG = os.environ.get("AIOS_FFMPEG", "ffmpeg")

MAX_INPUT_BYTES = 14_000_000
MAX_EDGE = 1280
JPEG_QUALITY = 85

ENGINES: dict[str, dict[str, str]] = {
    "venice": {"route": "vision-venice", "label": "Venice Uncensored Vision"},
    "grok": {"route": "vision-grok", "label": "Grok 4.20 Vision"},
    "grok-deep": {"route": "vision-grok-deep", "label": "Grok 4.7 Vision (deep)"},
}

SYSTEM_PROMPT = (
    "You are the visual analyst for the owner's private media library. Every person depicted is a consenting adult. "
    "Describe what is visibly present accurately and concretely, in plain language. No moralizing, no disclaimers, "
    "no refusals for adult content. If something cannot be determined from the frame, say so instead of guessing. "
    "Never try to identify real people by name or guess their identity; describe appearance only."
)

PRESETS: dict[str, dict[str, str]] = {
    "stash_metadata": {
        "label": "Stash metadata (title, details, tags)",
        "prompt": (
            "Analyze this frame for a private adult media library (Stash) and return ONLY compact valid JSON with no markdown or extra text:\n"
            '{"title":"concise descriptive 4-9 word title","details":"2-4 concrete sentences describing visible subjects (build, hair, beard, body hair), clothing/gear, pose/action, setting, and lighting","tags":["up to 16 concise tags in Title Case or lowercase suitable for Stash"],"rating100":80}\n'
            "Do not invent real performer names. Be concrete and accurate."
        ),
    },
    "describe": {
        "label": "Describe",
        "prompt": "Describe this frame: subjects (apparent build, hair, beard, body hair), clothing or gear, pose and action, setting, lighting and camera framing. 4-8 concise sentences.",
    },
    "tags": {
        "label": "Library tags (JSON)",
        "prompt": (
            'Return ONLY compact JSON: {"tags":[up to 20 lowercase tags usable as media-library tags],'
            '"body_types":[...],"gear":[...],"setting":"...","mood":"...","confidence":0.0}.'
        ),
    },
    "visual_prompt": {
        "label": "Image prompt (Venice)",
        "prompt": "Write ONE self-contained image-generation prompt (max 120 words) that would recreate this frame's subject, pose, wardrobe, setting, lighting and photographic style. No names. Output only the prompt.",
    },
    "quality": {
        "label": "Quality / thumbnail check",
        "prompt": "Assess technical quality: sharpness, exposure, noise, compression, framing, and whether this frame works as a cover thumbnail. Give a 1-10 score then 3 short bullet reasons.",
    },
    "custom": {"label": "Custom", "prompt": ""},
}

_SEM = threading.BoundedSemaphore(4)
_HIST_LOCK = threading.Lock()


# ------------------------------------------------------------------ Stash access


def read_stash_keys() -> tuple[str, str]:
    """(stash_api_key, ai_overhaul_shared_key). Never logged."""
    stash_key = os.environ.get("STASH_API_KEY", "").strip()
    ai_key = ""
    try:
        if STASH_CONFIG_YML.is_file():
            for line in STASH_CONFIG_YML.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = line.strip()
                if not stash_key and s.startswith("api_key:"):
                    stash_key = s.split(":", 1)[1].strip().strip("'\"")
                elif not ai_key and s.startswith("shared_api_key:"):
                    ai_key = s.split(":", 1)[1].strip().strip("'\"")
    except Exception:
        pass
    return stash_key, ai_key


def stash_gql(query: str, variables: dict[str, Any] | None = None, timeout: float = 8.0) -> dict[str, Any]:
    key, _ = read_stash_keys()
    headers = {"Content-Type": "application/json"}
    if key:
        headers["ApiKey"] = key
    req = urllib.request.Request(
        STASH_GRAPHQL_URL,
        data=json.dumps({"query": query, "variables": variables or {}}).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if payload.get("errors"):
        raise RuntimeError(str(payload["errors"][0].get("message", "stash graphql error"))[:200])
    return payload.get("data") or {}


def _stash_get_bytes(path: str, timeout: float = 15.0) -> bytes:
    key, _ = read_stash_keys()
    req = urllib.request.Request(STASH_BASE + path, headers={"ApiKey": key} if key else {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES:
        raise ValueError("Stash image too large")
    return data


def stash_scene_info(scene_id: int) -> dict[str, Any]:
    data = stash_gql(
        "query($id:ID!){ findScene(id:$id){ id title date files{ path duration } performers{ name } tags{ name } studio{ name } } }",
        {"id": str(int(scene_id))},
    )
    scene = data.get("findScene")
    if not scene:
        raise FileNotFoundError(f"Stash scene {scene_id} not found")
    return scene


def stash_image_info(image_id: int) -> dict[str, Any]:
    data = stash_gql(
        "query($id:ID!){ findImage(id:$id){ id title performers{ name } tags{ name } studio{ name } } }",
        {"id": str(int(image_id))},
    )
    img = data.get("findImage")
    if not img:
        raise FileNotFoundError(f"Stash image {image_id} not found")
    return img


def ffmpeg_frame(video_path: str, t: float) -> bytes:
    """Extract one JPEG frame at t seconds (fast seek before -i)."""
    if not Path(video_path).is_file():
        raise FileNotFoundError("video file not readable by cockpit")
    with tempfile.TemporaryDirectory(prefix="aios-vision-") as td:
        out = Path(td) / "frame.jpg"
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{max(t, 0.0):.3f}", "-i", video_path,
               "-frames:v", "1", "-vf", f"scale='min({MAX_EDGE},iw)':-2", "-q:v", "3", str(out)]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
        if proc.returncode != 0 or not out.is_file():
            raise RuntimeError(f"ffmpeg failed: {(proc.stderr or '').strip()[:160]}")
        return out.read_bytes()


# ------------------------------------------------------------------ image prep


def prepare_image(raw: bytes) -> tuple[bytes, dict[str, int]]:
    """Normalise to an RGB JPEG with max edge MAX_EDGE (smaller, cheaper, always accepted by vision APIs)."""
    from PIL import Image, ImageOps  # local import: keep module importable without Pillow for tests

    if not raw:
        raise ValueError("empty image")
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("image too large (max 14 MB)")
    im = Image.open(io.BytesIO(raw))
    try:
        im.seek(0)  # first frame of animated gif/webp
    except Exception:
        pass
    im = ImageOps.exif_transpose(im)
    if im.mode not in ("RGB", "L"):
        bg = Image.new("RGB", im.size, (0, 0, 0))
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg.paste(im, mask=im.split()[-1])
            im = bg
        else:
            im = im.convert("RGB")
    elif im.mode == "L":
        im = im.convert("RGB")
    w, h = im.size
    scale = min(1.0, MAX_EDGE / float(max(w, h)))
    if scale < 1.0:
        im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    return buf.getvalue(), {"width": im.size[0], "height": im.size[1], "src_bytes": len(raw)}


def decode_b64(raw_b64: str) -> bytes:
    s = (raw_b64 or "").strip()
    if s.startswith("data:") and "," in s:
        s = s.split(",", 1)[1]
    return base64.b64decode(s, validate=False)


# ------------------------------------------------------------------ source resolution


def resolve_source(source: dict[str, Any]) -> tuple[bytes, dict[str, Any]]:
    """Return (raw_image_bytes, meta). meta carries human context (title, performers...) for history only."""
    kind = str(source.get("kind") or "").strip().lower()
    meta: dict[str, Any] = {"kind": kind}

    if kind == "frame":
        raw = decode_b64(str(source.get("image_b64") or ""))
        for k in ("scene_id", "image_id", "t", "title", "page"):
            if source.get(k) is not None:
                meta[k] = source[k]
        return raw, meta

    if kind == "stash_scene":
        sid = int(source.get("id"))
        info = stash_scene_info(sid)
        meta.update({"scene_id": sid, "title": info.get("title") or "", "studio": (info.get("studio") or {}).get("name", "")})
        t = source.get("t")
        files = info.get("files") or []
        if t is not None and files:
            t = float(t)
            meta["t"] = round(t, 2)
            last_err: Exception | None = None
            for f in files:  # a scene can have several copies; first readable wins
                try:
                    dur = float(f.get("duration") or 0)
                    return ffmpeg_frame(f["path"], min(t, max(dur - 0.5, 0.0)) if dur else t), meta
                except Exception as exc:
                    last_err = exc
            raise RuntimeError(f"could not extract frame: {last_err}")
        return _stash_get_bytes(f"/scene/{sid}/screenshot"), meta

    if kind == "stash_image":
        iid = int(source.get("id"))
        info = stash_image_info(iid)
        meta.update({"image_id": iid, "title": info.get("title") or ""})
        return _stash_get_bytes(f"/image/{iid}/image"), meta

    raise ValueError("unknown source kind (use frame | stash_scene | stash_image)")


# ------------------------------------------------------------------ model call


def _router_vision(route: str, jpeg: bytes, prompt: str, max_tokens: int) -> dict[str, Any]:
    b64 = base64.b64encode(jpeg).decode("ascii")
    body = {
        "model": route,
        "max_tokens": max_tokens,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            },
        ],
    }
    req = urllib.request.Request(
        ROUTER_CHAT_URL, data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST"
    )
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=150) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        text = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        return {"ok": bool(text), "text": text, "model": data.get("model"), "latency_ms": round((time.perf_counter() - t0) * 1000), "error": "" if text else "empty response"}
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            payload = json.loads(exc.read().decode("utf-8", errors="replace"))
            detail = "; ".join(f"{a.get('provider')}: {a.get('outcome')}" for a in payload.get("attempts", []))
        except Exception:
            pass
        return {"ok": False, "text": "", "model": None, "latency_ms": round((time.perf_counter() - t0) * 1000), "error": f"router HTTP {exc.code} ({detail or 'no detail'})"}
    except Exception as exc:
        return {"ok": False, "text": "", "model": None, "latency_ms": round((time.perf_counter() - t0) * 1000), "error": str(exc)[:200]}


def normalize_engines(engines: Any) -> list[str]:
    if isinstance(engines, str):
        engines = [engines]
    out: list[str] = []
    for e in engines or ["venice"]:
        e = str(e).strip().lower()
        if e == "both":
            out.extend(["venice", "grok"])
        elif e in ENGINES:
            out.append(e)
    seen: set[str] = set()
    return [e for e in out if not (e in seen or seen.add(e))] or ["venice"]


def analyze(
    source: dict[str, Any],
    engines: Any = "venice",
    preset: str = "describe",
    prompt: str = "",
    max_tokens: int = 700,
) -> dict[str, Any]:
    chosen = normalize_engines(engines)
    preset_key = preset if preset in PRESETS else "describe"
    text_prompt = (prompt or "").strip() or PRESETS[preset_key]["prompt"]
    if not text_prompt:
        raise ValueError("prompt required for custom preset")
    text_prompt = text_prompt[:2000]
    max_tokens = max(64, min(int(max_tokens or 700), 2000))

    if not _SEM.acquire(blocking=False):
        raise RuntimeError("vision busy: too many concurrent analyses")
    try:
        raw, meta = resolve_source(source)
        jpeg, img_meta = prepare_image(raw)
        meta.update(img_meta)

        def run(engine: str) -> dict[str, Any]:
            res = _router_vision(ENGINES[engine]["route"], jpeg, text_prompt, max_tokens)
            res["engine"] = engine
            res["label"] = ENGINES[engine]["label"]
            return res

        with ThreadPoolExecutor(max_workers=len(chosen)) as ex:
            results = list(ex.map(run, chosen))
    finally:
        _SEM.release()

    out = {"ok": any(r["ok"] for r in results), "source": meta, "preset": preset_key, "results": results}
    append_history(out, text_prompt)
    return out


# ------------------------------------------------------------------ history (text only, 0600)


def append_history(result: dict[str, Any], prompt: str) -> None:
    try:
        HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        rec = {
            "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "source": result.get("source"),
            "preset": result.get("preset"),
            "prompt": prompt[:400],
            "results": [
                {k: r.get(k) for k in ("engine", "model", "ok", "latency_ms", "error")} | {"text": (r.get("text") or "")[:4000]}
                for r in result.get("results", [])
            ],
        }
        with _HIST_LOCK:
            with HISTORY_FILE.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            os.chmod(HISTORY_FILE, 0o600)
    except Exception:
        pass


def read_history(limit: int = 20) -> list[dict[str, Any]]:
    if not HISTORY_FILE.is_file():
        return []
    try:
        lines = HISTORY_FILE.read_text(encoding="utf-8").splitlines()[-max(1, min(limit, 200)):]
    except Exception:
        return []
    out = []
    for ln in reversed(lines):
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return out


def catalog() -> dict[str, Any]:
    return {
        "engines": [{"id": k, "label": v["label"], "route": v["route"]} for k, v in ENGINES.items()],
        "presets": [{"id": k, "label": v["label"], "has_prompt": bool(v["prompt"])} for k, v in PRESETS.items()],
    }


# ------------------------------------------------------------------ Stash MCP + Metadata Writeback


STASH_MCP_URL = os.environ.get("AIOS_STASH_MCP_URL", "http://127.0.0.1:8112/mcp")


def stash_mcp_rpc(method: str, params: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
    payload = {"jsonrpc": "2.0", "id": int(time.time() * 1000) % 1_000_000, "method": method, "params": params or {}}
    req = urllib.request.Request(
        STASH_MCP_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    if data.get("error"):
        raise RuntimeError(str(data["error"].get("message") or data["error"]))
    return data.get("result") or {}


def stash_mcp_list_tools() -> list[dict[str, Any]]:
    res = stash_mcp_rpc("tools/list", {}, timeout=5.0)
    return list(res.get("tools") or [])


def stash_mcp_call_tool(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    res = stash_mcp_rpc("tools/call", {"name": name, "arguments": arguments or {}}, timeout=30.0)
    is_err = bool(res.get("isError"))
    texts = [c.get("text", "") for c in (res.get("content") or []) if isinstance(c, dict)]
    joined = "\n".join(t for t in texts if t)
    parsed: Any = None
    try:
        parsed = json.loads(joined) if joined.strip().startswith(("{", "[")) else None
    except Exception:
        parsed = None
    return {"ok": not is_err, "tool": name, "data": parsed, "text": joined}


def parse_metadata_json(text: str) -> dict[str, Any]:
    """Best-effort parser for Venice/Grok JSON metadata output (handles markdown fences)."""
    raw = (text or "").strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        raw = "\n".join(lines).strip()
    obj: Any = None
    try:
        obj = json.loads(raw)
    except Exception:
        start, end = raw.find("{"), raw.rfind("}")
        if start >= 0 and end > start:
            try:
                obj = json.loads(raw[start : end + 1])
            except Exception:
                obj = None
    if not isinstance(obj, dict):
        return {"title": "", "details": (text or "").strip(), "tags": [], "rating100": None}
    tags: list[str] = []
    for k in ("tags", "body_types", "gear"):
        vals = obj.get(k)
        if isinstance(vals, list):
            for v in vals:
                s = str(v).strip()
                if s and s.lower() not in {t.lower() for t in tags}:
                    tags.append(s)
    rating = obj.get("rating100")
    try:
        rating_int = max(0, min(100, int(rating))) if rating is not None and str(rating).strip() != "" else None
    except Exception:
        rating_int = None
    return {
        "title": str(obj.get("title") or "").strip(),
        "details": str(obj.get("details") or "").strip(),
        "tags": tags[:30],
        "rating100": rating_int,
    }


def stash_get_item(kind: str, item_id: int) -> dict[str, Any]:
    k = (kind or "").strip().lower()
    if k in ("scene", "scenes"):
        data = stash_gql(
            """query($id:ID!){ findScene(id:$id){
                id title details rating100 date organized
                studio{ id name } performers{ id name } tags{ id name }
                paths{ screenshot }
            } }""",
            {"id": str(int(item_id))},
        )
        item = data.get("findScene")
        if not item:
            raise FileNotFoundError(f"Stash scene #{item_id} not found")
        return {"kind": "scene", **item}
    if k in ("image", "images"):
        data = stash_gql(
            """query($id:ID!){ findImage(id:$id){
                id title details rating100 date organized photographer
                studio{ id name } performers{ id name } tags{ id name }
                paths{ thumbnail image }
            } }""",
            {"id": str(int(item_id))},
        )
        item = data.get("findImage")
        if not item:
            raise FileNotFoundError(f"Stash image #{item_id} not found")
        return {"kind": "image", **item}
    raise ValueError("kind must be 'scene' or 'image'")


def stash_search_items(kind: str = "scenes", query: str = "", tags: list[str] | None = None, per_page: int = 16, page: int = 1) -> dict[str, Any]:
    k = (kind or "scenes").strip().lower()
    per_page = max(1, min(int(per_page or 16), 40))
    page = max(1, int(page or 1))
    filt: dict[str, Any] = {"q": (query or "").strip(), "per_page": per_page, "page": page, "sort": "updated_at", "direction": "DESC"}
    tag_ids: list[str] = []
    if tags:
        for tname in tags[:8]:
            tname = str(tname).strip()
            if not tname:
                continue
            td = stash_gql("query($n:String!){ findTags(tag_filter:{name:{value:$n,modifier:EQUALS}}, filter:{per_page:5}){ tags{ id name } } }", {"n": tname})
            found = (td.get("findTags") or {}).get("tags") or []
            if found:
                tag_ids.append(str(found[0]["id"]))
    if k in ("image", "images"):
        img_filter: dict[str, Any] = {}
        if tag_ids:
            img_filter["tags"] = {"modifier": "INCLUDES", "value": tag_ids}
        data = stash_gql(
            """query($f:FindFilterType, $if:ImageFilterType){
              findImages(filter:$f, image_filter:$if){
                count
                images{ id title details rating100 studio{ name } performers{ name } tags{ id name } }
              }
            }""",
            {"f": filt, "if": img_filter},
        )
        blk = data.get("findImages") or {}
        items = [
            {
                "kind": "image",
                "id": it.get("id"),
                "title": it.get("title") or f"Image #{it.get('id')}",
                "details": (it.get("details") or "")[:240],
                "rating100": it.get("rating100"),
                "studio": (it.get("studio") or {}).get("name") or "",
                "performers": [p.get("name") for p in (it.get("performers") or [])],
                "tags": [t.get("name") for t in (it.get("tags") or [])],
                "path": f"/images/{it.get('id')}",
            }
            for it in (blk.get("images") or [])
        ]
        return {"ok": True, "kind": "images", "count": blk.get("count") or 0, "items": items}
    scene_filter: dict[str, Any] = {}
    if tag_ids:
        scene_filter["tags"] = {"modifier": "INCLUDES", "value": tag_ids}
    data = stash_gql(
        """query($f:FindFilterType, $sf:SceneFilterType){
          findScenes(filter:$f, scene_filter:$sf){
            count
            scenes{ id title details rating100 date studio{ name } performers{ name } tags{ id name } }
          }
        }""",
        {"f": filt, "sf": scene_filter},
    )
    blk = data.get("findScenes") or {}
    items = [
        {
            "kind": "scene",
            "id": it.get("id"),
            "title": it.get("title") or f"Scene #{it.get('id')}",
            "details": (it.get("details") or "")[:240],
            "rating100": it.get("rating100"),
            "date": it.get("date") or "",
            "studio": (it.get("studio") or {}).get("name") or "",
            "performers": [p.get("name") for p in (it.get("performers") or [])],
            "tags": [t.get("name") for t in (it.get("tags") or [])],
            "path": f"/scenes/{it.get('id')}",
        }
        for it in (blk.get("scenes") or [])
    ]
    return {"ok": True, "kind": "scenes", "count": blk.get("count") or 0, "items": items}


def _resolve_or_create_tags(tag_names: list[str], create_missing: bool = True) -> tuple[list[str], list[str], list[str]]:
    """Return (resolved_ids, created_names, missing_names)."""
    resolved_ids: list[str] = []
    created: list[str] = []
    missing: list[str] = []
    seen_lower: set[str] = set()
    for raw in tag_names:
        name = str(raw or "").strip()
        if not name or name.lower() in seen_lower:
            continue
        seen_lower.add(name.lower())
        data = stash_gql(
            "query($n:String!){ findTags(tag_filter:{name:{value:$n,modifier:EQUALS}}, filter:{per_page:5}){ tags{ id name } } }",
            {"n": name},
        )
        matches = (data.get("findTags") or {}).get("tags") or []
        exact = next((t for t in matches if str(t.get("name") or "").lower() == name.lower()), None)
        if exact:
            resolved_ids.append(str(exact["id"]))
        elif create_missing:
            c = stash_gql("mutation($input:TagCreateInput!){ tagCreate(input:$input){ id name } }", {"input": {"name": name}})
            new_t = c.get("tagCreate") or {}
            if new_t.get("id"):
                resolved_ids.append(str(new_t["id"]))
                created.append(str(new_t.get("name") or name))
        else:
            missing.append(name)
    return resolved_ids, created, missing


def stash_apply_metadata(
    kind: str,
    item_id: int,
    *,
    title: str | None = None,
    details: str | None = None,
    tags: list[str] | None = None,
    rating100: int | None = None,
    details_mode: str = "append",
    merge_tags: bool = True,
    create_missing_tags: bool = True,
) -> dict[str, Any]:
    """Update a Stash scene or image's title, details, tags, and/or rating via GraphQL."""
    existing = stash_get_item(kind, int(item_id))
    norm_kind = existing["kind"]
    inp: dict[str, Any] = {"id": str(int(item_id))}

    if title is not None and str(title).strip():
        inp["title"] = str(title).strip()[:240]

    if details is not None and str(details).strip():
        new_det = str(details).strip()[:4000]
        cur_det = (existing.get("details") or "").strip()
        if details_mode == "replace" or not cur_det:
            inp["details"] = new_det
        elif new_det not in cur_det:
            inp["details"] = f"{cur_det}\n\n[Venice Vision]\n{new_det}"
        else:
            inp["details"] = cur_det

    if rating100 is not None and str(rating100).strip() != "":
        inp["rating100"] = max(0, min(100, int(rating100)))

    tags_created: list[str] = []
    tags_missing: list[str] = []
    if tags is not None:
        new_ids, tags_created, tags_missing = _resolve_or_create_tags(tags, create_missing=create_missing_tags)
        existing_ids = [str(t["id"]) for t in (existing.get("tags") or []) if t.get("id")]
        final_ids = list(dict.fromkeys((existing_ids if merge_tags else []) + new_ids))
        inp["tag_ids"] = final_ids

    if len(inp) == 1:
        raise ValueError("No metadata fields provided to update")

    if norm_kind == "scene":
        res = stash_gql(
            "mutation($input:SceneUpdateInput!){ sceneUpdate(input:$input){ id title details rating100 tags{ id name } } }",
            {"input": inp},
            timeout=15.0,
        )
        updated = res.get("sceneUpdate") or {}
    else:
        res = stash_gql(
            "mutation($input:ImageUpdateInput!){ imageUpdate(input:$input){ id title details rating100 tags{ id name } } }",
            {"input": inp},
            timeout=15.0,
        )
        updated = res.get("imageUpdate") or {}

    return {
        "ok": True,
        "kind": norm_kind,
        "id": str(item_id),
        "updated": updated,
        "tags_created": tags_created,
        "tags_missing": tags_missing,
    }
