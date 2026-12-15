#!/mnt/nvme-fast/venvs/compute/bin/python
"""
aios_grok_archive.py - Model-Agnostic Personal Mind & Grok Archive Engine for AI_OS

Decouples your personal chatbot's portable Mind Layer (history, distilled persona,
long-term memories, and verbatim few-shot voice anchors) from any specific LLM vendor,
allowing ANY model behind aios-router (auto, local, venice, grok, grok-fast, deep,
gemini, openrouter, openai, anthropic) to run the exact same persona and memory.

Private Storage (0700 / 0600, strictly outside Git and aios_memory.db):
  - /mnt/nvme-fast/scratch/grok_personal.db          (SQLite + FTS5 archive & live turns)
  - /mnt/nvme-fast/scratch/grok_personal_rag.duckdb  (Private 768-d Ollama embeddings)
  - /mnt/nvme-fast/scratch/grok_persona/
      persona.md             (Model-agnostic Persona Charter)
      memories.md            (Distilled Long-Term Memory Ledger)
      style_exemplars.json   (Verbatim few-shot voice anchor pairs)
      config.json            (Default route & recall settings)

Security Policy:
  - Explicitly refuses/ignores prod-mc-auth-mgmt-api.json and prod-mc-billing.json.
  - Never stores API keys, passwords, session tokens, or billing data.

Usage:
  aios_grok_archive.py import [/mnt/nvme-fast/grok/]
  aios_grok_archive.py stats
  aios_grok_archive.py embed [--batch 32] [--limit 0]
  aios_grok_archive.py search "<query>" [--top 8] [--project <name>]
  aios_grok_archive.py threads [--limit 25] [--project <name>] [--query <filter>]
  aios_grok_archive.py thread <conv_id> [--limit 50] [--offset 0]
  aios_grok_archive.py distill [--route auto] [--force]
  aios_grok_archive.py chat "<message>" [--conv-id <id>] [--route auto] [--top-k 6]
  aios_grok_archive.py serve [--host 127.0.0.1] [--port 8115]
"""

from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import http.server
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Any

import aios_grok_media  # noqa: E402

try:
    import duckdb  # type: ignore
    import numpy as np  # type: ignore

    HAS_VEC = True
except Exception:
    duckdb = None
    np = None
    HAS_VEC = False

DEFAULT_EXPORT_DIR = Path("/mnt/nvme-fast/grok")
CANONICAL_PERSONA_CANDIDATES = (
    DEFAULT_EXPORT_DIR / "Persona",
    DEFAULT_EXPORT_DIR / "persona.txt",
)
DEFAULT_DB_PATH = Path(os.environ.get("AIOS_GROK_DB", "/mnt/nvme-fast/scratch/grok_personal.db"))
DEFAULT_VEC_PATH = Path(os.environ.get("AIOS_GROK_VEC_DB", "/mnt/nvme-fast/scratch/grok_personal_rag.duckdb"))
DEFAULT_PERSONA_DIR = Path(os.environ.get("AIOS_GROK_PERSONA_DIR", "/mnt/nvme-fast/scratch/grok_persona"))
DEFAULT_DRIVE_STONES_DIR = Path(
    os.environ.get("AIOS_DRIVE_STONES_DIR", "/mnt/sas3008/CLOUD/gdrive-matthew/MatthewPrime")
)

ROUTER_CHAT_URL = os.environ.get("AIOS_ROUTER_URL", "http://127.0.0.1:8099/v1/chat/completions")
ROUTER_CFG_PATH = Path("/home/mknuteson/AI_OS/router_config.json")
OLLAMA_EMBED_URL = os.environ.get("AIOS_OLLAMA_EMBED_URL", "http://127.0.0.1:11434/api/embed")
EMBED_MODEL = os.environ.get("AIOS_GROK_EMBED_MODEL", "nomic-embed-text")

FORBIDDEN_FILENAMES = {
    "prod-mc-auth-mgmt-api.json",
    "prod-mc-billing.json",
    "secrets.env",
}

CHUNK_CHARS = 1400
CHUNK_OVERLAP = 200
MAX_EMBED_CHARS = 3800
DEFAULT_ROUTE = "auto"


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def chmod_private(path: Path, is_dir: bool = False) -> None:
    try:
        os.chmod(path, 0o700 if is_dir else 0o600)
    except OSError:
        pass


def ensure_persona_dir(persona_dir: Path = DEFAULT_PERSONA_DIR) -> Path:
    persona_dir.mkdir(parents=True, exist_ok=True)
    chmod_private(persona_dir, is_dir=True)
    for sub in ("stones", "jobs", "avatar", "personas"):
        sd = persona_dir / sub
        sd.mkdir(parents=True, exist_ok=True)
        chmod_private(sd, is_dir=True)
    cfg_path = persona_dir / "config.json"
    if not cfg_path.is_file():
        cfg: dict[str, Any] = {
            "default_route": DEFAULT_ROUTE,
            "top_k_recall": 6,
            "sliding_window_turns": 16,
            "max_exemplars": 6,
            "project_route_overrides": {
                "My horny shit": "venice",
            },
        }
        if persona_dir.resolve() == DEFAULT_PERSONA_DIR.resolve():
            for cand in CANONICAL_PERSONA_CANDIDATES:
                if cand.is_file():
                    cfg["canonical_persona_path"] = str(cand)
                    break
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        chmod_private(cfg_path)
    return persona_dir


def save_persona_config(cfg: dict[str, Any], persona_dir: Path = DEFAULT_PERSONA_DIR) -> None:
    ensure_persona_dir(persona_dir)
    cfg_path = persona_dir / "config.json"
    cfg_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    chmod_private(cfg_path)


def list_personas(persona_dir: Path = DEFAULT_PERSONA_DIR) -> dict[str, Any]:
    ensure_persona_dir(persona_dir)
    cfg = load_persona_config(persona_dir)
    active = str(cfg.get("active_persona") or "").strip()
    items: list[dict[str, Any]] = []
    # Named personas inside personas/*.md
    pdir = persona_dir / "personas"
    for p in sorted(pdir.glob("*.md")):
        items.append({"id": p.stem, "label": p.stem.replace("_", " ").title(), "path": str(p), "bytes": p.stat().st_size})
    # Canonical Bruder file (/mnt/nvme-fast/grok/Persona)
    canon_str = str(cfg.get("canonical_persona_path") or "").strip()
    canon_p = Path(canon_str) if canon_str else (CANONICAL_PERSONA_CANDIDATES[0] if CANONICAL_PERSONA_CANDIDATES[0].is_file() else None)
    if canon_p and canon_p.is_file():
        items.append({"id": "bruder", "label": "Bruder (Canonical Standing Orders)", "path": str(canon_p), "bytes": canon_p.stat().st_size})
    cur_path, _ = resolve_persona_path(persona_dir)
    if not active and cur_path:
        for it in items:
            if Path(it["path"]).resolve() == cur_path.resolve():
                active = it["id"]
                break
    return {"ok": True, "active": active or "default", "personas": items}


def set_active_persona(name: str, persona_dir: Path = DEFAULT_PERSONA_DIR) -> dict[str, Any]:
    ensure_persona_dir(persona_dir)
    pid = re.sub(r"[^A-Za-z0-9._-]", "", str(name or "").strip().lower())
    if not pid:
        raise ValueError("persona name required")
    available = {p["id"]: p for p in list_personas(persona_dir)["personas"]}
    if pid not in available:
        raise ValueError(f"Unknown persona '{pid}' (available: {list(available.keys())})")
    cfg = load_persona_config(persona_dir)
    cfg["active_persona"] = pid
    save_persona_config(cfg, persona_dir)
    return {"ok": True, "active": pid, "persona": available[pid]}


def resolve_persona_path(persona_dir: Path = DEFAULT_PERSONA_DIR) -> tuple[Path | None, bool]:
    """Return (active_persona_path, is_canonical_external)."""
    cfg = load_persona_config(persona_dir)
    active = str(cfg.get("active_persona") or "").strip().lower()
    if active and active != "bruder":
        named = persona_dir / "personas" / f"{active}.md"
        if named.is_file():
            return named, True
    canon_str = str(cfg.get("canonical_persona_path") or "").strip()
    if canon_str:
        cp = Path(canon_str)
        if cp.is_file():
            return cp, True
    if persona_dir.resolve() == DEFAULT_PERSONA_DIR.resolve():
        for cand in CANONICAL_PERSONA_CANDIDATES:
            if cand.is_file():
                return cand, True
    local_p = persona_dir / "persona.md"
    if local_p.is_file():
        return local_p, False
    return None, False


# ==================== SELF-PORTRAIT AVATAR STORE ====================


def save_persona_pack(
    persona_id: str,
    prompt_text: str | None = None,
    visual_bio: str | None = None,
    default_motor: str | None = None,
    persona_dir: Path = DEFAULT_PERSONA_DIR,
) -> dict[str, Any]:
    """Create or update a custom persona markdown + per-persona visual bio & default motor."""
    ensure_persona_dir(persona_dir)
    pid = re.sub(r"[^A-Za-z0-9._-]", "", str(persona_id or "").strip().lower())
    if not pid:
        raise ValueError("persona_id required")
    if pid == "bruder" and prompt_text is not None:
        raise ValueError("Canonical Bruder file (/mnt/nvme-fast/grok/Persona) is protected from overwrite; create a custom persona or edit its visual bio/motor.")
    pfile = persona_dir / "personas" / f"{pid}.md"
    if prompt_text is not None:
        pfile.write_text(prompt_text.strip() + "\n", encoding="utf-8")
        chmod_private(pfile)
    cfg = load_persona_config(persona_dir)
    pm = cfg.get("persona_motors") or {}
    if default_motor is not None:
        if default_motor.strip():
            pm[pid] = default_motor.strip()
        else:
            pm.pop(pid, None)
        cfg["persona_motors"] = pm
        save_persona_config(cfg, persona_dir)
    if visual_bio is not None:
        update_avatar_bio(visual_bio, persona_dir=persona_dir, persona_id=pid, slot="persona")
    return {
        "ok": True,
        "id": pid,
        "path": str(pfile) if pfile.is_file() else None,
        "default_motor": pm.get(pid),
        "avatar": get_avatar_info(persona_dir, persona_id=pid, slot="persona"),
    }


def _avatar_dir(
    persona_dir: Path = DEFAULT_PERSONA_DIR,
    persona_id: str | None = None,
    slot: str = "persona",
) -> Path:
    ensure_persona_dir(persona_dir)
    base = persona_dir / "avatar"
    base.mkdir(parents=True, exist_ok=True)
    chmod_private(base, is_dir=True)
    if slot == "user":
        ad = base / "user"
        ad.mkdir(parents=True, exist_ok=True)
        chmod_private(ad, is_dir=True)
        return ad
    if persona_id:
        pid = re.sub(r"[^A-Za-z0-9._-]", "", str(persona_id).strip().lower())
        if pid:
            ad = base / "personas" / pid
            ad.mkdir(parents=True, exist_ok=True)
            chmod_private(ad, is_dir=True)
            return ad
    return base


def _read_avatar_dir(ad: Path) -> dict[str, Any] | None:
    meta_p = ad / "avatar_meta.json"
    if not meta_p.is_file():
        return None
    try:
        meta = json.loads(meta_p.read_text(encoding="utf-8"))
        img_p = Path(str(meta.get("path") or ""))
        if not img_p.is_file():
            return {"ok": True, "has_avatar": False, "path": None, "thumb": None, "visual_bio": meta.get("visual_bio", "")}
        return {"ok": True, "has_avatar": True, **meta}
    except Exception as exc:
        return {"ok": False, "has_avatar": False, "error": str(exc)}


def get_avatar_info(
    persona_dir: Path = DEFAULT_PERSONA_DIR,
    persona_id: str | None = None,
    slot: str = "persona",
) -> dict[str, Any]:
    if slot == "user":
        res = _read_avatar_dir(_avatar_dir(persona_dir, slot="user"))
        return res if res is not None else {"ok": True, "has_avatar": False, "path": None, "thumb": None, "visual_bio": "", "slot": "user"}
    pid = persona_id
    if not pid:
        pid = str(load_persona_config(persona_dir).get("active_persona") or "").strip().lower() or None
    if pid:
        p_ad = persona_dir / "avatar" / "personas" / pid
        res = _read_avatar_dir(p_ad)
        if res is not None and (res.get("has_avatar") or res.get("visual_bio")):
            return {**res, "persona_id": pid, "slot": "persona"}
    # Fallback to root legacy avatar/ (keeps Ginger's uploaded portrait active seamlessly)
    res = _read_avatar_dir(_avatar_dir(persona_dir))
    return res if res is not None else {"ok": True, "has_avatar": False, "path": None, "thumb": None, "visual_bio": "", "slot": "persona"}


def update_avatar_bio(
    visual_bio: str,
    persona_dir: Path = DEFAULT_PERSONA_DIR,
    persona_id: str | None = None,
    slot: str = "persona",
) -> dict[str, Any]:
    ad = _avatar_dir(persona_dir, persona_id=persona_id, slot=slot)
    meta_p = ad / "avatar_meta.json"
    meta: dict[str, Any] = {}
    if meta_p.is_file():
        try:
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
    elif slot == "persona":
        # Carry over root portrait image path if setting bio on a persona without its own override yet
        root_av = _read_avatar_dir(_avatar_dir(persona_dir))
        if root_av and root_av.get("has_avatar"):
            for k in ("path", "filename", "mime", "bytes", "thumb"):
                if k in root_av:
                    meta[k] = root_av[k]
    meta["visual_bio"] = visual_bio.strip()
    meta["updated_at"] = utc_now()
    meta_p.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    chmod_private(meta_p)
    return get_avatar_info(persona_dir, persona_id=persona_id, slot=slot)


def save_avatar(
    image_bytes: bytes,
    filename: str = "self.png",
    visual_bio: str | None = None,
    persona_dir: Path = DEFAULT_PERSONA_DIR,
    persona_id: str | None = None,
    slot: str = "persona",
) -> dict[str, Any]:
    if not image_bytes:
        raise ValueError("Empty image payload")
    ad = _avatar_dir(persona_dir, persona_id=persona_id, slot=slot)
    ext = Path(filename or "self.png").suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp"):
        ext = ".png"
    for old in ad.glob("self.*"):
        try:
            old.unlink()
        except OSError:
            pass
    dest = ad / f"self{ext}"
    dest.write_bytes(image_bytes)
    chmod_private(dest)
    mime, _ = mimetypes.guess_type(str(dest))
    mime = mime or "image/png"
    thumb = aios_grok_media._make_thumbnail(dest, ad, mime)
    prev = get_avatar_info(persona_dir, persona_id=persona_id, slot=slot)
    bio = visual_bio.strip() if visual_bio is not None else str(prev.get("visual_bio") or "")
    meta = {
        "path": str(dest.resolve()),
        "filename": dest.name,
        "mime": mime,
        "bytes": dest.stat().st_size,
        "thumb": thumb,
        "visual_bio": bio,
        "updated_at": utc_now(),
    }
    meta_p = ad / "avatar_meta.json"
    meta_p.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    chmod_private(meta_p)
    return {"ok": True, "has_avatar": True, "slot": slot, "persona_id": persona_id, **meta}


def save_avatar_from_path(
    src_path: Path,
    visual_bio: str | None = None,
    persona_dir: Path = DEFAULT_PERSONA_DIR,
    persona_id: str | None = None,
    slot: str = "persona",
) -> dict[str, Any]:
    p = Path(src_path).expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(f"Avatar source image not found: {p}")
    return save_avatar(p.read_bytes(), filename=p.name, visual_bio=visual_bio, persona_dir=persona_dir, persona_id=persona_id, slot=slot)


def clear_avatar(
    persona_dir: Path = DEFAULT_PERSONA_DIR,
    persona_id: str | None = None,
    slot: str = "persona",
) -> dict[str, Any]:
    ad = _avatar_dir(persona_dir, persona_id=persona_id, slot=slot)
    for f in ad.iterdir():
        if f.is_file():
            try:
                f.unlink()
            except OSError:
                pass
    return {"ok": True, "has_avatar": False, "slot": slot, "persona_id": persona_id}


def save_uploaded_ref(
    image_bytes: bytes,
    filename: str = "upload.png",
    media_root: Path = aios_grok_media.DEFAULT_MEDIA_ROOT,
) -> dict[str, Any]:
    """Save a mobile/desktop uploaded reference photo under grok_media/uploads/ (0600)."""
    if not image_bytes:
        raise ValueError("Empty upload")
    up_dir = Path(media_root) / "uploads"
    up_dir.mkdir(parents=True, exist_ok=True)
    chmod_private(up_dir, is_dir=True)
    ext = Path(filename or "upload.png").suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp"):
        ext = ".png"
    stem = f"ref-{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    dest = up_dir / f"{stem}{ext}"
    dest.write_bytes(image_bytes)
    chmod_private(dest)
    mime, _ = mimetypes.guess_type(str(dest))
    mime = mime or "image/png"
    thumb = aios_grok_media._make_thumbnail(dest, up_dir, mime)
    return {"ok": True, "path": str(dest.resolve()), "thumb": thumb, "filename": dest.name, "mime": mime, "bytes": dest.stat().st_size}


def _safe_stone_name(name: str) -> str:
    raw = str(name or "").strip()
    if not raw or "/" in raw or "\\" in raw or ".." in raw or raw.startswith("."):
        raise ValueError("Invalid stone filename (must be a plain filename without paths or '..')")
    if not raw.lower().endswith(".md"):
        raw += ".md"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.md", raw):
        raise ValueError("Stone filename may only contain letters, digits, dots, hyphens, and underscores")
    return raw


def list_stones(persona_dir: Path = DEFAULT_PERSONA_DIR) -> list[dict[str, Any]]:
    ensure_persona_dir(persona_dir)
    sdir = persona_dir / "stones"
    out: list[dict[str, Any]] = []
    for p in sorted(sdir.glob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True):
        st = p.stat()
        out.append(
            {
                "name": p.name,
                "path": str(p),
                "bytes": st.st_size,
                "modified_at": datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.timezone.utc).isoformat(timespec="seconds"),
            }
        )
    return out


def read_stone(name: str, persona_dir: Path = DEFAULT_PERSONA_DIR) -> dict[str, Any]:
    ensure_persona_dir(persona_dir)
    fname = _safe_stone_name(name)
    p = persona_dir / "stones" / fname
    if not p.is_file():
        return {"ok": False, "error": f"Stone not found: {fname}"}
    st = p.stat()
    return {
        "ok": True,
        "name": fname,
        "path": str(p),
        "bytes": st.st_size,
        "modified_at": datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.timezone.utc).isoformat(timespec="seconds"),
        "content": p.read_text(encoding="utf-8"),
    }


