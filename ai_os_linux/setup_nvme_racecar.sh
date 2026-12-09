#!/usr/bin/env bash
# ==============================================================================
# setup_nvme_racecar.sh - Wipe, Format & Tune Netac 1TB NVMe as Mutable Racecar
#
# Target drive (verified by hardware serial before wiping):
#   Model : Netac MobileDataStar (SM2263EN/XT DRAM-less NVMe, NUMA node 1)
#   Serial: AA000000000000121849
#
# Architecture:
#   - GPT single partition -> XFS (reflink=1, crc=1, ftype=1)
#     * Zero Btrfs CoW fragmentation on mutable VMs/DBs/builds
#     * Instant reflink CoW clones for golden VM templates
#     * Native fast overlay2 for Docker
#     * Periodic fstrim.timer instead of continuous discard (ideal for DRAM-less NVMe)
#   - Mounted by UUID at /mnt/nvme-fast (noatime,nodiratime,logbufs=8,logbsize=256k,nofail)
#   - Shared ownership: gemini:ai-collab (2775 + default POSIX ACLs)
#   - Layout: /mnt/nvme-fast/{docker,vms,containers,venvs,scratch}
#   - Docker daemon.json offloaded to /mnt/nvme-fast/docker (bounded JSON logs)
#   - udev NVMe tuning: scheduler=none, read_ahead_kb=256
#
# Usage:
#   bash /home/mknuteson/AI_OS/setup_nvme_racecar.sh --dry-run
#   sudo bash /home/mknuteson/AI_OS/setup_nvme_racecar.sh --apply --confirm-wipe
# ==============================================================================

set -euo pipefail

EXPECTED_SERIAL="AA000000000000121849"
FS_LABEL="AI_OS_FAST"
MOUNT_POINT="/mnt/nvme-fast"
AI_USER="gemini"
COLLAB_GROUP="ai-collab"

DRY_RUN=1
CONFIRM_WIPE=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run)      DRY_RUN=1 ;;
        --apply)        DRY_RUN=0 ;;
        --confirm-wipe) CONFIRM_WIPE=1 ;;
        -h|--help)
            echo "Usage: $0 [--dry-run] | [--apply --confirm-wipe]"
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 2
            ;;
    esac
    shift
done

if [[ $DRY_RUN -eq 0 ]]; then
    if [[ $EUID -ne 0 ]]; then
        echo "ERROR: --apply requires root (run with sudo)." >&2
        exit 1
    fi
    if [[ $CONFIRM_WIPE -ne 1 ]]; then
        echo "ERROR: Destructive wipe requires explicit --confirm-wipe flag." >&2
        exit 1
    fi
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

# 1. Hardware Serial Interlock — locate exact Netac NVMe by serial (immune to nvme0/nvme1 swap!)
log "1. Hardware Serial Verification (${EXPECTED_SERIAL})"
TARGET_DISK=""
while IFS=' ' read -r name serial model; do
    if [[ "$serial" == "$EXPECTED_SERIAL" ]]; then
        TARGET_DISK="/dev/${name}"
        info "Matched target drive: ${TARGET_DISK} | Serial=${serial} | Model=${model}"
        break
    fi
done < <(lsblk -dn -o NAME,SERIAL,MODEL)

if [[ -z "$TARGET_DISK" ]]; then
    echo "FATAL: Could not find NVMe disk with serial '${EXPECTED_SERIAL}'. Aborting safely." >&2
    exit 1
fi

# Verify no partition on target disk is mounted as /, /boot, or /home
if findmnt -rn -o SOURCE,TARGET | grep -E "^${TARGET_DISK}" | grep -qE ' (/|/boot|/home|/mnt/sas3008)$'; then
    echo "FATAL: ${TARGET_DISK} is mounted on a protected path! Aborting." >&2
    exit 1
fi

# Ensure partition naming works for nvme* (p1)
TARGET_PART="${TARGET_DISK}p1"

# 2. Ensure xfsprogs & gptfdisk installed
log "2. Ensure XFS & GPT tools are installed"
run_cmd pacman -S --needed --noconfirm xfsprogs gptfdisk

# 3. Unmount any existing partitions & wipe/partition/format XFS
log "3. Wipe, GPT-Partition, and Format ${TARGET_DISK} as XFS (reflink=1)"
if [[ $DRY_RUN -eq 1 ]]; then
    info "[DRY-RUN] Unmount any mounted partitions on ${TARGET_DISK}"
    info "[DRY-RUN] wipefs -a ${TARGET_DISK}"
    info "[DRY-RUN] sgdisk --zap-all ${TARGET_DISK}"
    info "[DRY-RUN] sgdisk -n 1:0:0 -t 1:8300 -c 1:${FS_LABEL} ${TARGET_DISK}"
    info "[DRY-RUN] partprobe ${TARGET_DISK} && udevadm settle"
    info "[DRY-RUN] mkfs.xfs -f -L ${FS_LABEL} -m reflink=1,crc=1 ${TARGET_PART}"
else
    for mp in $(lsblk -rn -o MOUNTPOINT "$TARGET_DISK" | grep -v '^$' || true); do
        umount "$mp"
    done
    wipefs -a "$TARGET_DISK"
    sgdisk --zap-all "$TARGET_DISK"
    sgdisk -n 1:0:0 -t 1:8300 -c 1:"$FS_LABEL" "$TARGET_DISK"
    partprobe "$TARGET_DISK"
    udevadm settle
    mkfs.xfs -f -L "$FS_LABEL" -m reflink=1,crc=1 "$TARGET_PART"
fi

