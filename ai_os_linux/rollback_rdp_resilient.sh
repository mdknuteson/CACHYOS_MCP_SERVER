#!/usr/bin/env bash
# rollback_rdp_resilient.sh — Cleanly rolls back all side-by-side RDP VM / Cockpit Console / HMI changes
set -euo pipefail

BACKUP_DIR="/home/arkan/.gemini/antigravity-cli/brain/31e8df28-1a87-416f-8087-4fab639f81cc/scratch/pre_edit_backups"
AIOS_DIR="/home/mknuteson/AI_OS"

echo "=== Stopping & removing newly added side-by-side services ==="
for u in aios-vm-rdp-proxy.service aios-console-ttyd.service aios-ops-agent.service; do
    if [ -f "/etc/systemd/system/${u}" ]; then
        sudo -n /usr/local/bin/aios-ctl unit-remove "$u" || true
    fi
done

echo "=== Removing temporary staging UFW 3390/tcp rule ==="
sudo -n /usr/local/bin/aios-ctl ufw-lan delete 3390 tcp "AI_OS RDP VM Staging" || true

echo "=== Stopping aios-rdp VM if running ==="
python3 "$AIOS_DIR/aios_lab.py" stop aios-rdp --direct 2>/dev/null || true

echo "=== Restoring pre-edit files ==="
for f in aios_lab.py aios_cockpit.py aios_watchdog.py aios_hmi_bridge.py services.json; do
    [ -f "$BACKUP_DIR/$f" ] && cp -f "$BACKUP_DIR/$f" "$AIOS_DIR/$f"
done
[ -f "$BACKUP_DIR/ops.html" ] && cp -f "$BACKUP_DIR/ops.html" "$AIOS_DIR/web/ops.html"
[ -f "$BACKUP_DIR/flake.nix" ] && cp -f "$BACKUP_DIR/flake.nix" "$AIOS_DIR/custom-os/flake.nix"

echo "=== Restarting Cockpit, HMI & host KRDP ==="
sudo -n /usr/local/bin/aios-ctl daemon restart aios-cockpit.service || true
sudo -n /usr/local/bin/aios-ctl daemon restart aios-hmi.service || true
systemctl --user start app-org.kde.krdpserver.service 2>/dev/null || true

echo "Rollback complete. Baseline Snapper snapshot before this session was #318."
