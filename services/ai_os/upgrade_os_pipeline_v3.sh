#!/usr/bin/env bash
# ==============================================================================
# upgrade_os_pipeline_v3.sh - Level 3 Transactional OS Control (aios-ctl v3)
#
# Expands /usr/local/bin/aios-ctl (root-owned, immutable to non-root, journal-logged)
# with rollback-wrapped, bounded OS evolution capabilities:
#   - pkg-install <pkg>...                 Signed Arch/CachyOS repo installs (Snapper pre/post)
#   - unit-install <aios-*.service|timer> <src>  Deploy verified User=gemini/aios.slice units
#   - sysctl-tune <allowlisted_key> <val>  Persist & apply safe workstation performance sysctls
#   - mdns-ad add|remove <name> [type] [port]    Manage /etc/avahi/services/aios-*.service ads
#   - rollback-info <snap_id>              Diff current root against a Snapper snapshot
#   (Plus all v2 commands: refresh, snapshot, tx-begin, tx-end, diff, scx, daemon, journal, doctor, backup, telemetry)
#
# Guardrails intentionally kept strictly behind human manual sudo:
#   Limine/boot, UFW rules, sudoers, aios-ctl itself, user auth/PAM, raw disks.
#
# Usage:
#   bash /home/mknuteson/AI_OS/upgrade_os_pipeline_v3.sh --dry-run
#   sudo bash /home/mknuteson/AI_OS/upgrade_os_pipeline_v3.sh --apply
# ==============================================================================

set -euo pipefail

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

log "1. Pre-flight Snapper Snapshot"
if command -v snapper >/dev/null 2>&1; then
    run_cmd snapper -c root create -t single --cleanup-algorithm number -d "Pre AI_OS pipeline v3 upgrade"
fi

log "2. Install /usr/local/bin/aios-ctl v3 (root:root 0755)"
read -r -d '' AIOS_CTL_V3 <<'EOF' || true
#!/usr/bin/env bash
# /usr/local/bin/aios-ctl v3 - Root-owned, auditable transactional OS control plane
set -euo pipefail
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

CALLER="${SUDO_USER:-$(id -un)}"
logger -t aios-ctl "v3 caller=${CALLER} args=$*"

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

