{ config, lib, pkgs, ... }:

let
  workerPy = pkgs.python3.withPackages (ps: [ ps.numpy ]);
  meshWorkerScript = pkgs.writeScript "aios-mesh-worker" ''
    #!${workerPy}/bin/python3
    import concurrent.futures
    import hmac
    import http.server
    import json
    import math
    import multiprocessing
    import os
    import platform
    import random
    import socket
    import subprocess
    import sys
    import threading
    import time
    import urllib.request
    from pathlib import Path

    HUB_URL = os.environ.get("AIOS_HUB_URL", "http://10.0.2.2:8105").rstrip("/")
    WORKER_PORT = int(os.environ.get("AIOS_WORKER_PORT", "8106"))
    ADVERTISE_URL = os.environ.get("AIOS_ADVERTISE_URL", "http://127.0.0.1:8107")
    STATE_DIR = Path(os.environ.get("STATE_DIRECTORY", "/tmp/aios-mesh-worker"))

    def load_token() -> str:
        cred_dir = os.environ.get("CREDENTIALS_DIRECTORY", "")
        if cred_dir:
            p = Path(cred_dir) / "bridge_token"
            if p.is_file():
                return p.read_text(encoding="utf-8").strip()
        fallback = Path("/etc/aios-mesh/token")
        if fallback.is_file():
            return fallback.read_text(encoding="utf-8").strip()
        raise RuntimeError("Missing bridge_token credential")

    def read_cpu_model() -> str:
        try:
            for line in Path("/proc/cpuinfo").read_text().splitlines():
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
        except Exception:
            pass
        return platform.processor() or platform.machine()

    def read_ram_gb() -> float:
        try:
            for line in Path("/proc/meminfo").read_text().splitlines():
                if line.startswith("MemTotal:"):
                    return round(int(line.split()[1]) / (1024 ** 2), 1)
        except Exception:
            pass
        return 0.0

    def detect_specs() -> dict:
        host = socket.gethostname()
        gen = os.path.basename(os.path.realpath("/run/current-system"))
        return {
            "node_id": f"{host.split('.')[0].lower()}-{platform.machine()}",
            "hostname": host,
            "os_name": f"AI_OS Nix 26.05 ({platform.release()})",
            "arch": platform.machine(),
            "cpu_model": read_cpu_model(),
            "cpu_threads": os.cpu_count() or 1,
            "ram_gb": read_ram_gb(),
            "worker_url": ADVERTISE_URL,
            "capabilities": {
                "kernels": ["monte_carlo_pi", "prime_sieve", "inventory", "python_job"],
                "custom_os": "AI_OS Nix v0.6",
                "declarative_flake": True,
                "scheduler": "eevdf",
                "numpy_avx2": True,
                "generation": gen,
            },
        }

    def _mc_worker(args):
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
            r = rng.random
            hits = 0
            for _ in range(n):
                x = r()
                y = r()
                if x * x + y * y <= 1.0:
                    hits += 1
            return hits

    def run_python_job(params: dict) -> dict:
        code = str(params.get("code", ""))
        if not code or len(code) > 65536:
            raise ValueError("code must be 1..65536 chars")
        timeout = min(max(int(params.get("timeout", 30)), 1), 60)
        filename = "".join(c for c in str(params.get("filename", "job.py")) if c.isalnum() or c in "._-") or "job.py"
        if not filename.endswith(".py"):
            filename += ".py"
        job_dir = STATE_DIR / "jobs" / f"job_{int(time.time() * 1000)}"
        job_dir.mkdir(parents=True, exist_ok=True)
        script_path = job_dir / filename
        script_path.write_text(code, encoding="utf-8")
        t0 = time.perf_counter()
        p = subprocess.run([sys.executable, str(script_path)], cwd=str(job_dir), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
        return {
            "node": socket.gethostname(),
            "os": f"AI_OS Nix 26.05 ({platform.release()})",
            "arch": platform.machine(),
            "script_path": str(script_path),
            "returncode": p.returncode,
            "duration_sec": round(time.perf_counter() - t0, 4),
            "stdout": p.stdout[:16384],
            "stderr": p.stderr[:4096],
        }

    def run_kernel(kernel: str, params: dict) -> dict:
        if kernel == "inventory":
            return {"specs": detect_specs(), "uptime": Path("/proc/uptime").read_text().strip()}
        if kernel == "python_job":
            return run_python_job(params)
        t0 = time.perf_counter()
        if kernel == "monte_carlo_pi":
            samples = min(max(int(params.get("samples", 20_000_000)), 100_000), 200_000_000)
            workers = min(max(int(params.get("workers", os.cpu_count() or 4)), 1), 32)
            per = samples // workers
            rem = samples - per * workers
            tasks = [(per + (1 if i < rem else 0), 9000 + i * 7331) for i in range(workers)]
            ctx = multiprocessing.get_context("fork")
            with concurrent.futures.ProcessPoolExecutor(max_workers=workers, mp_context=ctx) as ex:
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
            for p in range(2, int(limit ** 0.5) + 1):
                if sieve[p]:
                    sieve[p * p : limit + 1 : p] = b"\x00" * (((limit - p * p) // p) + 1)
            return {"node": socket.gethostname(), "kernel": kernel, "limit": limit, "prime_count": sum(sieve), "duration_sec": round(time.perf_counter() - t0, 4)}
        raise ValueError(f"Unsupported kernel: {kernel}")

    TOKEN = load_token()

    def register_once():
        specs = detect_specs()
        req = urllib.request.Request(
            f"{HUB_URL}/v1/mesh/register",
            data=json.dumps(specs).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def heartbeat_loop():
        while True:
            try:
                res = register_once()
                print(f"[mesh] registered with hub {HUB_URL}: {res}", flush=True)
            except Exception as exc:
                print(f"[mesh] register retry ({HUB_URL}): {exc}", file=sys.stderr, flush=True)
            time.sleep(120)

    class Handler(http.server.BaseHTTPRequestHandler):
        def _json(self, code: int, obj: dict):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/health":
                self._json(200, {"status": "ok", "service": "aios-mesh-worker", "node": socket.gethostname(), "os": "AI_OS Nix v0.6"})
                return
            self._json(404, {"error": "not found"})

        def do_POST(self):
            hdr = self.headers.get("Authorization", "")
            if not hdr.startswith("Bearer ") or not hmac.compare_digest(hdr[7:].strip(), TOKEN):
                self._json(403, {"error": "unauthorized"})
                return
            if self.path != "/v1/compute/run":
                self._json(404, {"error": "not found"})
                return
            ln = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(ln).decode("utf-8", errors="replace"))
            try:
                res = run_kernel(str(body.get("kernel", "monte_carlo_pi")), body.get("params") or {})
                self._json(200, {"ok": True, "result": res})
            except Exception as exc:
                self._json(400, {"ok": False, "error": str(exc)})

        def log_message(self, *args):
            pass

    threading.Thread(target=heartbeat_loop, daemon=True).start()
    print(f"[mesh] AI_OS Nix worker listening on 0.0.0.0:{WORKER_PORT} (advertised {ADVERTISE_URL})", flush=True)
    http.server.ThreadingHTTPServer(("0.0.0.0", WORKER_PORT), Handler).serve_forever()
  '';
in {
  networking.firewall.allowedTCPPorts = [ 8106 ];

  systemd.services.aios-mesh-worker = {
    description = "AI_OS Nix Authenticated Mesh Compute Worker (:8106 -> CachyOS Hub)";
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    wantedBy = [ "multi-user.target" ];
    unitConfig.ConditionPathExists = "/etc/aios-mesh/token";
    environment = {
      AIOS_HUB_URL = "http://10.0.2.2:8105";
      AIOS_WORKER_PORT = "8106";
      AIOS_ADVERTISE_URL = "http://127.0.0.1:8107";
    };
    serviceConfig = {
      ExecStart = "${meshWorkerScript}";
      LoadCredential = [ "bridge_token:/etc/aios-mesh/token" ];
      DynamicUser = true;
      StateDirectory = "aios-mesh-worker";
      Slice = "aios.slice";
      Restart = "always";
      RestartSec = 5;
      NoNewPrivileges = true;
      PrivateTmp = true;
      ProtectSystem = "strict";
      ProtectHome = true;
    };
  };
}
