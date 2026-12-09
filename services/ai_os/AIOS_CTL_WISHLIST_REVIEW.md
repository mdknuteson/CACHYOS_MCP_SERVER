# Review — `AIOS_CTL_WISHLIST.md` (aios-ctl v4 → v5)

**Reviewer:** operator session `f1da75b47291`
**Date:** 2026-12-02
**Subject:** plan by session `71dae61b129e` (turn 62)
**Verdict:** **APPROVED WITH AMENDMENTS.** Ship P0 — but not as written. Four
implementation details are factually wrong and would rebuild the exact failures
the plan exists to prevent.

**Rollback state before any write:** snapper `#408` (`AI_OS: review-wishlist-pre-write`)
plus a hashed file backup at `/mnt/sas3008/AI_OS/backups/pre-aiosctl-v5-20261202T212839Z/`
(`aios-ctl.v4` sha256 `499c4815…9ee97`, both wishlist docs, `changes.log`, `SHA256SUMS`).
The workspace is on XFS, so snapper's root config does **not** cover it — the file
backup is the real rollback for these docs, not the snapshot.

---

## What the plan gets right (verified, not taken on faith)

| Claim | Verified |
|---|---|
| Controller has **zero** hardware/USB verbs | `grep -inE 'usb\|device\|hardware\|udev\|odin\|heimdall'` → only `btrfs device stats` (465–467) + one udev path in `backup` (505) |
| Controller is a root-owned `set -euo pipefail` dispatcher | header lines 1–8, `-rwxr-xr-x root root` |
| `arkan` has NOPASSWD on it | `/etc/sudoers.d/50-aios:4` (also `mknuteson:2`, `gemini:3`) |
| Real `tx-begin`/`tx-end`/`rollback` primitive exists | lines 83–133 |
| `audit` verb exists | line 445 |
| `doctor` is read-only | line 464 |
| Decompressed files vanished between attempts | `bl_dec/BL.bin` present (73 MB, Dec 1 00:34); `full_dec/` **empty** |
| Heimdall 2.2.2 too old for N950U | `heimdall version` → `v2.2.2` |
| odin4 binary stranded off-PATH | `/mnt/nvme-fast/n8-break/odin4-src/build/odin4`, `command -v odin4` → not found |

The architectural argument — *the control plane is the privilege boundary, so
device work belongs inside it rather than in ad-hoc `sudo sh -c`* — is correct,
and it is the reason this gets approved at all.

---

## BLOCKING — fix before writing code

### B1. The port-path resolver is wrong for every hub-attached device

The plan's sequence implies `/sys/bus/usb/devices/usb$b/$b-0:1.0/usb$b-port$p`.
That path **only exists for root-hub ports.** Verified:

```
$ ls -d /sys/bus/usb/devices/usb6/usb6-port4
ls: cannot access ...: No such file or directory
```

Port directories live under the **parent hub's interface dir**, not the root hub:

```
root-hub port  → /sys/bus/usb/devices/usb1/1-0:1.0/usb1-port7
hub port       → /sys/bus/usb/devices/5-1:1.0/5-1-port4
```

The N8 enumerates at **`5-1.4`** — behind the Genesys hub `5-1`. Its port dir is
`5-1:1.0/5-1-port4`. A naive builder returns "no such port" and the verb reports
a healthy device as dead.

**Amendment:** the resolver must walk the topology — split the kernel name
`bus-port[.port…]`, and for each hop resolve the *parent device's* `:1.0`
interface dir. Also fix the CLI grammar: real kernel names are `5-1.4`, not
`5-4`. Accept `5-1.4` and `5-1.4:1.0`, not `bus-port`.

**Proven, not asserted.** `usbresolve.sh` (in this directory) implements the walk
and passes all three topologies:

```
$ ./usbresolve.sh 5-1.4      # N8, wedged, hub-attached
port dir    : /sys/bus/usb/devices/5-1:1.0/5-1-port4   EXISTS
device dir  : /sys/bus/usb/devices/5-1.4 (ABSENT - wedged / not enumerated)
  disable   : 0  [port dir]      state: configured  [port dir]
  pci parent: 0000:a1:00.0

$ ./usbresolve.sh 6-4        # DisplayLink, hub-attached, present
port dir    : /sys/bus/usb/devices/usb6/6-0:1.0/usb6-port4   EXISTS
  authorized: 1   idVendor: 17e9   idProduct: 4301

$ ./usbresolve.sh 1-7        # root-hub port
port dir    : /sys/bus/usb/devices/usb1/1-0:1.0/usb1-port7   EXISTS
```

Note the root-hub interface dir is `1-0:1.0`, **not** `usb1-0:1.0` — I got that
wrong on the first pass and the PoC caught it. Expect the same trap in the real
implementation.

### B2. `--hard` hardcodes the wrong PCI function

Plan: unbind `0000:00:14.0` to recover the bus. Verified topology:

```
usb1, usb2 → 0000:00:14.0   (Intel C610 xHCI)
usb3       → 0000:00:1a.0
usb4       → 0000:00:1d.0
usb5, usb6 → 0000:a1:00.0   (Renesas uPD720201)
```

`0000:00:14.0` owns **only usb1/usb2**. The N8 is on usb5 and the DisplayLink on
usb6 — both on the **Renesas** controller. Kernel log confirms the driver:
`new high-speed USB device number 26 using xhci-pci-renesas`.

**Amendment:** `--hard` resolves the PCI parent per bus via
`readlink -f /sys/bus/usb/devices/usb$b` and unbinds *that*. Hardcoding 00:14.0
would unbind the keyboard and mouse and leave the target bus untouched.

### B3. `authorized` is not a port attribute

The plan's `usb port status` lists `authorized` alongside `disable`. They live on
different objects:

```
port dir   (5-1:1.0/5-1-port4): connect_type disable early_stop location
                               over_current_count peer power quirks state uevent
device dir (6-4):               authorized remove bConfigurationValue speed product
                               idVendor idProduct serial devnum …
```

**Amendment:** `status` must join port dir + device dir and label which is which.
`claim` sets `authorized` on the **device** dir, `disable` on the **port** dir.
When the device is wedged the device dir is absent — `status` must degrade to
port-only and say so, not error out.

### B4. `usb watch` cannot use `dmesg -w` as a normal user

```
kernel.dmesg_restrict = 1
$ sudo -u arkan dmesg  → "read kernel buffer failed: Operation not permitted"
```

**Amendment:** use `journalctl -k -f` (verified readable by `arkan`), or mark the
verb root-only. Same fix applies to `usb list`'s "last dmesg error code" field
and to `doctor`'s existing `dmesg --level=err` call at line 471, which currently
**silently no-ops** for non-root.

---

## CORRECTIONS — plan is stale, redundant, or wrong

### C1. The udev item is mostly already done, and the PID claim is half wrong

`/etc/udev/rules.d/51-android-adb.rules:3` is **vendor-wide**:
`ATTR{idVendor}=="04e8", MODE="0666"` — that already covers `04e8:685d`.

The plan says the box has "only ever seen `685b`, never `685d`". **Wrong.**
`685d` appears 4× in the kernel log (Nov 30 23:51, 23:59, Dec 1 00:05, 00:23, on
usb1) — that is download mode. `685b` appears 88× (MTP/normal mode). Both are
real; the rule covers both by vendor.

Real remaining work: add `TAG+="uaccess"`, and fix the deprecated group —
`udevadm verify` warns *"Group ai-collab … is not a system group … deprecated"*.
Note the rule file is `0600 root:root`, so edits need root.

### C2. `usbreset` already solves the stale-devnum problem

`/usr/bin/usbreset` supports `VVVV:PPPP`, `BBB/DDD`, `SN:SERIAL`, and product
name. `usbreset 04e8:685b` or `usbreset SN:6492cefa` needs no new code. The
wrapper is still worth having for the re-resolve loop, but it is a five-line
wrapper, not a subsystem.

### C3. odin4 is already built — do not re-clone

`odin4` v7.3.1-ed47ba2 at `/mnt/nvme-fast/n8-break/odin4-src/build/odin4` runs
(`-h` prints usage). `tool ensure odin4` should **install the existing artifact**
and record its sha256, not rebuild from source. The `libcryptopp.pc` →
`libcrypto++.pc` symlink the plan calls for **already exists** in
`/usr/lib/pkgconfig/`, and `crypto++ 8.9.0-3.1` is installed. That scar is
closed; drop it from the plan.