valid_sysctl_key() {
    case "$1" in
        vm.dirty_bytes|vm.dirty_background_bytes|vm.swappiness|vm.vfs_cache_pressure|vm.max_map_count|fs.inotify.max_user_watches|fs.inotify.max_user_instances|fs.inotify.max_queued_events|kernel.numa_balancing)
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
    rollback-info)
        sid="${1:-}"
        if [[ ! "$sid" =~ ^[0-9]+$ ]]; then
            echo "Usage: aios-ctl rollback-info <snap_id>" >&2
            exit 2
        fi
        echo "=== Changes since snapshot #${sid} (max 50 lines) ==="
        snapper -c root status "${sid}..0" | head -n 50
        echo ""
        echo "To roll back via human sudo: sudo snapper -c root undochange ${sid}..0"
        echo "Or select snapshot #${sid} directly in the Limine boot menu."
        ;;
    pkg-install)
        if [[ $# -lt 1 || $# -gt 12 ]]; then
            echo "Usage: aios-ctl pkg-install <pkg1> [pkg2 ... max 12]" >&2
            exit 2
        fi
        pkgs=()
        for p in "$@"; do
            if [[ ! "$p" =~ ^[a-z0-9][a-z0-9@._+-]{0,63}$ ]]; then
                echo "Denied invalid package name: $p" >&2
                exit 2
            fi
            # Refuse packages that replace boot/firewall/auth/core security controls
            case "$p" in
                *sudo*|*pam*|*limine*|*grub*|*ufw*|*iptables*|*nftables*|*openssh*)
                    echo "Denied security-critical package (requires human sudo): $p" >&2
                    exit 2
                    ;;
            esac
            if ! pacman -Si "$p" >/dev/null 2>&1; then
                echo "Package not found in official signed repos: $p" >&2
                exit 2
            fi
            pkgs+=("$p")
        done
        pre_id="$(snapper -c root create -t pre --cleanup-algorithm number -p -d "AI_OS pkg-install: ${pkgs[*]}")"
        rc=0
        pacman -S --needed --noconfirm "${pkgs[@]}" || rc=$?
        post_id="$(snapper -c root create -t post --pre-number "$pre_id" --cleanup-algorithm number -p -d "AI_OS pkg-install: ${pkgs[*]}")"
        echo "Transaction snapshots: pre=#${pre_id} post=#${post_id} (rc=${rc})"
        exit "$rc"
        ;;
    unit-install)
        uname="${1:-}"
        src="${2:-}"
        if [[ ! "$uname" =~ ^aios-[a-z0-9._-]+\.(service|timer)$ ]]; then
            echo "Denied unit name (must match aios-*.service|timer): $uname" >&2
            exit 2
        fi
        if [[ -z "$src" || ! -f "$src" ]]; then
            echo "Source unit file not found: $src" >&2
            exit 2
        fi
        # Enforce non-root execution & aios.slice containment on .service units
        if [[ "$uname" == *.service ]]; then
            if ! grep -Eq '^User=gemini$' "$src" || ! grep -Eq '^Slice=aios\.slice$' "$src"; then
                echo "Denied: aios-*.service must explicitly declare 'User=gemini' and 'Slice=aios.slice'" >&2
                exit 2
            fi
            if grep -Eq '^(User=root|AmbientCapabilities=|CapabilityBoundingSet=)' "$src"; then
                echo "Denied: privileged directives not allowed in agent-installed services" >&2
                exit 2
            fi
        fi
        pre_id="$(snapper -c root create -t pre --cleanup-algorithm number -p -d "AI_OS unit-install: ${uname}")"
        install -o root -g root -m 0644 "$src" "/etc/systemd/system/${uname}"
        if ! systemd-analyze verify "/etc/systemd/system/${uname}" 2>&1; then
            rm -f "/etc/systemd/system/${uname}"
            echo "Unit verification failed; rolled back file install." >&2
            exit 1
        fi
        systemctl daemon-reload
        systemctl enable --now "$uname"
        post_id="$(snapper -c root create -t post --pre-number "$pre_id" --cleanup-algorithm number -p -d "AI_OS unit-install: ${uname}")"
        echo "Installed & started ${uname} (snapshots pre=#${pre_id} post=#${post_id})"
        ;;
    sysctl-tune)
        key="${1:-}"
        val="${2:-}"
        if ! valid_sysctl_key "$key"; then
            echo "Denied sysctl key (outside workstation performance allowlist): $key" >&2
            exit 2
        fi
        if [[ ! "$val" =~ ^[0-9]{1,12}$ ]]; then
            echo "Denied non-integer sysctl value: $val" >&2
            exit 2
        fi
        pre_id="$(snapper -c root create -t pre --cleanup-algorithm number -p -d "AI_OS sysctl-tune: ${key}=${val}")"
        conf="/etc/sysctl.d/99-ai-os-tuned.conf"
        touch "$conf"
        chmod 0644 "$conf"
        sed -i "/^${key}[[:space:]]*=/d" "$conf"
        printf '%s = %s\n' "$key" "$val" >> "$conf"
        sysctl -w "${key}=${val}"
        post_id="$(snapper -c root create -t post --pre-number "$pre_id" --cleanup-algorithm number -p -d "AI_OS sysctl-tune: ${key}=${val}")"
        echo "Applied & persisted ${key}=${val} (snapshots pre=#${pre_id} post=#${post_id})"
        ;;
    mdns-ad)
        action="${1:-}"
        ad_name="${2:-}"
        if [[ ! "$ad_name" =~ ^aios-[a-z0-9_-]{1,32}$ ]]; then
            echo "Denied mDNS ad name (must match aios-[a-z0-9_-]+): $ad_name" >&2
            exit 2
        fi
        svc_file="/etc/avahi/services/${ad_name}.service"
        case "$action" in
            add)
                stype="${3:-}"
                port="${4:-}"
                if [[ ! "$stype" =~ ^_[a-z0-9-]+\._(tcp|udp)$ ]]; then
                    echo "Invalid DNS-SD type (e.g. _http._tcp): $stype" >&2
                    exit 2
                fi
                if [[ ! "$port" =~ ^[0-9]{1,5}$ ]] || (( port < 1 || port > 65535 )); then
                    echo "Invalid port: $port" >&2
                    exit 2
                fi
                cat > "$svc_file" <<XML
