#!/usr/bin/env bash
# Install / refresh the AIOS Cockpit Bridge plugin into Stash and ask Stash to reload plugins.
set -euo pipefail
SRC="/home/mknuteson/AI_OS/stash-plugin/AIOSCockpitBridge"
DST="/mnt/nvme-fast/scratch/cloud-stack/stash-runtime/config/plugins/AIOSCockpitBridge"
CFG="/mnt/nvme-fast/scratch/cloud-stack/stash-runtime/config/config.yml"
mkdir -p "$DST"
install -m 0644 "$SRC"/AIOSCockpitBridge.yml "$SRC"/aios_cockpit_bridge.js "$DST"/
KEY="$(grep -m1 '^api_key:' "$CFG" | cut -d: -f2- | tr -d " '\"")"
curl -fsS -m 15 -H "ApiKey: $KEY" -H 'Content-Type: application/json' \
  -d '{"query":"mutation { reloadPlugins }"}' http://127.0.0.1:9999/graphql
echo
echo "Installed to $DST — hard-refresh the Stash page in the cockpit (Ctrl+Shift+R)."
