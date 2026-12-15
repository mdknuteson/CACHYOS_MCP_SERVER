"""HTTP bridge to local Streamable HTTP MCP with pooled ClientSession."""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import os
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:3000/mcp")
TOKEN = os.environ["BRIDGE_TOKEN"]
MCP_TOKEN = os.environ.get("AIOS_MCP_TOKEN", "").strip()

_LOCK = asyncio.Lock()
_STACK: contextlib.AsyncExitStack | None = None
_SESSION: ClientSession | None = None


def auth(t: str) -> None:
    if not hmac.compare_digest(t, TOKEN):
        raise HTTPException(401)


async def _close_session() -> None:
    global _STACK, _SESSION
    _SESSION = None
    if _STACK is not None:
        stack, _STACK = _STACK, None
        with contextlib.suppress(Exception):
            await stack.aclose()


async def _get_session() -> ClientSession:
    global _STACK, _SESSION
    if _SESSION is not None:
        return _SESSION
    stack = contextlib.AsyncExitStack()
    try:
        headers = {"Authorization": f"Bearer {MCP_TOKEN}"} if MCP_TOKEN else None
        r, w, _ = await stack.enter_async_context(streamablehttp_client(MCP_URL, headers=headers))
        session = await stack.enter_async_context(ClientSession(r, w))
        await session.initialize()
    except Exception:
        await stack.aclose()
        raise
    _STACK, _SESSION = stack, session
    return session


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI):
    try:
        yield
    finally:
        async with _LOCK:
            await _close_session()


app = FastAPI(lifespan=_lifespan)


@app.get("/s/{token}/tools")
async def tools(token: str) -> list[dict[str, Any]]:
    auth(token)
    async with _LOCK:
        try:
            s = await _get_session()
            res = await s.list_tools()
        except Exception:
            await _close_session()
            s = await _get_session()
            res = await s.list_tools()
        return [{"name": t.name, "description": t.description, "schema": t.inputSchema} for t in res.tools]


@app.post("/s/{token}/call/{name}")
async def call(token: str, name: str, request: Request) -> JSONResponse:
    auth(token)
    args: dict[str, Any] = {}
    for k, v in request.query_params.items():
        try:
            args[k] = json.loads(v)
        except json.JSONDecodeError:
            args[k] = v
    raw = await request.body()
    if raw:
        try:
            body = json.loads(raw)
        except ValueError as exc:
            raise HTTPException(400, "invalid JSON body") from exc
        if isinstance(body, dict):
            args.update(body)
    async with _LOCK:
        try:
            s = await _get_session()
            res = await s.call_tool(name, args)
        except Exception:
            await _close_session()
            s = await _get_session()
            res = await s.call_tool(name, args)
        return JSONResponse([c.text for c in res.content if c.type == "text"])
