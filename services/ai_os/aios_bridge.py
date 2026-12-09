#!/usr/bin/env python3
"""
aios_bridge.py - Authenticated Multi-Node AI_OS Mesh Bridge (CachyOS <-> macOS x64).

Runs as User=gemini inside Slice=aios.slice on port 8105 (UFW-restricted to LAN/Tailscale).
All API endpoints require Authorization: Bearer <token> (256-bit secret read from
/mnt/nvme-fast/scratch/.aios_bridge_token, mode 0640, never stored in Git or SQLite).

Endpoints:
  GET  /health                     Unauthenticated minimal liveness ping
  GET  /v1/mesh/status             Hub vitals + registered mesh nodes
  POST /v1/mesh/register           Register/heartbeat a peer node (e.g. macOS x64)
  GET  /v1/memory/boot             Shared mental-state briefing from aios_memory.db
  GET  /v1/memory/recall?q=...     FTS5 recall across shared aios_memory.db
  POST /v1/memory/remember         Persist a shared lesson/decision/goal/change from any peer
  POST /v1/chat/completions        Proxy inference to local aios-router (qwen3:30b-a3b)
  POST /v1/compute/run             Execute bounded, allowlisted numerical compute kernel (parallel CPU)
  POST /v1/compute/cluster-bench   Fan out a Monte Carlo Pi/numerical benchmark across CachyOS + all online peer workers!
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hmac
import http.server
import json
import math
import multiprocessing
import os
import random
import socket
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

AI_OS_DIR = Path("/home/mknuteson/AI_OS")
TOKEN_FILE = Path("/mnt/nvme-fast/scratch/.aios_bridge_token")
CALIBRATION_FILE = Path("/mnt/nvme-fast/scratch/mesh_calibration.json")
sys.path.insert(0, str(AI_OS_DIR))
import aios_memory  # noqa: E402
import aios_telemetry  # noqa: E402


def load_token() -> str:
    if not TOKEN_FILE.exists():
        raise RuntimeError(f"Bridge token file missing: {TOKEN_FILE}")
    return TOKEN_FILE.read_text().strip()


def load_calibration() -> dict[str, float]:
    try:
        if CALIBRATION_FILE.is_file():
            raw = json.loads(CALIBRATION_FILE.read_text(encoding="utf-8"))
            return {str(k): float(v) for k, v in raw.items() if float(v) > 0}
    except Exception:
        pass
    return {}


def save_calibration(cal: dict[str, float]) -> None:
    try:
        CALIBRATION_FILE.parent.mkdir(parents=True, exist_ok=True)
        CALIBRATION_FILE.write_text(json.dumps(cal, indent=2), encoding="utf-8")
    except Exception:
        pass


def _mc_pi_worker(args: tuple[int, int]) -> int:
    n, seed = args
    try:
        import numpy as np

        rng = np.random.default_rng(seed)
        hits = 0
        chunk = 1_000_000
        rem = n
        while rem > 0:
            k = chunk if rem > chunk else rem
            x = rng.random(k, dtype=np.float64)
            y = rng.random(k, dtype=np.float64)
            hits += int(np.count_nonzero(x * x + y * y <= 1.0))
            rem -= k
        return hits
    except Exception:
        rng = random.Random(seed)
        hits = 0
        r = rng.random
        for _ in range(n):
            x = r()
            y = r()
            if x * x + y * y <= 1.0:
                hits += 1
        return hits


def run_compute_kernel(kernel: str, params: dict[str, Any]) -> dict[str, Any]:
    """Allowlisted, safe, bounded CPU compute kernels (no arbitrary shell execution)."""
    t0 = time.perf_counter()
    if kernel == "monte_carlo_pi":
        samples = min(max(int(params.get("samples", 20_000_000)), 100_000), 1_500_000_000)
        workers = min(max(int(params.get("workers", min(40, os.cpu_count() or 4))), 1), 48)
        per = samples // workers
        rem = samples - per * workers
        tasks = [(per + (1 if i < rem else 0), 1000 + i * 7919) for i in range(workers)]
        with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as ex:
            hits = sum(ex.map(_mc_pi_worker, tasks))
        dur = time.perf_counter() - t0
        pi_est = 4.0 * hits / samples
        return {
            "node": socket.gethostname(),
            "kernel": kernel,
            "workers": workers,
            "samples": samples,
            "hits": hits,
            "pi_estimate": round(pi_est, 8),
            "abs_error": round(abs(pi_est - math.pi), 8),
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
        count = sum(sieve)
        dur = time.perf_counter() - t0
        return {
            "node": socket.gethostname(),
            "kernel": kernel,
            "limit": limit,
            "prime_count": count,
            "duration_sec": round(dur, 4),
        }

    raise ValueError(f"Unsupported kernel '{kernel}'. Allowed: monte_carlo_pi, prime_sieve")


def register_self_node() -> None:
    conn = aios_memory.connect_rw()
    with conn:
        aios_memory.upsert_mesh_node(
            conn,
            node_id="cachyos-hub",
            hostname=socket.gethostname(),
            os_name="CachyOS Linux",
            arch="x86_64",
            cpu_model="2x Intel Xeon E5-2697A v4",
            cpu_threads=os.cpu_count() or 64,
            ram_gb=251.8,
            worker_url="http://192.168.8.222:8105",
            capabilities={"ollama": ["qwen3:30b-a3b", "qwen2.5:14b"], "router": True, "memory_hub": True, "kernels": ["monte_carlo_pi", "prime_sieve"]},
            status="online",
        )
        aios_memory.rebuild_fts(conn)
    conn.close()


def call_peer_worker(worker_url: str, token: str, kernel: str, params: dict[str, Any], timeout: int = 60) -> dict[str, Any]:
    url = worker_url.rstrip("/") + "/v1/compute/run"
    req = urllib.request.Request(
        url,
        data=json.dumps({"kernel": kernel, "params": params}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class BridgeHandler(http.server.BaseHTTPRequestHandler):
    token: str = ""

    def _json(self, code: int, obj: Any) -> None:
        raw = json.dumps(obj, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _check_auth(self) -> bool:
        hdr = self.headers.get("Authorization", "")
        if not hdr.startswith("Bearer "):
            self._json(401, {"error": "missing bearer token"})
            return False
        provided = hdr[7:].strip()
        if not hmac.compare_digest(provided, self.token):
            self._json(403, {"error": "invalid bearer token"})
            return False
        return True

    def _read_json(self) -> dict[str, Any]:
        ln = int(self.headers.get("Content-Length", "0"))
        if ln <= 0 or ln > 2_000_000:
            return {}
        return json.loads(self.rfile.read(ln).decode("utf-8", errors="replace"))

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/health":
            self._json(200, {"status": "ok", "service": "aios-bridge", "host": socket.gethostname()})
            return
        if not self._check_auth():
            return

        if parsed.path == "/v1/client/macos_bridge_node.py":
            src = AI_OS_DIR / "macos_bridge_node.py"
            raw = src.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/x-python; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        elif parsed.path == "/v1/mesh/status":
            c = aios_memory.connect_ro()
            nodes = [dict(r) for r in c.execute("SELECT * FROM mesh_nodes ORDER BY last_seen DESC")]
            c.close()
            self._json(200, {"hub": socket.gethostname(), "live": aios_telemetry.collect_sample(), "nodes": nodes})
        elif parsed.path == "/v1/memory/boot":
            import aios_session_boot

            self._json(200, aios_session_boot.build_session_boot_packet())
        elif parsed.path == "/v1/memory/recall":
            q = urllib.parse.parse_qs(parsed.query).get("q", [""])[0].strip()
            if not q:
                self._json(400, {"error": "missing q"})
                return
            c = aios_memory.connect_ro()
            try:
                rows = [dict(r) for r in c.execute("SELECT kind, ref_id, title, body FROM memory_fts WHERE memory_fts MATCH ? ORDER BY rank LIMIT 15", (q,))]
            except Exception as e:
                c.close()
                self._json(400, {"error": str(e)})
                return
            c.close()
            self._json(200, {"query": q, "results": rows})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if not self._check_auth():
            return
        parsed = urllib.parse.urlparse(self.path)
        body = self._read_json()

        if parsed.path == "/v1/mesh/register":
            node_id = str(body.get("node_id") or body.get("hostname") or "peer")[:64]
            conn = aios_memory.connect_rw()
            with conn:
                aios_memory.upsert_mesh_node(
                    conn,
                    node_id=node_id,
                    hostname=str(body.get("hostname", node_id))[:64],
                    os_name=str(body.get("os_name", "unknown"))[:64],
                    arch=str(body.get("arch", "unknown"))[:32],
                    cpu_model=str(body.get("cpu_model", ""))[:120],
                    cpu_threads=int(body.get("cpu_threads") or 0),
                    ram_gb=float(body.get("ram_gb") or 0.0),
                    worker_url=str(body.get("worker_url", ""))[:200],
                    capabilities=body.get("capabilities") if isinstance(body.get("capabilities"), dict) else {},
                    status="online",
                )
                aios_memory.rebuild_fts(conn)
            conn.close()
            self._json(200, {"ok": True, "registered": node_id})

        elif parsed.path == "/v1/memory/remember":
            kind = body.get("kind")
            title = str(body.get("title", "")).strip()
            text = str(body.get("body", "")).strip()
            if kind not in ("preference", "decision", "lesson", "change", "goal", "runbook") or not title or not text:
                self._json(400, {"error": "require kind, title, body"})
                return
            conn = aios_memory.connect_rw()
            with conn:
                if kind == "preference":
                    aios_memory.set_preference(conn, title, text, str(body.get("extra", "")))
                elif kind == "decision":
                    aios_memory.add_decision(conn, title, text, str(body.get("extra", "")), str(body.get("status", "active")))
                elif kind == "lesson":
                    aios_memory.add_lesson(conn, str(body.get("domain", "mesh")), title, text)
                elif kind == "change":
                    aios_memory.add_change(conn, str(body.get("domain", "mesh")), title, [], text, str(body.get("extra", "")))
                elif kind == "goal":
                    aios_memory.upsert_goal(conn, title, str(body.get("status", "active")), int(body.get("priority", 50)), text)
                elif kind == "runbook":
                    aios_memory.upsert_runbook(conn, title, str(body.get("extra", title)), text, bool(body.get("root", False)))
                aios_memory.rebuild_fts(conn)
            conn.close()
            self._json(200, {"ok": True, "saved": {"kind": kind, "title": title}})

        elif parsed.path == "/v1/chat/completions":
            req = urllib.request.Request(
                "http://127.0.0.1:8099/v1/chat/completions",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=180) as resp:
                    self._json(200, json.loads(resp.read().decode("utf-8")))
            except Exception as e:
                self._json(502, {"error": str(e)})

        elif parsed.path == "/v1/compute/run":
            kernel = str(body.get("kernel", "monte_carlo_pi"))
            params = body.get("params") if isinstance(body.get("params"), dict) else {}
            try:
                res = run_compute_kernel(kernel, params)
                self._json(200, {"ok": True, "result": res})
            except Exception as e:
                self._json(400, {"ok": False, "error": str(e)})

        elif parsed.path == "/v1/compute/cluster-bench":
            default_total = int(body.get("samples_per_node", 100_000_000)) * 2
            total_target = min(max(int(body.get("total_samples", body.get("samples", default_total))), 2_000_000), 2_000_000_000)
            c = aios_memory.connect_ro()
            hub_row = c.execute("SELECT * FROM mesh_nodes WHERE node_id = 'cachyos-hub'").fetchone()
            peers = [dict(r) for r in c.execute("SELECT * FROM mesh_nodes WHERE node_id != 'cachyos-hub' AND worker_url != '' AND status = 'online'")]
            c.close()

            # Throughput-calibrated sharding (falls back to thread-weighted until first measured run)
            cal = load_calibration()
            hub_threads = max(1, int((hub_row["cpu_threads"] if hub_row else 64) or 64))
            hub_w = cal.get("cachyos-hub", float(hub_threads) * 2.0)
            peer_ws = {
                p["node_id"]: cal.get(p["node_id"], float(max(1, int(p.get("cpu_threads") or 4))) * 1.5)
                for p in peers
            }
            total_w = hub_w + sum(peer_ws.values())
            hub_samples = max(1_000_000, int(total_target * (hub_w / total_w)))
            peer_shares = {
                p["node_id"]: max(1_000_000, min(200_000_000, int(total_target * (peer_ws[p["node_id"]] / total_w))))
                for p in peers
            }

            t0 = time.perf_counter()
            results = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(peers) + 1)) as ex:
                futs = {"cachyos-hub": ex.submit(run_compute_kernel, "monte_carlo_pi", {"samples": hub_samples, "workers": 40})}
                for peer in peers:
                    futs[peer["node_id"]] = ex.submit(
                        call_peer_worker, peer["worker_url"], self.token, "monte_carlo_pi", {"samples": peer_shares[peer["node_id"]]}
                    )
                for nid, fut in futs.items():
                    try:
                        r = fut.result()
                        rec = r["result"] if isinstance(r, dict) and "result" in r else r
                        rec["node_id"] = nid
                        results.append(rec)
                        msps = float(rec.get("msamples_per_sec") or 0.0)
                        if msps > 0:
                            prev = cal.get(nid)
                            cal[nid] = round(0.7 * msps + 0.3 * prev, 2) if prev else round(msps, 2)
                    except Exception as e:
                        results.append({"node": nid, "node_id": nid, "error": str(e)})

            save_calibration(cal)
            wall = round(time.perf_counter() - t0, 4)
            tot_samples = sum(r.get("samples", 0) for r in results if "samples" in r)
            tot_hits = sum(r.get("hits", 0) for r in results if "hits" in r)
            combined_pi = round(4.0 * tot_hits / tot_samples, 8) if tot_samples else None
            agg_msps = round((tot_samples / wall) / 1e6, 2) if wall > 0 else 0.0
            summary = {
                "ok": True,
                "scheduling": "throughput_calibrated",
                "weights_msps": {"cachyos-hub": round(hub_w, 2), **{k: round(v, 2) for k, v in peer_ws.items()}},
                "calibrated_msps": cal,
                "nodes_participated": len([r for r in results if "samples" in r]),
                "wall_sec": wall,
                "total_samples": tot_samples,
                "combined_pi": combined_pi,
                "cluster_msamples_per_sec": agg_msps,
                "per_node": results,
            }
            # Record cluster experiment automatically in aios_memory.db!
            mconn = aios_memory.connect_rw()
            with mconn:
                aios_memory.add_experiment(
                    mconn,
                    run_id=f"cluster_{int(time.time())}",
                    name="exp005_mesh_cluster_monte_carlo",
                    mode="mesh_cluster",
                    numa_policy="multi_node",
                    status="ok",
                    duration_sec=wall,
                    peak_rss_mb=0.0,
                    metrics=summary,
                    notes=f"Heterogeneous AI_OS mesh run across {summary['nodes_participated']} node(s)",
                )
                aios_memory.rebuild_fts(mconn)
            mconn.close()
            self._json(200, summary)
        else:
            self._json(404, {"error": "not found"})

    def log_message(self, fmt: str, *args: Any) -> None:
        pass


class DualStackHTTPServer(http.server.ThreadingHTTPServer):
    address_family = socket.AF_INET6

    def server_bind(self) -> None:
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def main() -> int:
    p = argparse.ArgumentParser(description="AI_OS Authenticated Multi-Node Mesh Bridge")
    p.add_argument("--host", default="::")
    p.add_argument("--port", type=int, default=8105)
    args = p.parse_args()

    BridgeHandler.token = load_token()
    register_self_node()
    if ":" in args.host:
        srv = DualStackHTTPServer((args.host, args.port), BridgeHandler)
    else:
        srv = http.server.ThreadingHTTPServer((args.host, args.port), BridgeHandler)
    print(f"AI_OS Mesh Bridge listening on [{args.host}]:{args.port}", flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    multiprocessing.set_start_method("fork", force=True)
    sys.exit(main())
