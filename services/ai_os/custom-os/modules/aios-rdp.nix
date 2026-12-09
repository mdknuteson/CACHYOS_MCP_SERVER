{ config, lib, pkgs, ... }:

let
  rdpHealthScript = pkgs.writeScript "aios-rdp-health" ''
    #!${pkgs.python3}/bin/python3
    import http.server, json, os

    def listening_3389() -> bool:
        for path in ("/proc/net/tcp6", "/proc/net/tcp"):
            try:
                for ln in open(path).read().splitlines()[1:]:
                    cols = ln.split()
                    if len(cols) >= 4 and cols[3] == "0A" and cols[1].endswith(":0D3D"):
                        return True
            except OSError:
                pass
        return False

    def sesman_ready() -> bool:
        return any(os.path.exists(p) for p in ("/run/xrdp/sesman.socket", "/var/run/xrdp/sesman.socket"))

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in ("/health", "/ready"):
                self.send_response(404)
                self.end_headers()
                return
            xrdp_ok = listening_3389()
            sesman_ok = sesman_ready()
            ok = xrdp_ok and sesman_ok
            body = json.dumps({"ok": ok, "xrdp": xrdp_ok, "sesman": sesman_ok}).encode()
            self.send_response(200 if ok else 503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *args):
            pass

    http.server.ThreadingHTTPServer(("0.0.0.0", 3399), H).serve_forever()
  '';

  clipSyncScript = pkgs.writeScript "aios-clip-sync" ''
    #!${pkgs.python3}/bin/python3
    import hashlib, os, subprocess, time
    from pathlib import Path

    SHARED = Path("/host/nvme-fast/scratch/shared_clipboard.txt")
    MAX_LEN = 65536
    XCLIP = "${pkgs.xclip}/bin/xclip"
    AUTOCUTSEL = "${pkgs.autocutsel}/bin/autocutsel"

    # Keep X11 PRIMARY (highlight) and CLIPBOARD (Ctrl+C) synced with xrdp-chansrv
    subprocess.Popen([AUTOCUTSEL, "-fork"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.Popen([AUTOCUTSEL, "-selection", "PRIMARY", "-fork"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def read_xclip() -> str | None:
        try:
            p = subprocess.run([XCLIP, "-o", "-selection", "clipboard"], capture_output=True, text=True, timeout=1.0)
            return p.stdout[:MAX_LEN] if p.returncode == 0 else None
        except Exception:
            return None

    def write_xclip(text: str) -> None:
        try:
            subprocess.run([XCLIP, "-i", "-selection", "clipboard"], input=text, text=True, timeout=1.0)
            subprocess.run([XCLIP, "-i", "-selection", "primary"], input=text, text=True, timeout=1.0)
        except Exception:
            pass

    def h(s: str) -> str:
        return hashlib.sha256(s.encode("utf-8", errors="replace")).hexdigest()

    last_x = ""
    last_f = ""
    last_mtime = 0.0

    while True:
        time.sleep(0.5)
        try:
            if SHARED.is_file():
                mt = SHARED.stat().st_mtime
                if mt > last_mtime:
                    ftxt = SHARED.read_text(encoding="utf-8", errors="replace")[:MAX_LEN]
                    fh = h(ftxt)
                    last_mtime = mt
                    if fh != last_f and fh != last_x:
                        last_f = fh
                        last_x = fh
                        write_xclip(ftxt)
                        continue
            xtxt = read_xclip()
            if xtxt is not None:
                xh = h(xtxt)
                if xh != last_x:
                    last_x = xh
                    if xh != last_f:
                        last_f = xh
                        SHARED.parent.mkdir(parents=True, exist_ok=True)
                        tmp = SHARED.with_suffix(".vm.tmp")
                        tmp.write_text(xtxt, encoding="utf-8")
                        tmp.replace(SHARED)
                        last_mtime = SHARED.stat().st_mtime
        except Exception:
            pass
  '';

  hostShellScript = pkgs.writeShellScriptBin "cachyos-host-shell" ''
    echo "=== Connecting to cachyos host ==="
    if nc -z -w 1 10.0.2.2 22 2>/dev/null; then
      exec ssh -o StrictHostKeyChecking=accept-new arkan@10.0.2.2
    else
      echo "Host SSH (:22) is currently OFF."
      echo "Opening Cockpit Ops Console (http://10.0.2.2:8100/ops) where you can use the embedded root-capable console or toggle SSH ON..."
      ${pkgs.xdg-utils}/bin/xdg-open "http://10.0.2.2:8100/ops" >/dev/null 2>&1 &
      read -rp "Press Enter to close..." _
    fi
  '';

  desktopShortcuts = pkgs.writeShellScript "aios-rdp-desktop-setup" ''
    set -euo pipefail
    for u in arkan nixos; do
      home_dir="/home/$u"
      [ -d "$home_dir" ] || continue
      mkdir -p "$home_dir/Desktop"
      printf '%s\n' \
        '[Desktop Entry]' 'Type=Application' 'Name=AI_OS Cockpit & Console (/ops)' \
        'Exec=chromium --no-first-run --new-window http://10.0.2.2:8100/ops' \
        'Icon=utilities-system-monitor' 'Terminal=false' \
        > "$home_dir/Desktop/AI_OS-Cockpit-Ops.desktop"
      printf '%s\n' \
        '[Desktop Entry]' 'Type=Application' 'Name=Antigravity Web Console (:8110)' \
        'Exec=chromium --no-first-run --new-window http://10.0.2.2:8110' \
        'Icon=utilities-terminal' 'Terminal=false' \
        > "$home_dir/Desktop/Antigravity-Web-Console.desktop"
      printf '%s\n' \
        '[Desktop Entry]' 'Type=Application' 'Name=NanoKVM Hardware Console' \
        'Exec=chromium --no-first-run --new-window http://192.168.8.175' \
        'Icon=video-display' 'Terminal=false' \
        > "$home_dir/Desktop/NanoKVM-Console.desktop"
      printf '%s\n' \
        '[Desktop Entry]' 'Type=Application' 'Name=Host Terminal (cachyos)' \
        'Exec=xfce4-terminal -e cachyos-host-shell' \
        'Icon=utilities-terminal' 'Terminal=false' \
        > "$home_dir/Desktop/Host-Terminal-cachyos.desktop"
      printf '%s\n' \
        '[Desktop Entry]' 'Type=Application' 'Name=Host Files (/host)' \
        'Exec=thunar /host' \
        'Icon=folder' 'Terminal=false' \
        > "$home_dir/Desktop/Host-Files.desktop"
      chmod +x "$home_dir/Desktop/"*.desktop
      chown -R "$u:users" "$home_dir/Desktop" || true
      mkdir -p "$home_dir/.config/autostart"
      printf '%s\n' \
        '[Desktop Entry]' 'Type=Application' 'Name=AI_OS Clipboard Sync' \
        "Exec=${clipSyncScript}" 'X-GNOME-Autostart-enabled=true' \
        > "$home_dir/.config/autostart/aios-clip-sync.desktop"
      chown -R "$u:users" "$home_dir/.config/autostart" || true
    done
  '';
in
{
  # Fast cold-boot tuning (~7-9s on NVMe KVM: skip dhcpcd's 5s ARP collision wait on virtual SLIRP)
  boot.loader.timeout = lib.mkForce 0;
  boot.initrd.kernelModules = [ "virtiofs" ];
  networking.dhcpcd.extraConfig = ''
    noarp
    ipv4only
  '';

  # Desktop + XRDP (100% GPU-independent via xorgxrdp)
  services.xserver = {
    enable = true;
    desktopManager.xfce.enable = true;
    displayManager.lightdm.enable = false;
  };
  services.displayManager.defaultSession = "xfce";

  services.xrdp = {
    enable = true;
    defaultWindowManager = "startxfce4";
    openFirewall = true;
    audio.enable = false;
  };

  # Never sleep, lock, or blank inside the RDP VM
  systemd.targets.sleep.enable = false;
  systemd.targets.suspend.enable = false;
  systemd.targets.hibernate.enable = false;
  systemd.targets.hybrid-sleep.enable = false;

  # Allow RDP + internal guest health probe
  networking.firewall.allowedTCPPorts = [ 22 3389 3399 ];

  # Primary operator account (password injected imperatively during provisioning, never committed)
  users.users.arkan = {
    isNormalUser = true;
    extraGroups = [ "wheel" "audio" "video" ];
    openssh.authorizedKeys.keys = [
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINP8DL+S9dEyn9dntFr0NB7ZfsJ1aq1uN6XUs90B8dOY arkan@cachyos-aios-lab"
    ];
  };

  # GUI & operator utilities
  environment.systemPackages = with pkgs; [
    chromium
    xfce.xfce4-terminal
    xfce.thunar
    xfce.mousepad
    xfce.xfce4-taskmanager
    xdg-utils
    xclip
    xsel
    autocutsel
    netcat-gnu
    tmux
    htop
    git
    curl
    jq
    openssh
    hostShellScript
  ];

  # Host VirtioFS shares (automounted on demand, nofail so boot never blocks)
  systemd.tmpfiles.rules = [
    "d /host 0755 root root -"
    "d /host/nvme-fast 0755 root root -"
    "d /host/AI_OS 0755 root root -"
    "d /host/sas3008 0755 root root -"
  ];

  fileSystems."/host/nvme-fast" = {
    device = "host-nvme";
    fsType = "virtiofs";
    options = [ "rw" "nofail" "x-systemd.automount" "x-systemd.mount-timeout=5s" ];
  };
  fileSystems."/host/AI_OS" = {
    device = "host-aios";
    fsType = "virtiofs";
    options = [ "rw" "nofail" "x-systemd.automount" "x-systemd.mount-timeout=5s" ];
  };
  fileSystems."/host/sas3008" = {
    device = "host-sas";
    fsType = "virtiofs";
    options = [ "ro" "nofail" "x-systemd.automount" "x-systemd.mount-timeout=5s" ];
  };

  # Populate desktop shortcuts on boot
  systemd.services.aios-rdp-desktop-setup = {
    description = "Populate AI_OS RDP VM Desktop Shortcuts";
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      Type = "oneshot";
      ExecStart = desktopShortcuts;
    };
  };

  # Fast HTTP readiness probe (:3399) used by host aios_rdp_proxy.py to detect real xrdp availability
  systemd.services.aios-rdp-health = {
    description = "AI_OS RDP Guest Readiness Probe (:3399)";
    after = [ "network.target" "xrdp.service" ];
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      ExecStart = rdpHealthScript;
      Restart = "always";
      RestartSec = 1;
    };
  };
}
