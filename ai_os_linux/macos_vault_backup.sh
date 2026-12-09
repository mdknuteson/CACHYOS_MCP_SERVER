#!/usr/bin/env bash
# ==============================================================================
# macos_vault_backup.sh - Encrypted MacBook Pro -> CachyOS SAS3008 RAID10 Backup
#
# Runs on macbookpro.local (macOS x64, 57 GB free SSD) and pushes deduplicated,
# encrypted restic backups over LAN/Tailscale SFTP into CachyOS's 14.5 TiB RAID10.
#
# One-time setup on macbookpro.local:
#   brew install restic
#   mkdir -p ~/.config/aios && chmod 700 ~/.config/aios
#   openssl rand -base64 36 > ~/.config/aios/macbook_vault.key && chmod 600 ~/.config/aios/macbook_vault.key
#   bash macos_vault_backup.sh init
#   bash macos_vault_backup.sh backup
# ==============================================================================

set -euo pipefail

CACHYOS_HOST="${CACHYOS_HOST:-cachyos.local}"
CACHYOS_USER="${CACHYOS_USER:-arkan}"
export RESTIC_REPOSITORY="${RESTIC_REPOSITORY:-sftp:${CACHYOS_USER}@${CACHYOS_HOST}:/mnt/sas3008/AI_OS/archives/macbook-repo}"
export RESTIC_PASSWORD_FILE="${RESTIC_PASSWORD_FILE:-${HOME}/.config/aios/macbook_vault.key}"

if ! command -v restic >/dev/null 2>&1; then
    echo "restic not installed. Install with: brew install restic" >&2
    exit 1
fi

if [[ ! -f "$RESTIC_PASSWORD_FILE" ]]; then
    echo "Missing password file: $RESTIC_PASSWORD_FILE" >&2
    echo "Create with: mkdir -p ~/.config/aios && chmod 700 ~/.config/aios && openssl rand -base64 36 > '$RESTIC_PASSWORD_FILE' && chmod 600 '$RESTIC_PASSWORD_FILE'" >&2
    exit 1
fi

cmd="${1:-backup}"
case "$cmd" in
    init)
        restic init
        ;;
    backup)
        restic backup \
            --exclude-caches \
            --tag macbookpro \
            --exclude "$HOME/Library/Caches" \
            --exclude "$HOME/Library/Developer/CoreSimulator" \
            --exclude "$HOME/.Trash" \
            --exclude "**/node_modules" \
            --exclude "**/.venv" \
            --exclude "**/vault.key" \
            --exclude "**/macbook_vault.key" \
            "$HOME/Desktop" "$HOME/Documents" "$HOME/Projects" "$HOME/.config" 2>&1 || true
        restic forget --prune --keep-daily 7 --keep-weekly 4 --keep-monthly 6
        ;;
    snapshots)
        restic snapshots --compact
        ;;
    verify)
        restic check --read-data-subset=5%
        ;;
    *)
        echo "Usage: $0 [init|backup|snapshots|verify]" >&2
        exit 2
        ;;
esac
