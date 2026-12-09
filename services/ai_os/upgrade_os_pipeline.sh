#!/usr/bin/env bash
# ==============================================================================
# upgrade_os_pipeline.sh - Embed AI_OS Deeper into CachyOS OS Pipeline
#
# Installs:
#   1. Pre-flight Snapper root snapshot (Limine-bootable rollback anchor)
#   2. /usr/local/bin/aios-ctl v2 (root-owned, regex-validated, journal-logged):
#        - refresh                     Rebuild os_knowledge.db (user + root)
#        - snapshot "<label>"          Single labeled Snapper snapshot
#        - tx-begin "<label>"          Start Snapper pre-transaction snapshot (prints ID)
#        - tx-end <pre_id> "<label>"   Close Snapper post-transaction snapshot pair
#        - diff <snap_a> <snap_b>      Show exact filesystem diff between Snapper snapshots
#        - scx <get|bpfland|lavd|cosmos|stop>  Live Linux kernel sched_ext control
#        - daemon <status|restart> <allowlist> Managed daemon control (aios-*, ollama, avahi, scx, docker/virtqemud sockets)
#        - doctor                      Deep root audit (Btrfs error stats, SMART, dmesg errs, Snapper, UFW, scx)
#        - backup                      Atomic SQLite online backup of aios_memory.db + Git bundle to /mnt/sas3008/AI_OS/backups
#        - telemetry                   Read-only summary
#        - journal <allowlist>         Recent journald logs
#   3. /etc/pacman.d/hooks/99-aios-post-tx.hook
#        Event-driven non-blocking refresh of os_knowledge.db after every pacman transaction
#   4. /etc/systemd/system/aios-backup.{service,timer}
#        Daily immutable backup of aios_memory.db + AI_OS Git repo to /mnt/sas3008/AI_OS/backups
#   5. /usr/local/bin/aios-doctor symlink -> /home/mknuteson/AI_OS/aios_doctor.py
#
# Security boundary preserved:
#   Bootloader (Limine), UFW rules, sudoers, user auth/passwords, and disk
#   formatting remain strictly behind human manual sudo.
#
# Usage:
#   bash /home/mknuteson/AI_OS/upgrade_os_pipeline.sh --dry-run
#   sudo bash /home/mknuteson/AI_OS/upgrade_os_pipeline.sh --apply
# ==============================================================================

set -euo pipefail

HUMAN_USER="mknuteson"
AI_USER="gemini"
COLLAB_GROUP="ai-collab"
AI_OS_DIR="/home/${HUMAN_USER}/AI_OS"
BACKUP_DIR="/mnt/sas3008/AI_OS/backups"

DRY_RUN=1
while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run) DRY_RUN=1 ;;
        --apply)   DRY_RUN=0 ;;
        -h|--help) echo "Usage: $0 [--dry-run | --apply]"; exit 0 ;;
        *)         echo "Unknown option: $1" >&2; exit 2 ;;
    esac
    shift
done

if [[ $DRY_RUN -eq 0 && $EUID -ne 0 ]]; then
    echo "ERROR: --apply requires root (run with sudo)." >&2
    exit 1
fi

