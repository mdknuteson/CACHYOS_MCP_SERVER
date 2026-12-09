#!/usr/bin/env bash
# One-shot interactive host publisher for Option 2:
#   1. Reconnect expired rclone Google Drive OAuth & restore ~/GoogleDrive mount
#   2. Authenticate GitHub CLI (gh) if not already logged in
#   3. Enable persistent Antigravity Remote Control daemon for cachyos
#   4. Stage, secret-audit, verify <8 MiB zip, upload to Google Drive & push private GitHub repo
set -euo pipefail

SYNC_PY="/mnt/nvme-fast/cloud-stack/AI_OS_LINUX/aios_google_sync.py"
REMOTE="${AIOS_GDRIVE_REMOTE:-gdrive:AI_OS_Antigravity}"
GH_REPO="${AIOS_GH_REPO:-ai-os-antigravity}"

echo "=== [1/4] Google Drive OAuth & Mount ==="
if ! rclone about gdrive: >/dev/null 2>&1; then
  echo "gdrive: OAuth is expired (401). Launching interactive reconnect..."
  rclone config reconnect gdrive:
fi
rclone about gdrive:
systemctl --user restart rclone-gdrive.service || true
systemctl --user is-active rclone-gdrive.service || true

echo ""
echo "=== [2/4] GitHub CLI Auth ==="
if ! gh auth status >/dev/null 2>&1; then
  echo "Launching GitHub browser auth (HTTPS protocol)..."
  gh auth login --web --git-protocol https
fi
gh auth setup-git
gh auth status

echo ""
echo "=== [3/4] Antigravity Remote Control Daemon (cachyos) ==="
agy remote-control start --name cachyos
agy remote-control status

echo ""
echo "=== [4/4] Stage, Secret-Audit, Upload Google Drive + Push Private GitHub ==="
python3 "$SYNC_PY" --all --remote "$REMOTE" --github-repo "$GH_REPO"

echo ""
echo "=== DONE — Verification Summary ==="
rclone ls "${REMOTE}/bundles"
gh repo view "$GH_REPO" --json name,visibility,url
agy remote-control status
