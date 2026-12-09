#!/usr/bin/env bash
# ==============================================================================
# optimize_ai_os.sh - Modular CachyOS Optimization & Remediation Script for AI_OS
#
# Tailored specifically from /home/mknuteson/AI_OS/os_knowledge.db for:
#   Dell Precision Tower 7910 | Dual Xeon E5-2697A v4 (64T) | 251 GiB RAM
#   Samsung 990 PRO Btrfs (Limine + Snapper) | 4x8TB SAS3008 Btrfs RAID10
#
# Usage:
#   bash /home/mknuteson/AI_OS/optimize_ai_os.sh --dry-run
#   sudo bash /home/mknuteson/AI_OS/optimize_ai_os.sh --apply
#   sudo bash /home/mknuteson/AI_OS/optimize_ai_os.sh --apply --lockdown-ufw --enable-iommu
#   sudo bash /home/mknuteson/AI_OS/optimize_ai_os.sh --all
#
# All actions are idempotent. A Snapper pre-flight snapshot is taken before any
# system change when running with --apply / --all.
# ==============================================================================

set -euo pipefail

TARGET_USER="mknuteson"
AI_OS_DIR="/home/${TARGET_USER}/AI_OS"
LAN_SUBNET="192.168.8.0/24"
KVM_SUBNET="10.232.129.0/24"

# Modes & feature toggles
DRY_RUN=1
YES_MODE=0

DO_SNAPSHOT=1
DO_AUDIO=1
DO_TOOLS=1
DO_SYSCTL=1
DO_HYGIENE=1
DO_CONTAINERS=1
DO_AIOS_CLI=1

# Opt-in modules (higher-impact security/boot/scheduler choices)
DO_LOCKDOWN_UFW=0
DO_ENABLE_IOMMU=0
DO_ENABLE_SCX=0
DO_ENABLE_TAILSCALE=0

usage() {
    cat <<'EOF'
Usage: optimize_ai_os.sh [OPTIONS]

Execution mode (default is --dry-run):
  --dry-run            Preview every planned action without modifying the OS (default)
  --apply              Execute core optimization & remediation modules (requires sudo)
  --all                Execute core modules PLUS all opt-in modules below (requires sudo)
  -y, --yes            Non-interactive pacman confirmations where safe

Core modules (enabled by default; skip any with --no-<module>):
  --no-snapshot        Skip pre-flight Snapper root snapshot
  --no-audio           Skip replacing standalone pulseaudio with pipewire-pulse
  --no-tools           Skip installing AI/ops CLI packages (uv, yq, duckdb, tmux, etc.)
  --no-sysctl          Skip 251GiB RAM dirty-bytes, inotify, and TCP BBR tuning
  --no-hygiene         Skip paccache.timer, journald cap, and Btrfs scrub timers
  --no-containers      Skip docker/libvirt/kvm groups, OVMF/swtpm, & socket activation
  --no-aios-cli        Skip /usr/local/bin/osq, aios-refresh, and daily DB refresh timer

Opt-in modules (disabled by default unless explicitly requested or --all):
  --lockdown-ufw       Set UFW default incoming to DENY (keeps KDE Connect + LAN/KVM RDP)
  --enable-iommu       Add intel_iommu=on iommu=pt to /etc/default/limine + limine-update
  --enable-scx         Enable CachyOS scx_loader.service (sched-ext scheduler)
  --enable-tailscale   Enable tailscaled.service (and allow tailscale0 in UFW if active)

  -h, --help           Show this help
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run)           DRY_RUN=1 ;;
        --apply)             DRY_RUN=0 ;;
        --all)
            DRY_RUN=0
            DO_LOCKDOWN_UFW=1
            DO_ENABLE_IOMMU=1
            DO_ENABLE_SCX=1
            DO_ENABLE_TAILSCALE=1
            ;;
        -y|--yes)            YES_MODE=1 ;;
        --no-snapshot)       DO_SNAPSHOT=0 ;;
        --no-audio)          DO_AUDIO=0 ;;
        --no-tools)          DO_TOOLS=0 ;;
        --no-sysctl)         DO_SYSCTL=0 ;;
        --no-hygiene)        DO_HYGIENE=0 ;;
        --no-containers)     DO_CONTAINERS=0 ;;
        --no-aios-cli)       DO_AIOS_CLI=0 ;;
        --lockdown-ufw)      DO_LOCKDOWN_UFW=1 ;;
        --enable-iommu)      DO_ENABLE_IOMMU=1 ;;
        --enable-scx)        DO_ENABLE_SCX=1 ;;
        --enable-tailscale)  DO_ENABLE_TAILSCALE=1 ;;
        -h|--help)           usage; exit 0 ;;
        *)                   echo "Unknown option: $1" >&2; usage; exit 2 ;;
    esac
    shift
