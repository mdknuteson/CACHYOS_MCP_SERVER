# NanoKVM Control — Session Handoff

**Status: COMPLETE.** Committed `43a2874` on `main` in `/home/mknuteson/AI_OS`.

## What exists

`/home/mknuteson/AI_OS/aios_kvm.py` — 259 lines, executable, compiles clean.
Vault-backed credentials, no hardcoded secrets.

Subcommands (all smoke-tested green against the live device):

| Command | Result |
|---|---|
| `status` | host/app/image, hdmi, gpio, ssh, host-hpd + HPD note |
| `hpd` | raw connector state JSON |
| `hdmi on\|off\|toggle` | `POST /api/vm/hdmi/enable\|disable` |
| `ssh on\|off` | `POST /api/vm/ssh/enable\|disable` |
| `power click\|reset` | GPIO `{"type":"power"\|"reset","action":"click"}` |
| `mcp tools` | lists 6 MCP tools (Bearer auth) |
| `raw GET\|POST <path> [json]` | arbitrary authenticated call |

## Credentials

`~/.config/aios/secrets.env` (0600, owner arkan) holds `NANOKVM_HOST`,
`NANOKVM_USER`, `NANOKVM_PASSWORD`. Read via `aios_keys`, never echoed.

## Two protocol facts that cost time — do not re-derive

1. **Login AES key is NOT the password.** The login body is AES-CBC over the
   password, but the AES key comes from the device's fixed transport key
   (`NANOKVM_DEVICE_KEY`, default `nanokvm-sipeed-2024`). Deriving the key from
   the password returns `code -2`. The module uses OpenSSL `Salted__` /
   `EVP_BytesToKey` framing.
2. **MCP needs a dual `Accept` header** (`application/json, text/event-stream`)
   plus `Authorization: Bearer <apiKey>`, where apiKey is fetched from
   `/api/mcp/config`. Responses are plain JSON, not SSE.

## The finding that motivated this work

The NanoKVM RX **holds HPD unconditionally**. With HDMI disabled and capture
off, `card1-HDMI-A-1` still reports `connected` with a **0-byte EDID**, and the
GTX 960 stays at 46 MiB VRAM / P8 / ~14.5 W. EDID flaps between 0 and 256 bytes
as the KVM re-asserts HPD. **Disabling HDMI does not free the VRAM** — the
connector is held at the electrical level, not by the capture pipeline.

## Verified live state at handoff

Device 192.168.8.175 up, app 2.5.4, image 2026-06-10-1_4_3.img.
HDMI off, SSH off, gpio pwr/hdd false. `power click` is non-destructive
(uptime monotonic across probes). Host healthy: CPU 39/42 °C, fans 990/999/600/1094
RPM, NVMe 38.9/39.9 °C, GPU 44 °C.

## Open items

- `LINUX_ARKAN_PASSWORD` is absent from the vault, so `aios-priv sudo` cannot
  elevate as arkan. `sudo -n` also needs a password. Add it if root flows matter.
- No KVM integration into `aios_cli.py` or the cockpit yet — module is standalone.
- Repo has unrelated dirty files (`aios_cockpit.py`, `aios_mcp.py`, etc.);
  only `aios_kvm.py` was committed.

## To resume in a new window, paste this

> Read `/home/mknuteson/AI_OS/docs/NANOKVM_HANDOFF.md` and `/home/mknuteson/AI_OS/aios_kvm.py`.
> The NanoKVM client is complete and committed at 43a2874. Verify with
> `cd /home/mknuteson/AI_OS && ./aios_kvm.py status`. Then wire `aios_kvm.py`
> into `aios_cli.py` as a `kvm` subcommand group, and add `LINUX_ARKAN_PASSWORD`
> to the vault so `aios-priv sudo` works.
