# AI_OS workspace paths (Phase D)

| Role | Path |
|------|------|
| **Canonical (read-write)** | `/home/mknuteson/AI_OS` — Git, `aios_memory.db`, development, Cursor **preferred** |
| **SAS archive mirror** | `/mnt/sas3008/AI_OS/live-mirror/` — one-way rsync from live; safe to open in Cursor for read-mostly |
| **Immutable tiers on SAS** | `archives/`, `backups/`, `models/` — not part of live mirror |

Manifest on disk: `/mnt/sas3008/AI_OS/workspace_canonical.json` (updated each sync).

Ritual: `aios mind boot --oneline` then work in **live**. Timer `aios-workspace-sync.timer` pushes to SAS every 30 minutes.

Manual sync: `python3 aios_workspace_sync.py` (requires `ai-collab` group write on SAS).