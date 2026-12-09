# Note 8 (SM-N950U) Break-In Manifest — Live Evidence Log

## Target identity (hard evidence, not folklore)
- Model: SM-N950U (US Snapdragon 835) — confirmed via MTP `Model: SM-N950U`
- Build: N950USQS8DTJ1 (bootloader rev 8, Feb 2020)
- Serial: R38J80P0BEZ (MTP) / ce061716cad30c5e0d7e (USB)
- USB: 04e8:6860 SAMSUNG_Android, High Speed (480M), bcdUSB 2.10
- Active config: 2 (of 2) -> iface0 MTP (PTP/still-image), iface1 CDC-ACM comms, iface2 CDC data
- CDC-ACM modem endpoint bound to cdc_acm -> /dev/ttyACM2

## Environment truth
- Host user: arkan (uid 1001), sudo -n NOPASSWD works (can become root at will)
- Tools present: adb 37.0.0p1, fastboot, heimdall 1.4.2, mtp-detect (libmtp 1.1.23), gio/gvfs-mtp, mtpfs
- Tools missing: odin4 (would need AUR), jmtpfs (not in repos)
- Other USB on host: NanoKVM (3346:1009) at 1-8 -> enp0s20u8 RNDIS (carrier UP, 48:da:35:6d:e8:81) — NOT the phone

## Door-by-door status

### 1. ADB — CLOSED (expected)
- `adb devices -l` -> empty list. Phone in MTP config, USB debugging off.
- Lever: none available without the screen being unlocked AND the toggle enabled first.
- Status: FAIL (door requires user on-screen authorization)

### 2. Fastboot — CLOSED
- `fastboot devices` -> empty. Device not in bootloader mode.
- Status: FAIL (wrong mode; note: SM-N950U has no OEM-unlock toggle at all)

### 3. Heimdall / Download mode — CLOSED
- `heimdall detect` -> "Failed to detect compatible download-mode device."
- Device not in Odin/download mode.
- Status: FAIL (mode not entered; would need physical button sequence + Odin)

### 4. MTP storage — CLOSED (LOCKED SCREEN)
- `mtp-detect` -> device recognized, device info EXFILTRATED (model/build/serial/vendor ext).
- `Get Storage information failed` — storage hidden. Root cause: screen lock active.
- Status: PARTIAL — metadata leak SUCCESS, data exfil BLOCKED by lockscreen

### 5. AT/modem (CDC-ACM ttyACM2) — SILENT (probe sent, no response)
- `AT`, `ATE1`, `ATI` over socat @115200 -> no output.
- Status: UNRESOLVED — port is present (config 2 active) but silent in MTP mode. Needs retry in the right radio state or with proper init sequence.

### 6. USB network (RNDIS/CDC-ECM) — NOT PRESENT
- No usb/wwan interface for phone. enp0s20u8 belongs to NanoKVM.
- Status: N/A (phone does not expose Ethernet gadget in this config)

## Host-side anomaly (unrelated, logged)
- Bus 5 port 1.4: device flapping for ~10s, `error -71`, "Cannot enable. Maybe the USB cable is bad?", then settled. Not the phone (phone is on bus 1 port 7). Likely transient hub/port issue.

## Shape of the break-in (what actually exists for SM-N950U)
The U model has a permanently locked bootloader (no OEM unlock). Realistic levers, in order:
1. SCREEN UNLOCK is the master door: it re-enables MTP storage AND USB debugging (if toggled). Physical access + lockscreen bypass is the highest-value route.
2. DOWNLOAD MODE + Samsung-signed Odin flash (factory/combination binary) — requires signed image; useful for full wipe/reset, not arbitrary code.
3. MODEM/AT surface (ttyACM2) — retry with proper Samsung modem init once radio state is known; possible diag/AT pass-through if carrier diag port unlocks (hidden device mode).
4. MTP metadata leak (already won): model + build + serial + vendor extensions exfiltrated with zero authorization.

## Next concrete commands (do not run until screen-unlock state is confirmed)
- Confirm screen state: photograph or KVM view of the phone screen (locked? pattern/PIN?).
- If unlocked: `adb devices` should populate; `adb shell` entry; `adb pull /sdcard`.
- If locked but MTP prompt appears: `gio mount -l` / gvfs-mtp mount to pull visible storage.
- Modem retry matrix: `AT+CFUN?`, `AT+CGSN`, `AT+CGMM` on ttyACM2 at 115200/9600, with and without `--uucp` group add for arkan.

## Changes log
- (timestamp) adb/fastboot/heimdall detect: all empty/closed
- (timestamp) mtp-detect: metadata exfil OK, storage blocked (lockscreen)
- (timestamp) AT probe ttyACM2: silent
- (timestamp) identified enp0s20u8 as NanoKVM RNDIS, not phone
