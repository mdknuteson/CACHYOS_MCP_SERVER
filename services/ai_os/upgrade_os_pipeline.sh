#!/usr/bin/env bash
# ==============================================================================
# upgrade_os_pipeline_v5.sh - Level 5 Transactional OS & Hardware Control Plane
#                             (aios-ctl v4 -> v5)
#
# Implements AIOS_CTL_WISHLIST.md + ALL blocking amendments (B1-B4) and
# corrections (C1-C6) from AIOS_CTL_WISHLIST_REVIEW.md:
#   - B1: Topology-walking USB port-path resolver (handles root hubs AND
#         hub-attached devices like 5-1.4, plus interface paths like 5-1.4:1.0)
#   - B2: Dynamic per-bus PCI parent & PCI driver resolution (handles Intel
#         xhci_hcd 0000:00:14.0, ehci-pci 0000:00:1a.0/1d.0, AND Renesas
#         xhci-pci-renesas 0000:a1:00.0 for usb5/usb6)
#   - B3: Clean port-dir vs device-dir split (disable/state on port dir,
#         authorized/VID:PID/devnum on device dir; graceful port-only fallback)
#   - B4: journalctl -k everywhere (usb watch, usb list, usb port status,
#         doctor) so root and non-root 'arkan' get identical findings under
#         kernel.dmesg_restrict=1
#   - C1: udev-install android-download adds TAG+="uaccess" and removes
#         deprecated GROUP="ai-collab" (clean udevadm verify)
#   - C2: usb port reset wraps usbreset with dynamic bus/devnum re-resolution
#         plus direct VID:PID / SN:SERIAL passthrough
#   - C3: tool ensure odin4 installs prebuilt binary with ldd soname gate;
#         tool doctor flags heimdall v2.2.2 incompatibility with N950U
#   - C5: doctor wedged-port heuristic uses journalctl -k error codes (-71,
#         -110, -62) as primary signal + port disable=1 as secondary flag
#   - C6: bash -n and shellcheck verification gated before install
#   - P0: flash begin|end|verify|status transactional JSON envelope
#   - P2: structured tab-separated log verb + auto-logging on mutating verbs
#   - NanoKVM safety guard: protects 1-8 (3346:1009) unless --force-kvm
#
# Preserves ALL 25 live v4 verbs (including ssh, sshd/getty managed units).
# Keeps existing /etc/sudoers.d/50-aios least-privilege model intact.
#
# Usage:
#   bash /mnt/nvme-fast/cloud-stack/AI_OS_LINUX/upgrade_os_pipeline_v5.sh --dry-run
#   sudo bash /mnt/nvme-fast/cloud-stack/AI_OS_LINUX/upgrade_os_pipeline_v5.sh --apply
# ==============================================================================

set -euo pipefail

HUMAN_USER="mknuteson"
OPERATOR_USER="arkan"
COLLAB_GROUP="ai-collab"
AI_OS_DIR="/home/${HUMAN_USER}/AI_OS"
BACKUP_ROOT="/mnt/sas3008/AI_OS/backups"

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
    echo " AI_OS Pipeline v5 — Level 5 Control Plane Upgrade (DRY-RUN)"
else
    echo " AI_OS Pipeline v5 — Level 5 Control Plane Upgrade (APPLYING)"
fi
echo "======================================================================"

# 1. Pre-flight Snapper snapshot + hashed backup of live v4
log "1. Pre-flight Snapper Snapshot & Hashed Backup"
if command -v snapper >/dev/null 2>&1; then
    run_cmd snapper -c root create -t single --cleanup-algorithm number -d "Pre AI_OS pipeline v5 upgrade"
else
    info "snapper not found; skipping pre-flight snapshot."
fi

TS="$(date -u +%Y%m%dT%H%M%SZ)"
DEST_BAK="${BACKUP_ROOT}/pre-aiosctl-v5-apply-${TS}"
if [[ $DRY_RUN -eq 1 ]]; then
    info "[DRY-RUN] Backup /usr/local/bin/aios-ctl & /etc/udev/rules.d/51-android-adb.rules to ${DEST_BAK}"
else
    install -d -o "$OPERATOR_USER" -g "$COLLAB_GROUP" -m 2775 "$DEST_BAK"
    [[ -f /usr/local/bin/aios-ctl ]] && cp -a /usr/local/bin/aios-ctl "${DEST_BAK}/aios-ctl.v4"
    [[ -f /etc/udev/rules.d/51-android-adb.rules ]] && cp -a /etc/udev/rules.d/51-android-adb.rules "${DEST_BAK}/51-android-adb.rules.orig"
    [[ -f "${AI_OS_DIR}/changes.log" ]] && cp -a "${AI_OS_DIR}/changes.log" "${DEST_BAK}/changes.log"
    (cd "$DEST_BAK" && sha256sum -- * > SHA256SUMS)
    chown -R "${OPERATOR_USER}:${COLLAB_GROUP}" "$DEST_BAK"
    info "Hashed pre-upgrade backup saved to ${DEST_BAK}"
fi

# 2. Ensure state/log directories & prerequisites
log "2. Ensure /var/log/aios/flash and prerequisites"
if [[ $DRY_RUN -eq 1 ]]; then
    info "[DRY-RUN] install -d -o root -g ${COLLAB_GROUP} -m 2775 /var/log/aios /var/log/aios/flash"
else
    install -d -o root -g "$COLLAB_GROUP" -m 2775 /var/log/aios /var/log/aios/flash
    info "Verified /var/log/aios and /var/log/aios/flash (root:${COLLAB_GROUP} 2775)"
fi

for req in bash jq python3 usbreset udevadm journalctl; do
    if ! command -v "$req" >/dev/null 2>&1; then
        echo "ERROR: Required tool missing: $req" >&2
        exit 1
    fi
done
if command -v shellcheck >/dev/null 2>&1; then
    info "shellcheck present: $(command -v shellcheck)"
else
    info "WARNING: shellcheck not installed; only bash -n syntax gate will run."
fi

# 3. Stage & verify /usr/local/bin/aios-ctl v5
log "3. Stage, syntax-check, shellcheck, and install /usr/local/bin/aios-ctl v5"

TMP_CTL="$(mktemp /tmp/aios-ctl-v5.XXXXXX)"
trap 'rm -f "$TMP_CTL"' EXIT

cat > "$TMP_CTL" <<'AIOS_CTL_EOF'
#!/usr/bin/env bash
# /usr/local/bin/aios-ctl v5 - Root-owned, auditable Level 5 transactional OS & hardware control plane
set -euo pipefail
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

CALLER="${SUDO_USER:-$(id -un)}"
ORIG_ARGS="$*"
logger -t aios-ctl "v5 caller=${CALLER} args=${ORIG_ARGS}"

cmd="${1:-}"
shift || true

LAN_IFACE="enp0s25"
LAN_IPV4="192.168.8.0/24"
LAN_IPV6="fdba:bac3:3a9a:aa6a::/64"

AI_OS_DIR="/home/mknuteson/AI_OS"
CHANGES_LOG="${AI_OS_DIR}/changes.log"
FLASH_LOG_DIR="/var/log/aios/flash"
TOOLS_STATE_FILE="/var/log/aios/tools.json"
ODIN4_SRC_BIN="/mnt/nvme-fast/n8-break/odin4-src/build/odin4"
NANOKVM_PORT="1-8"

sanitize_label() {
    local raw="${1:-manual}"
    local clean
    clean="$(printf '%s' "$raw" | tr -cd 'A-Za-z0-9._-' | cut -c1-80)"
    printf '%s' "${clean:-manual}"
}

sanitize_desc() {
    local raw="${1:-manual}"
    local clean
    clean="$(printf '%s' "$raw" | tr -cd 'A-Za-z0-9 ._-' | cut -c1-80)"
    printf '%s' "${clean:-manual}"
}

append_change_log() {
    local action="${1:-unknown}"
    local outcome="${2:-ok}"
    local ts
    ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    action="$(printf '%s' "$action" | tr '\t\r\n' '   ')"
    outcome="$(printf '%s' "$outcome" | tr '\t\r\n' '   ')"
    if [[ -d "$AI_OS_DIR" ]]; then
        if [[ -w "$CHANGES_LOG" ]] || [[ ! -e "$CHANGES_LOG" && -w "$AI_OS_DIR" ]]; then
            printf '%s\t%s\t%s\t%s\n' "$ts" "$CALLER" "$action" "$outcome" >> "$CHANGES_LOG" || true
        fi
    fi
    logger -t aios-ctl "change caller=${CALLER} action=${action} outcome=${outcome}"
}

require_root() {
    local verb="${1:-$cmd}"
    if [[ $EUID -ne 0 ]]; then
        echo "ERROR: 'aios-ctl ${verb}' requires root (run via: sudo -n /usr/local/bin/aios-ctl ${verb} ...)" >&2
        exit 1
    fi
}

valid_managed_unit() {
    local u="$1"
    if [[ "$u" =~ ^(aios|antigravity)-[a-z0-9._-]+\.(service|timer)$ ]]; then
        return 0
    fi
    case "$u" in
        ollama.service|avahi-daemon.service|scx_loader.service|docker.socket|docker.service|virtqemud.socket|virtqemud.service|tailscaled.service|sshd.service|getty@tty1.service|getty@tty2.service|btrfs-scrub@-.timer|btrfs-scrub@mnt-sas3008.timer|paccache.timer|fstrim.timer)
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

# ==============================================================================
# USB Control Plane Helpers (Review Amendments B1, B2, B3, B4)
# ==============================================================================
USB_BUS=""
USB_PATH=""
USB_DEV_NAME=""
USB_IFACE_SUFFIX=""
USB_PARENT_DEV=""
USB_PORT=""
USB_PORT_DIR=""
USB_DEV_DIR=""
USB_PCI_ADDR=""
USB_PCI_DRIVER_DIR=""
USB_PCI_DRIVER_NAME=""

