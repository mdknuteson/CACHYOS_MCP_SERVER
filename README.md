# CACHYOS_MCP_SERVER

Remote control hub and version-controlled mirror of the **CachyOS AI_OS MCP Server** stack (`cachyos`, Dell Precision Tower 7910 — Dual Xeon E5-2697A v4 / 64T / 251 GiB RAM).

## Network & Endpoints

| Surface | LAN | Tailscale | Transport / Unit |
|---|---|---|---|
| **SSH Control** | `arkan@192.168.8.222` | `ssh cachyos` (`100.72.56.35`) | Key auth (`~/.ssh/id_ed25519_cachyos`), passwordless sudo |
| **AI_OS MCP Server (37 tools)** | `http://192.168.8.222:8109/mcp` | `http://cachyos:8109/mcp` | Streamable HTTP (`aios-mcp.service`) |
| **Stash GraphQL MCP (4 tools)** | loopback (`127.0.0.1:8112/mcp`) | via `cachyos_mcp_ctl.py` / SSH tunnel | Streamable HTTP (`aios-stash-mcp.service`) |
| **AI Overhaul MCP (4 tools)** | loopback (`127.0.0.1:8114/mcp`) | via `cachyos_mcp_ctl.py` / SSH tunnel | Streamable HTTP (`aios-overhaul-mcp.service`) |
| **AI_OS Cockpit** | `http://192.168.8.222:8100` | `https://cachyos.tail2c7e84.ts.net:10000` | `aios-cockpit.service` |
| **Antigravity Web Console** | `http://192.168.8.222:8110` | `https://cachyos.tail2c7e84.ts.net` | `antigravity-web-console.service` |
| **Browser VM noVNC** | `127.0.0.1:6080` | `https://cachyos.tail2c7e84.ts.net:8443` | `aios-vm-aios-browser.service` |
| **CrowPanel HMI Bridge** | `192.168.8.222:5001` | `tcp://cachyos.tail2c7e84.ts.net:5001` | `aios-hmi.service` |
| **AI_OS Router** | `http://192.168.8.222:8099` | `http://cachyos:8099` | `aios-router.service` |
| **AI_OS Mesh Bridge** | `http://192.168.8.222:8105` | `http://cachyos:8105` | `aios-bridge.service` |

## Repository Layout

- `control/` — Remote control CLI (`cachyos_mcp_ctl.py`), reproducible sync script (`sync_from_cachyos.py`), and MCP client config example.
- `ai_os_linux/` — Mirror of `/mnt/nvme-fast/cloud-stack/AI_OS_LINUX` (symlinked at `/home/mknuteson/AI_OS`): `aios_mcp.py`, `aios_mcp_lib.py`, `aios_backchannel.py`, `aios_cockpit.py`, `aios_router.py`, `aios_memory.py`, `aios_rag.py`, `muthur/`, `cloud_vault/`, `web/`, `firmware/`, `android/`, `docs/`, `tests/`, etc.
- `antigravity_web_console/` — Mirror of `/mnt/nvme-fast/cloud-stack/antigravity-web-console`: `server.py`, `engines.py`, `bulletin.py`, `cloud/`, `router/`, `rea/`, `persona.py`, `index.html`.
- `cloud_stack_mcps/` — Mirror of `/mnt/nvme-fast/scratch/cloud-stack` MCPs & scripts (`stash-mcp/`, `ai-overhaul/`, `cloud_chat.py`, `scripts/`, `systemd/`).
- `host_bin/` — Mirror of `/usr/local/bin/aios*` host control scripts (`aios-ctl`, `aios`, `aios-activity-watch`, `aios-gpu-mode`, `aios-refresh`, `aios-session-boot`, plus `symlinks.json`).
- `systemd/` — Live snapshot of all `aios*` and `antigravity*` system and user systemd units, timers, and slices.
- `manifests/` — Exact dependency locklists for every Python venv (`requirements-*.txt`), explicit Arch/CachyOS packages (`pacman-explicit.txt`), Tailscale Serve rules (`tailscale-serve.txt`), live MCP tool schemas (`mcp-tools-inventory.json`), and `host-manifest.json`.

## Quick Remote Control Commands

```powershell
# Check all 3 MCP servers and active systemd units
python control/cachyos_mcp_ctl.py status

# List all 37 AI_OS MCP tools (or --server stash / --server overhaul)
python control/cachyos_mcp_ctl.py tools --server aios

# Live health check & session boot via MCP
python control/cachyos_mcp_ctl.py health
python control/cachyos_mcp_ctl.py boot

# Call any MCP tool directly (including OS Backchannel / aios-ctl v5)
python control/cachyos_mcp_ctl.py call aios_backchannel_state
python control/cachyos_mcp_ctl.py call aios_memory_query --args '{"query":"MCP"}'
python control/cachyos_mcp_ctl.py call stash_stats --server stash

# Manage systemd units on cachyos
python control/cachyos_mcp_ctl.py svc list
python control/cachyos_mcp_ctl.py svc restart aios-mcp.service
python control/cachyos_mcp_ctl.py svc logs aios-mcp.service -n 50

# Pull latest files, units, and manifests from cachyos into this repo
python control/sync_from_cachyos.py

# Push an edited file back to cachyos and restart its service
python control/cachyos_mcp_ctl.py deploy ai_os_linux/aios_mcp.py --restart aios-mcp.service

# Open local SSH port forwards for loopback-only MCPs & web UIs
python control/cachyos_mcp_ctl.py tunnel
```
