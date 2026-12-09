# Pico 2 W Wireless MIDI Bridge (AI_OS)

Zero-tether Wi-Fi MIDI bridge between a 31250-baud DIN-5 MIDI piano (Roland KR-177) and `cachyos` (`aios_wireless_midi.py` on UDP `:5006`).

## Wiring (Standard 3.3V MIDI)
- **GP0 (UART0 TX)** -> 220Ω resistor -> DIN-5 MIDI IN pin 5 (pin 4 -> 220Ω -> 3V3)
- **GP1 (UART0 RX)** <- 6N138 / PC900 optocoupler <- DIN-5 MIDI OUT

## Setup
1. Copy `main.py` and a `wifi_config.json` (containing `ssid`, `password`, `bridge_host: "192.168.8.222"`, `ota_token`) onto the Pico 2 W MicroPython filesystem.
2. On boot, the Pico 2 W registers itself automatically with `AI_OS Wireless MIDI` (`AIOS-MIDI-HELLO`) and shows up under **Wireless MIDI Bridge** in `/piano` and `/home`.

## Wireless OTA Updates (Mandatory)
Once on Wi-Fi, push updates over the air with SHA-256 verification (no USB cable needed):

```bash
SHA=$(sha256sum main.py | awk '{print $1}')
curl -X POST "http://<PICO_IP>:8088/ota" \
  -H "X-OTA-File: main.py" \
  -H "X-OTA-SHA256: $SHA" \
  -H "X-OTA-Token: <YOUR_TOKEN>" \
  --data-binary @main.py
```

Health check: `curl http://<PICO_IP>:8088/health`
