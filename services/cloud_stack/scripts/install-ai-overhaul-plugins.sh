#!/usr/bin/env bash
# Core AI Overhaul UI plugin (Stash-AIServer frontend). Catalog plugins are loaded by the backend, not native stash symlinks.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
exec "$ROOT/scripts/build-ai-overhaul-frontend.sh"