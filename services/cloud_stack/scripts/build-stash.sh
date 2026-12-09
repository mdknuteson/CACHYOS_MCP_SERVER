#!/usr/bin/env bash
# Build stash + embedded UI from projects/stash (requires Go on PATH or /mnt/nvme-fast/scratch/go).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
STASH_SRC="$ROOT/projects/stash"
export PATH="/mnt/nvme-fast/scratch:/mnt/nvme-fast/scratch/go/bin:${PATH:-}"

if ! command -v pnpm >/dev/null; then
  echo "Install standalone pnpm at /mnt/nvme-fast/scratch/pnpm" >&2
  exit 1
fi
if ! command -v go >/dev/null; then
  echo "Install Go at /mnt/nvme-fast/scratch/go" >&2
  exit 1
fi

WS="$STASH_SRC/ui/v2.5/pnpm-workspace.yaml"
if ! grep -q '^packages:' "$WS" 2>/dev/null; then
  sed -i '1ipackages:\n  - "."\n' "$WS"
fi

cd "$STASH_SRC"
make pre-ui generate ui flags-release stash
install -m 755 "$STASH_SRC/stash" "$ROOT/stash-runtime/bin/stash"
echo "Installed $ROOT/stash-runtime/bin/stash"