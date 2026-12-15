#!/usr/bin/env bash
# aios-gdrive-mount — Pre-flight account verification & rclone FUSE mount for AI_OS startup.
# Verifies that the configured rclone remote is authenticated specifically as
# EXPECTED_GOOGLE_EMAIL (default: matthew.knuteson@gmail.com) before mounting to /mnt/gdrive.
set -euo pipefail

REMOTE="${AIOS_GDRIVE_REMOTE:-gdrive}"
MOUNTPOINT="${AIOS_GDRIVE_MOUNT:-/mnt/gdrive}"
RCLONE_CONF="${AIOS_RCLONE_CONF:-/home/arkan/.config/rclone/rclone.conf}"
CACHE_DIR="${AIOS_GDRIVE_CACHE_DIR:-/mnt/nvme-fast/scratch/rclone-cache}"
EXPECTED_EMAIL="${EXPECTED_GOOGLE_EMAIL:-matthew.knuteson@gmail.com}"

if [ ! -f "$RCLONE_CONF" ]; then
  echo "[aios-gdrive] ERROR: rclone config not found at $RCLONE_CONF" >&2
  echo "[aios-gdrive] Run: aios-gdrive-auth" >&2
  exit 1
fi

# 1. Verify & refresh OAuth token via rclone (writes refreshed access_token back to rclone.conf)
if ! /usr/bin/rclone about "${REMOTE}:" --config="$RCLONE_CONF" --json >/dev/null 2>&1; then
  echo "[aios-gdrive] ERROR: OAuth token for '${REMOTE}:' is missing, expired, or revoked." >&2
  echo "[aios-gdrive] Re-authorize Google Drive as ${EXPECTED_EMAIL} by running: aios-gdrive-auth" >&2
  echo "[aios-gdrive] (Or sign in via Cockpit Google Cloud UI at http://127.0.0.1:8100/)" >&2
  exit 1
fi

# 2. Enforce that the authenticated Google Drive account matches EXPECTED_EMAIL
ACTUAL_EMAIL="$(
  RCLONE_CONF="$RCLONE_CONF" REMOTE="$REMOTE" /usr/bin/python3 - <<'PY'
import configparser, json, os, sys, urllib.request
cp = configparser.RawConfigParser()
cp.read(os.environ["RCLONE_CONF"], encoding="utf-8")
sec = os.environ["REMOTE"]
if not cp.has_section(sec) or not cp.has_option(sec, "token"):
    sys.exit(2)
tok = json.loads(cp.get(sec, "token")).get("access_token", "")
if not tok:
    sys.exit(2)
req = urllib.request.Request(
    "https://www.googleapis.com/drive/v3/about?fields=user(emailAddress)",
    headers={"Authorization": f"Bearer {tok}"},
)
with urllib.request.urlopen(req, timeout=10) as resp:
    data = json.loads(resp.read().decode("utf-8"))
print((data.get("user") or {}).get("emailAddress", "").strip().lower())
PY
)" || {
  echo "[aios-gdrive] ERROR: Could not verify Google Drive account identity for '${REMOTE}:'." >&2
  exit 1
}

EXPECTED_LOWER="$(printf '%s' "$EXPECTED_EMAIL" | tr '[:upper:]' '[:lower:]')"
if [ -n "$EXPECTED_LOWER" ] && [ "$ACTUAL_EMAIL" != "$EXPECTED_LOWER" ]; then
  echo "[aios-gdrive] ERROR: Remote '${REMOTE}:' is signed in as '${ACTUAL_EMAIL:-unknown}', expected '${EXPECTED_LOWER}'." >&2
  echo "[aios-gdrive] Refusing to mount wrong Google account. Run: aios-gdrive-auth" >&2
  exit 1
fi

echo "[aios-gdrive] Verified Google Drive account: ${ACTUAL_EMAIL} -> mounting ${REMOTE}: at ${MOUNTPOINT}"

mkdir -p "$MOUNTPOINT" "$CACHE_DIR"

# Replace shell process with rclone so systemd Type=notify tracks main PID cleanly
exec /usr/bin/rclone mount "${REMOTE}:" "$MOUNTPOINT" \
  --config="$RCLONE_CONF" \
  --allow-other \
  --umask=0002 \
  --vfs-cache-mode full \
  --cache-dir="$CACHE_DIR" \
  --vfs-cache-max-age 24h \
  --vfs-cache-max-size 20G \
  --vfs-cache-poll-interval 5m \
  --vfs-fast-fingerprint \
  --dir-cache-time 72h \
  --poll-interval 1m \
  --buffer-size 32M \
  --vfs-read-ahead 128M \
  --drive-chunk-size 64M \
  --transfers 8 \
  --checkers 16 \
  --log-level NOTICE
