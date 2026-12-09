#!/usr/bin/env python3
"""Localhost-only HTTP SSE dispatcher on 127.0.0.1:8110."""

from __future__ import annotations

import json
import os
import queue
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import requests

from health import PORT, handle_health, preflight_key
from refuse import CLASSES_YAML, MODELS_YAML, handle_refusal, is_demoted, load_simple_yaml

HOST = "127.0.0.1"
HEARTBEAT_SECONDS = 15.0
QUEUE_CAP = 200

UPSTREAM_ENDPOINTS = {
    "local": os.environ.get("ROUTER_LOCAL_URL", "http://127.0.0.1:8080/v1/chat/completions"),
    "venice": os.environ.get("ROUTER_VENICE_URL", "https://api.venice.ai/api/v1/chat/completions"),
    "grok": os.environ.get("ROUTER_GROK_URL", "https://api.x.ai/v1/chat/completions"),
    "cursor": os.environ.get("ROUTER_CURSOR_URL", "https://api.cursor.com/v1/chat/completions"),
    "gemini": os.environ.get("ROUTER_GEMINI_URL", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"),
}

UPSTREAM_KEY_ENV = {
    "local": "",
    "venice": "VENICE_API_KEY",
    "grok": "XAI_API_KEY",
    "cursor": "CURSOR_API_KEY",
    "gemini": "GEMINI_API_KEY",
}


def format_sse(event: str, payload: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


def _collapse_queue(delta_q: queue.Queue[dict[str, Any]]) -> dict[str, Any]:
    drained: list[dict[str, Any]] = []
    while True:
        try:
            item = delta_q.get_nowait()
        except queue.Empty:
            break
        drained.append(item)
    combined = "".join(str(d.get("text") or "") for d in drained)
    summary = combined[:400] + ("..." if len(combined) > 400 else "")
    return {
        "collapsed": True,
        "count": len(drained),
        "summary": summary,
    }


def _enqueue_delta(delta_q: queue.Queue[dict[str, Any]], delta: dict[str, Any]) -> None:
    if delta_q.qsize() >= QUEUE_CAP:
        collapsed = _collapse_queue(delta_q)
        delta_q.put(collapsed)
    delta_q.put(delta)


def resolve_route(payload: dict[str, Any]) -> dict[str, Any]:
    models = load_simple_yaml(MODELS_YAML)
    classes = load_simple_yaml(CLASSES_YAML)
    req_class = str(payload.get("class") or "").strip()
    if req_class not in classes:
        return {"ok": False, "code": "unknown_class", "message": f"Unknown class: {req_class}", "next": "check classes.yaml"}
    cls_cfg = classes[req_class]
    candidates: list[str] = []
    for m in [cls_cfg.get("primary")] + list(cls_cfg.get("secondary") or []):
        if m and m in models and not is_demoted(str(m), req_class) and str(m) not in candidates:
            candidates.append(str(m))
    if not candidates:
        return {"ok": False, "code": "no_route", "message": f"All models demoted for {req_class}", "next": "clear demotions or retry later"}
    return {
        "ok": True,
        "class": req_class,
        "lane": cls_cfg.get("lane") or "consult",
        "route": candidates[0],
        "secondary": candidates[1:],
        "strictness": cls_cfg.get("strictness") or "none",
        "approval": bool(cls_cfg.get("approval", False)),
        "stream": bool(cls_cfg.get("stream", True)),
        "packet": str(payload.get("packet") or ""),
    }


def _call_upstream(route_id: str, packet: str, delta_q: queue.Queue[dict[str, Any]], stop_ev: threading.Event) -> dict[str, Any]:
    url = UPSTREAM_ENDPOINTS.get(route_id, "")
    if not url:
        return {"ok": False, "code": "bad_endpoint", "message": f"No endpoint for {route_id}", "text": ""}
    key_env = UPSTREAM_KEY_ENV.get(route_id, "")
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if key_env:
        api_key = os.environ.get(key_env, "").strip() or os.environ.get("ROUTER_API_KEY", "").strip()
        if not api_key:
            return {"ok": False, "code": "missing_key", "message": f"Missing env key for {route_id}", "text": ""}
        headers["Authorization"] = f"Bearer {api_key}"

    body = {
        "model": os.environ.get(f"ROUTER_MODEL_{route_id.upper()}", route_id),
        "messages": [{"role": "user", "content": packet}],
        "stream": True,
    }
    collected: list[str] = []
    try:
        with requests.post(url, headers=headers, json=body, stream=True, timeout=60) as resp:
            if resp.status_code >= 400:
                return {"ok": False, "code": f"http_{resp.status_code}", "message": f"Upstream status {resp.status_code}", "text": ""}
            for raw_line in resp.iter_lines(decode_unicode=True):
                if stop_ev.is_set():
                    break
                if not raw_line or not raw_line.startswith("data:"):
                    continue
                data_str = raw_line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                piece = (choices[0].get("delta") or {}).get("content") or ""
                if piece:
                    collected.append(piece)
                    _enqueue_delta(delta_q, {"route": route_id, "channel": "assistant", "text": piece})
    except requests.RequestException as exc:
        return {"ok": False, "code": "upstream_error", "message": str(exc), "text": "".join(collected)}
    return {"ok": True, "code": "ok", "message": "", "text": "".join(collected)}


def handle_stream_request(payload: dict[str, Any], writer: Any) -> dict[str, Any]:
    resolved = resolve_route(payload)
    if not resolved.get("ok"):
        err = {"code": resolved["code"], "message": resolved["message"], "next": resolved["next"]}
        writer(format_sse("error", err))
        return {"ok": False, "event": "error", "error": err}

    dispatch_payload = {
        "class": resolved["class"],
        "lane": resolved["lane"],
        "route": resolved["route"],
        "secondary": resolved["secondary"],
        "strictness": resolved["strictness"],
    }
    writer(format_sse("dispatch", dispatch_payload))

    if resolved["approval"]:
        gate_payload = {
            "class": resolved["class"],
            "route": resolved["route"],
            "approval_required": True,
            "packet": resolved["packet"][:200],
        }
        writer(format_sse("gate", gate_payload))
        writer(format_sse("done", {"status": "gated", "route": resolved["route"]}))
        return {"ok": True, "status": "gated", "dispatch": dispatch_payload}

    delta_q: queue.Queue[dict[str, Any]] = queue.Queue()
    stop_ev = threading.Event()
    result_box: dict[str, Any] = {}
    active_route = resolved["route"]

    def _worker(route_id: str) -> None:
        result_box["res"] = _call_upstream(route_id, resolved["packet"], delta_q, stop_ev)
        stop_ev.set()

    worker = threading.Thread(target=_worker, args=(active_route,), daemon=True)
    worker.start()

    last_hb = time.monotonic()
    while not stop_ev.is_set() or not delta_q.empty():
        try:
            item = delta_q.get(timeout=0.5)
            writer(format_sse("delta", item))
            last_hb = time.monotonic()
        except queue.Empty:
            now = time.monotonic()
            if now - last_hb >= HEARTBEAT_SECONDS:
                writer(b": heartbeat\n\n")
                last_hb = now

    worker.join(timeout=2.0)
    res = result_box.get("res") or {"ok": False, "code": "empty", "message": "No upstream result", "text": ""}
    if not res.get("ok"):
        next_route = resolved["secondary"][0] if resolved["secondary"] else None
        err = {"code": res["code"], "message": res["message"], "next": next_route}
        writer(format_sse("error", err))
        return {"ok": False, "status": "error", "error": err}

    refusal = handle_refusal(active_route, resolved["class"], res.get("text") or "")
    if refusal.get("refused"):
        err = {
            "code": "model_refusal",
            "message": f"{active_route} refused {resolved['class']} ({refusal['reason']})",
            "next": refusal.get("next_model"),
        }
        writer(format_sse("error", err))
        return {"ok": False, "status": "refused", "refusal": refusal}

    done_payload = {"status": "done", "route": active_route, "class": resolved["class"]}
    writer(format_sse("done", done_payload))
    return {"ok": True, "status": "done", "route": active_route, "class": resolved["class"]}


class RouterHTTPHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send_json(self, data: dict[str, Any], status: int = HTTPStatus.OK) -> dict[str, Any]:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return data

    def do_GET(self) -> dict[str, Any]:
        if self.path.split("?", 1)[0] == "/health":
            payload = handle_health()
            return self._send_json(payload, HTTPStatus.OK)
        return self._send_json({"code": "not_found", "message": "Not found", "next": None}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> dict[str, Any]:
        if self.path.split("?", 1)[0] != "/stream":
            return self._send_json({"code": "not_found", "message": "Not found", "next": None}, HTTPStatus.NOT_FOUND)
        try:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length)
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception as exc:
            return self._send_json({"code": "bad_json", "message": str(exc), "next": "send valid JSON"}, HTTPStatus.BAD_REQUEST)

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        def _write(chunk: bytes) -> None:
            self.wfile.write(chunk)
            self.wfile.flush()

        return handle_stream_request(payload, _write)


def run_server() -> dict[str, Any]:
    preflight = preflight_key(fail_fast=True)
    server = ThreadingHTTPServer((HOST, PORT), RouterHTTPHandler)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return {"ok": True, "host": HOST, "port": PORT, "preflight": preflight}


if __name__ == "__main__":
    run_server()
