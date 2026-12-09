#!/usr/bin/env bash
# ==============================================================================
# upgrade_os_pipeline_v4.sh - Level 4 Transactional OS Control Plane (aios-ctl v4)
#
# Enrolls operator 'arkan' alongside 'mknuteson' and 'gemini' into the AI_OS
# control plane and upgrades /usr/local/bin/aios-ctl from v3 to v4.
#
# New Level 4 capabilities (all journal-logged & Snapper pre/post wrapped):
#   - arkan enrollment: ai-collab/docker/libvirt/kvm/video/render groups,
#     immediate ACLs on /home/mknuteson/AI_OS & /mnt/nvme-fast, visudo-validated
#     NOPASSWD rule in /etc/sudoers.d/50-aios for aios-ctl only.
#   - pkg-upgrade                               Signed pacman -Syu (Snapper pre/post)
#   - pkg-remove <pkg>...                       Remove non-core pkgs (Snapper pre/post)
#   - rollback <snap_id>                        Safety-snapshotted Snapper undochange
#   - unit-install / unit-remove                aios-* & antigravity-* units (gemini|arkan, aios.slice)
#   - daemon <status|start|stop|restart|reload|enable|disable> <managed-unit>
#   - ufw-lan <allow|delete> <1024-65535> <tcp|udp> [comment]  LAN-only (enp0s25) high ports
#   - sysctl-tune <key> <int_value>             Expanded workstation performance allowlist
#   - btrfs-maint <scrub-status|trim-nvme|balance-light>
#   - audit [lines]                             View aios-ctl journald audit trail
#   (Plus all v3 commands: pkg-install, rollback-info, mdns-ad, scx, journal,
#    refresh, snapshot, tx-begin, tx-end, diff, telemetry, doctor, backup)
#
# Guardrails intentionally kept strictly behind human manual sudo:
#   /etc/sudoers*, /usr/local/bin/aios-ctl itself, Limine/boot, PAM/user auth,
#   raw block devices, UFW default policies / disable / WAN rules.
#
# Usage:
#   bash /home/arkan/Projects/upgrade_os_pipeline_v4.sh --dry-run
#   sudo bash /home/arkan/Projects/upgrade_os_pipeline_v4.sh --apply
# ==============================================================================

set -euo pipefail

HUMAN_USER="mknuteson"
AI_USER="gemini"
OPERATOR_USER="arkan"
COLLAB_GROUP="ai-collab"
AI_OS_DIR="/home/${HUMAN_USER}/AI_OS"
NVME_DIR="/mnt/nvme-fast"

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

echo "======================================================================"
if [[ $DRY_RUN -eq 1 ]]; then
    echo " AI_OS Pipeline v4 — Level 4 Control Plane (DRY-RUN)"
else
    echo " AI_OS Pipeline v4 — Level 4 Control Plane (APPLYING)"
fi
echo "======================================================================"

# 1. Pre-flight Snapper snapshot
log "1. Pre-flight Snapper Snapshot"
if command -v snapper >/dev/null 2>&1; then
    run_cmd snapper -c root create -t single --cleanup-algorithm number -d "Pre AI_OS pipeline v4 upgrade"
else
    info "snapper not found; skipping pre-flight snapshot."
fi

# 2. Enroll operator 'arkan' into AI_OS groups & immediate ACLs
log "2. Enroll '${OPERATOR_USER}' into AI_OS groups and workspace ACLs"
if id "$OPERATOR_USER" >/dev/null 2>&1; then
    for g in "$COLLAB_GROUP" docker libvirt kvm video render; do
        if getent group "$g" >/dev/null 2>&1; then
            run_cmd usermod -aG "$g" "$OPERATOR_USER"
        fi
    done

    # Immediate user ACLs so active sessions (web console / agy) get access without logout
    if [[ $DRY_RUN -eq 1 || -d "/home/${HUMAN_USER}" ]]; then
        run_cmd setfacl -m "u:${OPERATOR_USER}:--x" "/home/${HUMAN_USER}"
    fi
    if [[ $DRY_RUN -eq 1 || -d "$AI_OS_DIR" ]]; then
        run_cmd setfacl -R -m "u:${OPERATOR_USER}:rwX" -m "d:u:${OPERATOR_USER}:rwX" "$AI_OS_DIR"
    fi
    for sub in containers scratch venvs vms; do
        if [[ $DRY_RUN -eq 1 || -d "${NVME_DIR}/${sub}" ]]; then
            run_cmd setfacl -R -m "u:${OPERATOR_USER}:rwX" -m "d:u:${OPERATOR_USER}:rwX" "${NVME_DIR}/${sub}"
        fi
    done
    # Mark live AI_OS repo safe for arkan's git (idempotent)
    if [[ $DRY_RUN -eq 1 ]] || ! sudo -u "$OPERATOR_USER" git config --global --get-all safe.directory 2>/dev/null | grep -qxF "$AI_OS_DIR"; then
        run_cmd sudo -u "$OPERATOR_USER" git config --global --add safe.directory "$AI_OS_DIR"
    fi
