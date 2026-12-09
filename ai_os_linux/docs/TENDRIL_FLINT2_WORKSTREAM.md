# Workstream: Pico 2 W Tendril + GL-MT6000 "Flint 2" Wireless

**Status:** ACTIVE — tendril operational, CrowPanel deprioritized by user
**Opened:** 2026-12-08
**Owner:** AI_OS operator window

## Topology (verified, not assumed)

```
cachyos (192.168.8.222, enp0s25, wired)
  └─ gw 192.168.8.1 = GL-MT6000 "Flint 2" (BE5000v1_1.12.1, SSH closed, Vue SPA)
       ├─ LAN  192.168.8.0/24   (host lives here)
       └─ WLAN 192.168.11.0/24  (SSID GL-MT6000-560)  <-- NO FORWARDING between LAN and WLAN
```

Host has a *route* to `192.168.11.0/24` via `192.168.8.1` but the MT6000 does **not** forward
LAN->WLAN. Verified: `ping 192.168.11.1` and `ping 192.168.11.144` both 100% loss from host.

**Consequence:** the only path into the wireless subnet is the Pico tendril over USB serial.

## Tendril

- Device: Raspberry Pi Pico 2 W, USB `239a:8162`, serial `23658C3B5C6FC077`
- Node: `/dev/ttyACM0` (root:uucp, operator in `uucp` — writable)
- Firmware: **CircuitPython 10.3.0-alpha.3**, HTTP file-server bridge (`code.py`, port 80)
- Mount: `/mnt/circuitpy` (`/dev/sdb1`, vfat, **ro** — boot.py is in WIRELESS/OTA mode)
- Joined: SSID `GL-MT6000-560`, IP **192.168.11.144**, gw 192.168.11.1
- Control channel: REPL over `ttyACM0` (radio drop does not kill it)
- Declared consumable by user — free to rewrite

### Known firmware drift
Repo `firmware/pico2w-wireless-midi/README.md` documents a **MicroPython** MIDI bridge on UDP :5006.
The flashed device is **CircuitPython** file-server firmware. These are different codebases.
Do not assume the README describes the device.

### CircuitPython alpha quirks
- `wifi.radio.ap_info` -> `NotImplementedError` (use `ipv4_address` / `ipv4_gateway` instead)
- `wifi.radio.start_scanning()` blocks the REPL; needs `stop_scanning()` between calls
- Tight scan timeouts (~0.02s) return nothing; gateway is reachable so radio is fine
- No usable `ssl` — HTTPS-only targets must be reached from the wired side

## Done

- [x] Enumerated USB; identified `ttyACM0` as Pico 2 W, not the CrowPanel
- [x] Confirmed host has no wireless NIC (`WIFI-HW missing`)
- [x] Identified MT6000 at `192.168.8.1` (OUI `94:83:c4` GL Technologies)
- [x] Moved Pico from `ATTE3GHPtA` to `GL-MT6000-560`; verified IP + gateway
- [x] Proved LAN->WLAN forwarding is off
- [x] Proved gateway reachable from tendril

## Open

- [ ] Enumerate `192.168.11.0/24` from the tendril (find live clients)
- [ ] Pull MT6000 client list / DHCP leases from the wireless side
- [ ] Decide: enable LAN<->WLAN forwarding on the MT6000, or keep proxy-only
- [ ] Rewrite tendril firmware for proxy duty (current file-server is not a proxy)
- [ ] `aios-hmi` is `active` with no panel attached — stop it or make it tolerate absence
- [ ] CrowPanel: off the air, deprioritized. Rejoin later if wanted.

## Where this could have gone better

1. **Asserted before testing.** Claimed the host could not route to `192.168.11.0/24`; a route
   actually exists via `192.168.8.1`. It fails on *forwarding*, not routing. Test first.
2. **Chased the wrong device.** Burned several turns on CrowPanel login encoding, base64
   password JSON, and scan APIs. `ttyACM0` was a Pico the whole time. Inventory USB first.
3. **No topology check up front.** Should have confirmed LAN/WLAN separation before planning.
4. **Nothing logged.** Today's entire workstream was absent from `changes.log` until now.
5. **Firmware drift unrecorded.** README and device disagree; now documented above.
