import os, json
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:3000/mcp")
TOKEN   = os.environ["BRIDGE_TOKEN"]

app = FastAPI()

def auth(t):
    if t != TOKEN: raise HTTPException(401)

@app.get("/s/{token}/tools")
async def tools(token: str):
    auth(token)
    async with streamablehttp_client(MCP_URL) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.list_tools()
            return [{"name": t.name, "description": t.description,
                     "schema": t.inputSchema} for t in res.tools]

@app.get("/s/{token}/call/{name}")
async def call(token: str, name: str, request: Request):
    auth(token)
    args = {}
    for k, v in request.query_params.items():
        try: args[k] = json.loads(v)
        except json.JSONDecodeError: args[k] = v
    async with streamablehttp_client(MCP_URL) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool(name, args)
            return JSONResponse([c.text for c in res.content if c.type == "text"])