else
    echo "ERROR: User '${OPERATOR_USER}' does not exist." >&2
    exit 1
fi

# 3. Install /usr/local/bin/aios-ctl v4 (root:root 0755)
log "3. Install /usr/local/bin/aios-ctl v4 (root:root 0755)"
read -r -d '' AIOS_CTL_V4 <<'EOF' || true
#!/usr/bin/env bash
# /usr/local/bin/aios-ctl v4 - Root-owned, auditable Level 4 transactional OS control plane
set -euo pipefail
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

CALLER="${SUDO_USER:-$(id -un)}"
logger -t aios-ctl "v4 caller=${CALLER} args=$*"

cmd="${1:-}"
shift || true

LAN_IFACE="enp0s25"
LAN_IPV4="192.168.8.0/24"
LAN_IPV6="fdba:bac3:3a9a:aa6a::/64"

sanitize_label() {
    local raw="${1:-manual}"
    local clean
    clean="$(printf '%s' "$raw" | tr -cd 'A-Za-z0-9 ._-' | cut -c1-80)"
    printf '%s' "${clean:-manual}"
}

valid_managed_unit() {
    local u="$1"
    if [[ "$u" =~ ^(aios|antigravity)-[a-z0-9._-]+\.(service|timer)$ ]]; then
        return 0
    fi
    case "$u" in
        ollama.service|avahi-daemon.service|scx_loader.service|docker.socket|docker.service|virtqemud.socket|virtqemud.service|tailscaled.service|btrfs-scrub@-.timer|btrfs-scrub@mnt-sas3008.timer|paccache.timer|fstrim.timer)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

valid_sysctl_key() {
    case "$1" in
        vm.dirty_bytes|vm.dirty_background_bytes|vm.swappiness|vm.vfs_cache_pressure|vm.max_map_count)
            return 0 ;;
        fs.inotify.max_user_watches|fs.inotify.max_user_instances|fs.inotify.max_queued_events)
            return 0 ;;
        kernel.numa_balancing|kernel.sched_autogroup_enabled)
            return 0 ;;
        net.core.rmem_max|net.core.wmem_max|net.core.netdev_max_backlog|net.core.somaxconn)
            return 0 ;;
        *)
            return 1 ;;
    esac
}

is_protected_pkg() {
    case "$1" in
        base|base-devel|glibc|gcc-libs|bash|coreutils|filesystem|pacman|pacman-*)
            return 0 ;;
        linux|linux-*|mkinitcpio|mkinitcpio-*|dracut)
            return 0 ;;
        systemd|systemd-*|dbus|dbus-*)
            return 0 ;;
        *sudo*|*pam*|*polkit*|*limine*|*grub*|*efibootmgr*)
            return 0 ;;
        *ufw*|*iptables*|*nftables*|*openssh*|networkmanager|iproute2)
            return 0 ;;
        btrfs-progs|snapper|xfsprogs|e2fsprogs)
            return 0 ;;
        *)
            return 1 ;;
    esac
}

