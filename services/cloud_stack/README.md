# Cloud stack (fast NVMe)

| Role | Path |
|------|------|
| **Media** | `/mnt/CLOUD` → `/mnt/sas3008/CLOUD` |
| **Projects (code)** | `/mnt/nvme-fast/scratch/cloud-stack` |
| **Upstream clones** | `projects/stash`, `projects/AIOverhaul_Plugin_Catalog_Official` |

## MCP + chat

- Stash MCP: `http://127.0.0.1:8112/mcp`
- Overhaul MCP: `http://127.0.0.1:8114/mcp`
- Mack chat: `POST http://127.0.0.1:8113/v1/chat` `{"message":"...","route":"auto"}`

## Stash (bare metal)

Built from `projects/stash` → `stash-runtime/bin/stash` (see `scripts/build-stash.sh`).

| Piece | Location |
|-------|----------|
| Config / plugins | `stash-runtime/config/` |
| DB + generated media | `stash-runtime/metadata`, `generated`, `cache`, `blobs` |
| Libraries | `/mnt/CLOUD/GDRIVE/Adult` (videos + images) |
| AI Overhaul UI plugin | `stash-runtime/config/plugins/AIOverhaul` (`scripts/build-ai-overhaul-frontend.sh`) |

```bash
sudo systemctl enable --now aios-stash.service
```

Docker (`stash-runtime/docker-compose.yml`) is optional; systemd bare metal is canonical.

## AI Overhaul stack

| Repo | Role |
|------|------|
| `projects/stash` | Stash binary source |
| `projects/Stash-AIServer` | Backend + official frontend build |
| `projects/AIOverhaul_Plugin_Catalog_Official` | Plugin catalog (backend `AI_SERVER_PLUGINS_DIR`) |

1. `sudo pacman -S postgresql pgvector` then `scripts/setup-stash-ai-backend.sh`
2. `sudo aios-ctl unit-install aios-stash-ai-postgres.service …/systemd/aios-stash-ai-postgres.service`
3. `sudo aios-ctl unit-install aios-stash-ai-server.service …/systemd/aios-stash-ai-server.service`
2. `scripts/build-ai-overhaul-frontend.sh`
3. In Stash: enable **AIOverhaul** plugin → run task **Setup AI Overhaul Plugin settings**
4. Install catalog plugins from **Settings → Tools → AI Overhaul Settings**

Set `STASH_API_KEY` in shell for `stash-mcp` (see `stash-runtime/config/secrets.env.example`).