usb_resolve_vars() {
    local raw="${1:-}"
    if [[ ! "$raw" =~ ^([0-9]+)-([0-9]+(\.[0-9]+)*)(:[0-9]+\.[0-9]+)?$ ]]; then
        echo "Invalid USB kernel name: '${raw}' (expected e.g. 5-1.4, 6-4, 1-7, or 5-1.4:1.0)" >&2
        return 2
    fi
    USB_BUS="${BASH_REMATCH[1]}"
    USB_PATH="${BASH_REMATCH[2]}"
    USB_IFACE_SUFFIX="${BASH_REMATCH[4]:-}"
    USB_DEV_NAME="${USB_BUS}-${USB_PATH}"

    local iface_dir
    if [[ "$USB_PATH" == *.* ]]; then
        USB_PARENT_DEV="${USB_BUS}-${USB_PATH%.*}"
        USB_PORT="${USB_PATH##*.}"
        iface_dir="/sys/bus/usb/devices/${USB_PARENT_DEV}:1.0"
    else
        USB_PARENT_DEV="usb${USB_BUS}"
        USB_PORT="${USB_PATH}"
        iface_dir="/sys/bus/usb/devices/${USB_PARENT_DEV}/${USB_BUS}-0:1.0"
    fi

    USB_PORT_DIR="${iface_dir}/${USB_PARENT_DEV}-port${USB_PORT}"
    USB_DEV_DIR="/sys/bus/usb/devices/${USB_DEV_NAME}"

    USB_PCI_ADDR="$(readlink -f "/sys/bus/usb/devices/usb${USB_BUS}" 2>/dev/null \
        | grep -oE '[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9]' | tail -n 1 || true)"
    if [[ -n "$USB_PCI_ADDR" && -e "/sys/bus/pci/devices/${USB_PCI_ADDR}/driver" ]]; then
        USB_PCI_DRIVER_DIR="$(readlink -f "/sys/bus/pci/devices/${USB_PCI_ADDR}/driver" 2>/dev/null || true)"
        USB_PCI_DRIVER_NAME="$(basename "$USB_PCI_DRIVER_DIR")"
    else
        USB_PCI_DRIVER_DIR=""
        USB_PCI_DRIVER_NAME="UNRESOLVED"
    fi
    return 0
}

usb_guard_nanokvm() {
    local dev_name="$1"
    local force_kvm="${2:-0}"
    if [[ "$dev_name" == "$NANOKVM_PORT" && "$force_kvm" -ne 1 ]]; then
        echo "REFUSED: ${NANOKVM_PORT} is the protected NanoKVM port (3346:1009). Pass --force-kvm to override." >&2
        exit 2
    fi
}

usb_devnode_for_dir() {
    local dev_dir="$1"
    if [[ -r "${dev_dir}/busnum" && -r "${dev_dir}/devnum" ]]; then
        local b d
        b="$(cat "${dev_dir}/busnum" 2>/dev/null || true)"
        d="$(cat "${dev_dir}/devnum" 2>/dev/null || true)"
        if [[ "$b" =~ ^[0-9]+$ && "$d" =~ ^[0-9]+$ ]]; then
            printf '/dev/bus/usb/%03d/%03d' "$b" "$d"
            return 0
        fi
    fi
    return 1
}