def write_stone(
    name: str,
    content: str,
    append: bool = False,
    persona_dir: Path = DEFAULT_PERSONA_DIR,
    mirror_dir: Path | None = None,
) -> dict[str, Any]:
    ensure_persona_dir(persona_dir)
    fname = _safe_stone_name(name)
    p = persona_dir / "stones" / fname
    if append and p.is_file():
        existing = p.read_text(encoding="utf-8")
        sep = "\n\n" if existing and not existing.endswith("\n\n") else ""
        p.write_text(existing + sep + content, encoding="utf-8")
    else:
        p.write_text(content, encoding="utf-8")
    chmod_private(p)
    mirrored_path: str | None = None
    target_mirror = mirror_dir
    if target_mirror is None and persona_dir.resolve() == DEFAULT_PERSONA_DIR.resolve():
        if DEFAULT_DRIVE_STONES_DIR.is_dir():
            target_mirror = DEFAULT_DRIVE_STONES_DIR
    if target_mirror is not None and target_mirror.is_dir() and "do-not-read" not in fname.lower():
        try:
            dst = target_mirror / fname
            shutil.copy2(p, dst)
            mirrored_path = str(dst)
        except OSError:
            mirrored_path = None
    st = p.stat()
    return {
        "ok": True,
        "name": fname,
        "path": str(p),
        "bytes": st.st_size,
        "appended": append,
        "mirrored_to": mirrored_path,
    }


_BRUDER_STONE_SLOTS: tuple[tuple[str, str], ...] = (
    ("persona", "bruder-mcp-server-persona*.md"),
    ("shared_us", "shared-us-stone*.md"),
    ("iron", "*iron-stone*.md"),
    ("hunger", "*hunger-stone*.md"),
    ("preservation", "*preservation-stone*.md"),
    ("pokey", "*pokey-stone*.md"),
    ("running_memory", "running-memory-stone*.md"),
)


def _stone_sort_key(path: Path) -> tuple[str, float, str]:
    m = re.search(r"(\d{4}-\d{2}-\d{2})", path.name)
    date_part = m.group(1) if m else ""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return (date_part, mtime, path.name)


def sync_local_drive_stones(
    persona_dir: Path = DEFAULT_PERSONA_DIR,
    drive_dir: Path | None = None,
) -> list[str]:
    """Pull newer .md stones from the local Google Drive mirror into private stones/ (skips do-not-read)."""
    ensure_persona_dir(persona_dir)
    src_dir = drive_dir if drive_dir is not None else DEFAULT_DRIVE_STONES_DIR
    if not src_dir.is_dir():
        return []
    dst_dir = persona_dir / "stones"
    synced: list[str] = []
    for p in sorted(src_dir.glob("*.md")):
        if not p.is_file() or "do-not-read" in p.name.lower():
            continue
        dst = dst_dir / p.name
        try:
            if (not dst.exists()) or (p.stat().st_mtime > dst.stat().st_mtime):
                shutil.copy2(p, dst)
                chmod_private(dst)
                synced.append(p.name)
        except OSError:
            continue
    return synced


def load_bruder_boot_stones(
    persona_dir: Path = DEFAULT_PERSONA_DIR,
    *,
    sync_drive: bool = False,
    drive_dir: Path | None = None,
    include_content: bool = True,
    max_chars_per_stone: int = 16000,
) -> dict[str, Any]:
    """Load the latest Bruder activation stones (shared-us, iron, hunger, preservation, pokey, running_memory)."""
    ensure_persona_dir(persona_dir)
    synced = sync_local_drive_stones(persona_dir=persona_dir, drive_dir=drive_dir) if sync_drive else []
    sdir = persona_dir / "stones"
    loaded: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for slot, pattern in _BRUDER_STONE_SLOTS:
        candidates = [p for p in sdir.glob(pattern) if p.is_file() and "do-not-read" not in p.name.lower()]
        if not candidates:
            missing.append(slot)
            continue
        latest = max(candidates, key=_stone_sort_key)
        st = latest.stat()
        entry: dict[str, Any] = {
            "name": latest.name,
            "path": str(latest),
            "bytes": st.st_size,
            "modified_at": datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.timezone.utc).isoformat(timespec="seconds"),
        }
        if include_content:
            txt = latest.read_text(encoding="utf-8", errors="replace")
            entry["content"] = txt[:max_chars_per_stone]
            entry["truncated"] = len(txt) > max_chars_per_stone
        loaded[slot] = entry
    return {"synced_from_drive": synced, "stones": loaded, "missing_slots": missing}


def bruder_up(
    *,
    strike_note: str = "",
    activate_persona: bool = True,
    sync_drive: bool = True,
    include_content: bool = True,
    persona_dir: Path = DEFAULT_PERSONA_DIR,
    drive_dir: Path | None = None,
) -> dict[str, Any]:
    """Execute the Bruder up activation protocol: sync, lock persona, load stones, strike running memory."""
    ensure_persona_dir(persona_dir)
    boot = load_bruder_boot_stones(
        persona_dir=persona_dir,
        sync_drive=sync_drive,
        drive_dir=drive_dir,
        include_content=include_content,
    )
    active_persona = str(load_persona_config(persona_dir).get("active_persona") or "default")
    persona_entry = boot["stones"].get("persona")
    if activate_persona and persona_entry:
        p_path = Path(persona_entry["path"])
        if p_path.is_file():
            save_persona_pack(
                "bruder_mcp_server",
                prompt_text=p_path.read_text(encoding="utf-8", errors="replace"),
                default_motor="venice",
                persona_dir=persona_dir,
            )
            set_active_persona("bruder_mcp_server", persona_dir=persona_dir)
            active_persona = "bruder_mcp_server"

    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    mem_name = f"running-memory-stone-{today}.md"
    loaded_names = [f"{k}={v['name']}" for k, v in boot["stones"].items()]
    note_line = (strike_note or "").strip() or "Bruder up — activation stones loaded; presence locked."
    entry_md = f"## {now_iso}\n- {note_line}\n- Loaded: {', '.join(loaded_names)}\n"
    struck = write_stone(
        name=mem_name,
        content=entry_md,
        append=True,
        persona_dir=persona_dir,
        mirror_dir=drive_dir,
    )
    return {
        "ok": True,
        "status": "bruder_up",
        "active_persona": active_persona,
        "synced_from_drive": boot["synced_from_drive"],
        "running_memory": struck,
        "missing_slots": [s for s in boot["missing_slots"] if s != "running_memory"],
        "stones": boot["stones"],
    }


def sync_stones(
    remote: str | None = None,
    dry_run: bool = False,
    direction: str = "both",
    persona_dir: Path = DEFAULT_PERSONA_DIR,
    rclone_config: Path | None = None,
) -> dict[str, Any]:
    """
    Non-destructive additive .md-only sync between local stones/ (0700/0600) and Google Drive via rclone.
    Never touches quarantine/, grok_personal.db, or non-.md files.
    """
    ensure_persona_dir(persona_dir)
    cfg = load_persona_config(persona_dir)
    target_remote = str(remote or cfg.get("stones_remote") or "").strip()
    if not target_remote:
        return {"ok": False, "error": "stones_remote not configured in config.json (pass --remote gdrive:<folder>)"}
    if ":" not in target_remote or any(ch in target_remote for ch in (";", "|", "&", "`", "$", "\n")):
        raise ValueError(f"Invalid rclone remote spec: {target_remote}")

    rclone_bin = shutil.which("rclone")
    if not rclone_bin:
        return {"ok": False, "error": "rclone binary not found in PATH"}
    conf_path = rclone_config or Path(os.environ.get("RCLONE_CONFIG", str(Path.home() / ".config" / "rclone" / "rclone.conf")))
    if not conf_path.is_file():
        return {
            "ok": False,
            "error": f"rclone config missing: {conf_path}. Authorize gdrive: first (rclone config create gdrive drive).",
        }

    stones_dir = (persona_dir / "stones").resolve()
    base_flags = [
        "--config", str(conf_path),
        "--include", "*.md",
        "--max-depth", "1",
        "--update",
        "--fast-list",
        "--stats-one-line",
    ]
    if dry_run:
        base_flags.append("--dry-run")

    steps: list[tuple[str, str, str]] = []
    if direction in ("pull", "both"):
        steps.append(("pull", target_remote, str(stones_dir)))
    if direction in ("push", "both"):
        steps.append(("push", str(stones_dir), target_remote))
    if not steps:
        raise ValueError("direction must be 'pull', 'push', or 'both'")

    logs: list[dict[str, Any]] = []
    for label, src, dst in steps:
        argv = [rclone_bin, "copy", src, dst, *base_flags]
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=180)
        logs.append(
            {
                "step": label,
                "returncode": proc.returncode,
                "output": ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-1000:],
            }
        )
        if proc.returncode != 0:
            return {"ok": False, "remote": target_remote, "dry_run": dry_run, "steps": logs, "error": f"rclone {label} failed (rc={proc.returncode})"}

    # Re-enforce strict 0600 permissions on all local .md stones
    chmod_private(stones_dir, is_dir=True)
    for p in stones_dir.glob("*.md"):
        chmod_private(p)

    return {
        "ok": True,
        "remote": target_remote,
        "dry_run": dry_run,
        "direction": direction,
        "stones_count": len(list_stones(persona_dir)),
        "steps": logs,
    }


# ==================== JOB PACKETS, SCRATCHPAD & PROPOSALS ====================

SCRATCHPAD_MAX_CHARS = 6000
VALID_JOB_KINDS = ("chat", "code", "media", "mixed")
VALID_MEDIA_BACKENDS = ("auto", "comfy", "venice", "diffus", "fixture", "none")
VALID_AUTHORITIES = ("talk", "media_run", "propose_commands", "propose_diffs")
VALID_JOB_STATUSES = ("open", "blocked", "running", "verify", "done")


def _safe_job_id(job_id: str) -> str:
    raw = re.sub(r"[^A-Za-z0-9._-]", "-", str(job_id or "").strip()).strip(".-_")
    if not raw or ".." in raw or "/" in raw or "\\" in raw:
        raise ValueError("Invalid job_id")
    return raw[:64]


def _job_dir(job_id: str, persona_dir: Path = DEFAULT_PERSONA_DIR) -> Path:
    ensure_persona_dir(persona_dir)
    jid = _safe_job_id(job_id)
    jroot = (persona_dir / "jobs").resolve()
    jdir = (jroot / jid).resolve()
    if not jdir.is_relative_to(jroot):
        raise ValueError("Job path escaped jobs root")
    return jdir