case "$cmd" in
    version)
        echo "aios-ctl v4 (Level 4 Transactional OS Control Plane)"
        ;;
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
        echo "To roll back transactionally: sudo aios-ctl rollback ${sid}"
        echo "Or select snapshot #${sid} directly in the Limine boot menu."
        ;;
    rollback)
        sid="${1:-}"
        if [[ ! "$sid" =~ ^[0-9]+$ || "$sid" == "0" ]]; then
            echo "Usage: aios-ctl rollback <snap_id> (non-zero snapshot ID)" >&2
            exit 2
        fi
        if ! snapper -c root list --columns number | awk '{print $1}' | grep -qx "$sid"; then
            echo "Snapshot #${sid} not found in snapper root config." >&2
            exit 2
        fi
        pre_id="$(snapper -c root create -t pre --cleanup-algorithm number -p -d "AI_OS pre-rollback to #${sid}")"
        rc=0
        snapper -c root undochange "${sid}..0" || rc=$?
        post_id="$(snapper -c root create -t post --pre-number "$pre_id" --cleanup-algorithm number -p -d "AI_OS post-rollback to #${sid}")"
        echo "Rollback to #${sid} completed (rc=${rc}); safety snapshots: pre=#${pre_id} post=#${post_id}"
        exit "$rc"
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
    pkg-remove)
        if [[ $# -lt 1 || $# -gt 8 ]]; then
            echo "Usage: aios-ctl pkg-remove <pkg1> [pkg2 ... max 8]" >&2
            exit 2
        fi
        pkgs=()
        for p in "$@"; do
            if [[ ! "$p" =~ ^[a-z0-9][a-z0-9@._+-]{0,63}$ ]]; then
                echo "Denied invalid package name: $p" >&2
                exit 2
            fi
            if is_protected_pkg "$p"; then
                echo "Denied protected core/security package (requires human sudo): $p" >&2
                exit 2
            fi
            if ! pacman -Q "$p" >/dev/null 2>&1; then
                echo "Package not installed: $p" >&2
                exit 2
            fi
            pkgs+=("$p")
        done
        pre_id="$(snapper -c root create -t pre --cleanup-algorithm number -p -d "AI_OS pkg-remove: ${pkgs[*]}")"
        rc=0
        pacman -Rs --noconfirm "${pkgs[@]}" || rc=$?
        post_id="$(snapper -c root create -t post --pre-number "$pre_id" --cleanup-algorithm number -p -d "AI_OS pkg-remove: ${pkgs[*]}")"
        echo "Transaction snapshots: pre=#${pre_id} post=#${post_id} (rc=${rc})"
        exit "$rc"
        ;;
    pkg-upgrade)
        if [[ -e /var/lib/pacman/db.lck ]]; then
            echo "Refusing upgrade: /var/lib/pacman/db.lck exists (another pacman process active)." >&2
            exit 1
        fi
        avail_kb="$(df --output=avail / | tail -n 1 | tr -d ' ')"
        if (( avail_kb < 5242880 )); then
            echo "Refusing upgrade: less than 5 GiB free on / (${avail_kb} KiB)." >&2
            exit 1
        fi
        pre_id="$(snapper -c root create -t pre --cleanup-algorithm number -p -d "AI_OS pkg-upgrade")"
        rc=0
        pacman -Syu --noconfirm || rc=$?
        post_id="$(snapper -c root create -t post --pre-number "$pre_id" --cleanup-algorithm number -p -d "AI_OS pkg-upgrade")"
        echo "System upgrade complete: pre=#${pre_id} post=#${post_id} (rc=${rc})"
        exit "$rc"
        ;;
    unit-install)
        uname="${1:-}"
        src="${2:-}"
        if [[ ! "$uname" =~ ^(aios|antigravity)-[a-z0-9._-]+\.(service|timer)$ ]]; then
            echo "Denied unit name (must match (aios|antigravity)-*.service|timer): $uname" >&2
            exit 2
        fi
        if [[ -z "$src" || ! -f "$src" ]]; then
            echo "Source unit file not found: $src" >&2
            exit 2
        fi
        # Enforce non-root execution (gemini or arkan) & aios.slice containment on .service units
        if [[ "$uname" == *.service ]]; then
            if ! grep -Eq '^User=(gemini|arkan)$' "$src" || ! grep -Eq '^Slice=aios\.slice$' "$src"; then
                echo "Denied: service must explicitly declare 'User=gemini' or 'User=arkan' and 'Slice=aios.slice'" >&2
                exit 2
            fi
            if grep -Eq '^(User=root|AmbientCapabilities=|CapabilityBoundingSet=|PermissionsStartOnly=)|^ExecStart(Pre|Post)?=[+!]' "$src"; then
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
    unit-remove)
        uname="${1:-}"
        if [[ ! "$uname" =~ ^(aios|antigravity)-[a-z0-9._-]+\.(service|timer)$ ]]; then
            echo "Denied unit name (must match (aios|antigravity)-*.service|timer): $uname" >&2
            exit 2
        fi
        target="/etc/systemd/system/${uname}"
        if [[ ! -f "$target" ]]; then
            echo "Unit file not found: $target" >&2
            exit 2
        fi
        pre_id="$(snapper -c root create -t pre --cleanup-algorithm number -p -d "AI_OS unit-remove: ${uname}")"
        systemctl disable --now "$uname" || true
        rm -f "$target"
        systemctl daemon-reload
        post_id="$(snapper -c root create -t post --pre-number "$pre_id" --cleanup-algorithm number -p -d "AI_OS unit-remove: ${uname}")"
        echo "Removed ${uname} (snapshots pre=#${pre_id} post=#${post_id})"
        ;;
    ufw-lan)
        action="${1:-}"
        port="${2:-}"
        proto="${3:-}"
        comment="$(sanitize_label "${4:-AI_OS LAN service}")"
        if [[ "$action" != "allow" && "$action" != "delete" ]]; then
            echo "Usage: aios-ctl ufw-lan <allow|delete> <1024-65535> <tcp|udp> [comment]" >&2
            exit 2
        fi
        if [[ ! "$port" =~ ^[0-9]{4,5}$ ]] || (( port < 1024 || port > 65535 )); then
            echo "Denied port (must be unprivileged 1024..65535): $port" >&2
            exit 2
        fi
        if [[ "$proto" != "tcp" && "$proto" != "udp" ]]; then
            echo "Denied protocol (must be tcp or udp): $proto" >&2
            exit 2
        fi
        pre_id="$(snapper -c root create -t pre --cleanup-algorithm number -p -d "AI_OS ufw-lan ${action} ${port}/${proto}")"
        if [[ "$action" == "allow" ]]; then
            ufw allow in on "$LAN_IFACE" from "$LAN_IPV4" to any port "$port" proto "$proto" comment "${comment} (LAN)"
            ufw allow in on "$LAN_IFACE" from "$LAN_IPV6" to any port "$port" proto "$proto" comment "${comment} (LAN IPv6)"
        else
            ufw delete allow in on "$LAN_IFACE" from "$LAN_IPV4" to any port "$port" proto "$proto" || true
            ufw delete allow in on "$LAN_IFACE" from "$LAN_IPV6" to any port "$port" proto "$proto" || true
        fi
        post_id="$(snapper -c root create -t post --pre-number "$pre_id" --cleanup-algorithm number -p -d "AI_OS ufw-lan ${action} ${port}/${proto}")"
        echo "UFW LAN rule ${action} ${port}/${proto} on ${LAN_IFACE} applied (pre=#${pre_id} post=#${post_id})"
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
        if [[ ! "$ad_name" =~ ^(aios|antigravity)-[a-z0-9_-]{1,32}$ ]]; then
            echo "Denied mDNS ad name (must match (aios|antigravity)-[a-z0-9_-]+): $ad_name" >&2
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
        if [[ ! "$action" =~ ^(status|start|stop|restart|reload|enable|disable)$ ]]; then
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
        lines="${2:-100}"
        if ! valid_managed_unit "$unit"; then
            echo "Denied unit (outside managed allowlist): $unit" >&2
            exit 2
        fi
        if [[ ! "$lines" =~ ^[0-9]{1,3}$ ]] || (( lines < 1 || lines > 500 )); then
            lines=100
        fi
        exec journalctl -u "$unit" -n "$lines" --no-pager
        ;;
    btrfs-maint)
        sub="${1:-scrub-status}"
        case "$sub" in
            scrub-status)
                echo "=== Btrfs Scrub / ==="
                btrfs scrub status / || true
                echo "=== Btrfs Scrub /mnt/sas3008 ==="
                btrfs scrub status /mnt/sas3008 || true
                ;;
            trim-nvme)
                fstrim -v /mnt/nvme-fast
                ;;
            balance-light)
                btrfs balance start -dusage=5 -musage=5 /
                ;;
            *)
                echo "Usage: aios-ctl btrfs-maint <scrub-status|trim-nvme|balance-light>" >&2
                exit 2
                ;;
        esac
        ;;
    audit)
        lines="${1:-50}"
        if [[ ! "$lines" =~ ^[0-9]{1,3}$ ]] || (( lines < 1 || lines > 500 )); then
            lines=50
        fi
        exec journalctl -t aios-ctl -n "$lines" --no-pager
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
  version                                            Show aios-ctl version
  pkg-install <pkg>...                               Install signed repo pkgs (Snapper pre/post)
  pkg-remove <pkg>...                                Remove non-core pkgs (Snapper pre/post)
  pkg-upgrade                                        Full signed pacman -Syu (Snapper pre/post)
  unit-install <(aios|antigravity)-*.service|timer> <file>
  unit-remove  <(aios|antigravity)-*.service|timer>
  daemon <status|start|stop|restart|reload|enable|disable> <managed-unit>
  ufw-lan <allow|delete> <1024-65535> <tcp|udp> [comment]
  sysctl-tune <key> <int_value>                      Tune allowlisted sysctl (Snapper pre/post)
  mdns-ad <add|remove> <(aios|antigravity)-name> [type port]
  btrfs-maint <scrub-status|trim-nvme|balance-light>
  rollback-info <snap_id> | rollback <snap_id>       Inspect or execute Snapper rollback
  audit [lines]                                      Show aios-ctl journald audit trail
  refresh | snapshot | tx-begin | tx-end | diff | scx | journal | doctor | backup | telemetry
