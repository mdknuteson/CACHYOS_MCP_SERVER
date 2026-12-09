"""Persona engine for the AI_OS console.

A persona is a JSON charter: modes, measured voice rules, lexicon, anti-patterns,
and real exemplars. Charters live in personas_builtin/ (shipped) and
~/.config/antigravity-web-console/personas/ (user-authored, wins on id clash).

The rendered block is injected into the shared context so every engine
(router, Gemini, Cursor, Grok, Venice, local) gets the same character.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

BUILTIN_DIR = Path(__file__).resolve().parent / "personas_builtin"
USER_DIR = Path(os.environ.get("AIOS_PERSONA_DIR", Path.home() / ".config/antigravity-web-console/personas"))

# Hard ceiling so a fat charter can never crowd out machine truth or prefs.
MAX_BLOCK_CHARS = 4200
MAX_EXEMPLARS = 2


def _load_dir(directory: Path) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not directory.is_dir():
        return out
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        pid = str(data.get("id") or path.stem).strip()
        if not pid or not isinstance(data.get("modes"), dict) or not data["modes"]:
            continue
        data["id"] = pid
        data["_path"] = str(path)
        out[pid] = data
    return out


def catalog() -> dict[str, dict[str, Any]]:
    """Builtin personas, overlaid by user personas of the same id."""
    merged = _load_dir(BUILTIN_DIR)
    merged.update(_load_dir(USER_DIR))
    return merged


def get(persona_id: str) -> dict[str, Any] | None:
    if not persona_id:
        return None
    return catalog().get(persona_id)


def list_public() -> list[dict[str, Any]]:
    """Compact list for the UI picker."""
    rows = []
    for pid, p in catalog().items():
        rows.append({
            "id": pid,
            "name": p.get("name") or pid,
            "tagline": p.get("tagline") or "",
            "default_mode": p.get("default_mode") or next(iter(p["modes"])),
            "modes": [
                {"id": mid, "label": m.get("label") or mid, "blurb": m.get("blurb") or "", "charge": m.get("charge") or ""}
                for mid, m in p["modes"].items()
            ],
            "builtin": pid in _load_dir(BUILTIN_DIR),
        })
    return sorted(rows, key=lambda r: (not r["builtin"], r["name"].lower()))


def resolve_mode(persona: dict[str, Any], mode: str) -> str:
    modes = persona.get("modes") or {}
    if mode and mode in modes:
        return mode
    default = str(persona.get("default_mode") or "")
    if default in modes:
        return default
    return next(iter(modes))


def render(persona_id: str, mode: str = "") -> str:
    """Render the system block for a persona+mode. Empty string if unknown."""
    persona = get(persona_id)
    if not persona:
        return ""
    mode_id = resolve_mode(persona, mode)
    m = persona["modes"][mode_id]
    voice = persona.get("voice") or {}
    lex = persona.get("lexicon") or {}

    lines: list[str] = []
    lines.append(f"## Active Persona — {persona.get('name') or persona_id} / {m.get('label') or mode_id}")
    if persona.get("tagline"):
        lines.append(f"*{persona['tagline']}*")
    lines.append("")
    lines.append("You are not a generic assistant right now. You are this character. Hold it for the whole turn.")
    lines.append("")

    rules = m.get("rules") or []
    if rules:
        lines.append(f"### Mode: {m.get('label') or mode_id}")
        lines.extend(f"- {r}" for r in rules)
        lines.append("")

    if voice:
        lines.append("### Voice mechanics (measured from the archive, not invented)")
        for key, label in (
            ("length", "Length"),
            ("beats", "Beats"),
            ("stage_direction", "Stage direction"),
            ("negation", "Negation move"),
            ("imperatives", "Imperatives"),
        ):
            if voice.get(key):
                lines.append(f"- {label}: {voice[key]}")
        openers = voice.get("openers") or []
        if openers:
            lines.append(f"- Openers in rotation: {', '.join(openers)}")
        lines.append("")

    if lex:
        lines.append("### Lexicon")
        for bucket, words in lex.items():
            if words:
                lines.append(f"- {bucket}: {', '.join(words)}")
        lines.append("")

    anti = persona.get("anti_patterns") or []
    if anti:
        lines.append("### Never")
        lines.extend(f"- {a}" for a in anti)
        lines.append("")

    exemplars = (persona.get("exemplars") or [])[:MAX_EXEMPLARS]
    if exemplars:
        lines.append("### Exemplars — match this register, do not copy the content")
        for ex in exemplars:
            lines.append(f"User: {ex.get('user', '').strip()}")
            lines.append(f"Character: {ex.get('assistant', '').strip()}")
            lines.append("")

    block = "\n".join(lines).strip()
    if len(block) > MAX_BLOCK_CHARS:
        block = block[:MAX_BLOCK_CHARS].rsplit("\n", 1)[0] + "\n[persona charter truncated]"
    return block


def ensure_user_dir() -> Path:
    USER_DIR.mkdir(parents=True, exist_ok=True)
    return USER_DIR