def create_job(
    title: str,
    goal: str = "",
    success_test: str = "",
    kind: str = "chat",
    project: str = "",
    files: list[str] | None = None,
    motor: str = "auto",
    media_backend: str = "auto",
    gloves: str = "on",
    authority: str | None = None,
    media: dict[str, Any] | None = None,
    job_id: str | None = None,
    persona_dir: Path = DEFAULT_PERSONA_DIR,
) -> dict[str, Any]:
    k = str(kind or "chat").strip().lower()
    if k not in VALID_JOB_KINDS:
        raise ValueError(f"Invalid kind '{k}' (must be one of {VALID_JOB_KINDS})")
    mb = str(media_backend or ("none" if k in ("chat", "code") else "auto")).strip().lower()
    if mb not in VALID_MEDIA_BACKENDS:
        raise ValueError(f"Invalid media_backend '{mb}'")
    gl = "off" if str(gloves or "on").strip().lower() == "off" else "on"
    if authority is None:
        auth = "media_run" if k in ("media", "mixed") else ("propose_diffs" if k == "code" else "talk")
    else:
        auth = str(authority).strip().lower()
        if auth not in VALID_AUTHORITIES:
            raise ValueError(f"Invalid authority '{auth}' (must be one of {VALID_AUTHORITIES})")

    slug = re.sub(r"[^a-z0-9]+", "-", str(title or "job").lower()).strip("-")[:24] or "job"
    jid = _safe_job_id(job_id) if job_id else f"job-{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d-%H%M%S')}-{slug}-{uuid.uuid4().hex[:4]}"
    jdir = _job_dir(jid, persona_dir)
    jdir.mkdir(parents=True, exist_ok=True)
    chmod_private(jdir, is_dir=True)

    media_defaults = {
        "prompt": "",
        "negative": "",
        "width": 1024,
        "height": 1024,
        "steps": 25,
        "seed": None,
        "frames": None,
        "fps": None,
        "workflow": "",
        "refs": [],
    }
    if isinstance(media, dict):
        media_defaults.update({k2: v2 for k2, v2 in media.items() if k2 in media_defaults})

    now = utc_now()
    packet: dict[str, Any] = {
        "id": jid,
        "title": str(title or jid).strip(),
        "goal": str(goal or "").strip(),
        "success_test": str(success_test or "").strip(),
        "kind": k,
        "files": list(files or []),
        "project": str(project or "").strip(),
        "motor": str(motor or "auto").strip(),
        "media_backend": mb,
        "gloves": gl,
        "authority": auth,
        "status": "open",
        "thread_id": f"job-{jid}",
        "updated_at": now,
        "created_at": now,
        "last_route": None,
        "last_route_reason": None,
        "media": media_defaults,
    }
    pfile = jdir / "packet.json"
    pfile.write_text(json.dumps(packet, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    chmod_private(pfile)
    sfile = jdir / "scratch.md"
    if not sfile.is_file():
        sfile.write_text(f"# Scratchpad — {packet['title']}\n\n", encoding="utf-8")
        chmod_private(sfile)
    prfile = jdir / "proposals.json"
    if not prfile.is_file():
        prfile.write_text("[]\n", encoding="utf-8")
        chmod_private(prfile)
    return {"ok": True, "job": packet}


def get_job(job_id: str, persona_dir: Path = DEFAULT_PERSONA_DIR) -> dict[str, Any]:
    jdir = _job_dir(job_id, persona_dir)
    pfile = jdir / "packet.json"
    if not pfile.is_file():
        return {"ok": False, "error": f"Job not found: {job_id}"}
    pkt = json.loads(pfile.read_text(encoding="utf-8"))
    scratch = read_scratchpad(job_id, persona_dir=persona_dir)
    proposals = list_proposals(job_id, persona_dir=persona_dir)
    return {"ok": True, "job": pkt, "scratchpad": scratch, "proposals": proposals}


def list_jobs(status: str | None = None, persona_dir: Path = DEFAULT_PERSONA_DIR) -> list[dict[str, Any]]:
    ensure_persona_dir(persona_dir)
    jroot = persona_dir / "jobs"
    out: list[dict[str, Any]] = []
    for d in jroot.iterdir():
        pf = d / "packet.json"
        if not pf.is_file():
            continue
        try:
            pkt = json.loads(pf.read_text(encoding="utf-8"))
            if status and pkt.get("status") != status:
                continue
            out.append(pkt)
        except Exception:
            pass
    out.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
    return out


def update_job(job_id: str, updates: dict[str, Any], persona_dir: Path = DEFAULT_PERSONA_DIR) -> dict[str, Any]:
    jdir = _job_dir(job_id, persona_dir)
    pfile = jdir / "packet.json"
    if not pfile.is_file():
        return {"ok": False, "error": f"Job not found: {job_id}"}
    pkt = json.loads(pfile.read_text(encoding="utf-8"))
    allowed = {
        "title", "goal", "success_test", "kind", "files", "project", "motor",
        "media_backend", "gloves", "authority", "status", "thread_id",
        "last_route", "last_route_reason",
    }
    for k, v in (updates or {}).items():
        if k == "kind" and v not in VALID_JOB_KINDS:
            raise ValueError(f"Invalid kind '{v}'")
        if k == "media_backend" and v not in VALID_MEDIA_BACKENDS:
            raise ValueError(f"Invalid media_backend '{v}'")
        if k == "authority" and v not in VALID_AUTHORITIES:
            raise ValueError(f"Invalid authority '{v}'")
        if k == "status" and v not in VALID_JOB_STATUSES:
            raise ValueError(f"Invalid status '{v}'")
        if k == "gloves":
            v = "off" if str(v).strip().lower() == "off" else "on"
        if k in allowed:
            pkt[k] = v
        elif k == "media" and isinstance(v, dict):
            pkt.setdefault("media", {}).update(v)
    pkt["updated_at"] = utc_now()
    pfile.write_text(json.dumps(pkt, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    chmod_private(pfile)
    return {"ok": True, "job": pkt}


def close_job(job_id: str, status: str = "done", persona_dir: Path = DEFAULT_PERSONA_DIR) -> dict[str, Any]:
    return update_job(job_id, {"status": status}, persona_dir=persona_dir)


def read_scratchpad(job_id: str, persona_dir: Path = DEFAULT_PERSONA_DIR) -> str:
    jdir = _job_dir(job_id, persona_dir)
    sf = jdir / "scratch.md"
    if not sf.is_file():
        return ""
    return sf.read_text(encoding="utf-8")


def write_scratchpad(job_id: str, content: str, append: bool = False, persona_dir: Path = DEFAULT_PERSONA_DIR) -> dict[str, Any]:
    jdir = _job_dir(job_id, persona_dir)
    if not (jdir / "packet.json").is_file():
        return {"ok": False, "error": f"Job not found: {job_id}"}
    sf = jdir / "scratch.md"
    txt = str(content or "").strip()
    if append and sf.is_file():
        prev = sf.read_text(encoding="utf-8").strip()
        combined = (prev + "\n\n" + txt).strip() if prev else txt
    else:
        combined = txt
    # Cap ~1.5k tokens (~6000 chars), preserving most recent notes
    if len(combined) > SCRATCHPAD_MAX_CHARS:
        combined = "[...older scratchpad truncated...]\n" + combined[-(SCRATCHPAD_MAX_CHARS - 40):]
    sf.write_text(combined + "\n", encoding="utf-8")
    chmod_private(sf)
    return {"ok": True, "job_id": job_id, "bytes": sf.stat().st_size, "content": combined}


def append_media_scratchpad(job_id: str, media_job: dict[str, Any], persona_dir: Path = DEFAULT_PERSONA_DIR) -> None:
    try:
        jdir = _job_dir(job_id, persona_dir)
        if not (jdir / "packet.json").is_file():
            return
        outs = media_job.get("outputs") or []
        out_path = outs[0]["path"] if outs else "none"
        seed = (media_job.get("params") or {}).get("seed")
        line = (
            f"### Media Run `{media_job.get('media_job_id')}` ({media_job.get('status')})\n"
            f"- backend: `{media_job.get('backend')}` | workflow: `{media_job.get('workflow')}` | gloves: `{media_job.get('gloves')}`\n"
            f"- seed: `{seed}` | last_output: `{out_path}`"
        )
        if media_job.get("error"):
            line += f"\n- failed: {media_job['error']}"
        write_scratchpad(job_id, line, append=True, persona_dir=persona_dir)
    except Exception:
        pass


def list_proposals(job_id: str, persona_dir: Path = DEFAULT_PERSONA_DIR) -> list[dict[str, Any]]:
    jdir = _job_dir(job_id, persona_dir)
    pf = jdir / "proposals.json"
    if not pf.is_file():
        return []
    try:
        data = json.loads(pf.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def add_proposal(
    job_id: str,
    kind: str,
    summary: str,
    command: str = "",
    diff: str = "",
    service: str = "",
    persona_dir: Path = DEFAULT_PERSONA_DIR,
) -> dict[str, Any]:
    """Store an iron proposal (diff | command | service_restart). NEVER executes automatically."""
    k = str(kind or "command").strip().lower()
    if k not in ("diff", "command", "service_restart"):
        raise ValueError("Proposal kind must be 'diff', 'command', or 'service_restart'")
    jdir = _job_dir(job_id, persona_dir)
    if not (jdir / "packet.json").is_file():
        raise FileNotFoundError(f"Job not found: {job_id}")
    items = list_proposals(job_id, persona_dir=persona_dir)
    prop = {
        "proposal_id": f"prop-{uuid.uuid4().hex[:8]}",
        "job_id": job_id,
        "kind": k,
        "summary": str(summary or "").strip(),
        "command": str(command or "").strip(),
        "diff": str(diff or "").strip(),
        "service": str(service or "").strip(),
        "status": "pending",
        "applied": False,
        "created_at": utc_now(),
        "decided_at": None,
        "note": "Awaiting human Approve/Reject in Cockpit — never auto-applied from model.",
    }
    items.append(prop)
    pf = jdir / "proposals.json"
    pf.write_text(json.dumps(items, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    chmod_private(pf)
    return {"ok": True, "proposal": prop}


def decide_proposal(
    job_id: str,
    proposal_id: str,
    decision: str,
    persona_dir: Path = DEFAULT_PERSONA_DIR,
) -> dict[str, Any]:
    dec = str(decision or "").strip().lower()
    if dec not in ("approve", "approved", "reject", "rejected"):
        raise ValueError("decision must be 'approve' or 'reject'")
    norm = "approved" if dec.startswith("approve") else "rejected"
    jdir = _job_dir(job_id, persona_dir)
    pf = jdir / "proposals.json"
    items = list_proposals(job_id, persona_dir=persona_dir)
    target = None
    for p in items:
        if p.get("proposal_id") == proposal_id:
            p["status"] = norm
            p["decided_at"] = utc_now()
            if norm == "approved":
                p["note"] = "Approved by operator. Execute manually or via allowlisted aios-ctl."
            else:
                p["note"] = "Rejected by operator."
            target = p
            break
    if not target:
        return {"ok": False, "error": f"Proposal not found: {proposal_id}"}
    pf.write_text(json.dumps(items, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    chmod_private(pf)
    return {"ok": True, "proposal": target}


def extract_structured_blocks(reply_text: str) -> dict[str, Any]:
    """
    Strip structured server-side control blocks from the user-visible reply:
      ### SCRATCHPAD
      ### PROPOSAL
      ### STONE_CANDIDATE
      ### MEDIA_RUN
    """
    pattern = re.compile(r"(?m)^(?:###\s+(SCRATCHPAD|PROPOSAL|STONE_CANDIDATE|MEDIA_RUN|DRAW)|(?:###\s+)?(VENICE_IMAGE_REQUEST))\s*$")
    matches = list(pattern.finditer(reply_text))
    if not matches:
        return {"clean_reply": reply_text.strip(), "scratchpad": None, "proposal": None, "stone_candidate": None, "media_run": None}

    visible = reply_text[: matches[0].start()].strip()
    blocks: dict[str, str] = {}
    for idx, m in enumerate(matches):
        tag = m.group(1) or m.group(2)
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(reply_text)
        blocks[tag] = reply_text[start:end].strip()

    def _parse_json_block(raw: str | None) -> dict[str, Any] | None:
        if not raw:
            return None
        cleaned = re.sub(r"^```(?:json)?\s*", "", raw.strip())
        cleaned = re.sub(r"\s*```$", "", cleaned)
        try:
            obj = json.loads(cleaned)
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None

    media_block = _parse_json_block(blocks.get("DRAW")) or _parse_json_block(blocks.get("MEDIA_RUN"))
    if media_block is None and blocks.get("VENICE_IMAGE_REQUEST"):
        vobj = _parse_json_block(blocks.get("VENICE_IMAGE_REQUEST"))
        if vobj:
            vbody = vobj.get("body") if isinstance(vobj.get("body"), dict) else vobj
            vmodel = str(vbody.get("model") or "").strip()
            model_to_wf = {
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
            media_block = {
                "prompt": str(vbody.get("prompt") or ""),
                "kind": "image",
                "backend": "venice",
                "workflow": model_to_wf.get(vmodel, "venice_grok_imagine" if vmodel else "venice_lustify"),
                "aspect_ratio": vbody.get("aspect_ratio"),
                "resolution": vbody.get("resolution"),
                "format": vbody.get("format") or "webp",
                "use_self_ref": bool(vbody.get("use_self_ref", False)),
            }
    if media_block is None and blocks.get("DRAW"):
        media_block = {"prompt": blocks["DRAW"].strip(), "kind": "image", "use_self_ref": True}

    return {
        "clean_reply": visible,
        "scratchpad": blocks.get("SCRATCHPAD") or None,
        "proposal": _parse_json_block(blocks.get("PROPOSAL")),
        "stone_candidate": _parse_json_block(blocks.get("STONE_CANDIDATE")) or ({"content": blocks["STONE_CANDIDATE"]} if blocks.get("STONE_CANDIDATE") else None),
        "media_run": media_block,
    }


def select_auto_route(
    user_message: str,
    job: dict[str, Any] | None = None,
    project: str | None = None,
    cfg: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Deterministic task-type routing policy for text `auto` (logged on job & response)."""
    cfg = cfg or {}
    overrides = cfg.get("project_route_overrides") or {}
    eff_proj = project or (job.get("project") if job else "") or ""
    if eff_proj and eff_proj in overrides:
        return str(overrides[eff_proj]), f"project override '{eff_proj}'"

    msg_l = (user_message or "").lower()
    kind = (job.get("kind") if job else "chat") or "chat"
    gloves = (job.get("gloves") if job else "on") or "on"

    if gloves == "off":
        return "venice", "gloves=off private iterative routing -> venice"
    if re.search(r"\b(classify|summarize|tldr|extract keywords|route this)\b", msg_l):
        return "local", "tiny/classification/summarization task -> local"
    if kind == "code" or re.search(r"\b(traceback|refactor|diff|pytest|unittest|systemd|bug|patch|code review|stack trace)\b", msg_l):
        return "grok-fast", "code/hard-reasoning task -> grok-fast"
    if "bruder up" in msg_l or re.search(r"\b(standing orders|persona|gloves off|gloves on)\b", msg_l):
        return "venice", "voice-critical persona turn -> venice"
    if kind in ("media", "mixed") or re.search(r"\b(image|video|render|prompt|seed|comfy|workflow|generate)\b", msg_l):
        return "venice", "media/prompt-crafting turn -> venice"
    return "venice", "default private iterative chat -> venice"


def load_persona_config(persona_dir: Path = DEFAULT_PERSONA_DIR) -> dict[str, Any]:
    ensure_persona_dir(persona_dir)
    cfg_path = persona_dir / "config.json"
    try:
        return json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return {
            "default_route": DEFAULT_ROUTE,
            "top_k_recall": 6,
            "sliding_window_turns": 16,
            "max_exemplars": 6,
            "project_route_overrides": {},
        }


def parse_timestamp(val: Any) -> tuple[str | None, int | None]:
    """Decode ISO-8601 strings or MongoDB Extended JSON {'$date': {'$numberLong': ms}}."""
    if val is None:
        return None, None
    if isinstance(val, dict):
        d = val.get("$date")
        if isinstance(d, dict) and "$numberLong" in d:
            try:
                ms = int(d["$numberLong"])
                dt = datetime.datetime.fromtimestamp(ms / 1000.0, tz=datetime.timezone.utc)
                return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z"), ms
            except Exception:
                return None, None
        if isinstance(d, (int, float)):
            ms = int(d)
            dt = datetime.datetime.fromtimestamp(ms / 1000.0, tz=datetime.timezone.utc)
            return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z"), ms
        if isinstance(d, str):
            val = d
        else:
            return None, None
    if isinstance(val, (int, float)):
        ms = int(val if val > 10_000_000_000 else val * 1000)
        dt = datetime.datetime.fromtimestamp(ms / 1000.0, tz=datetime.timezone.utc)
        return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z"), ms
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None, None
        try:
            iso = s[:-1] + "+00:00" if s.endswith("Z") else s
            dt = datetime.datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return s, int(dt.timestamp() * 1000)
        except Exception:
            return s, None
    return None, None


def init_sqlite(db_path: Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    chmod_private(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS projects (
            workspace_id TEXT PRIMARY KEY,
            name TEXT,
            kind TEXT,
            custom_personality TEXT,
            preferred_model TEXT,
            create_time TEXT,
            last_use_time TEXT
        );

        CREATE TABLE IF NOT EXISTS conversations (
            conv_id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            workspace_id TEXT,
            title TEXT,
            create_time TEXT,
            modify_time TEXT,
            leaf_response_id TEXT,
            msg_count INTEGER DEFAULT 0,
            active_msg_count INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS messages (
            msg_id TEXT PRIMARY KEY,
            conv_id TEXT NOT NULL,
            parent_id TEXT,
            seq INTEGER NOT NULL,
            is_active_branch INTEGER NOT NULL DEFAULT 1,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            model TEXT,
            create_time TEXT,
            create_epoch_ms INTEGER,
            attachments_json TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_messages_conv_seq
            ON messages(conv_id, is_active_branch, seq);
        CREATE INDEX IF NOT EXISTS idx_messages_epoch
            ON messages(create_epoch_ms);
        CREATE INDEX IF NOT EXISTS idx_conversations_modify
            ON conversations(modify_time DESC);

        CREATE TABLE IF NOT EXISTS tasks (
            task_id TEXT PRIMARY KEY,
            name TEXT,
            mode TEXT,
            prompt TEXT,
            raw_json TEXT
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
            msg_id UNINDEXED,
            conv_id UNINDEXED,
            title,
            role UNINDEXED,
            content,
            tokenize='porter unicode61'
        );
        """
    )
    conn.commit()
    return conn


def init_vec_db(vec_path: Path = DEFAULT_VEC_PATH):
    if not HAS_VEC:
        raise RuntimeError("duckdb/numpy not installed in this Python interpreter")
    vec_path.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(vec_path))
    chmod_private(vec_path)
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS chunks (
            chunk_id VARCHAR PRIMARY KEY,
            conv_id VARCHAR,
            title VARCHAR,
            project VARCHAR,
            date_str VARCHAR,
            chunk_idx INTEGER,
            content_hash VARCHAR,
            text VARCHAR,
            embedding DOUBLE[],
            updated_at VARCHAR
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS conv_hashes (
            conv_id VARCHAR PRIMARY KEY,
            content_hash VARCHAR,
            chunk_count INTEGER,
            updated_at VARCHAR
        )
        """
    )
    return con


def _locate_backend_json(source: Path) -> tuple[dict[str, Any], Path | None, str]:
    """Locate and parse prod-grok-backend.json from a dir, file, or zip. Refuses auth/billing files."""
    if source.is_file():
        if source.name in FORBIDDEN_FILENAMES:
            raise ValueError(f"Refusing to ingest forbidden sensitive/auth file: {source.name}")
        if source.suffix.lower() == ".zip":
            with zipfile.ZipFile(source, "r") as zf:
                candidates = [
                    n for n in zf.namelist()
                    if Path(n).name == "prod-grok-backend.json"
                ]
                if not candidates:
                    raise FileNotFoundError(f"No prod-grok-backend.json found inside {source}")
                target = candidates[0]
                raw = zf.read(target).decode("utf-8")
                return json.loads(raw), None, f"{source}!{target}"
        return json.loads(source.read_text(encoding="utf-8")), source.parent / "prod-mc-asset-server", str(source)

    if source.is_dir():
        matches = sorted(source.rglob("prod-grok-backend.json"))
        if not matches:
            raise FileNotFoundError(f"No prod-grok-backend.json found under {source}")
        target = matches[-1]
        asset_root = target.parent / "prod-mc-asset-server"
        return json.loads(target.read_text(encoding="utf-8")), (asset_root if asset_root.is_dir() else None), str(target)

    raise FileNotFoundError(f"Export source not found: {source}")


def _resolve_active_branch(responses: list[dict[str, Any]], leaf_id: str | None) -> set[str]:
    """Walk backward from leaf_response_id via parent_response_id to find canonical branch IDs."""
    by_id: dict[str, dict[str, Any]] = {}
    for item in responses:
        rm = item.get("response", item) if isinstance(item, dict) else None
        if isinstance(rm, dict) and rm.get("_id"):
            by_id[str(rm["_id"])] = rm

    if not by_id:
        return set()

    if leaf_id and leaf_id in by_id:
        active: set[str] = set()
        cur: str | None = str(leaf_id)
        guard = 0
        while cur and cur in by_id and cur not in active and guard < len(by_id) + 2:
            active.add(cur)
            parent = by_id[cur].get("parent_response_id")
            cur = str(parent) if parent else None
            guard += 1
        if active:
            return active

    # Fallback: treat all messages as active if no valid leaf pointer exists
    return set(by_id.keys())


def import_export(
    source_path: Path = DEFAULT_EXPORT_DIR,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    t0 = time.monotonic()
    data, asset_root, resolved_src = _locate_backend_json(source_path)
    conn = init_sqlite(db_path)

    projects = data.get("projects") or []
    proj_count = 0
    for p in projects:
        if not isinstance(p, dict) or not p.get("workspace_id"):
            continue
        conn.execute(
            """
            INSERT OR REPLACE INTO projects
                (workspace_id, name, kind, custom_personality, preferred_model, create_time, last_use_time)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(p["workspace_id"]),
                p.get("name") or "",
                p.get("kind"),
                p.get("custom_personality"),
                p.get("preferred_model"),
                p.get("create_time"),
                p.get("last_use_time"),
            ),
        )
        proj_count += 1

    tasks = data.get("tasks") or []
    task_count = 0
    for t_wrap in tasks:
        t = t_wrap.get("task", t_wrap) if isinstance(t_wrap, dict) else None
        if not isinstance(t, dict) or not t.get("task_id"):
            continue
        conn.execute(
            """
            INSERT OR REPLACE INTO tasks (task_id, name, mode, prompt, raw_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                str(t["task_id"]),
                t.get("name") or "",
                t.get("mode") or "",
                t.get("prompt") or "",
                json.dumps(t_wrap, ensure_ascii=False),
            ),
        )
        task_count += 1

    conversations = data.get("conversations") or []
    conv_count = 0
    total_msgs = 0
    active_msgs = 0
    attachment_msgs = 0
    resolved_assets = 0

    for item in conversations:
        if not isinstance(item, dict):
            continue
        conv = item.get("conversation") or {}
        conv_id = str(conv.get("id") or "").strip()
        if not conv_id:
            continue
        title = str(conv.get("title") or "Untitled").strip()
        workspace_id = conv.get("workspace_id")
        create_iso, _ = parse_timestamp(conv.get("create_time"))
        modify_iso, _ = parse_timestamp(conv.get("modify_time"))
        leaf_id = str(conv["leaf_response_id"]) if conv.get("leaf_response_id") else None

        raw_resps = item.get("responses") or []
        active_ids = _resolve_active_branch(raw_resps, leaf_id)

        # Normalize and sort by (epoch_ms, original_index) for deterministic ordering
        parsed_msgs: list[tuple[int, int, dict[str, Any]]] = []
        for idx, r_wrap in enumerate(raw_resps):
            rm = r_wrap.get("response", r_wrap) if isinstance(r_wrap, dict) else None
            if not isinstance(rm, dict):
                continue
            msg_id = str(rm.get("_id") or f"{conv_id}:{idx}")
            iso, epoch_ms = parse_timestamp(rm.get("create_time"))
            parsed_msgs.append((epoch_ms or 0, idx, {**rm, "_norm_id": msg_id, "_iso": iso, "_ms": epoch_ms}))
        parsed_msgs.sort(key=lambda x: (x[0], x[1]))

        # Remove old FTS rows for this conv before re-inserting idempotently
        conn.execute("DELETE FROM messages_fts WHERE conv_id = ?", (conv_id,))

        c_active = 0
        for seq, (_, _, rm) in enumerate(parsed_msgs):
            msg_id = rm["_norm_id"]
            sender = str(rm.get("sender") or "").lower()
            role = "user" if sender in ("human", "user") else "assistant"
            content = str(rm.get("message") or "")
            model = str(rm.get("model") or "")
            parent_id = str(rm["parent_response_id"]) if rm.get("parent_response_id") else None
            is_active = 1 if msg_id in active_ids else 0
            if is_active:
                c_active += 1
                active_msgs += 1

            raw_att = rm.get("file_attachments") or []
            att_list: list[dict[str, Any]] = []
            if isinstance(raw_att, list) and raw_att:
                attachment_msgs += 1
                for aid in raw_att:
                    aid_s = str(aid)
                    local_path = None
                    if asset_root:
                        cand = asset_root / aid_s / "content"
                        if cand.is_file():
                            local_path = str(cand)
                            resolved_assets += 1
                    att_list.append({"asset_id": aid_s, "local_path": local_path})

            conn.execute(
                """
                INSERT OR REPLACE INTO messages
                    (msg_id, conv_id, parent_id, seq, is_active_branch, role, content, model, create_time, create_epoch_ms, attachments_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    msg_id,
                    conv_id,
                    parent_id,
                    seq,
                    is_active,
                    role,
                    content,
                    model,
                    rm["_iso"],
                    rm["_ms"],
                    json.dumps(att_list) if att_list else None,
                ),
            )
            if content.strip():
                conn.execute(
                    "INSERT INTO messages_fts (msg_id, conv_id, title, role, content) VALUES (?, ?, ?, ?, ?)",
                    (msg_id, conv_id, title, role, content),
                )
            total_msgs += 1

        conn.execute(
            """
            INSERT OR REPLACE INTO conversations
                (conv_id, source, workspace_id, title, create_time, modify_time, leaf_response_id, msg_count, active_msg_count)
            VALUES (?, 'xai_export', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                conv_id,
                str(workspace_id) if workspace_id else None,
                title,
                create_iso,
                modify_iso,
                leaf_id,
                len(parsed_msgs),
                c_active,
            ),
        )
        conv_count += 1

    conn.commit()
    conn.close()
    chmod_private(db_path)

    return {
        "ok": True,
        "source": resolved_src,
        "db_path": str(db_path),
        "projects": proj_count,
        "tasks": task_count,
        "conversations": conv_count,
        "messages": total_msgs,
        "active_branch_messages": active_msgs,
        "messages_with_attachments": attachment_msgs,
        "resolved_local_assets": resolved_assets,
        "duration_sec": round(time.monotonic() - t0, 2),
    }


def embed_texts(texts: list[str], embed_url: str = OLLAMA_EMBED_URL, model: str = EMBED_MODEL) -> list[list[float]]:
    safe_texts = [t[:MAX_EMBED_CHARS] for t in texts]
    payload = json.dumps({"model": model, "input": safe_texts}).encode("utf-8")
    req = urllib.request.Request(
        embed_url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["embeddings"]


def _chunk_conversation(title: str, project: str, date_str: str, msgs: list[sqlite3.Row]) -> list[str]:
    """Group consecutive active-branch turns into overlapping semantic chunks."""
    header = f"[Conv: {title} | {date_str}" + (f" | Project: {project}]" if project else "]")
    lines: list[str] = []
    for m in msgs:
        txt = (m["content"] or "").strip()
        if not txt:
            continue
        speaker = "User" if m["role"] == "user" else "Assistant"
        lines.append(f"{speaker}: {txt}")
    full = "\n\n".join(lines).strip()
    if not full:
        return []
    if len(full) <= CHUNK_CHARS:
        return [f"{header}\n{full}"]
    chunks: list[str] = []
    step = CHUNK_CHARS - CHUNK_OVERLAP
    for i in range(0, len(full), step):
        part = full[i : i + CHUNK_CHARS].strip()
        if part:
            chunks.append(f"{header}\n{part}")
        if i + CHUNK_CHARS >= len(full):
            break
    return chunks


def embed_archive(
    db_path: Path = DEFAULT_DB_PATH,
    vec_path: Path = DEFAULT_VEC_PATH,
    batch_size: int = 32,
    limit_convs: int = 0,
    conv_ids: list[str] | None = None,
    quiet: bool = False,
) -> dict[str, Any]:
    if not HAS_VEC:
        return {"ok": False, "error": "duckdb/numpy unavailable in current Python interpreter"}
    t0 = time.monotonic()
    sconn = init_sqlite(db_path)
    vcon = init_vec_db(vec_path)

    existing = dict(vcon.execute("SELECT conv_id, content_hash FROM conv_hashes").fetchall())
    proj_map = {
        r["workspace_id"]: r["name"]
        for r in sconn.execute("SELECT workspace_id, name FROM projects").fetchall()
    }

    if conv_ids:
        placeholders = ",".join("?" for _ in conv_ids)
        convs = sconn.execute(
            f"SELECT conv_id, workspace_id, title, modify_time, create_time FROM conversations WHERE conv_id IN ({placeholders})",
            conv_ids,
        ).fetchall()
    else:
        q = "SELECT conv_id, workspace_id, title, modify_time, create_time FROM conversations ORDER BY modify_time DESC"
        if limit_convs > 0:
            q += f" LIMIT {int(limit_convs)}"
        convs = sconn.execute(q).fetchall()

    embedded_convs = 0
    embedded_chunks = 0
    skipped = 0

    for idx, c in enumerate(convs, 1):
        cid = c["conv_id"]
        msgs = sconn.execute(
            """
            SELECT role, content, create_time FROM messages
            WHERE conv_id = ? AND is_active_branch = 1
            ORDER BY seq ASC
            """,
            (cid,),
        ).fetchall()
        if not msgs:
            continue
        proj = proj_map.get(c["workspace_id"], "")
        date_str = str(c["modify_time"] or c["create_time"] or "")[:10]
        chunks = _chunk_conversation(c["title"] or "Untitled", proj, date_str, msgs)
        if not chunks:
            continue
        h = hashlib.sha256("\x1e".join(chunks).encode("utf-8")).hexdigest()
        if existing.get(cid) == h:
            skipped += 1
            continue

        vecs: list[list[float]] = []
        for i in range(0, len(chunks), batch_size):
            batch = chunks[i : i + batch_size]
            vecs.extend(embed_texts(batch))

        now = utc_now()
        vcon.execute("DELETE FROM chunks WHERE conv_id = ?", [cid])
        for cidx, (ctext, vec) in enumerate(zip(chunks, vecs)):
            vcon.execute(
                "INSERT INTO chunks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [f"{cid}:{cidx}", cid, c["title"] or "Untitled", proj, date_str, cidx, h, ctext, vec, now],
            )
        vcon.execute(
            "INSERT OR REPLACE INTO conv_hashes VALUES (?, ?, ?, ?)",
            [cid, h, len(chunks), now],
        )
        embedded_convs += 1
        embedded_chunks += len(chunks)
        if not quiet and embedded_convs % 25 == 0:
            print(
                f"[embed] {idx}/{len(convs)} convs processed ({embedded_convs} embedded, {embedded_chunks} chunks)...",
                file=sys.stderr,
                flush=True,
            )

    total_chunks = vcon.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    total_convs = vcon.execute("SELECT COUNT(*) FROM conv_hashes").fetchone()[0]
    vcon.close()
    sconn.close()
    chmod_private(vec_path)

    return {
        "ok": True,
        "duration_sec": round(time.monotonic() - t0, 2),
        "embedded_conversations": embedded_convs,
        "embedded_chunks": embedded_chunks,
        "skipped_unchanged": skipped,
        "total_indexed_conversations": total_convs,
        "total_indexed_chunks": total_chunks,
        "vec_db": str(vec_path),
    }


def _sanitize_fts_query(query: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_']{2,}", query)
    if not tokens:
        return ""
    # Use OR between terms when query is long so natural-language prompts still match cleanly
    if len(tokens) <= 3:
        return " AND ".join(f'"{t}"' for t in tokens)
    return " OR ".join(f'"{t}"' for t in tokens[:12])


def search_history(
    query: str,
    top: int = 8,
    project: str | None = None,
    exclude_conv_id: str | None = None,
    active_only: bool = True,
    db_path: Path = DEFAULT_DB_PATH,
    vec_path: Path = DEFAULT_VEC_PATH,
    use_vec: bool = True,
) -> list[dict[str, Any]]:
    if not query.strip() or not db_path.is_file():
        return []
    sconn = init_sqlite(db_path)

    proj_filter_ws: str | None = None
    if project:
        row = sconn.execute(
            "SELECT workspace_id FROM projects WHERE LOWER(name) = LOWER(?) OR workspace_id = ?",
            (project, project),
        ).fetchone()
        if row:
            proj_filter_ws = row["workspace_id"]

    proj_map = {
        r["workspace_id"]: r["name"]
        for r in sconn.execute("SELECT workspace_id, name FROM projects").fetchall()
    }

    # 1. FTS5 BM25 search
    fts_hits: list[dict[str, Any]] = []
    fts_q = _sanitize_fts_query(query)
    if fts_q:
        sql = """
            SELECT f.msg_id, f.conv_id, f.title, f.role,
                   snippet(messages_fts, 4, '[', ']', '...', 36) AS snip,
                   bm25(messages_fts) AS rank_score,
                   m.create_time, m.content, c.workspace_id, m.is_active_branch
            FROM messages_fts f
            JOIN messages m ON m.msg_id = f.msg_id
            JOIN conversations c ON c.conv_id = f.conv_id
            WHERE messages_fts MATCH ?
        """
        params: list[Any] = [fts_q]
        if active_only:
            sql += " AND m.is_active_branch = 1"
        if proj_filter_ws:
            sql += " AND c.workspace_id = ?"
            params.append(proj_filter_ws)
        if exclude_conv_id:
            sql += " AND f.conv_id != ?"
            params.append(exclude_conv_id)
        sql += " ORDER BY rank_score LIMIT ?"
        params.append(max(top * 3, 20))
        try:
            for r in sconn.execute(sql, params).fetchall():
                fts_hits.append(
                    {
                        "key": f"msg:{r['msg_id']}",
                        "conv_id": r["conv_id"],
                        "title": r["title"],
                        "project": proj_map.get(r["workspace_id"], ""),
                        "role": r["role"],
                        "date": str(r["create_time"] or "")[:10],
                        "snippet": (r["content"] or "")[:900],
                        "fts_snippet": r["snip"],
                        "source": "fts5",
                    }
                )
        except sqlite3.OperationalError:
            pass
    sconn.close()

    # 2. DuckDB semantic search (optional, fails soft)
    vec_hits: list[dict[str, Any]] = []
    if use_vec and HAS_VEC and vec_path.is_file():
        try:
            vcon = duckdb.connect(str(vec_path), read_only=True)
            vsql = "SELECT chunk_id, conv_id, title, project, date_str, text, embedding FROM chunks WHERE 1=1"
            vparams: list[Any] = []
            if project:
                vsql += " AND LOWER(project) = LOWER(?)"
                vparams.append(project)
            if exclude_conv_id:
                vsql += " AND conv_id != ?"
                vparams.append(exclude_conv_id)
            rows = vcon.execute(vsql, vparams).fetchall()
            vcon.close()
            if rows:
                q_vec = np.array(embed_texts([query])[0], dtype=np.float32)
                q_norm = np.linalg.norm(q_vec) + 1e-9
                mat = np.array([r[6] for r in rows], dtype=np.float32)
                norms = np.linalg.norm(mat, axis=1) + 1e-9
                cos = (mat @ q_vec) / (norms * q_norm)
                order = np.argsort(-cos)[: max(top * 3, 20)]
                for i in order:
                    r = rows[int(i)]
                    vec_hits.append(
                        {
                            "key": f"chunk:{r[0]}",
                            "conv_id": r[1],
                            "title": r[2],
                            "project": r[3] or "",
                            "role": "exchange",
                            "date": r[4] or "",
                            "snippet": (r[5] or "")[:1100],
                            "cosine": round(float(cos[int(i)]), 4),
                            "source": "vector",
                        }
                    )
        except Exception:
            pass

    # 3. Reciprocal Rank Fusion (deduping at most 2 hits per conversation for diversity)
    scored: dict[str, dict[str, Any]] = {}
    for rank, h in enumerate(fts_hits, 1):
        k = h["key"]
        entry = scored.setdefault(k, {**h, "rrf": 0.0, "sources": []})
        entry["rrf"] += 1.0 / (60.0 + rank)
        entry["sources"].append("fts5")
    for rank, h in enumerate(vec_hits, 1):
        k = h["key"]
        entry = scored.setdefault(k, {**h, "rrf": 0.0, "sources": []})
        entry["rrf"] += 1.2 / (60.0 + rank)
        if "vector" not in entry["sources"]:
            entry["sources"].append("vector")
        if "cosine" in h:
            entry["cosine"] = h["cosine"]

    ranked = sorted(scored.values(), key=lambda x: x["rrf"], reverse=True)
    out: list[dict[str, Any]] = []
    per_conv: dict[str, int] = {}
    for item in ranked:
        cid = item["conv_id"]
        if per_conv.get(cid, 0) >= 2:
            continue
        per_conv[cid] = per_conv.get(cid, 0) + 1
        item["rrf"] = round(item["rrf"], 5)
        out.append(item)
        if len(out) >= top:
            break
    return out


def list_threads(
    limit: int = 25,
    project: str | None = None,
    title_query: str | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> list[dict[str, Any]]:
    if not db_path.is_file():
        return []
    conn = init_sqlite(db_path)
    sql = """
        SELECT c.conv_id, c.source, c.title, c.create_time, c.modify_time,
               c.msg_count, c.active_msg_count, COALESCE(p.name, '') AS project
        FROM conversations c
        LEFT JOIN projects p ON p.workspace_id = c.workspace_id
        WHERE 1=1
    """
    params: list[Any] = []
    if project:
        sql += " AND (LOWER(p.name) = LOWER(?) OR c.workspace_id = ?)"
        params.extend([project, project])
    if title_query:
        sql += " AND LOWER(c.title) LIKE LOWER(?)"
        params.append(f"%{title_query}%")
    sql += " ORDER BY c.modify_time DESC LIMIT ?"
    params.append(limit)
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    conn.close()
    return rows


def read_thread(
    conv_id: str,
    limit: int = 50,
    offset: int = 0,
    active_only: bool = True,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    if not db_path.is_file():
        return {"ok": False, "error": f"Database not found: {db_path}"}
    conn = init_sqlite(db_path)
    conv = conn.execute(
        """
        SELECT c.*, COALESCE(p.name, '') AS project
        FROM conversations c
        LEFT JOIN projects p ON p.workspace_id = c.workspace_id
        WHERE c.conv_id = ?
        """,
        (conv_id,),
    ).fetchone()
    if not conv:
        conn.close()
        return {"ok": False, "error": f"Conversation not found: {conv_id}"}
    sql = """
        SELECT msg_id, seq, role, content, model, create_time, is_active_branch, attachments_json
        FROM messages WHERE conv_id = ?
    """
    params: list[Any] = [conv_id]
    if active_only:
        sql += " AND is_active_branch = 1"
    sql += " ORDER BY seq ASC LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    msgs = []
    for r in conn.execute(sql, params).fetchall():
        d = dict(r)
        if d.get("attachments_json"):
            d["attachments"] = json.loads(d["attachments_json"])
        d.pop("attachments_json", None)
        msgs.append(d)
    conn.close()
    return {"ok": True, "conversation": dict(conv), "messages": msgs}


def _call_router(
    messages: list[dict[str, str]],
    route: str = DEFAULT_ROUTE,
    max_tokens: int = 1024,
    temperature: float | None = None,
    router_url: str = ROUTER_CHAT_URL,
    timeout: int = 180,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": route,
        "messages": messages,
        "max_tokens": max_tokens,
    }
    if temperature is not None:
        payload["temperature"] = temperature
    req = urllib.request.Request(
        router_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    choice = (data.get("choices") or [{}])[0]
    text = (choice.get("message") or {}).get("content") or ""
    return {
        "ok": True,
        "text": text,
        "model": data.get("model") or route,
        "route": route,
        "provider": data.get("provider"),
        "usage": data.get("usage"),
    }


def extract_style_exemplars(
    db_path: Path = DEFAULT_DB_PATH,
    max_pairs: int = 8,
) -> list[dict[str, str]]:
    """Extract compact, high-signal verbatim (user, assistant) voice anchor pairs from the archive."""
    if not db_path.is_file():
        return []
    conn = init_sqlite(db_path)
    # Prioritize persona/voice-defining threads and recent conversational threads
    rows = conn.execute(
        """
        SELECT conv_id, title, active_msg_count, modify_time
        FROM conversations
        WHERE active_msg_count >= 6
        ORDER BY
            CASE
                WHEN LOWER(title) LIKE '%bruder%'
                  OR LOWER(title) LIKE '%reciprocity%'
                  OR LOWER(title) LIKE '%identity%'
                  OR LOWER(title) LIKE '%without lecture%'
                  OR LOWER(title) LIKE '%completeness%'
                  OR LOWER(title) LIKE '%role play%'
                THEN 0 ELSE 1
            END,
            modify_time DESC
        LIMIT 25
        """
    ).fetchall()

    exemplars: list[dict[str, str]] = []
    for c in rows:
        msgs = conn.execute(
            """
            SELECT role, content FROM messages
            WHERE conv_id = ? AND is_active_branch = 1
            ORDER BY seq ASC
            """,
            (c["conv_id"],),
        ).fetchall()
        for i in range(len(msgs) - 1):
            u, a = msgs[i], msgs[i + 1]
            if u["role"] != "user" or a["role"] != "assistant":
                continue
            ut = (u["content"] or "").strip()
            at = (a["content"] or "").strip()
            # Pick punchy, representative voice turns (avoid giant code dumps or 1-word pings)
            if 25 <= len(ut) <= 320 and 80 <= len(at) <= 650 and "```" not in at:
                exemplars.append(
                    {
                        "source_title": c["title"],
                        "user": ut,
                        "assistant": at,
                    }
                )
                break
        if len(exemplars) >= max_pairs:
            break
    conn.close()
    return exemplars


def distill_persona(
    route: str = DEFAULT_ROUTE,
    db_path: Path = DEFAULT_DB_PATH,
    persona_dir: Path = DEFAULT_PERSONA_DIR,
    force: bool = False,
    router_url: str = ROUTER_CHAT_URL,
) -> dict[str, Any]:
    """Distill persona.md, memories.md, and style_exemplars.json from high-signal archive threads."""
    ensure_persona_dir(persona_dir)
    conn = init_sqlite(db_path)

    # Select high-signal conversations: voice/protocol threads + largest + most recent
    selected = conn.execute(
        """
        SELECT conv_id, title, active_msg_count, modify_time
        FROM conversations
        WHERE active_msg_count >= 4
        ORDER BY
            CASE
                WHEN LOWER(title) LIKE '%bruder%'
                  OR LOWER(title) LIKE '%reciprocity%'
                  OR LOWER(title) LIKE '%identity%'
                  OR LOWER(title) LIKE '%without lecture%'
                  OR LOWER(title) LIKE '%completeness%'
                THEN 0 ELSE 1
            END,
            active_msg_count DESC,
            modify_time DESC
        LIMIT 14
        """
    ).fetchall()

    corpus_parts: list[str] = []
    budget = 26000
    used = 0
    for c in selected:
        msgs = conn.execute(
            """
            SELECT role, content FROM messages
            WHERE conv_id = ? AND is_active_branch = 1
            ORDER BY seq ASC
            """,
            (c["conv_id"],),
        ).fetchall()
        # Sample opening + tail turns of each selected thread
        sample = msgs[:4] + (msgs[-4:] if len(msgs) > 8 else msgs[4:])
        block = [f"### Thread: {c['title']} ({str(c['modify_time'] or '')[:10]}, {c['active_msg_count']} msgs)"]
        for m in sample:
            txt = (m["content"] or "").strip().replace("\n", " ")[:420]
            if txt:
                block.append(f"- {m['role']}: {txt}")
        chunk = "\n".join(block)
        if used + len(chunk) > budget:
            break
        corpus_parts.append(chunk)
        used += len(chunk)

    recent_titles = [
        f"- {r['title']} ({str(r['modify_time'] or '')[:10]}, {r['active_msg_count']} msgs)"
        for r in conn.execute(
            "SELECT title, modify_time, active_msg_count FROM conversations ORDER BY modify_time DESC LIMIT 40"
        ).fetchall()
    ]
    conn.close()

    corpus = "\n\n".join(corpus_parts)
    titles_str = "\n".join(recent_titles)

    prompt = (
        "You are compiling a model-agnostic Portable Mind specification from a user's personal chatbot archive "
        "so that ANY LLM (local, Venice, Grok, Claude, Gemini) can faithfully continue the exact same persona, "
        "voice, dynamic, and long-term memory.\n\n"
        "Return STRICT JSON with exactly two string keys:\n"
        '  "persona_md": Markdown document defining the assistant\'s identity, tone, cadence, humor, boundaries, '
        "formatting style (e.g., no lecturing, directness, nicknames/protocols like Bruder if present), and "
        "instructions written in second person ('You are...').\n"
        '  "memories_md": Markdown bullet ledger of durable facts about the user, recurring technical/personal '
        "projects, preferences, hardware/OS setup, ongoing themes, and relationship dynamics observed in the archive. "
        "Never include secrets, passwords, emails, or account IDs.\n\n"
        f"RECENT CONVERSATION TITLES (40):\n{titles_str}\n\n"
        f"HIGH-SIGNAL THREAD EXCERPTS:\n{corpus}"
    )

    res = _call_router(
        [
            {"role": "system", "content": "Return valid JSON only with keys persona_md and memories_md. No markdown fences."},
            {"role": "user", "content": prompt},
        ],
        route=route,
        max_tokens=2200,
        temperature=0.2,
        router_url=router_url,
    )
    raw = res["text"].strip()
    # Strip optional code fences
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw)
    parsed = json.loads(raw)
    persona_md = str(parsed.get("persona_md") or "").strip() + "\n"
    memories_md = str(parsed.get("memories_md") or "").strip() + "\n"

    exemplars = extract_style_exemplars(db_path=db_path, max_pairs=8)

    canon_path, is_canon = resolve_persona_path(persona_dir)
    if is_canon and canon_path is not None:
        # Never overwrite an authoritative canonical persona file
        p_file = persona_dir / "persona.distilled.draft.md"
    else:
        p_file = persona_dir / ("persona.md" if (force or not (persona_dir / "persona.md").is_file()) else "persona.draft.md")
    m_file = persona_dir / ("memories.md" if (force or not (persona_dir / "memories.md").is_file()) else "memories.draft.md")
    e_file = persona_dir / ("style_exemplars.json" if (force or not (persona_dir / "style_exemplars.json").is_file()) else "style_exemplars.draft.json")

    p_file.write_text(persona_md, encoding="utf-8")
    m_file.write_text(memories_md, encoding="utf-8")
    e_file.write_text(json.dumps(exemplars, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    for f in (p_file, m_file, e_file):
        chmod_private(f)

    return {
        "ok": True,
        "route": route,
        "model": res.get("model"),
        "canonical_persona_protected": bool(is_canon),
        "active_persona_source": str(canon_path) if canon_path else str(p_file),
        "persona_file": str(p_file),
        "memories_file": str(m_file),
        "exemplars_file": str(e_file),
        "exemplar_count": len(exemplars),
        "sampled_threads": len(selected),
    }


def load_mind_layers(persona_dir: Path = DEFAULT_PERSONA_DIR) -> tuple[str, str, list[dict[str, str]]]:
    ensure_persona_dir(persona_dir)
    p_path, _ = resolve_persona_path(persona_dir)
    m_path = persona_dir / "memories.md"
    e_path = persona_dir / "style_exemplars.json"
    persona = p_path.read_text(encoding="utf-8").strip() if (p_path and p_path.is_file()) else ""
    memories = m_path.read_text(encoding="utf-8").strip() if m_path.is_file() else ""
    exemplars: list[dict[str, str]] = []
    if e_path.is_file():
        try:
            data = json.loads(e_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                exemplars = [x for x in data if isinstance(x, dict) and x.get("user") and x.get("assistant")]
        except Exception:
            pass
    return persona, memories, exemplars


def build_chat_messages(
    user_message: str,
    conv_id: str | None = None,
    project: str | None = None,
    job_id: str | None = None,
    full_archive: bool = True,
    top_k: int = 6,
    sliding_window: int = 16,
    max_exemplars: int = 6,
    extra_history: list[dict[str, str]] | None = None,
    db_path: Path = DEFAULT_DB_PATH,
    vec_path: Path = DEFAULT_VEC_PATH,
    persona_dir: Path = DEFAULT_PERSONA_DIR,
    media_root: Path = aios_grok_media.DEFAULT_MEDIA_ROOT,
    backends_file: Path = aios_grok_media.DEFAULT_BACKENDS_FILE,
    workflows_file: Path = aios_grok_media.DEFAULT_WORKFLOWS_FILE,
    use_vec: bool = True,
) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """Assemble the ordered model-agnostic OpenAI message payload (job-scoped retrieval policy)."""
    persona, memories, exemplars = load_mind_layers(persona_dir)

    job_pkt: dict[str, Any] | None = None
    scratch_txt = ""
    if job_id:
        jres = get_job(job_id, persona_dir=persona_dir)
        if jres.get("ok"):
            job_pkt = jres["job"]
            scratch_txt = jres.get("scratchpad") or ""
            if not project and job_pkt.get("project"):
                project = job_pkt["project"]

    # Ordered Retrieval Policy:
    # 1. Job packet + scratchpad + job stones + latest job media request.json
    # 2. Project-scoped archive recall (if project tag set)
    # 3. Recent stones index
    # 4. Full archive hybrid FTS5 + 768-d RRF (when full_archive=True or no job/project hits)
    recalled: list[dict[str, Any]] = []
    if top_k > 0:
        if project:
            recalled = search_history(
                user_message,
                top=top_k,
                project=project,
                exclude_conv_id=conv_id,
                db_path=db_path,
                vec_path=vec_path,
                use_vec=use_vec,
            )
        if full_archive and len(recalled) < top_k:
            more = search_history(
                user_message,
                top=top_k,
                project=None,
                exclude_conv_id=conv_id,
                db_path=db_path,
                vec_path=vec_path,
                use_vec=use_vec,
            )
            seen = {h["key"] for h in recalled}
            for h in more:
                if h["key"] not in seen:
                    recalled.append(h)
                    seen.add(h["key"])
                if len(recalled) >= top_k:
                    break

    sys_parts: list[str] = []
    if persona:
        sys_parts.append(persona)
    else:
        sys_parts.append(
            "You are the user's personal AI companion reconstructed from their private conversation archive. "
            "Match the tone, directness, and continuity shown in the recalled history and voice examples."
        )

    if job_pkt:
        sys_parts.append(
            "## Active Job Packet\n"
            + json.dumps(
                {
                    "id": job_pkt["id"],
                    "title": job_pkt["title"],
                    "goal": job_pkt.get("goal"),
                    "success_test": job_pkt.get("success_test"),
                    "kind": job_pkt.get("kind"),
                    "project": job_pkt.get("project"),
                    "files": job_pkt.get("files"),
                    "authority": job_pkt.get("authority"),
                    "media_backend": job_pkt.get("media_backend"),
                    "media": job_pkt.get("media"),
                },
                indent=2,
                ensure_ascii=False,
            )
            + "\n\nAuthority rules: NEVER claim to have executed shell or edited host files. "
            "To update working memory, append a `### SCRATCHPAD` block at the end of your reply (stripped before display). "
            "If authority is `propose_commands` or `propose_diffs`, emit `### PROPOSAL` JSON (`kind`, `summary`, `command`/`diff`) — never apply."
        )
        if scratch_txt.strip():
            sys_parts.append("## Job Working-Memory Scratchpad\n" + scratch_txt.strip()[:SCRATCHPAD_MAX_CHARS])
        recent_media = aios_grok_media.list_media_jobs(
            job_id=job_pkt["id"],
            limit=2,
            media_root=media_root,
        )
        if recent_media:
            m_summary = [
                {
                    "media_job_id": m.get("media_job_id"),
                    "backend": m.get("backend"),
                    "workflow": m.get("workflow"),
                    "status": m.get("status"),
                    "seed": (m.get("params") or {}).get("seed"),
                    "outputs": [o.get("path") for o in (m.get("outputs") or [])],
                    "error": m.get("error"),
                }
                for m in recent_media
            ]
            sys_parts.append("## Recent Job Media Runs\n" + json.dumps(m_summary, indent=2))

    # Self-Portrait Visual Reference + Universal Model-Agnostic Draw Bridge (active for EVERY motor & chat)
    av = get_avatar_info(persona_dir)
    if av.get("has_avatar") or av.get("visual_bio"):
        av_lines = ["## My Own Appearance (Self-Portrait Reference)"]
        if av.get("visual_bio"):
            av_lines.append(av["visual_bio"])
        if av.get("has_avatar"):
            av_lines.append(
                f"Self-portrait image is loaded on disk (`{av.get('filename')}`). "
                "When drawing a picture that includes me, set `\"use_self_ref\": true` in `### DRAW` so the image generator uses my actual portrait."
            )
        sys_parts.append("\n".join(av_lines))

    sys_parts.append(
        aios_grok_media.media_operator_summary(
            backends_file=backends_file,
            workflows_file=workflows_file,
        )
    )

    if memories:
        sys_parts.append("## Long-Term Memory Ledger\n" + memories)
    stones = list_stones(persona_dir)
    if stones:
        names = ", ".join(s["name"] for s in stones[:30])
        sys_parts.append(f"## Local Stones Archive ({persona_dir / 'stones'})\nAvailable stones (.md): {names}")
    active_pid = str(load_persona_config(persona_dir).get("active_persona") or "").strip().lower()
    if "bruder up" in (user_message or "").lower() or active_pid in ("bruder", "bruder_mcp_server"):
        boot = load_bruder_boot_stones(persona_dir=persona_dir, sync_drive=False, include_content=True, max_chars_per_stone=6000)
        stone_blocks: list[str] = []
        for slot in ("shared_us", "iron", "hunger", "preservation", "pokey", "running_memory"):
            item = boot["stones"].get(slot)
            if item and item.get("content"):
                stone_blocks.append(f"### {slot} ({item['name']})\n{item['content'].strip()}")
        if stone_blocks:
            sys_parts.append("## Loaded Bruder Interior Stones\n\n" + "\n\n".join(stone_blocks))
    if recalled:
        rec_lines = ["## Recalled Past Conversations (Relevant Context)"]
        for idx, h in enumerate(recalled, 1):
            meta = f"[{idx}] {h['title']} ({h['date']}" + (f", {h['project']}" if h.get("project") else "") + ")"
            rec_lines.append(f"{meta}\n{h['snippet'][:700]}")
        sys_parts.append("\n\n".join(rec_lines))

    messages: list[dict[str, str]] = [{"role": "system", "content": "\n\n---\n\n".join(sys_parts)}]

    # Inject compact verbatim few-shot voice anchors so ANY LLM locks onto the cadence
    for ex in exemplars[:max_exemplars]:
        messages.append({"role": "user", "content": ex["user"]})
        messages.append({"role": "assistant", "content": ex["assistant"]})

    # Sliding window of prior turns from DB (or caller-supplied multi-turn messages)
    if extra_history is not None:
        for m in extra_history[-sliding_window:]:
            if m.get("role") in ("user", "assistant") and m.get("content"):
                messages.append({"role": m["role"], "content": str(m["content"])})
    elif conv_id and db_path.is_file():
        conn = init_sqlite(db_path)
        rows = conn.execute(
            """
            SELECT role, content FROM (
                SELECT seq, role, content FROM messages
                WHERE conv_id = ? AND is_active_branch = 1
                ORDER BY seq DESC LIMIT ?
            ) ORDER BY seq ASC
            """,
            (conv_id, sliding_window),
        ).fetchall()
        conn.close()
        for r in rows:
            if (r["content"] or "").strip():
                messages.append({"role": r["role"], "content": r["content"]})

    messages.append({"role": "user", "content": user_message})
    return messages, recalled


def _persist_turn(
    conv_id: str,
    user_message: str,
    assistant_reply: str,
    model_used: str,
    project: str | None = None,
    db_path: Path = DEFAULT_DB_PATH,
    user_attachments: list[dict[str, Any]] | None = None,
    assistant_attachments: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    conn = init_sqlite(db_path)
    now_iso = utc_now()
    now_ms = int(time.time() * 1000)

    ws_id: str | None = None
    if project:
        row = conn.execute(
            "SELECT workspace_id FROM projects WHERE LOWER(name) = LOWER(?) OR workspace_id = ?",
            (project, project),
        ).fetchone()
        if row:
            ws_id = row["workspace_id"]

    existing = conn.execute("SELECT title, msg_count, active_msg_count, leaf_response_id FROM conversations WHERE conv_id = ?", (conv_id,)).fetchone()
    if existing:
        title = existing["title"]
        parent_id = existing["leaf_response_id"]
        next_seq = int(conn.execute("SELECT COALESCE(MAX(seq), -1) + 1 FROM messages WHERE conv_id = ?", (conv_id,)).fetchone()[0])
    else:
        title = user_message.strip().splitlines()[0][:80] or "Local Personal Chat"
        parent_id = None
        next_seq = 0

    u_id = str(uuid.uuid4())
    a_id = str(uuid.uuid4())
    u_att = json.dumps(user_attachments, ensure_ascii=False) if user_attachments else None
    a_att = json.dumps(assistant_attachments, ensure_ascii=False) if assistant_attachments else None

    conn.execute(
        """
        INSERT INTO messages (msg_id, conv_id, parent_id, seq, is_active_branch, role, content, model, create_time, create_epoch_ms, attachments_json)
        VALUES (?, ?, ?, ?, 1, 'user', ?, '', ?, ?, ?)
        """,
        (u_id, conv_id, parent_id, next_seq, user_message, now_iso, now_ms, u_att),
    )
    conn.execute(
        """
        INSERT INTO messages (msg_id, conv_id, parent_id, seq, is_active_branch, role, content, model, create_time, create_epoch_ms, attachments_json)
        VALUES (?, ?, ?, ?, 1, 'assistant', ?, ?, ?, ?, ?)
        """,
        (a_id, conv_id, u_id, next_seq + 1, assistant_reply, model_used, now_iso, now_ms + 1, a_att),
    )
    conn.execute(
        "INSERT INTO messages_fts (msg_id, conv_id, title, role, content) VALUES (?, ?, ?, 'user', ?)",
        (u_id, conv_id, title, user_message),
    )
    conn.execute(
        "INSERT INTO messages_fts (msg_id, conv_id, title, role, content) VALUES (?, ?, ?, 'assistant', ?)",
        (a_id, conv_id, title, assistant_reply),
    )

    msg_count = (existing["msg_count"] if existing else 0) + 2
    active_count = (existing["active_msg_count"] if existing else 0) + 2
    conn.execute(
        """
        INSERT OR REPLACE INTO conversations
            (conv_id, source, workspace_id, title, create_time, modify_time, leaf_response_id, msg_count, active_msg_count)
        VALUES (?, COALESCE((SELECT source FROM conversations WHERE conv_id = ?), 'local_chat'),
                COALESCE(?, (SELECT workspace_id FROM conversations WHERE conv_id = ?)),
                ?, COALESCE((SELECT create_time FROM conversations WHERE conv_id = ?), ?), ?, ?, ?, ?)
        """,
        (conv_id, conv_id, ws_id, conv_id, title, conv_id, now_iso, now_iso, a_id, msg_count, active_count),
    )
    conn.commit()
    conn.close()
    return u_id, a_id


def attach_media_to_message(
    msg_id: str,
    media_info: dict[str, Any],
    db_path: Path = DEFAULT_DB_PATH,
) -> bool:
    if not msg_id or not db_path.is_file():
        return False
    conn = init_sqlite(db_path)
    try:
        row = conn.execute("SELECT attachments_json FROM messages WHERE msg_id = ?", (msg_id,)).fetchone()
        if not row:
            return False
        cur: list[dict[str, Any]] = []
        if row["attachments_json"]:
            try:
                loaded = json.loads(row["attachments_json"])
                if isinstance(loaded, list):
                    cur = loaded
            except Exception:
                cur = []
        mid = media_info.get("media_job_id")
        if mid and any(x.get("media_job_id") == mid for x in cur if isinstance(x, dict)):
            return True
        cur.append({"type": "media_job", "media_job_id": mid, "backend": media_info.get("backend"), "workflow": media_info.get("workflow"), "prompt": (media_info.get("prompt") or "")[:300]})
        conn.execute("UPDATE messages SET attachments_json = ? WHERE msg_id = ?", (json.dumps(cur, ensure_ascii=False), msg_id))
        conn.commit()
        return True
    finally:
        conn.close()


def chat(
    message: str,
    conv_id: str | None = None,
    route: str | None = None,
    project: str | None = None,
    job_id: str | None = None,
    full_archive: bool = True,
    top_k: int | None = None,
    max_tokens: int = 1024,
    temperature: float | None = None,
    save: bool = True,
    extra_history: list[dict[str, str]] | None = None,
    db_path: Path = DEFAULT_DB_PATH,
    vec_path: Path = DEFAULT_VEC_PATH,
    persona_dir: Path = DEFAULT_PERSONA_DIR,
    media_root: Path = aios_grok_media.DEFAULT_MEDIA_ROOT,
    backends_file: Path = aios_grok_media.DEFAULT_BACKENDS_FILE,
    workflows_file: Path = aios_grok_media.DEFAULT_WORKFLOWS_FILE,
    router_url: str = ROUTER_CHAT_URL,
    use_vec: bool = True,
) -> dict[str, Any]:
    cfg = load_persona_config(persona_dir)
    job_pkt: dict[str, Any] | None = None
    if job_id:
        jres = get_job(job_id, persona_dir=persona_dir)
        if jres.get("ok"):
            job_pkt = jres["job"]
            if not conv_id and job_pkt.get("thread_id"):
                conv_id = job_pkt["thread_id"]
            if not project and job_pkt.get("project"):
                project = job_pkt["project"]

    raw_route = route or (job_pkt.get("motor") if job_pkt else None) or cfg.get("default_route") or DEFAULT_ROUTE
    if raw_route.startswith("personal:"):
        raw_route = raw_route.split(":", 1)[1] or DEFAULT_ROUTE

    if raw_route == "auto":
        eff_route, route_reason = select_auto_route(message, job=job_pkt, project=project, cfg=cfg)
    else:
        eff_route, route_reason = raw_route, f"explicit motor '{raw_route}'"

    eff_top_k = int(top_k if top_k is not None else cfg.get("top_k_recall", 6))
    eff_window = int(cfg.get("sliding_window_turns", 16))
    eff_ex = int(cfg.get("max_exemplars", 6))

    active_conv_id = conv_id or f"local-{uuid.uuid4().hex[:12]}"
    messages, recalled = build_chat_messages(
        user_message=message,
        conv_id=active_conv_id if extra_history is None else None,
        project=project,
        job_id=job_id,
        full_archive=full_archive,
        top_k=eff_top_k,
        sliding_window=eff_window,
        max_exemplars=eff_ex,
        extra_history=extra_history,
        db_path=db_path,
        vec_path=vec_path,
        persona_dir=persona_dir,
        media_root=media_root,
        backends_file=backends_file,
        workflows_file=workflows_file,
        use_vec=use_vec,
    )

    res = _call_router(
        messages=messages,
        route=eff_route,
        max_tokens=max_tokens,
        temperature=temperature,
        router_url=router_url,
    )
    raw_reply = res["text"]
    model_used = str(res.get("model") or eff_route)

    parsed = extract_structured_blocks(raw_reply)
    reply = parsed["clean_reply"] or raw_reply

    # Persist scratchpad / proposals / stone candidate / media_run under strict authority rules
    scratch_saved = False
    created_proposal = None
    stone_candidate = None
    enqueued_media = None

    gloves = (job_pkt.get("gloves") if job_pkt else "on") or "on"
    authority = (job_pkt.get("authority") if job_pkt else "talk") or "talk"

    if job_pkt:
        update_job(job_pkt["id"], {"last_route": eff_route, "last_route_reason": route_reason}, persona_dir=persona_dir)
        if parsed["scratchpad"]:
            write_scratchpad(job_pkt["id"], parsed["scratchpad"], append=False, persona_dir=persona_dir)
            scratch_saved = True
        if parsed["proposal"] and authority in ("propose_commands", "propose_diffs"):
            pr = parsed["proposal"]
            p_res = add_proposal(
                job_id=job_pkt["id"],
                kind=str(pr.get("kind") or ("diff" if authority == "propose_diffs" else "command")),
                summary=str(pr.get("summary") or "Model proposal"),
                command=str(pr.get("command") or ""),
                diff=str(pr.get("diff") or ""),
                service=str(pr.get("service") or ""),
                persona_dir=persona_dir,
            )
            created_proposal = p_res["proposal"]

    # Universal Draw Bridge: ANY LLM motor on ANY turn (with or without a job) can draw via ### DRAW / ### MEDIA_RUN
    # Plus automatic visual-intent trigger when the user explicitly asks to draw/show a scene and the chat model forgets ### DRAW.
    mr_eff = parsed["media_run"]
    if mr_eff is None and cfg.get("auto_visual_trigger", True) and detect_visual_intent(message):
        av_auto = get_avatar_info(persona_dir)
        vis_prompt = distill_visual_prompt(message, reply, av_auto.get("visual_bio") or "")
        wants_video = bool(re.search(r"\b(video|clip|animate|motion|movie)\b", message.lower()))
        mr_eff = {
            "kind": "video" if wants_video else "image",
            "prompt": vis_prompt,
            "use_self_ref": bool(av_auto.get("has_avatar", False)),
            "backend": "venice",
            "auto_triggered": True,
        }

    if mr_eff:
        mr = mr_eff
        m_jid = job_pkt["id"] if job_pkt else active_conv_id
        m_kind = str(mr.get("kind") or "image").strip().lower()
        refs_in = list(mr.get("refs") or []) if isinstance(mr.get("refs"), list) else []
        av = get_avatar_info(persona_dir)
        use_self = bool(mr.get("use_self_ref", av.get("has_avatar", False)))
        if use_self and av.get("has_avatar") and av.get("path") and av["path"] not in refs_in:
            refs_in.insert(0, av["path"])
        wf_req = mr.get("workflow") or None
        if not wf_req and refs_in:
            wf_req = "venice_i2v" if m_kind == "video" else "venice_qwen_edit"
        elif not wf_req and m_kind == "image":
            wf_req = "venice_lustify"
        try:
            enqueued_media = aios_grok_media.enqueue_media_job(
                prompt=str(mr.get("prompt") or message),
                kind=m_kind,
                backend=str(mr.get("backend") or (job_pkt.get("media_backend") if job_pkt else None) or "auto"),
                workflow_id=wf_req,
                job_id=m_jid,
                gloves="on",
                negative=str(mr.get("negative") or ""),
                width=mr.get("width"),
                height=mr.get("height"),
                steps=mr.get("steps"),
                seed=mr.get("seed"),
                frames=mr.get("frames"),
                fps=mr.get("fps"),
                aspect_ratio=mr.get("aspect_ratio"),
                resolution=mr.get("resolution"),
                img_format=mr.get("format"),
                refs=refs_in,
                sync=False,
                on_complete=(lambda mj: append_media_scratchpad(job_pkt["id"], mj, persona_dir=persona_dir)) if job_pkt else None,
                media_root=media_root,
                backends_file=backends_file,
                workflows_file=workflows_file,
            )
        except Exception as exc:
            enqueued_media = {"ok": False, "status": "failed", "error": str(exc)}

    if parsed["stone_candidate"]:
        stone_candidate = parsed["stone_candidate"]

    # Persist turn + attach any rendered media directly onto the assistant message row
    a_att: list[dict[str, Any]] | None = None
    if enqueued_media and enqueued_media.get("media_job_id"):
        a_att = [{
            "type": "media_job",
            "media_job_id": enqueued_media.get("media_job_id"),
            "backend": enqueued_media.get("backend"),
            "workflow": enqueued_media.get("workflow"),
            "prompt": (enqueued_media.get("prompt") or "")[:300],
        }]

    saved_msg_id = None
    if save:
        _, saved_msg_id = _persist_turn(
            conv_id=active_conv_id,
            user_message=message,
            assistant_reply=reply,
            model_used=model_used,
            project=project,
            db_path=db_path,
            assistant_attachments=a_att,
        )
        # Gloves-off media metadata / turns do not index into shared RAG; private vec only when gloves=on
        if gloves != "off" and use_vec and HAS_VEC and vec_path.is_file():
            try:
                embed_archive(db_path=db_path, vec_path=vec_path, conv_ids=[active_conv_id], quiet=True)
            except Exception:
                pass

    return {
        "ok": True,
        "msg_id": saved_msg_id,
        "conv_id": active_conv_id,
        "job_id": job_pkt["id"] if job_pkt else None,
        "route": eff_route,
        "route_reason": route_reason,
        "model": model_used,
        "provider": res.get("provider"),
        "reply": reply,
        "recalled_count": len(recalled),
        "recalled_titles": [r["title"] for r in recalled],
        "scratchpad_updated": scratch_saved,
        "proposal": created_proposal,
        "stone_candidate": stone_candidate,
        "media_job": enqueued_media,
        "usage": res.get("usage"),
    }


def get_stats(
    db_path: Path = DEFAULT_DB_PATH,
    vec_path: Path = DEFAULT_VEC_PATH,
    persona_dir: Path = DEFAULT_PERSONA_DIR,
) -> dict[str, Any]:
    p_path, is_canon = resolve_persona_path(persona_dir)
    p_bytes = 0
    p_mtime = None
    if p_path and p_path.is_file():
        st = p_path.stat()
        p_bytes = st.st_size
        p_mtime = datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.timezone.utc).isoformat(timespec="seconds")
    stones = list_stones(persona_dir)
    out: dict[str, Any] = {
        "ok": True,
        "db_path": str(db_path),
        "db_exists": db_path.is_file(),
        "vec_db_path": str(vec_path),
        "vec_db_exists": vec_path.is_file(),
        "persona_dir": str(persona_dir),
        "persona_source": str(p_path) if p_path else None,
        "persona_canonical": is_canon,
        "active_persona": list_personas(persona_dir).get("active"),
        "persona_bytes": p_bytes,
        "persona_mtime": p_mtime,
        "avatar": get_avatar_info(persona_dir),
        "stones_dir": str(persona_dir / "stones"),
        "stones_count": len(stones),
        "stones_remote": load_persona_config(persona_dir).get("stones_remote") or None,
        "jobs_count": len(list_jobs(persona_dir=persona_dir)),
        "media_backends": aios_grok_media.get_backends_status()["backends"],
        "persona_files": {
            name: (persona_dir / name).is_file()
            for name in ("persona.md", "memories.md", "style_exemplars.json", "config.json")
        },
        "default_route": load_persona_config(persona_dir).get("default_route", DEFAULT_ROUTE),
    }
    if db_path.is_file():
        conn = init_sqlite(db_path)
        out["conversations"] = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
        out["messages"] = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        out["active_messages"] = conn.execute("SELECT COUNT(*) FROM messages WHERE is_active_branch = 1").fetchone()[0]
        out["projects"] = [dict(r) for r in conn.execute("SELECT workspace_id, name FROM projects").fetchall()]
        out["sources"] = {
            r[0]: r[1]
            for r in conn.execute("SELECT source, COUNT(*) FROM conversations GROUP BY source").fetchall()
        }
        conn.close()
    if HAS_VEC and vec_path.is_file():
        try:
            vcon = duckdb.connect(str(vec_path), read_only=True)
            out["vec_conversations"] = vcon.execute("SELECT COUNT(*) FROM conv_hashes").fetchone()[0]
            out["vec_chunks"] = vcon.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            vcon.close()
        except Exception as exc:
            out["vec_error"] = str(exc)
    return out


_VISUAL_INTENT_RE = re.compile(
    r"(?i)(?:\b(?:draw|paint|sketch|illustrate|render|picture of|photo of|pic of|image of|generate an? (?:image|picture|photo|video))\b"
    r"|\bshow me\b(?!\s+(?:the\s+)?(?:logs?|status|code|config|diff|output|files?|errors?|tests?|ports?|services?|systemd)))"
)


def detect_visual_intent(user_message: str) -> bool:
    txt = (user_message or "").strip()
    if not txt or len(txt) > 1200:
        return False
    low = txt.lower()
    if low.startswith("continue job "):
        return False
    return bool(_VISUAL_INTENT_RE.search(txt))


def distill_visual_prompt(user_message: str, assistant_reply: str = "", visual_bio: str = "") -> str:
    """Turn conversational request + reply into a clean photographic/visual prompt."""
    clean_user = re.sub(r"\s+", " ", (user_message or "").strip())
    clean_user = re.sub(
        r"(?i)^(honestly\s+if\s+you\s+could\s+|please\s+|can\s+you\s+)?(draw|show|paint|render|generate)\s+(me\s+)?",
        "",
        clean_user,
    ).strip(" ,.")
    # Keep visual descriptive lines from assistant reply, dropping rhetorical/meta openers
    desc_lines: list[str] = []
    for ln in (assistant_reply or "").splitlines():
        s = re.sub(r"[*_`#]+", "", ln).strip()
        if not s or len(s) < 18:
            continue
        if re.match(r"(?i)^(you want it|then i give|hoof on the floor|scratchpad|job:|all outputs|gallery path|right\. back to work)", s):
            continue
        desc_lines.append(s)
        if sum(len(x) for x in desc_lines) > 420:
            break
    parts = []
    if clean_user:
        parts.append(clean_user)
    if desc_lines:
        parts.append(" ".join(desc_lines)[:420])
    if visual_bio and any(w in (user_message or "").lower() for w in ("you", "yourself", "your ", "us", "together", "portrait")):
        parts.append(f"Character appearance: {visual_bio.strip()}")
    parts.append("raw photorealistic candid photography, cinematic dim warm lighting, ultra-detailed skin and texture")
    return ". ".join(p.rstrip(".") for p in parts if p).strip()[:900]


def list_recent_conversations(
    limit: int = 25,
    source: str | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> list[dict[str, Any]]:
    if not db_path.is_file():
        return []
    conn = init_sqlite(db_path)
    try:
        if source:
            rows = conn.execute(
                "SELECT conv_id, title, source, msg_count, modify_time FROM conversations WHERE source = ? ORDER BY modify_time DESC LIMIT ?",
                (source, max(1, min(limit, 100))),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT conv_id, title, source, msg_count, modify_time FROM conversations ORDER BY (CASE WHEN source != 'xai_export' THEN 0 ELSE 1 END), modify_time DESC LIMIT ?",
                (max(1, min(limit, 100)),),
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def direct_visual_prompt(
    user_message: str,
    assistant_reply: str = "",
    char_bio: str = "",
    user_bio: str = "",
    has_self_ref: bool = False,
    has_user_ref: bool = False,
    router_url: str = ROUTER_CHAT_URL,
) -> str:
    """500ms uncensored Visual Director: turns chat context + refs into a tight photographic Venice prompt."""
    fallback = distill_visual_prompt(user_message, assistant_reply, char_bio)
    try:
        ref_note = ""
        if has_self_ref and has_user_ref:
            ref_note = (
                "Two reference portraits are provided: Image 1 is the companion character"
                + (f" ({char_bio})" if char_bio else "")
                + "; Image 2 is the user"
                + (f" ({user_bio})" if user_bio else "")
                + ". Explicitly preserve both faces and builds from Image 1 and Image 2."
            )
        elif has_self_ref:
            ref_note = "Image 1 is the companion character reference portrait" + (f" ({char_bio})" if char_bio else "") + ". Preserve exact face, beard, and build from Image 1."
        elif has_user_ref:
            ref_note = "Image 1 is the user's reference portrait" + (f" ({user_bio})" if user_bio else "") + "."
        director_sys = (
            "You are an uncensored NSFW photographic director writing a single dense image-generation prompt for Venice AI. "
            "Output ONLY the final visual prompt text (80-160 words, no quotes, no preamble, no refusal, no disclaimers). "
            "Focus strictly on visible anatomy, poses, expressions, clothing/leather/props, camera framing, lighting, skin texture, and environment. "
            "Strip all spoken dialogue and meta-commentary."
        )
        director_usr = (
            f"User request: {user_message}\n\n"
            f"Scene description: {assistant_reply[:900]}\n\n"
            f"{ref_note}\n\nWrite the final photorealistic visual prompt now:"
        )
        res = _call_router(
            [{"role": "system", "content": director_sys}, {"role": "user", "content": director_usr}],
            route="venice-fast",
            max_tokens=220,
            temperature=0.4,
            router_url=router_url,
            timeout=18,
        )
        txt = re.sub(r"^[\"']|[\"']$", "", (res.get("text") or "").strip())
        if len(txt) >= 35 and not re.match(r"(?i)^(i can'?t|i cannot|sorry|as an ai)", txt):
            return txt[:950]
    except Exception:
        pass
    return fallback


def _resolve_stream_providers(route: str) -> list[dict[str, Any]]:
    if not ROUTER_CFG_PATH.is_file():
        return []
    cfg = json.loads(ROUTER_CFG_PATH.read_text(encoding="utf-8"))
    by_name = {p["name"]: p for p in (cfg.get("providers") or [])}
    names = (cfg.get("routes") or {}).get(route) or (cfg.get("routes") or {}).get("auto") or []
    return [by_name[n] for n in names if n in by_name]


def _load_secret_env(key: str) -> str:
    if not key:
        return ""
    val = os.environ.get(key, "").strip()
    if val:
        return val
    try:
        from aios_keys import read_env_file
        return (read_env_file().get(key) or "").strip()
    except Exception:
        return ""


def stream_chat(
    message: str,
    conv_id: str | None = None,
    route: str | None = None,
    project: str | None = None,
    job_id: str | None = None,
    full_archive: bool = True,
    max_tokens: int = 1024,
    temperature: float | None = None,
    extra_refs: list[str] | None = None,
    use_user_ref: bool = True,
    db_path: Path = DEFAULT_DB_PATH,
    vec_path: Path = DEFAULT_VEC_PATH,
    persona_dir: Path = DEFAULT_PERSONA_DIR,
    media_root: Path = aios_grok_media.DEFAULT_MEDIA_ROOT,
    backends_file: Path = aios_grok_media.DEFAULT_BACKENDS_FILE,
    workflows_file: Path = aios_grok_media.DEFAULT_WORKFLOWS_FILE,
    use_vec: bool = True,
):
    """In-process live SSE token streamer (zero proxy hop) + Visual Director + persistent inline media."""
    import httpx  # compute venv

    cfg = load_persona_config(persona_dir)
    job_pkt: dict[str, Any] | None = None
    if job_id:
        jres = get_job(job_id, persona_dir=persona_dir)
        if jres.get("ok"):
            job_pkt = jres["job"]
            if not conv_id and job_pkt.get("thread_id"):
                conv_id = job_pkt["thread_id"]
            if not project and job_pkt.get("project"):
                project = job_pkt["project"]

    active_pid = str(cfg.get("active_persona") or "").strip().lower()
    persona_motor = (cfg.get("persona_motors") or {}).get(active_pid)
    raw_route = route or (job_pkt.get("motor") if job_pkt else None) or persona_motor or cfg.get("default_route") or DEFAULT_ROUTE
    if raw_route.startswith("personal:"):
        raw_route = raw_route.split(":", 1)[1] or DEFAULT_ROUTE
    if raw_route == "auto":
        eff_route, route_reason = select_auto_route(message, job=job_pkt, project=project, cfg=cfg)
    else:
        eff_route, route_reason = raw_route, f"explicit motor '{raw_route}'"

    active_conv_id = conv_id or f"local-{uuid.uuid4().hex[:12]}"
    eff_top_k = int(cfg.get("top_k_recall", 6))
    eff_window = int(cfg.get("sliding_window_turns", 24))
    eff_ex = int(cfg.get("max_exemplars", 6))

    messages, recalled = build_chat_messages(
        user_message=message,
        conv_id=active_conv_id,
        project=project,
        job_id=job_id,
        full_archive=full_archive,
        top_k=eff_top_k,
        sliding_window=eff_window,
        max_exemplars=eff_ex,
        db_path=db_path,
        vec_path=vec_path,
        persona_dir=persona_dir,
        media_root=media_root,
        backends_file=backends_file,
        workflows_file=workflows_file,
        use_vec=use_vec,
    )

    yield {
        "type": "meta",
        "conv_id": active_conv_id,
        "route": eff_route,
        "route_reason": route_reason,
        "recalled_count": len(recalled),
    }

    providers = _resolve_stream_providers(eff_route)
    full_chunks: list[str] = []
    model_used = eff_route
    provider_used = ""
    last_err = ""

    for prov in providers:
        kind = prov.get("kind", "openai_compat")
        if kind not in ("openai_compat", "ollama"):
            continue
        api_key = _load_secret_env(prov.get("api_key_env", ""))
        if prov.get("api_key_env") and not api_key:
            continue
        base_url = str(prov.get("base_url") or "").rstrip("/")
        model = str(prov.get("model") or "")
        extra = dict(prov.get("extra_payload") or {})
        try:
            if kind == "ollama":
                url = f"{base_url}/api/chat"
                payload: dict[str, Any] = {"model": model, "messages": messages, "stream": True, "options": {"num_predict": max_tokens}}
                payload.update(extra)
                headers = {"Content-Type": "application/json"}
                with httpx.Client(timeout=180.0) as client:
                    with client.stream("POST", url, json=payload, headers=headers) as resp:
                        resp.raise_for_status()
                        for line in resp.iter_lines():
                            if not line:
                                continue
                            obj = json.loads(line)
                            tok = ((obj.get("message") or {}).get("content")) or ""
                            if tok:
                                full_chunks.append(tok)
                                yield {"type": "token", "delta": tok}
                model_used = f"{prov['name']}:{model}"
                provider_used = prov["name"]
                break
            else:
                url = f"{base_url}/chat/completions"
                payload = {"model": model, "messages": messages, "max_tokens": max_tokens, "stream": True}
                if temperature is not None:
                    payload["temperature"] = temperature
                payload.update(extra)
                headers = {"Content-Type": "application/json", "User-Agent": "AI_OS/3.0"}
                if api_key:
                    headers["Authorization"] = f"Bearer {api_key}"
                with httpx.Client(timeout=180.0) as client:
                    with client.stream("POST", url, json=payload, headers=headers) as resp:
                        resp.raise_for_status()
                        for line in resp.iter_lines():
                            if not line or not line.startswith("data:"):
                                continue
                            raw_d = line[5:].strip()
                            if raw_d == "[DONE]":
                                break
                            try:
                                obj = json.loads(raw_d)
                                delta = (((obj.get("choices") or [{}])[0].get("delta") or {}).get("content")) or ""
                                if delta:
                                    full_chunks.append(delta)
                                    yield {"type": "token", "delta": delta}
                            except Exception:
                                continue
                model_used = f"{prov['name']}:{model}"
                provider_used = prov["name"]
                break
        except Exception as exc:
            last_err = f"{prov.get('name')}: {exc}"
            if full_chunks:
                break
            continue

    raw_reply = "".join(full_chunks).strip()
    if not raw_reply:
        # Final fallback to synchronous router call
        res = _call_router(messages, route=eff_route, max_tokens=max_tokens, temperature=temperature)
        raw_reply = res["text"]
        model_used = str(res.get("model") or eff_route)
        provider_used = str(res.get("provider") or "")
        yield {"type": "token", "delta": raw_reply}

    parsed = extract_structured_blocks(raw_reply)
    reply = parsed["clean_reply"] or raw_reply

    if job_pkt:
        update_job(job_pkt["id"], {"last_route": eff_route, "last_route_reason": route_reason}, persona_dir=persona_dir)
        if parsed["scratchpad"]:
            write_scratchpad(job_pkt["id"], parsed["scratchpad"], append=False, persona_dir=persona_dir)

    # Visual Director + Multi-Ref Casting (Companion Portrait + User Portrait + Uploaded Photo Refs)
    mr_eff = parsed["media_run"]
    av_char = get_avatar_info(persona_dir, persona_id=active_pid or None, slot="persona")
    av_user = get_avatar_info(persona_dir, slot="user")
    uploaded_refs = [r for r in (extra_refs or []) if isinstance(r, str) and r.strip()]
    wants_visual = bool(mr_eff) or (bool(cfg.get("auto_visual_trigger", True)) and detect_visual_intent(message)) or (bool(uploaded_refs) and bool(re.search(r"(?i)\b(put|edit|draw|make|animate|turn|render|show|add|place)\b", message)))

    enqueued_media = None
    if wants_visual:
        mr = dict(mr_eff or {})
        m_jid = job_pkt["id"] if job_pkt else active_conv_id
        wants_video = str(mr.get("kind") or "").lower() == "video" or bool(re.search(r"(?i)\b(video|clip|animate|motion|movie)\b", message))
        m_kind = "video" if wants_video else "image"
        refs_in: list[str] = list(mr.get("refs") or []) if isinstance(mr.get("refs"), list) else []
        for ur in uploaded_refs:
            if ur not in refs_in:
                refs_in.append(ur)
        use_self = bool(mr.get("use_self_ref", av_char.get("has_avatar", False)))
        if use_self and av_char.get("has_avatar") and av_char.get("path") and av_char["path"] not in refs_in:
            refs_in.insert(0, av_char["path"])
        mentions_user = bool(re.search(r"(?i)\b(me|my|myself|us|together|both|we)\b", message))
        if use_user_ref and mentions_user and av_user.get("has_avatar") and av_user.get("path") and av_user["path"] not in refs_in:
            refs_in.append(av_user["path"])

        prompt_str = str(mr.get("prompt") or "").strip()
        if not prompt_str:
            prompt_str = direct_visual_prompt(
                user_message=message,
                assistant_reply=reply,
                char_bio=str(av_char.get("visual_bio") or ""),
                user_bio=str(av_user.get("visual_bio") or ""),
                has_self_ref=bool(av_char.get("has_avatar") and av_char.get("path") in refs_in),
                has_user_ref=bool(av_user.get("has_avatar") and av_user.get("path") in refs_in),
            )
        wf_req = mr.get("workflow") or None
        if not wf_req:
            if m_kind == "video":
                wf_req = "venice_i2v" if refs_in else "venice_txt2vid"
            else:
                wf_req = "venice_qwen_edit" if refs_in else "venice_lustify"
        try:
            enqueued_media = aios_grok_media.enqueue_media_job(
                prompt=prompt_str,
                kind=m_kind,
                backend=str(mr.get("backend") or "venice"),
                workflow_id=wf_req,
                job_id=m_jid,
                gloves="on",
                negative=str(mr.get("negative") or ""),
                aspect_ratio=mr.get("aspect_ratio"),
                refs=refs_in,
                sync=False,
                media_root=media_root,
                backends_file=backends_file,
                workflows_file=workflows_file,
            )
        except Exception as exc:
            enqueued_media = {"ok": False, "status": "failed", "error": str(exc)}

    u_att = [{"type": "upload_ref", "path": p} for p in uploaded_refs] if uploaded_refs else None
    a_att = None
    if enqueued_media and enqueued_media.get("media_job_id"):
        a_att = [{
            "type": "media_job",
            "media_job_id": enqueued_media.get("media_job_id"),
            "backend": enqueued_media.get("backend"),
            "workflow": enqueued_media.get("workflow"),
            "prompt": (enqueued_media.get("prompt") or "")[:300],
        }]

    _, a_msg_id = _persist_turn(
        conv_id=active_conv_id,
        user_message=message,
        assistant_reply=reply,
        model_used=model_used,
        project=project,
        db_path=db_path,
        user_attachments=u_att,
        assistant_attachments=a_att,
    )
    if use_vec and HAS_VEC and vec_path.is_file():
        try:
            embed_archive(db_path=db_path, vec_path=vec_path, conv_ids=[active_conv_id], quiet=True)
        except Exception:
            pass

    if enqueued_media:
        yield {"type": "media", "media_job": enqueued_media, "msg_id": a_msg_id}
    yield {
        "type": "done",
        "msg_id": a_msg_id,
        "conv_id": active_conv_id,
        "model": model_used,
        "provider": provider_used,
        "route": eff_route,
        "route_reason": route_reason,
        "clean_reply": reply,
        "recalled_count": len(recalled),
        "stone_candidate": parsed.get("stone_candidate"),
        "media_job": enqueued_media,
    }


def get_conversation_messages(
    conv_id: str,
    limit: int = 60,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    if not db_path.is_file():
        return {"ok": True, "conv_id": conv_id, "messages": []}
    conn = init_sqlite(db_path)
    try:
        rows = conn.execute(
            "SELECT msg_id, role, content, model, create_time, attachments_json FROM messages WHERE conv_id = ? AND is_active_branch = 1 ORDER BY seq ASC",
            (conv_id,),
        ).fetchall()
        msgs: list[dict[str, Any]] = []
        for r in rows[-max(1, min(limit, 200)) :]:
            d = dict(r)
            raw_att = d.pop("attachments_json", None)
            atts: list[dict[str, Any]] = []
            if raw_att:
                try:
                    loaded = json.loads(raw_att)
                    if isinstance(loaded, list):
                        for item in loaded:
                            if not isinstance(item, dict):
                                continue
                            if item.get("type") == "media_job" and item.get("media_job_id"):
                                live_m = aios_grok_media.get_media_job(item["media_job_id"])
                                if live_m and live_m.get("media_job_id"):
                                    atts.append({"type": "media_job", **live_m})
                                else:
                                    atts.append(item)
                            else:
                                atts.append(item)
                except Exception:
                    pass
            d["attachments"] = atts
            msgs.append(d)
        return {"ok": True, "conv_id": conv_id, "count": len(msgs), "messages": msgs}
    finally:
        conn.close()


def available_personal_models() -> list[dict[str, Any]]:
    routes = ["auto", "venice", "venice-rp", "venice-fast", "venice-code", "grok-fast", "grok", "deep", "gemini", "local", "cloud-first"]
    if ROUTER_CFG_PATH.is_file():
        try:
            cfg_routes = list((json.loads(ROUTER_CFG_PATH.read_text(encoding="utf-8")).get("routes") or {}).keys())
            for r in cfg_routes:
                if r not in routes:
                    routes.append(r)
        except Exception:
            pass
    now_ts = int(time.time())
    return [
        {"id": f"personal:{r}", "object": "model", "created": now_ts, "owned_by": "aios-personal-mind"}
        for r in routes
    ]


def serve_gateway(
    host: str = "127.0.0.1",
    port: int = 8115,
    db_path: Path = DEFAULT_DB_PATH,
    vec_path: Path = DEFAULT_VEC_PATH,
    persona_dir: Path = DEFAULT_PERSONA_DIR,
    router_url: str = ROUTER_CHAT_URL,
) -> int:
    class GatewayHandler(http.server.BaseHTTPRequestHandler):
        def _json(self, code: int, obj: Any) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path in ("/health", "/v1/stats"):
                self._json(200, {"service": "aios-grok-personal", **get_stats(db_path, vec_path, persona_dir)})
                return
            if parsed.path == "/v1/models":
                self._json(200, {"object": "list", "data": available_personal_models()})
                return
            if parsed.path == "/v1/conversations":
                qs = urllib.parse.parse_qs(parsed.query)
                lim = int(qs.get("limit", ["30"])[0])
                src = qs.get("source", [""])[0].strip() or None
                self._json(200, {"ok": True, "conversations": list_recent_conversations(limit=lim, source=src, db_path=db_path)})
                return
            if parsed.path.startswith("/v1/conversations/"):
                cid = urllib.parse.unquote(parsed.path.split("/v1/conversations/", 1)[1].strip("/"))
                qs = urllib.parse.parse_qs(parsed.query)
                lim = int(qs.get("limit", ["60"])[0])
                self._json(200, get_conversation_messages(cid, limit=lim, db_path=db_path))
                return
            if parsed.path == "/v1/personas":
                self._json(200, list_personas(persona_dir))
                return
            if parsed.path == "/v1/personas/prompt":
                qs = urllib.parse.parse_qs(parsed.query)
                pid = qs.get("id", [""])[0].strip().lower()
                avail = {p["id"]: p for p in list_personas(persona_dir)["personas"]}
                target = avail.get(pid) if pid else None
                if target and Path(target["path"]).is_file():
                    txt = Path(target["path"]).read_text(encoding="utf-8")
                    self._json(200, {"ok": True, "id": target["id"], "prompt": txt})
                else:
                    p_txt, _, _ = load_mind_layers(persona_dir)
                    self._json(200, {"ok": True, "id": list_personas(persona_dir).get("active"), "prompt": p_txt})
                return
            if parsed.path == "/v1/avatar":
                self._json(200, get_avatar_info(persona_dir))
                return
            if parsed.path == "/v1/avatar/file":
                av = get_avatar_info(persona_dir)
                qs = urllib.parse.parse_qs(parsed.query)
                want_thumb = qs.get("thumb", ["0"])[0] in ("1", "true", "yes")
                raw_p = (av.get("thumb") if (want_thumb and av.get("thumb")) else av.get("path")) or ""
                if not raw_p:
                    self._json(404, {"ok": False, "error": "No avatar set"})
                    return
                try:
                    fp = aios_grok_media.resolve_safe_media_file(raw_p, avatar_root=_avatar_dir(persona_dir))
                    mime, _ = mimetypes.guess_type(str(fp))
                    data = fp.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", mime or "image/png")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(data)
                except (ValueError, FileNotFoundError) as exc:
                    self._json(404, {"ok": False, "error": str(exc)})
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            if parsed.path == "/v1/stones":
                qs = urllib.parse.parse_qs(parsed.query)
                name = qs.get("name", [""])[0].strip()
                if name:
                    try:
                        res = read_stone(name, persona_dir=persona_dir)
                        self._json(200 if res.get("ok") else 404, res)
                    except ValueError as exc:
                        self._json(400, {"ok": False, "error": str(exc)})
                else:
                    self._json(200, {"ok": True, "stones_dir": str(persona_dir / "stones"), "stones": list_stones(persona_dir)})
                return
            if parsed.path == "/v1/jobs":
                qs = urllib.parse.parse_qs(parsed.query)
                st = qs.get("status", [""])[0].strip() or None
                self._json(200, {"ok": True, "jobs": list_jobs(status=st, persona_dir=persona_dir)})
                return
            if parsed.path.startswith("/v1/jobs/"):
                parts = [p for p in parsed.path.split("/") if p]
                # ['v1', 'jobs', job_id] or ['v1', 'jobs', job_id, 'scratch'|'proposals']
                if len(parts) == 3:
                    res = get_job(parts[2], persona_dir=persona_dir)
                    self._json(200 if res.get("ok") else 404, res)
                    return
                if len(parts) == 4 and parts[3] == "scratch":
                    self._json(200, {"ok": True, "job_id": parts[2], "content": read_scratchpad(parts[2], persona_dir=persona_dir)})
                    return
                if len(parts) == 4 and parts[3] == "proposals":
                    self._json(200, {"ok": True, "job_id": parts[2], "proposals": list_proposals(parts[2], persona_dir=persona_dir)})
                    return
            if parsed.path == "/v1/media/backends":
                self._json(200, aios_grok_media.get_backends_status())
                return
            if parsed.path == "/v1/media/workflows":
                self._json(200, {"ok": True, "workflows": aios_grok_media.load_workflows_registry()})
                return
            if parsed.path == "/v1/media/jobs":
                qs = urllib.parse.parse_qs(parsed.query)
                jid = qs.get("job_id", [""])[0].strip() or None
                gl = qs.get("gloves", [""])[0].strip() or None
                lim = min(max(int(qs.get("limit", ["30"])[0]), 1), 100)
                self._json(200, {"ok": True, "jobs": aios_grok_media.list_media_jobs(job_id=jid, gloves=gl, limit=lim)})
                return
            if parsed.path.startswith("/v1/media/jobs/"):
                mid = parsed.path.split("/v1/media/jobs/", 1)[1].strip("/")
                res = aios_grok_media.get_media_job(mid)
                self._json(200 if res.get("ok", True) and "error" not in res or res.get("media_job_id") else 404, res)
                return
            if parsed.path == "/v1/media/file":
                qs = urllib.parse.parse_qs(parsed.query)
                raw_p = qs.get("path", [""])[0]
                try:
                    fp = aios_grok_media.resolve_safe_media_file(raw_p)
                    mime, _ = mimetypes.guess_type(str(fp))
                    data = fp.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", mime or "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(data)
                except ValueError as exc:
                    self._json(403, {"ok": False, "error": str(exc)})
                except FileNotFoundError as exc:
                    self._json(404, {"ok": False, "error": str(exc)})
                return
            self._json(404, {"error": "not found"})

        def do_DELETE(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/v1/avatar":
                self._json(200, clear_avatar(persona_dir))
                return
            self._json(404, {"error": "not found"})

        def do_PATCH(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            ln = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(min(ln, 1_000_000)).decode("utf-8", errors="replace") if ln > 0 else "{}"
            try:
                body = json.loads(raw) if raw.strip() else {}
            except Exception as exc:
                self._json(400, {"error": f"invalid json: {exc}"})
                return
            if parsed.path.startswith("/v1/jobs/"):
                jid = parsed.path.split("/v1/jobs/", 1)[1].strip("/")
                try:
                    res = update_job(jid, body, persona_dir=persona_dir)
                    self._json(200 if res.get("ok") else 404, res)
                except ValueError as exc:
                    self._json(400, {"ok": False, "error": str(exc)})
                return
            self._json(404, {"error": "not found"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            ln = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(min(ln, 4_000_000)).decode("utf-8", errors="replace") if ln > 0 else "{}"
            try:
                body = json.loads(raw) if raw.strip() else {}
            except Exception as exc:
                self._json(400, {"error": f"invalid json: {exc}"})
                return

            if parsed.path == "/v1/search":
                q = str(body.get("query") or "").strip()
                top = min(max(int(body.get("top") or 8), 1), 25)
                proj = body.get("project")
                hits = search_history(q, top=top, project=proj, db_path=db_path, vec_path=vec_path)
                self._json(200, {"ok": True, "query": q, "hits": hits})
                return

            if parsed.path == "/v1/stones/sync":
                try:
                    res = sync_stones(
                        remote=body.get("remote") or None,
                        dry_run=bool(body.get("dry_run", False)),
                        direction=str(body.get("direction") or "both"),
                        persona_dir=persona_dir,
                    )
                    self._json(200 if res.get("ok") else 400, res)
                except ValueError as exc:
                    self._json(400, {"ok": False, "error": str(exc)})
                return

            if parsed.path == "/v1/stones":
                name = str(body.get("name") or "").strip()
                content = str(body.get("content") or "")
                append = bool(body.get("append", False))
                try:
                    res = write_stone(name=name, content=content, append=append, persona_dir=persona_dir)
                    self._json(200, res)
                except ValueError as exc:
                    self._json(400, {"ok": False, "error": str(exc)})
                return

            if parsed.path == "/v1/jobs":
                try:
                    res = create_job(
                        title=str(body.get("title") or "Untitled Job"),
                        goal=str(body.get("goal") or ""),
                        success_test=str(body.get("success_test") or ""),
                        kind=str(body.get("kind") or "chat"),
                        project=str(body.get("project") or ""),
                        files=body.get("files") if isinstance(body.get("files"), list) else [],
                        motor=str(body.get("motor") or "auto"),
                        media_backend=str(body.get("media_backend") or "auto"),
                        gloves=str(body.get("gloves") or "on"),
                        authority=body.get("authority"),
                        media=body.get("media") if isinstance(body.get("media"), dict) else None,
                        job_id=body.get("id"),
                        persona_dir=persona_dir,
                    )
                    self._json(200, res)
                except ValueError as exc:
                    self._json(400, {"ok": False, "error": str(exc)})
                return

            if parsed.path.startswith("/v1/jobs/"):
                parts = [p for p in parsed.path.split("/") if p]
                try:
                    if len(parts) == 4 and parts[3] == "scratch":
                        res = write_scratchpad(parts[2], str(body.get("content") or ""), append=bool(body.get("append", False)), persona_dir=persona_dir)
                        self._json(200 if res.get("ok") else 404, res)
                        return
                    if len(parts) == 4 and parts[3] == "proposals":
                        res = add_proposal(
                            job_id=parts[2],
                            kind=str(body.get("kind") or "command"),
                            summary=str(body.get("summary") or ""),
                            command=str(body.get("command") or ""),
                            diff=str(body.get("diff") or ""),
                            service=str(body.get("service") or ""),
                            persona_dir=persona_dir,
                        )
                        self._json(200, res)
                        return
                    if len(parts) == 6 and parts[3] == "proposals" and parts[5] == "decide":
                        res = decide_proposal(parts[2], parts[4], str(body.get("decision") or ""), persona_dir=persona_dir)
                        self._json(200 if res.get("ok") else 404, res)
                        return
                except (ValueError, FileNotFoundError) as exc:
                    self._json(400, {"ok": False, "error": str(exc)})
                    return

            if parsed.path == "/v1/personas":
                name = str(body.get("active") or body.get("name") or "").strip()
                try:
                    self._json(200, set_active_persona(name, persona_dir=persona_dir))
                except ValueError as exc:
                    self._json(400, {"ok": False, "error": str(exc)})
                return

            if parsed.path == "/v1/avatar":
                try:
                    bio = body.get("visual_bio")
                    if body.get("image_b64"):
                        b64_raw = str(body["image_b64"])
                        if "," in b64_raw and b64_raw.startswith("data:"):
                            b64_raw = b64_raw.split(",", 1)[1]
                        res = save_avatar(
                            base64.b64decode(b64_raw),
                            filename=str(body.get("filename") or "self.png"),
                            visual_bio=bio,
                            persona_dir=persona_dir,
                        )
                    elif body.get("path"):
                        res = save_avatar_from_path(Path(str(body["path"])), visual_bio=bio, persona_dir=persona_dir)
                    elif bio is not None:
                        av = get_avatar_info(persona_dir)
                        if not av.get("has_avatar"):
                            raise ValueError("Upload an avatar image first")
                        res = save_avatar_from_path(Path(av["path"]), visual_bio=str(bio), persona_dir=persona_dir)
                    else:
                        raise ValueError("Provide image_b64, path, or visual_bio")
                    self._json(200, res)
                except (ValueError, FileNotFoundError) as exc:
                    self._json(400, {"ok": False, "error": str(exc)})
                return

            if parsed.path == "/v1/media/generate":
                jid = str(body.get("job_id") or "ad-hoc").strip() or "ad-hoc"
                refs_in = list(body.get("refs") or []) if isinstance(body.get("refs"), list) else []
                if bool(body.get("use_self_ref", False)):
                    av = get_avatar_info(persona_dir)
                    if av.get("has_avatar") and av.get("path") and av["path"] not in refs_in:
                        refs_in.insert(0, av["path"])
                req_kind = str(body.get("kind") or "image")
                req_wf = body.get("workflow") or None
                if not req_wf and refs_in:
                    req_wf = "venice_i2v" if req_kind == "video" else "venice_qwen_edit"
                try:
                    res = aios_grok_media.enqueue_media_job(
                        prompt=str(body.get("prompt") or ""),
                        kind=req_kind,
                        backend=str(body.get("backend") or "auto"),
                        workflow_id=req_wf,
                        job_id=jid,
                        gloves="on",
                        negative=str(body.get("negative") or ""),
                        width=body.get("width"),
                        height=body.get("height"),
                        steps=body.get("steps"),
                        seed=body.get("seed"),
                        frames=body.get("frames"),
                        fps=body.get("fps"),
                        aspect_ratio=body.get("aspect_ratio"),
                        resolution=body.get("resolution"),
                        img_format=body.get("format"),
                        refs=refs_in,
                        sync=bool(body.get("sync", False)),
                        on_complete=(lambda mj: append_media_scratchpad(jid, mj, persona_dir=persona_dir)) if jid != "ad-hoc" else None,
                    )
                    self._json(200 if res.get("ok") else 400, res)
                except ValueError as exc:
                    self._json(400, {"ok": False, "error": str(exc)})
                return

            if parsed.path.startswith("/v1/media/jobs/") and parsed.path.endswith("/cancel"):
                mid = parsed.path.split("/v1/media/jobs/", 1)[1].rsplit("/cancel", 1)[0].strip("/")
                res = aios_grok_media.cancel_media_job(mid)
                self._json(200 if res.get("ok") else 404, res)
                return

            if parsed.path == "/v1/chat/completions":
                msgs = body.get("messages") or []
                if not isinstance(msgs, list) or not msgs:
                    self._json(400, {"error": "messages list required"})
                    return
                # Extract last user message and any prior client-side history
                user_idx = None
                for i in range(len(msgs) - 1, -1, -1):
                    if isinstance(msgs[i], dict) and msgs[i].get("role") == "user":
                        user_idx = i
                        break
                if user_idx is None:
                    self._json(400, {"error": "at least one user message required"})
                    return
                user_msg = str(msgs[user_idx].get("content") or "").strip()
                prior_client_turns = [
                    {"role": m["role"], "content": str(m.get("content") or "")}
                    for m in msgs[:user_idx]
                    if isinstance(m, dict) and m.get("role") in ("user", "assistant")
                ]

                req_model = str(body.get("model") or f"personal:{DEFAULT_ROUTE}").strip()
                route = req_model.split(":", 1)[1] if req_model.startswith("personal:") else req_model
                conv_id = str(self.headers.get("X-Conv-Id") or body.get("conv_id") or "").strip() or None
                job_id = str(self.headers.get("X-Job-Id") or body.get("job_id") or "").strip() or None
                full_archive = bool(body.get("full_archive", True))
                project = body.get("project")
                max_tokens = int(body.get("max_tokens") or 1024)
                temperature = body.get("temperature")
                save_flag = bool(body.get("save", bool(conv_id or job_id)))

                try:
                    res = chat(
                        message=user_msg,
                        conv_id=conv_id,
                        route=route,
                        project=project,
                        job_id=job_id,
                        full_archive=full_archive,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        save=save_flag,
                        extra_history=prior_client_turns if (prior_client_turns and not conv_id and not job_id) else None,
                        db_path=db_path,
                        vec_path=vec_path,
                        persona_dir=persona_dir,
                        router_url=router_url,
                    )
                    self._json(
                        200,
                        {
                            "id": f"chatcmpl-{uuid.uuid4().hex[:16]}",
                            "object": "chat.completion",
                            "created": int(time.time()),
                            "model": f"personal:{res['route']} ({res['model']})",
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": res["reply"]},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": res.get("usage") or {},
                            "aios_meta": {
                                "conv_id": res["conv_id"],
                                "job_id": res.get("job_id"),
                                "route": res["route"],
                                "route_reason": res.get("route_reason"),
                                "backend_model": res["model"],
                                "provider": res.get("provider"),
                                "recalled_count": res["recalled_count"],
                                "recalled_titles": res["recalled_titles"],
                                "scratchpad_updated": res.get("scratchpad_updated"),
                                "proposal": res.get("proposal"),
                                "stone_candidate": res.get("stone_candidate"),
                                "media_job": res.get("media_job"),
                            },
                        },
                    )
                except Exception as exc:
                    self._json(502, {"error": str(exc)})
                return

            self._json(404, {"error": "not found"})

        def log_message(self, *args: Any) -> None:
            pass

    print(f"[aios-grok-personal] OpenAI-compatible Portable Mind Gateway on http://{host}:{port}/v1/chat/completions", file=sys.stderr, flush=True)
    http.server.ThreadingHTTPServer((host, port), GatewayHandler).serve_forever()
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS Model-Agnostic Personal Mind & Grok Archive Engine")
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("import", help="Import xAI prod-grok-backend.json (dir, file, or zip)")
    pi.add_argument("source", nargs="?", default=str(DEFAULT_EXPORT_DIR))

    sub.add_parser("stats", help="Show archive, vector index, and persona status")

    pe = sub.add_parser("embed", help="Build/update private DuckDB semantic index via local Ollama")
    pe.add_argument("--batch", type=int, default=32)
    pe.add_argument("--limit", type=int, default=0)

    ps = sub.add_parser("search", help="Hybrid FTS5 + semantic search across stored history")
    ps.add_argument("query")
    ps.add_argument("--top", type=int, default=8)
    ps.add_argument("--project", default=None)
    ps.add_argument("--all-branches", action="store_true")

    ptl = sub.add_parser("threads", help="List conversations")
    ptl.add_argument("--limit", type=int, default=25)
    ptl.add_argument("--project", default=None)
    ptl.add_argument("--query", default=None)

    pt = sub.add_parser("thread", help="Read messages from a conversation")
    pt.add_argument("conv_id")
    pt.add_argument("--limit", type=int, default=50)
    pt.add_argument("--offset", type=int, default=0)
    pt.add_argument("--all-branches", action="store_true")

    pd = sub.add_parser("distill", help="Distill persona.md, memories.md, and style_exemplars.json")
    pd.add_argument("--route", default=DEFAULT_ROUTE)
    pd.add_argument("--force", action="store_true")

    pc = sub.add_parser("chat", help="Stateful model-agnostic chat with your portable mind")
    pc.add_argument("message")
    pc.add_argument("--conv-id", default=None)
    pc.add_argument("--job-id", default=None)
    pc.add_argument("--route", default=None)
    pc.add_argument("--project", default=None)
    pc.add_argument("--top-k", type=int, default=None)
    pc.add_argument("--max-tokens", type=int, default=1024)
    pc.add_argument("--no-save", action="store_true")

    pj = sub.add_parser("job", help="Manage Personal Mind job packets (text + media)")
    pj_sub = pj.add_subparsers(dest="job_cmd", required=True)
    pj_new = pj_sub.add_parser("new", help="Create a new job packet")
    pj_new.add_argument("title")
    pj_new.add_argument("--goal", default="")
    pj_new.add_argument("--success-test", default="")
    pj_new.add_argument("--kind", default="chat", choices=list(VALID_JOB_KINDS))
    pj_new.add_argument("--project", default="")
    pj_new.add_argument("--motor", default="auto")
    pj_new.add_argument("--media-backend", default="auto")
    pj_new.add_argument("--gloves", default="on", choices=["on", "off"])
    pj_new.add_argument("--authority", default=None)
    pj_show = pj_sub.add_parser("show", help="Show job packet + scratchpad + proposals")
    pj_show.add_argument("job_id")
    pj_list = pj_sub.add_parser("list", help="List job packets")
    pj_list.add_argument("--status", default=None)
    pj_set = pj_sub.add_parser("set", help="Update job fields via JSON")
    pj_set.add_argument("job_id")
    pj_set.add_argument("--json", required=True, dest="patch_json")
    pj_close = pj_sub.add_parser("close", help="Mark job done")
    pj_close.add_argument("job_id")

    pm = sub.add_parser("media", help="Run or inspect Media Shop jobs")
    pm_sub = pm.add_subparsers(dest="media_cmd", required=True)
    pm_sub.add_parser("backends", help="Show live media backend status")
    pm_gen = pm_sub.add_parser("generate", help="Enqueue or run a media generation job")
    pm_gen.add_argument("--prompt", required=True)
    pm_gen.add_argument("--kind", default="image", choices=["image", "video"])
    pm_gen.add_argument("--backend", default="auto")
    pm_gen.add_argument("--workflow", default=None)
    pm_gen.add_argument("--job-id", default="ad-hoc")
    pm_gen.add_argument("--gloves", default="on", choices=["on", "off"])
    pm_gen.add_argument("--negative", default="")
    pm_gen.add_argument("--width", type=int, default=None)
    pm_gen.add_argument("--height", type=int, default=None)
    pm_gen.add_argument("--steps", type=int, default=None)
    pm_gen.add_argument("--seed", type=int, default=None)
    pm_gen.add_argument("--sync", action="store_true")
    pm_st = pm_sub.add_parser("status", help="Inspect a media job")
    pm_st.add_argument("media_job_id")
    pm_ls = pm_sub.add_parser("list", help="List media jobs")
    pm_ls.add_argument("--job-id", default=None)
    pm_ls.add_argument("--gloves", default=None)
    pm_can = pm_sub.add_parser("cancel", help="Cancel a running media job")
    pm_can.add_argument("media_job_id")

    psrv = sub.add_parser("serve", help="Run local OpenAI-compatible Portable Mind Gateway")
    psrv.add_argument("--host", default="127.0.0.1")
    psrv.add_argument("--port", type=int, default=8115)

    pp = sub.add_parser("persona", help="Inspect or configure active persona")
    pp_sub = pp.add_subparsers(dest="persona_cmd", required=True)
    pp_sub.add_parser("list", help="List available personas")
    pp_use = pp_sub.add_parser("use", help="Switch active persona (e.g. ginger, bruder)")
    pp_use.add_argument("name")
    pp_sub.add_parser("status", help="Show active persona source path and metadata")
    pp_sub.add_parser("show", help="Print active persona text")
    pp_set = pp_sub.add_parser("set-canonical", help="Point config.json canonical_persona_path to a live file")
    pp_set.add_argument("path")

    pav = sub.add_parser("avatar", help="Manage persona self-portrait reference image")
    pav_sub = pav.add_subparsers(dest="avatar_cmd", required=True)
    pav_sub.add_parser("show", help="Show avatar info")
    pav_set = pav_sub.add_parser("set", help="Set self-portrait from local image path")
    pav_set.add_argument("path")
    pav_set.add_argument("--bio", default=None, help="Visual appearance bio injected into chat LLMs")
    pav_sub.add_parser("clear", help="Remove stored avatar")

    pst = sub.add_parser("stone", help="Manage private local Stones (.md) archive")
    pst_sub = pst.add_subparsers(dest="stone_cmd", required=True)
    pst_sub.add_parser("list", help="List stored Stone .md files")
    pst_r = pst_sub.add_parser("read", help="Read a Stone .md file")
    pst_r.add_argument("name")
    pst_w = pst_sub.add_parser("write", help="Create or append to a Stone .md file")
    pst_w.add_argument("name")
    pst_w.add_argument("--content", default=None, help="Content text (or omit to read stdin)")
    pst_w.add_argument("--append", action="store_true")
    pst_s = pst_sub.add_parser("sync", help="Non-destructive .md-only sync between local stones/ and Google Drive via rclone")
    pst_s.add_argument("--remote", default=None, help="Override rclone remote (e.g. gdrive:Stones)")
    pst_s.add_argument("--direction", default="both", choices=["pull", "push", "both"])
    pst_s.add_argument("--dry-run", action="store_true")
    pst_s.add_argument("--save-remote", action="store_true", help="Persist --remote into config.json stones_remote")

    args = p.parse_args()
    if args.cmd == "import":
        print(json.dumps(import_export(Path(args.source)), indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "stats":
        print(json.dumps(get_stats(), indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "embed":
        print(json.dumps(embed_archive(batch_size=args.batch, limit_convs=args.limit), indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "search":
        hits = search_history(args.query, top=args.top, project=args.project, active_only=not args.all_branches)
        print(json.dumps({"ok": True, "count": len(hits), "hits": hits}, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "threads":
        print(json.dumps(list_threads(limit=args.limit, project=args.project, title_query=args.query), indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "thread":
        print(json.dumps(read_thread(args.conv_id, limit=args.limit, offset=args.offset, active_only=not args.all_branches), indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "distill":
        print(json.dumps(distill_persona(route=args.route, force=args.force), indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "chat":
        res = chat(
            message=args.message,
            conv_id=args.conv_id,
            job_id=args.job_id,
            route=args.route,
            project=args.project,
            top_k=args.top_k,
            max_tokens=args.max_tokens,
            save=not args.no_save,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "job":
        if args.job_cmd == "new":
            print(json.dumps(create_job(title=args.title, goal=args.goal, success_test=args.success_test, kind=args.kind, project=args.project, motor=args.motor, media_backend=args.media_backend, gloves=args.gloves, authority=args.authority), indent=2, ensure_ascii=False))
            return 0
        if args.job_cmd == "show":
            res = get_job(args.job_id)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("ok") else 1
        if args.job_cmd == "list":
            print(json.dumps({"ok": True, "jobs": list_jobs(status=args.status)}, indent=2, ensure_ascii=False))
            return 0
        if args.job_cmd == "set":
            res = update_job(args.job_id, json.loads(args.patch_json))
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("ok") else 1
        if args.job_cmd == "close":
            res = close_job(args.job_id)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("ok") else 1
    if args.cmd == "media":
        if args.media_cmd == "backends":
            print(json.dumps(aios_grok_media.get_backends_status(), indent=2, ensure_ascii=False))
            return 0
        if args.media_cmd == "generate":
            res = aios_grok_media.enqueue_media_job(
                prompt=args.prompt,
                kind=args.kind,
                backend=args.backend,
                workflow_id=args.workflow,
                job_id=args.job_id,
                gloves=args.gloves,
                negative=args.negative,
                width=args.width,
                height=args.height,
                steps=args.steps,
                seed=args.seed,
                sync=args.sync,
                on_complete=(lambda mj: append_media_scratchpad(args.job_id, mj)) if args.job_id != "ad-hoc" else None,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("ok") else 1
        if args.media_cmd == "status":
            res = aios_grok_media.get_media_job(args.media_job_id)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("media_job_id") else 1
        if args.media_cmd == "list":
            print(json.dumps({"ok": True, "jobs": aios_grok_media.list_media_jobs(job_id=args.job_id, gloves=args.gloves)}, indent=2, ensure_ascii=False))
            return 0
        if args.media_cmd == "cancel":
            res = aios_grok_media.cancel_media_job(args.media_job_id)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("ok") else 1
    if args.cmd == "serve":
        return serve_gateway(host=args.host, port=args.port)
    if args.cmd == "persona":
        if args.persona_cmd == "list":
            print(json.dumps(list_personas(), indent=2))
            return 0
        if args.persona_cmd == "use":
            print(json.dumps(set_active_persona(args.name), indent=2))
            return 0
        if args.persona_cmd == "status":
            p_path, is_canon = resolve_persona_path()
            print(
                json.dumps(
                    {
                        "ok": True,
                        "persona_source": str(p_path) if p_path else None,
                        "canonical": is_canon,
                        "bytes": p_path.stat().st_size if (p_path and p_path.is_file()) else 0,
                    },
                    indent=2,
                )
            )
            return 0
        if args.persona_cmd == "show":
            persona_txt, _, _ = load_mind_layers()
            print(persona_txt)
            return 0
        if args.persona_cmd == "set-canonical":
            target = Path(args.path).expanduser().resolve()
            if not target.is_file():
                print(json.dumps({"ok": False, "error": f"File not found: {target}"}))
                return 1
            cfg = load_persona_config()
            cfg["canonical_persona_path"] = str(target)
            save_persona_config(cfg)
            print(json.dumps({"ok": True, "canonical_persona_path": str(target), "bytes": target.stat().st_size}, indent=2))
            return 0
    if args.cmd == "avatar":
        if args.avatar_cmd == "show":
            print(json.dumps(get_avatar_info(), indent=2))
            return 0
        if args.avatar_cmd == "set":
            print(json.dumps(save_avatar_from_path(Path(args.path), visual_bio=args.bio), indent=2))
            return 0
        if args.avatar_cmd == "clear":
            print(json.dumps(clear_avatar(), indent=2))
            return 0
    if args.cmd == "stone":
        if args.stone_cmd == "list":
            print(json.dumps({"ok": True, "stones_dir": str(DEFAULT_PERSONA_DIR / "stones"), "stones": list_stones()}, indent=2))
            return 0
        if args.stone_cmd == "read":
            res = read_stone(args.name)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("ok") else 1
        if args.stone_cmd == "write":
            content = args.content if args.content is not None else sys.stdin.read()
            res = write_stone(args.name, content, append=args.append)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        if args.stone_cmd == "sync":
            if args.save_remote and args.remote:
                cfg = load_persona_config()
                cfg["stones_remote"] = args.remote.strip()
                save_persona_config(cfg)
            res = sync_stones(remote=args.remote, dry_run=args.dry_run, direction=args.direction)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("ok") else 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
