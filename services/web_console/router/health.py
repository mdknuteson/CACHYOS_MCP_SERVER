#!/usr/bin/env python3
"""Health endpoint and fail-fast API key preflight with SHA-256 fingerprint logging."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import requests

from refuse import CLASSES_YAML, MODELS_YAML, is_demoted, load_simple_yaml

HOST = "127.0.0.1"
PORT = 8110
KEY_ENV_NAMES = ("ROUTER_API_KEY", "VENICE_API_KEY", "XAI_API_KEY", "CURSOR_API_KEY", "GEMINI_API_KEY")


def _active_key() -> tuple[str, str]:
    for name in KEY_ENV_NAMES:
        val = os.environ.get(name, "").strip()
        if val:
            return name, val
    return "", ""


def key_fingerprint(raw_key: str) -> str:
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:12]
    return f"sha256:{digest}"


def preflight_key(fail_fast: bool = True) -> dict[str, Any]:
    env_name, raw_key = _active_key()
    if not raw_key:
        sys.stderr.write("[health] key=missing\n")
        if fail_fast:
            raise SystemExit(1)
        return {"key": "missing", "env": "", "fingerprint": ""}
    fp = key_fingerprint(raw_key)
    sys.stderr.write(f"[health] key=ok env={env_name} fingerprint={fp}\n")
    probe_url = os.environ.get("ROUTER_PREFLIGHT_URL", "").strip()
    if probe_url:
        try:
            resp = requests.get(probe_url, headers={"Authorization": f"Bearer {raw_key}"}, timeout=5)
            if resp.status_code >= 400:
                sys.stderr.write(f"[health] preflight_http={resp.status_code} fingerprint={fp}\n")
                if fail_fast:
                    raise SystemExit(1)
                return {"key": "missing", "env": env_name, "fingerprint": fp}
        except requests.RequestException:
            sys.stderr.write(f"[health] preflight_error fingerprint={fp}\n")
            if fail_fast:
                raise SystemExit(1)
            return {"key": "missing", "env": env_name, "fingerprint": fp}
    return {"key": "ok", "env": env_name, "fingerprint": fp}


def models_per_class() -> dict[str, list[str]]:
    models = load_simple_yaml(MODELS_YAML)
    classes = load_simple_yaml(CLASSES_YAML)
    out: dict[str, list[str]] = {}
    for cls_name, cls_cfg in classes.items():
        ordered: list[str] = []
        for m in [cls_cfg.get("primary")] + list(cls_cfg.get("secondary") or []):
            if m and str(m) in models and not is_demoted(str(m), cls_name) and str(m) not in ordered:
                ordered.append(str(m))
        out[cls_name] = ordered
    return out


def handle_health() -> dict[str, Any]:
    _, raw_key = _active_key()
    return {
        "key": "ok" if raw_key else "missing",
        "models": models_per_class(),
        "port": PORT,
    }


class HealthHTTPHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_GET(self) -> dict[str, Any]:
        if self.path.split("?", 1)[0] == "/health":
            data = handle_health()
            status = HTTPStatus.OK
        else:
            data = {"code": "not_found", "message": "Not found"}
            status = HTTPStatus.NOT_FOUND
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return data


def main() -> int:
    preflight_key(fail_fast=True)
    if "--serve" in sys.argv:
        server = ThreadingHTTPServer((HOST, PORT), HealthHTTPHandler)
        try:
            server.serve_forever()
        finally:
            server.server_close()
        return 0
    sys.stdout.write(json.dumps(handle_health(), ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