done

if [[ $DRY_RUN -eq 0 && $EUID -ne 0 ]]; then
    echo "ERROR: --apply / --all requires root privileges. Run with sudo." >&2
    exit 1
fi

log()  { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
info() { printf '    %s\n' "$*"; }
warn() { printf '\033[1;33m[!] %s\033[0m\n' "$*"; }

run_cmd() {
    if [[ $DRY_RUN -eq 1 ]]; then
        printf '    [DRY-RUN] %s\n' "$*"
    else
        printf '    [RUN] %s\n' "$*"
        "$@"
    fi
}

write_file_root() {
    local dest="$1"
    local mode="$2"
    local content="$3"
    if [[ $DRY_RUN -eq 1 ]]; then
        info "[DRY-RUN] Write ${dest} (mode ${mode}):"
        while IFS= read -r line; do
            printf '      | %s\n' "$line"
        done <<< "$content"
    else
        mkdir -p "$(dirname "$dest")"
        printf '%s\n' "$content" > "$dest"
        chmod "$mode" "$dest"
        info "Wrote ${dest} (mode ${mode})"
    fi
}

run_as_user_systemd() {
    local uid
    uid="$(id -u "$TARGET_USER")"
    if [[ $DRY_RUN -eq 1 ]]; then
        printf '    [DRY-RUN] (as %s) systemctl --user %s\n' "$TARGET_USER" "$*"
    else
        sudo -u "$TARGET_USER" \
            XDG_RUNTIME_DIR="/run/user/${uid}" \
            DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${uid}/bus" \
            systemctl --user "$@" || warn "User systemd command returned non-zero: systemctl --user $*"
    fi
}

echo "======================================================================"
if [[ $DRY_RUN -eq 1 ]]; then
    echo " AI_OS Optimization Plan (DRY-RUN — no changes will be made)"
else
    echo " AI_OS Optimization Execution (APPLYING CHANGES)"
fi
echo "======================================================================"

# ------------------------------------------------------------------------------
# 1. Pre-flight Snapper Snapshot
# ------------------------------------------------------------------------------
if [[ $DO_SNAPSHOT -eq 1 ]]; then
    log "1. Pre-flight Snapper Snapshot"
    if command -v snapper >/dev/null 2>&1; then
        run_cmd snapper -c root create -t single --cleanup-algorithm number -d "Pre AI_OS optimization"
    else
        warn "snapper not found; skipping pre-flight snapshot."
    fi
fi

# ------------------------------------------------------------------------------
# 2. Audio Stack Unification (pulseaudio -> pipewire-pulse)
# ------------------------------------------------------------------------------
if [[ $DO_AUDIO -eq 1 ]]; then
    log "2. Audio Stack Unification (replace standalone pulseaudio with pipewire-pulse)"
    if pacman -Q pipewire-pulse >/dev/null 2>&1; then
        info "pipewire-pulse is already installed."
    else
        if [[ $YES_MODE -eq 1 ]]; then
            # --ask 4 auto-confirms package conflict removal (pulseaudio -> pipewire-pulse)
            run_cmd pacman -S --needed --noconfirm --ask 4 pipewire-pulse pipewire-jack
        else
            run_cmd pacman -S --needed pipewire-pulse pipewire-jack
        fi
    fi
    run_as_user_systemd disable --now pulseaudio.socket pulseaudio.service
    run_as_user_systemd enable --now pipewire.socket pipewire-pulse.socket wireplumber.service
fi

# ------------------------------------------------------------------------------
# 3. AI-Agent & System Ops CLI Toolbelt
# ------------------------------------------------------------------------------
if [[ $DO_TOOLS -eq 1 ]]; then
    log "3. Install AI-Agent & Ops CLI Toolbelt"
    PKGS=(
        uv python-pip              # Fast isolated Python environments & pip
        yq duckdb                  # Structured YAML/TOML/JSON + analytical SQL
        tmux                       # Persistent collaborative terminal sessions
        lsof strace sysstat iotop-c # Live process, syscall, CPU/IO diagnostics
        nvme-cli compsize          # NVMe telemetry & Btrfs compression stats
        git-delta github-cli       # Readable diffs & GitHub workflows
        neovim restic distrobox    # Terminal editor, encrypted backups, dev containers
    )
    if [[ $YES_MODE -eq 1 ]]; then
        run_cmd pacman -S --needed --noconfirm "${PKGS[@]}"
    else
        run_cmd pacman -S --needed "${PKGS[@]}"
    fi
fi

# ------------------------------------------------------------------------------
# 4. Kernel Sysctl & TCP BBR Tuning (251 GiB RAM + 64T + Btrfs + IDEs/Agents)
# ------------------------------------------------------------------------------
if [[ $DO_SYSCTL -eq 1 ]]; then
    log "4. Kernel Sysctl & TCP BBR Tuning"
    write_file_root "/etc/modules-load.d/99-ai-os-bbr.conf" "0644" \
"# Load TCP BBR congestion control at boot (AI_OS)
tcp_bbr"

    write_file_root "/etc/sysctl.d/99-ai-os.conf" "0644" \
"# AI_OS Workstation Tuning (Dell Precision 7910 | 251 GiB RAM | 64T | Btrfs)

# Cap dirty writeback cache in bytes instead of % of 251 GiB RAM (avoids 7.5-25 GiB flush stalls)
vm.dirty_background_bytes = 268435456
vm.dirty_bytes = 1073741824

# Raise inotify limits for Antigravity IDE, Cursor, Docker, and parallel dev/AI watchers
fs.inotify.max_user_watches = 1048576
fs.inotify.max_user_instances = 4096
fs.inotify.max_queued_events = 65536

# BBR congestion control + Fair Queuing for high-throughput, low-latency networking
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr"

    run_cmd modprobe tcp_bbr
    run_cmd sysctl --system
fi

# ------------------------------------------------------------------------------
# 5. System Hygiene (paccache, journald cap, Btrfs monthly scrubs, failed unit)
# ------------------------------------------------------------------------------
if [[ $DO_HYGIENE -eq 1 ]]; then
    log "5. System Hygiene (paccache, journald cap, Btrfs scrubs)"
    write_file_root "/etc/systemd/journald.conf.d/99-ai-os.conf" "0644" \
"[Journal]
SystemMaxUse=1G
SystemKeepFree=4G"

    run_cmd systemctl restart systemd-journald
    run_cmd systemctl enable --now paccache.timer
    run_cmd systemctl enable --now btrfs-scrub@-.timer
    run_cmd systemctl enable --now btrfs-scrub@mnt-sas3008.timer

    # Ensure plocate (updatedb) never crawls remote fuse.rclone mounts like ~/GoogleDrive
    if [[ -f /etc/updatedb.conf ]]; then
        if grep -q 'fuse\.rclone' /etc/updatedb.conf; then
            info "/etc/updatedb.conf already prunes fuse.rclone."
        else
            if [[ $DRY_RUN -eq 1 ]]; then
                info "[DRY-RUN] Add 'fuse.rclone' to PRUNEFS in /etc/updatedb.conf"
            else
                cp -a /etc/updatedb.conf "/etc/updatedb.conf.bak.$(date +%Y%m%d%H%M%S)"
                sed -i 's/^PRUNEFS = "/PRUNEFS = "fuse.rclone /' /etc/updatedb.conf
                info "Added fuse.rclone to PRUNEFS in /etc/updatedb.conf"
            fi
        fi
    fi

    # Clear any stale failed user units
    run_as_user_systemd reset-failed
fi

# ------------------------------------------------------------------------------
# 6. On-Demand Containers & KVM/QEMU Virtualization
# ------------------------------------------------------------------------------
if [[ $DO_CONTAINERS -eq 1 ]]; then
    log "6. On-Demand Containers (Docker) & KVM/Libvirt Virtualization"
    VM_PKGS=(edk2-ovmf swtpm)
    if [[ $YES_MODE -eq 1 ]]; then
        run_cmd pacman -S --needed --noconfirm "${VM_PKGS[@]}"
    else
        run_cmd pacman -S --needed "${VM_PKGS[@]}"
    fi

    for grp in docker libvirt kvm; do
        if getent group "$grp" >/dev/null 2>&1; then
            if id -nG "$TARGET_USER" | tr ' ' '\n' | grep -qx "$grp"; then
                info "${TARGET_USER} is already in group '${grp}'."
            else
                run_cmd usermod -aG "$grp" "$TARGET_USER"
            fi
        fi
    done

    # Socket activation: zero idle overhead, instant startup on first docker/virsh call
    run_cmd systemctl enable --now docker.socket
    run_cmd systemctl enable --now virtqemud.socket
fi

# ------------------------------------------------------------------------------
# 7. Global AI_OS Knowledge CLI (/usr/local/bin/osq & aios-refresh + Daily Timer)
# ------------------------------------------------------------------------------
if [[ $DO_AIOS_CLI -eq 1 ]]; then
    log "7. Global AI_OS Knowledge CLI & Daily Refresh Timer"
    run_cmd ln -sfn "${AI_OS_DIR}/osq.py" /usr/local/bin/osq

    write_file_root "/usr/local/bin/aios-refresh" "0755" \
"#!/usr/bin/env bash
set -euo pipefail
if [[ \$EUID -eq 0 ]]; then
    sudo -u ${TARGET_USER} python3 ${AI_OS_DIR}/collect_os_knowledge.py
    python3 ${AI_OS_DIR}/collect_root_supplement.py
else
    python3 ${AI_OS_DIR}/collect_os_knowledge.py
fi"

    write_file_root "/etc/systemd/system/aios-knowledge-refresh.service" "0644" \
"[Unit]
Description=Refresh AI_OS SQLite System Knowledge Database
After=local-fs.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/aios-refresh
Nice=15
IOSchedulingClass=idle"

    write_file_root "/etc/systemd/system/aios-knowledge-refresh.timer" "0644" \
"[Unit]
Description=Daily refresh of AI_OS System Knowledge Database

[Timer]
OnCalendar=daily
RandomizedDelaySec=15m
Persistent=true

[Install]
WantedBy=timers.target"

    run_cmd systemctl daemon-reload
    run_cmd systemctl enable --now aios-knowledge-refresh.timer
fi

# ------------------------------------------------------------------------------
# 8. [OPT-IN] UFW Firewall Lockdown (default incoming: allow -> deny)
# ------------------------------------------------------------------------------
if [[ $DO_LOCKDOWN_UFW -eq 1 ]]; then
    log "8. [OPT-IN] UFW Firewall Lockdown"
    run_cmd ufw default deny incoming
    run_cmd ufw default allow outgoing
    # Preserve KDE Connect + allow RDP (krdpserver) strictly from LAN & NanoKVM subnets
    run_cmd ufw allow from "$LAN_SUBNET" to any port 3389 proto tcp comment "KDE RDP (LAN)"
    run_cmd ufw allow from "$KVM_SUBNET" to any port 3389 proto tcp comment "KDE RDP (NanoKVM)"
    run_cmd ufw reload
fi

# ------------------------------------------------------------------------------
# 9. [OPT-IN] Intel VT-d / IOMMU for PCIe Passthrough (Limine)
# ------------------------------------------------------------------------------
if [[ $DO_ENABLE_IOMMU -eq 1 ]]; then
    log "9. [OPT-IN] Enable Intel VT-d / IOMMU in /etc/default/limine"
    LIMINE_DEF="/etc/default/limine"
    if [[ -f "$LIMINE_DEF" ]]; then
        if grep -q "intel_iommu=on" "$LIMINE_DEF"; then
            info "intel_iommu=on is already configured in ${LIMINE_DEF}."
        else
            if [[ $DRY_RUN -eq 1 ]]; then
                info "[DRY-RUN] Append 'intel_iommu=on iommu=pt' to KERNEL_CMDLINE[default] in ${LIMINE_DEF}"
                info "[DRY-RUN] Run limine-update"
            else
                cp -a "$LIMINE_DEF" "${LIMINE_DEF}.bak.$(date +%Y%m%d%H%M%S)"
                printf '\n# Added by AI_OS for VT-d / PCIe passthrough\nKERNEL_CMDLINE[default]+="intel_iommu=on iommu=pt"\n' >> "$LIMINE_DEF"
                limine-update
                info "Updated ${LIMINE_DEF} and regenerated Limine entries (reboot to activate)."
            fi
        fi
    else
        warn "${LIMINE_DEF} not found; skipping IOMMU configuration."
    fi
fi

# ------------------------------------------------------------------------------
# 10. [OPT-IN] CachyOS sched-ext Loader (scx_loader.service + scx_bpfland)
# ------------------------------------------------------------------------------
if [[ $DO_ENABLE_SCX -eq 1 ]]; then
    log "10. [OPT-IN] Enable CachyOS sched-ext Loader (scx_bpfland)"
    write_file_root "/etc/scx_loader/config.toml" "0644" \
"# AI_OS sched-ext default (NUMA-aware, interactive + heavy 64T batch workloads)
default_sched = \"scx_bpfland\"
default_mode = \"Auto\""
    run_cmd systemctl enable --now scx_loader.service
    run_cmd systemctl restart scx_loader.service
fi

# ------------------------------------------------------------------------------
# 11. [OPT-IN] Tailscale Mesh VPN Daemon
# ------------------------------------------------------------------------------
if [[ $DO_ENABLE_TAILSCALE -eq 1 ]]; then
    log "11. [OPT-IN] Enable Tailscale Daemon"
    run_cmd systemctl enable --now tailscaled.service
    if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
        run_cmd ufw allow in on tailscale0 comment "Tailscale mesh"
    fi
fi

# ------------------------------------------------------------------------------
# 12. Refresh AI_OS Knowledge DB After Changes
# ------------------------------------------------------------------------------
if [[ $DRY_RUN -eq 0 ]]; then
    log "12. Refreshing AI_OS Knowledge Database"
    if [[ -x /usr/local/bin/aios-refresh ]]; then
        /usr/local/bin/aios-refresh
    else
        sudo -u "$TARGET_USER" python3 "${AI_OS_DIR}/collect_os_knowledge.py"
        python3 "${AI_OS_DIR}/collect_root_supplement.py"
    fi
fi

echo ""
echo "======================================================================"
if [[ $DRY_RUN -eq 1 ]]; then
    echo " Dry-run complete. Review the plan above, then run with --apply or --all."
else
    echo " Optimization complete! Log out & back in (or reboot if IOMMU/audio changed)"
    echo " for new docker/libvirt/kvm group memberships and kernel cmdline to activate."
fi
echo "======================================================================"
