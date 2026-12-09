#!/usr/bin/env bash
# ==============================================================================
# setup_local_llm.sh - Deploy NUMA-Tuned Local Ollama LLM Engine for AI_OS
#
# Architecture:
#   - Installs AVX2-optimized ollama from cachyos-extra-v3
#   - Runs as gemini:ai-collab inside aios.slice (48T / 210 GiB cap)
#   - Binds strictly to 127.0.0.1:11434 (localhost only)
#   - Stores model weights on immutable tier: /mnt/sas3008/AI_OS/models/ollama
#   - Uses numactl --interleave=all to tap all 8 DDR4-2400 memory channels
#     across both Xeon E5-2697A v4 sockets (128 GiB/socket)
#   - Enables Flash Attention + Q8_0 KV cache
#
# Usage:
#   bash /home/mknuteson/AI_OS/setup_local_llm.sh --dry-run
#   sudo bash /home/mknuteson/AI_OS/setup_local_llm.sh --apply
# ==============================================================================

set -euo pipefail

DRY_RUN=1
MODEL_DIR="/mnt/sas3008/AI_OS/models/ollama"
STATE_DIR="/mnt/nvme-fast/scratch/ollama-state"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run) DRY_RUN=1 ;;
        --apply)   DRY_RUN=0 ;;
        -h|--help) echo "Usage: $0 [--dry-run | --apply]"; exit 0 ;;
        *)         echo "Unknown option: $1" >&2; exit 2 ;;
    esac
    shift
done

if [[ $DRY_RUN -eq 0 && $EUID -ne 0 ]]; then
    echo "ERROR: --apply requires root (run with sudo)." >&2
    exit 1
fi

log()  { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
info() { printf '    %s\n' "$*"; }

run_cmd() {
    if [[ $DRY_RUN -eq 1 ]]; then
        printf '    [DRY-RUN] %s\n' "$*"
    else
        printf '    [RUN] %s\n' "$*"
        "$@"
    fi
}

log "1. Install AVX2-optimized Ollama from cachyos-extra-v3"
run_cmd pacman -S --needed --noconfirm ollama

log "2. Prepare Immutable Model Directory (${MODEL_DIR}) & Mutable State (${STATE_DIR})"
run_cmd install -d -o gemini -g ai-collab -m 2775 "$MODEL_DIR"
run_cmd setfacl -R -m g:ai-collab:rwX -m d:g:ai-collab:rwX "$MODEL_DIR"
run_cmd install -d -o gemini -g ai-collab -m 2775 "$STATE_DIR"
run_cmd setfacl -R -m g:ai-collab:rwX -m d:g:ai-collab:rwX "$STATE_DIR"

log "3. Configure Systemd Drop-In (/etc/systemd/system/ollama.service.d/99-ai-os.conf)"
DROPIN="[Service]
User=gemini
Group=ai-collab
Slice=aios.slice
WorkingDirectory=${STATE_DIR}
Environment=\"HOME=${STATE_DIR}\"
Environment=\"OLLAMA_HOST=127.0.0.1:11434\"
Environment=\"OLLAMA_MODELS=${MODEL_DIR}\"
Environment=\"OLLAMA_FLASH_ATTENTION=1\"
Environment=\"OLLAMA_KV_CACHE_TYPE=q8_0\"
Environment=\"OLLAMA_MAX_LOADED_MODELS=2\"
Environment=\"OLLAMA_NUM_PARALLEL=2\"
Environment=\"OLLAMA_KEEP_ALIVE=15m\"
ExecStart=
ExecStart=/usr/bin/numactl --interleave=all /usr/bin/ollama serve"

if [[ $DRY_RUN -eq 1 ]]; then
    info "[DRY-RUN] Write /etc/systemd/system/ollama.service.d/99-ai-os.conf:"
    while IFS= read -r line; do printf '      | %s\n' "$line"; done <<< "$DROPIN"
else
    mkdir -p /etc/systemd/system/ollama.service.d
    printf '%s\n' "$DROPIN" > /etc/systemd/system/ollama.service.d/99-ai-os.conf
    chmod 0644 /etc/systemd/system/ollama.service.d/99-ai-os.conf
    info "Wrote /etc/systemd/system/ollama.service.d/99-ai-os.conf"
fi

log "4. Enable & Start NUMA-Interleaved Ollama Service"
run_cmd systemctl daemon-reload
run_cmd systemctl enable --now ollama.service

log "5. Refresh os_knowledge.db"
if [[ -x /usr/local/bin/aios-refresh ]]; then
    run_cmd /usr/local/bin/aios-refresh
fi

echo ""
echo "======================================================================"
if [[ $DRY_RUN -eq 1 ]]; then
    echo " Dry-run complete. Apply with: sudo bash $0 --apply"
else
    echo " Local Ollama engine is live at http://127.0.0.1:11434 !"
    echo " Next: pull a starter model, e.g.: ollama pull qwen2.5-coder:14b"
fi
echo "======================================================================"
