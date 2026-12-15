#!/usr/bin/env bash
# aios-gdrive-auth — Authorize Google Drive rclone remote for matthew.knuteson@gmail.com
# and start the system-level aios-gdrive.service boot mount.
set -euo pipefail

REMOTE="${AIOS_GDRIVE_REMOTE:-gdrive}"
RCLONE_CONF="${AIOS_RCLONE_CONF:-/home/arkan/.config/rclone/rclone.conf}"
EXPECTED_EMAIL="${EXPECTED_GOOGLE_EMAIL:-matthew.knuteson@gmail.com}"
MOUNTPOINT="${AIOS_GDRIVE_MOUNT:-/mnt/gdrive}"

echo "========================================================================"
echo " AI_OS // Google Drive OAuth Setup"
echo " Target account : ${EXPECTED_EMAIL}"
echo " Remote         : ${REMOTE}:"
echo " Config         : ${RCLONE_CONF}"
echo " Mountpoint     : ${MOUNTPOINT}"
echo "========================================================================"
echo
echo "When the browser opens (or URL is printed), sign in specifically as:"
echo "  -> ${EXPECTED_EMAIL}"
echo

/usr/bin/rclone config reconnect "${REMOTE}:" --config="$RCLONE_CONF"
chmod 0600 "$RCLONE_CONF"

# Verify authenticated account matches EXPECTED_EMAIL
ACTUAL_EMAIL="$(
  RCLONE_CONF="$RCLONE_CONF" REMOTE="$REMOTE" /usr/bin/python3 - <<'PY'
import configparser, json, os, sys, urllib.request
cp = configparser.RawConfigParser()
cp.read(os.environ["RCLONE_CONF"], encoding="utf-8")
tok = json.loads(cp.get(os.environ["REMOTE"], "token")).get("access_token", "")
req = urllib.request.Request(
    "https://www.googleapis.com/drive/v3/about?fields=user(emailAddress,displayName)",
    headers={"Authorization": f"Bearer {tok}"},
)
with urllib.request.urlopen(req, timeout=10) as resp:
    data = json.loads(resp.read().decode("utf-8"))
u = data.get("user") or {}
print(u.get("emailAddress", "").strip().lower())
PY
)"

echo
echo "Authenticated Google Drive account: ${ACTUAL_EMAIL}"
if [ "$ACTUAL_EMAIL" != "$(printf '%s' "$EXPECTED_EMAIL" | tr '[:upper:]' '[:lower:]')" ]; then
  echo "WARNING: Signed in as '${ACTUAL_EMAIL}', expected '${EXPECTED_EMAIL}'!" >&2
  exit 1
fi

# Start/restart the system startup service
sudo systemctl reset-failed aios-gdrive.service 2>/dev/null || true
sudo systemctl enable --now aios-gdrive.service
sudo systemctl restart aios-gdrive.service
sleep 2

if mountpoint -q "$MOUNTPOINT"; then
  echo
  echo "[OK] Google Drive (${ACTUAL_EMAIL}) is mounted at ${MOUNTPOINT} and enabled for server startup!"
  ls -la "$MOUNTPOINT" | head -n 15
else
  echo "[WARN] Service restarted but ${MOUNTPOINT} is not mounted yet. Check:" >&2
  echo "  journalctl -u aios-gdrive.service -n 30 --no-pager" >&2
  exit 1
fi
