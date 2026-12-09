# aios-ctl Wishlist — Control-Plane Gaps Exposed by the N8 Flash Job

**Author:** operator session `71dae61b129e` (turn 62)
**Date:** 2026-12-02
**Target:** `/usr/local/bin/aios-ctl` v4 → v5
**Premise:** every item below is a scar. Each one is a thing that cost us time today
because the control plane had no verb for it and I had to hand-roll raw sysfs writes
as root with no snapshot, no audit trail, and no rollback.

---

## Ground truth about the current controller (verified, not assumed)

| Fact | Evidence |
|---|---|
| It is a 533-line bash `case` dispatcher, 34 verbs | `grep -n '^[a-z|-]*)'` |
| It is root-owned, `set -euo pipefail`, logs every call to journald | header lines 1–8 |
| `arkan` has NOPASSWD on it | `/etc/sudoers.d/50-aios:4` |
| It has **zero** hardware/USB verbs | `grep -in 'usb\|device\|hardware'` → only btrfs stats |
| It has a real transaction primitive (`tx-begin`/`tx-end`/`rollback`) | lines 83–133 |
| It has a real audit verb (`audit`) | line 445 |
| `doctor` is read-only diagnostics | line 464 |

**The gap is architectural, not cosmetic.** The controller owns *packages, units,
sysctl, ufw, btrfs, snapshots*. It does **not** own *devices*. Today's job was 100%
device work, so 100% of it happened outside the control plane.

---

## P0 — USB device control plane (`aios-ctl usb`)

This is the whole ballgame. Everything else is secondary.

### `usb list`
Enumerate with the fields that actually matter for a flash job:
bus/port path, VID:PID, product string, bound driver per interface, `authorized`
state, port `disable` state, negotiated speed, and whether the port is
**enumerating** vs **wedged** (last dmesg error code for that port).

Today I ran `lsusb`, `lsusb -t`, and three separate `dmesg` greps to assemble this
by hand. One verb should print it.

### `usb port <bus>-<port> status`
Per-port: `disable`, `authorized`, `power/control`, `runtime_status`, last 10 dmesg
lines for that port, and a verdict line — `OK` / `WEDGED` / `DEAD`.

### `usb port <bus>-<port> cycle`
The exact sequence I hand-rolled and got wrong twice:
1. `echo 1 > .../disable`
2. settle
3. `echo 0 > .../disable`
4. settle
5. re-read state, report whether the device came back

With a `--hard` flag that additionally unbinds/rebinds the parent xHCI PCI function
(`0000:00:14.0`) — which is what actually recovered the other 6 devices on the bus
after port 6 wedged.

### `usb port <bus>-<port> reset`
`usbreset` wrapper that resolves the current device number itself. Today
`usbreset 001/006` failed with "No such device found" because the device number had
already changed under me.

### `usb driver detach|attach <bus>-<port>`
Unbind/rebind the interface driver (`cdc_acm`, `usbfs`, `usb-storage`) for a given
port. This is the single most repeated manual step in every flash attempt — the
`changes.log` shows it twice in three entries.

### `usb claim <bus>-<port> --for <tool>`
Composite: detach kernel drivers on all interfaces, chmod the `/dev/bus/usb` node
`0666`, verify `authorized=1`, then hand off. One verb replaces the whole
"unbind driver and force clean state" ritual.

### `usb watch`
Streaming `dmesg -w` filtered to USB, with error-code decoding (`-71` = protocol
error, `-110` = timeout, `-62` = no resources). Today I read raw `-71` lines and had
to know what they meant.

---

## P0 — Flash-job transaction wrapper

`tx-begin`/`tx-end` exist but are generic. A flash job needs its own envelope:

### `flash begin <label>` / `flash end <pre_id> <outcome>`
- `begin`: snapshot, then record a machine-readable job record — device serial,
  VID:PID, port path, tool + version, every file with sha256, and the target slot.
- `end`: snapshot post, then append outcome to the job record.
- Job records live in `/var/log/aios/flash/<ts>-<label>.json`.

Right now the only record of today's work is prose in `changes.log` and a
half-written `BL Combination flash attempt` line that says *"previous decompressed
files missing from workspace"* — with no hashes, no tool version, no port.

### `flash verify <job.json>`
Re-hash every file in the job record and diff against the recorded sha256 before
allowing a flash. This is the guard against the exact failure already logged on
2026-12-01: files vanished from the workspace between attempts.

### `flash status`
Current job, elapsed time, device presence, and last tool output line.

---

## P1 — Toolchain provisioning

### `tool ensure odin4`
Build-and-install `odin4` from source into `/usr/local/bin` with a pinned commit,
`crypto++` dependency, and the `libcryptopp.pc` → `libcrypto++.pc` pkg-config
symlink that CMake needs. Today: clone, cmake, symlink, build, all by hand, and the
binary is still sitting in a scratch build dir instead of on `PATH`.

### `tool ensure heimdall`
Same, plus a version gate — Heimdall 2.2.2 cannot speak the N950U bootloader and
should be flagged as too old rather than silently failing the handshake.

### `tool doctor`
For each flash tool: present? version? does it support the attached device's
protocol? Today Heimdall *looked* installed and *looked* like it worked, and burned
a full attempt before the version mismatch surfaced.

---

## P1 — Device-class udev policy

`/etc/udev/rules.d/51-android-adb.rules` exists but only covers ADB. Add a managed
rule for download-mode devices (`04e8:685d`) that sets `MODE="0666"` and
`TAG+="uaccess"` so the `/dev/bus/usb` node is writable without root, and so the
node permissions survive a re-enumeration. Today the node was `crw-rw-rw-` only
because of a manual chmod, and it was lost every time the device re-enumerated.

Ship it as `aios-ctl udev-install android-download` so it goes through the same
snapshot + audit path as `unit-install`.

---

## P2 — `doctor` extensions

`doctor` currently checks disks and failed units. Add:
- **Wedged USB ports** — any port with `disable=1` or a repeating `-71`/`-110` in
  the last 5 minutes.
- **Flash tool readiness** — `odin4` present, `heimdall` version, `crypto++` linked.
- **Stale flash jobs** — a `flash begin` with no matching `flash end` older than
  30 minutes.

---

## P2 — `changes.log` becomes structured

The standing instruction says append every change to `changes.log`. Today's entries
are freeform prose. Add `aios-ctl log <command> <outcome>` that writes a
timestamped, tab-separated line, and have the mutating verbs call it automatically
so the log stops depending on me remembering.

---

## Explicitly NOT on the wishlist

- **No Wine verbs.** Wine is a dead end on this box — no 32-bit kernel32, no working
  EGL path. Native tools only.
- **No VM verbs.** `virt-install`/`virsh` are already fine and the VM path was a
  detour; the native `odin4` route is correct.
- **No new privilege model.** `arkan` already has NOPASSWD on `aios-ctl`. Every verb
  above inherits that and stays inside the existing audit trail. That is the entire
  point — the control plane is the privilege boundary, so device work should go
  through it instead of through ad-hoc `sudo sh -c`.

---

## Build order

1. `usb list` + `usb port status` (read-only, zero risk, immediate value)
2. `usb port cycle` + `usb port reset` + `usb driver detach|attach`
3. `usb claim`
4. `flash begin|end|verify|status`
5. `tool ensure|doctor`
6. udev policy + `doctor` extensions + structured log

Steps 1–3 are pure sysfs wrappers with no new dependencies and can land in one
sitting. Step 4 is the one that makes a flash job auditable and repeatable.
