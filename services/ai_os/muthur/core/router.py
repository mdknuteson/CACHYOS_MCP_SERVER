"""USCSS Nostromo // MU-TH-UR 6000 — Routing Registry & HTTP Request Handler."""

from __future__ import annotations

import http.server
import json
import mimetypes
import sys
import time
import traceback
import urllib.parse
from pathlib import Path
from typing import Any

from muthur.core.runtime import MAX_BODY_BYTES, WEB_DIR, auth, get_compat_attr


class HttpError(Exception):
    def __init__(self, code: int, message: str, extra: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra or {}


class Ctx:
    """Per-request context handed to route functions."""

    def __init__(self, h: "CockpitHandler", method: str, path: str, qs: dict[str, list[str]], tail: str) -> None:
        self.h = h
        self.method = method
        self.path = path
        self.qs = qs
        self.tail = tail  # remainder after the matched prefix (prefix routes only)
        self._body: dict[str, Any] | None = None

    def q(self, name: str, default: str = "") -> str:
        return self.qs.get(name, [default])[0]

    def qi(self, name: str, default: int, lo: int | None = None, hi: int | None = None) -> int:
        try:
            v = int(self.qs.get(name, [str(default)])[0])
        except ValueError:
            v = default
        if lo is not None:
            v = max(lo, v)
        if hi is not None:
            v = min(hi, v)
        return v

    @property
    def body(self) -> dict[str, Any]:
        if self._body is None:
            self._body = self.h.read_json()
        return self._body

    def json(self, code: int, obj: Any, headers: dict[str, str] | None = None) -> None:
        self.h.send_json(code, obj, headers)


_EXACT: dict[tuple[str, str], tuple[Any, bool]] = {}
_PREFIX: list[tuple[str, str, Any, bool]] = []
_ROUTE_DECK: dict[tuple[str, str, bool], str] = {}


def route(method: str, path: str, *, public: bool = False, prefix: bool = False):
    def deco(fn):
        deck = fn.__module__ if hasattr(fn, "__module__") else "muthur.core"
        if prefix:
            # Replace if re-registered during reload
            _PREFIX[:] = [r for r in _PREFIX if not (r[0] == method and r[1] == path)]
            _PREFIX.append((method, path, fn, public))
            _PREFIX.sort(key=lambda r: -len(r[1]))  # longest prefix wins
        else:
            _EXACT[(method, path)] = (fn, public)
        _ROUTE_DECK[(method, path, prefix)] = deck
        return fn

    return deco


def find_route(method: str, path: str) -> tuple[Any, bool, str] | None:
    hit = _EXACT.get((method, path))
    if hit:
        return hit[0], hit[1], ""
    for m, pre, fn, public in _PREFIX:
        if m == method and path.startswith(pre):
            return fn, public, path[len(pre):]
    return None


def route_inventory_by_deck() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for (method, path, is_prefix), mod in sorted(_ROUTE_DECK.items()):
        parts = mod.split(".")
        deck = parts[1] if len(parts) >= 2 and parts[0] == "muthur" else mod
        suffix = "*" if is_prefix else ""
        out.setdefault(deck, []).append(f"{method} {path}{suffix}")
    return out


class CockpitHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    auth_info: dict[str, Any]

    # ---- low-level IO ----

    def send_bytes(self, code: int, ctype: str, body: bytes, extra_headers: dict[str, str] | None = None) -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_json(self, code: int, obj: Any, extra_headers: dict[str, str] | None = None) -> None:
        self.send_bytes(code, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False).encode("utf-8"), extra_headers)

    def read_json(self) -> dict[str, Any]:
        ln = int(self.headers.get("Content-Length", "0") or 0)
        if ln <= 0:
            return {}
        max_body = int(get_compat_attr("MAX_BODY_BYTES", MAX_BODY_BYTES))
        if ln > max_body:
            # drain nothing, close the connection: avoids reading attacker-sized bodies
            self.close_connection = True
            raise HttpError(413, f"request body too large (max {max_body // (1024 * 1024)} MB)")
        raw = self.rfile.read(ln).decode("utf-8", errors="replace")
        try:
            val = json.loads(raw) if raw.strip() else {}
        except ValueError as exc:
            raise HttpError(400, f"invalid json: {exc}")
        if not isinstance(val, dict):
            raise HttpError(400, "invalid json: object expected")
        return val

    def send_file(self, fp: Path, ctype: str, extra_headers: dict[str, str] | None = None) -> None:
        """Stream a file with HTTP Range support (video seeking, iOS Safari)."""
        try:
            size = fp.stat().st_size
        except OSError:
            raise HttpError(404, "file not found")
        start, end, status = 0, size - 1, 200
        rng = (self.headers.get("Range") or "").strip()
        if rng.startswith("bytes=") and size > 0:
            a, _, b = rng[6:].split(",")[0].strip().partition("-")
            try:
                if a == "":
                    start = max(size - int(b), 0)
                else:
                    start = int(a)
                    end = int(b) if b else size - 1
            except ValueError:
                start, end = 1, 0
            if start > end or start >= size:
                self.send_bytes(416, "application/json; charset=utf-8", b'{"ok":false,"error":"range not satisfiable"}', {"Content-Range": f"bytes */{size}"})
                return
            end = min(end, size - 1)
            status = 206
        length = end - start + 1 if size else 0
        try:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            with fp.open("rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(262144, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def serve_web_file(self, rel_path: str) -> None:
        fp = (WEB_DIR / rel_path).resolve()
        if not fp.is_relative_to(WEB_DIR.resolve()) or not fp.is_file():
            raise HttpError(404, "not found")
        mime, _ = mimetypes.guess_type(str(fp))
        ctype = (mime or "application/octet-stream") + ("; charset=utf-8" if (mime or "").startswith(("text/", "application/javascript")) else "")
        self.send_bytes(200, ctype, fp.read_bytes(), {"Cache-Control": "no-cache"})

    # ---- dispatch ----

    def _dispatch(self, method: str) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        peer = self.client_address[0] if self.client_address else ""
        try:
            found = find_route(method, path)
            if not found:
                raise HttpError(404, "not found")
            fn, public, tail = found
            self.auth_info = auth.evaluate(peer, self.headers)
            if not public and not self.auth_info["authorized"]:
                raise HttpError(
                    401,
                    "PIN authentication required" if self.auth_info["pin_enabled"] else "LAN access locked",
                    {"pin_required": self.auth_info["pin_enabled"], "locked_reason": self.auth_info["locked_reason"]},
                )
            fn(Ctx(self, method, path, qs, tail))
        except HttpError as exc:
            self.send_json(exc.code, {"ok": False, "error": exc.message, **exc.extra})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # unexpected: log with trace, return an opaque error id
            err_id = f"e{int(time.time() * 1000) % 10_000_000}"
            print(f"[muthur] {method} {path} -> 500 {err_id}: {exc}\n{traceback.format_exc()}", file=sys.stderr, flush=True)
            self.send_json(500, {"ok": False, "error": "internal error", "error_id": err_id})

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def log_message(self, fmt: str, *args: Any) -> None:
        pass
