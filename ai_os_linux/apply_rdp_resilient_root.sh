#!/usr/bin/env bash
# apply_rdp_resilient_root.sh — Transactional root + user-config hardening for cachyos
# Bracketed by Snapper pre/post snapshots via aios-ctl tx-begin / tx-end.
# Run interactively with: bash /home/mknuteson/AI_OS/apply_rdp_resilient_root.sh
set -euo pipefail

echo "=== 1. Starting Snapper pre-transaction snapshot ==="
PRE="$(sudo -n /usr/local/bin/aios-ctl tx-begin 'rdp-resilient-root-hardening')"
echo "Snapper pre snapshot: #${PRE}"

echo "=== 2. User-level KDE power & KRDP --plasma hardening ==="
sudo tee /home/arkan/.config/powerdevilrc >/dev/null <<'EOF'
[AC][Display]
DimDisplayWhenIdle=false
TurnOffDisplayWhenIdle=false

[AC][SuspendAndShutdown]
AutoSuspendAction=0
EOF
sudo chown arkan:arkan /home/arkan/.config/powerdevilrc

KRDP_DROPIN="/home/arkan/.config/systemd/user/app-org.kde.krdpserver.service.d/99-ai-os.conf"
if [ -f "$KRDP_DROPIN" ] && ! grep -q -- '--plasma' "$KRDP_DROPIN"; then
    sed -i 's|^ExecStart=/usr/bin/krdpserver |ExecStart=/usr/bin/krdpserver --plasma |' "$KRDP_DROPIN"
fi
rm -f /home/arkan/.config/systemd/user/app-org.kde.krdpserver.service.d/index.html

echo "=== 3. Disable system sleep/suspend & NVIDIA suspend hooks (fixes nvidia_uvm Oops) ==="
sudo install -d -m 0755 /etc/systemd/sleep.conf.d
sudo tee /etc/systemd/sleep.conf.d/99-ai-os-nosleep.conf >/dev/null <<'EOF'
[Sleep]
AllowSuspend=no
AllowHibernation=no
AllowHybridSleep=no
AllowSuspendThenHibernate=no
EOF
sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target
sudo systemctl disable nvidia-suspend.service nvidia-hibernate.service nvidia-resume.service nvidia-suspend-then-hibernate.service || true

echo "=== 4. Enable always-on VT2 text login fallback (Ctrl+Alt+F2 on NanoKVM) ==="
sudo systemctl enable --now getty@tty2.service

echo "=== 5. Configure fail-open password-capable SSH drop-in (stays OFF until toggled ON) ==="
sudo install -d -m 0755 /etc/ssh/sshd_config.d
sudo tee /etc/ssh/sshd_config.d/99-ai-os-toggle.conf >/dev/null <<'EOF'
# AI_OS emergency toggleable SSH (stays stopped until turned ON via Cockpit/CrowPanel/aios-ctl)
PasswordAuthentication yes
KbdInteractiveAuthentication yes
PubkeyAuthentication yes
PermitRootLogin prohibit-password
EOF
sudo ssh-keygen -A
sudo sshd -t

echo "=== 6. Extend /usr/local/bin/aios-ctl with ssh <status|on|off> and getty/sshd allowlist ==="
sudo python3 - <<'PY'
from pathlib import Path

p = Path("/usr/local/bin/aios-ctl")
src = p.read_text(encoding="utf-8")
orig = src

# 6a. Add sshd.service, getty@tty1.service, getty@tty2.service to valid_managed_unit
old_units = "ollama.service|avahi-daemon.service|scx_loader.service|docker.socket|docker.service|virtqemud.socket|virtqemud.service|tailscaled.service|btrfs-scrub@-.timer|btrfs-scrub@mnt-sas3008.timer|paccache.timer|fstrim.timer)"
new_units = "ollama.service|avahi-daemon.service|scx_loader.service|docker.socket|docker.service|virtqemud.socket|virtqemud.service|tailscaled.service|sshd.service|getty@tty1.service|getty@tty2.service|btrfs-scrub@-.timer|btrfs-scrub@mnt-sas3008.timer|paccache.timer|fstrim.timer)"
if "sshd.service|" not in src:
    assert old_units in src, "Expected valid_managed_unit line not found in aios-ctl"
    src = src.replace(old_units, new_units, 1)

# 6b. Add `ssh)` command handler before `scx)`
ssh_block = '''    ssh)
        sub="${1:-status}"
        case "$sub" in
            status)
                echo "sshd=$(systemctl is-active sshd.service 2>/dev/null || true) enabled=$(systemctl is-enabled sshd.service 2>/dev/null || true)"
                ;;
            on)
                ufw allow in on "$LAN_IFACE" from "$LAN_IPV4" to any port 22 proto tcp comment "AI_OS SSH toggle (LAN)" >/dev/null || true
                ufw allow in on "$LAN_IFACE" from "$LAN_IPV6" to any port 22 proto tcp comment "AI_OS SSH toggle (LAN IPv6)" >/dev/null || true
                ufw allow in on tailscale0 to any port 22 proto tcp comment "AI_OS SSH toggle (Tailscale)" >/dev/null || true
                systemctl start sshd.service
                echo "SSH enabled (sshd active, port 22 open on LAN + tailscale0)"
                ;;
            off)
                systemctl stop sshd.service || true
                echo "SSH disabled (sshd stopped)"
                ;;
            *)
                echo "Usage: aios-ctl ssh <status|on|off>" >&2
                exit 2
                ;;
        esac
        ;;
    scx)'''
if "\n    ssh)\n" not in src:
    assert "\n    scx)\n" in src, "Expected scx) anchor not found in aios-ctl"
    src = src.replace("\n    scx)\n", "\n" + ssh_block + "\n", 1)

if src != orig:
    p.write_text(src, encoding="utf-8")
    print("Updated /usr/local/bin/aios-ctl successfully")
else:
    print("/usr/local/bin/aios-ctl already up to date")
PY
sudo bash -n /usr/local/bin/aios-ctl

echo "=== 6b. Open LAN staging port 3390/tcp for side-by-side RDP VM ==="
sudo ufw allow in on enp0s25 from 192.168.8.0/24 to any port 3390 proto tcp comment "AI_OS RDP VM Staging (LAN)" >/dev/null || true
sudo ufw allow in on enp0s25 from fdba:bac3:3a9a:aa6a::/64 to any port 3390 proto tcp comment "AI_OS RDP VM Staging (LAN IPv6)" >/dev/null || true

echo "=== 6c. Enable passwordless sudo for arkan on trusted local host (Option A) ==="
TMP_SUDO="$(mktemp)"
printf 'arkan ALL=(ALL) NOPASSWD: ALL\n' > "$TMP_SUDO"
sudo visudo -cf "$TMP_SUDO"
sudo install -o root -g root -m 0440 "$TMP_SUDO" /etc/sudoers.d/99-ai-os-arkan-nopasswd
rm -f "$TMP_SUDO"

echo "=== 7. Closing Snapper post-transaction snapshot ==="
POST="$(sudo -n /usr/local/bin/aios-ctl tx-end "$PRE" 'rdp-resilient-root-hardening')"
echo "Done! Snapper snapshots: pre=#${PRE} post=#${POST}"
echo ""
echo "Verify SSH toggle:"
sudo -n /usr/local/bin/aios-ctl ssh status
echo ""
echo "NOTE: Reboot when ready (after testing the RDP VM on :3390 and Cockpit /ops console) to clear the wedged NVIDIA driver from 02:11."
