#!/usr/bin/env bash
# ==============================================================================
# provision_aios_identity.sh - Dedicated Least-Privilege AI_OS Identity Setup
#
# Creates/configures:
#   - Group 'ai-collab' (shared by mknuteson + gemini)
#   - Dedicated user 'gemini' (docker, libvirt, kvm, video, render, ai-collab)
#   - Shared setgid + ACL workspaces:
#       /home/mknuteson/AI_OS   (traverse-only ACL on /home/mknuteson)
#       /mnt/sas3008/AI_OS/{archives,backups,golden-images,models} (immutable tier)
#   - Resource guardrails: /etc/systemd/system/aios.slice (48T / 210 GiB cap)
#   - Root-owned, auditable wrapper: /usr/local/bin/aios-ctl
#   - visudo-validated least-privilege rule: /etc/sudoers.d/50-aios
#   - Finishes scx_bpfland boot config & refreshes os_knowledge.db
#
# Usage:
#   bash /home/mknuteson/AI_OS/provision_aios_identity.sh --dry-run
#   sudo bash /home/mknuteson/AI_OS/provision_aios_identity.sh --apply
# ==============================================================================

set -euo pipefail

HUMAN_USER="mknuteson"
AI_USER="gemini"
COLLAB_GROUP="ai-collab"
AI_OS_DIR="/home/${HUMAN_USER}/AI_OS"
SAS_AI_DIR="/mnt/sas3008/AI_OS"

DRY_RUN=1

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run) DRY_RUN=1 ;;
        --apply)   DRY_RUN=0 ;;
        -h|--help)
            echo "Usage: $0 [--dry-run | --apply]"
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 2
            ;;
    esac
    shift
done

if [[ $DRY_RUN -eq 0 && $EUID -ne 0 ]]; then
    echo "ERROR: --apply requires root privileges. Run with sudo." >&2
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

echo "======================================================================"
if [[ $DRY_RUN -eq 1 ]]; then
    echo " AI_OS Identity Provisioning (DRY-RUN)"
else
    echo " AI_OS Identity Provisioning (APPLYING)"
fi
echo "======================================================================"

# 1. Pre-flight Snapper snapshot
log "1. Pre-flight Snapper Snapshot"
if command -v snapper >/dev/null 2>&1; then
    run_cmd snapper -c root create -t single --cleanup-algorithm number -d "Pre AI_OS identity provisioning"
fi

# 2. Shared group & dedicated AI user
log "2. Create '${COLLAB_GROUP}' group and dedicated '${AI_USER}' user"
if ! getent group "$COLLAB_GROUP" >/dev/null 2>&1; then
    run_cmd groupadd "$COLLAB_GROUP"
else
    info "Group '${COLLAB_GROUP}' already exists."
fi

if ! id "$AI_USER" >/dev/null 2>&1; then
    run_cmd useradd -m -d "/home/${AI_USER}" -s /usr/bin/bash -c "Gemini AI_OS Collaborator" -g "$COLLAB_GROUP" "$AI_USER"
    run_cmd passwd -l "$AI_USER"
else
    info "User '${AI_USER}' already exists (preserving existing auth/home)."
fi

for g in docker libvirt kvm video render "$COLLAB_GROUP"; do
    if getent group "$g" >/dev/null 2>&1; then
        run_cmd usermod -aG "$g" "$AI_USER"
    fi
done
run_cmd usermod -aG "$COLLAB_GROUP" "$HUMAN_USER"

# Clean separate Git identity for gemini
write_file "/home/${AI_USER}/.gitconfig" "0644" "${AI_USER}:${COLLAB_GROUP}" \
"[user]
    name = Gemini (AI_OS)
    email = gemini@cachyos.local
[init]
    defaultBranch = main
[safe]
    directory = ${AI_OS_DIR}
    directory = ${SAS_AI_DIR}"

# 3. Shared Workspaces (NVMe AI_OS + 14.5 TiB SAS3008 RAID10)
log "3. Configure Shared Workspaces (${AI_OS_DIR} & ${SAS_AI_DIR})"
# Grant traverse-only (--x) to ai-collab on /home/mknuteson without exposing private files
run_cmd setfacl -m "g:${COLLAB_GROUP}:--x" "/home/${HUMAN_USER}"

run_cmd chgrp -R "$COLLAB_GROUP" "$AI_OS_DIR"
run_cmd chmod 2775 "$AI_OS_DIR"
run_cmd setfacl -R -m "g:${COLLAB_GROUP}:rwX" -m "d:g:${COLLAB_GROUP}:rwX" "$AI_OS_DIR"

for sub in archives backups golden-images models; do
    run_cmd install -d -o "$AI_USER" -g "$COLLAB_GROUP" -m 2775 "${SAS_AI_DIR}/${sub}"
done
run_cmd chown "${AI_USER}:${COLLAB_GROUP}" "$SAS_AI_DIR"
run_cmd chmod 2775 "$SAS_AI_DIR"
run_cmd setfacl -R -m "g:${COLLAB_GROUP}:rwX" -m "d:g:${COLLAB_GROUP}:rwX" "$SAS_AI_DIR"