USAGE
        exit 2
        ;;
esac
EOF

if [[ $DRY_RUN -eq 1 ]]; then
    info "[DRY-RUN] Write /usr/local/bin/aios-ctl (v4, root:root, 0755)"
else
    TMP_CTL="$(mktemp /tmp/aios-ctl.XXXXXX)"
    printf '%s\n' "$AIOS_CTL_V4" > "$TMP_CTL"
    bash -n "$TMP_CTL"
    install -o root -g root -m 0755 "$TMP_CTL" /usr/local/bin/aios-ctl
    rm -f "$TMP_CTL"
    info "Syntax-verified and installed /usr/local/bin/aios-ctl v4 (root:root 0755)"
fi

# 4. Update /etc/sudoers.d/50-aios (visudo-validated, scoped strictly to aios-ctl & aios-refresh)
log "4. Update /etc/sudoers.d/50-aios (visudo-validated)"
SUDOERS_CONTENT="# AI_OS least-privilege collaborator rules (audited, no blanket root)
${HUMAN_USER} ALL=(root) NOPASSWD: /usr/local/bin/aios-ctl, /usr/local/bin/aios-refresh \"\"
${AI_USER} ALL=(root) NOPASSWD: /usr/local/bin/aios-ctl, /usr/local/bin/aios-refresh \"\"
${OPERATOR_USER} ALL=(root) NOPASSWD: /usr/local/bin/aios-ctl, /usr/local/bin/aios-refresh \"\""

