#!/usr/bin/env bash
set -euo pipefail
export PATH="/mnt/nvme-fast/scratch/node20/bin:/mnt/nvme-fast/scratch:${PATH:-}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
FRONT="$ROOT/projects/Stash-AIServer/frontend"
COMMUNITY_DIR="$ROOT/stash-runtime/config/plugins/community/AIOverhaul"
STANDALONE_DIR="$ROOT/stash-runtime/config/plugins/AIOverhaul"

if [[ -d "$COMMUNITY_DIR" ]]; then
  PLUGIN_DIR="$COMMUNITY_DIR"
else
  PLUGIN_DIR="$STANDALONE_DIR"
fi

cd "$FRONT"
if [[ ! -d node_modules ]]; then
  npm install
fi
node build.js

MANIFEST_BAK=""
if [[ -f "$PLUGIN_DIR/manifest" ]]; then
  MANIFEST_BAK="$(mktemp)"
  cp -a "$PLUGIN_DIR/manifest" "$MANIFEST_BAK"
fi

rm -rf "$PLUGIN_DIR"
cp -a dist "$PLUGIN_DIR"

if [[ -n "$MANIFEST_BAK" ]]; then
  mv "$MANIFEST_BAK" "$PLUGIN_DIR/manifest"
fi

# Prevent duplicate AIOverhaul installs when community/AIOverhaul is active
if [[ "$PLUGIN_DIR" == "$COMMUNITY_DIR" && -d "$STANDALONE_DIR" ]]; then
  rm -rf "$STANDALONE_DIR"
fi

echo "Installed AIOverhaul plugin to $PLUGIN_DIR"