Caveat for `tool ensure`: the binary is dynamically linked against
`libcryptopp.so.8`, `libusb-1.0.so.0`, `libudev.so.1` with **no RPATH** (all
three resolve today). Copying it to `/usr/local/bin` is fine, but `tool doctor`
must `ldd` it and fail loudly on a missing soname rather than letting it die at
handshake time.

### C4. Verb count is 25, not 34

`grep -cE '^    [a-z][a-z0-9|_-]*\)'` → 25 top-level verbs. The plan's own
evidence line `grep -n '^[a-z|-]*)'` returns **0** because the arms are indented
four spaces. Minor, but the plan's numbers should be reproducible by the command
it cites.

### C5. `doctor`'s "wedged port" heuristic needs a real signal

`disable=1` is only set by a manual write — nothing sets it on its own. The N8 is
wedged **right now** and reads `disable=0`, `state=configured`. Use the
journal/kernel error codes (`-71`, `-110`, `-62`) in a time window as the primary
signal and treat `disable=1` as a secondary flag. Live counts: `-71` ×256,
`-110` ×20, `-62` ×0.

### C6. `shellcheck` is not installed

The acceptance criteria require "shellcheck clean". `command -v shellcheck` →
not found. Either add `shellcheck` to the build order as a prerequisite or drop
the criterion to `bash -n` only. Do not write an acceptance criterion that cannot
be run.

---

## Answers to the plan's open questions

- **Wine:** the plan says "no 32-bit kernel32". Half right. `wine 11.23` is
  installed, but `/usr/lib32/wine/` **does not exist at all** — only the 64-bit
  `i386-windows`/`x86_64-windows` DLLs under `/usr/lib/wine/`. So it is a
  WoW64-only install, not a broken one. The conclusion (native tools only) still
  stands; the reason should be stated correctly.
- **VM verbs:** agreed, out of scope. `virt-install`/`virsh` are fine.
- **Privilege model:** agreed, and it is the strongest part of the plan. Every
  verb inherits the existing NOPASSWD + journald audit trail. No new sudoers
  entries.

---

## Required changes to the build order

0. `usb resolve <name>` debug verb — prints resolved port dir, device dir, PCI
   parent. Unit-testable core of B1/B2; everything depends on it being right.
   `usbresolve.sh` here is the reference implementation and its three test cases
   are the unit tests.
1. `usb list` + `usb port status` — **with the B1 resolver and B3 join**
2. `usb port cycle` + `usb port reset` + `usb driver detach|attach` — **B2
   per-bus PCI resolution**
3. `usb claim`
4. `flash begin|end|verify|status`
5. `tool ensure|doctor` — **install existing odin4, ldd gate**
6. udev `uaccess` + group fix, `doctor` extensions, structured `log`

---

## Acceptance criteria

- `aios-ctl usb port 5-1.4 status` resolves and reports on the N8 while it is
  behind the hub — not "no such port".
- `aios-ctl usb port 6-4 cycle --hard` unbinds `0000:a1:00.0`, not `00:14.0`,
  and the keyboard on usb1 stays alive across it.
- `aios-ctl usb watch` works as `arkan` with `dmesg_restrict=1`.
- `aios-ctl doctor` reports the same USB findings as root and as `arkan`.
- `aios-ctl flash verify` fails on the current `full_dec/` (empty) and passes on
  `bl_dec/BL.bin` with a recorded hash.
- `bash -n` clean on every new arm, and every mutating verb leaves a
  `journalctl -t aios-ctl` line. (`shellcheck` only if C6 is resolved first.)

---

## Bottom line

Good instinct, correct architecture, sloppy sysfs. The plan was written from
memory of the topology rather than from the topology. Fix B1–B4 and it is
shippable; ship it as written and `usb port cycle` will fail on the one device
that matters, on the one bus that matters, and the operator will conclude the
control plane is worse than the hand-rolled `sudo sh -c` it replaced.