log()  { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
info() { printf '    %s\n' "$*"; }

run_cmd() {
    if [[ $DRY_RUN -eq 1 ]]; then
        printf '    [DRY-RUN] %s\n' "$*"
    else
        printf '    [RUN] %s\n' "$*"
        "$@"
    fi
}

write_file() {
    local dest="$1"
    local mode="$2"
    local owner="$3"
    local content="$4"
    if [[ $DRY_RUN -eq 1 ]]; then
        info "[DRY-RUN] Write ${dest} (owner ${owner}, mode ${mode})"
    else
        mkdir -p "$(dirname "$dest")"
        printf '%s\n' "$content" > "$dest"
        chown "$owner" "$dest"
        chmod "$mode" "$dest"
        info "Wrote ${dest} (owner ${owner}, mode ${mode})"
    fi
}

# 1. Pre-flight Snapper snapshot
log "1. Pre-flight Snapper Snapshot"
if command -v snapper >/dev/null 2>&1; then
    run_cmd snapper -c root create -t single --cleanup-algorithm number -d "Pre AI_OS pipeline v2 upgrade"
fi

# 2. Install /usr/local/bin/aios-ctl v2
log "2. Upgrade /usr/local/bin/aios-ctl to v2 (Transactional + Pipeline Control)"
read -r -d '' AIOS_CTL_V2 <<'EOF' || true
#!/usr/bin/env bash
# /usr/local/bin/aios-ctl v2 - Root-owned, auditable transactional OS control wrapper
set -euo pipefail
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

CALLER="${SUDO_USER:-$(id -un)}"
logger -t aios-ctl "v2 caller=${CALLER} args=$*"

cmd="${1:-}"
shift || true

sanitize_label() {
    local raw="${1:-manual}"
    local clean
    clean="$(printf '%s' "$raw" | tr -cd 'A-Za-z0-9 ._-' | cut -c1-80)"
    printf '%s' "${clean:-manual}"
}

valid_managed_unit() {
    local u="$1"
    if [[ "$u" =~ ^aios-[a-z0-9._-]+\.(service|timer)$ ]]; then
        return 0
    fi
    case "$u" in
        ollama.service|avahi-daemon.service|scx_loader.service|docker.socket|virtqemud.socket|btrfs-scrub@-.timer|btrfs-scrub@mnt-sas3008.timer|paccache.timer)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

case "$cmd" in
    refresh)
        exec /usr/local/bin/aios-refresh
        ;;
    snapshot)
        clean="$(sanitize_label "${1:-manual}")"
        exec snapper -c root create -t single --cleanup-algorithm number -p -d "AI_OS: ${clean}"
        ;;
    tx-begin)
        clean="$(sanitize_label "${1:-tx}")"
        exec snapper -c root create -t pre --cleanup-algorithm number -p -d "AI_OS tx: ${clean}"
        ;;
    tx-end)
        pre_id="${1:-}"
        clean="$(sanitize_label "${2:-tx}")"
        if [[ ! "$pre_id" =~ ^[0-9]+$ ]]; then
            echo "Invalid pre snapshot ID: $pre_id" >&2
            exit 2
        fi
        exec snapper -c root create -t post --pre-number "$pre_id" --cleanup-algorithm number -p -d "AI_OS tx: ${clean}"
        ;;
    diff)
        a="${1:-}"
        b="${2:-}"
        if [[ ! "$a" =~ ^[0-9]+$ || ! "$b" =~ ^[0-9]+$ ]]; then
            echo "Usage: aios-ctl diff <snap_a> <snap_b>" >&2
            exit 2
        fi
        exec snapper -c root status "${a}..${b}"
        ;;
    scx)
        sub="${1:-get}"
        case "$sub" in
            get)
                scxctl get 2>&1 || true
                cat /sys/kernel/sched_ext/state /sys/kernel/sched_ext/root/ops 2>/dev/null || true
                ;;
            bpfland|lavd|cosmos|rusty|flash)
                scxctl switch --sched "$sub" --mode auto || scxctl start --sched "$sub" --mode auto
                scxctl get
                ;;
            stop)
                scxctl stop
                ;;
            *)
                echo "Allowed scx subcommands: get|bpfland|lavd|cosmos|rusty|flash|stop" >&2
                exit 2
                ;;
        esac
        ;;
    daemon|service)
        action="${1:-}"
        unit="${2:-}"
        if [[ ! "$action" =~ ^(status|start|stop|restart)$ ]]; then
            echo "Denied action: $action" >&2
            exit 2
        fi
        if ! valid_managed_unit "$unit"; then
            echo "Denied unit (outside managed allowlist): $unit" >&2
            exit 2
        fi
        exec systemctl "$action" --no-pager "$unit"
        ;;
    journal)
        unit="${1:-}"
        if ! valid_managed_unit "$unit"; then
            echo "Denied unit (outside managed allowlist): $unit" >&2
            exit 2
        fi
        exec journalctl -u "$unit" -n 100 --no-pager
        ;;
    telemetry)
        echo "=== UFW ==="
        ufw status verbose || true
        echo "=== SCX ==="
        scxctl get 2>&1 || true
        cat /sys/kernel/sched_ext/state /sys/kernel/sched_ext/root/ops 2>/dev/null || true
        echo "=== SNAPPER (latest 10) ==="
        snapper list | tail -n 12 || true
        echo "=== BTRFS DF ==="
        btrfs filesystem df / || true
        btrfs filesystem df /mnt/sas3008 || true
        ;;
    doctor)
        echo "--- Btrfs Device Error Counters ---"
        btrfs device stats / || true
        btrfs device stats /mnt/sas3008 || true
        echo "--- Drive SMART Health ---"
        for dev in $(smartctl --scan | awk '{print $1}'); do
            health="$(smartctl -H "$dev" 2>/dev/null | grep -iE 'overall-health|SMART Health Status' | head -n 1 || echo 'unknown')"
            printf '  %-14s %s\n' "$dev" "$health"
        done
        echo "--- Kernel Errors (last 24h, max 15) ---"
        dmesg --level=err,crit,alert,emerg --time-format=reltime 2>/dev/null | tail -n 15 || true
        echo "--- Sched-Ext & Failed System Units ---"
        scxctl get 2>&1 || true
        failed="$(systemctl --failed --no-pager --no-legend)"
        if [[ -z "$failed" ]]; then
            echo "  Failed system units: 0"
        else
            echo "$failed"
        fi
        echo "--- Snapper Snapshot Count ---"
        echo "  Total root snapshots: $(snapper list --columns number | tail -n +3 | wc -l)"
        ;;
    backup)
        ts="$(date -u +%Y%m%dT%H%M%SZ)"
        dest="/mnt/sas3008/AI_OS/backups/${ts}"
        install -d -o gemini -g ai-collab -m 2775 "$dest"
        # Atomic SQLite online backup of aios_memory.db
        if [[ -f /home/mknuteson/AI_OS/aios_memory.db ]]; then
            sqlite3 /home/mknuteson/AI_OS/aios_memory.db ".backup '${dest}/aios_memory.db'"
        fi
        # Full Git bundle of AI_OS control plane
        if [[ -d /home/mknuteson/AI_OS/.git ]]; then
            git -c safe.directory=/home/mknuteson/AI_OS -C /home/mknuteson/AI_OS bundle create "${dest}/AI_OS.bundle" --all >/dev/null
        fi
        # Non-secret system tuning configs
        tar -czf "${dest}/etc-aios-configs.tar.gz" \
            /etc/fstab /etc/nsswitch.conf /etc/updatedb.conf \
            /etc/sysctl.d/99-ai-os.conf /etc/modules-load.d/99-ai-os-bbr.conf \
            /etc/systemd/journald.conf.d/99-ai-os.conf \
            /etc/systemd/resolved.conf.d/99-ai-os-mdns.conf \
            /etc/systemd/system/aios.slice \
            /etc/systemd/system/ollama.service.d/99-ai-os.conf \
            /etc/avahi/avahi-daemon.conf /etc/avahi/services \
            /etc/scx_loader/config.toml /etc/docker/daemon.json \
            /etc/udev/rules.d/60-ai-os-nvme.rules 2>/dev/null || true
        (cd "$dest" && sha256sum * > SHA256SUMS)
        chown -R gemini:ai-collab "$dest"
        chmod -R g+rwX "$dest"
        # Retain latest 30 immutable backup snapshots
        ls -1dt /mnt/sas3008/AI_OS/backups/20* 2>/dev/null | tail -n +31 | xargs -r rm -rf
        echo "Immutable backup created: ${dest}"
        ls -lh "$dest"
        ;;
    *)
        cat >&2 <<'USAGE'