# 4. Systemd Resource Guardrails (aios.slice)
log "4. Install Resource Guardrails (/etc/systemd/system/aios.slice)"
write_file "/etc/systemd/system/aios.slice" "0644" "root:root" \
"[Unit]
Description=AI_OS Collaborator Workload Slice (leaves desktop headroom)
Before=slices.target

[Slice]
CPUQuota=4800%
MemoryHigh=180G
MemoryMax=210G
IOWeight=50"

run_cmd systemctl daemon-reload

# 5. Root-Owned, Regex-Validated, Journal-Logged Wrapper (/usr/local/bin/aios-ctl)
log "5. Install Auditable Least-Privilege Wrapper (/usr/local/bin/aios-ctl)"
read -r -d '' AIOS_CTL_CONTENT <<'EOF' || true
#!/usr/bin/env bash
# /usr/local/bin/aios-ctl - Root-owned, auditable least-privilege helper for AI_OS
set -euo pipefail
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

CALLER="${SUDO_USER:-$(id -un)}"
logger -t aios-ctl "caller=${CALLER} args=$*"

cmd="${1:-}"
shift || true

case "$cmd" in
    refresh)
        exec /usr/local/bin/aios-refresh
        ;;
    snapshot)
        label="${1:-manual}"
        # Allowlist safe printable characters only
        clean="$(printf '%s' "$label" | tr -cd 'A-Za-z0-9 ._-' | cut -c1-80)"
        [[ -n "$clean" ]] || clean="manual"
        exec snapper -c root create -t single --cleanup-algorithm number -d "AI_OS: ${clean}"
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
    service)
        action="${1:-}"
        unit="${2:-}"
        if [[ ! "$action" =~ ^(status|start|stop|restart)$ ]]; then
            echo "Denied action: $action" >&2
            exit 2
        fi
        if [[ ! "$unit" =~ ^aios-[a-z0-9._-]+\.(service|timer)$ ]]; then
            echo "Denied unit (must match aios-*.service|timer): $unit" >&2
            exit 2
        fi
        exec systemctl "$action" --no-pager "$unit"
        ;;
    journal)
        unit="${1:-}"
        if [[ ! "$unit" =~ ^aios-[a-z0-9._-]+\.(service|timer)$ ]]; then
            echo "Denied unit (must match aios-*.service|timer): $unit" >&2
            exit 2
        fi
        exec journalctl -u "$unit" -n 100 --no-pager
        ;;
    *)
        cat >&2 <<'USAGE'
Usage: aios-ctl <command> [args]
  refresh                                Refresh os_knowledge.db (user + root supplement)
  snapshot "<label>"                     Create a labeled Btrfs/Snapper root snapshot
  telemetry                              Read-only UFW, sched_ext, Snapper, and Btrfs summary
  service <status|start|stop|restart> <aios-*.service|timer>
  journal <aios-*.service|timer>         Inspect recent journal logs for an AI_OS unit
USAGE
        exit 2
        ;;
esac
EOF

write_file "/usr/local/bin/aios-ctl" "0755" "root:root" "$AIOS_CTL_CONTENT"

# 6. Visudo-Validated Least-Privilege Sudoers Rule
log "6. Install Validated Sudoers Rule (/etc/sudoers.d/50-aios)"
SUDOERS_CONTENT="# AI_OS least-privilege collaborator rules (audited, no blanket root)
${HUMAN_USER} ALL=(root) NOPASSWD: /usr/local/bin/aios-ctl, /usr/local/bin/aios-refresh \"\"
${AI_USER} ALL=(root) NOPASSWD: /usr/local/bin/aios-ctl, /usr/local/bin/aios-refresh \"\""

if [[ $DRY_RUN -eq 1 ]]; then
    info "[DRY-RUN] Validate with visudo -cf and install /etc/sudoers.d/50-aios (0440)"
else
    TMP_SUD="$(mktemp /tmp/50-aios.XXXXXX)"
    printf '%s\n' "$SUDOERS_CONTENT" > "$TMP_SUD"
    chmod 0440 "$TMP_SUD"
    visudo -cf "$TMP_SUD"
    install -o root -g root -m 0440 "$TMP_SUD" /etc/sudoers.d/50-aios
    rm -f "$TMP_SUD"
    info "Validated and installed /etc/sudoers.d/50-aios"
fi

# 7. Activate scx_bpfland Default & Refresh os_knowledge.db
log "7. Configure scx_bpfland Default & Refresh os_knowledge.db"
write_file "/etc/scx_loader/config.toml" "0644" "root:root" \
"# AI_OS sched-ext default (NUMA-aware, interactive + heavy 64T batch workloads)
default_sched = \"scx_bpfland\"
default_mode = \"Auto\""

run_cmd systemctl restart scx_loader.service
run_cmd /usr/local/bin/aios-refresh

echo ""
echo "======================================================================"
if [[ $DRY_RUN -eq 1 ]]; then
    echo " Dry-run complete. Run with sudo ... --apply to provision."
else
    echo " AI_OS identity provisioned, scx_bpfland activated, and DB refreshed!"
fi
echo "======================================================================"
