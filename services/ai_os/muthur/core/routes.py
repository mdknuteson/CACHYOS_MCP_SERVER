"""USCSS Nostromo // MU-TH-UR 6000 — Core Public Shell, Static Assets, Auth, Health & Deck Registry."""

from __future__ import annotations

import time

import aios_grok_archive
import aios_services

from muthur.core.router import (
    CockpitHandler,
    Ctx,
    HttpError,
    route,
    route_inventory_by_deck,
)
from muthur.core.runtime import (
    KNOWLEDGE_DB,
    MATTER_PWA_MANIFEST,
    MEMORY_DB,
    PWA_ICON_SVG,
    PWA_MANIFEST,
    WEB_DIR,
    auth,
)


def _page(rel: str):
    def fn(c: Ctx) -> None:
        c.h.serve_web_file(rel)

    return fn


for _p, _f in (
    ("/", "index.html"),
    ("/ipad", "index.html"),
    ("/android", "index.html"),
    ("/ios", "index.html"),
    ("/ops", "ops.html"),
    ("/antigravity", "antigravity.html"),
    ("/console", "console.html"),
    ("/hmi", "hmi.html"),
    ("/eye", "eye.html"),
    ("/stash", "stash.html"),
    ("/rea", "rea.html"),
    ("/piano", "piano.html"),
    ("/home", "home.html"),
    ("/matter", "matter.html"),
    ("/matter/ipad", "matter.html"),
    ("/matter/android", "matter.html"),
    ("/matter/ios", "matter.html"),
    ("/google", "google.html"),
):
    route("GET", _p, public=True)(_page(_f))


@route("GET", "/static/", public=True, prefix=True)
def r_static(c: Ctx) -> None:
    c.h.serve_web_file(c.tail)


@route("GET", "/manifest.json", public=True)
def r_manifest(c: Ctx) -> None:
    c.h.send_bytes(200, "application/manifest+json; charset=utf-8", PWA_MANIFEST, {"Cache-Control": "no-cache"})


@route("GET", "/matter/manifest.json", public=True)
def r_matter_manifest(c: Ctx) -> None:
    c.h.send_bytes(200, "application/manifest+json; charset=utf-8", MATTER_PWA_MANIFEST, {"Cache-Control": "no-cache"})


