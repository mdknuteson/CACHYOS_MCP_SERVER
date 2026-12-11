# CachyOS AI_OS — Consolidated Production Monorepo

Single-owner (`aicockpit`, UID `1003`), single-repo (`/srv/aicockpit/repo`) Linux AI workstation appliance running on `cachyos` (Dell Precision Tower 7910 · Dual Xeon E5-2697A v4 · 64T · 251 GiB RAM · GTX 960 · NVMe + 29 TB SAS3008).

## Architecture

- **One Service Identity:** `aicockpit` (unknown random password, audited sudo in `/var/log/aicockpit-sudo.log`; operator `arkan` assumes via `sudo -u aicockpit -i`). Zero personal-user (`mknuteson`) daemon coupling.
- **One Live On-Device Git Monorepo:** `/srv/aicockpit/repo` — ALL 24 active systemd services and `/usr/local/bin/aios*` execute directly from this tree.
- **Strict Code / Data / Secret Separation:**
  - Code: `/srv/aicockpit/repo` (`services/`, `bin/`, `systemd/`, `control/`, `manifests/`)
  - Runtime DBs & State: `/srv/aicockpit/data/{db,scratch,stash,web_console,cloud_cache}`
  - Python Environments: `/srv/aicockpit/venvs/{compute,web,ml-stash,ml-nsfw,comfy,stash-scrapers}`
  - Secrets: `/etc/aios/{secrets.env,vault.key,mcp_bridge.env}` (`0640 root:aicockpit`)

## Endpoints

| Service | LAN | Tailscale (Private HTTPS) |
|---|---|---|
| **Unified MCP Server (45 tools)** | `http://192.168.8.222:8109/mcp` | `https://cachyos.tail2c7e84.ts.net/mcp` (`:8446/health`) |
| **Antigravity Web Console** | `http://192.168.8.222:8110` | `https://cachyos.tail2c7e84.ts.net/` |
| **AI_OS Cockpit** | `http://192.168.8.222:8100` | `https://cachyos.tail2c7e84.ts.net:10000/` |
| **Poor Man's GitHub (this repo)** | `http://192.168.8.222:8118` | `https://cachyos.tail2c7e84.ts.net:8445/` |
| **Isolated Browser VM noVNC** | loopback `:6080` | `https://cachyos.tail2c7e84.ts.net:8443/` |
| **CrowPanel HMI Bridge** | `192.168.8.222:5001` | `tcp://cachyos.tail2c7e84.ts.net:5001` |
| **HTTP-GET MCP Bridge** | `127.0.0.1:8787` | Exposed via Cloudflare Tunnel (`aios-mcp-cloudflared.service`) |

## Git Remotes & Workflow

- **Primary Private Repo (`origin`):** https://github.com/mdknuteson/CACHYOS_MCP_SERVER (private)
- **Live Server Deploy Remote (`cachyos`):** `ssh://cachyos/srv/aicockpit/git/CACHYOS_MCP_SERVER.git` (auto-updates `/srv/aicockpit/repo` & Poor Man's GitHub on push)
- **Local Working Copy:** `C:\Dev\CACHYOS_MCP_SERVER` (fast NTFS, LF enforced via `.gitattributes`)

## Operations

```bash
# On cachyos: verify symlinks, ownership (24/24 aicockpit), and live HTTP probes
aios-deploy check

# Apply systemd unit changes from repo -> /etc/systemd/system & reload
aios-deploy apply

# From Windows workstation (C:\Dev\CACHYOS_MCP_SERVER):
python control/cachyos_mcp_ctl.py status
python control/cachyos_mcp_ctl.py call aios_os_health
git push origin main    # push to private GitHub (mdknuteson/CACHYOS_MCP_SERVER)
git push cachyos main   # deploy live to /srv/aicockpit/repo on cachyos
```
