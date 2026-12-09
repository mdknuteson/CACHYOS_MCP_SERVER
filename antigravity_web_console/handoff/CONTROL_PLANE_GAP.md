# Control-Plane Access Gap — Findings & Handoff
Written: 2026-11-26  |  Author: Venice OS Operator (session as `arkan`)
Snapshot baseline: 246

## TL;DR
The console has **no working privileged-exec path**. `hw_ops.py:387` shells
`sudo -n /bin/bash -lc <cmd>`, but sudoers NOPASSWD matches only the *exact*
binaries `/usr/local/bin/aios-ctl` and `/usr/local/bin/aios-refresh`.
Result: `run_sudo_command('id')` -> rc=1, "sudo: a password is required".

## Verified facts
- Console = **user** unit `antigravity-web-console.service`, runs as `arkan`,
  `Slice=app.slice`, MainPID 1014171, **completely unhardened**.
- `arkan` uid 1001, groups: `arkan`, `wheel`. In `/etc/group` `ai-collab`
  lists arkan, but the live session's supplementary groups do NOT include it
  (needs re-login or `newgrp`).
- sudoers: `(ALL) ALL` (password) + `(root) NOPASSWD: aios-ctl, aios-refresh`.
- `aios-priv` is **NOT installed** at /usr/local/bin. Source exists at
  /home/mknuteson/AI_OS/aios_privilege.py (owner arkan, grp ai-collab, ACL rwx).
- arkan's vault seals `LINUX_GEMINI_PASSWORD` but **NOT** `LINUX_ARKAN_PASSWORD`
  -> `aios-priv sudo --` cannot authenticate as arkan even if installed.
- `aios-bridge.service` = **system** unit, User=gemini, in aios.slice, active —
  but exposes only mesh/memory/compute. **No privileged exec route.**
- `aios.slice` exists, loaded, active.

## Architectural trap (proven empirically)
User units implement sandboxing via **user namespaces**, which maps root->65534.
sudo's ownership check then fails. Matrix (all tested, all FAIL):
  RestrictSUIDSGID, NoNewPrivileges, RestrictAddressFamilies,
  ProtectSystem, ProtectHome, PrivateTmp, UMask=0077
=> Hardening the console unit in place is **incompatible with sudo**.
   System units sandbox via real namespaces and are sudo-safe.

## Three defects in the existing draft unit
1. `ProtectHome=read-only` but ReadWritePaths omits /home/mknuteson/AI_OS
   (aios_memory.db, router_config.json are written there).
2. `RestrictAddressFamilies` lacks `AF_NETLINK` (glibc/NSS resolver).
3. `RestrictSUIDSGID=yes` breaks pacman setuid bits during pkg-install.

## What gemini must do (ordered, cheapest first)
1. **Install the primitive**: `install -m0755 /home/mknuteson/AI_OS/aios_privilege.py /usr/local/bin/aios-priv`
   (+ aios_keys.py alongside, or fix sys.path).
2. **Enroll arkan's password**: `aios-priv set-linux-password arkan` (hidden prompt).
3. **Repoint hw_ops.py:387** from `sudo -n /bin/bash -lc` to
   `aios-priv sudo -- /bin/bash -lc` — no sudoers edit, no terminal needed.
4. **Preferred durable fix**: add `aios-ctl exec -- <cmd>` (narrow, audited) and
   route hw_ops through it, so the sudoers NOPASSWD surface stays exact-binary.
5. **Longer term**: move privileged exec into a *system* unit (root or gemini)
   with a verb allowlist, called over a unix socket. Then the console can be
   fully hardened without breaking sudo.
6. Add `arkan` to the live session's groups properly (re-login) so `ai-collab`
   writes to /mnt/sas3008 work without `newgrp`.

## Do NOT
- Do not widen sudoers to `NOPASSWD: ALL` — loses the audit boundary.
- Do not harden the user unit before step 3/4 lands.
- Do not print secrets from ~/.config/aios/secrets.env.
