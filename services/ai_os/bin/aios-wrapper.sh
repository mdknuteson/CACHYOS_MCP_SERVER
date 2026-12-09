#!/usr/bin/env bash
# Root-installed shim — library lives in /home/mknuteson/AI_OS (not /usr/local).
set -euo pipefail
exec /usr/bin/python3 /home/mknuteson/AI_OS/aios_cli.py "$@"