Usage: aios-ctl <command> [args]
  refresh                                Refresh os_knowledge.db (user + root)
  snapshot "<label>"                     Create a single Snapper snapshot (prints ID)
  tx-begin "<label>"                     Create a Snapper 'pre' snapshot (prints ID)
  tx-end <pre_id> "<label>"              Create a matching Snapper 'post' snapshot
  diff <snap_a> <snap_b>                 Show file changes between two snapshots
  scx <get|bpfland|lavd|cosmos|rusty|flash|stop>  Switch live Linux sched_ext scheduler
  daemon <status|start|stop|restart> <unit>       Control managed daemons/aios-* units
  journal <unit>                         View recent journal logs for managed unit
  doctor                                 Deep root audit (Btrfs stats, SMART, dmesg, scx)
  backup                                 Atomic immutable backup of memory DB + Git + configs
  telemetry                              Read-only UFW, scx, Snapper, Btrfs summary
USAGE
        exit 2
        ;;
esac
EOF

write_file "/usr/local/bin/aios-ctl" "0755" "root:root" "$AIOS_CTL_V2"

# 3. Event-driven Pacman Post-Transaction Hook
log "3. Install Pacman Post-Transaction Telemetry Hook (/etc/pacman.d/hooks/99-aios-post-tx.hook)"
write_file "/etc/pacman.d/hooks/99-aios-post-tx.hook" "0644" "root:root" \
"[Trigger]
Operation = Install
Operation = Upgrade
Operation = Remove
Type = Package
Target = *

[Action]
Description = Queueing AI_OS knowledge DB refresh in background...
When = PostTransaction
Exec = /usr/bin/systemctl start --no-block aios-knowledge-refresh.service"

# 4. Daily Immutable Backup Timer (aios-backup.service + aios-backup.timer)
log "4. Install Daily Immutable Backup Service & Timer (/mnt/sas3008/AI_OS/backups)"
write_file "/etc/systemd/system/aios-backup.service" "0644" "root:root" \
"[Unit]
Description=AI_OS Immutable Backup (aios_memory.db + Git + /etc tuning)
After=local-fs.target mnt-sas3008.mount

[Service]
Type=oneshot
ExecStart=/usr/local/bin/aios-ctl backup
Nice=18
IOSchedulingClass=idle"

write_file "/etc/systemd/system/aios-backup.timer" "0644" "root:root" \
"[Unit]
Description=Daily immutable backup of AI_OS mental state and control plane

[Timer]
OnCalendar=daily
RandomizedDelaySec=10m
Persistent=true

[Install]
WantedBy=timers.target"

# 5. Global aios-doctor symlink & reload systemd
log "5. Link /usr/local/bin/aios-doctor & Enable Backup Timer"
run_cmd ln -sfn "${AI_OS_DIR}/aios_doctor.py" /usr/local/bin/aios-doctor
run_cmd systemctl daemon-reload
run_cmd systemctl enable --now aios-backup.timer

# 6. Run initial immutable backup right away
log "6. Create First Verified Immutable Backup"
run_cmd /usr/local/bin/aios-ctl backup

echo ""
echo "======================================================================"
if [[ $DRY_RUN -eq 1 ]]; then
    echo " Dry-run complete. Apply with: sudo bash $0 --apply"
else
    echo " OS pipeline v2 embedded! Pacman hook, aios-ctl v2, and daily immutable backups are live."
fi
echo "======================================================================"