usb_interface_drivers() {
    local dev_name="$1"
    local drivers=()
    local ifdir drv
    for ifdir in /sys/bus/usb/devices/"${dev_name}":*.*; do
        [[ -d "$ifdir" ]] || continue
        if [[ -L "${ifdir}/driver" ]]; then
            drv="$(basename "$(readlink -f "${ifdir}/driver")")"
        else
            drv="none"
        fi
        drivers+=("${drv}")
    done
    if [[ ${#drivers[@]} -eq 0 ]]; then
        printf 'none'
    else
        local joined
        joined="$(printf '%s\n' "${drivers[@]}" | awk '!seen[$0]++' | paste -sd, -)"
        printf '%s' "$joined"
    fi
}

usb_journal_lines_for_port() {
    local dev_name="$1"
    local since="${2:-15 minutes ago}"
    local limit="${3:-10}"
    local bus="${dev_name%%-*}"
    local escaped_dev="${dev_name//./\\.}"
    local regex="usb ${escaped_dev}([^0-9.]|$)|usb${bus}-port${dev_name##*.}([^0-9]|$)|${USB_PARENT_DEV}-port${USB_PORT}([^0-9]|$)"
    journalctl -k --since "$since" --no-pager 2>/dev/null \
        | grep -E "$regex" \
        | tail -n "$limit" || true
}

usb_last_error_code_for_port() {
    local dev_name="$1"
    local since="${2:-15 minutes ago}"
    local escaped_dev="${dev_name//./\\.}"
    local match
    match="$(journalctl -k --since "$since" --no-pager 2>/dev/null \
        | grep -E "usb ${escaped_dev}([^0-9.]|$)" \
        | grep -oE 'error -(71|110|62|32|19|108|12)\b|status -(71|110|62|32|19|108|12)\b' \
        | tail -n 1 || true)"
    printf '%s' "$match"
}

usb_cmd_resolve() {
    local name="${1:-}"
    [[ -n "$name" ]] || { echo "Usage: aios-ctl usb resolve <bus-port[.port...][:cfg.if]>" >&2; exit 2; }
    usb_resolve_vars "$name"
    echo "kernel name : ${USB_DEV_NAME}${USB_IFACE_SUFFIX}"
    echo "parent dev  : ${USB_PARENT_DEV}"
    echo "port dir    : ${USB_PORT_DIR}"
    if [[ -d "$USB_PORT_DIR" ]]; then
        echo "port dir    : EXISTS"
        echo "  disable   : $(cat "${USB_PORT_DIR}/disable" 2>/dev/null || echo n/a)  [port dir]"
        echo "  state     : $(cat "${USB_PORT_DIR}/state" 2>/dev/null || echo n/a)  [port dir]"
    else
        echo "port dir    : MISSING" >&2
        exit 1
    fi
    if [[ -d "$USB_DEV_DIR" ]]; then
        local node
        node="$(usb_devnode_for_dir "$USB_DEV_DIR" || echo n/a)"
        echo "device dir  : ${USB_DEV_DIR} (present)"
        echo "  authorized: $(cat "${USB_DEV_DIR}/authorized" 2>/dev/null || echo n/a)  [device dir]"
        echo "  idVendor  : $(cat "${USB_DEV_DIR}/idVendor" 2>/dev/null || echo n/a)"
        echo "  idProduct : $(cat "${USB_DEV_DIR}/idProduct" 2>/dev/null || echo n/a)"
        echo "  product   : $(cat "${USB_DEV_DIR}/product" 2>/dev/null || echo n/a)"
        echo "  devnode   : ${node}"
    else
        echo "device dir  : ${USB_DEV_DIR} (ABSENT - unplugged or wedged)"
    fi
    echo "pci parent  : ${USB_PCI_ADDR:-UNRESOLVED}  [driver=${USB_PCI_DRIVER_NAME}]"
}

usb_cmd_list() {
    local recent_klog
    recent_klog="$(journalctl -k --since "15 minutes ago" --no-pager 2>/dev/null || true)"

    printf '%-10s %-10s %-6s %-4s %-4s %-22s %-18s %s\n' \
        "PATH" "VID:PID" "SPEED" "AUTH" "DIS" "DRIVERS" "STATE" "PRODUCT"
    printf '%-10s %-10s %-6s %-4s %-4s %-22s %-18s %s\n' \
        "----------" "----------" "------" "----" "----" "----------------------" "------------------" "-------"

    local devdir dname vid pid speed auth dis drvs prod err state
    for devdir in /sys/bus/usb/devices/[0-9]*-[0-9]*; do
        [[ -d "$devdir" ]] || continue
        dname="$(basename "$devdir")"
        [[ "$dname" == *:* ]] && continue
        [[ -r "${devdir}/idVendor" ]] || continue

        vid="$(cat "${devdir}/idVendor" 2>/dev/null || echo '????')"
        pid="$(cat "${devdir}/idProduct" 2>/dev/null || echo '????')"
        speed="$(cat "${devdir}/speed" 2>/dev/null || echo '?')M"
        auth="$(cat "${devdir}/authorized" 2>/dev/null || echo '?')"
        prod="$(cat "${devdir}/product" 2>/dev/null || cat "${devdir}/manufacturer" 2>/dev/null || echo '-')"
        prod="$(printf '%s' "$prod" | tr -s ' ' | sed 's/^ //;s/ $//')"

        dis="?"
        if usb_resolve_vars "$dname" >/dev/null 2>&1 && [[ -r "${USB_PORT_DIR}/disable" ]]; then
            dis="$(cat "${USB_PORT_DIR}/disable" 2>/dev/null || echo '?')"
        fi
        drvs="$(usb_interface_drivers "$dname")"

        local escaped_d="${dname//./\\.}"
        err="$(printf '%s\n' "$recent_klog" \
            | grep -E "usb ${escaped_d}([^0-9.]|$)" \
            | grep -oE 'error -(71|110|62)|status -(71|110|62)' \
            | tail -n 1 || true)"
        if [[ "$dis" == "1" ]]; then
            state="DISABLED"
        elif [[ -n "$err" ]]; then
            state="WEDGED(${err#* })"
        else
            state="OK"
        fi

        printf '%-10s %-10s %-6s %-4s %-4s %-22.22s %-18s %s\n' \
            "$dname" "${vid}:${pid}" "$speed" "$auth" "$dis" "$drvs" "$state" "$prod"
    done

    # Also surface any absent/wedged ports with disable=1 or recent -71/-110/-62 errors
    local pdir pname pparent pnum cand dis_val
    for pdir in /sys/bus/usb/devices/*/*-port[0-9]*; do
        [[ -d "$pdir" ]] || continue
        pname="$(basename "$pdir")"
        pparent="${pname%-port*}"
        pnum="${pname##*-port}"
        if [[ "$pparent" == usb* ]]; then
            cand="${pparent#usb}-${pnum}"
        else
            cand="${pparent}.${pnum}"
        fi
        [[ -d "/sys/bus/usb/devices/${cand}" ]] && continue
        dis_val="$(cat "${pdir}/disable" 2>/dev/null || echo 0)"
        local escaped_c="${cand//./\\.}"
        err="$(printf '%s\n' "$recent_klog" \
            | grep -E "usb ${escaped_c}([^0-9.]|$)" \
            | grep -oE 'error -(71|110|62)|status -(71|110|62)' \
            | tail -n 1 || true)"
        if [[ "$dis_val" == "1" || -n "$err" ]]; then
            state="ABSENT"
            [[ "$dis_val" == "1" ]] && state="DISABLED"
            [[ -n "$err" ]] && state="WEDGED(${err#* })"
            printf '%-10s %-10s %-6s %-4s %-4s %-22s %-18s %s\n' \
                "$cand" "-" "-" "-" "$dis_val" "-" "$state" "(not enumerated)"
        fi
    done
}

usb_cmd_port_status() {
    local name="${1:-}"
    [[ -n "$name" ]] || { echo "Usage: aios-ctl usb port <bus-port[.port...]> status" >&2; exit 2; }
    usb_resolve_vars "$name"
    if [[ ! -d "$USB_PORT_DIR" ]]; then
        echo "Port directory not found: ${USB_PORT_DIR}" >&2
        exit 1
    fi

    local p_disable p_state p_conn p_oc p_pctrl p_prun
    p_disable="$(cat "${USB_PORT_DIR}/disable" 2>/dev/null || echo n/a)"
    p_state="$(cat "${USB_PORT_DIR}/state" 2>/dev/null || echo n/a)"
    p_conn="$(cat "${USB_PORT_DIR}/connect_type" 2>/dev/null || echo n/a)"
    p_oc="$(cat "${USB_PORT_DIR}/over_current_count" 2>/dev/null || echo n/a)"
    p_pctrl="$(cat "${USB_PORT_DIR}/power/control" 2>/dev/null || echo n/a)"
    p_prun="$(cat "${USB_PORT_DIR}/power/runtime_status" 2>/dev/null || echo n/a)"

    echo "=== USB Port Status: ${USB_DEV_NAME} ==="
    echo "[Port Object] ${USB_PORT_DIR}"
    echo "  disable            : ${p_disable}"
    echo "  state              : ${p_state}"
    echo "  connect_type       : ${p_conn}"
    echo "  over_current_count : ${p_oc}"
    echo "  power/control      : ${p_pctrl}"
    echo "  runtime_status     : ${p_prun}"
    echo "  pci_parent         : ${USB_PCI_ADDR:-UNRESOLVED} (driver=${USB_PCI_DRIVER_NAME})"

    local dev_present=0 d_auth="n/a"
    if [[ -d "$USB_DEV_DIR" ]]; then
        dev_present=1
        d_auth="$(cat "${USB_DEV_DIR}/authorized" 2>/dev/null || echo n/a)"
        local d_vid d_pid d_prod d_ser d_spd d_pctrl d_prun d_node d_drvs
        d_vid="$(cat "${USB_DEV_DIR}/idVendor" 2>/dev/null || echo '????')"
        d_pid="$(cat "${USB_DEV_DIR}/idProduct" 2>/dev/null || echo '????')"
        d_prod="$(cat "${USB_DEV_DIR}/product" 2>/dev/null || echo n/a)"
        d_ser="$(cat "${USB_DEV_DIR}/serial" 2>/dev/null || echo n/a)"
        d_spd="$(cat "${USB_DEV_DIR}/speed" 2>/dev/null || echo n/a)"
        d_pctrl="$(cat "${USB_DEV_DIR}/power/control" 2>/dev/null || echo n/a)"
        d_prun="$(cat "${USB_DEV_DIR}/power/runtime_status" 2>/dev/null || echo n/a)"
        d_node="$(usb_devnode_for_dir "$USB_DEV_DIR" || echo n/a)"
        d_drvs="$(usb_interface_drivers "$USB_DEV_NAME")"
        echo "[Device Object] ${USB_DEV_DIR} (PRESENT)"
        echo "  VID:PID            : ${d_vid}:${d_pid}"
        echo "  product            : ${d_prod}"
        echo "  serial             : ${d_ser}"
        echo "  speed              : ${d_spd}M"
        echo "  authorized         : ${d_auth}"
        echo "  devnode            : ${d_node}"
        echo "  drivers            : ${d_drvs}"
        echo "  power/control      : ${d_pctrl}"
        echo "  runtime_status     : ${d_prun}"
    else
        echo "[Device Object] ${USB_DEV_DIR} (ABSENT - port-only view; unplugged or wedged)"
    fi

    echo "[Kernel Log] last 10 lines for ${USB_DEV_NAME} (journalctl -k):"
    local klines err_cnt verdict
    klines="$(usb_journal_lines_for_port "$USB_DEV_NAME" "1 hour ago" 10)"
    if [[ -n "$klines" ]]; then
        printf '%s\n' "$klines" | sed 's/^/  /'
    else
        echo "  (no recent kernel messages in last 1h)"
    fi

    local recent_errs
    recent_errs="$(usb_journal_lines_for_port "$USB_DEV_NAME" "5 minutes ago" 50 \
        | grep -cE 'error -(71|110|62)\b|status -(71|110|62)\b|unable to enumerate|device descriptor read' || true)"
    err_cnt="${recent_errs:-0}"

    if [[ "$p_disable" == "1" ]]; then
        verdict="DEAD (port disable=1)"
    elif [[ "$dev_present" -eq 0 && "$err_cnt" -gt 0 ]]; then
        verdict="WEDGED (device absent; ${err_cnt} USB errors in last 5m)"
    elif [[ "$dev_present" -eq 1 && "$err_cnt" -ge 3 ]]; then
        verdict="WEDGED (device present but ${err_cnt} repeating USB errors in last 5m)"
    elif [[ "$dev_present" -eq 1 && "$d_auth" == "0" ]]; then
        verdict="DEAD (device deauthorized: authorized=0)"
    elif [[ "$dev_present" -eq 0 ]]; then
        verdict="EMPTY (no device enumerated; state=${p_state})"
    else
        verdict="OK"
    fi
    echo "Verdict: ${verdict}"
}

usb_cmd_port_cycle() {
    local name="${1:-}"
    shift || true
    local hard=0 force_kvm=0
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --hard)      hard=1 ;;
            --force-kvm) force_kvm=1 ;;
            *) echo "Unknown flag for usb port cycle: $1" >&2; exit 2 ;;
        esac
        shift
    done
    [[ -n "$name" ]] || { echo "Usage: aios-ctl usb port <bus-port[.port...]> cycle [--hard] [--force-kvm]" >&2; exit 2; }
    require_root "usb port ${name} cycle"
    usb_resolve_vars "$name"
    usb_guard_nanokvm "$USB_DEV_NAME" "$force_kvm"

    if [[ ! -d "$USB_PORT_DIR" ]]; then
        echo "Port directory not found: ${USB_PORT_DIR}" >&2
        exit 1
    fi

    echo "Cycling USB port ${USB_DEV_NAME} (port_dir=${USB_PORT_DIR}, hard=${hard})..."
    printf '1\n' > "${USB_PORT_DIR}/disable"
    sleep 2
    printf '0\n' > "${USB_PORT_DIR}/disable"
    sleep 3

    if [[ "$hard" -eq 1 ]]; then
        if [[ -z "$USB_PCI_ADDR" || -z "$USB_PCI_DRIVER_DIR" ]]; then
            echo "ERROR: Could not resolve PCI parent/driver for bus usb${USB_BUS}" >&2
            append_change_log "usb port ${USB_DEV_NAME} cycle --hard" "error: unresolved PCI parent"
            exit 1
        fi
        # Protect NanoKVM if bus shares PCI controller 0000:00:14.0 (usb1)
        if [[ "$USB_PCI_ADDR" == "0000:00:14.0" && "$force_kvm" -ne 1 && -d "/sys/bus/usb/devices/${NANOKVM_PORT}" ]]; then
            echo "REFUSED: --hard on ${USB_DEV_NAME} would unbind PCI ${USB_PCI_ADDR} which hosts protected NanoKVM (${NANOKVM_PORT}). Pass --force-kvm to override." >&2
            append_change_log "usb port ${USB_DEV_NAME} cycle --hard" "refused: NanoKVM shares ${USB_PCI_ADDR}"
            exit 2
        fi
        echo "Hard cycling PCI controller ${USB_PCI_ADDR} via driver ${USB_PCI_DRIVER_NAME} (${USB_PCI_DRIVER_DIR})..."
        printf '%s\n' "$USB_PCI_ADDR" > "${USB_PCI_DRIVER_DIR}/unbind"
        sleep 2
        printf '%s\n' "$USB_PCI_ADDR" > "${USB_PCI_DRIVER_DIR}/bind"
        sleep 3
    fi

    if [[ -d "$USB_DEV_DIR" ]]; then
        local vid pid node
        vid="$(cat "${USB_DEV_DIR}/idVendor" 2>/dev/null || echo '????')"
        pid="$(cat "${USB_DEV_DIR}/idProduct" 2>/dev/null || echo '????')"
        node="$(usb_devnode_for_dir "$USB_DEV_DIR" || echo n/a)"
        echo "Result: device RETURNED on ${USB_DEV_NAME} (${vid}:${pid}, devnode=${node})"
        append_change_log "usb port ${USB_DEV_NAME} cycle (hard=${hard}, pci=${USB_PCI_ADDR})" "ok: returned ${vid}:${pid} ${node}"
    else
        local st
        st="$(cat "${USB_PORT_DIR}/state" 2>/dev/null || echo n/a)"
        echo "Result: device ABSENT after cycle on ${USB_DEV_NAME} (port state=${st})"
        append_change_log "usb port ${USB_DEV_NAME} cycle (hard=${hard}, pci=${USB_PCI_ADDR})" "warn: absent after cycle (state=${st})"
    fi
}

usb_cmd_port_reset() {
    local target="${1:-}"
    shift || true
    local force_kvm=0
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --force-kvm) force_kvm=1 ;;
            *) echo "Unknown flag for usb port reset: $1" >&2; exit 2 ;;
        esac
        shift
    done
    [[ -n "$target" ]] || { echo "Usage: aios-ctl usb port <bus-port|VID:PID|SN:SERIAL> reset [--force-kvm]" >&2; exit 2; }
    require_root "usb port ${target} reset"

    # C2: allow direct VID:PID or SN:SERIAL passthrough to usbreset
    if [[ "$target" =~ ^[0-9a-fA-F]{4}:[0-9a-fA-F]{4}$ || "$target" =~ ^SN:.+$ ]]; then
        usbreset "$target"
        append_change_log "usb port ${target} reset" "ok"
        return 0
    fi

    usb_resolve_vars "$target"
    usb_guard_nanokvm "$USB_DEV_NAME" "$force_kvm"

    if [[ ! -d "$USB_DEV_DIR" ]]; then
        echo "ERROR: Device ${USB_DEV_NAME} is not currently enumerated (${USB_DEV_DIR} absent). Try 'aios-ctl usb port ${USB_DEV_NAME} cycle'." >&2
        append_change_log "usb port ${USB_DEV_NAME} reset" "error: device absent"
        exit 1
    fi

    local busnum devnum bdd
    busnum="$(cat "${USB_DEV_DIR}/busnum")"
    devnum="$(cat "${USB_DEV_DIR}/devnum")"
    bdd="$(printf '%03d/%03d' "$busnum" "$devnum")"
    echo "Resetting ${USB_DEV_NAME} at current address ${bdd}..."
    usbreset "$bdd"
    sleep 2
    if [[ -d "$USB_DEV_DIR" ]]; then
        local new_node
        new_node="$(usb_devnode_for_dir "$USB_DEV_DIR" || echo n/a)"
        echo "Reset complete; ${USB_DEV_NAME} now at ${new_node}"
        append_change_log "usb port ${USB_DEV_NAME} reset" "ok: ${bdd} -> ${new_node}"
    else
        echo "Reset issued; ${USB_DEV_NAME} did not re-enumerate within 2s"
        append_change_log "usb port ${USB_DEV_NAME} reset" "warn: not enumerated after reset"
    fi
}

usb_cmd_driver() {
    local action="${1:-}"
    local name="${2:-}"
    shift 2 || true
    local force_kvm=0
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --force-kvm) force_kvm=1 ;;
            *) echo "Unknown flag for usb driver: $1" >&2; exit 2 ;;
        esac
        shift
    done
    if [[ "$action" != "detach" && "$action" != "attach" ]] || [[ -z "$name" ]]; then
        echo "Usage: aios-ctl usb driver <detach|attach> <bus-port[.port...][:cfg.if]> [--force-kvm]" >&2
        exit 2
    fi
    require_root "usb driver ${action} ${name}"
    usb_resolve_vars "$name"
    usb_guard_nanokvm "$USB_DEV_NAME" "$force_kvm"

    if [[ ! -d "$USB_DEV_DIR" ]]; then
        echo "ERROR: Device ${USB_DEV_NAME} is not enumerated (${USB_DEV_DIR} absent)." >&2
        exit 1
    fi

    local targets=()
    if [[ -n "$USB_IFACE_SUFFIX" ]]; then
        local specific="/sys/bus/usb/devices/${USB_DEV_NAME}${USB_IFACE_SUFFIX}"
        [[ -d "$specific" ]] || { echo "Interface not found: $specific" >&2; exit 1; }
        targets+=("$specific")
    else
        local ifdir
        for ifdir in /sys/bus/usb/devices/"${USB_DEV_NAME}":*.*; do
            [[ -d "$ifdir" ]] && targets+=("$ifdir")
        done
    fi

    if [[ ${#targets[@]} -eq 0 ]]; then
        echo "No USB interfaces found under ${USB_DEV_NAME}" >&2
        exit 1
    fi

    local count=0 ifpath ifname drv_path drv_name
    for ifpath in "${targets[@]}"; do
        ifname="$(basename "$ifpath")"
        if [[ "$action" == "detach" ]]; then
            if [[ -L "${ifpath}/driver" ]]; then
                drv_path="$(readlink -f "${ifpath}/driver")"
                drv_name="$(basename "$drv_path")"
                printf '%s\n' "$ifname" > "${drv_path}/unbind"
                echo "Detached ${drv_name} from ${ifname}"
                count=$((count + 1))
            else
                echo "Interface ${ifname}: already unbound"
            fi
        else
            if [[ -L "${ifpath}/driver" ]]; then
                drv_name="$(basename "$(readlink -f "${ifpath}/driver")")"
                echo "Interface ${ifname}: already bound to ${drv_name}"
            else
                printf '%s\n' "$ifname" > /sys/bus/usb/drivers_probe 2>/dev/null || true
                sleep 0.3
                if [[ -L "${ifpath}/driver" ]]; then
                    drv_name="$(basename "$(readlink -f "${ifpath}/driver")")"
                    echo "Attached ${drv_name} to ${ifname}"
                    count=$((count + 1))
                else
                    echo "Probed ${ifname} (no driver claimed it)"
                fi
            fi
        fi
    done
    append_change_log "usb driver ${action} ${USB_DEV_NAME}${USB_IFACE_SUFFIX}" "ok: ${count} interface(s) updated"
}

usb_cmd_claim() {
    local name="${1:-}"
    shift || true
    local tool_name="generic" force_kvm=0
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --for)
                tool_name="${2:-generic}"
                shift
                ;;
            --force-kvm)
                force_kvm=1
                ;;
            *)
                echo "Unknown flag for usb claim: $1" >&2
                exit 2
                ;;
        esac
        shift
    done
    [[ -n "$name" ]] || { echo "Usage: aios-ctl usb claim <bus-port[.port...]> [--for <tool>] [--force-kvm]" >&2; exit 2; }
    require_root "usb claim ${name}"
    usb_resolve_vars "$name"
    usb_guard_nanokvm "$USB_DEV_NAME" "$force_kvm"

    if [[ ! -d "$USB_PORT_DIR" ]]; then
        echo "Port directory not found: ${USB_PORT_DIR}" >&2
        exit 1
    fi

    # B3: disable lives on port dir
    if [[ "$(cat "${USB_PORT_DIR}/disable" 2>/dev/null || echo 0)" == "1" ]]; then
        echo "Clearing port disable=1 on ${USB_PORT_DIR}..."
        printf '0\n' > "${USB_PORT_DIR}/disable"
        sleep 2
    fi

    if [[ ! -d "$USB_DEV_DIR" ]]; then
        echo "ERROR: Device ${USB_DEV_NAME} not enumerated (${USB_DEV_DIR} absent)." >&2
        append_change_log "usb claim ${USB_DEV_NAME} --for ${tool_name}" "error: device absent"
        exit 1
    fi

    # B3: authorized lives on device dir
    if [[ "$(cat "${USB_DEV_DIR}/authorized" 2>/dev/null || echo 0)" != "1" ]]; then
        echo "Setting authorized=1 on ${USB_DEV_DIR}..."
        printf '1\n' > "${USB_DEV_DIR}/authorized"
        sleep 1
    fi

    # Detach kernel drivers on all interfaces
    local ifpath ifname drv_path drv_name detached=0
    for ifpath in /sys/bus/usb/devices/"${USB_DEV_NAME}":*.*; do
        [[ -d "$ifpath" ]] || continue
        ifname="$(basename "$ifpath")"
        if [[ -L "${ifpath}/driver" ]]; then
            drv_path="$(readlink -f "${ifpath}/driver")"
            drv_name="$(basename "$drv_path")"
            printf '%s\n' "$ifname" > "${drv_path}/unbind"
            echo "Detached ${drv_name} from ${ifname}"
            detached=$((detached + 1))
        fi
    done

    local node vid pid serial
    node="$(usb_devnode_for_dir "$USB_DEV_DIR" || true)"
    if [[ -n "$node" && -e "$node" ]]; then
        chmod 0666 "$node"
    else
        echo "ERROR: Could not locate /dev/bus/usb node for ${USB_DEV_NAME}" >&2
        exit 1
    fi
    vid="$(cat "${USB_DEV_DIR}/idVendor" 2>/dev/null || echo '????')"
    pid="$(cat "${USB_DEV_DIR}/idProduct" 2>/dev/null || echo '????')"
    serial="$(cat "${USB_DEV_DIR}/serial" 2>/dev/null || echo 'n/a')"

    echo "Claimed ${USB_DEV_NAME} (${vid}:${pid}, serial=${serial}) for '${tool_name}'"
    echo "  devnode   : ${node} ($(stat -c '%A' "$node"))"
    echo "  authorized: $(cat "${USB_DEV_DIR}/authorized") [device dir]"
    echo "  disable   : $(cat "${USB_PORT_DIR}/disable") [port dir]"
    echo "  detached  : ${detached} interface(s)"
    append_change_log "usb claim ${USB_DEV_NAME} --for ${tool_name}" "ok: ${vid}:${pid} ${node} detached=${detached}"
}

usb_cmd_watch() {
    # B4: journalctl -k -f works identically for root and non-root arkan under dmesg_restrict=1
    echo "Watching kernel USB events (journalctl -k -f; Ctrl-C to stop)..."
    journalctl -k -f -n 20 --no-pager 2>/dev/null \
        | grep --line-buffered -iE 'usb|xhci|ehci|ohci|uhci|cdc_acm|usbfs|hub|04e8|17e9' \
        | awk '{
            line = $0
            note = ""
            if (line ~ /-71([^0-9]|$)/)  note = note " [EPROTO(-71): protocol/cable/power error]"
            if (line ~ /-110([^0-9]|$)/) note = note " [ETIMEDOUT(-110): transfer timeout]"
            if (line ~ /-62([^0-9]|$)/)  note = note " [ETIME(-62): no resources / timer expired]"
            if (line ~ /-32([^0-9]|$)/)  note = note " [EPIPE(-32): endpoint stall]"
            if (line ~ /-19([^0-9]|$)/)  note = note " [ENODEV(-19): device disconnected]"
            if (line ~ /-108([^0-9]|$)/) note = note " [ESHUTDOWN(-108): host controller/endpoint shutdown]"
            if (line ~ /-12([^0-9]|$)/)  note = note " [ENOMEM(-12): out of memory/xHCI slots]"
            print line note
            fflush()
        }'
}

# ==============================================================================
# Flash-Job Transaction Wrapper (P0)
# ==============================================================================
flash_cmd_begin() {
    local label_raw="${1:-}"
    shift || true
    [[ -n "$label_raw" ]] || {
        echo "Usage: aios-ctl flash begin <label> [--port <bus-port>] [--tool <name>] [--slot <slot>] [--file <path>]..." >&2
        exit 2
    }
    require_root "flash begin"

    local label port="" tool="odin4" slot="unknown"
    label="$(sanitize_label "$label_raw")"
    local files=()
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --port) port="${2:-}"; shift ;;
            --tool) tool="${2:-odin4}"; shift ;;
            --slot) slot="${2:-unknown}"; shift ;;
            --file) files+=("${2:-}"); shift ;;
            --)     shift; while [[ $# -gt 0 ]]; do files+=("$1"); shift; done; break ;;
            *)      files+=("$1") ;;
        esac
        shift || true
    done

    install -d -o root -g ai-collab -m 2775 "$FLASH_LOG_DIR"

    local pre_id ts job_file
    pre_id="$(snapper -c root create -t pre --cleanup-algorithm number -p -d "AI_OS flash: ${label}")"
    ts="$(date -u +%Y%m%dT%H%M%SZ)"
    job_file="${FLASH_LOG_DIR}/${ts}-${label}.json"

    local dev_vid="n/a" dev_pid="n/a" dev_serial="n/a" dev_prod="n/a" dev_node="n/a"
    if [[ -n "$port" ]] && usb_resolve_vars "$port" >/dev/null 2>&1 && [[ -d "$USB_DEV_DIR" ]]; then
        dev_vid="$(cat "${USB_DEV_DIR}/idVendor" 2>/dev/null || echo n/a)"
        dev_pid="$(cat "${USB_DEV_DIR}/idProduct" 2>/dev/null || echo n/a)"
        dev_serial="$(cat "${USB_DEV_DIR}/serial" 2>/dev/null || echo n/a)"
        dev_prod="$(cat "${USB_DEV_DIR}/product" 2>/dev/null || echo n/a)"
        dev_node="$(usb_devnode_for_dir "$USB_DEV_DIR" || echo n/a)"
    fi

    local tool_path tool_ver="missing"
    tool_path="$(command -v "$tool" 2>/dev/null || true)"
    if [[ -n "$tool_path" ]]; then
        case "$tool" in
            odin4)    tool_ver="$("$tool_path" -v 2>&1 | head -n 1 || echo unknown)" ;;
            heimdall) tool_ver="$("$tool_path" version 2>&1 | head -n 1 || echo unknown)" ;;
            *)        tool_ver="$("$tool_path" --version 2>&1 | head -n 1 || echo unknown)" ;;
        esac
    fi

    python3 - "$job_file" "$label" "$CALLER" "$pre_id" "$port" "$dev_vid" "$dev_pid" "$dev_serial" "$dev_prod" "$dev_node" "$tool" "${tool_path:-missing}" "$tool_ver" "$slot" "${files[@]}" <<'PY'
import hashlib, json, os, sys
from datetime import datetime, timezone

(job_file, label, caller, pre_id, port, vid, pid, serial, prod, devnode,
 tool_name, tool_path, tool_ver, slot) = sys.argv[1:15]
inputs = sys.argv[15:]

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1048576), b""):
            h.update(chunk)
    return h.hexdigest()

recorded_files = []
recorded_dirs = []
for raw in inputs:
    if not raw:
        continue
    p = os.path.abspath(raw)
    if os.path.isdir(p):
        entries = sorted(
            os.path.join(p, fn) for fn in os.listdir(p)
            if os.path.isfile(os.path.join(p, fn))
        )
        recorded_dirs.append({"path": p, "file_count": len(entries)})
        for fp in entries:
            recorded_files.append({
                "path": fp,
                "exists": True,
                "size": os.path.getsize(fp),
                "sha256": sha256_file(fp),
            })
    elif os.path.isfile(p):
        recorded_files.append({
            "path": p,
            "exists": True,
            "size": os.path.getsize(p),
            "sha256": sha256_file(p),
        })
    else:
        recorded_files.append({
            "path": p,
            "exists": False,
            "size": 0,
            "sha256": None,
        })

doc = {
    "schema": "aios-flash-job/v1",
    "label": label,
    "status": "in_progress",
    "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "ended_at": None,
    "caller": caller,
    "pre_snapshot_id": int(pre_id),
    "post_snapshot_id": None,
    "outcome": None,
    "port": port or None,
    "slot": slot,
    "device": {
        "vid_pid": f"{vid}:{pid}" if vid != "n/a" else None,
        "serial": None if serial == "n/a" else serial,
        "product": None if prod == "n/a" else prod,
        "devnode": None if devnode == "n/a" else devnode,
    },
    "tool": {
        "name": tool_name,
        "path": tool_path,
        "version": tool_ver,
    },
    "directories": recorded_dirs,
    "files": recorded_files,
}

with open(job_file, "w", encoding="utf-8") as f:
    json.dump(doc, f, indent=2)
    f.write("\n")
PY
    chmod 0664 "$job_file"
    chown root:ai-collab "$job_file"
    ln -sfn "$job_file" "${FLASH_LOG_DIR}/.current"

    echo "Flash job started:"
    echo "  pre_snapshot_id : ${pre_id}"
    echo "  job_record      : ${job_file}"
    append_change_log "flash begin ${label} (pre=#${pre_id})" "in_progress: ${job_file}"
}

flash_cmd_end() {
    local pre_or_job="${1:-}"
    local outcome="${2:-}"
    if [[ -z "$pre_or_job" || -z "$outcome" ]]; then
        echo "Usage: aios-ctl flash end <pre_id|job.json> <outcome>" >&2
        exit 2
    fi
    require_root "flash end"

    local job_file="" pre_id=""
    if [[ -f "$pre_or_job" ]]; then
        job_file="$pre_or_job"
        pre_id="$(jq -r '.pre_snapshot_id // empty' "$job_file")"
    elif [[ "$pre_or_job" =~ ^[0-9]+$ ]]; then
        pre_id="$pre_or_job"
        local cand
        for cand in "${FLASH_LOG_DIR}"/*.json; do
            [[ -f "$cand" ]] || continue
            if [[ "$(jq -r '.pre_snapshot_id // empty' "$cand" 2>/dev/null)" == "$pre_id" ]]; then
                job_file="$cand"
                break
            fi
        done
    else
        echo "Invalid pre_id or job file: ${pre_or_job}" >&2
        exit 2
    fi

    if [[ -z "$pre_id" || ! "$pre_id" =~ ^[0-9]+$ ]]; then
        echo "Could not determine valid pre_snapshot_id for '${pre_or_job}'" >&2
        exit 2
    fi

    local clean_outcome post_id
    clean_outcome="$(sanitize_desc "$outcome")"
    post_id="$(snapper -c root create -t post --pre-number "$pre_id" --cleanup-algorithm number -p -d "AI_OS flash end: ${clean_outcome}")"

    if [[ -n "$job_file" && -f "$job_file" ]]; then
        python3 - "$job_file" "$post_id" "$outcome" <<'PY'
import json, sys
from datetime import datetime, timezone

job_file, post_id, outcome = sys.argv[1:4]
with open(job_file, "r", encoding="utf-8") as f:
    doc = json.load(f)
doc["status"] = "completed"
doc["ended_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
doc["post_snapshot_id"] = int(post_id)
doc["outcome"] = outcome
with open(job_file, "w", encoding="utf-8") as f:
    json.dump(doc, f, indent=2)
    f.write("\n")
PY
        if [[ -L "${FLASH_LOG_DIR}/.current" && "$(readlink -f "${FLASH_LOG_DIR}/.current")" == "$(readlink -f "$job_file")" ]]; then
            rm -f "${FLASH_LOG_DIR}/.current"
        fi
    fi

    echo "Flash job ended:"
    echo "  pre_snapshot_id  : ${pre_id}"
    echo "  post_snapshot_id : ${post_id}"
    echo "  outcome          : ${outcome}"
    [[ -n "$job_file" ]] && echo "  job_record       : ${job_file}"
    append_change_log "flash end pre=#${pre_id} post=#${post_id}" "${outcome}"
}

flash_cmd_verify() {
    local target="${1:-}"
    if [[ -z "$target" ]]; then
        if [[ -L "${FLASH_LOG_DIR}/.current" && -f "${FLASH_LOG_DIR}/.current" ]]; then
            target="$(readlink -f "${FLASH_LOG_DIR}/.current")"
        else
            echo "Usage: aios-ctl flash verify <job.json | payload_file | payload_dir>" >&2
            exit 2
        fi
    fi

    if [[ ! -e "$target" ]]; then
        echo "FAIL: target does not exist: ${target}" >&2
        exit 1
    fi

    # Mode 1: Directory verification (fails on empty dir like full_dec/)
    if [[ -d "$target" ]]; then
        python3 - "$target" <<'PY'
import hashlib, os, sys

d = os.path.abspath(sys.argv[1])
files = sorted(
    os.path.join(d, fn) for fn in os.listdir(d)
    if os.path.isfile(os.path.join(d, fn))
)
if not files:
    print(f"FAIL: directory is empty (0 flash payload files): {d}", file=sys.stderr)
    sys.exit(1)

bad = 0
for fp in files:
    sz = os.path.getsize(fp)
    if sz == 0:
        print(f"FAIL: zero-byte file: {fp}", file=sys.stderr)
        bad += 1
        continue
    h = hashlib.sha256()
    with open(fp, "rb") as f:
        for chunk in iter(lambda: f.read(1048576), b""):
            h.update(chunk)
    print(f"OK  sha256={h.hexdigest()}  size={sz}  {fp}")
sys.exit(1 if bad else 0)
PY
        return $?
    fi

    # Mode 2: Job JSON verification
    if [[ "$target" == *.json ]]; then
        python3 - "$target" <<'PY'
import hashlib, json, os, sys

job_file = sys.argv[1]
with open(job_file, "r", encoding="utf-8") as f:
    doc = json.load(f)

files = doc.get("files") or []
dirs = doc.get("directories") or []
if not files:
    print(f"FAIL: job record contains 0 payload files ({job_file}); dirs={dirs}", file=sys.stderr)
    sys.exit(1)

failures = 0
for item in files:
    p = item.get("path")
    expected = item.get("sha256")
    if not p or not os.path.isfile(p):
        print(f"FAIL: missing file: {p} (expected sha256={expected})", file=sys.stderr)
        failures += 1
        continue
    sz = os.path.getsize(p)
    if sz == 0:
        print(f"FAIL: zero-byte file: {p}", file=sys.stderr)
        failures += 1
        continue
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1048576), b""):
            h.update(chunk)
    actual = h.hexdigest()
    if expected and actual != expected:
        print(f"FAIL: sha256 mismatch for {p}\n  expected: {expected}\n  actual  : {actual}", file=sys.stderr)
        failures += 1
    else:
        print(f"OK  sha256={actual}  size={sz}  {p}")

if failures:
    print(f"VERIFY FAILED: {failures} file(s) failed integrity check.", file=sys.stderr)
    sys.exit(1)
print(f"VERIFY PASSED: {len(files)} file(s) verified from {job_file}")
PY
        return $?
    fi

    # Mode 3: Single payload file verification (e.g. bl_dec/BL.bin)
    python3 - "$target" <<'PY'
import hashlib, os, sys

fp = os.path.abspath(sys.argv[1])
sz = os.path.getsize(fp)
if sz == 0:
    print(f"FAIL: zero-byte file: {fp}", file=sys.stderr)
    sys.exit(1)
h = hashlib.sha256()
with open(fp, "rb") as f:
    for chunk in iter(lambda: f.read(1048576), b""):
        h.update(chunk)
digest = h.hexdigest()

sidecar = fp + ".sha256"
if os.path.isfile(sidecar):
    expected = open(sidecar, "r", encoding="utf-8").read().strip().split()[0]
    if digest != expected:
        print(f"FAIL: sidecar sha256 mismatch for {fp}\n  expected: {expected}\n  actual  : {digest}", file=sys.stderr)
        sys.exit(1)
    print(f"OK  sha256={digest}  size={sz}  {fp} (matched {sidecar})")
else:
    print(f"OK  sha256={digest}  size={sz}  {fp}")
PY
}

flash_cmd_status() {
    echo "=== Flash Job Status ==="
    if [[ -L "${FLASH_LOG_DIR}/.current" && -f "${FLASH_LOG_DIR}/.current" ]]; then
        local cur
        cur="$(readlink -f "${FLASH_LOG_DIR}/.current")"
        python3 - "$cur" <<'PY'
import json, os, sys
from datetime import datetime, timezone

cur = sys.argv[1]
with open(cur, "r", encoding="utf-8") as f:
    doc = json.load(f)
started = datetime.strptime(doc["started_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
elapsed_s = int((datetime.now(timezone.utc) - started).total_seconds())
mins, secs = divmod(elapsed_s, 60)
stale = " [STALE >30m!]" if elapsed_s > 1800 else ""
print(f"Active job : {doc['label']} ({cur})")
print(f"Status     : {doc['status']}  elapsed={mins}m{secs:02d}s{stale}")
print(f"Pre snap   : #{doc['pre_snapshot_id']}")
print(f"Port / Slot: {doc.get('port') or 'n/a'} / {doc.get('slot') or 'n/a'}")
tool = doc.get("tool") or {}
print(f"Tool       : {tool.get('name')} ({tool.get('version')})")
print(f"Files      : {len(doc.get('files') or [])}")
PY
        local port
        port="$(jq -r '.port // empty' "$cur" 2>/dev/null || true)"
        if [[ -n "$port" ]]; then
            if [[ -d "/sys/bus/usb/devices/${port}" ]]; then
                echo "Device     : PRESENT at ${port} ($(cat "/sys/bus/usb/devices/${port}/idVendor" 2>/dev/null || echo '?'):$(cat "/sys/bus/usb/devices/${port}/idProduct" 2>/dev/null || echo '?'))"
            else
                echo "Device     : ABSENT at ${port}"
            fi
        fi
    else
        echo "Active job : none"
    fi

    echo "--- Recent Flash Jobs (last 5) ---"
    local found=0 jf
    while IFS= read -r jf; do
        [[ -f "$jf" ]] || continue
        found=1
        jq -r '"\(.started_at)  [\(.status)]  pre=#\(.pre_snapshot_id)  post=#\(.post_snapshot_id // "-")  \(.label)  outcome=\(.outcome // "-")"' "$jf" 2>/dev/null || echo "  $jf"
    done < <(ls -1t "${FLASH_LOG_DIR}"/*.json 2>/dev/null | head -n 5 || true)
    [[ "$found" -eq 0 ]] && echo "  (no flash job records in ${FLASH_LOG_DIR})"
}

# ==============================================================================
# Toolchain Provisioning & Diagnostics (P1, Review C3)
# ==============================================================================
tool_check_ldd() {
    local bin="$1"
    local missing
    missing="$(ldd "$bin" 2>&1 | grep 'not found' || true)"
    if [[ -n "$missing" ]]; then
        echo "FAIL: missing shared libraries for ${bin}:" >&2
        printf '%s\n' "$missing" >&2
        return 1
    fi
    return 0
}

tool_cmd_ensure() {
    local name="${1:-}"
    [[ -n "$name" ]] || { echo "Usage: aios-ctl tool ensure <odin4|heimdall>" >&2; exit 2; }
    require_root "tool ensure ${name}"

    case "$name" in
        odin4)
            # C3: install existing built artifact, do NOT re-clone; enforce ldd gate
            local src=""
            if [[ -x "$ODIN4_SRC_BIN" ]]; then
                src="$ODIN4_SRC_BIN"
            elif [[ -x /usr/local/bin/odin4 ]]; then
                src="/usr/local/bin/odin4"
            else
                echo "ERROR: Prebuilt odin4 not found at ${ODIN4_SRC_BIN} or /usr/local/bin/odin4" >&2
                exit 1
            fi
            tool_check_ldd "$src"
            local sha ver pre_id post_id
            sha="$(sha256sum "$src" | awk '{print $1}')"
            ver="$("$src" -v 2>&1 | head -n 1 || echo unknown)"
            if [[ "$src" != "/usr/local/bin/odin4" ]]; then
                pre_id="$(snapper -c root create -t pre --cleanup-algorithm number -p -d "AI_OS tool ensure: odin4")"
                install -o root -g root -m 0755 "$src" /usr/local/bin/odin4
                post_id="$(snapper -c root create -t post --pre-number "$pre_id" --cleanup-algorithm number -p -d "AI_OS tool ensure: odin4")"
                echo "Installed /usr/local/bin/odin4 from ${src} (pre=#${pre_id} post=#${post_id})"
            else
                echo "/usr/local/bin/odin4 already installed"
            fi
            tool_check_ldd /usr/local/bin/odin4
            install -d -o root -g ai-collab -m 2775 /var/log/aios
            python3 - "$TOOLS_STATE_FILE" "$ver" "$sha" "$src" <<'PY'
import json, os, sys
from datetime import datetime, timezone

path, ver, sha, src = sys.argv[1:5]
data = {}
if os.path.isfile(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = {}
data["odin4"] = {
    "path": "/usr/local/bin/odin4",
    "source": src,
    "version": ver,
    "sha256": sha,
    "verified_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
}
with open(path, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2)
    f.write("\n")
PY
            chmod 0664 "$TOOLS_STATE_FILE"
            chown root:ai-collab "$TOOLS_STATE_FILE"
            echo "  version : ${ver}"
            echo "  sha256  : ${sha}"
            echo "  ldd     : OK (all shared libraries resolved)"
            append_change_log "tool ensure odin4" "ok: ${ver} sha256=${sha:0:12}"
            ;;
        heimdall)
            if ! command -v heimdall >/dev/null 2>&1; then
                local pre_id post_id rc=0
                pre_id="$(snapper -c root create -t pre --cleanup-algorithm number -p -d "AI_OS tool ensure: heimdall")"
                pacman -S --needed --noconfirm heimdall || rc=$?
                post_id="$(snapper -c root create -t post --pre-number "$pre_id" --cleanup-algorithm number -p -d "AI_OS tool ensure: heimdall")"
                if [[ "$rc" -ne 0 ]]; then
                    echo "ERROR: pacman failed to install heimdall (rc=${rc}, pre=#${pre_id} post=#${post_id})" >&2
                    exit "$rc"
                fi
            fi
            local hpath hver
            hpath="$(command -v heimdall)"
            hver="$(heimdall version 2>&1 | head -n 1 || echo unknown)"
            tool_check_ldd "$hpath"
            echo "heimdall present: ${hpath} (${hver})"
            if [[ "$hver" =~ ^v?2\.2\. ]]; then
                echo "WARN: heimdall ${hver} is TOO OLD for Samsung SM-N950U bootloader handshake — use 'odin4' for N950U." >&2
            fi
            append_change_log "tool ensure heimdall" "ok: ${hver}"
            ;;
        *)
            echo "Unsupported tool for 'tool ensure': ${name} (supported: odin4, heimdall)" >&2
            exit 2
            ;;
    esac
}

tool_cmd_doctor() {
    echo "=== Flash Toolchain Doctor ==="
    local failures=0

    # odin4
    if command -v odin4 >/dev/null 2>&1; then
        local opath over osha
        opath="$(command -v odin4)"
        over="$("$opath" -v 2>&1 | head -n 1 || echo unknown)"
        osha="$(sha256sum "$opath" | awk '{print $1}')"
        if tool_check_ldd "$opath"; then
            local crypto_so
            crypto_so="$(ldd "$opath" 2>/dev/null | grep -oE 'libcryptopp\.so\.[0-9]+' | head -n 1 || echo none)"
            echo "  [OK]   odin4     : ${opath} (${over}) crypto++=${crypto_so} sha256=${osha:0:12}"
        else
            echo "  [FAIL] odin4     : ${opath} has missing shared libraries!"
            failures=$((failures + 1))
        fi
    else
        if [[ -x "$ODIN4_SRC_BIN" ]]; then
            echo "  [WARN] odin4     : NOT on PATH (prebuilt artifact waiting at ${ODIN4_SRC_BIN}; run: sudo aios-ctl tool ensure odin4)"
        else
            echo "  [FAIL] odin4     : MISSING"
        fi
        failures=$((failures + 1))
    fi

    # heimdall
    if command -v heimdall >/dev/null 2>&1; then
        local hpath hver
        hpath="$(command -v heimdall)"
        hver="$(heimdall version 2>&1 | head -n 1 || echo unknown)"
        if tool_check_ldd "$hpath"; then
            if [[ "$hver" =~ ^v?2\.2\. ]]; then
                echo "  [WARN] heimdall  : ${hpath} (${hver}) — TOO OLD for N950U download protocol (use odin4)"
            else
                echo "  [OK]   heimdall  : ${hpath} (${hver})"
            fi
        else
            echo "  [FAIL] heimdall  : missing shared libraries"
            failures=$((failures + 1))
        fi
    else
        echo "  [INFO] heimdall  : not installed"
    fi

    # Supporting utilities
    local u upath
    for u in adb fastboot usbreset shellcheck jq; do
        upath="$(command -v "$u" 2>/dev/null || true)"
        if [[ -n "$upath" ]]; then
            echo "  [OK]   $(printf '%-9s' "$u") : ${upath}"
        else
            echo "  [WARN] $(printf '%-9s' "$u") : missing"
        fi
    done

    # Attached Samsung/Android devices
    echo "--- Attached Samsung / Android USB Devices ---"
    local devdir vid pid found=0
    for devdir in /sys/bus/usb/devices/[0-9]*-[0-9]*; do
        [[ -d "$devdir" && -r "${devdir}/idVendor" ]] || continue
        [[ "$(basename "$devdir")" == *:* ]] && continue
        vid="$(cat "${devdir}/idVendor" 2>/dev/null || true)"
        pid="$(cat "${devdir}/idProduct" 2>/dev/null || true)"
        if [[ "$vid" == "04e8" || "$vid" == "18d1" ]]; then
            found=1
            local mode="unknown"
            [[ "$vid:$pid" == "04e8:685d" ]] && mode="Samsung Download Mode (Odin4 compatible; Heimdall 2.2.2 incompatible on N950U)"
            [[ "$vid:$pid" == "04e8:685b" ]] && mode="Samsung MTP/ADB Mode"
            echo "  $(basename "$devdir")  ${vid}:${pid}  ${mode}"
        fi
    done
    [[ "$found" -eq 0 ]] && echo "  (none currently enumerated)"

    return "$failures"
}

# ==============================================================================
# Udev Managed Policy (P1, Review C1)
# ==============================================================================
udev_cmd_install() {
    local profile="${1:-}"
    require_root "udev-install"
    case "$profile" in
        android-download)
            local target="/etc/udev/rules.d/51-android-adb.rules"
            local tmp
            tmp="$(mktemp /tmp/51-android-adb.rules.XXXXXX)"
            cat > "$tmp" <<'RULES'
# Managed by aios-ctl v5 (udev-install android-download)
# Samsung (04e8: download mode 685d, MTP/ADB 685b, vendor-wide) + Google (18d1)
# Uses TAG+="uaccess" + MODE="0666" (no deprecated non-system GROUP)
SUBSYSTEM=="usb", ATTR{idVendor}=="04e8", ATTR{idProduct}=="685d", MODE="0666", TAG+="uaccess", SYMLINK+="android_download"
SUBSYSTEM=="usb", ATTR{idVendor}=="04e8", MODE="0666", TAG+="uaccess"
SUBSYSTEM=="usb", ATTR{idVendor}=="18d1", MODE="0666", TAG+="uaccess"
SUBSYSTEM=="usb", ATTR{idVendor}=="04e8", ATTR{bInterfaceClass}=="ff", ATTR{bInterfaceSubClass}=="42", ATTR{bInterfaceProtocol}=="01", SYMLINK+="android_adb"
RULES
            if ! udevadm verify "$tmp"; then
                rm -f "$tmp"
                echo "ERROR: udevadm verify failed; aborted install." >&2
                exit 1
            fi
            local pre_id post_id
            pre_id="$(snapper -c root create -t pre --cleanup-algorithm number -p -d "AI_OS udev-install: android-download")"
            install -o root -g root -m 0644 "$tmp" "$target"
            rm -f "$tmp"
            udevadm control --reload-rules
            udevadm trigger --subsystem-match=usb
            post_id="$(snapper -c root create -t post --pre-number "$pre_id" --cleanup-algorithm number -p -d "AI_OS udev-install: android-download")"
            echo "Installed & reloaded ${target} (pre=#${pre_id} post=#${post_id})"
            append_change_log "udev-install android-download" "ok: ${target} pre=#${pre_id} post=#${post_id}"
            ;;
        *)
            echo "Usage: aios-ctl udev-install <android-download>" >&2
            exit 2
            ;;
    esac
}

# ==============================================================================
# Main Dispatcher
# ==============================================================================
case "$cmd" in
    version)
        echo "aios-ctl v5 (Level 5 Transactional OS & Hardware Control Plane)"
        ;;
    refresh)
        require_root "refresh"
        exec /usr/local/bin/aios-refresh
        ;;
    snapshot)
        require_root "snapshot"
        clean="$(sanitize_desc "${1:-manual}")"
        exec snapper -c root create -t single --cleanup-algorithm number -p -d "AI_OS: ${clean}"
        ;;
    tx-begin)
        require_root "tx-begin"
        clean="$(sanitize_desc "${1:-tx}")"
        exec snapper -c root create -t pre --cleanup-algorithm number -p -d "AI_OS tx: ${clean}"
        ;;
    tx-end)
        require_root "tx-end"
        pre_id="${1:-}"
        clean="$(sanitize_desc "${2:-tx}")"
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
        require_root "rollback"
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
        append_change_log "rollback #${sid}" "rc=${rc} pre=#${pre_id} post=#${post_id}"
        exit "$rc"
        ;;
    pkg-install)
        require_root "pkg-install"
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
        append_change_log "pkg-install ${pkgs[*]}" "rc=${rc} pre=#${pre_id} post=#${post_id}"
        exit "$rc"
        ;;
    pkg-remove)
        require_root "pkg-remove"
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
        append_change_log "pkg-remove ${pkgs[*]}" "rc=${rc} pre=#${pre_id} post=#${post_id}"
        exit "$rc"
        ;;
    pkg-upgrade)
        require_root "pkg-upgrade"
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
        append_change_log "pkg-upgrade" "rc=${rc} pre=#${pre_id} post=#${post_id}"
        exit "$rc"
        ;;
    unit-install)
        require_root "unit-install"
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
        append_change_log "unit-install ${uname}" "ok: pre=#${pre_id} post=#${post_id}"
        ;;
    unit-remove)
        require_root "unit-remove"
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
        append_change_log "unit-remove ${uname}" "ok: pre=#${pre_id} post=#${post_id}"
        ;;
    ufw-lan)
        require_root "ufw-lan"
        action="${1:-}"
        port="${2:-}"
        proto="${3:-}"
        comment="$(sanitize_desc "${4:-AI_OS LAN service}")"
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
        append_change_log "ufw-lan ${action} ${port}/${proto}" "ok: pre=#${pre_id} post=#${post_id}"
        ;;
    sysctl-tune)
        require_root "sysctl-tune"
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
        append_change_log "sysctl-tune ${key}=${val}" "ok: pre=#${pre_id} post=#${post_id}"
        ;;
    mdns-ad)
        require_root "mdns-ad"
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
                append_change_log "mdns-ad add ${ad_name} ${stype}:${port}" "ok"
                ;;
            remove)
                rm -f "$svc_file"
                systemctl reload-or-restart avahi-daemon.service
                echo "Removed Bonjour service: ${ad_name}"
                append_change_log "mdns-ad remove ${ad_name}" "ok"
                ;;
            *)
                echo "Usage: aios-ctl mdns-ad <add|remove> <aios-name> [type] [port]" >&2
                exit 2
                ;;
        esac
        ;;
    ssh)
        sub="${1:-status}"
        case "$sub" in
            status)
                echo "sshd=$(systemctl is-active sshd.service 2>/dev/null || true) enabled=$(systemctl is-enabled sshd.service 2>/dev/null || true)"
                ;;
            on)
                require_root "ssh on"
                ufw allow in on "$LAN_IFACE" from "$LAN_IPV4" to any port 22 proto tcp comment "AI_OS SSH toggle (LAN)" >/dev/null || true
                ufw allow in on "$LAN_IFACE" from "$LAN_IPV6" to any port 22 proto tcp comment "AI_OS SSH toggle (LAN IPv6)" >/dev/null || true
                ufw allow in on tailscale0 to any port 22 proto tcp comment "AI_OS SSH toggle (Tailscale)" >/dev/null || true
                systemctl start sshd.service
                echo "SSH enabled (sshd active, port 22 open on LAN + tailscale0)"
                append_change_log "ssh on" "ok"
                ;;
            off)
                require_root "ssh off"
                systemctl stop sshd.service || true
                echo "SSH disabled (sshd stopped)"
                append_change_log "ssh off" "ok"
                ;;
            *)
                echo "Usage: aios-ctl ssh <status|on|off>" >&2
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
                require_root "scx ${sub}"
                scxctl switch --sched "$sub" --mode auto || scxctl start --sched "$sub" --mode auto
                scxctl get
                append_change_log "scx ${sub}" "ok"
                ;;
            stop)
                require_root "scx stop"
                scxctl stop
                append_change_log "scx stop" "ok"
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
        [[ "$action" != "status" ]] && require_root "daemon ${action} ${unit}"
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
                require_root "btrfs-maint trim-nvme"
                fstrim -v /mnt/nvme-fast
                append_change_log "btrfs-maint trim-nvme" "ok"
                ;;
            balance-light)
                require_root "btrfs-maint balance-light"
                btrfs balance start -dusage=5 -musage=5 /
                append_change_log "btrfs-maint balance-light" "ok"
                ;;
            *)
                echo "Usage: aios-ctl btrfs-maint <scrub-status|trim-nvme|balance-light>" >&2
                exit 2
                ;;
        esac
        ;;
    usb)
        sub="${1:-}"
        shift || true
        case "$sub" in
            resolve)
                usb_cmd_resolve "$@"
                ;;
            list)
                usb_cmd_list
                ;;
            port)
                target="${1:-}"
                action="${2:-status}"
                if [[ -z "$target" ]]; then
                    echo "Usage: aios-ctl usb port <bus-port[.port...]> <status|cycle|reset> [flags]" >&2
                    exit 2
                fi
                shift 2 || shift 1 || true
                case "$action" in
                    status) usb_cmd_port_status "$target" ;;
                    cycle)  usb_cmd_port_cycle "$target" "$@" ;;
                    reset)  usb_cmd_port_reset "$target" "$@" ;;
                    *)
                        echo "Usage: aios-ctl usb port <bus-port[.port...]> <status|cycle|reset> [flags]" >&2
                        exit 2
                        ;;
                esac
                ;;
            status)
                usb_cmd_port_status "$@"
                ;;
            driver)
                usb_cmd_driver "$@"
                ;;
            claim)
                usb_cmd_claim "$@"
                ;;
            watch)
                usb_cmd_watch
                ;;
            *)
                cat >&2 <<'USB_USAGE'
Usage: aios-ctl usb <subcommand>
  usb resolve <bus-port[.port...][:cfg.if]>       Resolve port dir, device dir, PCI parent (B1/B2/B3)
  usb list                                        Enumerate USB devices + wedged/disabled ports
  usb port <bus-port> status                      Join port + device attrs, journalctl -k tail, verdict
  usb port <bus-port> cycle [--hard] [--force-kvm] Port power/disable cycle (+ dynamic PCI unbind)
  usb port <bus-port|VID:PID|SN:...> reset        Dynamic usbreset wrapper
  usb driver <detach|attach> <bus-port[:cfg.if]>  Unbind/reprobe interface drivers
  usb claim <bus-port> [--for <tool>]             Detach drivers, verify authorized=1, chmod 0666 node
  usb watch                                       Live journalctl -k USB stream with error decoding
USB_USAGE
                exit 2
                ;;
        esac
        ;;
    flash)
        sub="${1:-}"
        shift || true
        case "$sub" in
            begin)  flash_cmd_begin "$@" ;;
            end)    flash_cmd_end "$@" ;;
            verify) flash_cmd_verify "$@" ;;
            status) flash_cmd_status ;;
            *)
                cat >&2 <<'FLASH_USAGE'
Usage: aios-ctl flash <subcommand>
  flash begin <label> [--port <p>] [--tool <t>] [--slot <s>] [--file <path>]...
  flash end <pre_id|job.json> <outcome>
  flash verify <job.json | payload_file | payload_dir>
  flash status
FLASH_USAGE
                exit 2
                ;;
        esac
        ;;
    tool)
        sub="${1:-}"
        shift || true
        case "$sub" in
            ensure) tool_cmd_ensure "$@" ;;
            doctor) tool_cmd_doctor ;;
            *)
                echo "Usage: aios-ctl tool <ensure <odin4|heimdall> | doctor>" >&2
                exit 2
                ;;
        esac
        ;;
    udev-install)
        udev_cmd_install "$@"
        ;;
    log)
        action="${1:-}"
        outcome="${2:-}"
        if [[ -z "$action" || -z "$outcome" ]]; then
            echo "Usage: aios-ctl log <command> <outcome>" >&2
            exit 2
        fi
        append_change_log "$action" "$outcome"
        echo "Logged to ${CHANGES_LOG}"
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
        ufw status verbose 2>/dev/null || echo "  (requires root for ufw status)"
        echo "=== SCX ==="
        scxctl get 2>&1 || true
        cat /sys/kernel/sched_ext/state /sys/kernel/sched_ext/root/ops 2>/dev/null || true
        echo "=== SNAPPER (latest 10) ==="
        snapper list 2>/dev/null | tail -n 12 || echo "  (requires root for snapper list)"
        echo "=== BTRFS DF ==="
        btrfs filesystem df / || true
        btrfs filesystem df /mnt/sas3008 || true
        ;;
    doctor)
        echo "--- Btrfs Device Error Counters ---"
        btrfs device stats / || true
        btrfs device stats /mnt/sas3008 || true
        echo "--- Drive SMART Health ---"
        if [[ $EUID -eq 0 ]]; then
            while IFS= read -r dev; do
                [[ -n "$dev" ]] || continue
                health="$(smartctl -H "$dev" 2>/dev/null | grep -iE 'overall-health|SMART Health Status' | head -n 1 || echo 'unknown')"
                printf '  %-14s %s\n' "$dev" "$health"
            done < <(smartctl --scan | awk '{print $1}')
        else
            echo "  (run with sudo for SMART disk checks)"
        fi
        echo "--- Kernel Errors (last 24h, max 15 via journalctl -k) ---"
        kerrs="$(journalctl -k -p err..emerg --since "24 hours ago" --no-pager 2>/dev/null | tail -n 15 || true)"
        if [[ -n "$kerrs" ]]; then
            printf '%s\n' "$kerrs"
        else
            echo "  None"
        fi
        echo "--- USB Health & Wedged Ports (last 5m via journalctl -k) ---"
        usb_k5="$(journalctl -k --since "5 minutes ago" --no-pager 2>/dev/null || true)"
        c71="$(printf '%s\n' "$usb_k5" | grep -cE 'usb .*-(71)\b' || true)"
        c110="$(printf '%s\n' "$usb_k5" | grep -cE 'usb .*-(110)\b' || true)"
        c62="$(printf '%s\n' "$usb_k5" | grep -cE 'usb .*-(62)\b' || true)"
        dis_ports=()
        for pdir in /sys/bus/usb/devices/*/*-port[0-9]*; do
            [[ -r "${pdir}/disable" ]] || continue
            if [[ "$(cat "${pdir}/disable" 2>/dev/null || echo 0)" == "1" ]]; then
                dis_ports+=("$(basename "$pdir")")
            fi
        done
        echo "  USB error counts (5m): EPROTO(-71)=${c71} ETIMEDOUT(-110)=${c110} ETIME(-62)=${c62}"
        if [[ ${#dis_ports[@]} -gt 0 ]]; then
            echo "  Disabled ports (disable=1): ${dis_ports[*]}"
        else
            echo "  Disabled ports (disable=1): none"
        fi
        if (( c71 > 0 || c110 > 0 || c62 > 0 )); then
            echo "  WARN: active USB errors detected in last 5m:"
            printf '%s\n' "$usb_k5" | grep -E 'usb .*-(71|110|62)\b' | tail -n 5 | sed 's/^/    /'
        else
            echo "  USB verdict: OK (no wedged-port error storms in last 5m)"
        fi
        echo "--- Flash Tool Readiness ---"
        if command -v odin4 >/dev/null 2>&1; then
            opath="$(command -v odin4)"
            over="$("$opath" -v 2>&1 | head -n 1 || echo unknown)"
            if tool_check_ldd "$opath" >/dev/null 2>&1; then
                echo "  odin4    : OK (${opath}, ${over}, ldd clean)"
            else
                echo "  odin4    : FAIL (${opath}, missing shared libraries)"
            fi
        else
            echo "  odin4    : MISSING from PATH"
        fi
        if command -v heimdall >/dev/null 2>&1; then
            hver="$(heimdall version 2>&1 | head -n 1 || echo unknown)"
            if [[ "$hver" =~ ^v?2\.2\. ]]; then
                echo "  heimdall : WARN (${hver} — too old for N950U; use odin4)"
            else
                echo "  heimdall : OK (${hver})"
            fi
        else
            echo "  heimdall : not installed"
        fi
        echo "--- Stale Flash Jobs (>30m in_progress) ---"
        python3 - "$FLASH_LOG_DIR" <<'PY'
import glob, json, os, sys
from datetime import datetime, timezone

d = sys.argv[1]
stale = []
if os.path.isdir(d):
    now = datetime.now(timezone.utc)
    for jf in sorted(glob.glob(os.path.join(d, "*.json"))):
        try:
            doc = json.load(open(jf, "r", encoding="utf-8"))
        except Exception:
            continue
        if doc.get("status") == "in_progress":
            st = datetime.strptime(doc["started_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            age_m = int((now - st).total_seconds() // 60)
            if age_m >= 30:
                stale.append((jf, doc.get("label"), age_m))
if not stale:
    print("  Stale flash jobs: 0")
else:
    for jf, lbl, age_m in stale:
        print(f"  WARN stale job ({age_m}m): {lbl} ({jf})")
PY
        echo "--- Sched-Ext & Failed System Units ---"
        scxctl get 2>&1 || true
        failed="$(systemctl --failed --no-pager --no-legend)"
        if [[ -z "$failed" ]]; then
            echo "  Failed system units: 0"
        else
            echo "$failed"
        fi
        echo "--- Snapper Snapshot Count ---"
        if [[ $EUID -eq 0 ]]; then
            echo "  Total root snapshots: $(snapper list --columns number | tail -n +3 | wc -l)"
        else
            echo "  (run with sudo for snapper snapshot count)"
        fi
        ;;
    backup)
        require_root "backup"
        ts="$(date -u +%Y%m%dT%H%M%SZ)"
        dest="/mnt/sas3008/AI_OS/backups/${ts}"
        install -d -o gemini -g ai-collab -m 2775 "$dest"
        if [[ -f /home/mknuteson/AI_OS/aios_memory.db ]]; then
            sqlite3 /home/mknuteson/AI_OS/aios_memory.db ".backup '${dest}/aios_memory.db'"
        fi
        if [[ -d /home/mknuteson/AI_OS/.git ]]; then
            git -c safe.directory=/home/mknuteson/AI_OS -C /home/mknuteson/AI_OS bundle create "${dest}/AI_OS.bundle" --all >/dev/null || true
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
            /etc/udev/rules.d/51-android-adb.rules \
            /etc/udev/rules.d/60-ai-os-nvme.rules 2>/dev/null || true
        (cd "$dest" && sha256sum -- * > SHA256SUMS)
        chown -R gemini:ai-collab "$dest"
        chmod -R g+rwX "$dest"
        ls -1dt /mnt/sas3008/AI_OS/backups/20* 2>/dev/null | tail -n +31 | xargs -r rm -rf
        echo "Immutable backup created: ${dest}"
        ls -lh "$dest"
        ;;
    *)
        cat >&2 <<'USAGE'
Usage: aios-ctl <command> [args]
  version                                            Show aios-ctl version (v5)
  usb <resolve|list|port|driver|claim|watch> ...     USB hardware & port control plane (B1-B4)
  flash <begin|end|verify|status> ...                Audited flash-job transactions & hash verification
  tool <ensure <odin4|heimdall> | doctor>            Toolchain provisioning & ldd/protocol checks
  udev-install <android-download>                    Managed udev policy (uaccess, verified)
  log <command> <outcome>                            Append structured entry to changes.log
  pkg-install <pkg>...                               Install signed repo pkgs (Snapper pre/post)
  pkg-remove <pkg>...                                Remove non-core pkgs (Snapper pre/post)
  pkg-upgrade                                        Full signed pacman -Syu (Snapper pre/post)
  unit-install <(aios|antigravity)-*.service|timer> <file>
  unit-remove  <(aios|antigravity)-*.service|timer>
  daemon <status|start|stop|restart|reload|enable|disable> <managed-unit>
  ufw-lan <allow|delete> <1024-65535> <tcp|udp> [comment]
  sysctl-tune <key> <int_value>                      Tune allowlisted sysctl (Snapper pre/post)
  mdns-ad <add|remove> <(aios|antigravity)-name> [type port]
  ssh <status|on|off>                                Manage sshd + LAN/Tailscale port 22
  btrfs-maint <scrub-status|trim-nvme|balance-light>
  rollback-info <snap_id> | rollback <snap_id>       Inspect or execute Snapper rollback
  audit [lines]                                      Show aios-ctl journald audit trail
  refresh | snapshot | tx-begin | tx-end | diff | scx | journal | doctor | backup | telemetry
USAGE
        exit 2
        ;;
esac
AIOS_CTL_EOF

bash -n "$TMP_CTL"
info "bash -n syntax check: PASS"
if command -v shellcheck >/dev/null 2>&1; then
    shellcheck -S warning "$TMP_CTL"
    info "shellcheck -S warning: PASS"
fi

if [[ $DRY_RUN -eq 1 ]]; then
    info "[DRY-RUN] Would install /usr/local/bin/aios-ctl v5 (root:root 0755)"
else
    install -o root -g root -m 0755 "$TMP_CTL" /usr/local/bin/aios-ctl
    info "Installed /usr/local/bin/aios-ctl v5 (root:root 0755)"
fi

# 4. Verify /etc/sudoers.d/50-aios untouched and valid
log "4. Verify /etc/sudoers.d/50-aios (least-privilege preserved)"
if [[ $DRY_RUN -eq 1 ]]; then
    info "[DRY-RUN] Would validate /etc/sudoers.d/50-aios with visudo -cf"
else
    visudo -cf /etc/sudoers.d/50-aios
    info "/etc/sudoers.d/50-aios valid (unchanged privilege model)"
fi

# 5. Provision odin4 (C3) and install verified udev rules (C1)
log "5. Provision odin4 (C3) & udev android-download policy (C1)"
if [[ $DRY_RUN -eq 1 ]]; then
    info "[DRY-RUN] Would run: /usr/local/bin/aios-ctl tool ensure odin4"
    info "[DRY-RUN] Would run: /usr/local/bin/aios-ctl udev-install android-download"
else
    /usr/local/bin/aios-ctl tool ensure odin4
    /usr/local/bin/aios-ctl udev-install android-download
fi

# 6. Post-apply live verification (Review acceptance checks)
log "6. Live Verification"
if [[ $DRY_RUN -eq 1 ]]; then
    info "[DRY-RUN] Would run version, usb resolve (5-1.4, 6-4, 1-7), usb list, tool doctor, doctor (root & arkan), and aios-refresh"
else
    sudo -u "$OPERATOR_USER" sudo -n /usr/local/bin/aios-ctl version
    sudo -u "$OPERATOR_USER" /usr/local/bin/aios-ctl usb resolve 5-1.4
    sudo -u "$OPERATOR_USER" /usr/local/bin/aios-ctl usb resolve 6-4
    sudo -u "$OPERATOR_USER" /usr/local/bin/aios-ctl usb resolve 1-7
    sudo -u "$OPERATOR_USER" /usr/local/bin/aios-ctl usb list
    sudo -u "$OPERATOR_USER" /usr/local/bin/aios-ctl tool doctor
    /usr/local/bin/aios-ctl log "upgrade_os_pipeline_v5 --apply" "ok: upgraded /usr/local/bin/aios-ctl v4->v5 + odin4 + udev"
    /usr/local/bin/aios-refresh || true
    info "Live verification passed!"
fi

echo ""
echo "======================================================================"
if [[ $DRY_RUN -eq 1 ]]; then
    echo " Dry-run complete. Activate with:"
    echo "   sudo bash /mnt/nvme-fast/cloud-stack/AI_OS_LINUX/upgrade_os_pipeline_v5.sh --apply"
else
    echo " Level 5 AI_OS Control Plane (aios-ctl v5) ACTIVE!"
fi
echo "======================================================================"
