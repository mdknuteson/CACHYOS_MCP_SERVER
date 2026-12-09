#!/usr/bin/env bash
# Prep Stash-AIServer venv + optional embedded Postgres (requires postgresql package: initdb/pg_ctl on PATH).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SAIS="$ROOT/projects/Stash-AIServer"
VENV="/mnt/nvme-fast/scratch/venvs/stash-ai-server"
export AI_SERVER_CONFIG_FILE="$SAIS/backend/config.env"

if ! command -v initdb >/dev/null; then
  echo "Install PostgreSQL tools first (e.g. pacman -S postgresql), then re-run." >&2
  exit 1
fi

if [[ ! -d /run/postgresql ]]; then
  if command -v sudo >/dev/null && sudo -n true 2>/dev/null; then
    sudo mkdir -p /run/postgresql && sudo chown "$USER:$USER" /run/postgresql && sudo chmod 775 /run/postgresql
  else
  echo "Create /run/postgresql (writable) or install via aios-stash-ai-postgres.service RuntimeDirectory." >&2
  fi
fi

python3 -m venv "$VENV"
"$VENV/bin/pip" install -U pip
grep -v '^stash-ai-server' "$SAIS/backend/requirements.txt" | "$VENV/bin/pip" install -r /dev/stdin
"$VENV/bin/pip" install -e "$SAIS/backend"

PG_DATA="$ROOT/stash-ai-server/data/postgres"
mkdir -p "$PG_DATA"
python3 "$SAIS/scripts/install/conda/postgres_service.py" init \
  --data-dir "$PG_DATA" --user stash_ai_server --password stash_ai_server --port 5544 \
  --log-file "$PG_DATA/postgres.log"
python3 "$SAIS/scripts/install/conda/postgres_service.py" start \
  --data-dir "$PG_DATA" --port 5544 --log-file "$PG_DATA/postgres.log"
python3 "$SAIS/scripts/install/conda/postgres_service.py" ensure-db \
  --data-dir "$PG_DATA" --user stash_ai_server --password stash_ai_server \
  --database stash_ai_server --port 5544

echo "Backend venv: $VENV"
echo "Start with: AI_SERVER_CONFIG_FILE=$SAIS/backend/config.env $VENV/bin/python -m stash_ai_server.entrypoint"