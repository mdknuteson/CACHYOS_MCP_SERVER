#!/usr/bin/env python3
"""
macos_bridge_node.py - Zero-Dependency macOS (x64) Peer Client & Compute Worker for AI_OS.

Copy this single file onto your macOS x64 machine (no pip packages needed!).
Set:
  export AIOS_BRIDGE_URL="http://cachyos.local:8105"   # or http://192.168.8.222:8105
  export AIOS_BRIDGE_TOKEN="<token from CachyOS>"

Commands:
  python3 macos_bridge_node.py register [--worker-port 8106]
  python3 macos_bridge_node.py worker [--port 8106]     # Registers + serves compute shards to CachyOS!
  python3 macos_bridge_node.py boot                     # Pull shared AI_OS mental state
  python3 macos_bridge_node.py recall "<query>"         # Search shared AI_OS memory
  python3 macos_bridge_node.py remember <kind> <title> <body>
  python3 macos_bridge_node.py ask "<prompt>"           # Run inference on CachyOS qwen3:30b-a3b
  python3 macos_bridge_node.py bench-cluster            # Run distributed compute across CachyOS + macOS x64!
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hmac
import http.server
import json
import math
import os
import platform
import random
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from typing import Any


def get_cfg() -> tuple[str, str]:
    url = os.environ.get("AIOS_BRIDGE_URL", "http://cachyos.local:8105").rstrip("/")
    tok = os.environ.get("AIOS_BRIDGE_TOKEN", "").strip()
    if not tok:
        tok_path = os.path.expanduser(os.environ.get("AIOS_BRIDGE_TOKEN_FILE", "~/.aios_bridge_token"))
        if os.path.isfile(tok_path):
            tok = open(tok_path, "r", encoding="utf-8").read().strip()
    if not tok:
        print("Set AIOS_BRIDGE_TOKEN or save token to ~/.aios_bridge_token (chmod 600).", file=sys.stderr)
        sys.exit(1)
    return url, tok


def api_call(method: str, path: str, body: dict[str, Any] | None = None, timeout: int = 180) -> Any:
    url, tok = get_cfg()
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{url}{path}",
        data=data,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"},
        method=method,
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def detect_local_ip(hub_host: str = "192.168.8.222") -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((hub_host, 8105))
        return s.getsockname()[0]
    except Exception:
        return socket.gethostbyname(socket.gethostname())
    finally:
        s.close()


def detect_specs(worker_port: int | None = None) -> dict[str, Any]:
    cpu_model = platform.processor() or platform.machine()
    ram_gb = 0.0
    if sys.platform == "darwin":
        try:
            cpu_model = subprocess.check_output(["sysctl", "-n", "machdep.cpu.brand_string"], text=True).strip()
            mem_bytes = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True).strip())
            ram_gb = round(mem_bytes / (1024**3), 1)
        except Exception:
            pass
    else:
        try:
            for line in open("/proc/meminfo"):
                if line.startswith("MemTotal:"):
                    ram_gb = round(int(line.split()[1]) / (1024**2), 1)
                    break
        except Exception:
            pass
    host = socket.gethostname()
    worker_url = f"http://{detect_local_ip()}:{worker_port}" if worker_port else ""
    return {
        "node_id": f"{host.split('.')[0].lower()}-{platform.machine()}",
        "hostname": host,
        "os_name": f"{platform.system()} {platform.release()}",
        "arch": platform.machine(),
        "cpu_model": cpu_model,
        "cpu_threads": os.cpu_count() or 1,
        "ram_gb": ram_gb,
        "worker_url": worker_url,
        "capabilities": {
            "kernels": [
                "monte_carlo_pi",
                "prime_sieve",
                "inventory",
                "python_job",
                "icloud_drive_list",
                "icloud_drive_read",
                "icloud_photos_albums",
                "icloud_photos_list",
                "icloud_photo_read",
            ],
            "antigravity_peer": True,
        },
    }


def _mc_worker(args: tuple[int, int]) -> int:
    n, seed = args
    rng = random.Random(seed)
    r = rng.random
    hits = 0
    for _ in range(n):
        x = r()
        y = r()
        if x * x + y * y <= 1.0:
            hits += 1
    return hits


def collect_inventory() -> dict[str, Any]:
    """Read-only hardware, GPU, storage, power, and toolchain inventory (no secrets)."""
    def cmd_out(cmd: list[str], timeout: int = 8) -> str:
        try:
            return subprocess.check_output(cmd, stderr=subprocess.DEVNULL, text=True, timeout=timeout).strip()
        except Exception:
            return ""

    tools = {}
    for t in ("python3", "uv", "brew", "git", "node", "docker", "ollama", "llama-server", "rg", "fd", "jq", "yq", "duckdb", "tmux", "tailscale", "rclone"):
        p = cmd_out(["which", t], timeout=2)
        if p:
            tools[t] = p

    inv: dict[str, Any] = {
        "specs": detect_specs(worker_port=8106),
        "tools_installed": sorted(tools.keys()),
        "tools_missing": sorted(set(("python3", "uv", "brew", "git", "node", "docker", "ollama", "rg", "fd", "jq", "yq", "duckdb", "tmux", "tailscale")) - set(tools.keys())),
        "disk_df": cmd_out(["df", "-h", "/"]),
    }
    if sys.platform == "darwin":
        inv["macos_version"] = cmd_out(["sw_vers"])
        inv["hardware"] = cmd_out(["system_profiler", "SPHardwareDataType"])
        inv["displays_gpu"] = cmd_out(["system_profiler", "SPDisplaysDataType"])
        inv["storage"] = cmd_out(["system_profiler", "SPStorageDataType"])
        inv["power_pmset"] = cmd_out(["pmset", "-g", "custom"])
        inv["thermal_pmset"] = cmd_out(["pmset", "-g", "therm"])
        inv["homebrew_formulae_count"] = len([l for l in cmd_out(["brew", "list", "--formula"]).splitlines() if l.strip()])
        inv["homebrew_casks_count"] = len([l for l in cmd_out(["brew", "list", "--cask"]).splitlines() if l.strip()])
    return inv


def run_python_job(params: dict[str, Any]) -> dict[str, Any]:
    """Run a bounded Python program strictly inside ~/aios_scratch/jobs/<id>/."""
    code = str(params.get("code", ""))
    if not code or len(code) > 65536:
        raise ValueError("code must be 1..65536 chars")
    timeout = min(max(int(params.get("timeout", 30)), 1), 60)
    filename = "".join(c for c in str(params.get("filename", "job.py")) if c.isalnum() or c in "._-") or "job.py"
    if not filename.endswith(".py"):
        filename += ".py"

    jobs_root = os.path.expanduser("~/aios_scratch/jobs")
    job_dir = os.path.join(jobs_root, f"job_{int(time.time()*1000)}")
    os.makedirs(job_dir, exist_ok=True)
    script_path = os.path.join(job_dir, filename)
    with open(script_path, "w", encoding="utf-8") as f:
        f.write(code)

    venv_py = os.path.expanduser("~/aios_scratch/venvs/compute/bin/python")
    py_bin = venv_py if os.path.isfile(venv_py) and os.access(venv_py, os.X_OK) else sys.executable
    t0 = time.perf_counter()
    p = subprocess.run([py_bin, script_path], cwd=job_dir, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    dur = round(time.perf_counter() - t0, 4)
    return {
        "node": socket.gethostname(),
        "os": f"{platform.system()} {platform.release()}",
        "arch": platform.machine(),
        "python": py_bin,
        "script_path": script_path,
        "returncode": p.returncode,
        "duration_sec": dur,
        "stdout": p.stdout[:16384],
        "stderr": p.stderr[:4096],
    }


def _icloud_drive_root() -> str:
    return os.path.expanduser(
        os.environ.get("AIOS_MACOS_ICLOUD_DRIVE", "~/Library/Mobile Documents/com~apple~CloudDocs")
    )


def _run_icloud_drive_list(params: dict[str, Any]) -> dict[str, Any]:
    import datetime as dt
    import mimetypes

    root = os.path.realpath(_icloud_drive_root())
    if not os.path.isdir(root):
        raise FileNotFoundError(f"macOS iCloud Drive folder not found: {root}")
    rel = str(params.get("path") or "").strip().strip("/")
    target = os.path.realpath(os.path.join(root, rel)) if rel else root
    if not (target == root or target.startswith(root + os.sep)):
        raise ValueError("Path escapes iCloud Drive root")
    if not os.path.isdir(target):
        raise FileNotFoundError(f"Folder not found: /{rel}")
    qlow = str(params.get("query") or "").strip().lower()
    limit = min(max(int(params.get("limit", 120)), 1), 300)
    entries = []
    for name in sorted(os.listdir(target), key=str.lower):
        if name.startswith("."):
            continue
        if qlow and qlow not in name.lower():
            continue
        full = os.path.join(target, name)
        st = os.stat(full)
        is_dir = os.path.isdir(full)
        entry_rel = f"{rel}/{name}" if rel else name
        mt = "inode/directory" if is_dir else (mimetypes.guess_type(name)[0] or "application/octet-stream")
        entries.append({
            "id": entry_rel,
            "path": entry_rel,
            "name": name,
            "is_dir": is_dir,
            "type": "folder" if is_dir else "file",
            "mime_type": mt,
            "size": 0 if is_dir else st.st_size,
            "modified_time": dt.datetime.fromtimestamp(st.st_mtime, tz=dt.timezone.utc).isoformat(),
            "is_image": (not is_dir) and mt.startswith("image/"),
            "is_video": (not is_dir) and mt.startswith("video/"),
            "provider": "icloud_drive",
        })
        if len(entries) >= limit:
            break
    entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
    crumbs = [{"id": "", "name": "iCloud Drive"}]
    acc = ""
    for part in [p for p in rel.split("/") if p]:
        acc = f"{acc}/{part}" if acc else part
        crumbs.append({"id": acc, "name": part})
    return {"ok": True, "provider": "icloud_drive", "rail": "macos_peer", "path": rel, "breadcrumbs": crumbs, "entries": entries}


def _run_icloud_drive_read(params: dict[str, Any]) -> dict[str, Any]:
    import base64
    import mimetypes

    root = os.path.realpath(_icloud_drive_root())
    rel = str(params.get("path") or "").strip().strip("/")
    if not rel:
        raise ValueError("path is required")
    target = os.path.realpath(os.path.join(root, rel))
    if not target.startswith(root + os.sep) or not os.path.isfile(target):
        raise FileNotFoundError(f"iCloud Drive file not found: /{rel}")
    if os.path.getsize(target) > 45 * 1024 * 1024:
        raise ValueError("File exceeds 45 MiB streaming limit")
    with open(target, "rb") as fh:
        raw = fh.read()
    name = os.path.basename(target)
    return {
        "ok": True,
        "filename": name,
        "mime_type": mimetypes.guess_type(name)[0] or "application/octet-stream",
        "size": len(raw),
        "data_b64": base64.b64encode(raw).decode("ascii"),
    }


def _run_icloud_photos_osxphotos(action: str, params: dict[str, Any]) -> dict[str, Any]:
    try:
        import osxphotos  # type: ignore
    except ImportError as exc:
        raise RuntimeError("Install osxphotos on macOS peer (`pip3 install osxphotos`) for Rail B Photos.app streaming") from exc
    import base64
    import mimetypes

    db = osxphotos.PhotosDB()
    if action == "albums":
        albums = [{"id": "All Photos", "title": "All Photos", "item_count": len(db.photos()), "provider": "icloud_photos"}]
        for a in db.album_info:
            albums.append({"id": a.uuid, "title": a.title, "item_count": len(a.photos), "provider": "icloud_photos"})
        return {"ok": True, "provider": "icloud_photos", "rail": "macos_peer", "albums": albums}
    if action == "list":
        album = str(params.get("album") or "All Photos").strip()
        qlow = str(params.get("query") or "").strip().lower()
        offset = max(0, int(params.get("offset", 0)))
        limit = min(max(int(params.get("limit", 60)), 1), 150)
        photos = db.photos(albums=[album]) if (album and album != "All Photos") else db.photos()
        photos = sorted(photos, key=lambda p: p.date or 0, reverse=True)
        out = []
        matched = 0
        for p in photos:
            fname = p.original_filename or p.filename or f"{p.uuid}.jpg"
            if qlow and qlow not in fname.lower():
                continue
            if matched < offset:
                matched += 1
                continue
            mt = mimetypes.guess_type(fname)[0] or ("video/quicktime" if p.ismovie else "image/jpeg")
            out.append({
                "id": p.uuid,
                "filename": fname,
                "mime_type": mt,
                "size": int(p.original_filesize or 0),
                "is_video": bool(p.ismovie),
                "is_live_photo": bool(p.live_photo),
                "favorite": bool(p.favorite),
                "width": int(p.width or 0),
                "height": int(p.height or 0),
                "creation_time": p.date.isoformat() if p.date else "",
                "album": album,
                "thumb_url": f"/api/icloud/photos/media?id={urllib.parse.quote(p.uuid, safe='')}&variant=thumb",
                "media_url": f"/api/icloud/photos/media?id={urllib.parse.quote(p.uuid, safe='')}&variant=original",
                "provider": "icloud_photos",
                "source": "icloud_photos",
            })
            matched += 1
            if len(out) >= limit:
                break
        return {"ok": True, "provider": "icloud_photos", "rail": "macos_peer", "album": album, "offset": offset, "photos": out}
    if action == "read":
        pid = str(params.get("id") or "").strip()
        variant = str(params.get("variant") or "original").strip().lower()
        found = db.get_photo(pid)
        if not found:
            raise FileNotFoundError(f"Photo UUID not found: {pid}")
        src_path = (found.path_derivatives[0] if (variant == "thumb" and getattr(found, "path_derivatives", None)) else found.path)
        if not src_path or not os.path.isfile(src_path):
            raise FileNotFoundError("Photo original not hydrated on MacBook SSD")
        with open(src_path, "rb") as fh:
            raw = fh.read()
        fname = found.original_filename or os.path.basename(src_path)
        return {
            "ok": True,
            "filename": fname,
            "mime_type": mimetypes.guess_type(fname)[0] or "image/jpeg",
            "data_b64": base64.b64encode(raw).decode("ascii"),
        }
    raise ValueError(f"Unknown photos action: {action}")


def run_local_kernel(kernel: str, params: dict[str, Any]) -> dict[str, Any]:
    if kernel == "inventory":
        return collect_inventory()
    if kernel == "python_job":
        return run_python_job(params)
    if kernel == "icloud_drive_list":
        return _run_icloud_drive_list(params)
    if kernel == "icloud_drive_read":
        return _run_icloud_drive_read(params)
    if kernel == "icloud_photos_albums":
        return _run_icloud_photos_osxphotos("albums", params)
    if kernel == "icloud_photos_list":
        return _run_icloud_photos_osxphotos("list", params)
    if kernel == "icloud_photo_read":
        return _run_icloud_photos_osxphotos("read", params)
    t0 = time.perf_counter()
    if kernel == "monte_carlo_pi":
        samples = min(max(int(params.get("samples", 20_000_000)), 100_000), 200_000_000)
        workers = min(max(int(params.get("workers", os.cpu_count() or 4)), 1), 32)
        per = samples // workers
        rem = samples - per * workers
        tasks = [(per + (1 if i < rem else 0), 5000 + i * 6151) for i in range(workers)]
        with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as ex:
            hits = sum(ex.map(_mc_worker, tasks))
        dur = time.perf_counter() - t0
        pi_est = 4.0 * hits / samples
        return {
            "node": socket.gethostname(),
            "arch": platform.machine(),
            "kernel": kernel,
            "workers": workers,
            "samples": samples,
            "hits": hits,
            "pi_estimate": round(pi_est, 8),
            "duration_sec": round(dur, 4),
            "msamples_per_sec": round((samples / dur) / 1e6, 2),
        }
    if kernel == "prime_sieve":
        limit = min(max(int(params.get("limit", 10_000_000)), 10_000), 100_000_000)
        sieve = bytearray(b"\x01") * (limit + 1)
        sieve[0:2] = b"\x00\x00"
        for p in range(2, int(limit**0.5) + 1):
            if sieve[p]:
                sieve[p * p : limit + 1 : p] = b"\x00" * (((limit - p * p) // p) + 1)
        dur = time.perf_counter() - t0
        return {"node": socket.gethostname(), "kernel": kernel, "limit": limit, "prime_count": sum(sieve), "duration_sec": round(dur, 4)}
    raise ValueError(f"Unsupported kernel: {kernel}")


def serve_worker(port: int) -> None:
    _, tok = get_cfg()
    specs = detect_specs(worker_port=port)
    reg = api_call("POST", "/v1/mesh/register", specs)
    print(f"Registered peer node with hub: {reg} -> {specs['worker_url']} ({specs['cpu_model']}, {specs['cpu_threads']}T, {specs['ram_gb']} GiB)")

    class WorkerHandler(http.server.BaseHTTPRequestHandler):
        def _json(self, code: int, obj: Any) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/health":
                self._json(
                    200,
                    {
                        "ok": True,
                        "node": socket.gethostname(),
                        "os": f"{platform.system()} {platform.release()}",
                        "icloud_drive_local": os.path.isdir(_icloud_drive_root()),
                    },
                )
                return
            self._json(404, {"error": "not found"})

        def do_POST(self) -> None:
            hdr = self.headers.get("Authorization", "")
            if not hdr.startswith("Bearer ") or not hmac.compare_digest(hdr[7:].strip(), tok):
                self._json(403, {"error": "unauthorized"})
                return
            if self.path != "/v1/compute/run":
                self._json(404, {"error": "not found"})
                return
            ln = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(ln).decode("utf-8", errors="replace"))
            try:
                res = run_local_kernel(str(body.get("kernel", "monte_carlo_pi")), body.get("params") or {})
                self._json(200, {"ok": True, "result": res})
            except Exception as e:
                self._json(400, {"ok": False, "error": str(e)})

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("0.0.0.0", port), WorkerHandler)
    print(f"macOS x64 AI_OS Compute Worker listening on 0.0.0.0:{port} (Ctrl+C to stop)", flush=True)
    srv.serve_forever()


def main() -> int:
    p = argparse.ArgumentParser(description="macOS (x64) AI_OS Mesh Bridge Peer")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ping")
    sub.add_parser("inventory")
    reg = sub.add_parser("register")
    reg.add_argument("--worker-port", type=int, default=None)
    wk = sub.add_parser("worker")
    wk.add_argument("--port", type=int, default=8106)
    sub.add_parser("boot")
    rc = sub.add_parser("recall")
    rc.add_argument("query")
    rm = sub.add_parser("remember")
    rm.add_argument("kind", choices=["preference", "decision", "lesson", "change", "goal", "runbook"])
    rm.add_argument("title")
    rm.add_argument("body")
    rm.add_argument("--domain", default="macos-x64")
    ak = sub.add_parser("ask")
    ak.add_argument("prompt")
    ak.add_argument("--route", default="local")
    ak.add_argument("--max-tokens", type=int, default=256)
    bc = sub.add_parser("bench-cluster")
    bc.add_argument("--samples", type=int, default=30_000_000)

    args = p.parse_args()
    if args.cmd == "ping":
        url = os.environ.get("AIOS_BRIDGE_URL", "http://cachyos.local:8105").rstrip("/")
        with urllib.request.urlopen(f"{url}/health", timeout=5) as resp:
            print(resp.read().decode("utf-8"))
    elif args.cmd == "inventory":
        inv = collect_inventory()
        print(json.dumps(inv, indent=2))
        try:
            specs = inv["specs"]
            specs["capabilities"]["tools_installed"] = inv["tools_installed"]
            specs["capabilities"]["tools_missing"] = inv["tools_missing"]
            api_call("POST", "/v1/mesh/register", specs)
            api_call("POST", "/v1/memory/remember", {
                "kind": "lesson",
                "domain": "macos-x64",
                "title": f"macOS peer inventory ({specs['hostname']})",
                "body": f"{specs['cpu_model']} ({specs['cpu_threads']}T, {specs['ram_gb']}GiB) | installed={inv['tools_installed']} | missing={inv['tools_missing']} | GPU={inv.get('displays_gpu','')[:400]}",
            })
            print("\nSynced macOS inventory to CachyOS aios_memory.db!")
        except Exception as e:
            print(f"\n(Note: could not sync to hub: {e})", file=sys.stderr)
    elif args.cmd == "register":
        print(json.dumps(api_call("POST", "/v1/mesh/register", detect_specs(args.worker_port)), indent=2))
    elif args.cmd == "worker":
        serve_worker(args.port)
    elif args.cmd == "boot":
        print(json.dumps(api_call("GET", "/v1/memory/boot"), indent=2))
    elif args.cmd == "recall":
        print(json.dumps(api_call("GET", "/v1/memory/recall?q=" + urllib.parse.quote(args.query)), indent=2))
    elif args.cmd == "remember":
        print(json.dumps(api_call("POST", "/v1/memory/remember", {"kind": args.kind, "title": args.title, "body": args.body, "domain": args.domain}), indent=2))
    elif args.cmd == "ask":
        res = api_call("POST", "/v1/chat/completions", {"model": args.route, "max_tokens": args.max_tokens, "messages": [{"role": "user", "content": args.prompt}]})
        print(f"[{res.get('model')}]\n{res['choices'][0]['message']['content']}")
    elif args.cmd == "bench-cluster":
        print(json.dumps(api_call("POST", "/v1/compute/cluster-bench", {"samples_per_node": args.samples}), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