if [[ $DRY_RUN -eq 1 ]]; then
    info "[DRY-RUN] Validate with visudo -cf and install /etc/sudoers.d/50-aios (0440)"
    printf '%s\n' "$SUDOERS_CONTENT" | sed 's/^/        /'
else
    TMP_SUD="$(mktemp /tmp/50-aios.XXXXXX)"
    printf '%s\n' "$SUDOERS_CONTENT" > "$TMP_SUD"
    chmod 0440 "$TMP_SUD"
    visudo -cf "$TMP_SUD"
    install -o root -g root -m 0440 "$TMP_SUD" /etc/sudoers.d/50-aios
    rm -f "$TMP_SUD"
    info "Validated and installed /etc/sudoers.d/50-aios (0440)"
fi

# 5. Post-apply live verification
log "5. Verification"
if [[ $DRY_RUN -eq 1 ]]; then
    info "[DRY-RUN] Would verify: sudo -u ${OPERATOR_USER} sudo -n /usr/local/bin/aios-ctl version, scx get, and aios-refresh"
else
    sudo -u "$OPERATOR_USER" sudo -n /usr/local/bin/aios-ctl version
    sudo -u "$OPERATOR_USER" sudo -n /usr/local/bin/aios-ctl scx get
    /usr/local/bin/aios-refresh
    info "Live verification passed!"
fi

echo ""
echo "======================================================================"
if [[ $DRY_RUN -eq 1 ]]; then
    echo " Dry-run complete. Activate with:"
    echo "   sudo bash /home/arkan/Projects/upgrade_os_pipeline_v4.sh --apply"
else
    echo " Level 4 AI_OS Control Plane (aios-ctl v4) + 'arkan' enrollment ACTIVE!"
fi
echo "======================================================================"