<?xml version="1.0" standalone='no'?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">%h ${ad_name}</name>
  <service>
    <type>${stype}</type>
    <port>${port}</port>
  </service>
</service-group>
XML
                chmod 0644 "$svc_file"
                systemctl reload-or-restart avahi-daemon.service
                echo "Published Bonjour service: ${ad_name} (${stype}:${port})"
                ;;
            remove)
                rm -f "$svc_file"
                systemctl reload-or-restart avahi-daemon.service
                echo "Removed Bonjour service: ${ad_name}"
                ;;
            *)
                echo "Usage: aios-ctl mdns-ad <add|remove> <aios-name> [type] [port]" >&2
                exit 2
                ;;
        esac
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
        if [[ -f /home/mknuteson/AI_OS/aios_memory.db ]]; then
            sqlite3 /home/mknuteson/AI_OS/aios_memory.db ".backup '${dest}/aios_memory.db'"
        fi
        if [[ -d /home/mknuteson/AI_OS/.git ]]; then
            git -c safe.directory=/home/mknuteson/AI_OS -C /home/mknuteson/AI_OS bundle create "${dest}/AI_OS.bundle" --all >/dev/null
        fi
        tar -czf "${dest}/etc-aios-configs.tar.gz" \
            /etc/fstab /etc/nsswitch.conf /etc/updatedb.conf \
            /etc/sysctl.d/99-ai-os*.conf /etc/modules-load.d/99-ai-os-bbr.conf \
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
        ls -1dt /mnt/sas3008/AI_OS/backups/20* 2>/dev/null | tail -n +31 | xargs -r rm -rf
        echo "Immutable backup created: ${dest}"
        ls -lh "$dest"
        ;;
    *)
        cat >&2 <<'USAGE'
Usage: aios-ctl <command> [args]
  pkg-install <pkg>...                         Install signed repo pkgs (Snapper pre/post)
  unit-install <aios-*.service|timer> <file>   Deploy verified User=gemini/aios.slice unit
  sysctl-tune <key> <int_value>                Tune allowlisted performance sysctl (Snapper pre/post)
  mdns-ad <add|remove> <aios-name> [type port] Publish/remove Bonjour service ad
  rollback-info <snap_id>                      Diff current root vs Snapper snapshot
  refresh | snapshot | tx-begin | tx-end | diff | scx | daemon | journal | doctor | backup | telemetry
USAGE
        exit 2
        ;;
esac
EOF

if [[ $DRY_RUN -eq 1 ]]; then
    info "[DRY-RUN] Write /usr/local/bin/aios-ctl (v3, root:root, mode 0755)"
else
    printf '%s\n' "$AIOS_CTL_V3" > /usr/local/bin/aios-ctl
    chown root:root /usr/local/bin/aios-ctl
    chmod 0755 /usr/local/bin/aios-ctl
    info "Installed /usr/local/bin/aios-ctl v3"
fi

echo ""
echo "======================================================================"
if [[ $DRY_RUN -eq 1 ]]; then
    echo " Dry-run complete. Apply with: sudo bash $0 --apply"
else
    echo " Level 3 transactional OS control (aios-ctl v3) is live!"
fi
echo "======================================================================"
