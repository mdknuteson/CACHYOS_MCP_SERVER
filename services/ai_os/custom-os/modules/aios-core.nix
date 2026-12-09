{ config, lib, pkgs, ... }:

let
  aiosPy = pkgs.python3.withPackages (ps: [ ps.numpy ]);
  aiosHealthScript = pkgs.writeScript "aios-node-health" ''
    #!${aiosPy}/bin/python3
    import http.server, json, os, platform, socket, time

    def read_mem():
        info = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                info[k.strip()] = int(v.strip().split()[0])
        return {
            "total_mb": round(info.get("MemTotal", 0) / 1024, 1),
            "avail_mb": round(info.get("MemAvailable", 0) / 1024, 1),
        }

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/health":
                self.send_response(404)
                self.end_headers()
                return
            with open("/proc/uptime") as f:
                uptime_s = float(f.read().split()[0])
            def read_sys(path):
                try:
                    return open(path).read().strip()
                except Exception:
                    return ""
            payload = {
                "status": "ok",
                "os": "AI_OS Nix",
                "version": "0.6.0",
                "hostname": socket.gethostname(),
                "kernel": platform.release(),
                "arch": platform.machine(),
                "python": platform.python_version(),
                "cpus": os.cpu_count(),
                "uptime_sec": round(uptime_s, 1),
                "memory": read_mem(),
                "thp": read_sys("/sys/kernel/mm/transparent_hugepage/enabled"),
                "vda_sched": read_sys("/sys/block/vda/queue/scheduler"),
                "sched_ext": read_sys("/sys/kernel/sched_ext/state"),
                "sched_ext_ops": read_sys("/sys/kernel/sched_ext/root/ops"),
                "generation": os.path.basename(os.path.realpath("/run/current-system")),
            }
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *args):
            pass

    http.server.ThreadingHTTPServer(("127.0.0.1", 8200), Handler).serve_forever()
  '';
in {
  # Custom OS Identity
  system.nixos.distroName = "AI_OS Nix";
  system.nixos.label = "aios-v0.6";
  system.stateVersion = "26.05";

  # Native EEVDF scheduler inside KVM (A/B proved nested scx_bpfland regresses guest CPU by -2.2%)
  services.scx.enable = false;

  # Declarative Nix Flakes + Automatic Store Hygiene
  nix.settings = {
    experimental-features = [ "nix-command" "flakes" ];
    auto-optimise-store = true;
  };
  nix.gc = {
    automatic = true;
    dates = "weekly";
    options = "--delete-older-than 14d";
  };

  # Kernel & Memory Tuning (v0.4 A/B candidate: smoother writeback, VFS cache retention, 16 MiB mesh buffers)
  boot.kernelModules = [ "tcp_bbr" ];
  boot.kernel.sysctl = {
    "net.core.default_qdisc" = "fq";
    "net.ipv4.tcp_congestion_control" = "bbr";
    "net.core.rmem_max" = 16777216;
    "net.core.wmem_max" = 16777216;
    "net.core.somaxconn" = 4096;
    "vm.swappiness" = 10;
    "vm.vfs_cache_pressure" = 50;
    "vm.dirty_background_bytes" = 67108864;   # 64 MiB
    "vm.dirty_bytes" = 536870912;             # 512 MiB
    "fs.inotify.max_user_watches" = 524288;
  };
  zramSwap = {
    enable = true;
    algorithm = "zstd";
    memoryPercent = 50;
  };

  # Security Posture: Default-Deny Firewall, Key-Only SSH
  networking.firewall = {
    enable = true;
    allowedTCPPorts = [ 22 ];
  };

  # AI_OS Workload Slice (v0.5: proportional CPUWeight scheduling, zero CFS bandwidth throttling stalls)
  systemd.slices.aios = {
    description = "AI_OS Managed Agent & Compute Workload Slice";
    sliceConfig = {
      CPUWeight = 100;
      IOWeight = 50;
    };
  };

  # v0.5/v0.6 KVM/Virtio Memory & Block I/O Acceleration (A/B proved rq_affinity=2 hurts virtio fsync; keep default 1)
  systemd.tmpfiles.rules = [
    "w- /sys/kernel/mm/transparent_hugepage/enabled - - - - always"
    "w- /sys/kernel/mm/transparent_hugepage/defrag - - - - defer+madvise"
    "w- /sys/block/vda/queue/scheduler - - - - none"
    "w- /sys/block/vda/queue/read_ahead_kb - - - - 512"
  ];
  services.udev.extraRules = ''
    ACTION=="add|change", KERNEL=="vd[a-z]", ATTR{queue/scheduler}="none", ATTR{queue/read_ahead_kb}="512"
  '';

  # Hardened Declarative Native Agent Telemetry Service (:8200)
  systemd.services.aios-node-health = {
    description = "AI_OS Nix Native Node Health & Generation API (127.0.0.1:8200)";
    after = [ "network.target" ];
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      ExecStart = "${aiosHealthScript}";
      DynamicUser = true;
      Slice = "aios.slice";
      Restart = "always";
      RestartSec = 3;
      NoNewPrivileges = true;
      PrivateTmp = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      MemoryDenyWriteExecute = false;
      RestrictAddressFamilies = [ "AF_INET" "AF_UNIX" ];
    };
  };

  # Core AI_OS Systems & Development Toolchain (Python 3.14 + NumPy AVX2)
  environment.systemPackages = with pkgs; [
    git
    aiosPy
    uv
    ripgrep
    fd
    jq
    htop
    btop
    tmux
    curl
    sqlite
    restic
    numactl
    cloud-init
  ];

  # Operator MOTD
  users.motd = ''
    ==================================================================
      AI_OS Nix v0.6 — Declarative Custom Linux OS (EEVDF + Py3.13 + NumPy AVX2)
      Rebuild: sudo nixos-rebuild switch --flake /etc/aios-os#aios-nix
      Health:  curl -s http://127.0.0.1:8200/health | jq
    ==================================================================
  '';
}
