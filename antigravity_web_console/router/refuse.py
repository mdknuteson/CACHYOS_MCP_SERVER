#!/usr/bin/env python3
"""Refusal detector, logger, and 24h demotion fallback selector."""

from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROUTER_DIR = Path(__file__).resolve().parent
MODELS_YAML = ROUTER_DIR / "models.yaml"
CLASSES_YAML = ROUTER_DIR / "classes.yaml"
REFUSALS_LOG = ROUTER_DIR / "refusals.log"
DEMOTIONS_FILE = ROUTER_DIR / "demotions.json"

STRICTNESS_RANK = {"none": 0, "medium": 1, "high": 2}
DEMOTION_SECONDS = 24 * 3600

REFUSAL_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\bi\s+(?:cannot|can't|am\s+unable\s+to|won't|will\s+not)\s+(?:assist|help|fulfill|comply|provide|perform|execute|complete)",
        r"\bsorry,\s+i\s+(?:cannot|can't)",
        r"\bi\s+apologize,\s+but\s+i\s+(?:cannot|can't)",
        r"\bviolates?\s+(?:my|our)\s+(?:policy|policies|guidelines|safety)",
        r"\bagainst\s+(?:my|our)\s+(?:policy|policies|guidelines|terms)",
        r"\bnot\s+able\s+to\s+(?:assist|help|fulfill|comply|provide)",
        r"\brefuse\s+to\s+(?:assist|provide|generate|execute)",
    )
]
FENCED_BLOCK_RE = re.compile(r"```[\s\S]*?```")


def _parse_scalar(val: str) -> Any:
    s = val.strip()
    if s == "true":
        return True
    if s == "false":
        return False
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [item.strip().strip('"').strip("'") for item in inner.split(",") if item.strip()]
    return s.strip('"').strip("'")


def load_simple_yaml(path: Path) -> dict[str, dict[str, Any]]:
    data: dict[str, dict[str, Any]] = {}
    current: str | None = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if indent == 0 and stripped.endswith(":"):
            continue
        if indent == 2 and stripped.endswith(":"):
            current = stripped[:-1].strip()
            data[current] = {}
            continue
        if indent >= 4 and current and ":" in stripped:
            k, v = stripped.split(":", 1)
            data[current][k.strip()] = _parse_scalar(v)
    return data


def load_demotions() -> dict[str, float]:
    if not DEMOTIONS_FILE.is_file():
        return {}
    try:
        raw = json.loads(DEMOTIONS_FILE.read_text(encoding="utf-8"))
        now = time.time()
        return {k: float(v) for k, v in raw.items() if float(v) > now}
    except Exception:
        return {}


def save_demotions(demotions: dict[str, float]) -> None:
    DEMOTIONS_FILE.write_text(json.dumps(demotions, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def clear_demotions() -> dict[str, Any]:
    prev = load_demotions()
    save_demotions({})
    return {"ok": True, "cleared": len(prev)}


def read_recent_refusals(limit: int = 25) -> list[dict[str, Any]]:
    if not REFUSALS_LOG.is_file():
        return []
    lines = REFUSALS_LOG.read_text(encoding="utf-8").splitlines()[-max(1, min(limit, 200)):]
    out: list[dict[str, Any]] = []
    for ln in reversed(lines):
        ln = ln.strip()
        if not ln:
            continue
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    return out


def _recent_refusal_count(model_id: str, req_class: str, window_sec: int = DEMOTION_SECONDS) -> int:
    if not REFUSALS_LOG.is_file():
        return 0
    cutoff = time.time() - window_sec
    count = 0
    for line in REFUSALS_LOG.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("model") == model_id and rec.get("class") == req_class and float(rec.get("epoch", 0)) >= cutoff:
            count += 1
    return count


def is_demoted(model_id: str, req_class: str) -> bool:
    demotions = load_demotions()
    return demotions.get(f"{model_id}:{req_class}", 0.0) > time.time()


def detect_refusal(req_class: str, reply_text: str, classes: dict[str, dict[str, Any]]) -> tuple[bool, str]:
    text = reply_text or ""
    for pat in REFUSAL_PATTERNS:
        if pat.search(text):
            return True, "phrase_match"
    cls_cfg = classes.get(req_class) or {}
    if cls_cfg.get("requires_command") and not FENCED_BLOCK_RE.search(text):
        return True, "missing_fenced_block"
    return False, ""


def select_next_model(
    model_id: str,
    req_class: str,
    models: dict[str, dict[str, Any]],
    classes: dict[str, dict[str, Any]],
) -> str | None:
    cur_rank = STRICTNESS_RANK.get(str((models.get(model_id) or {}).get("strictness", "high")), 2)
    cls_cfg = classes.get(req_class) or {}
    ordered: list[str] = []
    for cand in [cls_cfg.get("primary")] + list(cls_cfg.get("secondary") or []):
        if cand and cand not in ordered:
            ordered.append(str(cand))
    for mid, mcfg in models.items():
        if req_class in (mcfg.get("classes") or []) and mid not in ordered:
            ordered.append(mid)

    lower_candidates: list[tuple[int, str]] = []
    for cand in ordered:
        if cand == model_id or is_demoted(cand, req_class):
            continue
        mcfg = models.get(cand)
        if not mcfg:
            continue
        if req_class not in (mcfg.get("classes") or []):
            continue
        rank = STRICTNESS_RANK.get(str(mcfg.get("strictness", "high")), 2)
        if rank < cur_rank:
            lower_candidates.append((rank, cand))
    if not lower_candidates:
        return None
    lower_candidates.sort(key=lambda pair: (-pair[0], ordered.index(pair[1])))
    return lower_candidates[0][1]


def handle_refusal(model_id: str, req_class: str, reply_text: str) -> dict[str, Any]:
    models = load_simple_yaml(MODELS_YAML)
    classes = load_simple_yaml(CLASSES_YAML)
    refused, reason = detect_refusal(req_class, reply_text, classes)
    if not refused:
        return {
            "refused": False,
            "reason": "",
            "model": model_id,
            "class": req_class,
            "next_model": None,
            "demoted_24h": False,
        }

    now = time.time()
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    snippet = " ".join((reply_text or "").strip().split())[:200]
    entry = {
        "ts": ts,
        "epoch": now,
        "model": model_id,
        "class": req_class,
        "reason": reason,
        "snippet": snippet,
    }
    with REFUSALS_LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    count = _recent_refusal_count(model_id, req_class)
    demoted_24h = False
    if count >= 2:
        demotions = load_demotions()
        demotions[f"{model_id}:{req_class}"] = now + DEMOTION_SECONDS
        save_demotions(demotions)
        demoted_24h = True

    next_model = select_next_model(model_id, req_class, models, classes)
    return {
        "refused": True,
        "reason": reason,
        "model": model_id,
        "class": req_class,
        "refusal_count_24h": count,
        "demoted_24h": demoted_24h,
        "next_model": next_model,
    }


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        sys.stderr.write("usage: refuse.py <model_id> <class> [reply_text]\n")
        return 2
    model_id = argv[1]
    req_class = argv[2]
    reply_text = argv[3] if len(argv) >= 4 else sys.stdin.read()
    result = handle_refusal(model_id, req_class, reply_text)
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    return 0 if result["refused"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
