#!/usr/bin/env python3
"""
cachyos_mcp_ctl.py — Remote control CLI for the CachyOS MCP server stack over LAN or Tailscale.

Zero external dependencies (Python 3 stdlib + ssh).
Works against:
  - aios     -> http://<host>:8109/mcp   (37 tools: OS backchannel, memory, RAG, browser VM, cloud vault, grok mind, MIDI, smart home)
  - stash    -> 127.0.0.1:8112/mcp       (4 tools, bridged transparently via SSH when loopback-only)
  - overhaul -> 127.0.0.1:8114/mcp       (4 tools, bridged transparently via SSH when loopback-only)

Examples:
  python control/cachyos_mcp_ctl.py status
  python control/cachyos_mcp_ctl.py tools --server aios
  python control/cachyos_mcp_ctl.py health
  python control/cachyos_mcp_ctl.py boot
  python control/cachyos_mcp_ctl.py call aios_backchannel_state
  python control/cachyos_mcp_ctl.py call aios_memory_query --args '{"query":"MCP"}'
  python control/cachyos_mcp_ctl.py call stash_stats --server stash
  python control/cachyos_mcp_ctl.py svc list
  python control/cachyos_mcp_ctl.py svc restart aios-mcp.service
  python control/cachyos_mcp_ctl.py svc logs aios-mcp.service -n 40
  python control/cachyos_mcp_ctl.py deploy ai_os_linux/aios_mcp.py --restart aios-mcp.service
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_HOST_TAILSCALE = "cachyos"
DEFAULT_HOST_LAN = "192.168.8.222"

SERVERS = {
    "aios": {"port": 8109, "remote_direct": True, "unit": "aios-mcp.service"},
}

DEPLOY_MAP = {
    "services": "/srv/aicockpit/repo/services",
    "bin": "/srv/aicockpit/repo/bin",
    "control": "/srv/aicockpit/repo/control",
    "systemd/system": "/etc/systemd/system",
}


def ssh_run(host: str, cmd: str, *, stdin_bytes: bytes | None = None, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, cmd],
        input=stdin_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )


def mcp_request_http(url: str, payload: dict[str, Any], timeout: int = 60) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    tok = os.environ.get("AIOS_MCP_TOKEN", "").strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    req = urllib.request.Request(
        url,
        data=data,
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        text = resp.read().decode("utf-8", errors="replace")
    for line in text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    return json.loads(text)


def mcp_request_via_ssh(ssh_host: str, port: int, payload: dict[str, Any], timeout: int = 60) -> dict[str, Any]:
    remote_py = (
        f"python3 -c 'import os,sys,urllib.request; "
        f"h={{\"Content-Type\":\"application/json\",\"Accept\":\"application/json, text/event-stream\"}}; "
        f"t=os.environ.get(\"AIOS_MCP_TOKEN\",\"\").strip(); "
        f"(h.__setitem__(\"Authorization\",\"Bearer \"+t) if t else None); "
        f"req=urllib.request.Request(\"http://127.0.0.1:{port}/mcp\", data=sys.stdin.buffer.read(), "
        f"headers=h, method=\"POST\"); "
        f"print(urllib.request.urlopen(req, timeout={timeout}).read().decode())'"
    )
    res = ssh_run(ssh_host, remote_py, stdin_bytes=json.dumps(payload).encode("utf-8"), timeout=timeout + 10)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.decode("utf-8", errors="replace"))
    text = res.stdout.decode("utf-8", errors="replace")
    for line in text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    return json.loads(text)


def mcp_rpc(server: str, host: str, payload: dict[str, Any], timeout: int = 60) -> dict[str, Any]:
    spec = SERVERS[server]
    if spec["remote_direct"]:
        # Try requested host first, fall back to LAN if tailscale DNS fails
        candidates = [host]
        if host == DEFAULT_HOST_TAILSCALE:
            candidates.append(DEFAULT_HOST_LAN)
        last_err: Exception | None = None
        for h in candidates:
            url = f"http://{h}:{spec['port']}/mcp"
            try:
                return mcp_request_http(url, payload, timeout=timeout)
            except Exception as e:
                last_err = e
        raise RuntimeError(f"Failed to reach {server} MCP over HTTP ({candidates}): {last_err}")
    return mcp_request_via_ssh(host, spec["port"], payload, timeout=timeout)


def print_tool_result(resp: dict[str, Any], raw: bool = False) -> None:
    if raw or "result" not in resp:
        print(json.dumps(resp, indent=2))
        return
    content = resp["result"].get("content")
    if isinstance(content, list) and content:
        for item in content:
            if item.get("type") == "text":
                txt = item.get("text", "")
                try:
                    parsed = json.loads(txt)
                    print(json.dumps(parsed, indent=2))
                except Exception:
                    print(txt)
            else:
                print(json.dumps(item, indent=2))
    else:
        print(json.dumps(resp["result"], indent=2))


def cmd_status(args: argparse.Namespace) -> int:
    print(f"=== CachyOS MCP Stack Status (host={args.host}) ===")
    for name, spec in SERVERS.items():
        try:
            init = mcp_rpc(
                name,
                args.host,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "ctl", "version": "1.0"}},
                },
                timeout=8,
            )
            tools = mcp_rpc(name, args.host, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, timeout=8)
            info = init.get("result", {}).get("serverInfo", {})
            tcount = len(tools.get("result", {}).get("tools", []))
            mode = f"HTTP :{spec['port']}" if spec["remote_direct"] else f"SSH->127.0.0.1:{spec['port']}"
            print(f"  [OK] {name:10s} ({mode:20s}) -> {info.get('name')} v{info.get('version')} ({tcount} tools)")
        except Exception as e:
            print(f"  [FAIL] {name:10s} -> {e}")

    res = ssh_run(
        args.host,
        "systemctl list-units 'aios*.service' 'antigravity*.service' --no-legend --no-pager | awk '{printf \"  %-38s %-8s %s\\n\", $1, $3, $4}'",
    )
    if res.returncode == 0:
        print("\n=== Active Services on cachyos ===")
        print(res.stdout.decode("utf-8", errors="replace").rstrip())
    return 0


def cmd_tools(args: argparse.Namespace) -> int:
    resp = mcp_rpc(args.server, args.host, {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    tools = resp.get("result", {}).get("tools", [])
    if args.json:
        print(json.dumps(tools, indent=2))
        return 0
    print(f"=== {args.server} MCP tools ({len(tools)}) ===")
    for t in tools:
        desc = (t.get("description") or "").splitlines()[0]
        print(f"  {t['name']:30s} {desc}")
    return 0


def cmd_call(args: argparse.Namespace) -> int:
    if getattr(args, "stdin", False):
        raw_args = sys.stdin.read().strip() or "{}"
    elif getattr(args, "args_file", None):
        raw_args = Path(args.args_file).read_text(encoding="utf-8")
    else:
        raw_args = args.args or "{}"
    tool_args = json.loads(raw_args)
    resp = mcp_rpc(
        args.server,
        args.host,
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": args.tool, "arguments": tool_args}},
        timeout=args.timeout,
    )
    print_tool_result(resp, raw=args.raw)
    return 0 if "error" not in resp else 1


def cmd_svc(args: argparse.Namespace) -> int:
    if args.action == "list":
        cmd = "systemctl list-units 'aios*' 'antigravity*' --all --no-pager"
    elif args.action in ("status", "restart", "start", "stop"):
        if not args.unit:
            print("Error: unit name required.", file=sys.stderr)
            return 2
        prefix = "sudo " if args.action != "status" else ""
        cmd = f"{prefix}systemctl {args.action} {args.unit} --no-pager"
    elif args.action == "logs":
        if not args.unit:
            print("Error: unit name required.", file=sys.stderr)
            return 2
        cmd = f"sudo journalctl -u {args.unit} -n {args.lines} --no-pager"
    else:
        return 2
    res = ssh_run(args.host, cmd, timeout=30)
    sys.stdout.write(res.stdout.decode("utf-8", errors="replace"))
    sys.stderr.write(res.stderr.decode("utf-8", errors="replace"))
    return res.returncode


def cmd_deploy(args: argparse.Namespace) -> int:
    rel = Path(args.path.replace("\\", "/"))
    local_file = (REPO_ROOT / rel).resolve()
    if not local_file.is_file():
        print(f"Error: file not found: {local_file}", file=sys.stderr)
        return 2
    rel_posix = local_file.relative_to(REPO_ROOT).as_posix()

    remote_path = None
    needs_sudo = False
    for prefix, remote_root in sorted(DEPLOY_MAP.items(), key=lambda kv: -len(kv[0])):
        if rel_posix.startswith(prefix + "/"):
            sub = rel_posix[len(prefix) + 1 :]
            remote_path = f"{remote_root}/{sub}"
            needs_sudo = prefix in ("host_bin", "systemd/system")
            break
    if not remote_path:
        print(f"Error: {rel_posix} is not under a deployable prefix ({', '.join(DEPLOY_MAP)})", file=sys.stderr)
        return 2

    data = local_file.read_bytes()
    if args.dry_run:
        print(f"[DRY-RUN] Would deploy {rel_posix} ({len(data)} bytes) -> {args.host}:{remote_path} (sudo={needs_sudo})")
        return 0

    write_cmd = (
        f"sudo tee '{remote_path}' > /dev/null"
        if needs_sudo
        else f"sudo -Hu aicockpit tee '{remote_path}' > /dev/null"
    )
    res = ssh_run(args.host, write_cmd, stdin_bytes=data, timeout=30)
    if res.returncode != 0:
        sys.stderr.write(res.stderr.decode("utf-8", errors="replace"))
        return res.returncode
    print(f"[OK] Deployed {rel_posix} -> {args.host}:{remote_path}")

    if args.restart:
        r2 = ssh_run(args.host, f"sudo systemctl daemon-reload && sudo systemctl restart {args.restart} && systemctl is-active {args.restart}")
        print(f"[SVC] {args.restart}: {r2.stdout.decode('utf-8', errors='replace').strip()}")
        if r2.returncode != 0:
            sys.stderr.write(r2.stderr.decode("utf-8", errors="replace"))
            return r2.returncode
    return 0


def cmd_tunnel(args: argparse.Namespace) -> int:
    forwards = [
        "-L", "8109:127.0.0.1:8109",  # aios-mcp
        "-L", "8112:127.0.0.1:8112",  # stash-mcp
        "-L", "8114:127.0.0.1:8114",  # overhaul-mcp
        "-L", "8100:127.0.0.1:8100",  # aios-cockpit
        "-L", "8110:127.0.0.1:8110",  # antigravity-web-console
    ]
    print("Opening SSH tunnel to cachyos (Ctrl+C to close):")
    print("  http://127.0.0.1:8109/mcp  (aios-mcp)")
    print("  http://127.0.0.1:8112/mcp  (stash-mcp)")
    print("  http://127.0.0.1:8114/mcp  (overhaul-mcp)")
    print("  http://127.0.0.1:8100      (AI_OS Cockpit)")
    print("  http://127.0.0.1:8110      (Antigravity Web Console)")
    return subprocess.call(["ssh", "-N", *forwards, args.host])


def main() -> int:
    ap = argparse.ArgumentParser(description="Remote control CLI for the CachyOS MCP server stack.")
    ap.add_argument("--host", default=DEFAULT_HOST_TAILSCALE, help="Host or SSH alias (default: cachyos)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Check all MCP servers and systemd services")

    p_tools = sub.add_parser("tools", help="List tools exposed by an MCP server")
    p_tools.add_argument("--server", choices=list(SERVERS), default="aios")
    p_tools.add_argument("--json", action="store_true")

    sub.add_parser("health", help="Call aios_os_health via MCP")
    sub.add_parser("boot", help="Call aios_session_boot via MCP")

    p_call = sub.add_parser("call", help="Call any MCP tool by name")
    p_call.add_argument("tool", help="MCP tool name")
    p_call.add_argument("--args", default="{}", help="JSON object of tool arguments")
    p_call.add_argument("--args-file", help="Path to JSON file of tool arguments")
    p_call.add_argument("--stdin", action="store_true", help="Read JSON arguments from stdin (avoids PowerShell quote stripping)")
    p_call.add_argument("--server", choices=list(SERVERS), default="aios")
    p_call.add_argument("--timeout", type=int, default=60)
    p_call.add_argument("--raw", action="store_true")

    p_svc = sub.add_parser("svc", help="Control systemd services on cachyos")
    p_svc.add_argument("action", choices=["list", "status", "restart", "start", "stop", "logs"])
    p_svc.add_argument("unit", nargs="?")
    p_svc.add_argument("-n", "--lines", type=int, default=50)

    p_dep = sub.add_parser("deploy", help="Push a repo file back to cachyos")
    p_dep.add_argument("path", help="Relative path inside repo (e.g. ai_os_linux/aios_mcp.py)")
    p_dep.add_argument("--restart", help="Optional systemd unit to restart after deploy")
    p_dep.add_argument("--dry-run", action="store_true")

    sub.add_parser("tunnel", help="Open SSH local port forwards for all CachyOS MCPs & UIs")

    args = ap.parse_args()
    if args.cmd == "status":
        return cmd_status(args)
    if args.cmd == "tools":
        return cmd_tools(args)
    if args.cmd == "health":
        args.tool, args.args, args.server, args.timeout, args.raw = "aios_os_health", "{}", "aios", 30, False
        return cmd_call(args)
    if args.cmd == "boot":
        args.tool, args.args, args.server, args.timeout, args.raw = "aios_session_boot", "{}", "aios", 30, False
        return cmd_call(args)
    if args.cmd == "call":
        return cmd_call(args)
    if args.cmd == "svc":
        return cmd_svc(args)
    if args.cmd == "deploy":
        return cmd_deploy(args)
    if args.cmd == "tunnel":
        return cmd_tunnel(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