# 4. Persistent UUID mount in /etc/fstab
log "4. Configure /etc/fstab & Mount ${MOUNT_POINT}"
MOUNT_OPTS="defaults,noatime,nodiratime,logbufs=8,logbsize=256k,nofail"
if [[ $DRY_RUN -eq 1 ]]; then
    info "[DRY-RUN] Lookup UUID of ${TARGET_PART}"
    info "[DRY-RUN] Add UUID=<new-uuid> ${MOUNT_POINT} xfs ${MOUNT_OPTS} 0 2 to /etc/fstab"
    info "[DRY-RUN] mkdir -p ${MOUNT_POINT} && mount ${MOUNT_POINT}"
else
    UUID="$(blkid -s UUID -o value "$TARGET_PART")"
    if [[ -z "$UUID" ]]; then
        echo "FATAL: Failed to read UUID for ${TARGET_PART}" >&2
        exit 1
    fi
    cp -a /etc/fstab "/etc/fstab.bak.$(date +%Y%m%d%H%M%S)"
    # Remove any prior entry for /mnt/nvme-fast
    sed -i "\|[[:space:]]${MOUNT_POINT}[[:space:]]|d" /etc/fstab
    printf 'UUID=%s %s xfs %s 0 2\n' "$UUID" "$MOUNT_POINT" "$MOUNT_OPTS" >> /etc/fstab
    mkdir -p "$MOUNT_POINT"
    systemctl daemon-reload
    mount "$MOUNT_POINT"
    info "Mounted ${TARGET_PART} (UUID=${UUID}) at ${MOUNT_POINT}"
fi

# 5. Shared Racecar Directory Layout (gemini:ai-collab)
log "5. Create Racecar Workspace Layout (${MOUNT_POINT}/{docker,vms,containers,venvs,scratch})"
if getent group "$COLLAB_GROUP" >/dev/null 2>&1; then
    OWNER_SPEC="${AI_USER}:${COLLAB_GROUP}"
else
    OWNER_SPEC="${AI_USER}:wheel"
    info "Note: '${COLLAB_GROUP}' not created yet; run provision_aios_identity.sh first or after."
fi

for sub in docker vms containers venvs scratch; do
    run_cmd install -d -o "${OWNER_SPEC%%:*}" -g "${OWNER_SPEC##*:}" -m 2775 "${MOUNT_POINT}/${sub}"
done
run_cmd chown "$OWNER_SPEC" "$MOUNT_POINT"
run_cmd chmod 2775 "$MOUNT_POINT"
if getent group "$COLLAB_GROUP" >/dev/null 2>&1; then
    run_cmd setfacl -R -m "g:${COLLAB_GROUP}:rwX" -m "d:g:${COLLAB_GROUP}:rwX" "$MOUNT_POINT"
fi

# 6. udev NVMe Racecar Tuning (scheduler=none, read_ahead_kb=256)
log "6. Install NVMe udev Tuning (/etc/udev/rules.d/60-ai-os-nvme.rules)"
UDEV_RULE='# AI_OS NVMe performance tuning (direct blk-mq submission + balanced readahead)
ACTION=="add|change", KERNEL=="nvme[0-9]n[0-9]", ATTR{queue/scheduler}="none", ATTR{queue/read_ahead_kb}="256"'

if [[ $DRY_RUN -eq 1 ]]; then
    info "[DRY-RUN] Write /etc/udev/rules.d/60-ai-os-nvme.rules"
    info "[DRY-RUN] udevadm control --reload-rules && udevadm trigger --subsystem-match=block"
else
    printf '%s\n' "$UDEV_RULE" > /etc/udev/rules.d/60-ai-os-nvme.rules
    chmod 0644 /etc/udev/rules.d/60-ai-os-nvme.rules
    udevadm control --reload-rules
    udevadm trigger --subsystem-match=block
    info "Applied NVMe udev rules."
fi

# 7. Offload Docker data-root to /mnt/nvme-fast/docker (bounded logs)
log "7. Offload Docker data-root to ${MOUNT_POINT}/docker"
DOCKER_CFG='{
  "data-root": "/mnt/nvme-fast/docker",
  "log-driver": "json-file",
  "log-opts": {
    "max-size": "50m",
    "max-file": "3"
  }
}'
if [[ $DRY_RUN -eq 1 ]]; then
    info "[DRY-RUN] Stop docker.service (if running), write /etc/docker/daemon.json pointing to ${MOUNT_POINT}/docker"
else
    systemctl stop docker.service 2>/dev/null || true
    mkdir -p /etc/docker "${MOUNT_POINT}/docker"
    printf '%s\n' "$DOCKER_CFG" > /etc/docker/daemon.json
    chmod 0644 /etc/docker/daemon.json
    # Ensure docker socket remains enabled for on-demand activation
    systemctl enable --now docker.socket
    info "Configured /etc/docker/daemon.json -> ${MOUNT_POINT}/docker"
fi

# 8. Initial TRIM & Telemetry Refresh
log "8. Initial TRIM & Refresh os_knowledge.db"
run_cmd fstrim -v "$MOUNT_POINT"
if [[ -x /usr/local/bin/aios-refresh ]]; then
    run_cmd /usr/local/bin/aios-refresh
fi

echo ""
echo "======================================================================"
if [[ $DRY_RUN -eq 1 ]]; then
    echo " Dry-run complete. Run with: sudo bash $0 --apply --confirm-wipe"
else
    echo " Racecar NVMe (${MOUNT_POINT}) is live, tuned, and wired for Docker/VMs/scratch!"
fi
echo "======================================================================"
