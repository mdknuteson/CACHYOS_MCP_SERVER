"""Deterministic 23-class REA dispatcher, NSFW pre-ranking gate, packet normalization, and critique merge."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


class VideoUnsupportedError(Exception):
    """Raised when a still-only class (e.g. hw.photo) receives a video attachment -> HTTP 415 + next."""

    def __init__(self, message: str, next_class: str = "video.frames") -> None:
        super().__init__(message)
        self.code = 415
        self.next_class = next_class


class LaneViolationError(ValueError):
    """Raised if a remote model is ever scheduled into the reflex lane."""


# Complete 23-class REA route matrix
ROUTE_MATRIX: dict[str, dict[str, Any]] = {
    "creative.author": {
        "lane": "consult",
        "primary": "uncensored",
        "secondaries": ["grok"],
        "approval": False,
        "stream": "single",
        "nsfw_capable": True,
        "strictness": 3,
    },
    "creative.critique": {
        "lane": "deliberate",
        "primary": "gemini",
        "secondaries": ["uncensored"],
        "approval": False,
        "stream": "split",
        "nsfw_capable": True,
        "strictness": 5,
    },
    "creative.video.plan": {
        "lane": "deliberate",
        "primary": "deepthink",
        "secondaries": [],
        "approval": False,
        "stream": "single",
        "nsfw_capable": False,
        "strictness": 4,
    },
    "hw.photo": {
        "lane": "deliberate",
        "primary": "gemini",
        "secondaries": [],
        "approval": False,
        "stream": "single",
        "nsfw_capable": False,
        "strictness": 5,
    },
    "hw.manual": {
        "lane": "deliberate",
        "primary": "gemini",
        "secondaries": [],
        "approval": False,
        "stream": "single",
        "nsfw_capable": False,
        "strictness": 4,
    },
    "hw.compat": {
        "lane": "deliberate",
        "primary": "deepthink",
        "secondaries": [],
        "approval": False,
        "stream": "single",
        "nsfw_capable": False,
        "strictness": 4,
    },
    "hw.price": {
        "lane": "consult",
        "primary": "grok",
        "secondaries": [],
        "approval": False,
        "stream": "single",
        "nsfw_capable": False,
        "strictness": 3,
    },
    "hw.verdict": {
        "lane": "consult",
        "primary": "uncensored",
        "secondaries": [],
        "approval": False,
        "stream": "single",
        "nsfw_capable": True,
        "strictness": 3,
    },
    "prefs.extract": {
        "lane": "consult",
        "primary": "uncensored",
        "secondaries": [],
        "approval": True,
        "stream": "single",
        "nsfw_capable": True,
        "strictness": 5,
    },
    "prefs.schema": {
        "lane": "deliberate",
        "primary": "deepthink",
        "secondaries": [],
        "approval": True,
        "stream": "single",
        "nsfw_capable": False,
        "strictness": 5,
    },
    "prefs.retrieve": {
        "lane": "reflex",
        "primary": "local",
        "secondaries": [],
        "approval": False,
        "stream": "buffered",
        "nsfw_capable": True,
        "strictness": 4,
    },
    "piano.pattern": {
        "lane": "reflex",
        "primary": "local",
        "secondaries": ["uncensored"],
        "approval": False,
        "stream": "buffered",
        "nsfw_capable": True,
        "strictness": 4,
    },
    "piano.theory": {
        "lane": "deliberate",
        "primary": "deepthink",
        "secondaries": [],
        "approval": False,
        "stream": "single",
        "nsfw_capable": False,
        "strictness": 4,
    },
    "piano.score": {
        "lane": "deliberate",
        "primary": "gemini",
        "secondaries": [],
        "approval": False,
        "stream": "single",
        "nsfw_capable": False,
        "strictness": 5,
    },
    "logs.triage": {
        "lane": "reflex",
        "primary": "local",
        "secondaries": [],
        "approval": False,
        "stream": "buffered",
        "nsfw_capable": True,
        "strictness": 4,
    },
    "logs.forensics": {
        "lane": "deliberate",
        "primary": "deepthink",
        "secondaries": ["gemini"],
        "approval": False,
        "stream": "single",
        "nsfw_capable": False,
        "strictness": 5,
    },
    "logs.stuck": {
        "lane": "consult",
        "primary": "uncensored",
        "secondaries": [],
        "approval": False,
        "stream": "single",
        "nsfw_capable": True,
        "strictness": 3,
    },
    "tuning.design": {
        "lane": "deliberate",
        "primary": "deepthink",
        "secondaries": [],
        "approval": False,
        "stream": "single",
        "nsfw_capable": False,
        "strictness": 4,
    },
    "tuning.execute": {
        "lane": "reflex",
        "primary": "local",
        "secondaries": [],
        "approval": True,
        "stream": "buffered",
        "nsfw_capable": True,
        "strictness": 5,
    },
    "tuning.pick": {
        "lane": "consult",
        "primary": "uncensored",
        "secondaries": [],
        "approval": False,
        "stream": "single",
        "nsfw_capable": True,
        "strictness": 3,
    },
    "video.frames": {
        "lane": "deliberate",
        "primary": "gemini",
        "secondaries": [],
        "approval": False,
        "stream": "single",
        "nsfw_capable": False,
        "strictness": 5,
    },
    "video.motion": {
        "lane": "reflex",
        "primary": "local",
        "secondaries": [],
        "approval": False,
        "stream": "buffered",
        "nsfw_capable": True,
        "strictness": 5,
    },
    "video.interpret": {
        "lane": "deliberate",
        "primary": "deepthink",
        "secondaries": [],
        "approval": False,
        "stream": "single",
        "nsfw_capable": False,
        "strictness": 5,
    },
}

_PLEASANTRY_RE = re.compile(
    r"^(?:(?:hey|hi|hello|please|thanks|thank you|could you|can you|would you|yo|ok|okay)[,\s!.:-]*)+",
    re.IGNORECASE,
)

_EXPLICIT_RE = re.compile(
    r"\b(nsfw|explicit|nude|naked|erotic|uncensored|lustify|wan|sex|lingerie|boudoir|anatomy|nipple|genital)\b",
    re.IGNORECASE,
)

_MEDIA_GEN_VIDEO_RE = re.compile(
    r"\b(generate\s+(?:a\s+)?video|animate|wan\s*3|make\s+(?:a\s+)?(?:video|clip)|render\s+(?:a\s+)?(?:video|clip)|text[- ]to[- ]video|image[- ]to[- ]video)\b",
    re.IGNORECASE,
)

_MEDIA_GEN_IMAGE_RE = re.compile(
    r"\b(generate\s+(?:an?\s+)?(?:image|photo|pic|picture|still)|render\s+(?:an?\s+)?(?:image|photo|frame)|draw\s+|lustify|make\s+(?:an?\s+)?(?:image|photo|picture))\b",
    re.IGNORECASE,
)

_DOMAIN_RULES: list[tuple[str, re.Pattern[str], float]] = [
    ("video.motion", re.compile(r"\b(ssim|optical[- ]?flow|histogram\s+drift|motion\s+metric|frame[- ]pair|video\.motion)\b", re.I), 0.92),
    ("video.frames", re.compile(r"\b(extract\s+frames|video\.frames|cadence|scene\s+cuts?\s+frames)\b", re.I), 0.90),
    ("video.interpret", re.compile(r"\b(video\.interpret|interpret\s+(?:motion|metrics)|drift.*flip.*physics|metric\s+series)\b", re.I), 0.90),
    ("creative.video.plan", re.compile(r"\b(video\s+plan|storyboard|shot\s+list|camera\s+motion\s+plan|wan\s+plan)\b", re.I), 0.86),
    ("creative.critique", re.compile(r"\b(critique|anatomy\s+check|composition\s+check|digit\s+count|framing\s+pass|inspect\s+frame)\b", re.I), 0.88),
    ("creative.author", re.compile(r"\b(prompt|write\s+(?:a\s+)?(?:story|prose|scene|prompt)|generate\s+(?:an?\s+)?(?:image|video|photo|clip)|render|animate|lustify|wan)\b", re.I), 0.84),
    ("hw.photo", re.compile(r"\b(silkscreen|board\s+photo|pcb|pinout|label\s+ocr|read\s+label)\b", re.I), 0.88),
    ("hw.manual", re.compile(r"\b(datasheet|manual|spec\s+sheet|service\s+manual|pin\s+table)\b", re.I), 0.85),
    ("hw.compat", re.compile(r"\b(compat|compatibility|dimm|pcie\s+lanes|psu\s+wattage|ecc|socket|fitment)\b", re.I), 0.84),
    ("hw.price", re.compile(r"\b(price|cost|ebay|in\s+stock|availability|msrp|cheapest|buy)\b", re.I), 0.85),
    ("hw.verdict", re.compile(r"\b(verdict|worth\s+it|buy\s+or\s+skip|blunt\s+take|roast\s+this\s+build)\b", re.I), 0.82),
    ("prefs.extract", re.compile(r"\b(save\s+pref|update\s+pref|remember\s+(?:that|my)|set\s+preference|extract\s+pref|change\s+pref)\b", re.I), 0.88),
    ("prefs.schema", re.compile(r"\b(prefs?\s+schema|yaml\s+schema|preference\s+schema)\b", re.I), 0.90),
    ("prefs.retrieve", re.compile(r"\b(show\s+prefs?|get\s+prefs?|what\s+are\s+my\s+prefs?|retrieve\s+prefs?|current\s+prefs?)\b", re.I), 0.90),
    ("piano.pattern", re.compile(r"\b(midi|cc\s+map|arpeggio|chord\s+pattern|piano\s+pattern|voicing\s+pattern)\b", re.I), 0.88),
    ("piano.theory", re.compile(r"\b(music\s+theory|harmony|counterpoint|modulation|chord\s+progression\s+analysis)\b", re.I), 0.86),
    ("piano.score", re.compile(r"\b(sheet\s+music|piano\s+score|measure\s+\d+|treble\s+clef|bass\s+clef)\b", re.I), 0.88),
    ("logs.forensics", re.compile(r"\b(correlate\s+logs|multi[- ]file\s+log|root\s+cause|forensics|stack\s+trace\s+correlation)\b", re.I), 0.88),
    ("logs.stuck", re.compile(r"\b(stuck|wedged|deadlock|hung\s+service|why\s+won't\s+it|blunt\s+diagnosis)\b", re.I), 0.82),
    ("logs.triage", re.compile(r"\b(triage|journalctl|systemd|syslog|dmesg|error\s+log|warning\s+log|traceback)\b", re.I), 0.84),
    ("tuning.execute", re.compile(r"\b(apply\s+tuning|execute\s+tuning|set\s+sysctl|run\s+aios-ctl|apply\s+threshold|rollback)\b", re.I), 0.90),
    ("tuning.design", re.compile(r"\b(tuning\s+plan|benchmark\s+design|llama\s+threads|numa\s+tuning|sysctl\s+design)\b", re.I), 0.85),
    ("tuning.pick", re.compile(r"\b(pick\s+winner|which\s+preset|compare\s+runs|choose\s+tuning)\b", re.I), 0.83),
]


def _attachment_kinds(attachments: list[dict[str, Any]]) -> set[str]:
    kinds: set[str] = set()
    for att in attachments or []:
        mime = str(att.get("mime") or att.get("content_type") or "").lower()
        name = str(att.get("name") or att.get("path") or "").lower()
        kind = str(att.get("kind") or "").lower()
        if kind in ("video", "image", "audio", "log", "score", "board"):
            kinds.add(kind)
            continue
        if mime.startswith("video/") or name.endswith((".mp4", ".mov", ".mkv", ".webm", ".avi")):
            kinds.add("video")
        elif mime.startswith("image/") or name.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
            kinds.add("image")
        elif name.endswith((".log", ".txt", ".json", ".jsonl")) or mime.startswith("text/"):
            kinds.add("log")
    return kinds


def normalize_packet(
    raw_text: str,
    prefs: dict[str, Any] | None = None,
    context_facts: list[str] | None = None,
    hard_limits: list[str] | None = None,
) -> dict[str, Any]:
    """Strip pleasantries, state one-line goal, carry relevant prefs, hard limits, and <=3 facts."""
    cleaned = " ".join((raw_text or "").strip().split())
    goal = _PLEASANTRY_RE.sub("", cleaned).strip() or cleaned
    if len(goal) > 280:
        goal = goal[:277].rstrip() + "..."
    facts = [str(f).strip() for f in (context_facts or []) if str(f).strip()][-3:]
    limits = [str(l).strip() for l in (hard_limits or []) if str(l).strip()]
    if not limits:
        limits = [
            "Never apply changes without human approval",
            "Never route remote models into the reflex lane",
        ]
    relevant_prefs = dict(prefs or {})
    return {
        "goal": goal,
        "raw": raw_text or "",
        "prefs": relevant_prefs,
        "hard_limits": limits,
        "facts": facts,
    }


def _detect_media_intent(text: str, explicit_media: str | None = None) -> str | None:
    em = (explicit_media or "").strip().lower()
    if em in ("image", "video"):
        return em
    if _MEDIA_GEN_VIDEO_RE.search(text or ""):
        return "video"
    if _MEDIA_GEN_IMAGE_RE.search(text or ""):
        return "image"
    return None


def assert_lane_invariants(lane: str, route_traits: list[str], traits_info: dict[str, Any]) -> None:
    """Hard rule: a remote model in the reflex lane is always a bug."""
    if lane == "reflex":
        for tr in route_traits:
            if tr != "local":
                raise LaneViolationError(f"Reflex lane violation: remote trait '{tr}' cannot run in reflex lane")
            chain = (traits_info.get("chains") or {}).get(tr) or []
            for ep in chain:
                if not ep.get("local", False):
                    raise LaneViolationError(f"Reflex lane violation: non-local endpoint {ep.get('model')} in reflex lane")


def classify_and_route(
    packet_text: str,
    attachments: list[dict[str, Any]] | None = None,
    explicit_class: str | None = None,
    nsfw: bool = False,
    traits_info: dict[str, Any] | None = None,
    prefs: dict[str, Any] | None = None,
    context_facts: list[str] | None = None,
    generate_media: str | None = None,
) -> dict[str, Any]:
    """Classify request in spec order and emit canonical Dispatch Record."""
    atts = list(attachments or [])
    att_kinds = _attachment_kinds(atts)
    text = (packet_text or "").strip()
    explicit_cls = (explicit_class or "").strip()

    # Step 1: Attachment type first + explicit video-on-still 415 rule
    if explicit_cls == "hw.photo" and "video" in att_kinds:
        raise VideoUnsupportedError(
            "hw.photo does not ingest video; decompose with video.frames first.",
            next_class="video.frames",
        )

    chosen_class: str | None = None
    confidence = 0.0
    clarify_question: str | None = None

    if explicit_cls:
        if explicit_cls not in ROUTE_MATRIX:
            raise ValueError(f"Unknown REA class: {explicit_cls}")
        chosen_class = explicit_cls
        confidence = 1.0
    else:
        # Attachment-first priority
        if "video" in att_kinds:
            if re.search(r"\b(pcb|board|silkscreen|pinout|hw\.photo)\b", text, re.I):
                raise VideoUnsupportedError(
                    "hw.photo does not ingest video; decompose with video.frames first.",
                    next_class="video.frames",
                )
            if re.search(r"\b(motion|ssim|flow|drift|metric|continuity)\b", text, re.I):
                chosen_class, confidence = "video.motion", 0.95
            else:
                chosen_class, confidence = "video.frames", 0.92
        elif "board" in att_kinds:
            chosen_class, confidence = "hw.photo", 0.92
        elif "score" in att_kinds:
            chosen_class, confidence = "piano.score", 0.92
        elif "image" in att_kinds:
            if re.search(r"\b(board|pcb|silkscreen|chip|pinout|label|motherboard|dimm|psu|gpu)\b", text, re.I):
                chosen_class, confidence = "hw.photo", 0.90
            elif re.search(r"\b(score|sheet\s+music|clef|measure|notes)\b", text, re.I):
                chosen_class, confidence = "piano.score", 0.90
            elif re.search(r"\b(animate|video|edit|generate|render|prompt)\b", text, re.I):
                chosen_class, confidence = "creative.author", 0.85
            else:
                chosen_class, confidence = "creative.critique", 0.88
        elif "log" in att_kinds:
            if len(text) > 1800 or re.search(r"\b(correlate|forensics|multi[- ]file|root\s+cause)\b", text, re.I):
                chosen_class, confidence = "logs.forensics", 0.88
            else:
                chosen_class, confidence = "logs.triage", 0.88

        # Step 2: Domain + sub-class scoring if attachment didn't decide
        if chosen_class is None:
            hits: list[tuple[str, float, int]] = []
            for cls_name, rx, score in _DOMAIN_RULES:
                if rx.search(text):
                    hits.append((cls_name, score, ROUTE_MATRIX[cls_name]["strictness"]))
            if hits:
                # Sort by score desc, then stricter output contract desc
                hits.sort(key=lambda h: (h[1], h[2]), reverse=True)
                top = hits[0]
                if len(hits) >= 2 and abs(hits[0][1] - hits[1][1]) < 0.02 and hits[0][2] == hits[1][2]:
                    # Genuine tie -> confidence below threshold, ask human one question
                    chosen_class = top[0]
                    confidence = 0.55
                    clarify_question = (
                        f"Request ties between `{hits[0][0]}` and `{hits[1][0]}`. "
                        f"Which class should handle this?"
                    )
                else:
                    chosen_class = top[0]
                    confidence = top[1]
            else:
                # Unclear domain -> low confidence human gate
                chosen_class = "hw.verdict"
                confidence = 0.45
                clarify_question = (
                    "Intent is ambiguous (confidence < 0.7). Clarify the target domain "
                    "(creative, hw, prefs, piano, logs, tuning, or video) in one line."
                )

    spec = ROUTE_MATRIX[chosen_class]
    lane = spec["lane"]
    primary_trait = spec["primary"]
    secondaries = list(spec["secondaries"])

    # Step 3: NSFW gate — filter to NSFW-capable traits BEFORE ranking
    is_creative = chosen_class.startswith("creative.")
    nsfw_effective = bool(nsfw) or (is_creative and bool(_EXPLICIT_RE.search(text)))
    media_kind = _detect_media_intent(text, generate_media) if chosen_class == "creative.author" else None
    if generate_media in ("image", "video") and chosen_class == "creative.author":
        media_kind = generate_media

    nsfw_traits = set((traits_info or {}).get("nsfw_capable_traits") or ["local", "uncensored", "uncensored_vision", "image_gen", "video_gen"])
    route_traits: list[str] = [primary_trait]
    if nsfw_effective:
        # Filter before ranking: if primary isn't nsfw-capable (except creative.critique where anat is uncensored),
        # switch primary to uncensored (never remote into reflex)
        if chosen_class == "creative.critique":
            route_traits = [primary_trait, "uncensored"]
        elif primary_trait not in nsfw_traits:
            if lane == "reflex":
                route_traits = ["local"]
            else:
                route_traits = ["uncensored"]
        else:
            route_traits = [primary_trait]
        # Required anatomy secondary on explicit creative work
        if chosen_class == "creative.author" and "anat" not in secondaries:
            secondaries = list(dict.fromkeys([*secondaries, "uncensored"]))
    else:
        if chosen_class == "creative.critique":
            route_traits = [primary_trait, "uncensored"]

    # Hard invariant: reflex lane is strictly local-only
    assert_lane_invariants(lane, route_traits, traits_info or {})

    # Step 4: Human gates (approval class, confidence < 0.7, or media spend gate)
    needs_human = False
    gate_reason: str | None = None
    revert_required = False

    if confidence < 0.7:
        needs_human = True
        gate_reason = "low_confidence"
    elif spec["approval"]:
        needs_human = True
        gate_reason = f"approval_required:{chosen_class}"
        revert_required = True
    elif media_kind in ("image", "video"):
        needs_human = True
        gate_reason = f"spend_gate:venice_{media_kind}"
        revert_required = True

    norm = normalize_packet(text, prefs=prefs, context_facts=context_facts)
    att_ids = [str(a.get("id") or a.get("name") or f"a{i+1}") for i, a in enumerate(atts)]

    return {
        "class": chosen_class,
        "lane": lane,
        "route": route_traits,
        "secondaries": secondaries,
        "stream": spec["stream"],
        "approval": bool(spec["approval"]),
        "nsfw": nsfw_effective,
        "media_kind": media_kind,
        "confidence": round(confidence, 2),
        "packet": norm["goal"],
        "normalized": norm,
        "attachments": att_ids,
        "needs_human": needs_human,
        "gate_reason": gate_reason,
        "clarify_question": clarify_question,
        "revert_required": revert_required,
    }


def extract_critique_fields(text: str) -> dict[str, Any]:
    """Parse structured PASS/FAIL verdict and critical anatomy failure flags from handler output."""
    s = text or ""
    verdict = "PASS"
    if re.search(r"\bREGENERATE\b", s, re.I):
        verdict = "REGENERATE"
    elif re.search(r"\bFAIL\b", s, re.I):
        verdict = "FAIL"
    elif re.search(r"\bREVISE\b", s, re.I):
        verdict = "REVISE"

    critical_flags: list[str] = []
    if verdict in ("FAIL", "REGENERATE"):
        if re.search(r"\b(digit\s*count|extra\s+finger|missing\s+finger|six\s+finger|fused\s+finger|hands?.*fail|finger\s+count)\b", s, re.I):
            critical_flags.append("digit_count")
        if re.search(r"\b(placement|anatomical\s+placement|detached\s+limb|misplaced|wrong\s+joint|twisted\s+limb)\b", s, re.I):
            critical_flags.append("placement")
        if re.search(r"\b(identity|wrong\s+face|face\s+drift|likeness\s+fail|identity\s+mismatch)\b", s, re.I):
            critical_flags.append("identity")
    return {"status": verdict, "critical_flags": critical_flags}


def merge_critique(comp: dict[str, Any], anat: dict[str, Any], pass_num: int = 1) -> dict[str, Any]:
    """Merge creative.critique comp + anat outputs per strict spec rules.

    Rules:
    - Anatomy overrides composition wherever they touch (FAIL on anat beats PASS on comp).
    - Anatomy FAIL on digit_count, placement, or identity -> REGENERATE regardless of comp score.
    - Cap the revise loop at 2 passes.
    """
    comp_status = str(comp.get("status") or "PASS").upper()
    anat_status = str(anat.get("status") or "PASS").upper()
    crit_flags = [str(f).lower() for f in (anat.get("critical_flags") or [])]

    critical_hit = any(f in ("digit_count", "placement", "identity") for f in crit_flags)
    override_reason = ""

    if anat_status == "REGENERATE" or (anat_status == "FAIL" and critical_hit):
        verdict = "REGENERATE"
        override_reason = f"Anatomy critical FAIL ({', '.join(crit_flags) or 'severe'}) overrides composition ({comp_status})."
    elif anat_status == "FAIL":
        if pass_num >= 2:
            verdict = "REGENERATE"
            override_reason = "Anatomy FAIL after max 2 revise passes -> REGENERATE."
        else:
            verdict = "REVISE"
            override_reason = f"Anatomy FAIL overrides composition ({comp_status})."
    elif comp_status in ("FAIL", "REVISE") or anat_status == "REVISE":
        if pass_num >= 2:
            verdict = "REGENERATE"
            override_reason = "Revise loop capped at 2 passes -> REGENERATE."
        else:
            verdict = "REVISE"
            override_reason = "Composition/minor revision requested."
    else:
        verdict = "PASS"
        override_reason = "Both composition and anatomy passed."

    return {
        "verdict": verdict,
        "comp_status": comp_status,
        "anat_status": anat_status,
        "critical_flags": crit_flags,
        "pass_num": pass_num,
        "max_passes": 2,
        "reason": override_reason,
    }