@route("GET", "/sw.js", public=True)
def r_sw(c: Ctx) -> None:
    fp = WEB_DIR / "sw.js"
    if not fp.is_file():
        raise HttpError(404, "not found")
    c.h.send_bytes(
        200,
        "application/javascript; charset=utf-8",
        fp.read_bytes(),
        {"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


@route("GET", "/icon.svg", public=True)
def r_icon(c: Ctx) -> None:
    fp = WEB_DIR / "icons" / "muthur.svg"
    data = fp.read_bytes() if fp.is_file() else PWA_ICON_SVG
    c.h.send_bytes(200, "image/svg+xml", data, {"Cache-Control": "public, max-age=3600"})


@route("GET", "/matter/icon.svg", public=True)
def r_matter_icon_svg(c: Ctx) -> None:
    fp = WEB_DIR / "icons" / "matter.svg"
    data = fp.read_bytes() if fp.is_file() else PWA_ICON_SVG
    c.h.send_bytes(200, "image/svg+xml", data, {"Cache-Control": "public, max-age=3600"})


def _png_icon(filename: str):
    def fn(c: Ctx) -> None:
        fp = WEB_DIR / "icons" / filename
        if not fp.is_file():
            raise HttpError(404, "not found")
        c.h.send_bytes(200, "image/png", fp.read_bytes(), {"Cache-Control": "public, max-age=3600"})

    return fn


for _icon_route, _icon_file in (
    ("/apple-touch-icon.png", "muthur-180.png"),
    ("/icon-192.png", "muthur-192.png"),
    ("/icon-512.png", "muthur-512.png"),
    ("/matter/apple-touch-icon.png", "matter-180.png"),
    ("/matter/icon-192.png", "matter-192.png"),
    ("/matter/icon-512.png", "matter-512.png"),
):
    route("GET", _icon_route, public=True)(_png_icon(_icon_file))


@route("GET", "/health", public=True)
def r_health(c: Ctx) -> None:
    c.json(
        200,
        {
            "ok": True,
            "service": "nostromo-muthur-6000",
            "legacy_service": "aios-cockpit",
            "ts": int(time.time()),
        },
    )


@route("GET", "/api/muthur/decks")
def r_muthur_decks(c: Ctx) -> None:
    from muthur import DECK_MANIFEST

    inv = route_inventory_by_deck()
    decks = []
    for d in DECK_MANIFEST:
        did = d["id"]
        routes = inv.get(did, [])
        decks.append({**d, "route_count": len(routes), "routes": routes})
    c.json(
        200,
        {
            "ok": True,
            "vessel": "USCSS NOSTROMO",
            "mainframe": "MU-TH-UR 6000 // INTERFACE 2037",
            "corp": "WEYLAND-YUTANI CORP.",
            "deck_count": len(decks),
            "total_routes": sum(d["route_count"] for d in decks),
            "decks": decks,
        },
    )


@route("GET", "/ready")
def r_ready(c: Ctx) -> None:
    """Deep readiness: dependencies the mainframe actually needs."""
    def chk_http(url: str) -> bool:
        return aios_services.http_probe(url, timeout=2.0)

    checks = {
        "router": chk_http("http://127.0.0.1:8099/health"),
        "memory_db": MEMORY_DB.is_file(),
        "knowledge_db": KNOWLEDGE_DB.is_file(),
        "persona_dir": auth.PERSONA_DIR.is_dir(),
        "stash": chk_http("http://127.0.0.1:9999/healthz"),
    }
    required = ("router", "memory_db", "persona_dir")
    ok = all(checks[k] for k in required)
    c.json(200 if ok else 503, {"ok": ok, "checks": checks})


@route("GET", "/api/auth/status", public=True)
def r_auth_status(c: Ctx) -> None:
    info = c.h.auth_info
    c.json(
        200,
        {
            "ok": True,
            "pin_enabled": info["pin_enabled"],
            "authenticated": info["authorized"],
            "locked": not info["authorized"],
            "locked_reason": info["locked_reason"],
            "tier": info["tier"],
            "lan_policy": auth.LAN_POLICY,
        },
    )


def _secure_cookie(h: CockpitHandler) -> bool:
    return (h.headers.get("X-Forwarded-Proto", "") or "").lower() == "https" or bool(h.headers.get("Tailscale-User-Login"))


@route("POST", "/api/auth/login", public=True)
def r_auth_login(c: Ctx) -> None:
    peer = c.h.client_address[0] if c.h.client_address else ""
    allowed, retry = auth.login_allowed(peer)
    if not allowed:
        raise HttpError(429, f"too many attempts; retry in {retry}s", {"retry_after": retry})
    if not auth.pin_enabled():
        c.json(200, {"ok": True, "pin_enabled": False})
        return
    if auth.verify_pin(str(c.body.get("pin") or "")):
        auth.login_ok(peer)
        tok = auth.new_session()
        c.json(200, {"ok": True}, {"Set-Cookie": auth.cookie_header(tok, _secure_cookie(c.h))})
    else:
        auth.login_failed(peer)
        raise HttpError(403, "Invalid PIN")


@route("POST", "/api/auth/pin")
def r_auth_pin(c: Ctx) -> None:
    aios_grok_archive.ensure_persona_dir()
    res = auth.set_pin(str(c.body.get("pin") or ""))
    hdrs: dict[str, str] = {}
    if res.get("ok") and res.get("pin_enabled"):
        hdrs["Set-Cookie"] = auth.cookie_header(auth.new_session(), _secure_cookie(c.h))
    c.json(200 if res.get("ok") else 400, res, hdrs)
